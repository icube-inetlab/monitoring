"""Tests for the non-PPS/PTP collector's timeline, warm-up, and decimation.

In --no-pps-ptp mode the timestamps are synthetic. They must form a single
continuous 10 us/sample timeline anchored on the first read, so chunk time ranges
never overlap (USB delivers samples in irregular bursts, so the per-chunk read
time cannot be the base of every chunk). The first NOPTP_WARMUP_S of samples are
dropped (the PPK2 DUT-power soft-start gates the current for ~270 ms at start).

Since ADR 0008, `samples_per_sec` selects the output rate by averaging
`D = PPK2_SAMPLE_RATE_HZ / samples_per_sec` consecutive raw samples per row; the
full rate (D = 1) must stay byte-for-byte identical to the historical raw output.
"""

import importlib
import io
import logging
import random
import statistics
import struct

import pytest

from data_collector.data_collector import (
    MICROSECONDS_PER_SECOND,
    PPK2_SAMPLE_RATE_HZ,
    SAMPLE_INTERVAL_US,
    data_collector_noptp,
)
from drivers.ppk2_adapter import Ppk2Device
from ppk2 import PPK2_API

# The package __init__ re-exports the `data_collector` function, so
# `data_collector.data_collector` resolves to the function; fetch the module from
# sys.modules to monkeypatch its constants.
dc = importlib.import_module("data_collector.data_collector")

INTERVAL = SAMPLE_INTERVAL_US / MICROSECONDS_PER_SECOND  # 10 us


def test_sample_spacing_is_ten_microseconds():
    # Every timeline expectation below is written in terms of INTERVAL, so it
    # would follow the constant anywhere it moved. This is the one place the
    # hardware fact (100 kS/s -> 10 us) is stated as a literal.
    assert SAMPLE_INTERVAL_US == 10
    assert PPK2_SAMPLE_RATE_HZ * SAMPLE_INTERVAL_US == MICROSECONDS_PER_SECOND


class _FakeDevice:
    """The collector's side of a `Device`: decode() echoes the chunk as its samples."""

    def __init__(self, sample_rate_hz=100_000):
        self.sample_rate_hz = sample_rate_hz

    def decode(self, chunk):
        # This mode ignores D0/D1; idle lines keep the triple's lengths equal.
        return list(chunk), [0] * len(chunk), [1] * len(chunk)


class _FakeQueue:
    def __init__(self, items):
        self._items = list(items)

    def get(self):
        return self._items.pop(0) if self._items else None


def _lines(path):
    return [line for line in path.read_text().splitlines() if line.strip()]


def test_noptp_timestamps_are_continuous_despite_irregular_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)  # isolate the timeline logic
    out = tmp_path / "out.csv"
    # Chunks whose read timestamps are irregular and even go backwards / overlap;
    # the old per-chunk base made these overlap. The output must ignore that and
    # advance by exactly one INTERVAL per sample from the first read time.
    items = [
        ([1000.0, 2000.0, 3000.0], 100.000000),
        ([4000.0, 5000.0, 6000.0], 100.000100),  # only 100 us later -> used to overlap
        ([7000.0, 8000.0], 100.000050),           # earlier than the previous read
    ]
    data_collector_noptp(str(out), 100000, _FakeDevice(), _FakeQueue(items))

    ts = [float(line.split(";")[0]) for line in _lines(out)]
    assert len(ts) == 8
    expected = [100.000000 + k * INTERVAL for k in range(8)]
    assert ts == pytest.approx(expected, abs=1e-9)
    # strictly increasing: no overlap, no reordering when sorted by time
    assert all(b - a == pytest.approx(INTERVAL, abs=1e-9) for a, b in zip(ts, ts[1:]))


def test_noptp_values_preserved_in_order(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    out = tmp_path / "out.csv"
    items = [([1000.0, 2000.0], 5.0), ([3000.0, 4000.0], 5.5)]
    data_collector_noptp(str(out), 100000, _FakeDevice(), _FakeQueue(items))
    values = [float(line.split(";")[1]) for line in _lines(out)]
    assert values == pytest.approx([1.0, 2.0, 3.0, 4.0])  # uA -> mA, original order


def test_noptp_warmup_discards_initial_window(tmp_path, monkeypatch):
    # Shrink the warm-up to 2 samples so it is easy to assert.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 2 / PPK2_SAMPLE_RATE_HZ)
    out = tmp_path / "out.csv"
    items = [([10.0, 20.0, 30.0], 100.0), ([40.0, 50.0], 100.1)]  # 5 samples
    data_collector_noptp(str(out), 100000, _FakeDevice(), _FakeQueue(items))

    lines = _lines(out)
    assert len(lines) == 3  # global indices 0,1 dropped; 2,3,4 kept
    ts = [float(line.split(";")[0]) for line in lines]
    values = [float(line.split(";")[1]) for line in lines]
    assert values == pytest.approx([0.030, 0.040, 0.050])  # 30,40,50 uA -> mA
    # The kept timeline stays absolute/continuous (first kept = global index 2).
    assert ts == pytest.approx([100.0 + k * INTERVAL for k in (2, 3, 4)], abs=1e-9)


def test_noptp_an_empty_read_changes_no_row(tmp_path, monkeypatch):
    # The PPK2 sent nothing for a while, two bytes into a sample: the real
    # decoder must neither make up a row nor shift the later ones.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    monkeypatch.setattr("ppk2.ppk2.EfficientSerial", lambda port, **kwargs: io.BytesIO())
    raw = struct.pack("<6I", *(1000 * (k + 1) for k in range(6)))
    first, last = (raw[:14], 100.0), (raw[14:], 101.0)
    texts = []
    for name, items in (("without", [first, last]), ("with", [first, (b"", 100.0), last])):
        out = tmp_path / name
        api = PPK2_API("port")
        api.set_source_voltage(3300)  # without one, no sample decodes
        data_collector_noptp(str(out), 100000, Ppk2Device(api), _FakeQueue(items))
        texts.append(out.read_text())
    assert texts[0].count("\n") == 6
    assert texts[1] == texts[0]


@pytest.mark.parametrize("rate, rows", [
    (100_000, ["101.000000 ; 1.0000", "101.000010 ; 2.0000", "101.000020 ; 3.0000",
               "101.000030 ; 4.0000"]),
    (50_000, ["101.000000 ; 1.5000", "101.000020 ; 3.5000"]),
])
def test_noptp_the_timeline_starts_at_the_first_read_with_samples(tmp_path, monkeypatch, rate, rows):
    # The PPK2 sent nothing for its first second: those reads bring no sample
    # to place, and the read that does is stamped 1 s later.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    out = tmp_path / "out.csv"
    items = [([], 100.0), ([], 100.5), ([1000.0, 2000.0, 3000.0], 101.0), ([4000.0], 101.1)]
    data_collector_noptp(str(out), rate, _FakeDevice(), _FakeQueue(items))
    assert [line.rstrip() for line in _lines(out)] == rows


@pytest.mark.parametrize("rate", [100_000, 50_000])
def test_noptp_a_run_of_empty_reads_writes_no_row(tmp_path, monkeypatch, rate):
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    out = tmp_path / "out.csv"
    data_collector_noptp(str(out), rate, _FakeDevice(), _FakeQueue([([], 100.0), ([], 101.0)]))
    assert _lines(out) == []


# --- ADR 0008: selectable rate via decimate-averaging ------------------------


def test_noptp_full_rate_output_byte_identical(tmp_path, monkeypatch):
    # Golden expectation for D = 1 (-s 100000) on a fixed synthetic buffer: the
    # exact bytes of the historical raw output ("%.6f ; %.4f \n" per sample).
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    out = tmp_path / "out.csv"
    raw = [1234.5, 27.0, 100000.0, 0.0, 42.25]
    items = [(raw[:3], 1750000000.123456), (raw[3:], 1750000000.2)]
    data_collector_noptp(str(out), 100000, _FakeDevice(), _FakeQueue(items))
    expected = "".join(
        f"{(1750000000.123456 + k * INTERVAL):.6f} ; {v / 1000:.4f} \n"
        for k, v in enumerate(raw)
    )
    assert out.read_text() == expected


def test_noptp_reduced_rate_averages_buckets(tmp_path, monkeypatch):
    # -s 50000 -> D = 2: each row is the mean of 2 consecutive raw samples,
    # stamped at its bucket's FIRST sample (PPS-mode convention: bucket start).
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    out = tmp_path / "out.csv"
    items = [([1000.0, 2000.0, 3000.0, 5000.0], 100.0)]
    data_collector_noptp(str(out), 50000, _FakeDevice(), _FakeQueue(items))

    lines = _lines(out)
    assert len(lines) == 2
    ts = [float(line.split(";")[0]) for line in lines]
    values = [float(line.split(";")[1]) for line in lines]
    assert values == pytest.approx([1.5, 4.0])  # mean(1000,2000), mean(3000,5000) uA -> mA
    assert ts == pytest.approx([100.0, 100.0 + 2 * INTERVAL], abs=1e-9)


@pytest.mark.parametrize("rate", [1000, 14286])  # D = 100, and D = 7 (a non-divisor)
def test_noptp_reduced_rate_writes_statistics_mean_rows(tmp_path, monkeypatch, rate):
    # The rows average with exact_mean, statistics.mean's value without its
    # Fraction cost (ADR 0003: the written line may not move). The file must be
    # the one statistics.mean gives, byte for byte, the final partial bucket
    # (15 and 2 samples) included.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    rng = random.Random(rate)
    raw = [rng.uniform(0.0, 50_000.0) for _ in range(2_515)]
    first = 1750000000.123456
    items = [(raw[i:i + 256], first + i * INTERVAL) for i in range(0, len(raw), 256)]
    out = tmp_path / "out.csv"
    data_collector_noptp(str(out), rate, _FakeDevice(), _FakeQueue(items))

    decimation = round(PPK2_SAMPLE_RATE_HZ / rate)
    expected = "".join(
        f"{(first + start * INTERVAL):.6f} ; "
        f"{statistics.mean(raw[start:start + decimation]) / 1000:.4f} \n"
        for start in range(0, len(raw), decimation)
    )
    assert out.read_text() == expected


def test_noptp_bucket_straddles_chunks(tmp_path, monkeypatch):
    # A D = 2 bucket split across q.get() chunks must carry over, not misalign.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    out = tmp_path / "out.csv"
    items = [
        ([1000.0], 100.0),
        ([3000.0, 5000.0], 100.5),  # completes bucket 0, opens bucket 1
        ([7000.0], 101.0),          # completes bucket 1
    ]
    data_collector_noptp(str(out), 50000, _FakeDevice(), _FakeQueue(items))

    lines = _lines(out)
    values = [float(line.split(";")[1]) for line in lines]
    ts = [float(line.split(";")[0]) for line in lines]
    assert values == pytest.approx([2.0, 6.0])  # mean(1000,3000), mean(5000,7000)
    assert ts == pytest.approx([100.0, 100.0 + 2 * INTERVAL], abs=1e-9)


def test_noptp_warmup_composes_with_bucketing(tmp_path, monkeypatch):
    # Warm-up drops whole raw samples; buckets start at the first KEPT sample
    # while timestamps stay on the absolute timeline (global index 2 here).
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 2 / PPK2_SAMPLE_RATE_HZ)
    out = tmp_path / "out.csv"
    items = [([10.0, 20.0, 30.0, 50.0], 100.0), ([70.0, 90.0], 100.1)]
    data_collector_noptp(str(out), 50000, _FakeDevice(), _FakeQueue(items))

    lines = _lines(out)
    values = [float(line.split(";")[1]) for line in lines]
    ts = [float(line.split(";")[0]) for line in lines]
    assert values == pytest.approx([0.040, 0.080])  # mean(30,50), mean(70,90) uA -> mA
    assert ts == pytest.approx([100.0 + 2 * INTERVAL, 100.0 + 4 * INTERVAL], abs=1e-9)


def test_noptp_final_partial_bucket_is_flushed(tmp_path, monkeypatch):
    # -s 25000 -> D = 4; 6 samples = one full bucket + a 2-sample remainder that
    # must be flushed as its own averaged row at end of stream.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    out = tmp_path / "out.csv"
    items = [([1000.0, 2000.0, 3000.0, 4000.0, 5000.0, 7000.0], 100.0)]
    data_collector_noptp(str(out), 25000, _FakeDevice(), _FakeQueue(items))

    lines = _lines(out)
    values = [float(line.split(";")[1]) for line in lines]
    ts = [float(line.split(";")[0]) for line in lines]
    assert values == pytest.approx([2.5, 6.0])  # mean of 4, then mean of the 2 leftovers
    assert ts == pytest.approx([100.0, 100.0 + 4 * INTERVAL], abs=1e-9)


def test_noptp_final_single_sample_bucket_is_flushed(tmp_path, monkeypatch):
    # Remainder of exactly one sample: flushed via the single-element fast path.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    out = tmp_path / "out.csv"
    items = [([1000.0, 2000.0, 4000.0], 100.0)]
    data_collector_noptp(str(out), 50000, _FakeDevice(), _FakeQueue(items))

    lines = _lines(out)
    values = [float(line.split(";")[1]) for line in lines]
    assert values == pytest.approx([1.5, 4.0])
    assert float(lines[1].split(";")[0]) == pytest.approx(100.0 + 2 * INTERVAL, abs=1e-9)


def test_noptp_non_divisor_rate_uses_rounded_decimation(tmp_path, monkeypatch):
    # -s 30000 does not divide 100000: D = round(10/3) = 3, effective rate
    # 33333.3/s (documented policy: integer D via round(), PPS mode untouched).
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    out = tmp_path / "out.csv"
    items = [([1000.0, 2000.0, 3000.0, 4000.0, 5000.0, 6000.0, 8000.0], 100.0)]
    data_collector_noptp(str(out), 30000, _FakeDevice(), _FakeQueue(items))

    lines = _lines(out)
    values = [float(line.split(";")[1]) for line in lines]
    ts = [float(line.split(";")[0]) for line in lines]
    assert values == pytest.approx([2.0, 5.0, 8.0])  # two full D=3 buckets + 1 leftover
    assert ts == pytest.approx([100.0, 100.0 + 3 * INTERVAL, 100.0 + 6 * INTERVAL], abs=1e-9)


@pytest.mark.parametrize("rate", [50_000, 200_000])
def test_noptp_refuses_a_device_that_declares_another_rate(tmp_path, caplog, rate):
    # ADR 0013: the 10 us timeline, the warm-up and the decimation all assume
    # 100 000 samples/s. The device is refused before any output is opened or
    # any chunk decoded.
    out = tmp_path / "out.csv"
    q = _FakeQueue([([1000.0, 2000.0], 100.0)])
    with caplog.at_level(logging.ERROR, logger="Data collector"), \
            pytest.raises(SystemExit) as exc:
        data_collector_noptp(str(out), 100000, _FakeDevice(sample_rate_hz=rate), q)

    assert exc.value.code == 1
    assert f"Unsupported device sample rate {rate} Hz" in caplog.text
    assert not out.exists()
    assert len(q._items) == 1


def test_noptp_an_output_that_fails_to_open_leaves_process_pid(tmp_path, monkeypatch, caplog):
    # process.pid is monitor.py's (see test_pps_collector's twin): the
    # collector leaves it to the run or the hold that wrote it.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "process.pid").write_text("4242")
    q = _FakeQueue([([1000.0, 2000.0], 100.0)])
    with caplog.at_level(logging.ERROR, logger="Data collector"), \
            pytest.raises(SystemExit) as exc:
        data_collector_noptp(str(tmp_path / "missing" / "out.csv"), 100000, _FakeDevice(), q)

    assert exc.value.code == 1
    assert "Unable to open monitoring output" in caplog.text
    assert (tmp_path / "process.pid").read_text() == "4242"


# --- ADR 0026 amendment 2: non-finite samples are written --------------------
# A NaN or an infinity in a bucket makes its row `nan`, `inf` or `-inf` (both
# infinities: `nan`), as statistics.mean gives; the other rows are unchanged and
# the run goes on to its normal end.

NAN = float("nan")
INF = float("inf")
T0 = 100.0


def _stamp(index):
    return f"{T0 + index * INTERVAL:.6f}"


def _run(tmp_path, rate, chunks):
    """Run the collector on `chunks` of samples, read at T0 then each 1 ms later."""
    out = tmp_path / "out.csv"
    items = [(chunk, T0 + k * 0.001) for k, chunk in enumerate(chunks)]
    data_collector_noptp(str(out), rate, _FakeDevice(), _FakeQueue(items))
    return out.read_text()


# -s 25000: D = 4. Twelve samples in three chunks (a bucket straddles two): rows
# at samples 0, 4 and 8; the clean means are 2.5, 6.5 and 10.5 mA.
D4_RAW = [1000.0, 2000.0, 3000.0, 4000.0, 5000.0, 6000.0,
          7000.0, 8000.0, 9000.0, 10000.0, 11000.0, 12000.0]
D4_CLEAN = ["2.5000", "6.5000", "10.5000"]


def _d4_chunks(raw):
    return [raw[0:5], raw[5:7], raw[7:]]


@pytest.mark.parametrize(("poison", "row", "text"), [
    ({5: NAN}, 1, "nan"),
    ({6: INF}, 1, "inf"),
    ({2: -INF}, 0, "-inf"),
    ({9: INF, 10: -INF}, 2, "nan"),
    ({4: NAN, 7: INF}, 1, "nan"),
    # A bucket's first sample, then its last.
    ({4: INF}, 1, "inf"),
    ({7: NAN}, 1, "nan"),
    ({0: NAN}, 0, "nan"),
    ({11: -INF}, 2, "-inf"),
], ids=["nan", "inf", "-inf", "inf-and--inf", "nan-and-inf", "inf-first", "nan-last",
        "nan-first-sample", "-inf-last-sample"])
def test_noptp_a_non_finite_sample_is_its_buckets_row(tmp_path, monkeypatch, caplog,
                                                     poison, row, text):
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    raw = list(D4_RAW)
    for index, value in poison.items():
        raw[index] = value
    with caplog.at_level(logging.INFO, logger="Data collector"):
        written = _run(tmp_path, 25000, _d4_chunks(raw))

    values = list(D4_CLEAN)
    values[row] = text
    assert written == "".join(f"{_stamp(4 * k)} ; {value} \n" for k, value in enumerate(values))
    assert "Total samples read during acquisition: 12" in caplog.messages


def test_noptp_non_finite_samples_in_consecutive_buckets(tmp_path, monkeypatch):
    # Every bucket after the first a different one; the last full bucket clean.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    raw = [1000.0] * 4 + [NAN, 1.0, 1.0, 1.0] + [1.0, INF, 1.0, 1.0] + [-INF] * 4 + [3000.0] * 4
    written = _run(tmp_path, 25000, [raw[:7], raw[7:13], raw[13:]])
    assert written == "".join(f"{_stamp(4 * k)} ; {value} \n" for k, value in
                              enumerate(["1.0000", "nan", "inf", "-inf", "3.0000"]))


@pytest.mark.parametrize(("tail", "text"), [
    ([5000.0, NAN], "nan"),
    ([INF, 7000.0], "inf"),
    ([5000.0, 6000.0, -INF], "-inf"),
    ([INF, -INF], "nan"),
    ([NAN], "nan"),
    ([INF], "inf"),
    ([-INF], "-inf"),
], ids=["nan-last", "inf-first", "-inf-of-three", "inf-and--inf", "single-nan",
        "single-inf", "single--inf"])
def test_noptp_the_final_partial_bucket_with_a_non_finite_sample(tmp_path, monkeypatch,
                                                                tail, text):
    # The run stops mid-bucket: the flushed tail's row is written like a full one.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    raw = D4_RAW[:8] + tail
    written = _run(tmp_path, 25000, [raw[:6], raw[6:]])
    assert written == "".join(f"{_stamp(4 * k)} ; {value} \n" for k, value in
                              enumerate(["2.5000", "6.5000", text]))


@pytest.mark.parametrize("value", [NAN, INF, -INF], ids=["nan", "inf", "-inf"])
@pytest.mark.parametrize("index", [0, 1])
def test_noptp_a_non_finite_sample_in_the_warm_up_is_discarded(tmp_path, monkeypatch,
                                                               value, index):
    # Warm-up of 2 samples: whatever they hold, the rows are those of samples
    # 2 onwards, stamped on the absolute timeline (D = 2).
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 2 / PPK2_SAMPLE_RATE_HZ)
    raw = [10.0, 20.0, 30.0, 50.0, 70.0, 90.0, 110.0]
    raw[index] = value
    written = _run(tmp_path, 50000, [raw[:3], raw[3:]])
    assert written == (f"{_stamp(2)} ; 0.0400 \n"
                       f"{_stamp(4)} ; 0.0800 \n"
                       f"{_stamp(6)} ; 0.1100 \n")


def test_noptp_the_first_sample_after_the_warm_up_may_be_non_finite(tmp_path, monkeypatch):
    # Control of the warm-up's edge: sample 2 is kept, its bucket reads nan.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 2 / PPK2_SAMPLE_RATE_HZ)
    raw = [10.0, 20.0, NAN, 50.0, 70.0, 90.0]
    written = _run(tmp_path, 50000, [raw])
    assert written == f"{_stamp(2)} ; nan \n{_stamp(4)} ; 0.0800 \n"


@pytest.mark.parametrize("rate", [1000, 14286])  # D = 100, and D = 7 (a non-divisor)
def test_noptp_non_finite_rows_are_statistics_means(tmp_path, monkeypatch, rate):
    # As test_noptp_reduced_rate_writes_statistics_mean_rows, with NaN and
    # infinities in some buckets, the final partial one included (its last
    # sample -inf).
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    rng = random.Random(rate + 1)
    raw = [rng.uniform(0.0, 50_000.0) for _ in range(2_515)]
    for index, value in [(0, NAN), (333, INF), (700, -INF), (701, INF), (1_499, NAN),
                         (2_514, -INF)]:
        raw[index] = value
    chunks = [raw[i:i + 256] for i in range(0, len(raw), 256)]
    written = _run(tmp_path, rate, chunks)

    decimation = round(PPK2_SAMPLE_RATE_HZ / rate)
    expected = "".join(
        f"{_stamp(start)} ; {statistics.mean(raw[start:start + decimation]) / 1000:.4f} \n"
        for start in range(0, len(raw), decimation)
    )
    assert written == expected
    for marker in (" ; nan \n", " ; inf \n", " ; -inf \n"):
        assert marker in written


def test_noptp_full_rate_writes_non_finite_samples_as_is(tmp_path, monkeypatch):
    # The control: the full rate already wrote them.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    raw = [1000.0, NAN, 2000.0, INF, -INF, 3000.0]
    written = _run(tmp_path, 100000, [raw[:3], raw[3:]])
    assert written == "".join(f"{_stamp(k)} ; {value} \n" for k, value in enumerate(
        ["1.0000", "nan", "2.0000", "inf", "-inf", "3.0000"]))


# The cost rule (amendment 2): statistics.mean averages only the buckets holding
# a NaN or an infinity, each once; every finite bucket, before or after one, and
# a finite final partial bucket, take exact_mean. A fallback kept for the rest of
# the run, or taken for every bucket, writes the same file: only the calls tell.


def _mean_spy(monkeypatch):
    calls = []

    def spy(values):
        calls.append([repr(value) for value in values])
        return statistics.mean(values)

    monkeypatch.setattr(dc, "mean", spy)
    return calls


def test_noptp_only_non_finite_buckets_reach_statistics_mean(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    raw = ([1000.0] * 4 + [NAN, 1.0, 1.0, 1.0] + [2000.0] * 4 + [1.0, INF, 1.0, 1.0]
           + [3000.0] * 4 + [5000.0, -INF])
    calls = _mean_spy(monkeypatch)
    written = _run(tmp_path, 25000, [raw[:7], raw[7:13], raw[13:]])

    assert written == "".join(f"{_stamp(4 * k)} ; {value} \n" for k, value in enumerate(
        ["1.0000", "nan", "2.0000", "inf", "3.0000", "-inf"]))
    assert calls == [["nan", "1.0", "1.0", "1.0"], ["1.0", "inf", "1.0", "1.0"],
                     ["5000.0", "-inf"]]


@pytest.mark.parametrize("tail", [[5000.0, 6000.0], [5000.0, 6000.0, 7000.0]],
                         ids=["two", "three"])
def test_noptp_finite_buckets_after_a_non_finite_one_never_reach_statistics_mean(
        tmp_path, monkeypatch, tail):
    # The non-finite bucket first; every later bucket, the final partial one
    # included, is finite.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    raw = [INF, 1.0, 1.0, 1.0] + [2000.0] * 4 + [3000.0] * 4 + tail
    calls = _mean_spy(monkeypatch)
    written = _run(tmp_path, 25000, [raw[:5], raw[5:]])

    last = {2: "5.5000", 3: "6.0000"}[len(tail)]
    assert written == "".join(f"{_stamp(4 * k)} ; {value} \n" for k, value in enumerate(
        ["inf", "2.0000", "3.0000", last]))
    assert calls == [["inf", "1.0", "1.0", "1.0"]]


def test_noptp_a_finite_reduced_rate_run_never_reaches_statistics_mean(tmp_path,
                                                                       monkeypatch):
    # D = 7, a final partial bucket of 4 samples.
    monkeypatch.setattr(dc, "NOPTP_WARMUP_S", 0.0)
    rng = random.Random(77)
    raw = [rng.uniform(0.0, 50_000.0) for _ in range(1_404)]
    calls = _mean_spy(monkeypatch)
    written = _run(tmp_path, 14286, [raw[i:i + 256] for i in range(0, len(raw), 256)])

    assert calls == []
    assert written == "".join(
        f"{_stamp(start)} ; {statistics.mean(raw[start:start + 7]) / 1000:.4f} \n"
        for start in range(0, len(raw), 7))

"""Off-hardware tests for the PPS/PTP collector loop (`data_collector`).

The collector's building blocks -- `PpsDetector`, `UnixTimeDecoder`,
`SecondLabeller`, `average_second_rows`, the sinks -- each have their own unit
tests, but the loop that glues them (and the timestamp logic of ADR 0015: labels
from the PPS count, frames judged by the time their chunk was read) needs a
stream. These tests drive the *real* decoders through a synthetic one, so the
loop runs with no hardware.

The stream is built as the hardware presents it: a short PPS pulse opens each
second on D0, 100 000 samples apart (one PPK2 second); the sender's frame
(RS232, via the trusted serializer, `BIT_SIZE` samples per bit) follows on D1 a
few milliseconds later; the current samples run in parallel. A partial period
precedes the first edge, as at a real start. The stream is chopped into
fixed-size chunks, each queued with its read time (the time of its last sample
plus a read latency, as measured on the bench), and a fake `Device` hands each
chunk's channels to the collector from `decode()` (ADR 0013).

The faults are the ones ADR 0013 A20 and A21 met on the bench, and the cases
ADR 0015 names: a frameless period, a late frame, a late first frame, a missed
PPS edge, a corrupt frame, a resync, a frame left over from a previous run; and
ADR 0017's, a D0 without a PPS edge (A19, A23).
"""

import functools
import importlib
import io
import logging
import statistics
import struct

import pytest

from data_collector.data_collector import (
    NO_PPS_EXIT_CODE,
    NO_PPS_TIMEOUT_S,
    data_collector,
    data_collector_noptp,
)
from drivers.ppk2_adapter import Ppk2Device
from period_spread_support import bucket_starts, first_difference, spread_lines
from period_spread_support import offset_us as spread_offset
from ppk2 import PPK2_API
from serialize import rs232_deserialize, rs232_serialize

SECOND = 100_000  # samples per PPS period: one second at the PPK2 rate
BIT_SIZE = 909    # production value: round(100000 / 110)
CHUNK = 256       # fixed chunk size, as delivered by the reader
CURRENT_UA = 21000.0  # ~21 mA, a plausible bench baseline
LEAD_IN = 5_000   # samples before the first PPS edge
PPS_SAMPLES = 4   # the NE555-stretched pulse
FRAME_DELAY = 300  # samples from an edge to its frame's start bit (3 ms)
# A read follows its chunk's last sample by milliseconds (0.7 to 3.9 ms measured
# on a CM4 bench node).
READ_LATENCY_S = 0.002
FIRST = 1_800_000_000  # the Unix second the first PPS edge opens
RATE = 10  # output rows per second: ten rows label each written second
# The samples without a PPS edge past which the collector ends the run (ADR 0017).
NO_PPS_LIMIT = NO_PPS_TIMEOUT_S * SECOND
NO_PPS_END = f"no PPS edge on D0 for {NO_PPS_TIMEOUT_S} s: ending the acquisition"


def frame(second, value=None, delay=FRAME_DELAY, bits=None, lead_in=LEAD_IN):
    """The frame the sender clocks out `delay` samples after `second`'s edge.

    `value` defaults to `second`; `bits` replaces the serialized frame. Returns
    (start sample, bits).
    """
    start = lead_in + (second - FIRST) * SECOND + delay
    if bits is None:
        bits = rs232_serialize(second if value is None else value,
                               data_bits=32, parity="even", stop_bits=1)
    return start, bits


def corrupt_parity(value):
    """The serialized frame for `value` with its parity bit flipped.

    The decoder is parity-agnostic (it only counts bits), so this reaches
    ``rs232_deserialize`` and fails there -- exactly what a frame corrupted on
    the wire between the serializer GPIO and the PPK2 digital input looks like.
    """
    bits = list(rs232_serialize(value, data_bits=32, parity="even", stop_bits=1))
    parity_index = 1 + 32
    bits[parity_index] = "1" if bits[parity_index] == "0" else "0"
    return "".join(bits)


def corrupt_two_bits(value):
    """The frame for `value` with two data bits flipped: it deserializes, wrong (A21)."""
    bits = list(rs232_serialize(value, data_bits=32, parity="even", stop_bits=1))
    for index in (1 + 7, 1 + 9):
        bits[index] = "1" if bits[index] == "0" else "0"
    bits = "".join(bits)
    return bits, rs232_deserialize(bits, data_bits=32, parity="even", stop_bits=1)


def stream(periods, frames, clock_steps=(), lead_in=LEAD_IN):
    """Queue items for a run: `lead_in` samples, then PPS periods of the given lengths.

    `frames` are (start sample, bits). `clock_steps` are (sample, seconds): from
    that sample on, the system clock reads that much more (a step of the PTP
    clock), which shows in the read times.
    """
    edges = [lead_in]
    for length in periods:
        edges.append(edges[-1] + length)
    total = edges[-1] + CHUNK  # the last edge closes the last period
    d0 = [0] * total
    d1 = [1] * total
    for edge in edges:
        d0[edge:edge + PPS_SAMPLES] = [1] * PPS_SAMPLES
    for start, bits in frames:
        for i, bit in enumerate(bits):
            d1[start + i * BIT_SIZE:start + (i + 1) * BIT_SIZE] = [int(bit)] * BIT_SIZE
    samples = [CURRENT_UA] * total

    items = []
    for begin in range(0, total, CHUNK):
        end = min(begin + CHUNK, total)
        read_time = FIRST + (end - lead_in) / SECOND + READ_LATENCY_S
        read_time += sum(step for at, step in clock_steps if end > at)
        items.append(((samples[begin:end], d0[begin:end], d1[begin:end]), read_time))
    return items


def silent_stream(samples):
    """Queue items for `samples` samples with no PPS edge on D0 and an idle D1."""
    items = []
    for begin in range(0, samples, CHUNK):
        n = min(CHUNK, samples - begin)
        read_time = FIRST + (begin + n) / SECOND + READ_LATENCY_S
        items.append((([CURRENT_UA] * n, [0] * n, [1] * n), read_time))
    return items


def normal_frames(seconds, lead_in=LEAD_IN):
    """One on-time frame per second, FIRST onwards."""
    return [frame(FIRST + k, lead_in=lead_in) for k in range(seconds)]


class _FakeDevice:
    """The collector's side of a `Device`: each chunk already holds (samples, D0, D1)."""

    def __init__(self, sample_rate_hz=100_000):
        self.sample_rate_hz = sample_rate_hz

    def decode(self, chunk):
        samples, d0, d1 = chunk
        return list(samples), list(d0), list(d1)


class _FakeQueue:
    def __init__(self, items):
        self._items = list(items)

    def get(self):
        return self._items.pop(0) if self._items else None

    def qsize(self):
        # The collector logs q.qsize() on every PPS edge (unconditional f-string).
        return len(self._items)


def _rows(path):
    """Parse the CSV into (second, offset_us, current_mA) rows."""
    rows = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        ts_str, cur_str = line.split(" ; ")
        second, offset = ts_str.split(".")
        rows.append((int(second), int(offset), float(cur_str)))
    return rows


@pytest.fixture
def run(tmp_path, caplog):
    """Run the collector on a stream; return the labels of the written seconds."""

    def run(items, lengths=None):
        """`lengths` maps a label to its period's samples when not 100 000."""
        out = tmp_path / "out.csv"
        with caplog.at_level(logging.INFO, logger="Data collector"):
            data_collector(str(out), RATE, _FakeDevice(), _FakeQueue(items))
        rows = _rows(out)
        labels = [second for second, _, _ in rows[::RATE]]
        # Every written second holds RATE rows under one label, spread over the
        # second by its period's length (ADR 0026): a nominal period on the
        # tenths of the second.
        assert len(rows) == RATE * len(labels)
        for k, label in enumerate(labels):
            block = rows[k * RATE:(k + 1) * RATE]
            assert [second for second, _, _ in block] == [label] * RATE
            n = (lengths or {}).get(label, SECOND)
            if n == SECOND:
                assert [offset for _, offset, _ in block] == [i * 100_000 for i in range(RATE)]
            else:
                assert [offset for _, offset, _ in block] == [
                    spread_offset(start, n) for start in bucket_starts(n, RATE)]
            assert [current for _, _, current in block] == pytest.approx([21.0] * RATE)
        return labels

    return run


def problems(caplog):
    """The collector's warnings and errors, but the detector's per-period ones."""
    return [record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING
            and not record.getMessage().startswith(("PPS period", "no pps after"))]


def test_normal_run_labels_each_period_from_its_edge(run, caplog):
    # The nominal path: the first on-time frame anchors, each later period is
    # one more, and every frame confirms its period. The partial period before
    # the first edge is not written.
    labels = run(stream([SECOND] * 4, normal_frames(4)))

    assert labels == [FIRST, FIRST + 1, FIRST + 2, FIRST + 3]
    assert f"FIRST Unix time found: {FIRST}" in caplog.messages
    assert [f"UNIX time (IN): {FIRST + k}" for k in (1, 2, 3)] == [
        m for m in caplog.messages if m.startswith("UNIX time (IN)")]
    assert problems(caplog) == []


def test_an_empty_read_changes_no_row(tmp_path, monkeypatch):
    # The PPK2 sent nothing for a while: before the first read, inside the
    # first frame (samples 5 300 to 37 115) and mid-period. Through the real
    # decoder, where it made up a sample of no current. The highest range (some
    # 2 A) makes one such sample show in the mean of its row.
    monkeypatch.setattr("ppk2.ppk2.EfficientSerial", lambda port, **kwargs: io.BytesIO())
    items = [(struct.pack(f"<{len(d0)}I", *(1000 | 4 << 14 | (a | b << 1) << 24 for a, b in zip(d0, d1))), t)
             for (_, d0, d1), t in stream([SECOND] * 2, normal_frames(2))]
    with_empty = list(items)
    for index in (200, 25, 0):
        with_empty.insert(index, (b"", items[index][1]))
    texts = []
    for name, reads in (("without", items), ("with", with_empty)):
        out = tmp_path / name
        api = PPK2_API("port")
        api.set_source_voltage(3300)  # without one, no sample decodes
        data_collector(str(out), RATE, Ppk2Device(api), _FakeQueue(reads))
        texts.append(out.read_text())
    assert [second for second, _, _ in _rows(tmp_path / "without")] == [FIRST] * RATE + [FIRST + 1] * RATE
    assert texts[1] == texts[0]


def test_frameless_period_keeps_its_own_label(run, caplog):
    # A20/A21: the sender skipped a second. The period is labelled from the PPS
    # count like any other; every later row keeps its right second.
    frames = [f for k, f in enumerate(normal_frames(5)) if k != 2]
    labels = run(stream([SECOND] * 5, frames))

    assert labels == [FIRST + k for k in range(5)]
    assert problems(caplog) == [f"second {FIRST + 2}: no Unix time frame"]


def test_late_frame_is_ignored(run, caplog):
    # The frame of FIRST+1 starts 0.9 s late and completes in the next period:
    # it is not that period's second, and it is not on time either.
    frames = [frame(FIRST), frame(FIRST + 1, delay=90_000),
              frame(FIRST + 2, delay=25_000), frame(FIRST + 3)]
    labels = run(stream([SECOND] * 4, frames))

    assert labels == [FIRST + k for k in range(4)]
    assert problems(caplog) == [
        f"second {FIRST + 1}: no Unix time frame",
        f"UNIX time (IN): {FIRST + 1} late in second {FIRST + 2}; ignored",
    ]
    assert f"UNIX time (IN): {FIRST + 2}" in caplog.messages


def test_late_first_frame_never_anchors(run, caplog):
    # A21's R1: the first frame started 1.85 s late and decoded two periods on.
    # The old gate anchored on it (two seconds early); it is not on time.
    frames = [frame(FIRST, delay=185_000), *normal_frames(6)[3:]]
    labels = run(stream([SECOND] * 6, frames))

    assert labels == [FIRST + 3, FIRST + 4, FIRST + 5]
    assert problems(caplog)[0].startswith(
        f"Ignoring first Unix time {FIRST} read at {FIRST + 2}.")
    assert f"FIRST Unix time found: {FIRST + 3}" in caplog.messages


def test_missed_pps_edge_splits_the_double_period_into_two_seconds(run, caplog):
    # No edge marks the second inside a double period (ADR 0015 amendment 5):
    # its first 100 000 samples are written under FIRST+2, the other 100 000
    # under FIRST+3, ten rows each on the tenths of the second, and the label
    # moves by two. The inner second's frame is a second frame, as before.
    labels = run(stream([SECOND, SECOND, 2 * SECOND, SECOND], normal_frames(5)))

    assert labels == [FIRST, FIRST + 1, FIRST + 2, FIRST + 3, FIRST + 4]
    assert problems(caplog) == [
        f"UNIX time (IN): {FIRST + 3} is a second frame in second {FIRST + 2}; ignored",
        f"missed PPS edge: a period of {2 * SECOND} samples; "
        f"split into seconds {FIRST + 2} and {FIRST + 3}",
    ]
    assert [r.levelno for r in caplog.records
            if r.getMessage().startswith("missed PPS edge")] == [logging.WARNING]


def test_corrupt_frame_leaves_the_labels(run, caplog):
    # A frame that fails parity, and one whose two bit errors still deserialize
    # (A21): neither moves a label.
    bits, wrong = corrupt_two_bits(FIRST + 3)
    frames = normal_frames(5)
    frames[1] = frame(FIRST + 1, bits=corrupt_parity(FIRST + 1))
    frames[3] = frame(FIRST + 3, bits=bits)
    labels = run(stream([SECOND] * 5, frames))

    assert labels == [FIRST + k for k in range(5)]
    reported = problems(caplog)
    assert reported[0] == f"second {FIRST + 1}: Unix time deserialize error; labels kept"
    assert reported[1].startswith(
        f"UNIX time (IN): {wrong} does not match second {FIRST + 3} (read at ")
    assert len(reported) == 2


def test_corrupt_first_frame_never_anchors(run, caplog):
    frames = normal_frames(4)
    frames[0] = frame(FIRST, bits=corrupt_parity(FIRST))
    labels = run(stream([SECOND] * 4, frames))

    assert labels == [FIRST + 1, FIRST + 2, FIRST + 3]
    assert "unable to find first unix time after 1 seconds, value deserialization error" \
        in caplog.messages


def test_three_agreeing_on_time_frames_resync_the_labels(run, caplog):
    # The clock steps by 5 s at FIRST+2's edge (a PTP step): the sender's frames
    # and the read times move together, so the frames are on time and off by +5.
    # The third agreeing period moves the labels from the next one on; rows
    # already written keep theirs.
    step_at = LEAD_IN + 2 * SECOND
    frames = normal_frames(2) + [frame(FIRST + k, value=FIRST + k + 5) for k in range(2, 7)]
    labels = run(stream([SECOND] * 7, frames, clock_steps=[(step_at, 5)]))

    assert labels == [FIRST, FIRST + 1, FIRST + 2, FIRST + 3, FIRST + 4,
                      FIRST + 10, FIRST + 11]
    assert f"labels resynced by +5 s from second {FIRST + 10}: " \
           f"3 consecutive on-time frames agree" in caplog.messages
    assert f"UNIX time (IN): {FIRST + 11}" in caplog.messages


def test_an_interrupted_agreement_does_not_resync(run, caplog):
    # Two agreeing periods, a frameless one, two more: the count restarts, so
    # no three consecutive periods agree.
    step_at = LEAD_IN + 2 * SECOND
    frames = normal_frames(2) + [frame(FIRST + k, value=FIRST + k + 5) for k in (2, 3, 5, 6)]
    labels = run(stream([SECOND] * 7, frames, clock_steps=[(step_at, 5)]))

    assert labels == [FIRST + k for k in range(7)]
    assert not [m for m in caplog.messages if m.startswith("labels resynced")]


def test_a_late_frame_beside_the_third_agreeing_one_does_not_resync(run, caplog):
    # From FIRST+2 the frames are on time and 5 s ahead. FIRST+4 also holds the
    # late frame of FIRST+3, before its own: not a single frame, so the count
    # restarts, and the labels move after FIRST+5 to FIRST+7 agree.
    step_at = LEAD_IN + 2 * SECOND
    frames = normal_frames(2) + [frame(FIRST + k, value=FIRST + k + 5) for k in (2, 3, 5, 6, 7, 8)]
    frames += [frame(FIRST + 4, value=FIRST + 3), frame(FIRST + 4, value=FIRST + 9, delay=50_000)]
    labels = run(stream([SECOND] * 9, frames, clock_steps=[(step_at, 5)]))

    assert labels == [FIRST + k for k in range(8)] + [FIRST + 13]
    assert [m for m in problems(caplog) if "late in second" in m or "second frame" in m] == [
        f"UNIX time (IN): {FIRST + 3} late in second {FIRST + 4}; ignored"]
    assert [m for m in caplog.messages if m.startswith("labels resynced")] == [
        f"labels resynced by +5 s from second {FIRST + 13}: 3 consecutive on-time frames agree"]


def test_on_time_frame_one_second_behind_counts_toward_a_resync(run, caplog):
    # Labels one second ahead: each frame equals its label minus one but is read
    # during its own second, so it is a drift, not a late frame (ADR 0015
    # amendment).
    step_at = LEAD_IN + 2 * SECOND
    frames = normal_frames(2) + [frame(FIRST + k, value=FIRST + k - 1) for k in range(2, 6)]
    labels = run(stream([SECOND] * 6, frames, clock_steps=[(step_at, -1)]))

    assert labels == [FIRST, FIRST + 1, FIRST + 2, FIRST + 3, FIRST + 4, FIRST + 4]
    assert f"labels resynced by -1 s from second {FIRST + 4}: " \
           f"3 consecutive on-time frames agree" in caplog.messages
    assert not [m for m in caplog.messages if "late in second" in m]


def test_leftover_first_frame_never_anchors(run, caplog):
    # A frame from a previous run's last second, read at the start of this one
    # (ADR 0013 addendum A24, in
    # docs/adr/0013-multi-driver-monitoring-architecture.md): its value lies
    # minutes back, so it is not on time, whatever its age.
    stale = FIRST - 520
    leftover = (100, rs232_serialize(stale, data_bits=32, parity="even", stop_bits=1))
    # It still occupies D1 when this run's first frame would go: the sender's
    # first frame here is FIRST + 1.
    frames = [leftover, *normal_frames(4)[1:]]
    labels = run(stream([SECOND] * 4, frames))

    assert labels == [FIRST + 1, FIRST + 2, FIRST + 3]
    assert problems(caplog)[0].startswith(f"Ignoring first Unix time {stale} read at ")


def test_first_frame_before_the_first_edge_anchors_the_next_period(run, caplog):
    # The run starts 0.7 s into a second, just before that second's frame (sent
    # 0.3 s late): it completes before any PPS edge, on time. It anchors, but the
    # partial period has no edge to start its offsets from: it is not written,
    # and the first edge opens its second + 1.
    lead_in = 70_000
    frames = [frame(FIRST - 1, delay=30_300, lead_in=lead_in),
              *normal_frames(3, lead_in=lead_in)]
    labels = run(stream([SECOND] * 3, frames, lead_in=lead_in))

    assert labels == [FIRST, FIRST + 1, FIRST + 2]
    assert (f"FIRST Unix time found: {FIRST - 1} (before the first PPS edge: "
            f"that partial second is not written)") in caplog.messages
    assert f"UNIX time (IN): {FIRST}" in caplog.messages
    assert problems(caplog) == []


def test_duplicate_frame_is_ignored(run, caplog):
    frames = normal_frames(4) + [frame(FIRST + 1, delay=50_000)]
    labels = run(stream([SECOND] * 4, frames))

    assert labels == [FIRST + k for k in range(4)]
    assert problems(caplog) == [
        f"UNIX time (IN): {FIRST + 1} is a second frame in second {FIRST + 1}; ignored"]


@pytest.mark.parametrize("rate", [50_000, 200_000])
def test_refuses_a_device_that_declares_another_rate(tmp_path, caplog, rate):
    # ADR 0013: the D1 bit size and the PPS period assume
    # 100 000 samples/s, so another rate would be stamped wrongly without
    # any error. The device is refused before any output is opened or any
    # chunk decoded.
    out = tmp_path / "out.csv"
    q = _FakeQueue(stream([SECOND], normal_frames(1)))
    queued = len(q._items)
    with caplog.at_level(logging.ERROR, logger="Data collector"), \
            pytest.raises(SystemExit) as exc:
        data_collector(str(out), 10, _FakeDevice(sample_rate_hz=rate), q)

    assert exc.value.code == 1
    assert f"Unsupported device sample rate {rate} Hz" in caplog.text
    assert not out.exists()
    assert len(q._items) == queued


def test_an_output_that_fails_to_open_leaves_process_pid(tmp_path, monkeypatch, caplog):
    # process.pid is monitor.py's: a standalone run removes it on the
    # collector's end, and inside a hold it is the hold's, which --stop, the
    # service and the startup guard still need while the hold owns the unit.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "process.pid").write_text("4242")
    q = _FakeQueue(stream([SECOND], normal_frames(1)))
    with caplog.at_level(logging.ERROR, logger="Data collector"), \
            pytest.raises(SystemExit) as exc:
        data_collector(str(tmp_path / "missing" / "out.csv"), 10, _FakeDevice(), q)

    assert exc.value.code == 1
    assert "Unable to open monitoring output" in caplog.text
    assert (tmp_path / "process.pid").read_text() == "4242"


def test_a_stream_without_a_pps_edge_ends_the_collector(tmp_path, caplog):
    # A19, A23: with no edge on D0 a run wrote no row, logged about 380 lines a
    # second and ended as a success. Past NO_PPS_TIMEOUT_S of samples without an
    # edge it ends with NO_PPS_EXIT_CODE, which monitor.py reports; the rest of
    # the queue is never decoded.
    out = tmp_path / "out.csv"
    items = silent_stream(NO_PPS_LIMIT + 2 * SECOND)
    q = _FakeQueue(items)
    with caplog.at_level(logging.INFO, logger="Data collector"), \
            pytest.raises(SystemExit) as exc:
        data_collector(str(out), RATE, _FakeDevice(), q)

    assert exc.value.code == NO_PPS_EXIT_CODE
    assert out.read_text() == ""
    # Ended by the chunk that took the count past the limit.
    assert len(items) - len(q._items) == NO_PPS_LIMIT // CHUNK + 1
    assert [m for m in caplog.messages if m.startswith("no pps after")] == [
        f"no pps after {100_050 + k * SECOND} samples" for k in range(NO_PPS_TIMEOUT_S - 1)]
    assert caplog.messages.count(NO_PPS_END) == 1


def test_a_pps_lost_mid_run_ends_the_collector_and_keeps_its_rows(tmp_path, caplog):
    # Two labelled seconds, then the PPS stops: what was written stays, and the
    # run ends as at a start without a PPS, not silently.
    out = tmp_path / "out.csv"
    q = _FakeQueue(stream([SECOND, SECOND, NO_PPS_LIMIT + 2 * SECOND], normal_frames(14)))
    with caplog.at_level(logging.INFO, logger="Data collector"), \
            pytest.raises(SystemExit) as exc:
        data_collector(str(out), RATE, _FakeDevice(), q)

    assert exc.value.code == NO_PPS_EXIT_CODE
    rows = _rows(out)
    assert [second for second, _, _ in rows] == [FIRST] * RATE + [FIRST + 1] * RATE
    assert caplog.messages.count(NO_PPS_END) == 1


def test_a_gap_of_the_limit_does_not_end_the_run(run, caplog):
    # A period of exactly NO_PPS_TIMEOUT_S seconds is still a missed edge, as
    # before: its seconds are dropped, the labels keep counting, the run goes on.
    labels = run(stream([SECOND, NO_PPS_LIMIT, SECOND], normal_frames(12)))

    assert labels == [FIRST, FIRST + NO_PPS_TIMEOUT_S + 1]
    assert (f"missed PPS edge: a period of {NO_PPS_LIMIT} samples; "
            f"seconds {FIRST + 1} to {FIRST + NO_PPS_TIMEOUT_S} dropped") in caplog.messages
    assert NO_PPS_END not in caplog.messages


# A period off its nominal length (ADR 0015 amendment 4): once anchored, a period
# more than 500 samples off 100 000 is not one second's rows. A spurious edge
# used to split a second into two periods, each spread over a whole second, one
# label written twice and its timestamps going backwards.

OFF_LENGTH = "PPS period off its length"


def off_length_errors(caplog):
    """The new error's messages, each checked to be logged at ERROR."""
    records = [r for r in caplog.records if r.getMessage().startswith(OFF_LENGTH)]
    assert [r.levelno for r in records] == [logging.ERROR] * len(records)
    return [r.getMessage() for r in records]


def off_length(samples, label):
    return f"PPS period off its length: {samples} samples, not 100000 +- 500; second {label} dropped"


def frames_at_edges(periods, values, lead_in=LEAD_IN):
    """One frame per period, FRAME_DELAY samples after its real opening edge."""
    starts = [lead_in]
    for length in periods[:-1]:
        starts.append(starts[-1] + length)
    return [(start + FRAME_DELAY,
             rs232_serialize(value, data_bits=32, parity="even", stop_bits=1))
            for start, value in zip(starts, values)]


def assert_strictly_increasing(path):
    stamps = [(second, offset) for second, offset, _ in _rows(path)]
    assert stamps, "no row written"
    assert all(a < b for a, b in zip(stamps, stamps[1:])), stamps


# The cuts of FIRST+2's period by its spurious edges, the labels the fragments
# close under, and the fragments without a frame (the frame of FIRST+2 is sent
# 300 samples after the real edge and lasts 35 bits of 909 samples).
SPLITS = {
    "1pct": ([1_000, 99_000], [2, 2], [2]),
    "49pct": ([49_000, 51_000], [2, 2], [2]),
    "51pct": ([51_000, 49_000], [2, 3], [3]),
    "99pct": ([99_000, 1_000], [2, 3], [3]),
    "two-edges": ([30_000, 40_000, 30_000], [2, 2, 3], [2, 3]),
}


@pytest.mark.parametrize(("cuts", "fragment_labels", "frameless"), list(SPLITS.values()),
                         ids=list(SPLITS))
def test_a_spurious_edge_drops_the_split_second(run, caplog, tmp_path, cuts, fragment_labels,
                                                frameless):
    # The split second's rows are absent (a one-second gap in the labels), every
    # other second keeps its label and its ten rows, no label is written twice,
    # and the timestamps never go back.
    labels = run(stream([SECOND, SECOND, *cuts, SECOND, SECOND], normal_frames(5)))

    assert labels == [FIRST, FIRST + 1, FIRST + 3, FIRST + 4]
    assert_strictly_increasing(tmp_path / "out.csv")
    assert off_length_errors(caplog) == [
        off_length(n, FIRST + k) for n, k in zip(cuts, fragment_labels)]
    # The frames are judged as before: FIRST+2's confirms the fragment it ends in.
    assert problems(caplog) == [f"second {FIRST + k}: no Unix time frame" for k in frameless]
    assert f"UNIX time (IN): {FIRST + 2}" in caplog.messages
    assert not [m for m in caplog.messages if m.startswith("missed PPS edge")]


def marked_stream(periods, frames, currents, lead_in=LEAD_IN):
    """`stream()` with the current constant per period: `currents` are in uA, the
    lead-in's first, then one per period, the last also after the last edge."""
    items = stream(periods, frames, lead_in=lead_in)
    per_sample = [currents[0]] * lead_in
    for k, length in enumerate(periods):
        per_sample += [currents[k + 1]] * length
    marked = []
    begin = 0
    for (samples, d0, d1), read_time in items:
        values = per_sample[begin:begin + len(samples)]
        values += [currents[-1]] * (len(samples) - len(values))
        marked.append(((values, d0, d1), read_time))
        begin += len(samples)
    return marked


def test_a_split_seconds_samples_reach_no_written_row(caplog, tmp_path):
    # Each period carries its own current. The two fragments of FIRST+2 are
    # dropped, and no row of the seconds around them averages any of their
    # samples: every written row is exactly its own period's current, in mA.
    periods = [SECOND, SECOND, 49_000, 51_000, SECOND, SECOND]
    currents = [1_000.0, 11_000.0, 12_000.0, 90_000.0, 95_000.0, 13_000.0, 14_000.0]
    out = tmp_path / "out.csv"
    with caplog.at_level(logging.INFO, logger="Data collector"):
        data_collector(str(out), RATE, _FakeDevice(),
                       _FakeQueue(marked_stream(periods, normal_frames(5), currents)))

    rows = _rows(out)
    expected = [(FIRST + k, i * 100_000, current) for k, current in
                [(0, 11.0), (1, 12.0), (3, 13.0), (4, 14.0)] for i in range(RATE)]
    assert rows == expected
    assert off_length_errors(caplog) == [off_length(49_000, FIRST + 2),
                                         off_length(51_000, FIRST + 2)]


@pytest.mark.parametrize("gap", [130_000, 149_000])
def test_a_gap_rounding_to_one_second_is_dropped(run, caplog, tmp_path, gap):
    # Under the no-PPS limit and short of a missed edge: not one second's rows.
    # Its samples count on, so the next periods keep their labels.
    periods = [SECOND, SECOND, gap, SECOND, SECOND]
    values = [FIRST + k for k in range(5)]
    labels = run(stream(periods, frames_at_edges(periods, values)))

    assert labels == [FIRST, FIRST + 1, FIRST + 3, FIRST + 4]
    assert_strictly_increasing(tmp_path / "out.csv")
    assert off_length_errors(caplog) == [off_length(gap, FIRST + 2)]
    assert problems(caplog) == []
    assert not [m for m in caplog.messages if m.startswith("missed PPS edge")]
    assert NO_PPS_END not in caplog.messages


def test_a_short_period_moving_the_count_by_two_is_a_missed_edge(run, caplog, tmp_path):
    # After a 130 000-sample gap (dropped, 0.3 s ahead), a period of 140 000
    # samples, under two nominal ones, moves the count from FIRST+3 to FIRST+5:
    # a missed edge, logged as such only, not as a period off its length.
    periods = [SECOND, SECOND, 130_000, 140_000, SECOND, SECOND]
    values = [FIRST, FIRST + 1, FIRST + 2, FIRST + 3, FIRST + 5, FIRST + 6]
    labels = run(stream(periods, frames_at_edges(periods, values)))

    assert labels == [FIRST, FIRST + 1, FIRST + 5, FIRST + 6]
    assert_strictly_increasing(tmp_path / "out.csv")
    assert off_length_errors(caplog) == [off_length(130_000, FIRST + 2)]
    assert problems(caplog) == [
        f"missed PPS edge: a period of 140000 samples; seconds {FIRST + 3} to {FIRST + 4} dropped"]


def test_periods_just_past_the_bound_are_dropped(run, caplog, tmp_path):
    periods = [SECOND, 99_499, 100_501, SECOND]
    values = [FIRST + k for k in range(4)]
    labels = run(stream(periods, frames_at_edges(periods, values)))

    assert labels == [FIRST, FIRST + 3]
    assert off_length_errors(caplog) == [off_length(99_499, FIRST + 1),
                                         off_length(100_501, FIRST + 2)]
    assert problems(caplog) == []


UNANCHORED = "the anchor's period is off its length: waiting for another on-time Unix time frame"


def first_found(caplog):
    return [m for m in caplog.messages if m.startswith("FIRST Unix time found")]


def test_a_spurious_first_edge_after_a_pre_edge_anchor_anchors_again(run, caplog, tmp_path):
    # T's frame completes before any edge (a pre-edge anchor on T + 1 = FIRST);
    # the first edge seen is a spurious one at T + 0.4, 60 000 samples before
    # FIRST's real edge. The period it opens is the anchor's own and off: the
    # anchor goes, FIRST's frame anchors again, and every real second keeps its
    # label (counted from the spurious edge, FIRST would be labelled FIRST + 1).
    lead_in = 70_000          # the run starts at T - 0.3
    real = lead_in + 60_000   # FIRST's real edge, in samples
    frames = [frame(FIRST - 1, lead_in=real), *normal_frames(4, lead_in=real)]
    # Read times: the first edge of the stream (the spurious one) is at T + 0.4.
    items = stream([60_000, SECOND, SECOND, SECOND, SECOND], frames, lead_in=lead_in,
                   clock_steps=[(0, -0.6)])
    labels = run(items)

    assert labels == [FIRST, FIRST + 1, FIRST + 2, FIRST + 3]
    assert_strictly_increasing(tmp_path / "out.csv")
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
        off_length(60_000, FIRST), UNANCHORED]
    assert first_found(caplog) == [
        f"FIRST Unix time found: {FIRST - 1} (before the first PPS edge: "
        f"that partial second is not written)",
        f"FIRST Unix time found: {FIRST}"]


def test_a_first_frame_in_a_spurious_fragment_anchors_again(run, caplog, tmp_path):
    # The sender runs 0.2 s late. A spurious edge half a second before FIRST's
    # real edge opens a 50 001-sample fragment, and the frame of FIRST - 1 ends
    # inside it, on time: it anchors there. Counted from that edge, the clean
    # 99 998-sample periods after it round to FIRST twice; the fragment is the
    # anchor's own period and off, so the anchor goes and FIRST's frame anchors
    # again.
    lead_in = 40_000
    periods = [50_001] + [99_998] * 5
    real = lead_in + 50_001
    starts = [real - 99_998] + [real + k * 99_998 for k in range(5)]
    frames = [(start + 20_000,
               rs232_serialize(FIRST - 1 + k, data_bits=32, parity="even", stop_bits=1))
              for k, start in enumerate(starts)]
    labels = run(stream(periods, frames, lead_in=lead_in, clock_steps=[(0, -0.50001)]),
                 lengths={FIRST + k: 99_998 for k in range(5)})

    assert labels == [FIRST + k for k in range(5)]
    assert_strictly_increasing(tmp_path / "out.csv")
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
        off_length(50_001, FIRST - 1), UNANCHORED]
    assert first_found(caplog) == [f"FIRST Unix time found: {FIRST - 1}",
                                   f"FIRST Unix time found: {FIRST}"]


def test_a_split_period_holding_the_third_agreeing_frame_never_resyncs(run, caplog, tmp_path):
    # The clock steps back 1 s at FIRST+2's edge: from there each frame is on
    # time and one second behind its label. FIRST+2 and FIRST+3 agree; FIRST+4
    # is split 40 000 / 59 998 and its first fragment holds the third such
    # frame: dropped, it resets the streak, no resync. FIRST+5 to FIRST+7 agree
    # again: the labels move by -1 after FIRST+7, nothing written under it.
    step_at = LEAD_IN + 2 * SECOND
    periods = [SECOND] * 4 + [40_000, 59_998] + [SECOND] * 3
    frames = normal_frames(2) + [frame(FIRST + k, value=FIRST + k - 1) for k in range(2, 8)]
    labels = run(stream(periods, frames, clock_steps=[(step_at, -1)]))

    assert labels == [FIRST, FIRST + 1, FIRST + 2, FIRST + 3, FIRST + 5, FIRST + 6, FIRST + 7]
    assert_strictly_increasing(tmp_path / "out.csv")
    assert off_length_errors(caplog) == [off_length(40_000, FIRST + 4),
                                         off_length(59_998, FIRST + 4)]
    assert [m for m in caplog.messages if m.startswith("labels resynced")] == [
        f"labels resynced by -1 s from second {FIRST + 7}: 3 consecutive on-time frames agree"]
    assert UNANCHORED not in caplog.messages


def test_bench_and_ptp_transient_periods_are_written_as_before(run, caplog, tmp_path):
    # The benches' normal range (99 996 to 100 004), PTP transients (99 759 to
    # 100 089) and the bound itself (99 500, 100 500): every second written.
    periods = [99_996, 100_004, 99_759, 100_089, 99_500, 100_500, 99_996, 100_004]
    values = [FIRST + k for k in range(len(periods))]
    labels = run(stream(periods, frames_at_edges(periods, values)),
                 lengths=dict(zip(values, periods)))

    assert labels == values
    assert_strictly_increasing(tmp_path / "out.csv")
    assert off_length_errors(caplog) == []
    assert problems(caplog) == []


# ADR 0026: the PPS edges bound the second and a written period's N samples are
# spread over it, N rows at the full rate, min(R, N) at a reduced rate R.

FULL_RATE = 100_000
SPREAD_PERIODS = [SECOND, 99_996, 100_002, 99_500, 100_500, SECOND, 99_996]


def sample_value(k):
    """The current of the stream's k-th sample, in uA: no two neighbours alike."""
    return 1_000.0 + (k % 9_973) * 1.5 + (k % 7) * 0.0625


def valued_stream(periods, frames, lead_in=LEAD_IN):
    """`stream()` with sample k carrying `sample_value(k)`."""
    valued = []
    begin = 0
    for (samples, d0, d1), read_time in stream(periods, frames, lead_in=lead_in):
        end = begin + len(samples)
        valued.append((([sample_value(k) for k in range(begin, end)], d0, d1), read_time))
        begin = end
    return valued


@pytest.mark.parametrize("rate", [FULL_RATE, 99_999, 1000, 10, 7])
def test_each_period_is_spread_over_its_second(caplog, tmp_path, rate):
    # Every period opens on its PPS edge's sample and closes before the next
    # edge. Each is written under the same label as before (one per second,
    # contiguous), its rows the rule's for its own samples, the next label
    # starting at .000000 and no row at or past 1 000 000 us.
    periods = SPREAD_PERIODS
    values = [FIRST + k for k in range(len(periods))]
    out = tmp_path / "out.csv"
    with caplog.at_level(logging.INFO, logger="Data collector"):
        data_collector(str(out), rate, _FakeDevice(),
                       _FakeQueue(valued_stream(periods, frames_at_edges(periods, values))))

    edges = [LEAD_IN]
    for length in periods:
        edges.append(edges[-1] + length)
    expected = []
    for label, n, edge in zip(values, periods, edges):
        expected += spread_lines(label, [sample_value(k) for k in range(edge, edge + n)], rate)
    # The file sink ends each line with " \n" (its unchanged format). Compared
    # line by line through first_difference: pytest's own report of a failing
    # `==` between these 700 000 lines would take hours on CI.
    assert first_difference(out.read_text().split("\n"),
                            [f"{line} " for line in expected] + [""]) is None

    rows = _rows(out)
    per_label = {}
    for second, offset, _ in rows:
        per_label.setdefault(second, []).append(offset)
    assert list(per_label) == values
    assert [len(per_label[label]) for label in values] == [
        n if rate == FULL_RATE else min(rate, n) for n in periods]
    for label in values:
        offsets = per_label[label]
        assert offsets[0] == 0
        assert all(a < b for a, b in zip(offsets, offsets[1:]))
        assert offsets[-1] < 1_000_000
    assert_strictly_increasing(out)
    assert off_length_errors(caplog) == []
    assert problems(caplog) == []


def test_full_rate_rows_close_each_second(tmp_path, caplog):
    # Literal values: 99 996 samples end at 999 990 us (the old 10 us grid left
    # a 50 us gap before the next edge), 100 002 also end at 999 990 (the old
    # code merged the first two pairs), and a nominal period keeps the 10 us grid.
    periods = [SECOND, 99_996, 100_002, SECOND]
    values = [FIRST + k for k in range(len(periods))]
    out = tmp_path / "out.csv"
    with caplog.at_level(logging.INFO, logger="Data collector"):
        data_collector(str(out), FULL_RATE, _FakeDevice(),
                       _FakeQueue(valued_stream(periods, frames_at_edges(periods, values))))

    rows = _rows(out)
    per_label = {}
    for second, offset, _ in rows:
        per_label.setdefault(second, []).append(offset)
    assert [len(per_label[label]) for label in values] == periods
    assert first_difference(per_label[FIRST], range(0, 1_000_000, 10)) is None
    assert first_difference(per_label[FIRST + 3], range(0, 1_000_000, 10)) is None
    assert per_label[FIRST + 1][:3] == [0, 10, 20]
    assert per_label[FIRST + 1][-3:] == [999_970, 999_980, 999_990]
    assert per_label[FIRST + 2][-3:] == [999_970, 999_980, 999_990]
    # Mid-second, each period's own N sets the offsets: half of 99 996 samples
    # (49 998) and of 100 002 (50 001) at exactly .500000, the 10 us grid's
    # sample 50 000 elsewhere (500 020 and 499 990).
    assert per_label[FIRST + 1][49_998] == 500_000
    assert per_label[FIRST + 1][50_000] == 500_020
    assert per_label[FIRST + 2][50_001] == 500_000
    assert per_label[FIRST + 2][50_000] == 499_990
    # The 100 002-sample period: its first rows are single samples, not pairs.
    edge = LEAD_IN + SECOND + 99_996
    assert [current for second, _, current in rows if second == FIRST + 2][:2] == [
        float(f"{sample_value(edge) / 1000:.4f}"), float(f"{sample_value(edge + 1) / 1000:.4f}")]


# ADR 0026 amendment 1: the rows of a period are built only when it is written.
# A period the labeller drops (before the anchor, off its length, spanning a
# missed edge, up to ~10**6 samples for a PPS lost for several seconds) writes
# nothing and the row builder is never asked for it; written periods' rows are
# unchanged. The labeller's own errors for dropped periods are still logged.

dc_module = importlib.import_module("data_collector.data_collector")
LONG_GAP = NO_PPS_LIMIT - 1_000  # 9.99 s without an edge: under the no-PPS limit


@pytest.fixture
def row_builds(monkeypatch):
    """The lengths of the periods the collector asks the row builder for, in order."""
    real = dc_module.average_second_rows
    calls = []

    def spy(one_sec_samples, samples_per_sec):
        calls.append(len(one_sec_samples))
        return real(one_sec_samples, samples_per_sec)

    monkeypatch.setattr(dc_module, "average_second_rows", spy)
    return calls


def missed_edge(samples, first, last):
    return f"missed PPS edge: a period of {samples} samples; seconds {first} to {last} dropped"


# name: (the stream's periods; {period index: the second of the frame sent
# FRAME_DELAY samples after its opening edge, as an offset from FIRST}; {index of
# a written period: its label's offset from FIRST}; the ERROR messages logged).
DROPS = {
    "split-second": ([SECOND, 99_996, 49_000, 51_000, 100_002],
                     {0: 0, 1: 1, 2: 2, 4: 3},
                     {0: 0, 1: 1, 4: 3},
                     [off_length(49_000, FIRST + 2), off_length(51_000, FIRST + 2)]),
    "off-bound": ([SECOND, 99_996, 100_501, 100_002],
                  {0: 0, 1: 1, 2: 2, 3: 3},
                  {0: 0, 1: 1, 3: 3},
                  [off_length(100_501, FIRST + 2)]),
    # Missed edges not split (ADR 0015 amendment 5): halves of 124 500 samples,
    # or two edges missed.
    "missed-edge-off-halves": ([SECOND, 99_996, 249_000, 100_002],
                               {0: 0, 1: 1, 2: 2, 3: 4},
                               {0: 0, 1: 1, 3: 4},
                               [missed_edge(249_000, FIRST + 2, FIRST + 3)]),
    "missed-two-edges": ([SECOND, 99_996, 3 * SECOND, 100_002],
                         {0: 0, 1: 1, 2: 2, 3: 5},
                         {0: 0, 1: 1, 3: 5},
                         [missed_edge(3 * SECOND, FIRST + 2, FIRST + 4)]),
    # The first half 99 499 samples, one past the bound.
    "missed-edge-first-half-off": ([SECOND, 99_996, 198_999, 100_002],
                                   {0: 0, 1: 1, 2: 2, 3: 4},
                                   {0: 0, 1: 1, 3: 4},
                                   [missed_edge(198_999, FIRST + 2, FIRST + 3)]),
    # Halves of 100 500 samples, but 0.494 period ahead after a gap: the count
    # moves by three, FIRST+3 to FIRST+6. FIRST+6 opens 5.504 s in: no frame
    # can be on time and match it, so it is sent none.
    "missed-edge-count-by-three": ([SECOND, 99_996, 149_400, 201_000, 100_002],
                                   {0: 0, 1: 1, 2: 2, 3: 3},
                                   {0: 0, 1: 1, 4: 6},
                                   [off_length(149_400, FIRST + 2),
                                    missed_edge(201_000, FIRST + 3, FIRST + 5)]),
    "pps-lost-for-seconds": ([SECOND, 99_996, LONG_GAP, 100_002],
                             {0: 0, 1: 1, 2: 2, 3: 12},
                             {0: 0, 1: 1, 3: 12},
                             [missed_edge(LONG_GAP, FIRST + 2, FIRST + 11)]),
    # Dropped at the end of the run: the sentinel follows the closing edge.
    "split-at-the-end": ([SECOND, 99_996, 49_000, 51_000],
                         {0: 0, 1: 1, 2: 2},
                         {0: 0, 1: 1},
                         [off_length(49_000, FIRST + 2), off_length(51_000, FIRST + 2)]),
    "off-bound-at-the-end": ([SECOND, 99_996, 99_499],
                             {0: 0, 1: 1, 2: 2},
                             {0: 0, 1: 1},
                             [off_length(99_499, FIRST + 2)]),
    "missed-edge-off-halves-at-the-end": ([SECOND, 99_996, 201_001],
                                          {0: 0, 1: 1, 2: 2},
                                          {0: 0, 1: 1},
                                          [missed_edge(201_001, FIRST + 2, FIRST + 3)]),
}


def edges_of(periods, lead_in=LEAD_IN):
    edges = [lead_in]
    for length in periods:
        edges.append(edges[-1] + length)
    return edges


def drop_case(name):
    periods, frame_at, written, errors = DROPS[name]
    edges = edges_of(periods)
    frames = [(edges[index] + FRAME_DELAY,
               rs232_serialize(FIRST + value, data_bits=32, parity="even", stop_bits=1))
              for index, value in frame_at.items()]
    return periods, frames, {index: FIRST + k for index, k in written.items()}, errors


def run_collector(tmp_path, caplog, rate, items):
    out = tmp_path / "out.csv"
    with caplog.at_level(logging.INFO, logger="Data collector"):
        data_collector(str(out), rate, _FakeDevice(), _FakeQueue(items))
    return out


def error_messages(caplog):
    """The ERROR messages but the detector's per-100 000-samples `no pps after`."""
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR
            and not r.getMessage().startswith("no pps after")]


def traced_sample_type():
    """A float type counting the uses a row makes of a sample, whatever builds it.

    A row per sample divides the sample (`sample / 1000`); a bucket's mean reads
    each sample's exact ratio (`as_integer_ratio`, as `exact_mean` and
    `statistics.mean` do). Any other use is a plain float's.
    """

    class Traced(float):
        uses = 0

        def __truediv__(self, other):
            type(self).uses += 1
            return float(self) / other

        def as_integer_ratio(self):
            type(self).uses += 1
            return float(self).as_integer_ratio()

    return Traced


def traced_stream(periods, frames, written):
    """`valued_stream()` with the samples no written period holds traced.

    Returns the items, the type of those samples (before the first edge, in a
    dropped period, after the last edge) and the type of the written period
    FIRST+1's, a control that a row build shows in the count.
    """
    assert 1 in written
    dropped_type, control_type = traced_sample_type(), traced_sample_type()
    kinds = [dropped_type] * LEAD_IN
    for index, length in enumerate(periods):
        kinds += [control_type if index == 1 else float if index in written
                  else dropped_type] * length
    kinds += [dropped_type] * CHUNK
    items = []
    begin = 0
    for (samples, d0, d1), read_time in valued_stream(periods, frames):
        traced = [kind(value) for kind, value in zip(kinds[begin:begin + len(samples)], samples)]
        items.append(((traced, d0, d1), read_time))
        begin += len(samples)
    assert begin == len(kinds)
    return items, dropped_type, control_type


@pytest.mark.parametrize("rate", [FULL_RATE, 7])
@pytest.mark.parametrize("name", list(DROPS))
def test_a_dropped_period_builds_no_row(tmp_path, caplog, row_builds, name, rate):
    # Each period carries its own samples: the written ones are exactly the
    # rule's lines from their own samples, under their labels, and nothing of a
    # dropped period reaches the file or the row builder. The spy sees
    # `average_second_rows` only; the traced samples see any other path that
    # makes rows of a dropped period's samples.
    periods, frames, written, errors = drop_case(name)
    items, dropped_type, control_type = traced_stream(periods, frames, written)
    out = run_collector(tmp_path, caplog, rate, items)

    assert dropped_type.uses == 0
    assert control_type.uses > 0
    edges = edges_of(periods)
    expected = []
    for index, label in written.items():
        expected += spread_lines(label, [sample_value(k) for k in
                                         range(edges[index], edges[index + 1])], rate)
    assert first_difference(out.read_text().split("\n"),
                            [f"{line} " for line in expected] + [""]) is None
    assert row_builds == [periods[index] for index in written]
    assert error_messages(caplog) == errors


def test_written_rows_keep_their_labels_around_a_dropped_period(tmp_path, caplog, row_builds):
    # Negative case: one period dropped between two written ones changes
    # neither, whatever its length; the run goes on.
    periods = [99_996, 100_002, LONG_GAP, 100_004, 99_998]
    values = [FIRST, FIRST + 1, FIRST + 2, FIRST + 12, FIRST + 13]
    frames = frames_at_edges(periods, values)
    out = run_collector(tmp_path, caplog, FULL_RATE, valued_stream(periods, frames))

    rows = _rows(out)
    per_label = {}
    for second, offset, _ in rows:
        per_label.setdefault(second, []).append(offset)
    assert list(per_label) == [FIRST, FIRST + 1, FIRST + 12, FIRST + 13]
    assert [len(per_label[label]) for label in per_label] == [99_996, 100_002, 100_004, 99_998]
    for label in per_label:
        assert per_label[label][0] == 0
        assert per_label[label][-1] == 999_990
    # The written period right after the gap starts on its own edge's sample.
    after = LEAD_IN + 99_996 + 100_002 + LONG_GAP
    first_after = [current for second, _, current in rows if second == FIRST + 12][:2]
    assert first_after == [float(f"{sample_value(after) / 1000:.4f}"),
                           float(f"{sample_value(after + 1) / 1000:.4f}")]
    assert_strictly_increasing(out)
    assert row_builds == [99_996, 100_002, 100_004, 99_998]
    assert error_messages(caplog) == [missed_edge(LONG_GAP, FIRST + 2, FIRST + 11)]
    assert NO_PPS_END not in caplog.messages


@pytest.mark.parametrize("rate", [FULL_RATE, 99_999, 5_000])
def test_the_partial_period_before_the_first_edge_is_not_built(tmp_path, caplog, row_builds,
                                                               rate):
    # Its 5 000 samples were spread, then dropped; now they are only dropped.
    out = run_collector(tmp_path, caplog, rate, stream([SECOND] * 3, normal_frames(3)))

    assert [second for second, _, _ in _rows(out)][::min(rate, SECOND)] == [
        FIRST, FIRST + 1, FIRST + 2]
    assert row_builds == [SECOND] * 3
    assert error_messages(caplog) == []


def test_a_period_before_the_anchor_is_not_built(tmp_path, caplog, row_builds):
    # The first frame fails parity: FIRST's period closes before any anchor.
    frames = normal_frames(4)
    frames[0] = frame(FIRST, bits=corrupt_parity(FIRST))
    out = run_collector(tmp_path, caplog, RATE, stream([SECOND] * 4, frames))

    assert [second for second, _, _ in _rows(out)][::RATE] == [FIRST + 1, FIRST + 2, FIRST + 3]
    assert row_builds == [SECOND] * 3


@pytest.mark.parametrize("name", ["split-second", "missed-edge-off-halves", "missed-two-edges",
                                  "missed-edge-count-by-three", "pps-lost-for-seconds"])
def test_dropped_periods_rows_are_never_built_at_a_reduced_rate(tmp_path, caplog, row_builds,
                                                                 name):
    # The labels and ten rows of each written second, through the `run`-like
    # checks of a nominal output, at the rate of the earlier tests.
    periods, frames, written, errors = drop_case(name)
    out = run_collector(tmp_path, caplog, RATE, stream(periods, frames))

    rows = _rows(out)
    assert [second for second, _, _ in rows] == [
        label for label in written.values() for _ in range(RATE)]
    assert row_builds == [periods[index] for index in written]
    assert error_messages(caplog) == errors


# ADR 0015 amendment 5: once anchored, a period over which the PPS count moves by
# exactly two, its halves (n // 2 and n - n // 2 samples) each within 500 samples
# of 100 000, is written as two seconds: its first n // 2 samples under its label
# s, the others under s + 1, each half spread over its own second as any period
# is (ADR 0026), the row builder asked once per half, never for the whole period.
# The split is logged as a WARNING; the detector's `no pps after` ERROR inside
# the long period stays.

def split_warning(samples, first):
    return (f"missed PPS edge: a period of {samples} samples; "
            f"split into seconds {first} and {first + 1}")


def missed_edge_warnings(caplog):
    """(level, message) of each `missed PPS edge` record."""
    return [(r.levelno, r.getMessage()) for r in caplog.records
            if r.getMessage().startswith("missed PPS edge")]


# name: (the stream's periods; {period index: the second of the frame sent
# FRAME_DELAY samples after its opening edge, as an offset from FIRST}; {index of
# a written period: (its label's offset from FIRST, the seconds it is written
# as)}).
MISSED_EDGE_SPLITS = {
    "double": ([SECOND, 99_996, 200_000, 100_002],
               {0: 0, 1: 1, 2: 2, 3: 4},
               {0: (0, 1), 1: (1, 1), 2: (2, 2), 3: (4, 1)}),
    # Halves of 100 000 and 100 001 samples: the first is the shorter.
    "odd": ([SECOND, 99_996, 200_001, 100_002],
            {0: 0, 1: 1, 2: 2, 3: 4},
            {0: (0, 1), 1: (1, 1), 2: (2, 2), 3: (4, 1)}),
    # The bounds: halves of 99 500 and of 100 500 samples.
    "lower-bound": ([SECOND, 99_996, 199_000, 100_002],
                    {0: 0, 1: 1, 2: 2, 3: 4},
                    {0: (0, 1), 1: (1, 1), 2: (2, 2), 3: (4, 1)}),
    "upper-bound": ([SECOND, 99_996, 201_000, 100_002],
                    {0: 0, 1: 1, 2: 2, 3: 4},
                    {0: (0, 1), 1: (1, 1), 2: (2, 2), 3: (4, 1)}),
    # The anchor's own period: the anchor is kept.
    "anchors-period": ([200_001, SECOND, 99_996],
                       {0: 0, 1: 2, 2: 3},
                       {0: (0, 2), 1: (2, 1), 2: (3, 1)}),
    # Two splits in a row.
    "two-in-a-row": ([SECOND, 200_000, 199_998, SECOND],
                     {0: 0, 1: 1, 2: 3, 3: 5},
                     {0: (0, 1), 1: (1, 2), 2: (3, 2), 3: (5, 1)}),
    # The run's last period: the sentinel follows its closing edge.
    "at-the-end": ([SECOND, 99_996, 199_501],
                   {0: 0, 1: 1, 2: 2},
                   {0: (0, 1), 1: (1, 1), 2: (2, 2)}),
}


def split_case(name):
    periods, frame_at, written = MISSED_EDGE_SPLITS[name]
    edges = edges_of(periods)
    frames = [(edges[index] + FRAME_DELAY,
               rs232_serialize(FIRST + value, data_bits=32, parity="even", stop_bits=1))
              for index, value in frame_at.items()]
    return periods, frames, {index: (FIRST + k, seconds) for index, (k, seconds) in written.items()}


def split_seconds(periods, written):
    """(label, first sample, samples) of each second written, in order, from the rule."""
    edges = edges_of(periods)
    seconds = []
    for index, (label, count) in written.items():
        n, edge = periods[index], edges[index]
        if count == 1:
            seconds.append((label, edge, n))
        else:
            seconds += [(label, edge, n // 2), (label + 1, edge + n // 2, n - n // 2)]
    return seconds


@pytest.mark.parametrize("rate", [FULL_RATE, 7, 1000])
@pytest.mark.parametrize("name", list(MISSED_EDGE_SPLITS))
def test_a_single_missed_edge_period_is_written_as_two_seconds(tmp_path, caplog, row_builds,
                                                              name, rate):
    # Each sample carries its own value: every written second is exactly the
    # rule's lines from its own samples (each half's first row at .000000), so
    # a midpoint one sample off moves a sample between the two seconds and
    # fails; the seconds around the split are unchanged.
    periods, frames, written = split_case(name)
    out = run_collector(tmp_path, caplog, rate, valued_stream(periods, frames))

    seconds = split_seconds(periods, written)
    expected = []
    for label, start, n in seconds:
        expected += spread_lines(label, [sample_value(k) for k in range(start, start + n)], rate)
    assert first_difference(out.read_text().split("\n"),
                            [f"{line} " for line in expected] + [""]) is None
    # A row per sample at the full rate, else R rows a second.
    per_label = {}
    for second, offset, _ in _rows(out):
        per_label.setdefault(second, []).append(offset)
    assert list(per_label) == [label for label, _, _ in seconds]
    assert [len(offsets) for offsets in per_label.values()] == [
        n if rate == FULL_RATE else rate for _, _, n in seconds]
    assert row_builds == [n for _, _, n in seconds]
    splits = [(periods[index], label) for index, (label, count) in written.items() if count == 2]
    assert missed_edge_warnings(caplog) == [
        (logging.WARNING, split_warning(n, label)) for n, label in splits]
    assert error_messages(caplog) == []
    assert "no pps after 100050 samples" in caplog.messages
    assert UNANCHORED not in caplog.messages
    assert_strictly_increasing(out)


def test_a_split_periods_halves_hold_its_first_and_last_samples(tmp_path, caplog):
    # Literal values for the 200 001-sample period opening at sample `edge`:
    # FIRST+2 holds its samples 0 to 99 999 (100 000 rows on the 10 us grid),
    # FIRST+3 its samples 100 000 to 200 000 (100 001 rows, the last at
    # .999990, offsets from its own 100 001 samples).
    periods = [SECOND, 99_996, 200_001, 100_002]
    frames = frames_at_edges(periods, [FIRST, FIRST + 1, FIRST + 2, FIRST + 4])
    out = run_collector(tmp_path, caplog, FULL_RATE, valued_stream(periods, frames))

    edge = LEAD_IN + SECOND + 99_996
    rows = _rows(out)
    first = [(offset, current) for second, offset, current in rows if second == FIRST + 2]
    second = [(offset, current) for second, offset, current in rows if second == FIRST + 3]
    assert len(first) == 100_000
    assert len(second) == 100_001
    assert first_difference([offset for offset, _ in first], range(0, 1_000_000, 10)) is None
    assert [offset for offset, _ in second][:3] == [0, 10, 20]
    assert [offset for offset, _ in second][-2:] == [999_980, 999_990]
    # 50 000 * 10**6 / 100 001 = 499 995.00005 us (its own N's, not the grid's).
    assert spread_offset(50_000, 100_001) == 499_995
    assert second[50_000][0] == 499_995
    assert second[50_001][0] == 500_005
    mA = [float(f"{sample_value(edge + k) / 1000:.4f}") for k in (0, 99_999, 100_000, 200_000)]
    assert [first[0][1], first[-1][1], second[0][1], second[-1][1]] == mA
    # The sample before the edge and the one after the period are other seconds'.
    assert [current for s, _, current in rows if s == FIRST + 1][-1] == float(
        f"{sample_value(edge - 1) / 1000:.4f}")
    assert [current for s, _, current in rows if s == FIRST + 4][0] == float(
        f"{sample_value(edge + 200_001) / 1000:.4f}")


@pytest.mark.parametrize("rate", [FULL_RATE, 7])
@pytest.mark.parametrize("inner", [100_000, 100_001], ids=["even", "odd"])
def test_a_missed_edge_at_the_midpoint_writes_the_file_of_the_stream_with_it(tmp_path, caplog,
                                                                             rate, inner):
    # When the missing edge lay exactly n // 2 samples into the period, the
    # split puts it back where it was: the file is byte for byte the one the
    # same stream with that edge writes (its frames the same, the inner
    # second's frame then confirming its own second).
    with_edge = [SECOND, 99_996, 100_000, inner, 100_002]
    without = [SECOND, 99_996, 100_000 + inner, 100_002]
    values = [FIRST + k for k in range(5)]
    frames = frames_at_edges(with_edge, values)
    for directory in ("with", "without"):
        (tmp_path / directory).mkdir()
    reference = run_collector(tmp_path / "with", caplog, rate, valued_stream(with_edge, frames))
    assert missed_edge_warnings(caplog) == []
    caplog.clear()
    split = run_collector(tmp_path / "without", caplog, rate, valued_stream(without, frames))

    reference_lines = reference.read_text().split("\n")
    # Five seconds written, then the file's final newline.
    assert len(reference_lines) == (sum(with_edge) if rate == FULL_RATE else 5 * rate) + 1
    assert first_difference(split.read_text().split("\n"), reference_lines) is None
    assert missed_edge_warnings(caplog) == [(logging.WARNING,
                                             split_warning(100_000 + inner, FIRST + 2))]
    assert f"UNIX time (IN): {FIRST + 3} is a second frame in second {FIRST + 2}; ignored" \
        in caplog.messages


def test_a_split_period_holding_the_third_agreeing_frame_resyncs_after_it(run, caplog, tmp_path):
    # The clock steps by 5 s at FIRST+2's edge: from there the frames are on
    # time and 5 s ahead. FIRST+2 and FIRST+3 agree; the double period FIRST+4
    # holds the third agreeing frame only (the inner second's is missing): it
    # is written under FIRST+4 and FIRST+5, and the labels move by +5 from the
    # next period on, as when it was dropped.
    step_at = LEAD_IN + 2 * SECOND
    periods = [SECOND] * 4 + [2 * SECOND] + [SECOND] * 2
    frames = normal_frames(2) + [frame(FIRST + k, value=FIRST + k + 5) for k in (2, 3, 4, 6, 7)]
    labels = run(stream(periods, frames, clock_steps=[(step_at, 5)]))

    assert labels == [FIRST, FIRST + 1, FIRST + 2, FIRST + 3, FIRST + 4, FIRST + 5,
                      FIRST + 11, FIRST + 12]
    assert [m for m in caplog.messages if m.startswith("labels resynced")] == [
        f"labels resynced by +5 s from second {FIRST + 11}: 3 consecutive on-time frames agree"]
    assert missed_edge_warnings(caplog) == [(logging.WARNING,
                                             split_warning(2 * SECOND, FIRST + 4))]
    assert_strictly_increasing(tmp_path / "out.csv")


def test_a_split_period_with_the_inner_seconds_frame_never_resyncs(run, caplog, tmp_path):
    # The same run with the inner second's frame sent: a second frame in
    # FIRST+4, which restarts the count; FIRST+6 and FIRST+7 agree, two only.
    step_at = LEAD_IN + 2 * SECOND
    periods = [SECOND] * 4 + [2 * SECOND] + [SECOND] * 2
    frames = normal_frames(2) + [frame(FIRST + k, value=FIRST + k + 5) for k in range(2, 8)]
    labels = run(stream(periods, frames, clock_steps=[(step_at, 5)]))

    assert labels == [FIRST + k for k in range(8)]
    assert not [m for m in caplog.messages if m.startswith("labels resynced")]
    assert [m for m in problems(caplog) if " is a second frame " in m] == [
        f"UNIX time (IN): {FIRST + 10} is a second frame in second {FIRST + 4}; ignored"]
    assert missed_edge_warnings(caplog) == [(logging.WARNING,
                                             split_warning(2 * SECOND, FIRST + 4))]


# ADR 0026 amendment 2: a non-finite current sample (NaN, +inf, -inf) is written
# at every rate, never ends the collector. At a reduced rate the row of the
# bucket holding it reads `nan`, `inf` or `-inf` (both infinities: `nan`), as
# statistics.mean gives; every other row of that second and of the later ones is
# the one the run without it writes, and the run goes on to its normal end.

NAN = float("nan")
INF = float("inf")
# Every period written, FIRST to FIRST + 3; the third one off the nominal length,
# so that no reduced rate divides it.
POISON_PERIODS = [SECOND, SECOND, 99_996, SECOND]
POISON_LABELS = [FIRST + k for k in range(len(POISON_PERIODS))]


def poisoned_stream(periods, frames, poison):
    """`valued_stream()` with sample k (counted from the stream's start) set to
    `poison[k]` where given."""
    items = []
    begin = 0
    for (samples, d0, d1), read_time in valued_stream(periods, frames):
        values = [poison.get(begin + i, value) for i, value in enumerate(samples)]
        items.append(((values, d0, d1), read_time))
        begin += len(samples)
    return items


@functools.cache
def clean_lines(periods, labels, rate):
    """The rule's lines for `valued_stream`'s samples, period index: label."""
    edges = edges_of(list(periods))
    lines = []
    for index, label in labels:
        lines += spread_lines(label, [sample_value(k) for k in
                                      range(edges[index], edges[index + 1])], rate)
    return tuple(lines)


def run_poisoned(tmp_path, caplog, rate, poison, changed, periods=POISON_PERIODS,
                 frames=None, labels=None):
    """Run the collector on `periods` with `poison` = {(period index, sample in it):
    value}; check its file is the clean run's but for the rows `changed` =
    {(label, offset_us): "nan" | "inf" | "-inf"}, and that the run ended normally.
    """
    if frames is None:
        frames = frames_at_edges(periods, POISON_LABELS[:len(periods)])
    if labels is None:
        labels = dict(enumerate(POISON_LABELS[:len(periods)]))
    edges = edges_of(periods)
    at = {edges[index] + j: value for (index, j), value in poison.items()}
    assert len(at) == len(poison)

    clean = list(clean_lines(tuple(periods), tuple(labels.items()), rate))
    expected = list(clean)
    for (label, offset), text in changed.items():
        stamp = f"{label}.{offset:06d} ; "
        hits = [i for i, line in enumerate(clean) if line.startswith(stamp)]
        assert len(hits) == 1, stamp
        expected[hits[0]] = f"{stamp}{text}"
    # The rule itself (statistics.mean on the poisoned samples) agrees with the
    # literals, period by period.
    clean_set = set(clean)
    for index, label in labels.items():
        samples = [at.get(k, sample_value(k)) for k in range(edges[index], edges[index + 1])]
        own = spread_lines(label, samples, rate)
        assert [line for line in own if line not in clean_set] == [
            line for line in expected if line.startswith(f"{label}.") and line not in clean_set]

    out = run_collector(tmp_path, caplog, rate, poisoned_stream(periods, frames, at))

    assert first_difference(out.read_text().split("\n"),
                            [f"{line} " for line in expected] + [""]) is None
    assert error_messages(caplog) == []
    assert NO_PPS_END not in caplog.messages
    assert f"Total samples read during acquisition: {edges[-1] + CHUNK}" in caplog.messages
    return out


# (rate, {(period index, sample in the period): value}, {(label, offset): text})
REDUCED_RATE_POISONS = {
    "nan-mid-bucket-s100": (100, {(1, 12_345): NAN}, {(FIRST + 1, 120_000): "nan"}),
    "inf-mid-bucket-s1000": (1000, {(1, 54_321): INF}, {(FIRST + 1, 543_000): "inf"}),
    "-inf-mid-bucket-s100": (100, {(1, 77_777): -INF}, {(FIRST + 1, 770_000): "-inf"}),
    "inf-and--inf-s100": (100, {(1, 40_010): INF, (1, 40_020): -INF},
                          {(FIRST + 1, 400_000): "nan"}),
    "nan-and-inf-s1000": (1000, {(1, 3_005): NAN, (1, 3_050): INF},
                          {(FIRST + 1, 30_000): "nan"}),
    # The bucket's first sample, then its last (buckets of 100 samples).
    "nan-first-of-bucket": (1000, {(1, 7_000): NAN}, {(FIRST + 1, 70_000): "nan"}),
    "inf-last-of-bucket": (1000, {(1, 7_099): INF}, {(FIRST + 1, 70_000): "inf"}),
    # The PPS edge's own sample (first of the period), the period's last one.
    "nan-at-the-edge": (100, {(1, 0): NAN}, {(FIRST + 1, 0): "nan"}),
    "-inf-last-of-the-period": (100, {(1, 99_999): -INF}, {(FIRST + 1, 990_000): "-inf"}),
    # 99 996 samples: R = 7 and R = 1000 do not divide them.
    "inf-s7": (7, {(2, 50_000): INF}, {(FIRST + 2, 428_567): "inf"}),
    "nan-last-of-bucket-s7": (7, {(2, 14_284): NAN}, {(FIRST + 2, 0): "nan"}),
    "-inf-first-of-bucket-s7": (7, {(2, 14_285): -INF}, {(FIRST + 2, 142_856): "-inf"}),
    "nan-last-of-the-period-s1000": (1000, {(2, 99_995): NAN}, {(FIRST + 2, 999_000): "nan"}),
    "inf-s100-off-length": (100, {(2, 60_000): INF}, {(FIRST + 2, 599_994): "inf"}),
    # Two consecutive seconds, a NaN in a different bucket of each.
    "two-seconds": (100, {(1, 10): NAN, (2, 60_000): NAN},
                    {(FIRST + 1, 0): "nan", (FIRST + 2, 599_994): "nan"}),
    # The run's first written second, and its last one.
    "first-second": (1000, {(0, 500): INF}, {(FIRST, 5_000): "inf"}),
    "last-second": (100, {(3, 99_000): NAN}, {(FIRST + 3, 990_000): "nan"}),
}


@pytest.mark.parametrize(("rate", "poison", "changed"), list(REDUCED_RATE_POISONS.values()),
                         ids=list(REDUCED_RATE_POISONS))
def test_a_non_finite_sample_is_written_at_a_reduced_rate(tmp_path, caplog, rate, poison,
                                                          changed):
    run_poisoned(tmp_path, caplog, rate, poison, changed)


FULL_RATE_POISONS = {
    "nan": (FULL_RATE, {(1, 12_345): NAN}, {(FIRST + 1, 123_450): "nan"}),
    "inf": (FULL_RATE, {(1, 0): INF}, {(FIRST + 1, 0): "inf"}),
    "-inf": (FULL_RATE, {(2, 99_995): -INF}, {(FIRST + 2, 999_990): "-inf"}),
    "neighbours": (FULL_RATE, {(1, 50_000): INF, (1, 50_001): -INF},
                   {(FIRST + 1, 500_000): "inf", (FIRST + 1, 500_010): "-inf"}),
    # R >= N: a row per sample of the 99 996-sample period.
    "row-per-sample-inf": (99_999, {(2, 49_998): INF}, {(FIRST + 2, 500_000): "inf"}),
    "row-per-sample-nan": (99_999, {(2, 0): NAN}, {(FIRST + 2, 0): "nan"}),
    "row-per-sample--inf": (99_999, {(2, 99_995): -INF}, {(FIRST + 2, 999_990): "-inf"}),
}


@pytest.mark.parametrize(("rate", "poison", "changed"), list(FULL_RATE_POISONS.values()),
                         ids=list(FULL_RATE_POISONS))
def test_a_non_finite_sample_is_written_at_a_row_per_sample(tmp_path, caplog, rate, poison,
                                                             changed):
    # The control: written as is already before amendment 2.
    run_poisoned(tmp_path, caplog, rate, poison, changed)


@pytest.mark.parametrize(("poison", "changed"), [
    # R = 99 999 below N = 100 002: bucket 33 333 holds sample 33 334 alone,
    # bucket 33 332 the two samples 33 332 and 33 333.
    ({(1, 33_334): -INF}, {(FIRST + 1, 333_333): "-inf"}),
    ({(1, 33_333): INF}, {(FIRST + 1, 333_313): "inf"}),
    ({(1, 33_332): NAN, (1, 33_334): -INF},
     {(FIRST + 1, 333_313): "nan", (FIRST + 1, 333_333): "-inf"}),
], ids=["-inf-alone", "inf-in-a-pair", "both"])
def test_a_non_finite_sample_in_a_reduced_rate_single_sample_bucket(tmp_path, caplog, poison,
                                                                     changed):
    # A reduced rate just under the period's length: most buckets hold one
    # sample, whose value is the row as is, a non-finite one included.
    run_poisoned(tmp_path, caplog, 99_999, poison, changed, periods=[SECOND, 100_002, SECOND])


@pytest.mark.parametrize("rate", [100, FULL_RATE])
def test_a_non_finite_sample_no_written_period_holds_writes_no_row(tmp_path, caplog, rate):
    # The first frame fails parity: FIRST's period closes before the anchor and
    # is not written, nor is the partial period before the first edge. NaN and
    # infinities there change no row, and the run goes on.
    frames = frames_at_edges(POISON_PERIODS, POISON_LABELS)
    frames[0] = (frames[0][0], corrupt_parity(FIRST))
    poison = {k: value for k, value in
              [(10, NAN), (LEAD_IN - 1, INF), (LEAD_IN, NAN), (LEAD_IN + 500, -INF),
               (LEAD_IN + 50_000, INF), (LEAD_IN + SECOND - 1, NAN)]}
    labels = {1: FIRST + 1, 2: FIRST + 2, 3: FIRST + 3}
    out = run_collector(tmp_path, caplog, rate,
                        poisoned_stream(POISON_PERIODS, frames, poison))

    expected = clean_lines(tuple(POISON_PERIODS), tuple(labels.items()), rate)
    assert first_difference(out.read_text().split("\n"),
                            [f"{line} " for line in expected] + [""]) is None
    assert NO_PPS_END not in caplog.messages
    assert (f"Total samples read during acquisition: {LEAD_IN + sum(POISON_PERIODS) + CHUNK}"
            in caplog.messages)


# The cost rule (amendment 2): in a run, statistics.mean averages only the
# buckets holding a NaN or an infinity, each once; the other buckets of the same
# second and of every other second take exact_mean. A fallback taken for the
# whole second, or for every bucket, writes the same file: only the calls tell.
# name: ((rate, poison, changed) as in REDUCED_RATE_POISONS; the buckets
# reaching statistics.mean as (period index, first sample, end)).
MEAN_CALLS = {
    "inf-s7": (REDUCED_RATE_POISONS["inf-s7"], [(2, 42_855, 57_140)]),
    "nan-and-inf-s1000": (REDUCED_RATE_POISONS["nan-and-inf-s1000"], [(1, 3_000, 3_100)]),
    "two-seconds-s100": (REDUCED_RATE_POISONS["two-seconds"],
                         [(1, 0, 1_000), (2, 59_997, 60_997)]),
    "finite-s1000": ((1000, {}, {}), []),
    "finite-s7": ((7, {}, {}), []),
}


@pytest.mark.parametrize(("case", "buckets"), list(MEAN_CALLS.values()), ids=list(MEAN_CALLS))
def test_only_a_non_finite_bucket_reaches_statistics_mean(tmp_path, caplog, monkeypatch,
                                                           case, buckets):
    calls = []

    def spy(values):
        calls.append([repr(value) for value in values])
        return statistics.mean(values)

    monkeypatch.setattr(dc_module, "mean", spy)
    rate, poison, changed = case
    run_poisoned(tmp_path, caplog, rate, poison, changed)

    edges = edges_of(POISON_PERIODS)
    assert calls == [[repr(poison.get((index, j), sample_value(edges[index] + j)))
                      for j in range(start, end)] for index, start, end in buckets]


# ADR 0017 amendment 1: a run whose PPS edges come but whose labels never anchor
# (no on-time Unix time frame on D1) wrote no row and ended as a success. It now
# ends with its own exit code once more than 10 s of samples (1 000 000) have
# been read with no anchor held: each chunk read after its edge and its frames
# with neither a label nor a pending pre-edge label adds its samples, any other
# chunk starts the count over. Counted in samples, as the no-PPS end is, so a D0
# that misfires in every chunk cannot shorten it. The spec's literals, written
# here rather than imported so the module's constants are checked against them.
NO_TIME_TIMEOUT_S = 10
NO_TIME_LIMIT = 1_000_000  # samples: 10 s at the PPK2 rate
NO_TIME_EXIT_CODE = 3
NO_TIME_END = "no on-time Unix time on D1 for 10 s: ending the acquisition"
# The ways a run's D1 never anchors: no frame, frames that fail to deserialize,
# frames that decode a second off the read clock either way.
NEVER_ON_TIME = ["no-frame", "garbled", "one-second-ahead", "one-second-behind"]


def never_on_time(kind, seconds):
    """One frame per period for `seconds` periods, none of them on time."""
    if kind == "no-frame":
        return []
    if kind == "garbled":
        return [frame(FIRST + k, bits=corrupt_parity(FIRST + k)) for k in range(seconds)]
    shift = 1 if kind == "one-second-ahead" else -1
    return [frame(FIRST + k, value=FIRST + k + shift) for k in range(seconds)]


def judged_first_frames(caplog, kind):
    """The labeller's refusals of a first frame, by the kind of frame."""
    prefix = {"garbled": "unable to find first unix time after",
              "one-second-ahead": "Ignoring first Unix time",
              "one-second-behind": "Ignoring first Unix time"}.get(kind)
    return [m for m in caplog.messages if prefix and m.startswith(prefix)]


def no_time_ends(caplog):
    """How many times the run ended for want of a Unix time, each checked at ERROR."""
    records = [r for r in caplog.records if r.getMessage() == NO_TIME_END]
    assert [r.levelno for r in records] == [logging.ERROR] * len(records)
    return len(records)


def run_to_the_end(tmp_path, caplog, items):
    """Run the collector on a stream it must end; (exit code, output, chunks read)."""
    out = tmp_path / "out.csv"
    q = _FakeQueue(items)
    with caplog.at_level(logging.INFO, logger="Data collector"), \
            pytest.raises(SystemExit) as exc:
        data_collector(str(out), RATE, _FakeDevice(), q)
    return exc.value.code, out, len(items) - len(q._items)


# The chunks a run reads when the count starts with the chunk holding sample
# `start`: that chunk and the ones after it, up to the first that takes the count
# strictly past NO_TIME_LIMIT (all chunks of CHUNK samples).
def chunks_to_the_limit(start):
    return start // CHUNK + NO_TIME_LIMIT // CHUNK + 1


def first_samples(items, total):
    """The stream's items cut to its first `total` samples."""
    cut = []
    left = total
    for (samples, d0, d1), read_time in items:
        if left <= 0:
            break
        n = min(left, len(samples))
        cut.append(((samples[:n], d0[:n], d1[:n]), read_time))
        left -= n
    assert left == 0, "the stream is shorter than asked"
    return cut


def raw_stream(d0, frames):
    """Queue items for D0 as given and D1 carrying `frames`, read on the clock of
    `stream()` (sample LEAD_IN read at FIRST)."""
    total = len(d0)
    d1 = [1] * total
    for start, bits in frames:
        for i, bit in enumerate(bits):
            d1[start + i * BIT_SIZE:start + (i + 1) * BIT_SIZE] = [int(bit)] * BIT_SIZE
    items = []
    for begin in range(0, total, CHUNK):
        end = min(begin + CHUNK, total)
        read_time = FIRST + (end - LEAD_IN) / SECOND + READ_LATENCY_S
        items.append((([CURRENT_UA] * (end - begin), d0[begin:end], d1[begin:end]), read_time))
    return items


def test_the_no_unix_time_limits_are_the_specs():
    assert dc_module.NO_UNIX_TIME_TIMEOUT_S == NO_TIME_TIMEOUT_S
    assert NO_TIME_TIMEOUT_S * SECOND == NO_TIME_LIMIT
    assert dc_module.NO_UNIX_TIME_EXIT_CODE == NO_TIME_EXIT_CODE
    # Its own code: not ADR 0017's no-PPS end, not the generic failure.
    assert NO_TIME_EXIT_CODE not in (0, 1, NO_PPS_EXIT_CODE)


def test_the_d1_limit_and_its_message_follow_their_own_constant(tmp_path, caplog, monkeypatch):
    # The two 10 s limits are distinct settings that happen to be equal: set
    # apart (D1 3 s, no-PPS 20 s), the run ends with the D1 code at the first
    # chunk past 300 000 unanchored samples (the 1172nd, 300 032), and the
    # message names 3 s.
    monkeypatch.setattr(dc_module, "NO_UNIX_TIME_TIMEOUT_S", 3)
    monkeypatch.setattr(dc_module, "NO_PPS_TIMEOUT_S", 20)
    code, out, read = run_to_the_end(tmp_path, caplog, stream([SECOND] * 5, []))

    assert code == NO_TIME_EXIT_CODE
    assert read == 1172
    assert out.read_text() == ""
    assert caplog.messages[-1] == "no on-time Unix time on D1 for 3 s: ending the acquisition"
    assert [r.levelno for r in caplog.records if r.getMessage() == caplog.messages[-1]] == [
        logging.ERROR]


@pytest.mark.parametrize("kind", NEVER_ON_TIME)
def test_a_run_whose_labels_never_anchor_ends_after_ten_seconds(tmp_path, caplog, kind):
    # Regular PPS edges, no anchor: the chunk that takes the samples read past
    # 1 000 000 is the last one read, nothing is written, and the normal end is
    # not taken.
    periods = [SECOND] * 14
    code, out, read = run_to_the_end(tmp_path, caplog,
                                     stream(periods, never_on_time(kind, len(periods))))

    assert code == NO_TIME_EXIT_CODE
    assert out.read_text() == ""
    assert read == chunks_to_the_limit(0)
    assert no_time_ends(caplog) == 1
    assert caplog.messages[-1] == NO_TIME_END
    assert NO_PPS_END not in caplog.messages
    assert not first_found(caplog)
    assert not [m for m in caplog.messages if m.startswith("Total samples read")]
    # Each frame completed in the first 10 s (FIRST to FIRST+9) reached the labeller.
    assert len(judged_first_frames(caplog, kind)) == (0 if kind == "no-frame" else 10)


@pytest.mark.parametrize("kind", NEVER_ON_TIME)
def test_exactly_ten_seconds_unanchored_ends_normally_and_one_more_sample_ends_the_run(
        tmp_path, caplog, kind):
    # The limit is strict: a run of exactly 1 000 000 unanchored samples ends at
    # its sentinel, no row, no SystemExit; one more sample, in one more chunk,
    # ends it with code 3, every chunk read.
    items = stream([SECOND] * 11, never_on_time(kind, 11))
    out = run_collector(tmp_path, caplog, RATE, first_samples(items, NO_TIME_LIMIT))

    assert out.read_text() == ""
    assert no_time_ends(caplog) == 0
    assert f"Total samples read during acquisition: {NO_TIME_LIMIT}" in caplog.messages

    caplog.clear()
    exact = first_samples(items, NO_TIME_LIMIT)
    (samples, d0, d1), read_time = first_samples(items, NO_TIME_LIMIT + 1)[-1]
    tail = len(exact[-1][0][0])  # 64: 1 000 000 is 3906 chunks and 64 samples
    longer = exact + [((samples[tail:], d0[tail:], d1[tail:]), read_time)]
    assert len(longer[-1][0][0]) == 1  # the extra sample is a chunk of its own
    code, out, read = run_to_the_end(tmp_path, caplog, longer)

    assert code == NO_TIME_EXIT_CODE
    assert read == len(longer)
    assert out.read_text() == ""
    assert no_time_ends(caplog) == 1


@pytest.mark.parametrize("kind", NEVER_ON_TIME)
def test_a_run_shorter_than_ten_seconds_ends_normally(run, caplog, kind):
    # Nine edges, never anchored, 905 256 samples: the run ends at its sentinel,
    # no row, no SystemExit.
    periods = [SECOND] * 8
    labels = run(stream(periods, never_on_time(kind, len(periods))))

    assert labels == []
    assert no_time_ends(caplog) == 0
    assert (f"Total samples read during acquisition: {LEAD_IN + sum(periods) + CHUNK}"
            in caplog.messages)


@pytest.mark.parametrize("kind", NEVER_ON_TIME)
def test_an_anchor_after_eight_unanchored_seconds_keeps_the_run(run, caplog, kind):
    # About 8.4 s unanchored, then FIRST+8's frame anchors: the run goes on to
    # its sentinel, written from the anchor on. The eleven frameless periods
    # after it are labelled from the PPS count and count toward nothing.
    periods = [SECOND] * 20
    frames = never_on_time(kind, 8) + [frame(FIRST + 8)]
    labels = run(stream(periods, frames))

    assert labels == [FIRST + k for k in range(8, 20)]
    assert first_found(caplog) == [f"FIRST Unix time found: {FIRST + 8}"]
    assert no_time_ends(caplog) == 0
    assert (f"Total samples read during acquisition: {LEAD_IN + sum(periods) + CHUNK}"
            in caplog.messages)


def test_garbled_frames_around_an_anchor_at_period_five_never_end_the_run(run, caplog):
    # On time but undecodable for five periods, then FIRST+5 anchors; every
    # other frame after it is garbled too. The labels go on: no end.
    periods = [SECOND] * 20
    garbled = [k for k in range(20) if k < 5 or (k > 5 and k % 2)]
    frames = [frame(FIRST + k, bits=corrupt_parity(FIRST + k)) if k in garbled
              else frame(FIRST + k) for k in range(20)]
    labels = run(stream(periods, frames))

    assert labels == [FIRST + k for k in range(5, 20)]
    assert first_found(caplog) == [f"FIRST Unix time found: {FIRST + 5}"]
    assert len(judged_first_frames(caplog, "garbled")) == 5
    assert [m for m in caplog.messages if m.endswith("Unix time deserialize error; labels kept")] == [
        f"second {FIRST + k}: Unix time deserialize error; labels kept" for k in garbled if k > 5]
    assert no_time_ends(caplog) == 0


def test_a_pre_edge_anchor_without_any_later_frame_never_ends_the_run(run, caplog):
    # The frame of FIRST - 1 anchors before the first edge, which opens FIRST's
    # reference period; no frame follows. Every period is labelled: no end.
    lead_in = 70_000
    periods = [SECOND] * 14
    labels = run(stream(periods, [frame(FIRST - 1, delay=30_300, lead_in=lead_in)],
                        lead_in=lead_in))

    assert labels == [FIRST + k for k in range(14)]
    assert no_time_ends(caplog) == 0


def test_a_d1_lost_after_the_anchor_keeps_the_labels_going(run, caplog):
    # Two frames, then D1 goes silent for fifteen periods: the labels count on
    # from the PPS edges, each frameless second warned about, and the run never
    # ends for its D1.
    periods = [SECOND] * 17
    labels = run(stream(periods, normal_frames(2)))

    assert labels == [FIRST + k for k in range(17)]
    assert problems(caplog) == [f"second {FIRST + k}: no Unix time frame" for k in range(2, 17)]
    assert no_time_ends(caplog) == 0


def spurious_first_edge_stream(periods_after, seconds):
    """A pre-edge anchor on FIRST whose reference period is a 60 000-sample
    fragment opened by a spurious first edge (as in the spurious-first-edge test
    above), then `periods_after`, with on-time frames only for FIRST + `seconds`.

    Returns (periods, edges, items). edges[1] is FIRST's real edge, and the read
    clock is on the real seconds.
    """
    lead_in = 70_000
    real = lead_in + 60_000
    frames = [frame(FIRST - 1, lead_in=real), *(frame(FIRST + k, lead_in=real) for k in seconds)]
    periods = [60_000, *periods_after]
    items = stream(periods, frames, lead_in=lead_in, clock_steps=[(0, -0.6)])
    return periods, edges_of(periods, lead_in=lead_in), items


def test_a_dropped_anchor_never_taken_again_ends_the_run_ten_seconds_after_the_drop(
        tmp_path, caplog):
    # The pre-edge anchor is held from its frame on; the first edge opens its
    # period, off its length, whose close at edges[1] drops it. No frame
    # follows: the count starts with the chunk of the drop, and the run ends
    # 10 s of samples after it, not 10 s after the start.
    periods, edges, items = spurious_first_edge_stream([SECOND] * 14, [])
    code, out, read = run_to_the_end(tmp_path, caplog, items)

    assert code == NO_TIME_EXIT_CODE
    assert out.read_text() == ""
    assert read == chunks_to_the_limit(edges[1])
    assert error_messages(caplog) == [off_length(60_000, FIRST), UNANCHORED, NO_TIME_END]
    assert no_time_ends(caplog) == 1
    assert caplog.messages[-1] == NO_TIME_END


def off_length_anchor_stream(anchors, periods):
    """Regular edges from LEAD_IN with the given `periods`; one on-time frame
    `(edge index, delay, value)` per anchor, FRAME_DELAY replaced by `delay`."""
    edges = edges_of(periods)
    frames = [(edges[index] + delay,
               rs232_serialize(value, data_bits=32, parity="even", stop_bits=1))
              for index, delay, value in anchors]
    return edges, stream(periods, frames)


def test_an_anchor_just_before_the_limit_dropped_at_once_does_not_end_the_run_at_the_drop(
        tmp_path, caplog):
    # Unanchored from the start; FIRST+9's frame completes at sample 998 815
    # (9.94 s, just under the limit) and anchors; its period is 130 000
    # samples, off its length, so its close at 1 035 000 drops the anchor. The
    # anchor started the count over: the run ends 10 s of samples after the
    # drop, not at it.
    periods = [SECOND] * 9 + [130_000] + [SECOND] * 12
    edges, items = off_length_anchor_stream([(9, 62_000, FIRST + 9)], periods)
    code, out, read = run_to_the_end(tmp_path, caplog, items)

    assert code == NO_TIME_EXIT_CODE
    assert out.read_text() == ""
    assert first_found(caplog) == [f"FIRST Unix time found: {FIRST + 9}"]
    assert read == chunks_to_the_limit(edges[10])
    assert error_messages(caplog) == [off_length(130_000, FIRST + 9), UNANCHORED, NO_TIME_END]


def test_a_second_drop_starts_a_new_count(tmp_path, caplog):
    # As above, then FIRST+18's frame anchors 8.3 s after the first drop and
    # its period is off its length too: the second drop starts the count over,
    # and the run ends 10 s of samples after it.
    periods = [SECOND] * 9 + [130_000] + [SECOND] * 8 + [130_000] + [SECOND] * 12
    edges, items = off_length_anchor_stream(
        [(9, 62_000, FIRST + 9), (18, FRAME_DELAY, FIRST + 18)], periods)
    code, out, read = run_to_the_end(tmp_path, caplog, items)

    assert code == NO_TIME_EXIT_CODE
    assert out.read_text() == ""
    assert first_found(caplog) == [f"FIRST Unix time found: {FIRST + 9}",
                                   f"FIRST Unix time found: {FIRST + 18}"]
    assert read == chunks_to_the_limit(edges[19])
    assert error_messages(caplog) == [off_length(130_000, FIRST + 9), UNANCHORED,
                                      off_length(130_000, FIRST + 18), UNANCHORED, NO_TIME_END]


class _JudgedAt:
    """Records, for each frame the labeller judges, how many chunks had been read."""

    def __init__(self, monkeypatch, queue):
        self.chunks = []
        judged = self.chunks

        class Spy(dc_module.SecondLabeller):
            def frame(self, value, read_time):
                judged.append(queue.total - len(queue._items))
                super().frame(value, read_time)

        monkeypatch.setattr(dc_module, "SecondLabeller", Spy)


class _CountingQueue(_FakeQueue):
    def __init__(self, items):
        super().__init__(items)
        self.total = len(self._items)


# The chunk that takes an unanchored count from the start past the limit holds
# samples 999 936 to 1 000 191. A frame starting at `start` completes with the
# last sample of its stop bit, 35 bits later.
LIMIT_CHUNK = NO_TIME_LIMIT // CHUNK
FRAME_SAMPLES = 35 * BIT_SIZE


@pytest.mark.parametrize(("last_sample", "ends"), [
    (NO_TIME_LIMIT, False),           # completed in the limit's chunk: checked after frames
    (NO_TIME_LIMIT + CHUNK, True),    # one chunk later: the limit's chunk ends the run
], ids=["in-the-limit-chunk", "one-chunk-later"])
def test_an_anchor_completed_in_the_chunk_reaching_the_limit_keeps_the_run(
        tmp_path, caplog, monkeypatch, last_sample, ends):
    start = last_sample - FRAME_SAMPLES + 1
    periods = [SECOND] * 14
    # FIRST+9's period opens at 905 000: the frame lies in it, read in FIRST+9.
    items = stream(periods, [(start, rs232_serialize(FIRST + 9, data_bits=32, parity="even",
                                                     stop_bits=1))])
    q = _CountingQueue(items)
    spy = _JudgedAt(monkeypatch, q)
    out = tmp_path / "out.csv"
    with caplog.at_level(logging.INFO, logger="Data collector"):
        if ends:
            with pytest.raises(SystemExit) as exc:
                data_collector(str(out), RATE, _FakeDevice(), q)
            assert exc.value.code == NO_TIME_EXIT_CODE
            assert len(items) - len(q._items) == LIMIT_CHUNK + 1
            assert spy.chunks == []  # never reached
            assert out.read_text() == ""
            assert no_time_ends(caplog) == 1
        else:
            data_collector(str(out), RATE, _FakeDevice(), q)
            # The frame was judged in the limit's chunk (the premise of the case).
            assert spy.chunks == [LIMIT_CHUNK + 1]
            assert first_found(caplog) == [f"FIRST Unix time found: {FIRST + 9}"]
            assert no_time_ends(caplog) == 0
            assert [second for second, _, _ in _rows(out)[::RATE]] == [
                FIRST + k for k in range(9, 14)]


def test_a_re_anchor_after_eight_unanchored_seconds_keeps_the_run(run, caplog):
    # The anchor dropped at edges[1]; about 8.3 s later FIRST+8's frame anchors
    # again in a period of its length: the count starts over, and the twelve
    # frameless periods after it never end the run.
    _, _, items = spurious_first_edge_stream([SECOND] * 21, [8])
    labels = run(items)

    assert labels == [FIRST + k for k in range(8, 21)]
    assert first_found(caplog) == [
        f"FIRST Unix time found: {FIRST - 1} (before the first PPS edge: "
        f"that partial second is not written)",
        f"FIRST Unix time found: {FIRST + 8}"]
    assert error_messages(caplog) == [off_length(60_000, FIRST), UNANCHORED]
    assert no_time_ends(caplog) == 0


def test_a_d0_stuck_high_without_an_anchor_ends_only_after_ten_seconds(tmp_path, caplog):
    # D0 held high: the detector reports an "edge" in every chunk once 13
    # samples have passed, so ten "periods" go by in a few chunks. The end
    # counts samples: it comes after 10 s of them, with the D1 code, and the
    # no-PPS end never does.
    items = raw_stream([1] * (NO_TIME_LIMIT + 5 * CHUNK), [])
    code, out, read = run_to_the_end(tmp_path, caplog, items)

    assert code == NO_TIME_EXIT_CODE
    assert read == chunks_to_the_limit(0)
    assert out.read_text() == ""
    assert no_time_ends(caplog) == 1
    assert NO_PPS_END not in caplog.messages
    # The premise: an "edge" in every chunk but the first.
    assert f"PPS count = {LIMIT_CHUNK}" in caplog.messages


def test_a_d0_stuck_high_with_on_time_frames_never_ends_for_d1(tmp_path, caplog):
    # Each on-time frame anchors; the next chunk's "edge" closes the anchor's
    # 256-sample period, off its length, and drops it; the next second's frame
    # anchors again. No anchor-free stretch reaches 10 s: in 15 s, no end.
    total = 15 * SECOND
    items = raw_stream([1] * total, normal_frames(15))
    out = run_collector(tmp_path, caplog, RATE, items)

    assert out.read_text() == ""
    assert first_found(caplog) == [f"FIRST Unix time found: {FIRST + k}" for k in range(15)]
    assert no_time_ends(caplog) == 0
    assert f"Total samples read during acquisition: {total}" in caplog.messages


def test_the_no_unix_time_end_closes_the_output_once(tmp_path, caplog, monkeypatch):
    # The end closes the output it opened, once, and writes nothing after it.
    sinks = []
    real_open = dc_module.open_sink

    def opener(*args, **kwargs):
        sink = real_open(*args, **kwargs)
        calls = []
        write_rows, close = sink.write_rows, sink.close

        def counted_write(bodies):
            calls.append("write_rows")
            write_rows(bodies)

        def counted_close():
            calls.append("close")
            close()

        sink.write_rows, sink.close = counted_write, counted_close
        sinks.append(calls)
        return sink

    monkeypatch.setattr(dc_module, "open_sink", opener)
    code, out, _ = run_to_the_end(tmp_path, caplog, stream([SECOND] * 14, []))

    assert code == NO_TIME_EXIT_CODE
    assert sinks == [["close"]]
    assert out.read_text() == ""


NO_PPS_STREAMS = {
    # D1 silent too: both limits are reached in the same chunk; the no-PPS
    # end is checked first.
    "silent-d1": lambda: silent_stream(NO_PPS_LIMIT + 2 * SECOND),
    # On-time frames, no edge: each holds a pre-edge anchor (a pending label),
    # so the D1 count never runs.
    "on-time-frames": lambda: raw_stream([0] * (NO_PPS_LIMIT + 2 * SECOND), normal_frames(12)),
}


@pytest.mark.parametrize("make_items", list(NO_PPS_STREAMS.values()), ids=list(NO_PPS_STREAMS))
def test_a_run_without_pps_ends_with_the_no_pps_code(tmp_path, caplog, make_items):
    # ADR 0017's end and code at 10 s, never the D1 one.
    items = make_items()
    code, out, read = run_to_the_end(tmp_path, caplog, items)

    assert code == NO_PPS_EXIT_CODE
    assert read == NO_PPS_LIMIT // CHUNK + 1
    assert out.read_text() == ""
    assert caplog.messages.count(NO_PPS_END) == 1
    assert no_time_ends(caplog) == 0


def test_the_no_pps_ptp_collector_never_ends_for_a_missing_d1(tmp_path, caplog):
    # Control: --no-pps-ptp ignores D0 and D1. Fourteen seconds of PPS edges and
    # no frame end at the sentinel, every second past the warm-up written.
    periods = [SECOND] * 14
    out = tmp_path / "out.csv"
    with caplog.at_level(logging.INFO, logger="Data collector"):
        data_collector_noptp(str(out), RATE, _FakeDevice(), _FakeQueue(stream(periods, [])))

    lines = [line for line in out.read_text().splitlines() if line.strip()]
    assert len(lines) >= RATE * (len(periods) - 1)
    assert no_time_ends(caplog) == 0

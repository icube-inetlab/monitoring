"""A synthetic PicoScope acquisition through the real pipeline (ADR 0013 S12).

The driver's fake SDK (picoscope_mso/tests/fake_picosdk.py) streams what a wired
unit would. CH A reads the fake's ramp, k ADC counts at the k-th sample (modulo
32768). On PORT0, D0 carries the PPS as a 3-sample pulse, the 30 us of the
NE555-stretched SYNC_OUT, at the start of each second, and D1 carries that
second's Unix time, serialized as ``unix_time`` sends it (RS232, 110 baud, so
909 samples per bit) a few milliseconds after the edge; D2..D7 hold noise the
pipeline must ignore. Blocks arrive as on the bench: 576 samples, then 4864 per
poll, with an empty poll among them.

The unit is opened as ``main()`` opens it, from the command line, with the
helper process run here. The real reader reads it through the device's session
into a queue, every chunk pickled as on its way to the collector process, and
the real collectors decode it through the device's ``decode()``, the real
``PpsDetector`` and ``UnixTimeDecoder``, and write the output file. Everything
runs in this process.
"""

import bisect
import logging
import pickle
import signal
import sys
import time
from statistics import mean

import pytest

import monitor
from data_collector.data_collector import data_collector, data_collector_noptp
from drivers import spawn_helper
from period_spread_support import bucket_starts, first_difference
from period_spread_support import offset_us as spread_offset
from picoscope_mso.tests.fake_picosdk import FakePicoSDK, FakeUnit, Poll
from reader import reader
from serialize import rs232_serialize

# decode() converts CH A with picoscope_mso.convert, which needs numpy.
pytest.importorskip("numpy")

SERIAL = "13033/0024"
# Samples per second, the ADR 0013 contract.
SECOND = 100_000
# Samples streamed before the first PPS edge.
FIRST_EDGE = 5_000
# The PPS pulse on D0: about 30 us.
PPS_SAMPLES = 3
# Samples between a PPS edge and the start bit of that second's frame (3 ms).
FRAME_DELAY = 300
# Samples per bit of the frame: round(100000 / 110).
BIT = 909
# Whole seconds streamed after the first edge; the edge closing the last one
# is streamed too.
SECONDS = 4
FIRST_BLOCK = 576
BLOCK = 4864
# D2..D7, which the pipeline ignores.
OTHER_LINES = 0b1010_0100
# The run's options: the nominal sensor, a 0.025 ohm shunt and a gain of 12.
RANGE_MV = 1000
SHUNT_OHM = 0.025
GAIN = 12.0
MAXIMUM_VALUE = 32512
PICO_OPTIONS = ["--driver", "picoscope", "--pico-range-mv", str(RANGE_MV),
                "--pico-shunt-ohm", str(SHUNT_OHM), "--pico-gain", str(GAIN)]


def expected_mA(k: int) -> float:
    """The current the k-th sample carries: the fake's count, through the transfer function."""
    volts = (k % 32768) * RANGE_MV / 1000 / MAXIMUM_VALUE
    return volts / (SHUNT_OHM * GAIN) * 1000


class Wiring:
    """PORT0's word at the k-th sample: the PPS on D0, the Unix time on D1.

    ``periods`` are the samples between consecutive edges (a unit's clock is
    not the PPS's: ADR 0026); past the last one, the stream goes on at SECOND.
    """

    def __init__(self, first_second: int, periods: list[int]) -> None:
        self.frames = [rs232_serialize(first_second + second, data_bits=32, parity="even",
                                       stop_bits=1)
                       for second in range(len(periods) + 1)]
        self.edges = edges_of(periods)

    def __call__(self, k: int) -> int:
        word = OTHER_LINES | 0b10  # D1 idles high
        if k < FIRST_EDGE:
            return word
        if k >= self.edges[-1]:
            extra, offset = divmod(k - self.edges[-1], SECOND)
            second = len(self.edges) - 1 + extra
        else:
            second = bisect.bisect_right(self.edges, k) - 1
            offset = k - self.edges[second]
        if offset < PPS_SAMPLES:
            word |= 0b01
        bit = (offset - FRAME_DELAY) // BIT
        frame = self.frames[second]
        if offset >= FRAME_DELAY and bit < len(frame) and frame[bit] == "0":
            word &= ~0b10
        return word


def edges_of(periods: list[int]) -> list[int]:
    """The sample of each PPS edge: the first, then one closing each period."""
    edges = [FIRST_EDGE]
    for length in periods:
        edges.append(edges[-1] + length)
    return edges


def polls(periods: list[int]) -> list[Poll]:
    """The blocks the unit streams: every sample up to the last edge, and a block past it."""
    total = edges_of(periods)[-1] + BLOCK
    blocks = -(-(total - FIRST_BLOCK) // BLOCK)
    return [Poll(FIRST_BLOCK), Poll(0), *[Poll(BLOCK)] * blocks]


class ReaderQueue:
    """The reader's queue: keeps each chunk as the collector process would receive it.

    Once the unit has streamed its last block, it signals the reader to stop, as
    ``-t`` and ``--stop`` do.
    """

    def __init__(self, unit: FakeUnit) -> None:
        self.unit = unit
        self.items = []

    def put(self, item) -> None:
        self.items.append(pickle.loads(pickle.dumps(item)))
        if not self.unit.polls:
            signal.raise_signal(signal.SIGALRM)


class CollectorQueue:
    def __init__(self, items) -> None:
        self.items = list(items)

    def get(self):
        return self.items.pop(0) if self.items else None

    def qsize(self) -> int:
        return len(self.items)


@pytest.fixture(autouse=True)
def restore_sigalrm():
    """The reader installs its own SIGALRM handler; put the old one back."""
    saved = signal.getsignal(signal.SIGALRM)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, saved)


@pytest.fixture
def periods() -> list[int]:
    """The samples of each PPS period streamed; a test parametrizes it to change them."""
    return [SECOND] * SECONDS


@pytest.fixture
def scope(monkeypatch, periods):
    """The fake unit, streaming the synthetic lines; the helper process runs here."""
    sdk = FakePicoSDK()
    sdk.install(monkeypatch)
    monkeypatch.setattr(spawn_helper, "call", lambda function, *args: function(*args))
    monkeypatch.delitem(sys.modules, "drivers.picoscope_adapter", raising=False)
    first_second = int(time.time())
    unit = FakeUnit(SERIAL, maximum_value=MAXIMUM_VALUE,
                    port0_word=Wiring(first_second, periods), polls=polls(periods))
    sdk.library.units.append(unit)
    yield unit, first_second
    sdk.uninstall()
    sys.modules.pop("drivers.picoscope_adapter", None)
    assert sdk.library.open_units == {}, "the unit was left open"


def acquire(unit: FakeUnit, argv: list[str]) -> tuple[monitor.Config, object, list]:
    """Open the unit as main() does, then run the real reader until the unit has streamed all."""
    config = monitor.process_arguments([*PICO_OPTIONS, *argv])
    _, device = monitor.open_device(config)
    queue = ReaderQueue(unit)
    reader(None, device, queue, config.ppsptp)
    assert unit.stopped
    return config, device, queue.items


def on_stream_time(chunks: list, first_second: int) -> list:
    """Each queued chunk with the time a run would have read it at, not this test's clock.

    The fake unit streams its seconds in a few milliseconds, so the reader's own
    times would judge every frame against one second (ADR 0015). A chunk is read
    once its last sample is in; the PicoScope's read latency is not measured yet
    (ADR 0015, 2), so 2 ms, the PPK2's.
    """
    timed = []
    streamed = 0
    for chunk, _ in chunks:
        streamed += len(chunk.ch_a)
        timed.append((chunk, first_second + (streamed - FIRST_EDGE) / SECOND + 0.002))
    return timed


def approx_each(values, abs: float) -> list:
    """``pytest.approx(values, abs=abs)`` item by item, for ``first_difference``.

    The same check as comparing the list with ``pytest.approx`` (each item
    within ``abs``, no relative tolerance, the same length), reported at its
    first differing item instead of over a whole second's rows.
    """
    return [pytest.approx(value, abs=abs) for value in values]


@pytest.mark.parametrize(("actual", "equal"), [
    ([21.0, 1_000.0], True),
    ([21.0 + 5.9e-5, 1_000.0 - 5.9e-5], True),
    ([21.0 + 6.1e-5, 1_000.0], False),
    ([21.0, 1_000.0 - 6.1e-5], False),
    ([21.0, 1_000.0 * (1 + 1e-6)], False),  # 1e-3 off: no relative tolerance
    ([21.0], False),
    ([21.0, 1_000.0, 0.0], False),
    ([], False),
])
def test_approx_each_checks_what_pytest_approx_of_the_list_checks(actual, equal):
    # The long comparisons below moved from `== pytest.approx(list, abs=6e-5)`
    # to `first_difference(..., approx_each(list, abs=6e-5))`: both agree.
    expected = [21.0, 1_000.0]
    assert (actual == pytest.approx(expected, abs=6e-5)) is equal
    assert (first_difference(actual, approx_each(expected, abs=6e-5)) is None) is equal


def rows(path) -> list[tuple[str, int, float]]:
    """The output as (second, microseconds, current_mA) rows."""
    parsed = []
    for line in path.read_text().splitlines():
        stamp, current = line.split(" ; ")
        second, micros = stamp.split(".")
        parsed.append((second, int(micros), float(current)))
    return parsed


class TestPpsPtp:
    """The PPS edge on D0 opens each second, the frame on D1 labels it."""

    @pytest.fixture
    def run(self, scope, tmp_path, caplog, monkeypatch):
        unit, first_second = scope
        # This host may lack the GPIO stack that sends the frames; D1 is synthetic.
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)

        def run(samples):
            config, device, chunks = acquire(unit, ["-s", str(samples)])
            assert config.ppsptp
            out = tmp_path / "out.csv"
            with caplog.at_level(logging.INFO, logger="Data collector"):
                data_collector(str(out), config.samples, device,
                               CollectorQueue(on_stream_time(chunks, first_second)))
            return rows(out), first_second

        return run

    def test_full_rate_rows_are_the_samples_of_each_second(self, run, caplog):
        output, first_second = run(SECOND)

        assert len(output) == SECONDS * SECOND
        for second in range(SECONDS):
            block = output[second * SECOND:(second + 1) * SECOND]
            assert {row[0] for row in block} == {str(first_second + second)}
            assert first_difference([row[1] for row in block],
                                    list(range(0, 1_000_000, 10))) is None
            # The second opens on its PPS edge: row i is sample i after it.
            first = FIRST_EDGE + second * SECOND
            assert first_difference([row[2] for row in block], approx_each(
                [expected_mA(first + i) for i in range(SECOND)], abs=6e-5)) is None
        assert caplog.messages.count(f"PPS period = {SECOND} samples") == SECONDS
        assert f"FIRST Unix time found: {first_second}" in caplog.messages
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]

    def test_reduced_rate_rows_average_each_second(self, run):
        output, first_second = run(100)

        assert first_difference([row[0] for row in output], [
            str(first_second + second) for second in range(SECONDS) for _ in range(100)]) is None
        assert first_difference([row[1] for row in output],
                                list(range(0, 1_000_000, 10_000)) * SECONDS) is None
        expected = [mean(expected_mA(FIRST_EDGE + second * SECOND + row * 1000 + i)
                         for i in range(1000))
                    for second in range(SECONDS) for row in range(100)]
        assert [row[2] for row in output] == pytest.approx(expected, abs=6e-5)

    # ADR 0026: a period's N samples are spread over its second, whatever N.
    SPREAD = [99_996, 100_002, 99_500, 100_500]

    @pytest.mark.parametrize("periods", [SPREAD], ids=["off-nominal"])
    @pytest.mark.parametrize("samples", [SECOND, 100, 7])
    def test_each_period_is_spread_over_its_second(self, run, periods, samples, caplog):
        output, first_second = run(samples)

        expected_stamps = []
        expected_mA_values = []
        for second, (edge, n) in enumerate(zip(edges_of(periods), periods)):
            starts = bucket_starts(n, samples) + [n]
            for start, end in zip(starts, starts[1:]):
                expected_stamps.append((str(first_second + second), spread_offset(start, n)))
                expected_mA_values.append(mean(expected_mA(edge + i) for i in range(start, end)))
        assert first_difference([(row[0], row[1]) for row in output], expected_stamps) is None
        assert first_difference([row[2] for row in output],
                                approx_each(expected_mA_values, abs=6e-5)) is None
        # The rows per second: N at the full rate, else min(R, N).
        per_second = [sum(1 for row in output if row[0] == str(first_second + second))
                      for second in range(len(periods))]
        assert per_second == [n if samples == SECOND else min(samples, n) for n in periods]
        # Each second's last row, as literals: its last bucket's first sample,
        # floor((R - 1) N / R), at that sample's position (the last sample at
        # the full rate, 999 990 for every N here).
        last = {}
        for row in output:
            last[row[0]] = row[1]
        assert list(last.values()) == {
            SECOND: [999_990, 999_990, 999_990, 999_990],
            100: [990_000, 989_990, 990_000, 990_000],
            7: [857_134, 857_143, 857_136, 857_134],
        }[samples]
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


class TestNoPpsPtp:
    """No PPS: a continuous timeline from the first read's system time, 10 us a sample."""

    @pytest.fixture
    def run(self, scope, tmp_path):
        unit, _ = scope

        def run(samples):
            config, device, chunks = acquire(unit, ["--no-pps-ptp", "-s", str(samples)])
            assert not config.ppsptp
            out = tmp_path / "out.csv"
            data_collector_noptp(str(out), config.samples, device, CollectorQueue(chunks))
            first_read = chunks[0][1]
            streamed = sum(len(chunk.ch_a) for chunk, _ in chunks)
            return rows(out), first_read, streamed

        return run

    @staticmethod
    def stamps(output) -> list[str]:
        return [f"{second}.{micros:06d}" for second, micros, _ in output]

    @staticmethod
    def timeline(first_read: float, samples: range) -> list[str]:
        """The stamp of each sample: the first read's time plus 10 us per sample before it."""
        return [f"{first_read + k * 1e-5:.6f}" for k in samples]

    def test_full_rate_rows_are_the_samples_after_the_warm_up(self, run):
        output, first_read, streamed = run(SECOND)

        # The first half second is dropped (NOPTP_WARMUP_S), the rest kept whole.
        kept = range(SECOND // 2, streamed)
        assert first_difference(self.stamps(output), self.timeline(first_read, kept)) is None
        assert first_difference([row[2] for row in output],
                                approx_each([expected_mA(k) for k in kept], abs=6e-5)) is None

    def test_reduced_rate_rows_average_consecutive_samples(self, run):
        output, first_read, streamed = run(1000)

        # A row every 100 samples, 1 ms, stamped at its first one.
        starts = range(SECOND // 2, streamed, 100)
        assert self.stamps(output) == self.timeline(first_read, starts)
        expected = [mean(expected_mA(k) for k in range(start, min(start + 100, streamed)))
                    for start in starts]
        assert [row[2] for row in output] == pytest.approx(expected, abs=6e-5)

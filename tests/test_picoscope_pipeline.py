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
    """PORT0's word at the k-th sample: the PPS on D0, the Unix time on D1."""

    def __init__(self, first_second: int) -> None:
        self.frames = [rs232_serialize(first_second + second, data_bits=32, parity="even",
                                       stop_bits=1)
                       for second in range(SECONDS + 1)]

    def __call__(self, k: int) -> int:
        word = OTHER_LINES | 0b10  # D1 idles high
        if k < FIRST_EDGE:
            return word
        second, offset = divmod(k - FIRST_EDGE, SECOND)
        if offset < PPS_SAMPLES:
            word |= 0b01
        bit = (offset - FRAME_DELAY) // BIT
        frame = self.frames[second]
        if offset >= FRAME_DELAY and bit < len(frame) and frame[bit] == "0":
            word &= ~0b10
        return word


def polls() -> list[Poll]:
    """The blocks the unit streams: every sample up to the last edge, and a block past it."""
    total = FIRST_EDGE + SECONDS * SECOND + BLOCK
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
def scope(monkeypatch):
    """The fake unit, streaming the synthetic lines; the helper process runs here."""
    sdk = FakePicoSDK()
    sdk.install(monkeypatch)
    monkeypatch.setattr(spawn_helper, "call", lambda function, *args: function(*args))
    monkeypatch.delitem(sys.modules, "drivers.picoscope_adapter", raising=False)
    first_second = int(time.time())
    unit = FakeUnit(SERIAL, maximum_value=MAXIMUM_VALUE, port0_word=Wiring(first_second),
                    polls=polls())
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
            assert [row[1] for row in block] == list(range(0, 1_000_000, 10))
            # The second opens on its PPS edge: row i is sample i after it.
            first = FIRST_EDGE + second * SECOND
            assert [row[2] for row in block] == pytest.approx(
                [expected_mA(first + i) for i in range(SECOND)], abs=6e-5)
        assert caplog.messages.count(f"PPS period = {SECOND} samples") == SECONDS
        assert f"FIRST Unix time found: {first_second}" in caplog.messages
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]

    def test_reduced_rate_rows_average_each_second(self, run):
        output, first_second = run(100)

        assert [row[0] for row in output] == [str(first_second + second)
                                              for second in range(SECONDS) for _ in range(100)]
        assert [row[1] for row in output] == list(range(0, 1_000_000, 10_000)) * SECONDS
        expected = [mean(expected_mA(FIRST_EDGE + second * SECOND + row * 1000 + i)
                         for i in range(1000))
                    for second in range(SECONDS) for row in range(100)]
        assert [row[2] for row in output] == pytest.approx(expected, abs=6e-5)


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
        assert self.stamps(output) == self.timeline(first_read, kept)
        assert [row[2] for row in output] == pytest.approx([expected_mA(k) for k in kept],
                                                           abs=6e-5)

    def test_reduced_rate_rows_average_consecutive_samples(self, run):
        output, first_read, streamed = run(1000)

        # A row every 100 samples, 1 ms, stamped at its first one.
        starts = range(SECOND // 2, streamed, 100)
        assert self.stamps(output) == self.timeline(first_read, starts)
        expected = [mean(expected_mA(k) for k in range(start, min(start + 100, streamed)))
                    for start in starts]
        assert [row[2] for row in output] == pytest.approx(expected, abs=6e-5)

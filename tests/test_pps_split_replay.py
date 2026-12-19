"""A missed PPS edge in a real capture is split into two seconds (ADR 0015 amendment 5).

The golden master's ``pps60`` capture (60 s, PPS/PTP, the read time of each
chunk recorded) holds no missed edge. Here it is replayed through
``data_collector()`` twice, as ``test_golden_master.py`` replays it (each chunk
through the PPK2 device's ``decode()`` with its read time): once as recorded,
once with one mid-capture PPS pulse cleared on D0, in memory, so that the two
periods around it merge into one of about 200 000 samples. The capture file is
only read.

The masked replay writes the two seconds the edge bounded under the labels the
recorded replay gives them: the merged period's first ``n // 2`` samples under
the first, the others under the second, each half spread over its own second
(ADR 0026). Every other second's lines are byte for byte the recorded replay's.
"""

import hashlib
import logging
import math

import pytest

from data_collector.data_collector import data_collector
from drivers.ppk2_adapter import Ppk2Device
from golden_support import COLLECTOR_FIXTURES, device_from_header, read_fixture, read_times_of
from period_spread_support import first_difference, offset_us

PPS60 = COLLECTOR_FIXTURES["pps60"]
FULL_RATE = 100_000
REDUCED_RATE = 1_000  # one of the golden master's rates
# The PPS pulse cleared: the 52nd rising edge of D0 (index 51), about 51 s in.
# The two periods it closes and opens last 99 997 and 100 001 samples: the
# merged period's midpoint lies two samples off the real edge.
MASKED_PULSE = 51


class _MaskingDevice:
    """The PPK2 device, its D0 cleared over [start, stop) of the stream's samples.

    It also records every D0 pulse it hands on, as (first high sample, first
    low sample after it).
    """

    def __init__(self, device, start=0, stop=0):
        self.device = device
        self.sample_rate_hz = device.sample_rate_hz
        self.start, self.stop = start, stop
        self.position = 0
        self.previous = 0
        self.pulses = []

    def decode(self, chunk):
        samples, channel_0, channel_1 = self.device.decode(chunk)
        channel_0 = list(channel_0)
        for i in range(len(channel_0)):
            sample = self.position + i
            if self.start <= sample < self.stop:
                channel_0[i] = 0
            if channel_0[i] and not self.previous:
                self.pulses.append([sample, None])
            elif self.previous and not channel_0[i]:
                self.pulses[-1][1] = sample
            self.previous = channel_0[i]
        self.position += len(channel_0)
        return samples, channel_0, channel_1


class _ReplayQueue:
    """The reader's queue, replayed: each chunk with its read time, then None."""

    def __init__(self, chunks, read_times):
        self.items = list(zip(chunks, read_times))
        self.next = 0

    def get(self):
        if self.next == len(self.items):
            return None
        self.next += 1
        return self.items[self.next - 1]

    def qsize(self):
        return len(self.items) - self.next


class Replay:
    """One replay's output, per label: its line count and digest, in file order.

    The lines of the labels in ``kept`` are kept whole; a full-rate file has
    about 6 million lines, too many to hold twice.
    """

    def __init__(self, path, kept):
        self.labels = []
        self.counts = {}
        self.digests = {}
        self.lines = {}
        digests = {}
        with path.open() as rows:
            for line in rows:
                label = int(line.split(".", 1)[0])
                if label not in digests:
                    assert label not in self.counts, f"label {label} written twice"
                    if self.labels:
                        self.digests[self.labels[-1]] = digests.pop(self.labels[-1]).hexdigest()
                    self.labels.append(label)
                    self.counts[label] = 0
                    digests[label] = hashlib.sha256()
                self.counts[label] += 1
                digests[label].update(line.encode())
                if label in kept:
                    self.lines.setdefault(label, []).append(line)
        for label, digest in digests.items():
            self.digests[label] = digest.hexdigest()

    def rows(self, label):
        """(offset_us, current text) of each kept line of `label`."""
        rows = []
        for line in self.lines[label]:
            stamp, current = line.rstrip("\n").split(" ; ")
            rows.append((int(stamp.split(".")[1]), current.strip()))
        return rows


def replay(header, chunks, read_times, rate, path, mask=(0, 0)):
    """Replay the capture through data_collector(); return the device and log records."""
    device = _MaskingDevice(Ppk2Device(device_from_header(header)), *mask)
    handler = _Records()
    logger = logging.getLogger("Data collector")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        data_collector(str(path), rate, device, _ReplayQueue(chunks, read_times))
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    return device, handler.records


class _Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.records = []

    def emit(self, record):
        self.records.append((record.levelno, record.getMessage()))


@pytest.fixture(scope="module")
def capture():
    if not PPS60.exists():
        pytest.skip(f"missing fixture {PPS60.name}; see tests/tools/")
    header, chunks = read_fixture(PPS60)
    return header, chunks, read_times_of(header, chunks)


@pytest.fixture(scope="module")
def recorded(capture, tmp_path_factory):
    """The full-rate replay as recorded: the D0 pulses, and the masked edge's seconds.

    Returns (pulses, first, second, replay): `first` is the label of the
    period the masked pulse closes, `second` the one it opens.
    """
    header, chunks, read_times = capture
    path = tmp_path_factory.mktemp("recorded") / "rows.csv"
    device, _ = replay(header, chunks, read_times, FULL_RATE, path)
    pulses = device.pulses
    # The written periods run edge to edge: a row per sample at the full rate,
    # so each label's line count is the gap between two consecutive rising
    # edges of D0, from the edge of the first label written.
    counts = Replay(path, kept=set())
    gaps = [b[0] - a[0] for a, b in zip(pulses, pulses[1:])]
    lengths = [counts.counts[label] for label in counts.labels]
    starts = [j for j in range(len(gaps)) if gaps[j:j + len(lengths)] == lengths]
    assert len(starts) == 1, "the written periods are not the D0 edges' periods"
    second = counts.labels[MASKED_PULSE - starts[0]]
    first = second - 1
    assert counts.labels == list(range(counts.labels[0], counts.labels[0] + len(lengths)))
    # The edge opens its second: the chunk holding it is read in that second.
    edge = pulses[MASKED_PULSE][0]
    assert math.floor(read_times[edge // 256]) == second
    return pulses, first, second, Replay(path, kept={first, second})


@pytest.fixture(scope="module")
def masked(capture, recorded, tmp_path_factory):
    """The full-rate replay with the pulse MASKED_PULSE cleared: (replay, log records)."""
    header, chunks, read_times = capture
    pulses, first, second, _ = recorded
    path = tmp_path_factory.mktemp("masked") / "rows.csv"
    device, records = replay(header, chunks, read_times, FULL_RATE, path,
                             mask=tuple(pulses[MASKED_PULSE]))
    assert [start for start, _ in device.pulses] == [
        start for k, (start, _) in enumerate(pulses) if k != MASKED_PULSE]
    return Replay(path, kept={first, second}), records


def merged_length(recorded):
    pulses, _, _, _ = recorded
    return pulses[MASKED_PULSE + 1][0] - pulses[MASKED_PULSE - 1][0]


def test_the_masked_pulse_merges_two_periods_of_the_recording(recorded):
    pulses, first, second, replay_ = recorded
    n1, n2 = replay_.counts[first], replay_.counts[second]
    assert (n1, n2) == (99_997, 100_001)
    assert merged_length(recorded) == n1 + n2
    # The midpoint is not the real edge: a split at it moves samples.
    assert n1 - (n1 + n2) // 2 == -2


def test_the_split_is_logged_once_as_a_warning(recorded, masked):
    _, first, second, _ = recorded
    _, records = masked
    n = merged_length(recorded)
    assert [(level, message) for level, message in records
            if message.startswith("missed PPS edge")] == [
        (logging.WARNING, f"missed PPS edge: a period of {n} samples; "
                          f"split into seconds {first} and {second}")]
    assert [message for level, message in records
            if level >= logging.ERROR and not message.startswith("no pps after")] == []
    assert [message for level, message in records if message.startswith("PPS period off")] == []


def test_every_second_keeps_its_label_and_the_split_ones_hold_the_halves(recorded, masked):
    _, first, second, plain = recorded
    split, _ = masked
    n = merged_length(recorded)
    assert split.labels == plain.labels
    assert split.counts[first] == n // 2
    assert split.counts[second] == n - n // 2
    for label in plain.labels:
        if label not in (first, second):
            assert (label, split.counts[label]) == (label, plain.counts[label])
            assert (label, split.digests[label]) == (label, plain.digests[label])


def test_the_split_seconds_hold_the_same_samples_in_order(recorded, masked):
    # A row per sample: the two seconds' currents, end to end, are the merged
    # period's samples, as the recording writes them; only the boundary moves,
    # to n // 2.
    _, first, second, plain = recorded
    split, _ = masked
    n = merged_length(recorded)
    plain_currents = [current for label in (first, second) for _, current in plain.rows(label)]
    split_first = [current for _, current in split.rows(first)]
    split_second = [current for _, current in split.rows(second)]
    assert len(split_first) == n // 2
    assert first_difference(split_first + split_second, plain_currents) is None


def test_the_split_seconds_offsets_are_their_halves_own(recorded, masked):
    # Each half spread over its own second: row j at j 10**6 / half rounded
    # half up, from .000000 to the last row before .999995, within ten
    # microseconds a sample of the recording's own row j, the halves being two
    # samples off the recorded periods.
    _, first, second, plain = recorded
    split, _ = masked
    n = merged_length(recorded)
    for label, half in ((first, n // 2), (second, n - n // 2)):
        offsets = [offset for offset, _ in split.rows(label)]
        assert first_difference(offsets, [offset_us(j, half) for j in range(half)]) is None
        recorded_offsets = [offset for offset, _ in plain.rows(label)]
        shift = abs(len(recorded_offsets) - half)
        assert shift == 2
        worst = max(abs(a - b) for a, b in zip(offsets, recorded_offsets))
        assert 0 < worst <= 10 * shift + 1


def test_a_reduced_rate_writes_each_split_second_at_its_rate(capture, recorded, tmp_path):
    # At -s 1000 each half gives 1000 rows, every other second's lines are the
    # recording's own.
    header, chunks, read_times = capture
    pulses, first, second, _ = recorded
    plain_path = tmp_path / "plain.csv"
    split_path = tmp_path / "split.csv"
    replay(header, chunks, read_times, REDUCED_RATE, plain_path)
    _, records = replay(header, chunks, read_times, REDUCED_RATE, split_path,
                        mask=tuple(pulses[MASKED_PULSE]))
    plain = Replay(plain_path, kept=set())
    split = Replay(split_path, kept={first, second})
    n = merged_length(recorded)

    assert split.labels == plain.labels
    assert (split.counts[first], split.counts[second]) == (REDUCED_RATE, REDUCED_RATE)
    for label in plain.labels:
        if label not in (first, second):
            assert (label, split.digests[label]) == (label, plain.digests[label])
    for label, half in ((first, n // 2), (second, n - n // 2)):
        assert [offset for offset, _ in split.rows(label)] == [
            offset_us(i * half // REDUCED_RATE, half) for i in range(REDUCED_RATE)]
    assert [message for _, message in records if message.startswith("missed PPS edge")] == [
        f"missed PPS edge: a period of {n} samples; split into seconds {first} and {second}"]

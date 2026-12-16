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
import logging
import statistics

import pytest

from data_collector.data_collector import NO_PPS_EXIT_CODE, NO_PPS_TIMEOUT_S, data_collector
from period_spread_support import bucket_starts, first_difference, spread_lines
from period_spread_support import offset_us as spread_offset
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
            and not record.getMessage().startswith(("PPS period", "no pps after", "not enough samples"))]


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


def test_missed_pps_edge_drops_the_double_period(run, caplog):
    # No edge marks the second inside a double period: its rows are dropped,
    # and the label moves by two.
    labels = run(stream([SECOND, SECOND, 2 * SECOND, SECOND], normal_frames(5)))

    assert labels == [FIRST, FIRST + 1, FIRST + 4]
    assert problems(caplog) == [
        f"UNIX time (IN): {FIRST + 3} is a second frame in second {FIRST + 2}; ignored",
        f"missed PPS edge: a period of {2 * SECOND} samples; "
        f"seconds {FIRST + 2} to {FIRST + 3} dropped",
    ]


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
    # ADR 0013: the D1 bit size, the PPS period and the sample-loss warning all
    # assume 100 000 samples/s, so another rate would be stamped wrongly without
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
# unchanged. The partial period before the first edge no longer logs `not enough
# samples`; the labeller's own errors for dropped periods still are.

dc_module = importlib.import_module("data_collector.data_collector")
NOT_ENOUGH = "not enough samples"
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
    "missed-edge": ([SECOND, 99_996, 2 * SECOND, 100_002],
                    {0: 0, 1: 1, 2: 2, 3: 4},
                    {0: 0, 1: 1, 3: 4},
                    [missed_edge(2 * SECOND, FIRST + 2, FIRST + 3)]),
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
    "missed-edge-at-the-end": ([SECOND, 99_996, 2 * SECOND],
                               {0: 0, 1: 1, 2: 2},
                               {0: 0, 1: 1},
                               [missed_edge(2 * SECOND, FIRST + 2, FIRST + 3)]),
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
    assert not [m for m in caplog.messages if m.startswith(NOT_ENOUGH)]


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
    # Its 5 000 samples were spread, warned about as `not enough samples` at a
    # rate of a row per sample, and dropped; now they are only dropped.
    out = run_collector(tmp_path, caplog, rate, stream([SECOND] * 3, normal_frames(3)))

    assert [second for second, _, _ in _rows(out)][::min(rate, SECOND)] == [
        FIRST, FIRST + 1, FIRST + 2]
    assert row_builds == [SECOND] * 3
    assert not [m for m in caplog.messages if m.startswith(NOT_ENOUGH)]
    assert error_messages(caplog) == []


def test_a_period_before_the_anchor_is_not_built(tmp_path, caplog, row_builds):
    # The first frame fails parity: FIRST's period closes before any anchor.
    frames = normal_frames(4)
    frames[0] = frame(FIRST, bits=corrupt_parity(FIRST))
    out = run_collector(tmp_path, caplog, RATE, stream([SECOND] * 4, frames))

    assert [second for second, _, _ in _rows(out)][::RATE] == [FIRST + 1, FIRST + 2, FIRST + 3]
    assert row_builds == [SECOND] * 3


@pytest.mark.parametrize("name", ["split-second", "missed-edge", "pps-lost-for-seconds"])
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

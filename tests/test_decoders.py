"""Unit tests for the PPK2 digital-channel decoders and the second labeller.

These run without hardware. The Unix-time decoder is validated end-to-end
against the trusted RS232 serializer: a known timestamp is serialized, expanded
to ``bit_size`` samples per bit, chopped into PPK2-sized chunks and fed to the
decoder, which must reconstruct the original timestamp. The labeller (ADR 0015)
is driven by its two calls, as the collector makes them.
"""

import logging
import random

import pytest

from data_collector.decoders import (
    PERIOD_TOLERANCE,
    TIMESTAMP_FRAME_BITS,
    PpsDetector,
    SecondLabeller,
    UnixTimeDecoder,
)
from serialize import rs232_deserialize, rs232_serialize
from unix_time.unix_time import TIMESTAMP_DATA_BITS, TIMESTAMP_PARITY, TIMESTAMP_STOP_BITS

BIT_SIZE = 909  # production value: round(100000 / 110)


def test_the_decoders_frame_is_the_senders():
    # The decoder frames on TIMESTAMP_FRAME_BITS (ADR 0012); the sender's
    # constants make the frame it clocks out. A layout changed on one side only
    # would desync the decoder without any error.
    frame = rs232_serialize(0, data_bits=TIMESTAMP_DATA_BITS, parity=TIMESTAMP_PARITY,
                            stop_bits=TIMESTAMP_STOP_BITS)
    assert len(frame) == TIMESTAMP_FRAME_BITS == 35


def _build_stream(timestamp, bit_size=BIT_SIZE, idle_before=2000, idle_after=2000):
    """Build a digital-line stream (idle-high) carrying one serialized timestamp."""
    frame = rs232_serialize(timestamp, data_bits=32, parity="even", stop_bits=1)
    stream = [1] * idle_before
    for bit in frame:
        stream += [int(bit)] * bit_size
    stream += [1] * idle_after
    return stream


def _chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _decode_all(stream, chunk_size, bit_size=BIT_SIZE):
    """Feed the stream to a fresh decoder in fixed-size chunks; return decoded timestamps."""
    decoder = UnixTimeDecoder(bit_size=bit_size)
    decoded = []
    for chunk in _chunks(stream, chunk_size):
        found, bits = decoder.process(chunk)
        if found:
            assert len(bits) == 35  # 32 data + start + parity + stop
            decoded.append(
                rs232_deserialize("".join(str(b) for b in bits), data_bits=32, parity="even", stop_bits=1)
            )
    return decoded


class TestUnixTimeDecoder:
    @pytest.mark.parametrize("chunk_size", [200, 250, 256, 512, 1024])
    def test_roundtrip_single_timestamp(self, chunk_size):
        ts = 1781018634
        decoded = _decode_all(_build_stream(ts), chunk_size)
        assert decoded == [ts]

    @pytest.mark.parametrize("ts", [0, 1, 2**31, 2**32 - 1, 1700000000])
    def test_roundtrip_various_timestamps(self, ts):
        decoded = _decode_all(_build_stream(ts), chunk_size=256)
        assert decoded == [ts]

    def test_two_consecutive_timestamps(self):
        ts = 1781018634
        stream = _build_stream(ts, idle_after=2000) + _build_stream(ts + 1, idle_before=2000)
        decoded = _decode_all(stream, chunk_size=256)
        assert decoded == [ts, ts + 1]

    def test_idle_line_yields_nothing(self):
        decoder = UnixTimeDecoder(bit_size=BIT_SIZE)
        for _ in range(50):
            assert decoder.process([1] * 256) == (False, None)


class TestUnixTimeDecoderChunkAlignment:
    """The phase between the serialized frame and the reader's chunk boundaries
    is arbitrary: the PPK2 USB reads are not locked to the PPS or to the
    serializer, so it differs per acquisition and drifts within one.

    A bit edge landing exactly on a chunk boundary used to corrupt the frame:
    the finished run's accumulated length was merged into the *next* run instead
    of being counted, so its bits vanished and the following bit was inflated.
    On the recorded bench capture, 64 of the 256 possible alignments corrupted at
    least one frame. Most corruptions are caught by the parity check, but some
    decode to a valid timestamp one second off, which passes the ADR 0005
    plausibility gate and would silently shift the whole series from the anchor.
    """

    # Production chunk: SERIAL_READ_SIZE (1024 bytes) / 4 bytes per sample.
    CHUNK = 256

    @pytest.mark.parametrize("idle_before", [1094, 1350, 972, 1031, 1135])
    def test_edge_on_a_chunk_boundary_still_decodes(self, idle_before):
        # Phases that put a bit transition exactly on a chunk boundary. 1094 and
        # 1350 used to decode as ts + 1 (parity-valid, clock-plausible, and
        # therefore silent); the others produced parity errors or wild values.
        ts = 1781018634
        assert _decode_all(_build_stream(ts, idle_before=idle_before), self.CHUNK) == [ts]

    def test_every_frame_alignment_decodes(self):
        # Exhaustive over one full alignment period: the phase repeats every
        # CHUNK samples, so this covers every boundary relationship the reader
        # can present. 68 of these 256 phases used to fail.
        ts = 1781018634
        failures = [
            idle_before
            for idle_before in range(BIT_SIZE, BIT_SIZE + self.CHUNK)
            if _decode_all(_build_stream(ts, idle_before=idle_before), self.CHUNK) != [ts]
        ]
        assert failures == []

    def test_alignment_holds_for_consecutive_frames(self):
        # A misaligned frame must not leave the decoder out of step for the next
        # second either: mid-stream the increment-only correction would hide a
        # wrong value while quietly logging a time inconsistency every second.
        ts = 1781018634
        stream = _build_stream(ts, idle_before=1094) + _build_stream(ts + 1, idle_before=2000)
        assert _decode_all(stream, self.CHUNK) == [ts, ts + 1]

    def test_frame_starting_mid_stream_is_not_mis_framed(self):
        # Acquisition can begin with the line already low, part-way through a
        # frame. Syncing on the falling edge means that partial frame is
        # discarded rather than latched onto at the wrong bit offset -- which
        # used to yield a parity-valid but wrong timestamp.
        ts = 1781018634
        stream = _build_stream(ts, idle_before=0)
        assert _decode_all(stream, self.CHUNK) == [ts]

    @pytest.mark.parametrize("chunk_size", [200, 250, 256, 512, 1024, 2048])
    def test_alignment_is_independent_of_the_reader_chunk_size(self, chunk_size):
        # Production reads 256 samples at a time (SERIAL_READ_SIZE / 4 bytes),
        # but the framing must not depend on that number. Sweeping a full
        # alignment period at each size also covers runs that fall entirely
        # inside one chunk, which only happens when chunk_size > BIT_SIZE.
        ts = 1781018634
        failures = [
            idle_before
            for idle_before in range(BIT_SIZE, BIT_SIZE + chunk_size)
            if _decode_all(_build_stream(ts, idle_before=idle_before), chunk_size) != [ts]
        ]
        assert failures == []


class TestPpsDetector:
    def test_low_line_accumulates_without_detection(self):
        det = PpsDetector()
        assert det.process([0] * 1000) == (False, None)
        assert det.current_pps_len == 1000
        assert det.ppscount == 0

    def test_detects_pulse_after_threshold(self, caplog):
        det = PpsDetector()
        det.process([0] * 1000)  # build up current_pps_len above the pps_len+10 guard
        with caplog.at_level(logging.INFO, logger="Data collector"):
            found, index = det.process([0, 0, 0] + [1] * 50)
        assert found is True
        assert index == 3
        assert det.ppscount == 1
        # current_pps_len is reset to the length of the high tail of the chunk.
        assert det.current_pps_len == 50
        # The measured period must include the low samples of this chunk that
        # precede the edge (1000 + 3), not just what was carried in: that figure
        # is what the short-period warning below is compared against.
        assert "PPS period = 1003 samples" in caplog.text

    def test_early_pulse_rejected_before_threshold(self):
        det = PpsDetector()
        # current_pps_len starts at 0, below the pps_len+10 guard: no detection.
        assert det.process([1] * 5) == (False, None)
        assert det.ppscount == 0

    def test_pulse_at_the_guard_boundary_is_still_rejected(self):
        # The guard is strict (> pps_len + 10 == 13): a pulse seen after exactly
        # 13 accumulated low samples is still an early detection.
        det = PpsDetector()
        det.process([0] * 13)
        assert det.current_pps_len == 13
        assert det.process([0, 0] + [1] * 10) == (False, None)
        assert det.ppscount == 0

    def test_pulse_one_sample_past_the_guard_is_accepted(self):
        det = PpsDetector()
        det.process([0] * 14)
        found, index = det.process([0, 0] + [1] * 10)
        assert (found, index) == (True, 2)
        assert det.ppscount == 1

    def test_ppscount_increments_across_pulses(self):
        det = PpsDetector()
        det.process([0] * 1000)
        det.process([0, 0, 0] + [1] * 10)  # first pulse
        det.process([0] * 1000)
        found, _ = det.process([0] * 5 + [1] * 10)  # second pulse
        assert found is True
        assert det.ppscount == 2


class TestPpsDetectorDiagnostics:
    """The detector's two alarms. A PPS that dies silently, or a period that
    quietly shortens, corrupts every timestamp downstream, so the warnings are
    part of the contract -- not incidental logging."""

    def test_short_period_warns(self, caplog):
        det = PpsDetector(expected_period_samples=1000)
        det.process([0] * 500)  # only half the expected period before the edge
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            found, _ = det.process([0] * 4 + [1] * 10)
        assert found is True
        assert "PPS period = 504 samples" in caplog.text

    def test_period_at_or_above_the_expectation_does_not_warn(self, caplog):
        # Strictly shorter than expected warns; exactly the expected period is
        # nominal. Pins the comparison's direction and its boundary.
        det = PpsDetector(expected_period_samples=1000)
        det.process([0] * 996)
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            found, _ = det.process([0] * 4 + [1] * 10)
        assert found is True
        assert det.current_pps_len == 10
        assert caplog.text == ""

    def test_missing_pps_is_reported_after_the_security_window(self, caplog):
        # No edge for `security` samples: the line is dead and it must say so.
        det = PpsDetector(security=100)
        with caplog.at_level(logging.ERROR, logger="Data collector"):
            # Three chunks take the accumulator to 150; the fourth call sees it
            # past the window and raises the alarm.
            for _ in range(4):
                assert det.process([0] * 50) == (False, None)
        assert "no pps after 100 samples" in caplog.text
        assert det.ppscount == 0

    def test_no_alarm_while_still_inside_the_security_window(self, caplog):
        det = PpsDetector(security=100)
        with caplog.at_level(logging.ERROR, logger="Data collector"):
            det.process([0] * 50)
            det.process([0] * 50)  # current_pps_len reaches exactly 100, not past it
        assert "no pps" not in caplog.text

    def test_a_dead_line_is_reported_once_per_period(self, caplog):
        # ADR 0013 A19: one line per chunk, about 380 a second, flooded the service log.
        # Past the window, one line per expected period, naming the samples it marks.
        det = PpsDetector(security=100, expected_period_samples=1000)
        with caplog.at_level(logging.ERROR, logger="Data collector"):
            for _ in range(50):  # 2500 samples without an edge
                det.process([0] * 50)
        assert caplog.messages == ["no pps after 100 samples", "no pps after 1100 samples",
                                   "no pps after 2100 samples"]

    def test_an_edge_restarts_the_report(self, caplog):
        det = PpsDetector(security=100, expected_period_samples=1000)
        with caplog.at_level(logging.ERROR, logger="Data collector"):
            for _ in range(30):  # 1500 samples: reported at 100 and 1100
                det.process([0] * 50)
            assert det.process([0] * 5 + [1] * 10)[0] is True
            for _ in range(4):  # 10 + 150 samples past the edge: reported at 100 again
                det.process([0] * 50)
        assert caplog.messages == ["no pps after 100 samples", "no pps after 1100 samples",
                                   "no pps after 100 samples"]


class TestSecondLabeller:
    """Labels from the PPS count; frames judged at their read time (ADR 0015)."""

    T = 1_800_000_000

    def anchored(self):
        """A labeller anchored on second T, its first edge passed."""
        labeller = SecondLabeller()
        assert labeller.close_period(40_000) is None  # the partial first period
        labeller.frame(self.T, self.T + 0.32)
        return labeller

    def test_jittery_periods_never_drift(self):
        # Real periods run 99 996 to 100 004 samples (docs/hardware-validation.md,
        # V1). Cumulative rounding gives one more per period, whatever the jitter
        # adds up to.
        labeller = self.anchored()
        periods = [99_997, 100_003, 99_996, 100_002, 100_001, 99_999] * 200
        labels = [labeller.close_period(n) for n in periods]
        assert labels == list(range(self.T, self.T + len(periods)))

    def test_nothing_is_written_before_the_anchor(self, caplog):
        labeller = SecondLabeller()
        with caplog.at_level(logging.INFO, logger="Data collector"):
            assert labeller.close_period(30_000) is None
            labeller.frame(None, self.T + 0.3)
            assert labeller.close_period(100_000) is None
        assert "unable to find first unix time after 1 seconds, value deserialization error" \
            in caplog.messages
        assert labeller.label is None

    def test_on_time_is_the_read_second_exactly(self, caplog):
        # A frame read as its second ends, or a millisecond later, is not on time.
        labeller = SecondLabeller()
        labeller.close_period(30_000)
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            for late in (1.0, 1.001):
                labeller.frame(self.T, self.T + late)
                assert labeller.label is None
        labeller.frame(self.T, self.T + 0.999)
        assert labeller.label == self.T

    def test_a_frame_after_a_pre_edge_anchor_does_not_anchor_again(self):
        labeller = SecondLabeller()
        labeller.frame(self.T, self.T + 0.5)       # before any edge: pending
        labeller.frame(self.T + 7, self.T + 7.5)   # ignored until the edge
        assert labeller.close_period(60_000) is None
        assert labeller.label == self.T + 1
        assert labeller.close_period(100_000) == self.T + 1

    def test_a_triple_period_drops_its_three_seconds(self, caplog):
        labeller = self.anchored()
        assert labeller.close_period(100_000) == self.T
        with caplog.at_level(logging.ERROR, logger="Data collector"):
            assert labeller.close_period(300_001) is None
        assert labeller.label == self.T + 4
        assert caplog.messages == [f"missed PPS edge: a period of 300001 samples; "
                                   f"seconds {self.T + 1} to {self.T + 3} dropped"]

    def test_a_late_frame_restarts_the_resync_count(self, caplog):
        # Two periods agree on +5; a period whose only frame is late restarts the
        # count; two more agree: no three consecutive periods do.
        labeller = self.anchored()
        labeller.close_period(100_000)
        for k in (1, 2):
            labeller.frame(self.T + k + 5, self.T + k + 5.3)
            labeller.close_period(100_000)
        labeller.frame(self.T + 2, self.T + 3.2)   # late: the previous second
        labeller.close_period(100_000)
        for k in (4, 5):
            labeller.frame(self.T + k + 5, self.T + k + 5.3)
            labeller.close_period(100_000)
        assert labeller.label == self.T + 6
        assert not [m for m in caplog.messages if m.startswith("labels resynced")]

    def test_frames_not_on_time_never_resync(self):
        # Three periods off by the same +5, but read in their own second: each is
        # a mismatch (a corruption), never a drift.
        labeller = self.anchored()
        labeller.close_period(100_000)
        for k in (1, 2, 3, 4):
            labeller.frame(self.T + k + 5, self.T + k + 0.3)
            labeller.close_period(100_000)
        assert labeller.label == self.T + 5

    # Period T+3's frames, each (value, read time), between two periods agreeing
    # on +5 and two more: anything but one on-time frame off by +5 restarts the
    # count (ADR 0015, item 6).
    INTERRUPTIONS = {
        "frameless": [],
        "late-beside-agreeing": [(T + 2, T + 3.2), (T + 8, T + 8.3)],
        "duplicate": [(T + 8, T + 8.3), (T + 8, T + 8.4)],
        "mismatch-not-on-time": [(T + 8, T + 3.3)],
        "deserialize-error": [(None, T + 3.3)],
        "confirming": [(T + 3, T + 3.3)],
        "another-offset": [(T + 9, T + 9.3)],
    }

    def run_with_period_3(self, frames):
        """Periods T+1 to T+5 agree on +5 (on time: a clock 5 s ahead), but T+3 holds `frames`."""
        labeller = self.anchored()
        labeller.close_period(100_000)
        for k in (1, 2, 3, 4, 5):
            agreeing = [(self.T + k + 5, self.T + k + 5.3)]
            for value, read_time in frames if k == 3 else agreeing:
                labeller.frame(value, read_time)
            labeller.close_period(100_000)
        return labeller

    @pytest.mark.parametrize("frames", list(INTERRUPTIONS.values()), ids=list(INTERRUPTIONS))
    def test_any_other_period_restarts_the_resync_count(self, caplog, frames):
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            labeller = self.run_with_period_3(frames)
        assert labeller.label == self.T + 6
        assert not [m for m in caplog.messages if m.startswith("labels resynced")]

    def test_three_agreeing_periods_in_a_row_resync(self, caplog):
        # The same run with T+3 agreeing too: the count reaches three there, so
        # each case above would resync but for its period.
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            labeller = self.run_with_period_3([(self.T + 8, self.T + 8.3)])
        assert labeller.label == self.T + 11
        assert [m for m in caplog.messages if m.startswith("labels resynced")] == [
            f"labels resynced by +5 s from second {self.T + 9}: "
            f"3 consecutive on-time frames agree"]


class TestPeriodOffItsLength:
    """A period off its nominal length is not one second's rows (ADR 0015 amendment 4).

    A spurious edge splits a second into short periods, and a gap short of two
    periods rounds to one: once anchored, a period more than 0.5 % off the
    nominal length (500 samples at 100 000) is dropped with one ERROR, its
    samples still counting toward the later labels, and it resets the resync
    streak. A missed edge keeps its own error only, and counts toward a resync
    as before; frames are judged as before; nothing changes before the anchor.
    When the dropped period is the anchor's own (the reference period), the
    anchor is dropped too and the next on-time frame anchors again.
    """

    T = 1_800_000_000
    OFF = "PPS period off its length"
    UNANCHORED = "the anchor's period is off its length: waiting for another on-time Unix time frame"

    def anchored(self, nominal_period=100_000):
        """A labeller anchored on second T, its first edge passed (T is the reference period)."""
        labeller = SecondLabeller(nominal_period=nominal_period)
        assert labeller.close_period(nominal_period * 2 // 5) is None  # partial first period
        labeller.frame(self.T, self.T + 0.32)
        assert labeller.label == self.T
        return labeller

    def primed(self, nominal_period=100_000):
        """Anchored on T and T written: the current period T+1 is not the reference one."""
        labeller = self.anchored(nominal_period)
        assert labeller.close_period(nominal_period) == self.T
        labeller.frame(self.T + 1, self.T + 1.32)
        return labeller

    @staticmethod
    def errors(caplog):
        return [(r.levelno, r.getMessage()) for r in caplog.records
                if r.getMessage().startswith(TestPeriodOffItsLength.OFF)]

    def test_the_tolerance_is_half_a_percent(self):
        assert PERIOD_TOLERANCE == 0.005

    @pytest.mark.parametrize("n", [99_500, 100_500, 99_996, 100_004, 99_759, 100_089, 100_000])
    @pytest.mark.parametrize("reference", [True, False], ids=["anchors-period", "later-period"])
    def test_a_period_within_500_samples_is_written(self, caplog, n, reference):
        # The anchor's own period and any later one share the bound.
        labeller = self.anchored() if reference else self.primed()
        closing = self.T if reference else self.T + 1
        with caplog.at_level(logging.DEBUG, logger="Data collector"):
            assert labeller.close_period(n) == closing
        assert labeller.label == closing + 1
        assert self.errors(caplog) == []
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    # The label after the dropped period, from T's edge: 100 000 + n samples,
    # rounded to whole periods (1 000 rounds to one, 50 000 half-way to two).
    @pytest.mark.parametrize(("n", "next_label"), [
        (99_499, 2), (100_501, 2), (99_000, 2), (101_000, 2), (50_000, 2), (1_000, 1),
        (130_000, 2), (149_999, 2)])
    def test_a_period_further_off_is_dropped_with_one_error(self, caplog, n, next_label):
        labeller = self.primed()
        with caplog.at_level(logging.DEBUG, logger="Data collector"):
            assert labeller.close_period(n) is None
        assert self.errors(caplog) == [(logging.ERROR, (
            f"PPS period off its length: {n} samples, not 100000 +- 500; "
            f"second {self.T + 1} dropped"))]
        # Nothing else is reported: the period held its confirming frame, and
        # it is not the anchor's own.
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
            self.errors(caplog)[0][1]]
        assert not [m for m in caplog.messages if m.startswith("missed PPS edge")]
        # Labels still count from the anchor's edge.
        assert labeller.label == self.T + next_label

    # Periods after the anchor, and the labels written: offsets from T, or None.
    @pytest.mark.parametrize(("periods", "expected"), [
        # A second split by a spurious edge near each end and mid-period.
        ([100_000, 1_000, 99_000, 100_000, 100_000], [0, None, None, 2, 3]),
        ([100_000, 49_000, 51_000, 100_000, 100_000], [0, None, None, 2, 3]),
        ([100_000, 51_000, 49_000, 100_000, 100_000], [0, None, None, 2, 3]),
        ([100_000, 99_000, 1_000, 100_000, 100_000], [0, None, None, 2, 3]),
        # Two spurious edges in one period.
        ([100_000, 30_000, 40_000, 30_000, 100_000], [0, None, None, None, 2]),
        # A gap rounding to one second: its 30 000 extra samples count on.
        ([100_000, 130_000, 100_000, 100_000], [0, None, 2, 3]),
        # 0.49 period ahead after a gap: the next periods still round down.
        ([100_000, 149_000, 100_000, 100_000], [0, None, 2, 3]),
        # Just past the bound both ways, which add up to two whole periods.
        ([100_000, 99_499, 100_501, 100_000], [0, None, None, 3]),
        # A short period rounding to one: the next is a full second further.
        ([100_000, 60_000, 100_000, 100_000], [0, None, 2, 3]),
        # A short period rounding to none: the next keeps its label.
        ([100_000, 40_000, 100_000, 100_000], [0, None, 1, 2]),
    ])
    def test_a_dropped_period_still_counts_toward_later_labels(self, periods, expected):
        labeller = self.anchored()
        labels = [labeller.close_period(n) for n in periods]
        assert labels == [None if e is None else self.T + e for e in expected]

    def test_later_labels_match_a_run_without_the_split(self):
        # The same samples with and without a spurious edge in the third period:
        # only that second's label is missing, every other is identical.
        jitter = [99_997, 100_003, 99_996, 100_002, 100_001, 99_999] * 20
        plain = self.anchored()
        plain_labels = [plain.close_period(n) for n in jitter]
        split = self.anchored()
        split_labels = []
        for k, n in enumerate(jitter):
            if k == 2:
                split_labels += [split.close_period(37_000), split.close_period(n - 37_000)]
            else:
                split_labels.append(split.close_period(n))
        assert split_labels == plain_labels[:2] + [None, None] + plain_labels[3:]
        assert plain_labels == list(range(self.T, self.T + len(jitter)))
        assert split.label == plain.label == self.T + len(jitter)

    # A period and the seconds it spans, not split (ADR 0015 amendment 5): a
    # half more than 500 samples off 100 000 (249 000: 124 500 each; 198 999:
    # 99 499 first; 201 001: 100 501 second), or the count moving by three or
    # more. 1.98999 periods round to two.
    @pytest.mark.parametrize(("n", "spanned"), [
        (249_000, 2), (198_999, 2), (201_001, 2), (300_001, 3), (1_000_000, 10)])
    @pytest.mark.parametrize("reference", [True, False], ids=["anchors-period", "later-period"])
    def test_a_missed_edge_logs_only_its_own_error(self, caplog, n, spanned, reference):
        # In the anchor's own period too: the anchor is kept, labels move on.
        labeller = self.anchored() if reference else self.primed()
        first = self.T if reference else self.T + 1
        with caplog.at_level(logging.DEBUG, logger="Data collector"):
            assert labeller.close_period(n) is None
        assert labeller.closed_seconds == 1
        last = first + spanned - 1
        assert [(r.levelno, r.getMessage()) for r in caplog.records
                if r.levelno >= logging.WARNING] == [
            (logging.ERROR,
             f"missed PPS edge: a period of {n} samples; seconds {first} to {last} dropped")]
        assert self.errors(caplog) == []
        assert self.UNANCHORED not in caplog.messages
        assert labeller.label == last + 1
        labeller.frame(last + 1, last + 1.3)
        assert labeller.close_period(100_000) == last + 1
        assert labeller.closed_seconds == 1

    # A single missed edge (ADR 0015 amendment 5): the count moves by exactly
    # two and both halves, n // 2 and n - n // 2 samples, lie within 500 samples
    # of 100 000: 199 000 (99 500 + 99 500) to 201 000 (100 500 + 100 500).
    # 199 501 and 200 001 have halves one sample apart.
    @pytest.mark.parametrize("n", [200_000, 199_501, 200_001, 199_000, 201_000])
    @pytest.mark.parametrize("reference", [True, False], ids=["anchors-period", "later-period"])
    def test_a_single_missed_edge_is_split_into_two_seconds(self, caplog, n, reference):
        # In the anchor's own period too: the anchor is kept, the labels move
        # on by two as when the period was dropped.
        labeller = self.anchored() if reference else self.primed()
        first = self.T if reference else self.T + 1
        with caplog.at_level(logging.DEBUG, logger="Data collector"):
            assert labeller.close_period(n) == first
        assert labeller.closed_seconds == 2
        assert [(r.levelno, r.getMessage()) for r in caplog.records
                if r.levelno >= logging.WARNING] == [
            (logging.WARNING,
             f"missed PPS edge: a period of {n} samples; "
             f"split into seconds {first} and {first + 1}")]
        assert self.errors(caplog) == []
        assert self.UNANCHORED not in caplog.messages
        assert labeller.label == first + 2
        labeller.frame(first + 2, first + 2.3)
        assert labeller.close_period(100_000) == first + 2
        assert labeller.closed_seconds == 1
        labeller.frame(first + 3, first + 3.3)
        assert labeller.close_period(100_000) == first + 3

    # After a 149 400-sample gap (dropped, label T+2 next, 0.494 period
    # ahead), the same double period moves the count by two (200 000: to T+4)
    # or by three (201 000: to T+5, its halves of 100 500 within the bound).
    @pytest.mark.parametrize(("n", "written", "next_label"), [
        (200_000, True, 4), (201_000, False, 5)])
    def test_only_a_count_moving_by_exactly_two_is_split(self, caplog, n, written, next_label):
        labeller = self.primed()
        assert labeller.close_period(149_400) is None
        assert labeller.label == self.T + 2
        labeller.frame(self.T + 2, self.T + 2.3)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            closed = labeller.close_period(n)
        last = self.T + next_label - 1
        if written:
            assert closed == self.T + 2
            assert labeller.closed_seconds == 2
            assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
                (logging.WARNING, f"missed PPS edge: a period of {n} samples; "
                                  f"split into seconds {self.T + 2} and {self.T + 3}")]
        else:
            assert closed is None
            assert labeller.closed_seconds == 1
            assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
                (logging.ERROR, f"missed PPS edge: a period of {n} samples; "
                                f"seconds {self.T + 2} to {last} dropped")]
        assert labeller.label == last + 1
        labeller.frame(last + 1, last + 1.3)
        assert labeller.close_period(100_000) == last + 1

    # After a 50 100-sample gap (dropped, label T+2 next, 0.499 period behind),
    # a period whose halves lie within the bound (99 500 + 99 500; 99 700 +
    # 99 700) moves the count by one only, to T+3: not a missed edge but a
    # period off its length, dropped. Written as two seconds, T+3 would be
    # written twice.
    @pytest.mark.parametrize("n", [199_000, 199_400])
    def test_a_double_period_moving_the_count_by_one_is_not_split(self, caplog, n):
        labeller = self.primed()
        assert labeller.close_period(50_100) is None
        assert labeller.label == self.T + 2
        labeller.frame(self.T + 2, self.T + 2.3)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert labeller.close_period(n) is None
        assert labeller.closed_seconds == 1
        assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
            (logging.ERROR, f"PPS period off its length: {n} samples, not 100000 +- 500; "
                            f"second {self.T + 2} dropped")]
        assert labeller.label == self.T + 3
        labeller.frame(self.T + 3, self.T + 3.3)
        assert labeller.close_period(100_000) == self.T + 3
        assert labeller.closed_seconds == 1

    # The halves' bound is the period bound of the labeller's own nominal
    # period (round(nominal * 0.005)), not 500 samples of 100 000: halves of
    # nominal - bound and nominal + bound split, one sample further dropped.
    @pytest.mark.parametrize(("nominal", "bound"), [(1_000, 5), (1_380, 7), (1_234, 6), (200_000, 1_000)])
    def test_the_split_bound_scales_with_the_nominal_period(self, caplog, nominal, bound):
        cases = [(2 * (nominal - bound), True), (2 * (nominal + bound), True),
                 (2 * (nominal - bound) - 1, False), (2 * (nominal + bound) + 1, False)]
        for n, split in cases:
            caplog.clear()
            labeller = self.primed(nominal)
            with caplog.at_level(logging.WARNING, logger="Data collector"):
                written = labeller.close_period(n)
            assert (written, labeller.closed_seconds) == (
                (self.T + 1, 2) if split else (None, 1)), n
            assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
                (logging.WARNING, f"missed PPS edge: a period of {n} samples; "
                                  f"split into seconds {self.T + 1} and {self.T + 2}")
                if split else
                (logging.ERROR, f"missed PPS edge: a period of {n} samples; "
                                f"seconds {self.T + 1} to {self.T + 2} dropped")], n
            assert labeller.label == self.T + 3, n

    def test_closed_seconds_reads_one_on_every_close_but_a_split(self):
        # Each close sets it: 2 for a split, 1 for a written period and for one
        # returning None (off its length, a missed edge not split) right after
        # a split.
        labeller = SecondLabeller()
        assert labeller.close_period(200_000) is None    # before the anchor
        assert labeller.closed_seconds == 1
        labeller = self.primed()
        closes = [(200_000, self.T + 1, 2), (100_000, self.T + 3, 1),
                  (200_000, self.T + 4, 2), (60_000, None, 1),       # off: T+7 next
                  (200_000, self.T + 7, 2), (249_000, None, 1),      # T+11 next
                  (200_000, self.T + 11, 2), (300_000, None, 1),     # T+16 next
                  (200_000, self.T + 16, 2), (99_000, None, 1),
                  (100_000, self.T + 19, 1)]
        for n, label, seconds in closes:
            assert (labeller.close_period(n), labeller.closed_seconds) == (label, seconds), n

    def test_the_count_not_the_period_length_tells_a_missed_edge(self, caplog):
        # After a 130 000-sample gap (label T+2, 0.3 period ahead), a period of
        # only 1.4 nominal ones moves the count by two (T+2 to T+4): a missed
        # edge, its own error only.
        labeller = self.primed()
        assert labeller.close_period(130_000) is None     # off, label T+2 next
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert labeller.close_period(140_000) is None
        assert caplog.messages == [
            f"second {self.T + 2}: no Unix time frame",
            f"missed PPS edge: a period of 140000 samples; "
            f"seconds {self.T + 2} to {self.T + 3} dropped"]
        assert labeller.label == self.T + 4
        labeller.frame(self.T + 4, self.T + 4.3)
        assert labeller.close_period(100_000) == self.T + 4

    def test_a_period_of_nearly_two_moving_the_count_by_one_is_off(self, caplog):
        # After a 60 000-sample period (label T+2, 0.4 period behind), a period of
        # 1.8 nominal ones moves the count by one only (T+2 to T+3): not a
        # missed edge but a period off its length.
        labeller = self.primed()
        assert labeller.close_period(60_000) is None
        labeller.frame(self.T + 2, self.T + 2.3)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert labeller.close_period(180_000) is None
        assert caplog.messages == [
            f"PPS period off its length: 180000 samples, not 100000 +- 500; "
            f"second {self.T + 2} dropped"]
        assert labeller.label == self.T + 3
        labeller.frame(self.T + 3, self.T + 3.3)
        assert labeller.close_period(100_000) == self.T + 3

    @pytest.mark.parametrize(("nominal", "bound"), [(1_000, 5), (1_380, 7), (1_234, 6), (200_000, 1_000)])
    def test_the_bound_scales_with_the_nominal_period(self, caplog, nominal, bound):
        # round(nominal * 0.005): 6.9 rounds to 7 (not truncated to 6), 6.17 to 6.
        for n, kept in [(nominal - bound, True), (nominal + bound, True),
                        (nominal - bound - 1, False), (nominal + bound + 1, False)]:
            caplog.clear()
            labeller = self.primed(nominal)
            with caplog.at_level(logging.ERROR, logger="Data collector"):
                written = labeller.close_period(n)
            assert written == (self.T + 1 if kept else None), n
            assert caplog.messages == ([] if kept else [
                f"PPS period off its length: {n} samples, not {nominal} +- {bound}; "
                f"second {self.T + 1} dropped"]), n
            assert labeller.label == self.T + 2

    def test_frames_in_a_dropped_period_are_judged_as_before(self, caplog):
        labeller = self.anchored()
        assert labeller.close_period(100_000) == self.T
        with caplog.at_level(logging.INFO, logger="Data collector"):
            labeller.frame(self.T, self.T + 1.1)          # late: the previous second
            labeller.frame(self.T + 1, self.T + 1.3)      # confirms
            labeller.frame(self.T + 1, self.T + 1.4)      # duplicate
            labeller.frame(self.T + 9, self.T + 1.5)      # a third, mismatching one
            assert labeller.close_period(60_000) is None  # 1.6 periods: label T+2 next
        assert caplog.messages == [
            f"UNIX time (IN): {self.T} late in second {self.T + 1}; ignored",
            f"UNIX time (IN): {self.T + 1}",
            f"UNIX time (IN): {self.T + 1} is a second frame in second {self.T + 1}; ignored",
            f"UNIX time (IN): {self.T + 9} is a second frame in second {self.T + 1}; ignored",
            f"PPS period off its length: 60000 samples, not 100000 +- 500; "
            f"second {self.T + 1} dropped"]
        caplog.clear()
        # A frameless dropped period still warns that it has no frame.
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert labeller.close_period(40_000) is None  # 2.0 periods: T+2 again
        assert caplog.messages == [
            f"second {self.T + 2}: no Unix time frame",
            f"PPS period off its length: 40000 samples, not 100000 +- 500; "
            f"second {self.T + 2} dropped"]
        labeller.frame(self.T + 2, self.T + 2.3)
        assert labeller.close_period(100_000) == self.T + 2

    def run_with_period_3(self, frames, length):
        """Periods T+1 to T+5 agree on +5 (on time), but T+3 lasts `length` and holds `frames`."""
        labeller = self.anchored()
        labeller.close_period(100_000)
        written = []
        for k in (1, 2, 3, 4, 5):
            agreeing = [(self.T + k + 5, self.T + k + 5.3)]
            for value, read_time in frames if k == 3 else agreeing:
                labeller.frame(value, read_time)
            written.append(labeller.close_period(length if k == 3 else 100_000))
        return labeller, written

    # The dropped period's length and the seconds it moves the count by, less
    # one: 40 000 samples round to none, so the next period is T+3 again.
    @pytest.mark.parametrize(("length", "shift"), [(99_400, 0), (100_600, 0), (40_000, -1),
                                                   (130_000, 0)])
    def test_a_dropped_period_resets_the_resync_streak(self, caplog, length, shift):
        # T+1 and T+2 agree on +5; T+3 is dropped though its on-time frame off by
        # +5 would be the third in a row: no resync. The streak restarts after
        # it: T+4, T+5 and T+6 agree, so the labels move by +5 after T+6.
        labeller = self.anchored()
        assert labeller.close_period(100_000) == self.T
        written = []
        resynced = []
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            for k in (1, 2, 3, 4, 5, 6):
                label = labeller.label
                labeller.frame(label + 5, label + 5.3)
                written.append(labeller.close_period(length if k == 3 else 100_000))
                resynced.append([m for m in caplog.messages if m.startswith("labels resynced")])
        assert written == [self.T + 1, self.T + 2, None,
                           self.T + 4 + shift, self.T + 5 + shift, self.T + 6 + shift]
        assert resynced[3] == []          # nothing up to T+4's close
        assert resynced[4] == []
        assert resynced[5] == [f"labels resynced by +5 s from second {self.T + 12 + shift}: "
                               f"3 consecutive on-time frames agree"]
        assert labeller.label == self.T + 12 + shift
        assert self.errors(caplog) == [(logging.ERROR, (
            f"PPS period off its length: {length} samples, not 100000 +- 500; "
            f"second {self.T + 3} dropped"))]

    # A double period split into T+3 and T+4 (ADR 0015 amendment 5), or dropped
    # (a half 24 500 samples off): it counts toward a resync either way.
    @pytest.mark.parametrize(("length", "third"), [(200_000, T + 3), (249_000, None)])
    def test_a_missed_edge_period_still_counts_toward_a_resync(self, caplog, length, third):
        # Unchanged: T+1 and T+2 agree on +5, then a double period whose single
        # on-time frame agrees too: the third in a row, the labels move by +5
        # from the next period on. A split period is written under its own
        # labels, T+3 and T+4, not the resynced ones.
        labeller = self.anchored()
        assert labeller.close_period(100_000) == self.T
        written = []
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            for k in (1, 2, 3):
                label = labeller.label
                labeller.frame(label + 5, label + 5.3)
                written.append(labeller.close_period(length if k == 3 else 100_000))
        assert written == [self.T + 1, self.T + 2, third]
        assert labeller.closed_seconds == (1 if third is None else 2)
        assert [m for m in caplog.messages if m.startswith("labels resynced")] == [
            f"labels resynced by +5 s from second {self.T + 10}: "
            f"3 consecutive on-time frames agree"]
        assert labeller.label == self.T + 10
        assert self.errors(caplog) == []
        labeller.frame(self.T + 10, self.T + 10.3)
        assert labeller.close_period(100_000) == self.T + 10
        assert labeller.closed_seconds == 1

    @pytest.mark.parametrize(("length", "third"), [(200_000, T + 3), (249_000, None)])
    def test_a_second_frame_in_a_missed_edge_period_restarts_the_resync_count(
            self, caplog, length, third):
        # T+1 and T+2 agree on +5; the double period holds its agreeing frame
        # and the inner second's (on time, +5 too): a second frame in second
        # T+3, ignored, and the count restarts, split or dropped. T+5, T+6 and
        # T+7 agree: the labels move by +5 after T+7, not before.
        labeller = self.anchored()
        assert labeller.close_period(100_000) == self.T
        written = []
        resynced = []
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="Data collector"):
            for k in (1, 2, 3, 5, 6, 7):
                label = labeller.label
                assert label == self.T + k
                labeller.frame(label + 5, label + 5.3)
                if k == 3:
                    labeller.frame(label + 6, label + 6.3)
                written.append(labeller.close_period(length if k == 3 else 100_000))
                resynced.append([m for m in caplog.messages if m.startswith("labels resynced")])
        assert written == [self.T + 1, self.T + 2, third, self.T + 5, self.T + 6, self.T + 7]
        assert resynced[:5] == [[]] * 5
        assert resynced[5] == [f"labels resynced by +5 s from second {self.T + 13}: "
                               f"3 consecutive on-time frames agree"]
        assert f"UNIX time (IN): {self.T + 9} is a second frame in second {self.T + 3}; ignored" \
            in caplog.messages
        assert labeller.label == self.T + 13

    def test_frames_in_a_split_period_are_judged_as_before(self, caplog):
        # The split period T+1 holds its own frame (primed) and the inner
        # second's: that one is a second frame in T+1, as when it was dropped.
        labeller = self.primed()
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="Data collector"):
            labeller.frame(self.T + 2, self.T + 2.3)
            assert labeller.close_period(200_000) == self.T + 1
            labeller.frame(self.T + 3, self.T + 3.3)
            assert labeller.close_period(100_000) == self.T + 3
        assert caplog.messages == [
            f"UNIX time (IN): {self.T + 2} is a second frame in second {self.T + 1}; ignored",
            f"missed PPS edge: a period of 200000 samples; "
            f"split into seconds {self.T + 1} and {self.T + 2}",
            f"UNIX time (IN): {self.T + 3}"]

    @pytest.mark.parametrize("n", [60_000, 99_499, 100_501, 1_000, 130_000])
    def test_an_off_anchor_period_drops_the_anchor(self, caplog, n):
        # The anchor's own period is off its length: its opening edge may be the
        # spurious one. Nothing is written, the series is unanchored, and the
        # next on-time frame anchors it again.
        labeller = self.anchored()
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="Data collector"):
            assert labeller.close_period(n) is None
            assert labeller.label is None
            # A frame not on time never anchors; the periods go unwritten.
            labeller.frame(self.T + 1, self.T + 2.3)
            assert labeller.close_period(100_000) is None
            assert labeller.close_period(50_000) is None     # unanchored: no error
            labeller.frame(self.T + 7, self.T + 7.3)
            assert labeller.label == self.T + 7
            assert labeller.close_period(100_000) == self.T + 7
            labeller.frame(self.T + 8, self.T + 8.3)
            assert labeller.close_period(100_000) == self.T + 8
        errors = [(r.levelno, r.getMessage()) for r in caplog.records if r.levelno >= logging.ERROR]
        assert errors == [
            (logging.ERROR, f"PPS period off its length: {n} samples, not 100000 +- 500; "
                            f"second {self.T} dropped"),
            (logging.ERROR, self.UNANCHORED)]
        assert [m for m in caplog.messages if m.startswith("FIRST Unix time found")] == [
            f"FIRST Unix time found: {self.T + 7}"]

    def test_an_off_period_after_a_pre_edge_anchor_drops_the_anchor(self, caplog):
        # The first edge after a pre-edge anchor opens the reference period:
        # when it is the spurious one, that period is off and the anchor goes.
        labeller = SecondLabeller()
        with caplog.at_level(logging.INFO, logger="Data collector"):
            labeller.frame(self.T, self.T + 0.4)
            assert labeller.close_period(64_000) is None    # spurious edge at T+0.64
            assert labeller.label == self.T + 1
            assert labeller.close_period(36_000) is None    # the real edge of T+1
            assert labeller.label is None
            labeller.frame(self.T + 1, self.T + 1.32)
            assert labeller.close_period(100_000) == self.T + 1
            labeller.frame(self.T + 2, self.T + 2.32)
            assert labeller.close_period(100_000) == self.T + 2
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
            f"PPS period off its length: 36000 samples, not 100000 +- 500; "
            f"second {self.T + 1} dropped",
            self.UNANCHORED]
        assert [m for m in caplog.messages if m.startswith("FIRST Unix time found")] == [
            f"FIRST Unix time found: {self.T} (before the first PPS edge: "
            f"that partial second is not written)",
            f"FIRST Unix time found: {self.T + 1}"]

    def test_a_re_anchored_series_drops_its_own_off_anchor_period_again(self, caplog):
        labeller = self.anchored()
        with caplog.at_level(logging.ERROR, logger="Data collector"):
            assert labeller.close_period(50_001) is None
            labeller.frame(self.T + 1, self.T + 1.3)
            assert labeller.close_period(30_000) is None
            labeller.frame(self.T + 2, self.T + 2.3)
            assert labeller.close_period(100_000) == self.T + 2
        assert caplog.messages.count(self.UNANCHORED) == 2

    def test_an_off_period_after_the_anchors_keeps_the_anchor(self, caplog):
        # Only the reference period drops the anchor: the next one, off by the
        # same amount, keeps it and every later label.
        labeller = self.primed()
        with caplog.at_level(logging.ERROR, logger="Data collector"):
            assert labeller.close_period(60_000) is None
        assert self.UNANCHORED not in caplog.messages
        assert labeller.label == self.T + 2
        labeller.frame(self.T + 2, self.T + 2.3)
        assert labeller.close_period(100_000) == self.T + 2

    @pytest.mark.parametrize("frames", list(TestSecondLabeller.INTERRUPTIONS.values()),
                             ids=list(TestSecondLabeller.INTERRUPTIONS))
    def test_a_dropped_period_restarts_the_resync_count_as_before(self, caplog, frames):
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            labeller, written = self.run_with_period_3(frames, 99_400)
        assert written == [self.T + 1, self.T + 2, None, self.T + 4, self.T + 5]
        assert labeller.label == self.T + 6
        assert not [m for m in caplog.messages if m.startswith("labels resynced")]

    @pytest.mark.parametrize("n", [1_000, 37_000, 99_000, 130_000, 100_000])
    def test_nothing_changes_before_the_anchor(self, caplog, n):
        labeller = SecondLabeller()
        with caplog.at_level(logging.DEBUG, logger="Data collector"):
            assert labeller.close_period(n) is None
            labeller.frame(self.T, self.T + 1.5)     # not on time: no anchor
            assert labeller.close_period(n) is None
        assert labeller.label is None
        assert self.errors(caplog) == []
        assert not [m for m in caplog.messages if m.startswith("missed PPS edge")]

    @pytest.mark.parametrize("n", [1_000, 37_000, 130_000])
    def test_the_first_edge_after_a_pre_edge_anchor_is_never_off(self, caplog, n):
        # The partial period before the first edge is never written, whatever
        # its length, and logs no new error; the next one is labelled T+1.
        labeller = SecondLabeller()
        labeller.frame(self.T, self.T + 0.5)
        with caplog.at_level(logging.DEBUG, logger="Data collector"):
            assert labeller.close_period(n) is None
        assert self.errors(caplog) == []
        assert labeller.close_period(100_000) == self.T + 1


def _drift_periods(count, d_hundredths):
    """`count` whole periods averaging 100 000 + d_hundredths / 100 samples.

    Period k closes at sample floor((k + 1) (100 000 + d)) of the run, as a PPK2
    whose crystal is off its nominal rate counts them between PPS edges: their
    sum never strays a sample from that many periods of 100 000 + d.
    """
    return [100_000 + ((k + 1) * d_hundredths) // 100 - (k * d_hundredths) // 100
            for k in range(count)]


class TestLabelsCountFromTheLastWrittenPeriod:
    """Labels count from the closing edge of the last period written (ADR 0015 amendment 6).

    Counting `round(n / 100 000)` over every sample since the anchor, periods of
    100 000 + d samples moved the rounding by a whole second after about
    50 000 / |d| of them (a false missed edge for d > 0, one label twice for
    d < 0), and a gap's remainder brought that flip sooner. Each period written
    (as one second or two) now closes on the reference edge; periods not
    written keep adding up from it, so amendment 4's sums and a gap's rounded
    advance are unchanged. Only the anchor's own period (the first after an
    anchor, by either path) drops the anchor. No log line is added.
    """

    T = 1_800_000_000
    UNANCHORED = "the anchor's period is off its length: waiting for another on-time Unix time frame"
    # (d in hundredths of a sample, periods): more periods than the old count's
    # flip needed, about 50 000 / |d| (32 258 at +1.55, 41 667 at -1.2, 125 at
    # +-400, the widest offset still within 500 samples).
    DRIFTS = {"+1.55": (155, 34_000), "-1.2": (-120, 45_000),
              "+400": (40_000, 300), "-400": (-40_000, 300)}
    # Runs written before a fault, as (d, periods): none, then long drifts.
    PREFIXES = {"no-drift": (0, 3), "+1.55": (155, 34_000), "-1.2": (-120, 45_000),
                "+400": (40_000, 300)}

    @staticmethod
    def close(labeller, n, frame=None):
        """Feed the on-time frame of second `frame` (None: frameless) and close n samples."""
        if frame is not None:
            labeller.frame(frame, frame + 0.32)
        return labeller.close_period(n)

    @staticmethod
    def faults(caplog, level=logging.WARNING):
        return [r.getMessage() for r in caplog.records if r.levelno >= level]

    @staticmethod
    def off(n, second):
        return f"PPS period off its length: {n} samples, not 100000 +- 500; second {second} dropped"

    def anchored(self):
        """A labeller anchored on second T (its frame fed), its first edge passed."""
        labeller = SecondLabeller()
        assert labeller.close_period(40_000) is None
        labeller.frame(self.T, self.T + 0.32)
        return labeller

    def drifted(self, d, count, frames=True):
        """Anchored on T, then `count` periods of 100 000 + d / 100: T to T + count - 1 written."""
        labeller = self.anchored()
        labels = [self.close(labeller, n, self.T + k if frames and k else None)
                  for k, n in enumerate(_drift_periods(count, d))]
        assert labels == list(range(self.T, self.T + count))
        return labeller

    def test_the_drift_fixture_spreads_the_offset(self):
        assert sorted(set(_drift_periods(34_000, 155))) == [100_001, 100_002]
        assert sum(_drift_periods(34_000, 155)) == 34_000 * 100_000 + 52_700
        assert sorted(set(_drift_periods(45_000, -120))) == [99_998, 99_999]
        assert sum(_drift_periods(45_000, -120)) == 45_000 * 100_000 - 54_000
        assert _drift_periods(3, 40_000) == [100_400] * 3
        assert _drift_periods(3, 0) == [100_000] * 3

    @pytest.mark.parametrize(("d", "count"), list(DRIFTS.values()), ids=list(DRIFTS))
    def test_a_rate_off_its_nominal_value_writes_every_period(self, caplog, d, count):
        # Every period on time, each within the bound: each written under the
        # next second, one second each, and nothing to report.
        labeller = self.anchored()
        labels = []
        seconds = []
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            for k, n in enumerate(_drift_periods(count, d)):
                labels.append(self.close(labeller, n, self.T + k if k else None))
                seconds.append(labeller.closed_seconds)
            assert self.close(labeller, 100_000, self.T + count) == self.T + count
        assert labels == list(range(self.T, self.T + count))
        assert set(seconds) == {1}
        assert self.faults(caplog) == []

    @pytest.mark.parametrize(("d", "count"), list(DRIFTS.values()), ids=list(DRIFTS))
    def test_frameless_periods_off_rate_still_advance_one_each(self, caplog, d, count):
        # D1 dead after the anchor: the labels come from the count alone, and
        # each period only warns that it has no frame.
        labeller = self.anchored()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            labels = [labeller.close_period(n) for n in _drift_periods(count, d)]
        assert labels == list(range(self.T, self.T + count))
        assert self.faults(caplog) == [f"second {self.T + k}: no Unix time frame"
                                       for k in range(1, count)]

    # A gap after T and T+1 are written, in second T+2 (dropped, not the
    # anchor's period), leaving 0.49 period ahead (149 000) or behind (51 000);
    # then periods drifting the same way, for longer than the old count needed
    # to flip (about 500 periods at 2 samples, 645 at 1.55).
    @pytest.mark.parametrize(("gap", "d", "count"), [
        (149_000, 200, 1_000), (149_000, 155, 1_000), (51_000, -200, 1_000),
        (149_000, 40_000, 300)])
    def test_a_gap_remainder_does_not_add_up(self, caplog, gap, d, count):
        labeller = self.anchored()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert self.close(labeller, 100_000) == self.T
            assert self.close(labeller, 100_000, self.T + 1) == self.T + 1
            assert self.close(labeller, gap, self.T + 2) is None
            # Both gaps round to one second: the next period is T+3.
            labels = [self.close(labeller, n, self.T + 3 + k)
                      for k, n in enumerate(_drift_periods(count, d))]
        assert labels == list(range(self.T + 3, self.T + 3 + count))
        assert self.faults(caplog) == [self.off(gap, self.T + 2)]

    # A second L split by a spurious edge, after a written run: (parts with the
    # second whose on-time frame each holds, offsets from L of the labels
    # returned, the lines logged with offsets from L). P is a period of the
    # run's own length. Mid-period, both parts are dropped and L+1 is next;
    # within 400 samples of a real edge, only the short part is dropped.
    A4_TAILS = {
        "30k+70k": ([(30_000, None), (-30_000, 0)], [None, None, 1, 2],
                    [("noframe", 0), ("off", 30_000, 0), ("off", -30_000, 0)]),
        "70k+30k": ([(-30_000, 0), (30_000, None)], [None, None, 1, 2],
                    [("off", -30_000, 0), ("noframe", 1), ("off", 30_000, 1)]),
        "400-before-edge": ([(-400, 0), (400, None)], [0, None, 1, 2],
                            [("noframe", 1), ("off", 400, 1)]),
        "400-after-edge": ([(400, None), (-400, 0)], [None, 0, 1, 2],
                           [("noframe", 0), ("off", 400, 0)]),
    }

    @pytest.mark.parametrize("tail", list(A4_TAILS.values()), ids=list(A4_TAILS))
    @pytest.mark.parametrize(("d", "count"), list(PREFIXES.values()), ids=list(PREFIXES))
    def test_a_split_second_after_a_long_drift_is_judged_as_without_it(
            self, caplog, d, count, tail):
        parts, expected, lines = tail
        labeller = self.drifted(d, count)
        second = self.T + count
        p = round(100_000 + d / 100)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            # A negative part is the rest of P after the other part.
            labels = [self.close(labeller, n if n > 0 else p + n,
                                 None if f is None else second + f) for n, f in parts]
            labels += [self.close(labeller, p, second + 1), self.close(labeller, p, second + 2)]
        assert labels == [None if e is None else second + e for e in expected]
        assert self.faults(caplog) == [
            f"second {second + line[1]}: no Unix time frame" if line[0] == "noframe"
            else self.off(line[1] if line[1] > 0 else p + line[1], second + line[2])
            for line in lines]

    @pytest.mark.parametrize(("d", "count"), list(PREFIXES.values()), ids=list(PREFIXES))
    def test_a_single_missed_edge_after_a_long_drift_is_split(self, caplog, d, count):
        # A period of two drifting ones: split into L and L+1, then the labels go
        # on one a period, also for 300 more drifting periods (at +400 the
        # split leaves 800 samples ahead: the old count would flip after 123).
        labeller = self.drifted(d, count)
        second = self.T + count
        double = round(2 * (100_000 + d / 100))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert self.close(labeller, double, second) == second
            assert labeller.closed_seconds == 2
            labels = []
            for k, n in enumerate(_drift_periods(300, d)):
                labels.append(self.close(labeller, n, second + 2 + k))
                assert labeller.closed_seconds == 1
        assert labels == list(range(second + 2, second + 302))
        assert self.faults(caplog) == [
            f"missed PPS edge: a period of {double} samples; "
            f"split into seconds {second} and {second + 1}"]

    # A split period whose halves are 500 samples long (201 000) or short
    # (199 000) each, then a gap in the next second: counted from the split's
    # closing edge, the gap rounds to one second (1.494, 0.506 periods), is off
    # its length, and T+4 is next. Counted from before the split (3.504, 2.496
    # periods) it would read as a missed edge, or keep the label.
    @pytest.mark.parametrize(("split", "gap"), [(201_000, 149_400), (199_000, 50_600)])
    def test_a_split_period_closes_on_the_reference_edge(self, caplog, split, gap):
        labeller = self.anchored()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert self.close(labeller, 100_000) == self.T
            assert self.close(labeller, split, self.T + 1) == self.T + 1
            assert labeller.closed_seconds == 2
            assert self.close(labeller, gap, self.T + 3) is None
            assert self.close(labeller, 100_000, self.T + 4) == self.T + 4
            assert self.close(labeller, 100_000, self.T + 5) == self.T + 5
        assert self.faults(caplog) == [
            f"missed PPS edge: a period of {split} samples; "
            f"split into seconds {self.T + 1} and {self.T + 2}",
            self.off(gap, self.T + 3)]

    def run(self, steps):
        """Feed `steps` (an int: close that many samples; a pair: a frame and its
        read time) to a fresh labeller; return the labels written, a split's
        second label included."""
        labeller = SecondLabeller()
        written = []
        for step in steps:
            if isinstance(step, tuple):
                labeller.frame(*step)
                continue
            label = labeller.close_period(step)
            if label is not None:
                written += [label + k for k in range(labeller.closed_seconds)]
        return written

    def test_a_written_period_after_a_half_way_remainder_moves_by_its_own_second(self, caplog):
        # A 50 000-sample period after T: half a period from T's closing edge,
        # rounded up, so T+2 is next. The 100 001-sample period after it is one
        # second (T+2), not a missed edge.
        t = self.T
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            written = self.run([40_000, (t, t + 0.32), 100_000, (t + 1, t + 1.32), 50_000,
                                (t + 2, t + 2.32), 100_001])
        assert written == [t, t + 2]
        assert self.faults(caplog) == [self.off(50_000, t + 1)]

    def test_a_written_period_never_repeats_a_label(self, caplog):
        # 100 002 written as T; 50 001 dropped, T+2 next (0.50001 period from
        # T's closing edge); 99 998 is T+2's own second, then T+3: no label
        # twice whatever the 99 998 leaves of the count.
        t = self.T
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            written = self.run([40_000, (t, t + 0.32), 100_002, (t + 1, t + 1.32), 50_001,
                                (t + 2, t + 2.32), 99_998, (t + 3, t + 3.32), 100_000])
        assert written == [t, t + 2, t + 3]
        assert self.faults(caplog) == [self.off(50_001, t + 1)]

    # A remainder just under or over half a period, from T's closing edge: the
    # next label is T+1 (49 999 rounds down) or T+2 (50 000 and 50 001 up), and
    # a period within the bound after it is that label's own second.
    @pytest.mark.parametrize(("remainder", "first"), [(49_999, 1), (50_000, 2), (50_001, 2)])
    def test_a_half_way_remainder_rounds_up(self, caplog, remainder, first):
        t = self.T
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            written = self.run([40_000, (t, t + 0.32), 100_000, (t + 1, t + 1.32), remainder,
                                (t + first, t + first + 0.32), 100_000,
                                (t + first + 1, t + first + 1.32), 100_000])
        assert written == [t, t + first, t + first + 1]
        assert self.faults(caplog) == [self.off(remainder, t + 1)]

    # A period at the bound (100 500, 99 500) after a dropped one, counted from
    # T's closing edge (label T+1): 149 960 leaves 1.4996 periods (T+2 next),
    # where 100 500 would take the count to 2.5046 (T+4, a missed edge); 50 000
    # leaves half a period (T+2, rounded up), where 99 500 would keep the count
    # at 1.495 (T+2 again). Within the bound, each is T+2's own second and T+3
    # is next.
    @pytest.mark.parametrize(("gap", "n"), [(149_960, 100_500), (50_000, 99_500)])
    def test_a_period_at_the_bound_moves_by_one_where_the_count_would_not(
            self, caplog, gap, n):
        t = self.T
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            written = self.run([40_000, (t, t + 0.32), 100_000, (t + 1, t + 1.32), gap,
                                (t + 2, t + 2.32), n, (t + 3, t + 3.32), 100_000,
                                (t + 4, t + 4.32), 100_000])
        assert written == [t, t + 2, t + 3, t + 4]
        assert self.faults(caplog) == [self.off(gap, t + 1)]

    # An odd nominal period (1 001 samples, bound 5) has no half-way count: a
    # period dropped after T, counted from T's closing edge (label T+1), of 500
    # or 1 501 samples (0.4995, 1.4995 periods) rounds down, of 501 (0.5005) up;
    # 1 502 (1.5005) moves the count by two, halves of 751: a missed edge.
    @pytest.mark.parametrize(("n", "advance", "fault"), [
        (500, 0, "PPS period off its length: 500 samples, not 1001 +- 5; second {s} dropped"),
        (501, 1, "PPS period off its length: 501 samples, not 1001 +- 5; second {s} dropped"),
        (1_501, 1, "PPS period off its length: 1501 samples, not 1001 +- 5; second {s} dropped"),
        (1_502, 2, "missed PPS edge: a period of 1502 samples; seconds {s} to {e} dropped")])
    def test_an_odd_nominal_period_rounds_the_count_to_the_nearest_whole(
            self, caplog, n, advance, fault):
        labeller = SecondLabeller(nominal_period=1_001)
        assert labeller.close_period(400) is None
        labeller.frame(self.T, self.T + 0.32)
        nxt = self.T + 1 + advance
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert self.close(labeller, 1_001) == self.T
            assert self.close(labeller, n, self.T + 1) is None
            assert labeller.label == nxt
            assert self.close(labeller, 1_001, nxt) == nxt
            assert self.close(labeller, 1_001, nxt + 1) == nxt + 1
        assert self.faults(caplog) == [fault.format(s=self.T + 1, e=self.T + 2)]

    def test_written_labels_strictly_increase_over_mixed_periods(self):
        # No frame after the anchor (so no resync): over long pseudo-random runs
        # of periods within the bound, off it, splits and multi-second gaps, the
        # labels written (a split as its two seconds) strictly increase, and
        # each written period moves the next label by its own seconds.
        lengths = [99_500, 100_500, 100_000, 99_996, 100_004, 49_999, 50_000, 50_001,
                   30_000, 70_000, 400, 99_499, 100_501, 149_400, 150_000, 199_000,
                   200_000, 201_000, 198_999, 201_001, 249_000, 300_000, 350_000]
        for seed in range(20):
            rng = random.Random(seed)
            labeller = self.anchored()
            written = [labeller.close_period(100_000)]    # the anchor's own period: kept
            assert written == [self.T]
            for _ in range(2_000):
                before = labeller.label
                label = labeller.close_period(rng.choice(lengths))
                assert labeller.label is not None
                if label is not None:
                    assert label == before
                    assert labeller.label == before + labeller.closed_seconds
                    written += [label + k for k in range(labeller.closed_seconds)]
            assert all(b > a for a, b in zip(written, written[1:])), seed
            assert len(written) > 500, seed

    @pytest.mark.parametrize(("d", "count"), list(PREFIXES.values()), ids=list(PREFIXES))
    def test_a_triple_period_after_a_long_drift_is_dropped(self, caplog, d, count):
        labeller = self.drifted(d, count)
        second = self.T + count
        triple = round(3 * (100_000 + d / 100))
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert self.close(labeller, triple, second) is None
            labels = [self.close(labeller, n, second + 3 + k)
                      for k, n in enumerate(_drift_periods(300, d))]
        assert labels == list(range(second + 3, second + 303))
        assert self.faults(caplog) == [
            f"missed PPS edge: a period of {triple} samples; "
            f"seconds {second} to {second + 2} dropped"]

    def history(self, name):
        """A labeller whose last period was not its anchor's own, and its current label."""
        if name == "pre-edge-anchor-then-written":
            labeller = SecondLabeller()
            labeller.frame(self.T, self.T + 0.4)
            assert labeller.close_period(60_000) is None
            assert self.close(labeller, 100_000, self.T + 1) == self.T + 1
            return labeller, self.T + 2
        labeller = self.anchored()
        if name == "after-100-written":
            for k in range(100):
                assert self.close(labeller, 100_000, self.T + k if k else None) == self.T + k
            return labeller, self.T + 100
        if name == "anchor-period-split":
            assert self.close(labeller, 200_000) == self.T
            return labeller, self.T + 2
        if name == "anchor-period-dropped-missed-edge":
            assert self.close(labeller, 300_000) is None
            return labeller, self.T + 3
        if name == "after-a-split-second":
            # T+1 split by a spurious edge: both parts dropped, a whole second
            # in all, so the count holds no remainder.
            assert self.close(labeller, 100_000) == self.T
            assert self.close(labeller, 30_000) is None
            assert self.close(labeller, 70_000, self.T + 1) is None
            return labeller, self.T + 2
        if name == "re-anchored-then-written":
            assert self.close(labeller, 50_001) is None        # drops the anchor
            assert self.close(labeller, 100_000, self.T + 1) == self.T + 1
            return labeller, self.T + 2
        if name == "after-a-resync":
            assert self.close(labeller, 100_000) == self.T
            for k in (1, 2, 3):
                assert self.close(labeller, 100_000, self.T + k + 5) == self.T + k
            return labeller, self.T + 9
        if name == "pre-edge-anchor-period-missed-edge":
            # The period the first edge opens after a pre-edge anchor is the
            # anchor's own: a missed edge there keeps the anchor.
            labeller = SecondLabeller()
            labeller.frame(self.T, self.T + 0.4)
            assert labeller.close_period(60_000) is None
            assert self.close(labeller, 300_000, self.T + 1) is None
            return labeller, self.T + 4
        raise ValueError(name)

    # An off period's length and the seconds the count moves by over it.
    @pytest.mark.parametrize(("n", "advance"), [
        (60_000, 1), (99_499, 1), (100_501, 1), (1_000, 0), (40_000, 0), (130_000, 1)])
    @pytest.mark.parametrize("name", [
        "after-100-written", "anchor-period-split", "anchor-period-dropped-missed-edge",
        "after-a-split-second", "re-anchored-then-written", "after-a-resync",
        "pre-edge-anchor-then-written", "pre-edge-anchor-period-missed-edge"])
    def test_an_off_period_past_the_anchors_own_keeps_the_anchor(self, caplog, name, n, advance):
        # Not the first period after an anchor: only its own second is dropped,
        # and the labels go on from the count.
        labeller, second = self.history(name)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert self.close(labeller, n, second) is None
            labels = [self.close(labeller, 100_000, second + advance + k) for k in range(3)]
        assert labels == [second + advance + k for k in range(3)]
        assert self.faults(caplog) == [self.off(n, second)]

    def test_consecutive_off_periods_add_up_and_keep_the_anchor(self, caplog):
        # After T is written, two 60 000-sample periods: 1.2 s in all from T's
        # closing edge, so the next period is T+2 and the one after T+3.
        labeller = self.anchored()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert self.close(labeller, 100_000) == self.T
            assert self.close(labeller, 60_000, self.T + 1) is None
            assert self.close(labeller, 60_000, self.T + 2) is None
            assert self.close(labeller, 100_000, self.T + 2) == self.T + 2
            assert self.close(labeller, 100_000, self.T + 3) == self.T + 3
        assert self.faults(caplog) == [self.off(60_000, self.T + 1), self.off(60_000, self.T + 2)]

    def test_only_each_anchors_own_period_drops_it(self, caplog):
        # A pre-edge anchor whose period is off: dropped. The on-edge re-anchor
        # whose own period is off: dropped again. The next re-anchor's period is
        # written, and an off period after it keeps that anchor.
        labeller = SecondLabeller()
        with caplog.at_level(logging.INFO, logger="Data collector"):
            labeller.frame(self.T, self.T + 0.4)
            assert labeller.close_period(64_000) is None
            assert labeller.close_period(36_000) is None
            assert self.close(labeller, 50_001, self.T + 1) is None
            assert self.close(labeller, 100_000, self.T + 2) == self.T + 2
            assert self.close(labeller, 60_000, self.T + 3) is None
            assert self.close(labeller, 100_000, self.T + 4) == self.T + 4
            assert self.close(labeller, 99_000, self.T + 5) is None
            assert self.close(labeller, 100_000, self.T + 6) == self.T + 6
        assert self.faults(caplog, logging.ERROR) == [
            self.off(36_000, self.T + 1), self.UNANCHORED,
            self.off(50_001, self.T + 1), self.UNANCHORED,
            self.off(60_000, self.T + 3), self.off(99_000, self.T + 5)]
        assert [m for m in caplog.messages if m.startswith("FIRST Unix time found")] == [
            f"FIRST Unix time found: {self.T} (before the first PPS edge: "
            f"that partial second is not written)",
            f"FIRST Unix time found: {self.T + 1}",
            f"FIRST Unix time found: {self.T + 2}"]

    def mismatches(self, seconds, offset):
        return [f"UNIX time (IN): {s + offset} does not match second {s} "
                f"(read at {s + offset + 0.32:.3f}); labels kept" for s in seconds]

    @pytest.mark.parametrize(("d", "count"), list(PREFIXES.values()), ids=list(PREFIXES))
    def test_a_resync_moves_the_labels_once(self, caplog, d, count):
        # Frames 5 s ahead of the labels, on time, from period T+1: the third
        # agreeing (T+3) moves the labels by +5 from the next period, which the
        # later periods count from, their frames confirming: no second move.
        labeller = self.anchored()
        total = count + 4
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            labels = [self.close(labeller, n, self.T + k + 5 if k else None)
                      for k, n in enumerate(_drift_periods(total, d))]
        assert labels == [self.T, self.T + 1, self.T + 2, self.T + 3] + list(
            range(self.T + 9, self.T + total + 5))
        assert self.faults(caplog) == self.mismatches([self.T + 1, self.T + 2, self.T + 3], 5) + [
            f"labels resynced by +5 s from second {self.T + 9}: "
            f"3 consecutive on-time frames agree"]

    def test_each_resync_takes_three_frames_of_one_signed_offset(self):
        # (frame, next label) after each period, from T: +1, +1, then -1
        # restarts the count; +1 three times moves the labels, and so does the
        # next +1 three times, no sooner.
        labeller = self.anchored()
        assert self.close(labeller, 100_000) == self.T
        for value, after in [(2, 2), (3, 3), (2, 4), (5, 5), (6, 6), (7, 8),
                             (9, 9), (10, 10), (11, 12)]:
            self.close(labeller, 100_000, self.T + value)
            assert labeller.label == self.T + after, value

    # The period completing the resync (third agreeing frame): dropped as a
    # count +3 or +2 missed edge, or split; the labels after it move by +5 all
    # the same, and later periods go on one each, also over a long drift.
    @pytest.mark.parametrize(("length", "written", "moved", "line"), [
        (300_000, None, 11, "seconds {s} to {e} dropped"),
        (249_000, None, 10, "seconds {s} to {e} dropped"),
        (200_000, 3, 10, "split into seconds {s} and {e}")])
    @pytest.mark.parametrize(("d", "count"), list(PREFIXES.values()), ids=list(PREFIXES))
    def test_a_resync_completing_on_a_missed_edge_moves_the_labels(
            self, caplog, d, count, length, written, moved, line):
        labeller = self.anchored()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert self.close(labeller, 100_000) == self.T
            assert self.close(labeller, 100_000, self.T + 6) == self.T + 1
            assert self.close(labeller, 100_000, self.T + 7) == self.T + 2
            assert self.close(labeller, length, self.T + 8) == (
                None if written is None else self.T + written)
            labels = [self.close(labeller, n, self.T + moved + k)
                      for k, n in enumerate(_drift_periods(count, d))]
        assert labels == list(range(self.T + moved, self.T + moved + count))
        last = self.T + 3 if written else self.T + moved - 6
        spanned = line.format(s=self.T + 3, e=self.T + 4 if written else last)
        assert self.faults(caplog) == self.mismatches([self.T + 1, self.T + 2, self.T + 3], 5) + [
            f"missed PPS edge: a period of {length} samples; {spanned}",
            f"labels resynced by +5 s from second {self.T + moved}: "
            f"3 consecutive on-time frames agree"]

    # A resync completing on a dropped missed edge, then a 60 000-sample period,
    # dropped too: its label comes from the moved reference (T+3's opening
    # edge now labelled T+8), 3.6 or 3.09 periods on, rounded: T+12 or T+11.
    @pytest.mark.parametrize(("length", "moved", "after"), [(300_000, 11, 12), (249_000, 10, 11)])
    def test_a_resync_on_a_dropped_period_moves_the_count_of_the_next_dropped_one(
            self, caplog, length, moved, after):
        labeller = self.anchored()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            assert self.close(labeller, 100_000) == self.T
            assert self.close(labeller, 100_000, self.T + 6) == self.T + 1
            assert self.close(labeller, 100_000, self.T + 7) == self.T + 2
            assert self.close(labeller, length, self.T + 8) is None
            assert self.close(labeller, 60_000, self.T + moved) is None
            assert self.close(labeller, 100_000, self.T + after) == self.T + after
            assert self.close(labeller, 100_000, self.T + after + 1) == self.T + after + 1
        faults = self.faults(caplog)
        assert faults[-2:] == [f"labels resynced by +5 s from second {self.T + moved}: "
                               f"3 consecutive on-time frames agree",
                               self.off(60_000, self.T + moved)]
        assert self.UNANCHORED not in faults
        # Every line: the three mismatches, the missed edge counted from T+2's
        # closing edge (T+3 to T+5, or T+3 to T+4 for 2.49 periods), the resync
        # and the off period; nothing else.
        assert faults == self.mismatches([self.T + 1, self.T + 2, self.T + 3], 5) + [
            f"missed PPS edge: a period of {length} samples; "
            f"seconds {self.T + 3} to {self.T + moved - 6} dropped",
            f"labels resynced by +5 s from second {self.T + moved}: "
            f"3 consecutive on-time frames agree",
            self.off(60_000, self.T + moved)]

    # Unwritten periods between written ones: a malformed PPS (2 Hz, 60 000- or
    # 25 000-sample periods). The labels after the run advance by its rounded
    # total from the last written period's closing edge: (period, periods,
    # seconds).
    @pytest.mark.parametrize(("n", "periods", "advance"), [
        (50_000, 10, 5), (60_000, 5, 3), (25_000, 8, 2)])
    @pytest.mark.parametrize(("d", "count"), list(PREFIXES.values()), ids=list(PREFIXES))
    def test_a_run_of_unwritten_periods_advances_by_its_rounded_total(
            self, caplog, d, count, n, periods, advance):
        labeller = self.drifted(d, count)
        second = self.T + count
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            run = [labeller.close_period(n) for _ in range(periods)]
            labels = [self.close(labeller, p, second + advance + k)
                      for k, p in enumerate(_drift_periods(300, d))]
        assert run == [None] * periods
        assert labels == list(range(second + advance, second + advance + 300))
        faults = self.faults(caplog, logging.ERROR)
        assert len(faults) == periods
        assert all(f.startswith(f"PPS period off its length: {n} samples") for f in faults)
        assert self.UNANCHORED not in caplog.messages
        # Each line names the second the count gives that period, a half-way
        # count rounded up at every step (offsets from the run's first second).
        assert faults == [f"PPS period off its length: {n} samples, not 100000 +- 500; "
                          f"second {second + s} dropped" for s in self.RUN_SECONDS[n]]

    # The seconds named by each period of a run above: cumulative counts of
    # 0, .5, 1, ... (50 000), 0, .6, 1.2, ... (60 000), 0, .25, .5, ... (25 000).
    RUN_SECONDS = {50_000: [0, 1, 1, 2, 2, 3, 3, 4, 4, 5],
                   60_000: [0, 1, 1, 2, 2],
                   25_000: [0, 0, 1, 1, 1, 1, 2, 2]}

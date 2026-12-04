"""Unit tests for the PPK2 digital-channel decoders and the second labeller.

These run without hardware. The Unix-time decoder is validated end-to-end
against the trusted RS232 serializer: a known timestamp is serialized, expanded
to ``bit_size`` samples per bit, chopped into PPK2-sized chunks and fed to the
decoder, which must reconstruct the original timestamp. The labeller (ADR 0015)
is driven by its two calls, as the collector makes them.
"""

import logging

import pytest

from data_collector.decoders import (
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
        # A frame read a millisecond after its second ended is not on time.
        labeller = SecondLabeller()
        labeller.close_period(30_000)
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            labeller.frame(self.T, self.T + 1.001)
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

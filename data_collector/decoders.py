"""Stateful decoders for the digital channels D0 and D1, and the labels they give.

``PpsDetector`` (D0) and ``UnixTimeDecoder`` (D1) process one digital-channel
chunk per call, carrying their state between calls. The decoder takes its
framing from the protocol, not from the chunks' shape (ADR 0012).

``SecondLabeller`` turns what they find into each PPS period's Unix second
(ADR 0015).
"""

import itertools
import logging
from collections.abc import Sequence

logger = logging.getLogger("Data collector")

# A serialized timestamp frame is 35 bits: 32 data + 1 start + 1 parity + 1 stop,
# the layout the sender's constants give (unix_time.unix_time; a test pins it).
TIMESTAMP_FRAME_BITS = 35

# How far a PPS period may be off its nominal length and still be written as
# one second, as a fraction of it (ADR 0015, amendment 4): 500 samples at
# 100 kS/s, twice the worst PTP transient seen on the benches. A period further
# off is a second split by a spurious edge, or a gap, and its rows are dropped,
# unless it spans a single missed edge and each of its halves is within this
# tolerance: it is then written as two seconds (amendment 5).
PERIOD_TOLERANCE = 0.005


class PpsDetector:
    """Detect the PPS (Pulse Per Second) edge in digital channel 0.

    Each call processes one chunk of digital samples and returns
    ``(found, index)`` where ``index`` is the position of the PPS rising edge
    inside the chunk when ``found`` is True.
    """

    def __init__(
        self,
        pps_len: int = 3,
        security: int = 100050,
        expected_period_samples: int = 100_000,
    ) -> None:
        # pps_len: minimum pulse length (in samples) used to reject early
        #   detections (about 30 µs on our system).
        # security: number of samples without a PPS before an error is logged,
        #   then again once per expected period while none comes.
        # expected_period_samples: nominal samples per PPS period (one second at
        #   the PPK2 full rate); a shorter measured period is logged as a warning.
        self.pps_len = pps_len
        self.security = security
        self.expected_period_samples = expected_period_samples
        self.current_pps_len = 0
        self.ppscount = 0
        # The sample count past which the next missing-PPS error is logged.
        self.next_missing_report = security

    def process(self, digital_channel: Sequence[int]) -> tuple[bool, int | None]:
        if digital_channel.count(1) and self.current_pps_len > self.pps_len + 10:
            # test to avoid early detections: a new PPS beginning was found
            index = digital_channel.index(1)
            self.current_pps_len += len(digital_channel[:index])
            logger.info(f"PPS period = {self.current_pps_len} samples")
            if self.current_pps_len < self.expected_period_samples:
                logger.warning(f"PPS period = {self.current_pps_len} samples")
            self.current_pps_len = len(digital_channel[index:])
            self.next_missing_report = self.security

            self.ppscount += 1
            logger.info(f"PPS count = {self.ppscount}")
            logger.debug(f"digital_channel.count(1) = {digital_channel.count(1)}")
            return True, index

        if self.current_pps_len > self.next_missing_report:
            # No PPS in the last second (security samples acquired without one),
            # reported once per period rather than per chunk: about 380 lines a
            # second flooded the log (ADR 0013 A19).
            logger.error(f"no pps after {self.next_missing_report} samples")
            self.next_missing_report += self.expected_period_samples

        self.current_pps_len += len(digital_channel)
        # PPS is not completed yet
        return False, None


class UnixTimeDecoder:
    """Decode the serialized Unix timestamp carried on digital channel 1.

    Uses RS232 bitstream decoding: each bit lasts ``bit_size`` digital samples.
    Each call processes one chunk and returns ``(found, bits)`` where ``bits`` is
    the 35-bit frame once a full timestamp has been accumulated.
    """

    def __init__(self, bit_size: int) -> None:
        self.bit_size = bit_size
        self.bit_vector: list[int] = []
        # remain holds the (level, length) of the run still in progress at the end
        # of the last chunk, accumulated across however many chunks it spans.
        # (1, 0) means "idle": no frame is being acquired.
        self.remain = (1, 0)

    def _emit(self) -> tuple[bool, list[int]]:
        """Take the completed frame and return to idle."""
        result = self.bit_vector[:TIMESTAMP_FRAME_BITS]
        self.bit_vector = []
        self.remain = (1, 0)
        return True, result

    def process(self, digital_channel: Sequence[int]) -> tuple[bool, list[int] | None]:
        # A run of equal levels carries `length // bit_size` bits. Runs routinely
        # span several chunks (a bit is ~909 samples, a chunk is 256), so a run is
        # only counted once it *ends*: its length is accumulated across chunks in
        # `remain` and floor-divided exactly once. Dividing a partial run and
        # carrying the rest separately would drop the remainder every time.
        bit_size = self.bit_size
        groups = [(k, len(list(j))) for k, j in itertools.groupby(digital_channel)]

        level, length = self.remain

        for group_level, group_length in groups:
            if group_level == level:
                # Same run, continued in this chunk (or across the boundary).
                length += group_length
                continue

            # The level changed, so the run is complete: count it whole. This is
            # the only place a length is divided, and it happens once per run
            # whether or not the run's samples were split across chunks -- which
            # is what a transition landing exactly on a chunk boundary used to
            # break, by merging the finished run's length into the next one.
            self._close_run(level, length // bit_size)
            level, length = group_level, group_length
            if len(self.bit_vector) >= TIMESTAMP_FRAME_BITS:
                return self._emit()

        if self.bit_vector and len(self.bit_vector) + (length // bit_size) >= TIMESTAMP_FRAME_BITS:
            # The frame's stop bit runs into the idle level, so the last run never
            # "ends" within the frame: count it in place once it is long enough to
            # complete the frame, rather than waiting for the next second's edge.
            self.bit_vector += [level] * (length // bit_size)
            return self._emit()

        self.remain = (level, length)
        return False, None

    def _close_run(self, level: int, bits: int) -> None:
        """Fold a completed run into the frame being collected, keeping framing.

        Framing comes from the protocol itself rather than from a sync heuristic:

        * A frame is 35 bits and opens with the *low* start bit, so a high run
          longer than a whole frame cannot lie inside one. It can only be the
          gap between frames, which means anything collected so far was
          mis-framed noise and is dropped. Recovery is therefore bounded by one
          gap, i.e. one second, whatever the decoder was doing before.
        * For the same reason a frame never opens on a high run, so high runs
          seen while nothing has been collected yet are leading idle and are
          discarded. The first bit kept is always a start bit.
        """
        if level == 1 and bits >= TIMESTAMP_FRAME_BITS:
            self.bit_vector = []
        elif self.bit_vector or level == 0:
            self.bit_vector += [level] * bits


class SecondLabeller:
    """Label each PPS period with its Unix second, from the PPS count (ADR 0015).

    Frames only anchor and check the labels. A frame is *on time* when the chunk
    that completed it was read during the second it carries (``int(t) ==
    value``). The first on-time frame anchors the series. A period within
    :data:`PERIOD_TOLERANCE` of the nominal length is written as one second and
    moves the label by one. The samples of any other period add to the count
    from the reference edge, and the next period's label is the reference label
    plus that count in whole nominal periods, a half-way count rounded up: so
    the parts of a second split by a spurious edge add up to it, and a longer
    gap moves the label as far. When that moves the label by exactly two and
    the period's halves, ``p // 2`` and ``p - p // 2``, are each within the
    tolerance (a single missed edge), the period is written as two seconds,
    the first half under its label and the second under the next one (ADR
    0015, amendment 5); any other such period is dropped, a ``missed PPS edge``
    when the label moves by two or more, else ``PPS period off its length``.
    The closing edge of each period written becomes the reference edge (the
    anchor period's opening edge until one is), so neither a sample rate off
    its nominal value nor a gap's remainder adds up past it (amendment 6). A
    period off its length counts toward no resync, and in the anchor's own
    period it drops the anchor (the next on-time frame anchors the series
    again). A frameless period is labelled like any other. After the anchor
    each frame is judged against its period's label; ``resync_after``
    consecutive periods whose single frame is on time and off by one same
    offset move the labels by that offset from the next period.

    The collector calls :meth:`frame` for each decoded frame and
    :meth:`close_period` at each PPS edge, which returns the label to write the
    closing period's rows under, or None to write nothing; on a label,
    :attr:`closed_seconds` says how many seconds the period is written as.
    """

    def __init__(self, nominal_period: int = 100_000, resync_after: int = 3) -> None:
        # nominal_period: samples per PPS period (one second at the PPK2 rate).
        # resync_after: consecutive agreeing on-time frames that move the labels.
        self.nominal_period = nominal_period
        # The most samples a written second, or each half of a split period,
        # may be off nominal_period.
        self.max_period_error = round(nominal_period * PERIOD_TOLERANCE)
        self.resync_after = resync_after
        self.edges = 0
        # The current period's label: None until the series is anchored.
        self.label: int | None = None
        # The label of the period the reference edge opens, and the samples from
        # that edge to the current period's opening edge. The reference edge is
        # the anchor period's opening edge, then the closing edge of each period
        # written (amendment 6).
        self.reference_label: int | None = None
        self.since_reference = 0
        # The current period is the anchor's own: its opening edge may be a
        # spurious one (amendment 4).
        self.anchor_period = False
        # A frame anchored the series before the first PPS edge: the period that
        # edge opens gets this label (the partial period before it is not written).
        self.pending_label: int | None = None
        # The current period's frames that are not late: (value or None, on time).
        self.frames: list[tuple[int | None, bool]] = []
        self.late = False
        # The resync candidate: its offset and how many consecutive periods agree.
        self.offset = 0
        self.agreeing = 0
        # The seconds the last closed period is written as: 2 when it is split
        # at a single missed edge, else 1; meaningful only when close_period
        # returned a label.
        self.closed_seconds = 1

    def frame(self, value: int | None, read_time: float) -> None:
        """Judge one decoded frame; ``value`` is None when it did not deserialize."""
        on_time = value is not None and int(read_time) == value
        if self.label is None and self.pending_label is None:
            self._first_frame(value, read_time, on_time)
            return
        if self.label is None:
            # Anchored, but the first PPS edge has not come yet: nothing to judge.
            return
        label = self.label
        if value is not None and value == label - 1 and not on_time:
            logger.warning(f"UNIX time (IN): {value} late in second {label}; ignored")
            self.late = True
        elif self.frames:
            logger.warning(f"UNIX time (IN): {value} is a second frame in second {label}; ignored")
            self.frames.append((value, on_time))
        elif value is None:
            logger.error(f"second {label}: Unix time deserialize error; labels kept")
            self.frames.append((value, on_time))
        elif value == label:
            logger.info(f"UNIX time (IN): {value}")
            self.frames.append((value, on_time))
        else:
            logger.error(f"UNIX time (IN): {value} does not match second {label} "
                         f"(read at {read_time:.3f}); labels kept")
            self.frames.append((value, on_time))

    def _first_frame(self, value: int | None, read_time: float, on_time: bool) -> None:
        """Anchor the series on the first on-time frame; ignore any other."""
        if value is None:
            logger.error(f"unable to find first unix time after {self.edges} seconds, "
                         f"value deserialization error")
        elif not on_time:
            logger.warning(f"Ignoring first Unix time {value} read at {read_time:.3f}: "
                           f"not on time; waiting for an on-time one")
        elif self.edges:
            logger.info(f"FIRST Unix time found: {value}")
            self.label = self.reference_label = value
            self.since_reference = 0
            self.anchor_period = True
            self.frames.append((value, on_time))
        else:
            # No edge opened this period: its rows have no second to start from.
            logger.info(f"FIRST Unix time found: {value} (before the first PPS edge: "
                        f"that partial second is not written)")
            self.pending_label = value + 1

    def close_period(self, period_samples: int) -> int | None:
        """Close the current period at a PPS edge; return the label to write it under.

        On a label, :attr:`closed_seconds` is 2 when the period is to be written
        as two seconds (a single missed edge), from that label on; else 1.
        """
        self.edges += 1
        self.closed_seconds = 1
        label = self.label
        if label is None:
            if self.pending_label is not None:
                # The first edge after a pre-edge anchor: it opens the reference period.
                self.label = self.reference_label = self.pending_label
                self.since_reference = 0
                self.anchor_period = True
                self.pending_label = None
            self._new_period()
            return None

        if not self.frames and not self.late:
            logger.warning(f"second {label}: no Unix time frame")
        anchor_period = self.anchor_period
        self.anchor_period = False
        if abs(period_samples - self.nominal_period) <= self.max_period_error:
            # One second: the label moves by one, whatever fraction of a period
            # the samples since the reference edge add up to (amendment 6).
            seconds = 1
            next_label = label + 1
        else:
            # Count on from the reference edge, so the parts of a second split
            # by a spurious edge still add up to it.
            self.since_reference += period_samples
            next_label = self.reference_label + self._whole_periods(self.since_reference)
            # A single missed edge (amendment 5): the count moves by exactly two
            # and each half holds about one second's samples.
            seconds = 2 if next_label - label == 2 and self._halves_hold_a_second(
                period_samples) else 0
        missed = not seconds and next_label - label >= 2
        # A second split by a spurious edge (each part would be spread over a
        # whole second, one label written twice), or a gap short of two
        # periods: not one second's rows.
        off_length = not seconds and not missed
        if off_length:
            logger.error(f"PPS period off its length: {period_samples} samples, not "
                         f"{self.nominal_period} +- {self.max_period_error}; "
                         f"second {label} dropped")
            if anchor_period:
                # The anchor's own period: its opening edge may be the spurious
                # one, and every later label would count from it. Anchor again
                # on the next on-time frame.
                logger.error("the anchor's period is off its length: waiting for "
                             "another on-time Unix time frame")
                self.label = self.reference_label = None
                self.since_reference = 0
                self.agreeing = 0
                self._new_period()
                return None
            # Nor does such a period count toward a resync.
            self.agreeing = 0
        else:
            self._count_for_resync(label)
        if seconds == 2:
            self.closed_seconds = 2
            logger.warning(f"missed PPS edge: a period of {period_samples} samples; "
                           f"split into seconds {label} and {label + 1}")
        elif missed:
            logger.error(f"missed PPS edge: a period of {period_samples} samples; "
                         f"seconds {label} to {next_label - 1} dropped")
        if self.agreeing == self.resync_after:
            self.reference_label += self.offset
            next_label += self.offset
            logger.warning(f"labels resynced by {self.offset:+d} s from second {next_label}: "
                           f"{self.resync_after} consecutive on-time frames agree")
            self.agreeing = 0
        if seconds:
            # The written period's closing edge becomes the reference edge: a
            # rate off its nominal value (nominal + d samples a period moves the
            # rounding after about nominal / (2 |d|) periods) or a gap's
            # remainder cannot add up past it (amendment 6).
            self.reference_label = next_label
            self.since_reference = 0
        self.label = next_label
        self._new_period()
        return label if seconds else None

    def _halves_hold_a_second(self, period_samples: int) -> bool:
        """Whether both halves of a period, ``p // 2`` and ``p - p // 2``, lie
        within :data:`PERIOD_TOLERANCE` of the nominal length.

        The rate is taken as constant over a period split at a single missed
        edge, so the inner second starts at the midpoint (amendment 5).
        """
        first_half = period_samples // 2
        return (abs(first_half - self.nominal_period) <= self.max_period_error
                and abs(period_samples - first_half - self.nominal_period)
                <= self.max_period_error)

    def _whole_periods(self, samples: int) -> int:
        """``samples`` in whole nominal periods, a half-way count rounded up."""
        return (2 * samples + self.nominal_period) // (2 * self.nominal_period)

    def _count_for_resync(self, label: int) -> None:
        """Count the closing period toward a resync, or restart the count."""
        if self.late or len(self.frames) != 1:
            self.agreeing = 0
            return
        value, on_time = self.frames[0]
        if value is None or not on_time or value == label:
            self.agreeing = 0
            return
        offset = value - label
        if self.agreeing and offset == self.offset:
            self.agreeing += 1
        else:
            self.offset = offset
            self.agreeing = 1

    def _new_period(self) -> None:
        self.frames = []
        self.late = False

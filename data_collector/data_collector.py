"""
    data_collector.py
    Author: Yacine Zemali - ICube Laboratory

    This script collects power consumption data from the measuring device (the
    Nordic Power Profiler Kit II, PPK2, by default)
        - Reads raw chunks from a queue and decodes them through the device
          (current samples and digital channels D0/D1)
        - Extracts consumption data, PPS pulses, and Unix timestamps
        - Synchronizes timestamps for accurate measurement logging
        - Spreads each PPS period's samples over its second (ADR 0026)
        - Averages the current (mA) of consecutive samples into each row at a
          reduced rate (-s)
        - Writes results to an output file
"""

from __future__ import annotations

import logging
import sys
from array import array
from functools import lru_cache
from multiprocessing.queues import Queue
from statistics import mean

from drivers.base import Device
from serialize import rs232_deserialize
from unix_time.unix_time import (
    TIMESTAMP_DATA_BITS,
    TIMESTAMP_PARITY,
    TIMESTAMP_STOP_BITS,
    TX_BAUD_RATE,
)

from .decoders import PpsDetector, SecondLabeller, UnixTimeDecoder
from .sinks import RowSink, make_sink

# PPK2 full sampling rate (samples per second), which every device must deliver
# (ADR 0013 contract): the collectors refuse a device that declares another.
PPK2_SAMPLE_RATE_HZ = 100_000
# Microseconds in one second, used to spread each PPS period's rows over it.
MICROSECONDS_PER_SECOND = 1_000_000
# Sample spacing at full rate (1 / PPK2_SAMPLE_RATE_HZ), expressed in microseconds.
SAMPLE_INTERVAL_US = 10
# Conversion factor from the raw microampere readings to milliamperes.
MICROAMPS_PER_MILLIAMP = 1000
# A full second normally yields about PPK2_SAMPLE_RATE_HZ samples (measured
# ~99.8% of the nominal rate). Warn when a second carries fewer than this
# fraction of the expected count, which indicates dropped samples.
SAMPLE_LOSS_WARNING_RATIO = 0.98
# In --no-pps-ptp mode the PPK2's DUT-power soft-start (inrush limiting) gates the
# output current on/off for the first ~270 ms after start_measuring, so the early
# samples read ~0 mA. PPS/PTP mode never shows this because it writes nothing
# before the first labelled second, 1-2 s in (ADR 0015).
# Discard a fixed warm-up window so the no-pps output starts on stable data
# (measured: no zero-gated samples remain well before 500 ms).
NOPTP_WARMUP_S = 0.5
# In PPS/PTP mode a run that sees no PPS edge on D0 for this many seconds of
# samples ends, with NO_PPS_EXIT_CODE: no row can be labelled without one, and
# the run used to go on writing nothing, then end as a success (ADR 0017). A
# healthy start's longest gap seen was about 1.85 s (ADR 0013 A19). Counted in
# samples, so a lagging collector or a slow device open does not shorten it.
NO_PPS_TIMEOUT_S = 10
# The collector's exit status for that end, which monitor.py reports by name;
# 1 stays the generic failure (an uncaught error, an output that cannot open).
NO_PPS_EXIT_CODE = 2
# In PPS/PTP mode a run whose labels never anchor (no on-time Unix time frame on
# D1: no sender, garbled frames, frames read too late to be on time) writes no
# row either: it ends once this many seconds of samples have passed with no
# anchor held, with NO_UNIX_TIME_EXIT_CODE (ADR 0017, amendment 1). Counted in
# samples, as NO_PPS_TIMEOUT_S is, so a D0 that misfires (an edge in every
# chunk) cannot shorten it; any anchor taken starts the count over.
NO_UNIX_TIME_TIMEOUT_S = 10
# The collector's exit status for that end, which monitor.py reports by name.
NO_UNIX_TIME_EXIT_CODE = 3
# Period lengths whose full-rate row offsets are kept (ADR 0026, amendment 1). A
# run's written periods hold a few samples either side of PPK2_SAMPLE_RATE_HZ
# (99 996 to 100 004 on the benches, 99 500 to 100 500 at most: ADR 0015,
# amendment 4); each kept length costs N offsets of 8 bytes.
FULL_RATE_OFFSET_CACHE_SIZE = 16

logger = logging.getLogger("Data collector")

def sample_offset_us(index: int, period_samples: int) -> int:
    """Position of sample ``index`` within its PPS period, in whole microseconds.

    The PPS edges bound the second and the device takes its ``period_samples``
    samples at even intervals of its own clock, so sample ``index`` lies
    ``index / period_samples`` of the way through the second (ADR 0026). The
    position is rounded half up, in integers: exact, and within 0.5 us of
    ``index * 1_000_000 / period_samples``.
    """
    return ((2 * MICROSECONDS_PER_SECOND * index + period_samples)
            // (2 * period_samples))


@lru_cache(maxsize=FULL_RATE_OFFSET_CACHE_SIZE)
def _row_offsets_us(period_samples: int) -> array:
    """``sample_offset_us`` of every sample of a ``period_samples``-sample period.

    Computed once per period length and kept: the same few lengths recur
    second after second, and a lookup costs less than a division per row
    (ADR 0026, amendment 1). Callers only read the array.
    """
    # sample_offset_us(j, period_samples), inlined: a call per sample would
    # cost ~100k calls for each new length.
    numerator_step = 2 * MICROSECONDS_PER_SECOND
    denominator = 2 * period_samples
    return array("l", [(j * numerator_step + period_samples) // denominator
                       for j in range(period_samples)])


def exact_mean(values: list[float]) -> float:
    """Arithmetic mean of a list of floats: ``statistics.mean``'s value.

    ``statistics.mean`` sums exactly (as ``Fraction``s) and rounds once. That is
    the right answer, but almost all of its cost is object overhead: on a CM4 it
    was 213 ms per second of data at 1000 rows/s and 688 ms at 10000 rows/s,
    i.e. up to 40% of the collector's entire per-second budget, which is a large
    part of why the collector cannot keep up with the PPK2.

    Same result, without the ``Fraction`` machinery. Every finite float is exactly
    ``numerator / 2**k``, so rescaling every numerator to the largest denominator
    in the bucket makes the sum an exact integer; ``int / int`` is correctly
    rounded in Python, so the single final rounding is precisely the one
    ``statistics.mean`` performs. The equality is by construction, not by luck --
    and it is pinned by the golden master and by an explicit comparison against
    ``statistics.mean`` (see ``tests/test_data_collector.py``).

    A NaN or an infinity has no integer ratio: a bucket holding one is
    averaged by ``statistics.mean`` itself. A NaN, or both signs of infinity,
    give NaN, written ``nan``; one sign of infinity among finite values gives
    that infinity, written ``inf`` or ``-inf``. At full rate each such sample
    is its own row (ADR 0026, amendment 2). Finite buckets never take that
    path.

    Args:
        values: non-empty bucket of samples.

    Returns:
        The mean, ``statistics.mean(values)``; bit for bit when every value
        is finite.
    """
    try:
        ratios = [value.as_integer_ratio() for value in values]
    except (ValueError, OverflowError):
        # NaN raises ValueError, an infinity OverflowError.
        return mean(values)
    largest_denominator = max(denominator for _, denominator in ratios)
    # Exact: every denominator divides the largest one (all are powers of two).
    total = sum(numerator * (largest_denominator // denominator)
                for numerator, denominator in ratios)
    return total / (largest_denominator * len(values))


def average_second_rows(one_sec_samples: list[float],
                        samples_per_sec: int) -> list[tuple[int, float]]:
    """Spread one PPS period's samples over its second as output rows (ADR 0026).

    The PPS edges bound the second, and its N samples are spread over it: each
    row is stamped at its first sample's position, ``sample_offset_us``. At full
    rate (``samples_per_sec`` of PPK2_SAMPLE_RATE_HZ), and whenever the period
    holds no more samples than the rows asked for, every sample is a row: N
    rows, none merged, no gap before the next PPS edge. At a reduced rate R
    below N, bucket i holds samples ``i * N // R`` up to ``(i + 1) * N // R``:
    R buckets whose sizes differ by at most one sample, spread evenly over the
    second, each averaged into one row. A period of exactly 100 000 samples
    gives the 10 us grid at full rate and the ``1_000_000 / R`` grid for an R
    that divides it.

    Args:
        one_sec_samples: raw current samples (in microamperes) of one PPS
            period.
        samples_per_sec: requested number of output rows per second.

    Returns:
        ``(offset_us, current_mA)`` rows, where ``offset_us`` is the microsecond
        offset within the second and ``current_mA`` is the bucket average
        converted to milliamperes.
    """
    period_samples = len(one_sec_samples)
    if samples_per_sec < PPK2_SAMPLE_RATE_HZ and period_samples > samples_per_sec:
        # Reduced rate. Every bucket holds at least one sample, since R < N.
        # Single-element buckets skip the averaging, and the rest use
        # exact_mean rather than statistics.mean: same value, without the
        # Fraction overhead that dominated this path.
        rows = []
        start = 0
        for i in range(1, samples_per_sec + 1):
            end = i * period_samples // samples_per_sec
            bucket = one_sec_samples[start:end]
            current_uA = bucket[0] if len(bucket) == 1 else exact_mean(bucket)
            rows.append((sample_offset_us(start, period_samples),
                         current_uA / MICROAMPS_PER_MILLIAMP))
            start = end
        return rows

    # One row per sample. Each bucket would hold a single value, whose mean is
    # the value itself, so the averaging is skipped: at full rate it would run
    # ~100k times/s.
    if period_samples < PPK2_SAMPLE_RATE_HZ * SAMPLE_LOSS_WARNING_RATIO:
        logger.warning(f"not enough samples: one sec sample len = {period_samples}")

    return [
        (offset_us, sample / MICROAMPS_PER_MILLIAMP)
        for offset_us, sample in zip(_row_offsets_us(period_samples), one_sec_samples)
    ]

def _check_sample_rate(device: Device) -> None:
    """Exit with status 1 unless ``device`` declares PPK2_SAMPLE_RATE_HZ.

    The decoders' bit size, the 10 us sample spacing, the sample-loss warning and
    the no-PPS decimation all assume that rate, so a device delivering another
    would be timestamped wrongly without any error (ADR 0013, 2.1).
    """
    if device.sample_rate_hz != PPK2_SAMPLE_RATE_HZ:
        logger.error(f"Unsupported device sample rate {device.sample_rate_hz} Hz; "
                     f"the collector needs {PPK2_SAMPLE_RATE_HZ} Hz")
        sys.exit(1)


def open_sink(file_value: str | None, output_addr: tuple[str, int] | None,
              plain: bool = False) -> RowSink:
    """Open the run's output, or exit with status 1 if it cannot be opened.

    It leaves process.pid alone: monitor.py's run, or hold, wrote it and removes it.
    ``plain`` is make_sink's.
    """
    try:
        return make_sink(file_value, output_addr, plain)
    except OSError as e:
        logger.error(f"Unable to open monitoring output: {e}")
        sys.exit(1)


def data_collector(file_value: str | None, samples_per_sec: int, device: Device,
                   q: Queue, output_addr: tuple[str, int] | None = None) -> None:
    """ decode the raw chunks in the queue q into samples and digital channels #0 and #1
        stop when a None sentinel is read from the queue
        Each PPS period is written under its Unix second, counted from the PPS
        edges (a period spanning a single missed edge as two seconds); the
        frames on D1 anchor and check that count (ADR 0015).
    Args:
        file_value: csv, semi-colon separated file (None when streaming to a socket)
        samples_per_sec: requested output rows per second
        device: the opened device, whose decode() turns each raw chunk into
            (samples, digital_channel_0, digital_channel_1)
        q: queue of the reader's raw chunks, each paired with its system read time
        output_addr: optional (host, port); when set, measurement lines are streamed
            as text to that TCP endpoint instead of a file/stdout (service mode)
    """
    _check_sample_rate(device)

    total_samples_read = 0
    one_sec_samples = []

    # The sender's line rate: 1/110 baud = 9090 us per bit, so 909 samples per bit.
    bit_size = round(PPK2_SAMPLE_RATE_HZ / TX_BAUD_RATE)
    pps_detector = PpsDetector(expected_period_samples=PPK2_SAMPLE_RATE_HZ)
    unix_time_decoder = UnixTimeDecoder(bit_size=bit_size)
    labeller = SecondLabeller(nominal_period=PPK2_SAMPLE_RATE_HZ)
    no_pps_limit = NO_PPS_TIMEOUT_S * PPK2_SAMPLE_RATE_HZ
    no_unix_time_limit = NO_UNIX_TIME_TIMEOUT_S * PPK2_SAMPLE_RATE_HZ
    # Samples read since the labels last held an anchor (or since the start).
    unanchored_samples = 0

    sink = open_sink(file_value, output_addr)

    while (item := q.get()) is not None:
        read_data, read_time = item
        samples, digital_channel_0, digital_channel_1 = device.decode(read_data)

        total_samples_read += len(samples)

        bool_pps, index_pps = pps_detector.process(digital_channel_0)

        if pps_detector.current_pps_len > no_pps_limit:
            # No row can be labelled without a PPS edge: end the run instead of
            # going on writing nothing (ADR 0017). What was written stays; the
            # parent sees the exit status and tears the run down.
            logger.error(f"no PPS edge on D0 for {NO_PPS_TIMEOUT_S} s: ending the acquisition")
            sink.close()
            sys.exit(NO_PPS_EXIT_CODE)

        # PPS edge: a second boundary was found, so close and emit that second.
        if bool_pps:
            logger.debug(f"queue size {q.qsize()}")
            logger.debug(f"PPS found, index = {index_pps}, count = {pps_detector.ppscount}")
            one_sec_samples += samples[:index_pps]
            # Guard the debug line: building the message computes mean() over the
            # whole second (~100k samples) and would run every second even with
            # debug disabled.
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(f"{labeller.label} - PPS count: {pps_detector.ppscount} - Average {len(one_sec_samples)} samples: {mean(one_sec_samples)/MICROAMPS_PER_MILLIAMP:.2f}mA")

            # The closing period's label; None before the anchor, for a period
            # that spans missed edges (but one split into two seconds) and for
            # one off its nominal length.
            label = labeller.close_period(len(one_sec_samples))

            if label is not None:
                # A period spanning a single missed edge is written as two
                # seconds, split at its midpoint (ADR 0015, amendment 5);
                # any other period as its own second, unsliced.
                if labeller.closed_seconds == 2:
                    half = len(one_sec_samples) // 2
                    seconds = [(label, one_sec_samples[:half]),
                               (label + 1, one_sec_samples[half:])]
                else:
                    seconds = [(label, one_sec_samples)]
                for second, second_samples in seconds:
                    # Only output if we have a valid timestamp, and build the
                    # rows only then: a dropped period of up to 10^6 samples
                    # (ADR 0017) would build as many rows for nothing (ADR 0026,
                    # amendment 1).
                    # WARNING: output is in mA.
                    rows = average_second_rows(second_samples, samples_per_sec)
                    # The sink owns the line terminator and batching (the file
                    # sink still writes the whole second in a single call); the
                    # body is unchanged, so file/stdout output stays
                    # byte-for-byte identical.
                    sink.write_rows(
                        f"{second}.{offset_us:06d} ; {current_mA:.4f}"
                        for offset_us, current_mA in rows
                    )

            logger.debug(f"one sec sample len = {len(one_sec_samples)}")
            one_sec_samples = samples[index_pps:]
        else:
            one_sec_samples += samples

        # Decode the Unix timestamp from D1 and let the labeller judge it
        # against the PPS count, at the time the chunk completing it was read.
        # The decoder call is deliberately outside the guard below: that guard
        # only means "this frame did not deserialize", and a ValueError escaping
        # the bit-level decoder is a different fault that must not be reported as
        # a deserialize error.
        time_found, frame_bits = unix_time_decoder.process(digital_channel_1)
        if time_found:
            try:
                value = rs232_deserialize(''.join(str(x) for x in frame_bits),
                                          data_bits=TIMESTAMP_DATA_BITS,
                                          parity=TIMESTAMP_PARITY,
                                          stop_bits=TIMESTAMP_STOP_BITS)
            except ValueError:
                value = None
            labeller.frame(value, read_time)

        # Without an anchor no row can be labelled: end the run instead of going
        # on writing nothing (ADR 0017, amendment 1); what was written stays.
        # Checked after the chunk's frames, so a frame that anchors in the chunk
        # reaching the limit still counts.
        if labeller.label is None and labeller.pending_label is None:
            unanchored_samples += len(samples)
            if unanchored_samples > no_unix_time_limit:
                logger.error(f"no on-time Unix time on D1 for {NO_UNIX_TIME_TIMEOUT_S} s: "
                             f"ending the acquisition")
                sink.close()
                sys.exit(NO_UNIX_TIME_EXIT_CODE)
        else:
            unanchored_samples = 0

    logger.info(f"Total samples read during acquisition: {total_samples_read}")
    # Release the sink on normal termination: flush the file and, for the TCP
    # sink (service mode), close the connection promptly so the broker sees EOF
    # instead of waiting for process teardown. Abnormal exits fall back to
    # interpreter/OS cleanup, as before.
    sink.close()

# Data collector used in --no-pps-ptp mode (system-time stamps, decimate-averaging)
def data_collector_noptp(file_value: str | None, samples_per_sec: int, device: Device,
                         q: Queue, output_addr: tuple[str, int] | None = None) -> None:
    """ decode the raw chunks in the queue q into samples on a system-time timeline
        stop when a None sentinel is read from the queue
    Args:
        file_value: csv, semi-colon separated file (None when streaming to a socket)
        samples_per_sec: requested output rows per second (ADR 0008). Implemented
            by averaging `decimation` consecutive raw samples per row; at the full
            rate (decimation == 1) every raw sample is emitted unchanged.
        device: the opened device, whose decode() turns each raw chunk into
            samples (the digital channels are not used in this mode)
        q: queue of the reader's raw chunks, each paired with its system read time
        output_addr: optional (host, port); when set, measurement lines are streamed
            as text to that TCP endpoint instead of a file/stdout (service mode)
        The output format is "timestamp ; current_mA". Timestamps stay on the
        continuous system-time timeline (first read time + 10 us per raw sample);
        an averaged row is stamped at its bucket's FIRST raw sample, matching the
        PPS-mode convention, where a row sits at its bucket's first sample's
        position within the second (ADR 0026).
    """
    _check_sample_rate(device)

    total_samples_read = 0
    first_timestamp = None
    interval = SAMPLE_INTERVAL_US / MICROSECONDS_PER_SECOND  # 10 uS between samples at full rate
    # Drop the PPK2 source soft-start window (see NOPTP_WARMUP_S): skip the first
    # samples but keep counting them so the timeline stays continuous and absolute.
    warmup_samples = round(NOPTP_WARMUP_S * PPK2_SAMPLE_RATE_HZ)
    # Integer decimation factor: each output row averages `decimation` consecutive
    # post-warm-up raw samples. round() means a non-divisor rate (e.g. -s 3) is
    # honoured approximately; the effective output rate is logged below.
    decimation = max(1, round(PPK2_SAMPLE_RATE_HZ / samples_per_sec))
    if decimation * samples_per_sec != PPK2_SAMPLE_RATE_HZ:
        logger.info(
            f"requested rate {samples_per_sec}/s is not a divisor of "
            f"{PPK2_SAMPLE_RATE_HZ}: averaging {decimation} samples per row -> "
            f"effective rate {PPK2_SAMPLE_RATE_HZ / decimation:g} rows/s"
        )
    # Bucket in progress, carried across queue chunks (a bucket usually straddles
    # q.get() boundaries): raw samples (uA) and the global index of its first one.
    bucket = []
    bucket_start = 0

    sink = open_sink(file_value, output_addr)

    while True:
        item = q.get()
        if item is None:
            break

        read_data, timestamp = item
        samples, _, _ = device.decode(read_data)
        # The number of raw samples is equal to the number of samples in the samples list

        # Anchor the timeline on the first read's system time, then advance by a
        # fixed 10 us per sample using a continuous global index. The per-chunk
        # read time must NOT be the base of every chunk: the PPK2 delivers samples
        # over USB in bursts, so consecutive reads are spaced irregularly and
        # faster than the 2.55 ms a 256-sample chunk spans. Re-basing each chunk on
        # its read time made chunk time ranges overlap, so samples looked out of
        # order when sorted by timestamp (the samples themselves are in order).
        if first_timestamp is None and samples:
            first_timestamp = timestamp

        if decimation == 1:
            # Full rate: emit every raw sample unchanged. This branch is the
            # historical full-rate path, kept byte-for-byte identical (golden
            # rule) and free of any per-sample bucketing overhead.
            # WARNING: output is in mA. The sink owns the terminator/batching. Samples
            # within the warm-up window are skipped (but still counted, above/below).
            sink.write_rows(
                f"{(first_timestamp + (total_samples_read + i) * interval):.6f} ; {samples[i] / MICROAMPS_PER_MILLIAMP:.4f}"
                for i in range(len(samples))
                if total_samples_read + i >= warmup_samples
            )
            total_samples_read += len(samples)
            continue

        # Reduced rate: decimate-average. Post-warm-up samples fill `bucket`; each
        # full bucket becomes one row stamped at its first sample's timeline slot.
        rows = []
        for i, sample in enumerate(samples):
            global_index = total_samples_read + i
            if global_index < warmup_samples:
                continue
            if not bucket:
                bucket_start = global_index
            bucket.append(sample)
            if len(bucket) == decimation:
                # exact_mean: statistics.mean's value without its Fraction cost.
                rows.append((bucket_start, exact_mean(bucket)))
                bucket = []
        total_samples_read += len(samples)
        if rows:
            # WARNING: output is in mA, same line format as the full-rate path.
            sink.write_rows(
                f"{(first_timestamp + start * interval):.6f} ; {avg_uA / MICROAMPS_PER_MILLIAMP:.4f}"
                for start, avg_uA in rows
            )

    if bucket:
        # Flush the final partial bucket (the acquisition stopped mid-bucket):
        # keep the averaged tail rather than dropping it. Single-element buckets
        # skip the mean, as in average_second_rows (identical output).
        avg_uA = bucket[0] if len(bucket) == 1 else exact_mean(bucket)
        sink.write_rows(
            [f"{(first_timestamp + bucket_start * interval):.6f} ; {avg_uA / MICROAMPS_PER_MILLIAMP:.4f}"]
        )

    logger.info(f"Total samples read during acquisition: {total_samples_read}")
    # Release the sink on normal termination (see data_collector): prompt file
    # flush / TCP close; abnormal exits fall back to interpreter/OS cleanup.
    sink.close()

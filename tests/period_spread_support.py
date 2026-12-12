"""The rule of ADR 0026, written out independently of the collector's code.

In PPS/PTP mode the PPS edges bound the second and a period's N samples are
spread over it. ``samples_per_sec`` (R) asks for R rows a second; R = 100 000 is
the full rate. B rows are written: B = N at the full rate or when R >= N (a row
per sample), else B = R. Bucket i holds samples ``i * N // B`` up to
``(i + 1) * N // B``; its row sits at its first sample's position in the second,
``b_i * 10**6 / N`` rounded half up, and carries the bucket's exact mean in mA
(a one-sample bucket: the sample itself).

The offsets here go through ``fractions.Fraction`` rather than the integer
formula of the specification, so that a test comparing the two cannot share a
mistake with the code.
"""

import math
from fractions import Fraction
from statistics import mean

FULL_RATE = 100_000
MICROSECONDS = 1_000_000
HALF = Fraction(1, 2)


def position_us(index: int, period_samples: int) -> Fraction:
    """Sample ``index``'s exact position in its period's second, in microseconds."""
    return Fraction(index * MICROSECONDS, period_samples)


def offset_us(index: int, period_samples: int) -> int:
    """That position rounded half up to whole microseconds."""
    return math.floor(position_us(index, period_samples) + HALF)


def row_count(period_samples: int, samples_per_sec: int) -> int:
    """The B rows a period of N samples gives at R rows a second."""
    if samples_per_sec == FULL_RATE or samples_per_sec >= period_samples:
        return period_samples
    return samples_per_sec


def bucket_starts(period_samples: int, samples_per_sec: int) -> list[int]:
    """The first sample of each bucket, ``b_i = i * N // B``, i = 0..B-1."""
    rows = row_count(period_samples, samples_per_sec)
    return [i * period_samples // rows for i in range(rows)]


def buckets(samples: list[float], samples_per_sec: int) -> list[list[float]]:
    """The period's samples cut into the B buckets of the rule, in order."""
    n = len(samples)
    rows = row_count(n, samples_per_sec)
    return [samples[i * n // rows:(i + 1) * n // rows] for i in range(rows)]


def spread_rows(samples: list[float], samples_per_sec: int) -> list[tuple[int, float]]:
    """The (offset_us, current_mA) rows ADR 0026 gives for one period of uA samples."""
    n = len(samples)
    starts = bucket_starts(n, samples_per_sec)
    return [(offset_us(start, n),
             (bucket[0] if len(bucket) == 1 else mean(bucket)) / 1000)
            for start, bucket in zip(starts, buckets(samples, samples_per_sec))]


def first_difference(actual, expected) -> str | None:
    """None when the two sequences are equal (``==``), else where they first differ.

    For the long sequences of a second's rows: on CI (the ``CI`` variable set)
    pytest explains a failing ``==`` between lists by diffing their whole reprs,
    about 8 minutes for 100 000 rows that all differ. ``assert
    first_difference(a, b) is None`` checks the same equality and reports only
    the first differing item and both lengths.
    """
    actual, expected = list(actual), list(expected)
    if actual == expected:
        return None
    for index, (got, want) in enumerate(zip(actual, expected)):
        if got != want:
            return (f"item {index}: {got!r} != {want!r} "
                    f"(lengths {len(actual)} and {len(expected)})")
    shorter = min(len(actual), len(expected))
    extra = actual[shorter] if len(actual) > shorter else expected[shorter]
    return (f"lengths {len(actual)} and {len(expected)}: equal up to item {shorter}, "
            f"then {extra!r}")


def spread_lines(label: int, samples: list[float], samples_per_sec: int) -> list[str]:
    """The output lines of one written period: ``<label>.<offset:06d> ; <mA:.4f>``."""
    return [f"{label}.{offset:06d} ; {current:.4f}"
            for offset, current in spread_rows(samples, samples_per_sec)]

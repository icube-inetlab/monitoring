"""Unit tests for the hardware-free helpers of the data collector.

`average_second_rows` turns one PPS period's samples into the rows written
under its second. ADR 0026: the PPS edges bound the second and its N samples are
spread over it. At the full rate every sample is a row, sample j at
round(j * 10**6 / N) us (half up); at a reduced rate R < N, bucket i holds
samples i * N // R up to (i + 1) * N // R, averaged into one row at its first
sample's position. The expected rows come from `period_spread_support`, which
states the rule with exact fractions; the cases a regression would most likely
hit are also pinned as literals.
"""

import functools
import gc
import importlib
import logging
import math
import random
import tracemalloc
from fractions import Fraction
from statistics import mean

import pytest

from data_collector.data_collector import (
    FULL_RATE_OFFSET_CACHE_SIZE,
    PPK2_SAMPLE_RATE_HZ,
    SAMPLE_LOSS_WARNING_RATIO,
    average_second_rows,
    exact_mean,
    sample_offset_us,
)
from period_spread_support import buckets, first_difference, position_us, spread_rows
from period_spread_support import offset_us as exact_offset_us

FULL = 100_000
# The benches' periods (99 996 to 100 004), the nominal one, and the bounds of
# the periods the collector writes (ADR 0015 amendment 4: 100 000 +- 500).
PERIODS = [99_500, 99_996, 99_999, 100_000, 100_001, 100_002, 100_004, 100_500]
# The package re-exports the `data_collector` function under the module's name:
# the module itself, to monkeypatch the names it uses.
dc_module = importlib.import_module("data_collector.data_collector")
NAN = float("nan")
INF = float("inf")


def same_float(actual, expected):
    """True when `actual` is `expected`: NaN for NaN, else equal (an infinity's sign too)."""
    if math.isnan(expected):
        return math.isnan(actual)
    return not math.isnan(actual) and actual == expected


def samples_of(n, seed=0):
    """`n` distinct-looking currents in uA, as the PPK2 reports them (floats)."""
    rng = random.Random(n * 7919 + seed)
    return [rng.uniform(0.0, 200_000.0) for _ in range(n)]


def offsets(rows):
    return [offset for offset, _ in rows]


def currents(rows):
    return [current for _, current in rows]


class TestAverageSecondRows:
    def test_downsampled_buckets(self):
        # 100 samples averaged into 10 rows of 10, a tenth of a second apart.
        samples = list(range(100))  # microamperes
        rows = average_second_rows(samples, samples_per_sec=10)

        assert len(rows) == 10
        for i, (offset_us, current_ma) in enumerate(rows):
            assert offset_us == i * 100_000
            bucket = samples[i * 10 : (i + 1) * 10]
            assert current_ma == mean(bucket) / 1000

    def test_microamps_to_milliamps_conversion(self):
        # One bucket per sample when len <= samples_per_sec.
        rows = average_second_rows([1000, 2000, 3000], samples_per_sec=10)
        assert currents(rows) == [1.0, 2.0, 3.0]

    def test_fewer_samples_than_rate_keeps_one_bucket_each(self):
        # Three samples spread over the second: 0, 1/3 and 2/3 s, rounded to the
        # nearest microsecond (the old fixed grid put the third at 666 666).
        rows = average_second_rows([5, 7, 9], samples_per_sec=100)
        assert rows == [(0, 0.005), (333_333, 0.007), (666_667, 0.009)]

    def test_offsets_are_monotonic_within_one_second(self):
        rows = average_second_rows(list(range(1000)), samples_per_sec=7)
        assert len(rows) == 7
        assert all(a < b for a, b in zip(offsets(rows), offsets(rows)[1:]))
        assert all(0 <= offset < 1_000_000 for offset in offsets(rows))
        # Buckets start at i * 1000 // 7 (0, 142, 285, ...), a millisecond a
        # sample: one bucket of 142 samples, then six of 143.
        assert rows == [(0, 70.5 / 1000), (142_000, 213 / 1000), (285_000, 356 / 1000),
                        (428_000, 499 / 1000), (571_000, 642 / 1000),
                        (714_000, 785 / 1000), (857_000, 928 / 1000)]

    def test_excess_samples_are_spread_over_the_buckets(self):
        # A few more samples than rows asked for: exactly samples_per_sec rows.
        # Bucket i starts at i * 12 // 10, so the two-sample buckets are the
        # fifth and the last, not the first two (the old front-loaded split).
        samples = [float(i) for i in range(12)]
        rows = average_second_rows(samples, samples_per_sec=10)
        assert rows == [
            (0, 0.0), (83_333, 0.001), (166_667, 0.002), (250_000, 0.003),
            (333_333, 0.0045), (500_000, 0.006), (583_333, 0.007),
            (666_667, 0.008), (750_000, 0.009), (833_333, 0.0105),
        ]

    def test_single_element_bucket_equals_sample_value(self):
        # The single-element fast path must return exactly the sample value (mA).
        rows = average_second_rows([8000.5, 1234.0, -1.25], samples_per_sec=100)
        assert currents(rows) == [8000.5 / 1000, 1234.0 / 1000, -1.25 / 1000]

    @pytest.mark.parametrize("missing", [1, 2])
    def test_slightly_fewer_samples_than_rate(self, missing):
        # A couple fewer samples than requested: one row per sample, no
        # averaging or padding.
        sps = 10
        samples = [float(i) for i in range(sps - missing)]
        rows = average_second_rows(samples, samples_per_sec=sps)
        assert len(rows) == sps - missing
        assert currents(rows) == [x / 1000 for x in samples]

    @pytest.mark.parametrize("rate", [1, 10, 99_999, FULL])
    def test_an_empty_period_gives_no_row(self, rate):
        assert average_second_rows([], rate) == []


class TestFullRateSpread:
    """At the full rate every sample is a row, spread over the whole second."""

    @pytest.mark.parametrize("n", PERIODS)
    def test_every_sample_is_a_row_at_its_position(self, n):
        samples = samples_of(n)
        rows = average_second_rows(samples, FULL)

        assert len(rows) == n
        # No merging, also for N > 100 000: each row is its own sample, in mA.
        assert first_difference(currents(rows), [sample / 1000 for sample in samples]) is None
        assert first_difference(rows, spread_rows(samples, FULL)) is None
        # Each offset is its sample's exact position, rounded to the nearest us.
        for j, offset in enumerate(offsets(rows)):
            assert abs(offset - position_us(j, n)) <= Fraction(1, 2), (j, offset)
        assert offsets(rows)[0] == 0
        assert all(a < b for a, b in zip(offsets(rows), offsets(rows)[1:]))

    @pytest.mark.parametrize("n", PERIODS)
    def test_the_last_row_closes_the_second(self, n):
        # round(10**6 (N - 1) / N): no gap before the next PPS edge, and no row
        # at or past it (the old grid left 999 960 here for 99 996 samples).
        # 999 990 for every period the collector writes: from 999 989.95 (99 500
        # samples) to 999 990.05 (100 500).
        rows = average_second_rows(samples_of(n), FULL)
        assert rows[-1][0] == 999_990

    def test_a_nominal_period_keeps_the_10_us_grid(self):
        samples = samples_of(FULL)
        rows = average_second_rows(samples, FULL)
        assert first_difference(offsets(rows), range(0, 1_000_000, 10)) is None
        assert first_difference(currents(rows), [sample / 1000 for sample in samples]) is None

    @pytest.mark.parametrize("n", [100_002, 100_500])
    def test_a_long_period_merges_nothing(self, n):
        # The old code averaged the first N - 100 000 pairs into 100 000 rows.
        rows = average_second_rows([float(k) for k in range(n)], FULL)
        assert len(rows) == n
        assert first_difference(currents(rows), [k / 1000 for k in range(n)]) is None

    def test_a_period_of_a_million_samples_stays_inside_its_second(self):
        # ADR 0026: offsets start at 0, strictly increase and stay below the
        # next second for any period of up to 10**6 samples (a PPS missing for
        # up to 10 s is spread before the labeller drops it): here one per us.
        rows = average_second_rows([1.0] * 1_000_000, FULL)
        assert first_difference(offsets(rows), range(1_000_000)) is None

    def test_a_half_microsecond_rounds_up(self):
        # Sample 781 of 99 968 sits at exactly 7812.5 us: half up gives 7813
        # (round() would give 7812, truncation 7812).
        rows = average_second_rows(samples_of(99_968), FULL)
        assert rows[781][0] == 7813
        assert rows[780][0] == 7802  # 7802.49...: down
        assert rows[782][0] == 7823  # 7822.5...: up

    def test_a_half_microsecond_rounds_up_in_a_short_period(self):
        # 128 samples: 7812.5 us apart, every odd one on a half.
        rows = average_second_rows(samples_of(128), FULL)
        assert offsets(rows)[:6] == [0, 7813, 15_625, 23_438, 31_250, 39_063]


class TestReducedRateSpread:
    """At a reduced rate R < N: R buckets of N // R or N // R + 1 samples, spread."""

    @pytest.mark.parametrize("rate", [1, 3, 7, 100, 128, 1000, 10_000, 99_999])
    @pytest.mark.parametrize("n", [99_500, 99_968, 99_996, 100_000, 100_002, 100_500])
    def test_rows_are_the_buckets_of_the_rule(self, n, rate):
        samples = samples_of(n, seed=rate)
        rows = average_second_rows(samples, rate)
        expected_rows = min(rate, n)

        assert len(rows) == expected_rows
        assert first_difference(rows, spread_rows(samples, rate)) is None
        # Every sample in exactly one bucket, in order; sizes differ by <= 1.
        parts = buckets(samples, rate)
        assert first_difference([x for part in parts for x in part], samples) is None
        assert max(map(len, parts)) - min(map(len, parts)) <= 1
        # Offsets: first 0, strictly increasing, inside the second, and each
        # within half a microsecond of its bucket's first sample.
        assert offsets(rows)[0] == 0
        assert all(a < b for a, b in zip(offsets(rows), offsets(rows)[1:]))
        assert offsets(rows)[-1] < 1_000_000
        start = 0
        for (offset, current), part in zip(rows, parts):
            assert abs(offset - position_us(start, n)) <= Fraction(1, 2)
            # The exact mean, the same float statistics.mean gives.
            assert current == (part[0] if len(part) == 1 else mean(part)) / 1000
            start += len(part)

    @pytest.mark.parametrize("rate", [1, 10, 100, 1000, 10_000])
    def test_a_nominal_period_is_unchanged(self, rate):
        # N = 100 000 and R dividing it: equal buckets at i * 10**6 / R, the old
        # output byte for byte.
        samples = samples_of(FULL, seed=rate)
        size = FULL // rate
        rows = average_second_rows(samples, rate)
        assert first_difference(
            rows, [(i * 1_000_000 // rate, mean(samples[i * size:(i + 1) * size]) / 1000)
                   for i in range(rate)]) is None

    @pytest.mark.parametrize("rate", [1, 2, 4, 8, 10, 16, 100, 125, 1000, 10_000, 50_000])
    @pytest.mark.parametrize("n", [99_500, 99_501, 99_996, 99_999, 100_001, 100_002,
                                   100_499, 100_500])
    def test_rows_sit_at_most_10_us_before_the_old_grid(self, n, rate):
        # Bucket i starts at the last sample at or before i / R of the second.
        rows = average_second_rows(samples_of(n), rate)
        for i, offset in enumerate(offsets(rows)):
            grid = i * 1_000_000 // rate
            assert grid - 10 <= offset <= grid, (i, grid, offset)

    def test_the_larger_buckets_are_spread_not_front_loaded(self):
        # 100 002 samples into 99 999 rows: three two-sample buckets, near a
        # third, two thirds and the end of the second.
        n, rate = 100_002, 99_999
        samples = [float(k) for k in range(n)]
        rows = average_second_rows(samples, rate)
        assert len(rows) == rate
        singles = {k / 1000 for k in range(n)}
        merged = [i for i, (_, current) in enumerate(rows) if current not in singles]
        assert merged == [33_332, 66_665, 99_998]
        assert rows[0] == (0, 0.0)
        assert rows[33_332] == (333_313, 33_332.5 / 1000)
        assert rows[33_333] == (333_333, 33_334 / 1000)
        # The last bucket: samples 100 000 and 100 001, at 10**11 / 100 002 us.
        assert rows[-1] == (999_980, 100_000.5 / 1000)

    def test_a_half_microsecond_rounds_up(self):
        # 99 968 samples in 128 buckets of 781: bucket i starts at i * 7812.5 us.
        rows = average_second_rows(samples_of(99_968), 128)
        assert offsets(rows)[:6] == [0, 7813, 15_625, 23_438, 31_250, 39_063]

    @pytest.mark.parametrize(("n", "rate"), [(99_996, 99_999), (99_999, 99_999), (50, 100),
                                             (3, 7)])
    def test_a_period_with_fewer_samples_than_rows_gives_a_row_per_sample(self, n, rate):
        samples = samples_of(n)
        rows = average_second_rows(samples, rate)
        assert len(rows) == n
        assert first_difference(currents(rows), [sample / 1000 for sample in samples]) is None
        assert first_difference(
            offsets(rows), [(2 * j * 1_000_000 + n) // (2 * n) for j in range(n)]) is None
        # The same offsets from the exact positions, not the code's integer formula.
        assert first_difference(offsets(rows), [exact_offset_us(j, n) for j in range(n)]) is None

    def test_a_reduced_rate_just_under_a_period_merges_one_pair(self):
        # R = 99 999 and N = 100 000: one two-sample bucket, at the end.
        samples = [float(k) for k in range(FULL)]
        rows = average_second_rows(samples, 99_999)
        assert len(rows) == 99_999
        assert rows[:3] == [(0, 0.0), (10, 0.001), (20, 0.002)]
        assert rows[-1] == (999_980, 99_998.5 / 1000)

    # ADR 0026, amendment 2: a bucket holding a NaN averages to NaN, one holding
    # an infinity to it (both infinities: NaN), as statistics.mean gives; every
    # other row is the rule's, unchanged.
    @pytest.mark.parametrize(("n", "rate", "bucket", "where", "poison", "expected"), [
        (FULL, 100, 37, "middle", [NAN], NAN),
        (FULL, 1000, 0, "first", [INF], INF),
        (FULL, 1000, 999, "last", [-INF], -INF),
        (99_996, 7, 3, "middle", [INF, -INF], NAN),
        (100_002, 100, 99, "last", [NAN], NAN),
        (99_500, 128, 64, "first", [NAN, INF], NAN),
        (100_500, 3, 1, "middle", [-INF], -INF),
        # A two-sample bucket among single ones (R = 99 999 < N = 100 002).
        (100_002, 99_999, 33_332, "last", [INF], INF),
        (100_002, 99_999, 33_332, "first", [NAN], NAN),
        # A single-sample bucket, its sample the row.
        (100_002, 99_999, 33_333, "first", [-INF], -INF),
    ])
    def test_a_non_finite_sample_is_its_buckets_row(self, n, rate, bucket, where, poison,
                                                     expected):
        samples = samples_of(n, seed=bucket)
        clean = spread_rows(samples, rate)
        start, end = bucket * n // rate, (bucket + 1) * n // rate
        positions = {"first": range(start, start + len(poison)),
                     "last": range(end - len(poison), end),
                     "middle": range((start + end) // 2, (start + end) // 2 + len(poison))}[where]
        assert len(positions) == len(poison) <= end - start
        poisoned = list(samples)
        for position, value in zip(positions, poison):
            poisoned[position] = value

        rows = average_second_rows(poisoned, rate)

        assert len(rows) == len(clean) == min(rate, n)
        assert offsets(rows) == offsets(clean)
        assert same_float(rows[bucket][1], expected / 1000), rows[bucket]
        assert first_difference(rows[:bucket], clean[:bucket]) is None
        assert first_difference(rows[bucket + 1:], clean[bucket + 1:]) is None

    def test_non_finite_samples_in_several_buckets(self):
        # NaN in bucket 2, +inf in 5, -inf in 8; 100 000 samples, R = 10.
        samples = samples_of(FULL, seed=3)
        clean = spread_rows(samples, 10)
        poisoned = list(samples)
        poisoned[20_000] = NAN
        poisoned[59_999] = INF
        poisoned[80_500] = -INF
        rows = average_second_rows(poisoned, 10)

        assert offsets(rows) == [i * 100_000 for i in range(10)]
        poisoned_rows = {2: NAN, 5: INF, 8: -INF}
        for i, (offset, current) in enumerate(rows):
            if i in poisoned_rows:
                assert same_float(current, poisoned_rows[i]), (i, current)
            else:
                assert (offset, current) == clean[i]


@functools.cache
def exact_offsets(n):
    """Every sample's offset in an n-sample period, from the exact positions."""
    if n == 1_000_000:
        return tuple(range(n))  # one sample a microsecond, exactly
    return tuple(exact_offset_us(j, n) for j in range(n))


def row_per_sample(samples):
    """The rows of a period written a row per sample (ADR 0026 rule 1)."""
    return list(zip(exact_offsets(len(samples)), [sample / 1000 for sample in samples]))


class TestFullRateOffsetCache:
    """ADR 0026 amendment 1: a speed change, the rows identical whatever the call order.

    The row-per-sample offsets may be kept per period length, but no call may
    see another length's offsets, a stale value, or a list another call returned.
    Each call below gets fresh samples (its own seed), so rows carried over from
    an earlier call of the same length show as wrong currents.
    """

    def check(self, n, seed, rate=FULL):
        samples = samples_of(n, seed=seed)
        rows = average_second_rows(samples, rate)
        assert len(rows) == n, (n, seed, rate)
        assert first_difference(rows, row_per_sample(samples)) is None, (n, seed, rate)
        return rows

    def test_the_cache_size_is_sixteen_lengths(self):
        assert FULL_RATE_OFFSET_CACHE_SIZE == 16

    def test_the_same_length_repeated(self):
        for seed in range(4):
            self.check(99_997, seed)

    def test_interleaved_lengths(self):
        for seed, n in enumerate([99_997, 100_003, 99_997, 100_003, FULL, 99_997, FULL,
                                  100_003]):
            self.check(n, seed)

    def test_more_lengths_than_the_cache_then_the_first_ones_again(self):
        # 18 distinct lengths, the small ones 16 apart (equal modulo 16, 8, ...),
        # then the first ones after they have been pushed out, then all again in
        # reverse order: each call's rows are its own period's, by the rule.
        lengths = [99_997, 100_003] + [1_000 + 16 * k for k in range(FULL_RATE_OFFSET_CACHE_SIZE)]
        assert len(set(lengths)) > FULL_RATE_OFFSET_CACHE_SIZE
        seed = 0
        for n in lengths + [99_997, 100_003, 1_000, 1_016] + lengths[::-1]:
            seed += 1
            self.check(n, seed)

    def test_an_evicted_length_is_recomputed(self):
        self.check(99_996, 1)
        for k in range(FULL_RATE_OFFSET_CACHE_SIZE + 1):
            self.check(500 + k, k + 2)
        rows = self.check(99_996, 100)
        # Literal anchors for this length, besides the rule's every offset.
        assert offsets(rows)[:3] == [0, 10, 20]
        assert offsets(rows)[49_998] == 500_000
        assert offsets(rows)[-1] == 999_990

    def test_tiny_and_huge_periods_interleaved(self):
        for seed, n in enumerate([1, 1_000_000, 2, 128, 1, 2, 1_000_000, 128, 1]):
            rows = self.check(n, seed)
            if n == 1:
                assert offsets(rows) == [0]
            elif n == 2:
                assert offsets(rows) == [0, 500_000]
            elif n == 128:
                assert offsets(rows)[:6] == [0, 7813, 15_625, 23_438, 31_250, 39_063]
                assert offsets(rows)[-1] == 992_188  # 127 * 7812.5 = 992 187.5: up
            else:
                assert offsets(rows)[-1] == 999_999

    def test_a_rate_at_or_above_the_period_shares_the_rule(self):
        # R >= N writes a row per sample too: the same rows as the full rate, in
        # any order with the full rate and with a reduced rate on the same N.
        self.check(50, 1, rate=100)
        self.check(50, 2)
        self.check(50, 3, rate=50)
        self.check(50, 4)
        self.check(99_997, 5, rate=99_999)
        self.check(99_997, 6)
        self.check(99_997, 7, rate=99_997)

    @pytest.mark.parametrize("rate", [1000, 99_999, 7])
    def test_the_reduced_rate_is_unchanged_between_full_rate_calls(self, rate):
        n = 100_003
        self.check(n, 1)
        for seed in (2, 3):
            samples = samples_of(n, seed=seed)
            rows = average_second_rows(samples, rate)
            assert len(rows) == rate
            assert first_difference(rows, spread_rows(samples, rate)) is None
            self.check(n, seed + 10)

    @pytest.mark.parametrize("rate", [FULL, 99_999])
    def test_each_call_returns_a_new_list(self, rate):
        n = 99_998
        samples = samples_of(n, seed=1)
        expected = row_per_sample(samples)
        first = average_second_rows(samples, rate)
        second = average_second_rows(samples, rate)
        assert first is not second
        # Mutating or clearing one call's result changes no later call's rows.
        first[0] = (123, 4.5)
        first.append((1_000_000, 0.0))
        second.clear()
        assert first_difference(average_second_rows(samples, rate), expected) is None
        third = average_second_rows(samples, rate)
        third.reverse()
        del third[:10]
        other = samples_of(n, seed=2)
        assert first_difference(average_second_rows(other, rate), row_per_sample(other)) is None
        assert first_difference(average_second_rows(samples, rate), expected) is None

    @pytest.mark.parametrize("rate", [1, 7, 99_999, FULL])
    def test_an_empty_period_still_gives_no_row(self, rate):
        self.check(99_997, 1)
        self.check(1, 2)
        assert average_second_rows([], rate) == []
        self.check(99_997, 3)

    def test_the_lengths_kept_stay_bounded(self, caplog):
        # More distinct lengths than are kept (a run whose periods vary widely):
        # once FULL_RATE_OFFSET_CACHE_SIZE lengths have been seen, what the row
        # builder keeps stops growing, and it costs about 8 bytes an offset (ADR
        # 0026 amendment 1: 16 lengths of 100 000 offsets keep about 13 MB).
        # 40 odd lengths of 4 001 to 4 079 samples, none an earlier test's: the
        # first 16 kept cost 16 * 4 031 * 8 = 516 KB (tracemalloc counts the
        # bytes asked for, the same on every allocator, platform and load); a
        # 17th kept length adds 32 KB, all 40 kept add 768 KB, and 16 kept as
        # Python ints cost about 2.3 MB. tracemalloc only counts what is
        # allocated while it traces: an earlier test's kept offsets, freed when
        # pushed out, do not lower the count.
        lengths = range(4_001, 4_081, 2)
        assert len(lengths) == 40
        per_offset = 8  # bytes, the ADR's figure
        source = [1.0] * lengths[-1]
        # No log record (each would be a short period's warning) in the count.
        caplog.set_level(logging.ERROR, logger="Data collector")
        already = tracemalloc.is_tracing()
        gc.collect()
        if not already:
            tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            for k, n in enumerate(lengths):
                rows = average_second_rows(source[:n], FULL)
                assert len(rows) == n
                del rows
                if k == FULL_RATE_OFFSET_CACHE_SIZE - 1:
                    gc.collect()
                    full = tracemalloc.get_traced_memory()[0] - before
            gc.collect()
            grown = tracemalloc.get_traced_memory()[0] - before
        finally:
            if not already:
                tracemalloc.stop()
        assert grown < 4_000_000, grown
        # Bounded: the 24 lengths after the 16th keep less than one more length
        # (each kept length grows by 16 samples, 128 bytes, over them: 3 KB).
        assert grown - full < per_offset * lengths[0], (full, grown)
        # About 8 bytes an offset: at most 16 lengths, a 10 % margin.
        assert grown < FULL_RATE_OFFSET_CACHE_SIZE * lengths[-1] * per_offset * 1.1, grown
        # Still the rule's rows, for the first length and the last.
        self.check(lengths[0], 1)
        self.check(lengths[-1], 2)


class TestSampleOffsetUs:
    @pytest.mark.parametrize(("index", "n", "expected"), [
        (0, 99_996, 0),
        (1, 99_996, 10),
        (99_995, 99_996, 999_990),
        (99_999, 100_000, 999_990),
        (100_001, 100_002, 999_990),
        (781, 99_968, 7813),
        (1, 128, 7813),
        (2, 128, 15_625),
        (1, 3, 333_333),
        (2, 3, 666_667),
        (50_000, 100_000, 500_000),
    ])
    def test_offsets(self, index, n, expected):
        assert sample_offset_us(index, n) == expected

    @pytest.mark.parametrize("n", [99_500, 99_968, 100_002, 100_500])
    def test_matches_the_rows(self, n):
        rows = average_second_rows(samples_of(n), FULL)
        assert first_difference([sample_offset_us(j, n) for j in range(n)], offsets(rows)) is None


class TestSampleLossWarning:
    # The warning concerns periods written a row per sample: the full rate, or a
    # rate at or above the period's sample count.

    def test_threshold_is_98000_samples_per_second(self):
        # Pinned as a literal on purpose. Deriving the expected value from
        # PPK2_SAMPLE_RATE_HZ * SAMPLE_LOSS_WARNING_RATIO (as the cases below
        # once did) makes every case move with the constant, so the ratio could
        # be relaxed to anything at all and the suite would stay green while
        # dropped samples went unreported.
        assert PPK2_SAMPLE_RATE_HZ * SAMPLE_LOSS_WARNING_RATIO == 98_000

    def test_warns_when_samples_are_lost(self, caplog):
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            average_second_rows([1000] * 97_000, samples_per_sec=97_000)
        assert "not enough samples: one sec sample len = 97000" in caplog.text

    def test_no_warning_for_a_nearly_full_second(self, caplog):
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            average_second_rows([1000] * 99_000, samples_per_sec=99_000)
        assert "not enough samples" not in caplog.text

    def test_warns_one_sample_below_the_threshold(self, caplog):
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            average_second_rows([1000] * 97_999, samples_per_sec=97_999)
        assert "not enough samples" in caplog.text

    def test_silent_exactly_at_the_threshold(self, caplog):
        # Strictly below warns; exactly 98000 is acceptable. Without this the
        # comparison could be loosened to `<=` unnoticed.
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            average_second_rows([1000] * 98_000, samples_per_sec=98_000)
        assert "not enough samples" not in caplog.text

    def test_warns_at_the_full_rate(self, caplog):
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            average_second_rows([1000] * 97_999, samples_per_sec=FULL)
        assert [r.getMessage() for r in caplog.records] == [
            "not enough samples: one sec sample len = 97999"]
        assert caplog.records[0].levelno == logging.WARNING

    def test_silent_at_the_full_rate_at_the_threshold(self, caplog):
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            average_second_rows([1000] * 98_000, samples_per_sec=FULL)
        assert caplog.records == []

    def test_warns_for_a_short_period_at_a_rate_above_it(self, caplog):
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            average_second_rows([1000] * 50, samples_per_sec=100)
        assert [r.getMessage() for r in caplog.records] == [
            "not enough samples: one sec sample len = 50"]

    def test_silent_when_a_reduced_rate_averages_the_period(self, caplog):
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            average_second_rows([1000] * 50_000, samples_per_sec=1000)
        assert caplog.records == []

    def test_silent_for_a_rate_one_below_a_short_period(self, caplog):
        # R = N - 1 averages one pair, so the period is not written a row per
        # sample: no warning, as before ADR 0026, though N is below the threshold
        # (the case next to the R = N ones above, which warn).
        with caplog.at_level(logging.WARNING, logger="Data collector"):
            rows = average_second_rows([1000] * 97_999, samples_per_sec=97_998)
        assert len(rows) == 97_998
        assert caplog.records == []


class TestFirstDifference:
    """The helper behind the long comparisons above must fail when they differ."""

    def test_equal_sequences_give_none(self):
        assert first_difference([0, 10, 20], range(0, 30, 10)) is None
        assert first_difference([], []) is None

    def test_a_differing_item_is_reported(self):
        assert first_difference([(0, 1.0), (10, 2.0)], [(0, 1.0), (11, 2.0)]) == (
            "item 1: (10, 2.0) != (11, 2.0) (lengths 2 and 2)")

    def test_a_float_off_by_one_ulp_is_a_difference(self):
        assert first_difference([0.1], [0.1 + 2**-56]) == (
            "item 0: 0.1 != 0.10000000000000002 (lengths 1 and 1)")

    @pytest.mark.parametrize(("actual", "expected", "message"), [
        ([1, 2, 3], [1, 2], "lengths 3 and 2: equal up to item 2, then 3"),
        ([1, 2], [1, 2, 3], "lengths 2 and 3: equal up to item 2, then 3"),
        ([], [7], "lengths 0 and 1: equal up to item 0, then 7"),
    ])
    def test_a_longer_or_shorter_sequence_is_reported(self, actual, expected, message):
        assert first_difference(actual, expected) == message


class TestExactMean:
    """exact_mean replaces statistics.mean in the averaging hot path.

    The substitution is only legitimate if the two agree *bit for bit* (ADR
    0003): a value that merely rounds the same way on the data at hand would
    eventually differ on other data, and the measurement output must not depend
    on luck. These tests compare the raw floats, not the formatted output.
    """

    @pytest.mark.parametrize("values", [
        [1.0, 2.0],
        [0.1, 0.2, 0.3],
        [1e-9, 1e9],                       # extreme magnitude spread
        [1e300, 1e300],                    # near the top of the double range
        [5e-324, 5e-324, 5e-324],          # subnormals
        [0.0, 0.0],
        [-1.5, 2.5],                       # signed (the driver can return < 0)
        [1 / 3] * 7,
        [2.0**-1074, 2.0**1023],
    ])
    def test_matches_statistics_mean_on_edge_cases(self, values):
        assert exact_mean(values) == mean(values)

    def test_matches_statistics_mean_over_the_ppk2_value_range(self):
        # Deterministic (fixed seed) so this can never be a flaky gate.
        rng = random.Random(20260726)
        for _ in range(3000):
            size = rng.randrange(2, 200)
            # 0.1 uA .. 1 A, expressed in microamperes as the collector does.
            scale = 10 ** rng.uniform(-1, 6)
            values = [rng.uniform(0, scale) for _ in range(size)]
            assert exact_mean(values) == mean(values)

    def test_matches_statistics_mean_on_rounding_boundaries(self):
        # The values that would expose a sloppier substitution: buckets whose
        # exact mean sits within ~1e-13 mA of a boundary of the ".4f" output
        # format. A float-accumulating mean flips the last digit on ~6% of these.
        rng = random.Random(20260727)
        for _ in range(3000):
            size = rng.randrange(2, 101)
            target_mA = (rng.randrange(0, 10_000_000) + 0.5) / 10000
            total_uA = target_mA * 1000 * size
            values = [total_uA / size + rng.uniform(-1e-9, 1e-9) for _ in range(size)]
            assert exact_mean(values) == mean(values)

    def test_single_value_is_returned_unchanged(self):
        assert exact_mean([3.25]) == 3.25

    @pytest.mark.parametrize("n", [5000, 5003])
    def test_averaging_still_matches_statistics_mean_end_to_end(self, n):
        rng = random.Random(20260728)
        samples = [rng.uniform(0, 200_000) for _ in range(n)]
        rows = average_second_rows(samples, 250)
        expected = [mean(samples[i * n // 250:(i + 1) * n // 250]) / 1000 for i in range(250)]
        assert currents(rows) == expected

    # ADR 0026, amendment 2: a non-finite sample is written, never ends the
    # collector. exact_mean equals statistics.mean for every non-empty list,
    # the non-finite ones included (NaN, or the infinity of the sum).
    @pytest.mark.parametrize(("values", "expected"), [
        ([NAN], NAN),
        ([NAN, 1.0, 2.0], NAN),
        ([1.0, NAN], NAN),
        ([1.0, 2.0, INF], INF),
        ([INF, 1.0, 2.0], INF),
        ([1.0, -INF, 2.0], -INF),
        ([-INF, 3.5], -INF),
        ([INF, -INF], NAN),
        ([1.0, INF, 2.0, -INF], NAN),
        ([NAN, INF], NAN),
        ([-INF, NAN], NAN),
        ([INF], INF),
        ([-INF], -INF),
        ([INF, INF, 1.0], INF),
        ([0.1, 0.2, 1e300, NAN, 5e-324], NAN),
    ], ids=lambda value: repr(value).replace(" ", ""))
    def test_non_finite_values_give_statistics_means_value(self, values, expected):
        result = exact_mean(list(values))
        assert same_float(mean(values), expected)  # the oracle's own value
        assert type(result) is float
        assert same_float(result, mean(values)), (result, mean(values))
        assert same_float(result, expected), (result, expected)

    @pytest.mark.parametrize("values", [
        [1.0, 2.0],
        [0.1, 0.2, 0.3],
        [1e300, 1e300],
        [5e-324, 5e-324, 5e-324],
        [-1.5, 2.5],
        [1.7976931348623157e308, -1.7976931348623157e308, 1.0],
        [21_000.0] * 1000,
    ])
    def test_finite_buckets_never_reach_statistics_mean(self, monkeypatch, values):
        # statistics.mean's Fraction cost is what exact_mean exists to avoid:
        # with the module's `mean` made to raise, finite lists still give
        # statistics.mean's value.
        def refuse(_values):
            raise AssertionError("statistics.mean reached for a finite bucket")

        monkeypatch.setattr(dc_module, "mean", refuse)
        assert exact_mean(values) == mean(values)

    def test_finite_ppk2_range_buckets_never_reach_statistics_mean(self, monkeypatch):
        def refuse(_values):
            raise AssertionError("statistics.mean reached for a finite bucket")

        monkeypatch.setattr(dc_module, "mean", refuse)
        rng = random.Random(20261216)
        for _ in range(500):
            values = [rng.uniform(0, 10 ** rng.uniform(-1, 6))
                      for _ in range(rng.randrange(2, 200))]
            assert exact_mean(values) == mean(values)

    @pytest.mark.parametrize("values", [[1.0, NAN], [INF, 2.0], [3.0, -INF], [INF, -INF]],
                             ids=["nan", "inf", "-inf", "inf-and--inf"])
    def test_a_non_finite_bucket_is_averaged_by_statistics_mean(self, monkeypatch, values):
        # The module's `mean` is reached, with the bucket's values, and its
        # result is what exact_mean returns.
        calls = []
        marker = 12345.5

        def spy(bucket):
            calls.append(list(bucket))
            return marker

        monkeypatch.setattr(dc_module, "mean", spy)
        assert exact_mean(values) == marker
        assert len(calls) == 1
        assert [repr(value) for value in calls[0]] == [repr(value) for value in values]

    # The cost rule at the row builder (amendment 2): statistics.mean averages
    # the buckets holding a NaN or an infinity, each once, and no other bucket,
    # not even one of the same second. A fallback taken per second (or for
    # every bucket) gives the same rows, so only the calls tell it apart.
    @pytest.mark.parametrize(("n", "rate"), [(FULL, 10), (FULL, 1000), (99_996, 7),
                                             (100_002, 99_999)])
    def test_finite_periods_never_reach_statistics_mean(self, monkeypatch, n, rate):
        def refuse(_values):
            raise AssertionError("statistics.mean reached for a finite bucket")

        samples = samples_of(n, seed=11)
        expected = spread_rows(samples, rate)
        monkeypatch.setattr(dc_module, "mean", refuse)
        assert first_difference(average_second_rows(samples, rate), expected) is None

    def test_only_the_non_finite_buckets_reach_statistics_mean(self, monkeypatch):
        # 100 000 samples, R = 10: NaN in bucket 2, +inf in 5 (its last
        # sample), -inf in 8; buckets 0, 1, 3, 4, 6, 7 and 9 are finite.
        samples = samples_of(FULL, seed=3)
        poisoned = list(samples)
        poisoned[20_000] = NAN
        poisoned[59_999] = INF
        poisoned[80_500] = -INF
        calls = []

        def spy(bucket):
            calls.append([repr(value) for value in bucket])
            return mean(bucket)

        monkeypatch.setattr(dc_module, "mean", spy)
        rows = average_second_rows(poisoned, 10)

        assert calls == [[repr(value) for value in poisoned[start:start + 10_000]]
                         for start in (20_000, 50_000, 80_000)]
        assert offsets(rows) == [i * 100_000 for i in range(10)]
        assert [repr(current) for current in currents(rows)[2::3]] == ["nan", "inf", "-inf"]

    def test_a_non_finite_single_sample_bucket_never_reaches_statistics_mean(self,
                                                                             monkeypatch):
        # N = 100 002, R = 99 999: bucket 33 333 holds sample 33 334 alone; its
        # row is the sample itself, without any averaging.
        def refuse(_values):
            raise AssertionError("statistics.mean reached for a single-sample bucket")

        samples = samples_of(100_002, seed=4)
        poisoned = list(samples)
        poisoned[33_334] = -INF
        monkeypatch.setattr(dc_module, "mean", refuse)
        rows = average_second_rows(poisoned, 99_999)

        assert rows[33_333] == (333_333, -INF)
        assert first_difference(rows[:33_333], spread_rows(samples, 99_999)[:33_333]) is None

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

import logging
import random
from fractions import Fraction
from statistics import mean

import pytest

from data_collector.data_collector import (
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

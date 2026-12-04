"""Unit tests for the hardware-free helpers of the data collector.

split_list partitions one second of samples into the buckets that are then
averaged, so order preservation and even distribution are correctness-critical.
"""

import logging
import random
from statistics import mean

import pytest

from data_collector.data_collector import (
    PPK2_SAMPLE_RATE_HZ,
    SAMPLE_LOSS_WARNING_RATIO,
    average_second_rows,
    exact_mean,
    split_list,
)


class TestSplitListShape:
    @pytest.mark.parametrize(
        "length, num_lists, expected_sizes",
        [
            (10, 3, [4, 3, 3]),  # remainder distributed to the first sublists
            (7, 3, [3, 2, 2]),
            (9, 3, [3, 3, 3]),  # exact division
            (5, 1, [5]),
            (4, 4, [1, 1, 1, 1]),
        ],
    )
    def test_sizes(self, length, num_lists, expected_sizes):
        result = split_list(list(range(length)), num_lists)
        assert [len(part) for part in result] == expected_sizes

    def test_order_and_content_preserved(self):
        original = list(range(10))
        result = split_list(original, 3)
        flattened = [x for part in result for x in part]
        assert flattened == original

    def test_sizes_differ_by_at_most_one(self):
        result = split_list(list(range(100)), 7)
        sizes = [len(part) for part in result]
        assert max(sizes) - min(sizes) <= 1

    def test_all_sublists_non_empty(self):
        result = split_list(list(range(5)), 5)
        assert all(len(part) > 0 for part in result)


class TestSplitListEdgeCases:
    def test_more_lists_than_elements_caps_to_length(self):
        # num_lists is capped at len(original_list): one element per sublist.
        result = split_list([10, 20, 30], 10)
        assert result == [[10], [20], [30]]

    @pytest.mark.parametrize("num_lists", [0, -1, -5])
    def test_non_positive_num_lists_raises(self, num_lists):
        with pytest.raises(ValueError):
            split_list([1, 2, 3], num_lists)

    def test_empty_list_raises(self):
        # An empty input caps num_lists to 0, which is rejected.
        with pytest.raises(ValueError):
            split_list([], 3)


class TestAverageSecondRows:
    def test_downsampled_buckets(self):
        # 100 samples averaged into 10 evenly spaced rows.
        samples = list(range(100))  # microamperes
        rows = average_second_rows(samples, samples_per_sec=10)

        assert len(rows) == 10
        interval = 1_000_000 // 10
        for i, (offset_us, current_ma) in enumerate(rows):
            assert offset_us == i * interval
            bucket = samples[i * 10 : (i + 1) * 10]
            assert current_ma == pytest.approx(mean(bucket) / 1000)

    def test_microamps_to_milliamps_conversion(self):
        # One bucket per sample when len <= samples_per_sec.
        rows = average_second_rows([1000, 2000, 3000], samples_per_sec=10)
        assert [value for _, value in rows] == pytest.approx([1.0, 2.0, 3.0])

    def test_fewer_samples_than_rate_keeps_one_bucket_each(self):
        rows = average_second_rows([5, 7, 9], samples_per_sec=100)
        assert len(rows) == 3
        interval = 1_000_000 // 3
        assert [offset for offset, _ in rows] == [0, interval, 2 * interval]

    def test_offsets_are_monotonic_within_one_second(self):
        rows = average_second_rows(list(range(1000)), samples_per_sec=7)
        offsets = [offset for offset, _ in rows]
        assert offsets == sorted(offsets)
        assert all(0 <= offset < 1_000_000 for offset in offsets)

    def test_excess_samples_are_averaged_into_buckets(self):
        # A few more samples than requested (the observed +/- jitter at full
        # rate): output exactly samples_per_sec rows, the excess averaged into
        # the first buckets, the rest passed through unchanged.
        sps = 10
        samples = [float(i) for i in range(sps + 2)]  # 12 samples
        rows = average_second_rows(samples, samples_per_sec=sps)
        assert len(rows) == sps
        # split_list(12, 10): first two buckets hold two samples, the rest one.
        expected_ua = [mean([0, 1]), mean([2, 3])] + [float(x) for x in range(4, 12)]
        assert [value for _, value in rows] == pytest.approx([e / 1000 for e in expected_ua])

    def test_single_element_bucket_equals_sample_value(self):
        # The single-element fast path must return exactly the sample value (mA).
        rows = average_second_rows([8000.5, 1234.0, -1.25], samples_per_sec=100)
        assert [value for _, value in rows] == pytest.approx([8.0005, 1.234, -0.00125])

    @pytest.mark.parametrize("missing", [1, 2])
    def test_slightly_fewer_samples_than_rate(self, missing):
        # A couple fewer samples than requested (the observed -jitter at full
        # rate): full-rate path, one row per sample, no averaging or padding.
        sps = 10
        samples = [float(i) for i in range(sps - missing)]
        rows = average_second_rows(samples, samples_per_sec=sps)
        assert len(rows) == sps - missing
        assert [value for _, value in rows] == pytest.approx([x / 1000 for x in samples])


class TestSampleLossWarning:
    # The warning lives in the full-rate branch (len(samples) <= samples_per_sec),
    # so each case sets samples_per_sec equal to the sample count to reach it.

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

    def test_averaging_still_matches_statistics_mean_end_to_end(self):
        rng = random.Random(20260728)
        samples = [rng.uniform(0, 200_000) for _ in range(5000)]
        rows = average_second_rows(samples, 250)
        buckets = split_list(samples, 250)
        assert [current for _, current in rows] == [mean(b) / 1000 for b in buckets]

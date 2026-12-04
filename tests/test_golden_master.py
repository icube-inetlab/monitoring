"""Golden-master equivalence for the measurement core and the output path.

ADR 0003 freezes the measurement arithmetic and allows output-path
optimizations only when they are *proven* to produce identical output. This test
is that proof: it replays recorded PPK2 buffers through the current code and
compares the result with the recorded expectation
(``tests/data/ppk2_golden.json``).

Two fixtures, because neither covers the other's ground (see
``golden_support``): ``ampere`` is a real bench capture, ``synthetic`` forces the
range-switch and spike-filter branches the bench DUT never reaches.

Two gates, deliberately different in strictness:

* **Frozen core** -- ``get_samples`` / ``digital_channels`` must be *bit*
  identical (the digest is taken over ``repr()`` of every float).
* **Output path** -- ``average_second_rows`` plus the line formatting must
  produce identical *emitted text*. A change there may move the underlying
  float, but never the text a sink writes.
* **Collector** -- the file ``data_collector()`` writes, labels included, when a
  real PPS/PTP capture is replayed through it with each chunk's read time
  (ADR 0015): ``ampere`` with read times derived from its PPS edges, ``pps60``
  (60 s) with the ones it recorded.

A failure here means measurements changed. Do not regenerate the expectation to
make it pass; see ``tests/tools/make_golden.py``.
"""

import hashlib
import json
import math

import pytest

from data_collector.data_collector import PPK2_SAMPLE_RATE_HZ
from golden_support import (
    COLLECTOR_FIXTURES,
    FIXTURES,
    GOLDEN_PATH,
    GOLDEN_RATES,
    collector_digest,
    compute_digests,
    decode_fixture,
    emitted_lines,
    measurement_ranges,
    read_fixture,
    read_times_of,
)

FIXTURE_NAMES = sorted(FIXTURES)


@pytest.fixture(scope="module")
def expectations():
    if not GOLDEN_PATH.exists():
        pytest.skip(f"missing expectation {GOLDEN_PATH}; generate it with "
                    f"tests/tools/make_golden.py")
    return json.loads(GOLDEN_PATH.read_text())


@pytest.fixture(scope="module")
def replayed():
    """Read and decode every available fixture once; the decode dominates runtime."""
    result = {}
    for name, path in FIXTURES.items():
        if path.exists():
            header, chunks = read_fixture(path)
            result[name] = (header, chunks, decode_fixture(header, chunks))
    return result


def replay_of(replayed, name):
    if name not in replayed:
        pytest.skip(f"missing fixture {FIXTURES[name].name}; see tests/tools/")
    return replayed[name]


def expectation_of(expectations, name):
    if name not in expectations["fixtures"]:
        pytest.fail(f"no recorded expectation for fixture {name!r}")
    return expectations["fixtures"][name]


@pytest.mark.parametrize("name", FIXTURE_NAMES)
class TestFixtureIntegrity:
    def test_covers_at_least_one_whole_second(self, replayed, name):
        _, _, (samples, _, _) = replay_of(replayed, name)
        # The averaging gate replays whole seconds; a shorter fixture would
        # silently test nothing at all.
        assert len(samples) >= PPK2_SAMPLE_RATE_HZ

    def test_digital_channels_carry_pps_and_timestamp(self, replayed, name):
        _, _, (_, channel_0, channel_1) = replay_of(replayed, name)
        # A fixture with a flat D0/D1 would decode fine but prove nothing about
        # the signal shape the collector actually sees.
        assert set(channel_0) == {0, 1}, "no PPS transitions in the fixture"
        assert set(channel_1) == {0, 1}, "no serialized timestamp in the fixture"

    def test_samples_are_finite(self, replayed, name):
        _, _, (samples, _, _) = replay_of(replayed, name)
        assert all(math.isfinite(value) for value in samples)


class TestBranchCoverage:
    """Each fixture must keep covering what it was recorded for."""

    def test_synthetic_fixture_exercises_every_measurement_range(self, replayed):
        _, chunks, _ = replay_of(replayed, "synthetic")
        ranges = measurement_ranges(chunks)
        assert set(ranges) == {0, 1, 2, 3, 4}, (
            "the synthetic fixture no longer covers all five measurement ranges, "
            "so the range-switch branches of get_adc_result are unpinned"
        )
        transitions = sum(1 for a, b in zip(ranges, ranges[1:]) if a != b)
        assert transitions > 100, (
            "too few range transitions to exercise the spike filter and the "
            "rolling averages"
        )

    def test_real_capture_is_a_calibrated_ampere_meter_recording(self, replayed):
        header, _, (samples, _, _) = replay_of(replayed, "ampere")
        assert header["mode"] == "ampere_meter"
        assert header["modifiers"]["Calibrated"] is not None, (
            "the capture was taken with default modifiers; its currents are wrong"
        )
        # A capture with no DUT reads ~0 throughout and would prove nothing.
        assert max(samples) > 0


@pytest.mark.parametrize("name", FIXTURE_NAMES)
class TestFrozenCore:
    def test_samples_are_bit_identical(self, replayed, expectations, name):
        _, _, (samples, _, _) = replay_of(replayed, name)
        expected = expectation_of(expectations, name)
        assert len(samples) == expected["sample_count"]
        digest = hashlib.sha256(
            "\n".join(repr(value) for value in samples).encode()
        ).hexdigest()
        assert digest == expected["samples_sha256"], (
            "get_samples / get_adc_result output changed: the measurement core "
            "is frozen (ADR 0003)"
        )

    def test_digital_channels_are_identical(self, replayed, expectations, name):
        _, _, (_, channel_0, channel_1) = replay_of(replayed, name)
        expected = expectation_of(expectations, name)
        digest = hashlib.sha256(bytes(channel_0) + b"|" + bytes(channel_1)).hexdigest()
        assert digest == expected["digital_sha256"], (
            "digital_channels output changed: the measurement core is frozen "
            "(ADR 0003)"
        )

    def test_sample_endpoints_match(self, replayed, expectations, name):
        # Redundant with the digest, but a mismatch here is readable.
        _, _, (samples, _, _) = replay_of(replayed, name)
        expected = expectation_of(expectations, name)
        assert [repr(v) for v in samples[:5]] == expected["first_samples"]
        assert [repr(v) for v in samples[-5:]] == expected["last_samples"]


@pytest.mark.parametrize("name", FIXTURE_NAMES)
@pytest.mark.parametrize("rate", GOLDEN_RATES)
class TestOutputPath:
    def test_emitted_lines_are_identical(self, replayed, expectations, name, rate):
        _, _, (samples, _, _) = replay_of(replayed, name)
        expected = expectation_of(expectations, name)
        lines = emitted_lines(samples, rate)

        reference = expected["rows"][str(rate)]
        assert len(lines) == reference["count"]
        digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
        assert digest == reference["sha256"], (
            f"emitted measurement lines changed at {rate} S/s on the {name!r} "
            f"fixture: an output-path optimization must keep the written text "
            f"identical (ADR 0003)"
        )


@pytest.mark.parametrize("name", FIXTURE_NAMES)
class TestSupportHelpersAgree:
    def test_compute_digests_matches_the_recorded_expectation(self, replayed, expectations, name):
        # Guards the helper the regeneration tool uses against drifting away
        # from what this test actually asserts.
        header, chunks, _ = replay_of(replayed, name)
        expected = expectation_of(expectations, name)
        computed = compute_digests(header, chunks)
        for key in ("sample_count", "samples_sha256", "digital_sha256"):
            assert computed[key] == expected[key]
        assert computed["rows"] == expected["rows"]


@pytest.fixture(scope="module")
def captures():
    """Read every available collector capture once, with its read times."""
    result = {}
    for name, path in COLLECTOR_FIXTURES.items():
        if path.exists():
            header, chunks = read_fixture(path)
            result[name] = (header, chunks, read_times_of(header, chunks))
    return result


def capture_of(captures, name):
    if name not in captures:
        pytest.skip(f"missing fixture {COLLECTOR_FIXTURES[name].name}; see tests/tools/")
    return captures[name]


@pytest.mark.parametrize("name", sorted(COLLECTOR_FIXTURES))
class TestCollector:
    def test_every_chunk_has_a_read_time(self, captures, name):
        _, chunks, read_times = capture_of(captures, name)
        assert len(read_times) == len(chunks)
        # A reader takes its times in order; a replay out of order would judge
        # frames against clocks no run could see.
        assert read_times == sorted(read_times)

    @pytest.mark.parametrize("rate", GOLDEN_RATES)
    def test_written_file_is_identical(self, captures, expectations, name, rate):
        header, chunks, read_times = capture_of(captures, name)
        if name not in expectations.get("collector", {}):
            pytest.fail(f"no recorded collector expectation for {name!r}")
        expected = expectations["collector"][name]["rates"][str(rate)]
        # A capture that anchors no second writes nothing and would pin nothing.
        assert expected["count"] > 0
        assert collector_digest(header, chunks, read_times, rate) == expected, (
            f"data_collector() wrote another file at {rate} S/s for {name!r}: a "
            f"normal run's rows and labels must stay byte-identical (ADR 0015)"
        )

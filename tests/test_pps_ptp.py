"""PPS/PTP integration tests (Raspberry Pi 4 / CM4 bench tier).

These are marked ``rpi4`` and only run with ``--run-rpi4`` on the bench (PPK2 +
PPS on D0 + serialized Unix time on D1, PTP-synchronized). They check the
prerequisites and run real PPS/PTP acquisitions end to end, at full and reduced
sampling rates and over a longer soak.

Note: at the full sampling rate the collector processes well below real time
(the per-second averaging and ~100k row writes dominate), so long acquisitions
are run at a reduced rate; the full rate is exercised on a short acquisition.
"""

import os
import signal
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# Below this requested rate the collector outputs exactly samples_per_sec rows
# per second; at the full rate it outputs one row per captured sample (~100 kS/s).
FULL_RATE = 100_000


@pytest.mark.rpi4
class TestPpsPtpPrerequisites:
    def test_ptp_clock_present(self):
        assert Path("/dev/ptp0").exists(), "PTP hardware clock /dev/ptp0 not found"

    def test_gpiozero_importable(self):
        import gpiozero  # noqa: F401


def _run_acquisition(tmp_path, duration, samples_per_sec):
    """Run a PPS/PTP acquisition through monitor.py and return (timestamps, now)."""
    csv_path = tmp_path / "acquisition.csv"
    # Generous timeout: at full rate the drain runs ~5x the capture duration.
    timeout_s = duration * 6 + 60
    rc, stderr = None, ""

    # The PPK2 re-enumerates over USB after a previous run's reset, so the port
    # can be briefly locked between back-to-back acquisitions; retry on failure.
    for _ in range(4):
        # monitor.py writes its PID file in the working directory; clear stale ones.
        (REPO_ROOT / "process.pid").unlink(missing_ok=True)
        # start_new_session so a timeout can kill the whole process group
        # (monitor.py + its multiprocessing children) instead of orphaning them.
        proc = subprocess.Popen(
            [sys.executable, "monitor.py",
             "-m", "source_meter", "-v", "3300",
             "-s", str(samples_per_sec), "-t", str(duration), "-f", str(csv_path)],
            cwd=REPO_ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, start_new_session=True,
        )
        try:
            _, stderr = proc.communicate(timeout=timeout_s)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            proc.communicate()
            rc, stderr = -1, "timed out"
        now = time.time()  # captured right after the acquisition for the epoch check
        if rc == 0:
            break
        time.sleep(4)  # wait for the device to re-enumerate, then retry

    assert rc == 0, f"monitor.py failed (rc={rc}):\n{stderr}"
    assert csv_path.exists(), "no output CSV produced"

    timestamps = []
    stamps = []
    for line in csv_path.read_text().splitlines():
        ts_str = line.split(";", 1)[0].strip()
        if ts_str:
            timestamps.append(float(ts_str))
            second, micros = ts_str.split(".")
            stamps.append((int(second), int(micros)))
    return timestamps, stamps, now


def _assert_timestamp_integrity(timestamps, stamps, now, duration, samples_per_sec,
                                min_seconds):
    """Assert the PPS-aligned, auto-corrected timestamps are real and well-formed."""
    assert timestamps, "no timestamps produced"

    # Real, current Unix epochs: close to the local clock. Catches both the 1970
    # system-time fallback and a corrupt decode anchored far from the real time.
    assert all(now - (duration + 90) < t <= now + 5 for t in timestamps), (
        f"timestamps are not close to the current time ({now:.0f}); "
        f"sample: {timestamps[0]} .. {timestamps[-1]}"
    )

    # PPS-aligned, auto-corrected timestamps must be strictly increasing.
    assert timestamps == sorted(timestamps), "timestamps are not monotonically increasing"
    assert len(set(timestamps)) == len(timestamps), "duplicate timestamps found"

    # Integer-second parts form a contiguous run (one PPS second after another).
    seconds = sorted({int(t) for t in timestamps})
    assert len(seconds) >= min_seconds, f"expected >= {min_seconds} whole seconds, got {len(seconds)}"
    assert seconds == list(range(seconds[0], seconds[-1] + 1)), f"non-contiguous seconds: {seconds}"

    # The number of output rows per second must match the requested rate.
    rows_per_second = Counter(int(t) for t in timestamps)
    median_rps = sorted(rows_per_second.values())[len(rows_per_second) // 2]
    if samples_per_sec >= FULL_RATE:
        # ADR 0026: a row per sample, none merged; the collector writes periods
        # of up to 100 500 samples (ADR 0015 amendment 4), so a second may hold
        # more than 100 000 rows.
        assert 99_500 <= median_rps <= 100_500, f"full-rate rows/sec out of range: {median_rps}"

        # ADR 0026: each written period opens on its PPS edge at .000000 and,
        # whatever its N (99 500 to 100 500), its last sample rounds to
        # .999990: no gap before the next edge and no row at or past it. A
        # second holding two periods after a resync opens and closes the same way.
        first_last = {}
        for second, offset_us in stamps:
            first_last.setdefault(second, [offset_us, offset_us])[1] = offset_us
        for second, (first, last) in first_last.items():
            assert (first, last) == (0, 999_990), (
                f"second {second} spans .{first:06d} to .{last:06d}, not .000000 to .999990"
            )
    else:
        assert median_rps == samples_per_sec, f"reduced rows/sec={median_rps}, expected {samples_per_sec}"

        # Reduced-rate PPS rows follow the within-second grid. ADR 0026: the
        # PPS edges bound the second and row i of a second sits at its bucket's
        # first sample, 0 to 10 us before i * 10**6 / R for any period the
        # collector writes (100 000 +- 500 samples). Since ADR 0008 the
        # --no-pps-ptp fallback also honours -s, but it anchors on an arbitrary
        # system time, so this alignment is what proves PPS mode actually ran.
        # The offsets are read from the written text, exactly.
        rows_of = {}
        for second, offset_us in stamps:
            rows_of.setdefault(second, []).append(offset_us)
        for second, offsets in rows_of.items():
            assert offsets[0] == 0, f"second {second} does not open on its PPS edge"
            for i, offset_us in enumerate(offsets):
                grid_us = i * 1_000_000 // samples_per_sec
                assert grid_us - 10 <= offset_us <= grid_us, (
                    f"{second}.{offset_us:06d}: row {i} not within 10 us before "
                    f"the {grid_us} us PPS grid point"
                )


@pytest.mark.rpi4
@pytest.mark.parametrize(
    "duration, samples_per_sec, min_seconds",
    [
        (5, 100_000, 2),   # full sampling rate, short (drains ~5x its duration)
        (10, 1_000, 6),    # reduced sampling rate, moderate
        (30, 100, 25),     # reduced sampling rate, longer soak (stability over time)
    ],
    ids=["full_rate_5s", "reduced_1000sps_10s", "reduced_100sps_30s_soak"],
)
def test_pps_ptp_end_to_end(tmp_path, duration, samples_per_sec, min_seconds):
    """End-to-end PPS/PTP acquisition: real epoch timestamps, strictly increasing,
    contiguous seconds, and an output rate matching ``-s`` -- at full and reduced
    sampling and over a longer soak."""
    timestamps, stamps, now = _run_acquisition(tmp_path, duration, samples_per_sec)
    _assert_timestamp_integrity(timestamps, stamps, now, duration, samples_per_sec, min_seconds)

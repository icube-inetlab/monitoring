"""Capture real PPK2 serial reads into the golden-master fixture (bench tool).

Run this **on the hardware bench**, not in CI. It reproduces the acquisition
setup of ``monitor.py`` (calibration read, PPS/PTP timestamp serialization) but
stores the *raw* serial reads instead of decoding them, so the fixture is an
exact recording of what the reader process feeds the collector.

The chunk boundaries are recorded because ``PPK2_API.get_samples`` carries a
partial 4-byte sample across calls; a replay with different boundaries would not
reproduce the captured decode.

With ``--read-times`` the system time taken just before each read is recorded
too (header key ``read_times``, one per chunk), as the reader pairs it with each
read: the collector-level golden master replays the chunks with those times
(ADR 0015).

Safety: the PPK2 is used in **ampere-meter mode only**. This bench's DUT is
externally powered, so source mode could damage it; there is no option to
change the mode.

Usage (on the bench, from the repository root)::

    uv run python tests/tools/capture_raw_fixture.py --seconds 4
    uv run python tests/tools/capture_raw_fixture.py --seconds 60 --read-times \
        --out tests/data/ppk2_raw_pps60.raw.gz

Then regenerate the expectation with ``tests/tools/make_golden.py``.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from multiprocessing import Process
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from drivers.ppk2_adapter import configure_serial_line, detect_ppk2, read_calibration  # noqa: E402
from golden_support import FIXTURES, write_fixture  # noqa: E402
from ppk2 import PPK2_API  # noqa: E402
from unix_time.unix_time import unix_time  # noqa: E402

logger = logging.getLogger("capture")

# Voltage the bench acquisitions use; recorded in the fixture because
# get_adc_result reads current_vdd.
CAPTURE_VOLTAGE_MV = 3300
# Extra lead-in discarded before recording: the PPS/PTP path needs a couple of
# seconds to produce its first timestamp frame, and the very first reads can
# carry samples left over from the previous session.
LEAD_IN_S = 2.0

# The real capture is the "ampere" fixture; the synthetic one is generated, not
# recorded (see tests/tools/make_synthetic_fixture.py).
DEFAULT_FIXTURE_PATH = FIXTURES["ampere"]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=float, default=4.0,
                        help="seconds of raw data to record (default: 4)")
    parser.add_argument("--out", type=Path, default=DEFAULT_FIXTURE_PATH,
                        help=f"fixture path (default: {DEFAULT_FIXTURE_PATH})")
    parser.add_argument("--read-times", action="store_true",
                        help="also record the system time taken before each read")
    return parser.parse_args(argv)


def capture(seconds: float, out: Path, read_times: bool = False) -> None:
    ppk2s = detect_ppk2()
    if len(ppk2s) != 1:
        raise SystemExit(f"Expected exactly one PPK2, found {len(ppk2s)}; refusing to capture.")
    port, serial_number = ppk2s[0]
    device = PPK2_API(port, timeout=1, write_timeout=1, exclusive=True)
    configure_serial_line(port)
    # Same retrying read as monitor.py, for the same reason: a failed read would
    # silently leave the default modifiers in place, which would bake wrong
    # currents into the fixture for good.
    if not read_calibration(device):
        raise SystemExit("Failed to read PPK2 calibration metadata; refusing to capture.")

    device.set_source_voltage(CAPTURE_VOLTAGE_MV)
    device.use_ampere_meter()  # bench rule: ampere meter only, never source mode
    device.toggle_DUT_power("ON")
    time.sleep(0.1)

    unix_time_process = Process(target=unix_time)
    unix_time_process.start()
    logger.info("UNIX time process started with PID %s", unix_time_process.pid)

    chunks: list[bytes] = []
    times: list[float] = []
    try:
        device.start_measuring()
        if device.ser.in_waiting:
            device.ser.reset_input_buffer()

        deadline = time.perf_counter() + LEAD_IN_S
        while time.perf_counter() < deadline:
            device.get_data()

        logger.info("recording %.1f s ...", seconds)
        deadline = time.perf_counter() + seconds
        while time.perf_counter() < deadline:
            # Taken just before the read, as the reader does (reader/reader.py).
            read_time = time.time()
            chunk = device.get_data()
            if chunk:
                chunks.append(chunk)
                times.append(read_time)
    finally:
        unix_time_process.terminate()
        unix_time_process.join()
        device.toggle_DUT_power("OFF")
        device.stop_measuring()

    header = {
        "description": "Real PPK2 serial reads, ampere-meter mode, PPS/PTP active.",
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "device_serial": serial_number,
        "mode": "ampere_meter",
        "current_vdd": device.current_vdd,
        "adc_mult": device.adc_mult,
        "modifiers": device.modifiers,
        "spike_filter_alpha": device.spike_filter_alpha,
        "spike_filter_alpha5": device.spike_filter_alpha5,
        "spike_filter_samples": device.spike_filter_samples,
    }
    if read_times:
        header["read_times"] = times
    write_fixture(out, header, chunks)
    total = sum(len(c) for c in chunks)
    logger.info("wrote %s: %d chunks, %d bytes raw (~%d samples), %d bytes gzipped",
                out, len(chunks), total, total // 4, out.stat().st_size)


def main() -> None:
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = parse_args()
    capture(args.seconds, args.out, args.read_times)


if __name__ == "__main__":
    main()

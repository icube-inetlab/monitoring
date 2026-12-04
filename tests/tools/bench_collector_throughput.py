"""Measure the PPS/PTP collector's per-stage cost, in CPU time per second of data.

Answers the one question that matters for streaming latency: does the collector
keep up with the PPK2? A total above 1000 ms per second of acquired data means
it does not, the multiprocessing queue grows, the payload timeline falls behind
wall clock, and ``stop`` has to drain the backlog before it can reply.

Replays the real bench capture from the golden-master fixtures, so the numbers
are comparable across changes and across machines. Run it on the target board --
the absolute figures are meaningless on a development laptop.

Usage (from the repository root)::

    uv run python tests/tools/bench_collector_throughput.py
    uv run python tests/tools/bench_collector_throughput.py --rates 1000 10000
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from data_collector.data_collector import PPK2_SAMPLE_RATE_HZ, average_second_rows  # noqa: E402
from data_collector.decoders import PpsDetector, UnixTimeDecoder  # noqa: E402
from golden_support import FIXTURES, device_from_header, read_fixture  # noqa: E402

BAUDRATE = 110
GOLDEN_EPOCH = 1_700_000_000


def measure(header: dict, chunks: list[bytes], rate: int) -> dict[str, float]:
    """Time each collector stage over the whole fixture.

    The stages are the ones ``data_collector`` runs per queue chunk, plus the
    per-second averaging and formatting it runs at each PPS edge.
    """
    device = device_from_header(header)
    pps_detector = PpsDetector()
    unix_time_decoder = UnixTimeDecoder(bit_size=round(PPK2_SAMPLE_RATE_HZ / BAUDRATE))

    timings = {"get_samples": 0.0, "digital_channels": 0.0, "pps_detector": 0.0,
               "unix_time_decoder": 0.0, "accumulate": 0.0}
    samples_total: list[float] = []

    for chunk in chunks:
        t = time.perf_counter()
        chunk_samples, raw_digital = device.get_samples(chunk)
        timings["get_samples"] += time.perf_counter() - t

        t = time.perf_counter()
        channel_0, channel_1 = device.digital_channels(raw_digital)
        timings["digital_channels"] += time.perf_counter() - t

        t = time.perf_counter()
        pps_detector.process(channel_0)
        timings["pps_detector"] += time.perf_counter() - t

        t = time.perf_counter()
        unix_time_decoder.process(channel_1)
        timings["unix_time_decoder"] += time.perf_counter() - t

        t = time.perf_counter()
        samples_total += chunk_samples
        timings["accumulate"] += time.perf_counter() - t

    timings["average_second_rows"] = 0.0
    timings["format_and_encode"] = 0.0
    payload_bytes = 0
    seconds = 0
    for start in range(0, len(samples_total) - PPK2_SAMPLE_RATE_HZ + 1, PPK2_SAMPLE_RATE_HZ):
        one_second = samples_total[start:start + PPK2_SAMPLE_RATE_HZ]
        t = time.perf_counter()
        rows = average_second_rows(one_second, rate)
        timings["average_second_rows"] += time.perf_counter() - t

        t = time.perf_counter()
        payload = "".join(
            f"{GOLDEN_EPOCH}.{offset_us:06d} ; {current_mA:.4f}\n"
            for offset_us, current_mA in rows
        ).encode()
        timings["format_and_encode"] += time.perf_counter() - t
        payload_bytes += len(payload)
        seconds += 1

    if not seconds:
        raise SystemExit("fixture is shorter than one second; cannot benchmark")

    # Normalize everything to "per one second of acquired data".
    data_seconds = len(samples_total) / PPK2_SAMPLE_RATE_HZ
    per_second = {stage: value / data_seconds for stage, value in timings.items()}
    per_second["_payload_bytes"] = payload_bytes / seconds
    return per_second


def report(rate: int, per_second: dict[str, float]) -> None:
    payload = per_second.pop("_payload_bytes")
    total = sum(per_second.values())
    frozen = per_second["get_samples"] + per_second["digital_channels"]

    print(f"\n--- output rate {rate} S/s   ({payload:,.0f} bytes/s of payload) ---")
    labels = {
        "get_samples": "get_samples      (frozen core)",
        "digital_channels": "digital_channels (frozen core)",
        "pps_detector": "PpsDetector.process",
        "unix_time_decoder": "UnixTimeDecoder.process",
        "accumulate": "one_sec_samples +=",
        "average_second_rows": "average_second_rows",
        "format_and_encode": "row formatting + encode",
    }
    for stage, label in labels.items():
        value = per_second[stage]
        print(f"  {label:<32} {value * 1000:8.1f} ms  {value / total * 100:5.1f}%")
    print(f"  {'TOTAL CPU per 1 s of data':<32} {total * 1000:8.1f} ms"
          f"   -> {1 / total:.2f}x real time")
    print(f"  frozen core {frozen * 1000:.0f} ms ({frozen / total * 100:.0f}%)"
          f" | changeable {(total - frozen) * 1000:.0f} ms"
          f" ({(total - frozen) / total * 100:.0f}%)"
          f" | ceiling if changeable code were free: {1 / frozen:.2f}x")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rates", type=int, nargs="+", default=[1000, 10000, 100000],
                        help="output rates to benchmark (default: 1000 10000 100000)")
    parser.add_argument("--fixture", type=Path, default=FIXTURES["ampere"],
                        help="fixture to replay (default: the real bench capture)")
    args = parser.parse_args()

    if not args.fixture.exists():
        raise SystemExit(f"missing capture {args.fixture}; record one with "
                         f"tests/tools/capture_raw_fixture.py on the bench")

    header, chunks = read_fixture(args.fixture)
    print(f"fixture: {args.fixture.name}  ({len(chunks)} chunks, "
          f"captured {header.get('captured_at')})")
    print(f"python {sys.version.split()[0]}")
    for rate in args.rates:
        report(rate, measure(header, chunks, rate))


if __name__ == "__main__":
    main()

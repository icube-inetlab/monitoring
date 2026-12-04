"""Generate the synthetic golden-master fixture (no hardware needed).

The real bench capture never leaves measurement range 4, because the bench DUT
draws a steady current. That leaves the most delicate part of
``PPK2_API.get_adc_result`` untested by a golden master: the range-switch
branches, the ``after_spike`` window and the two rolling averages are only ever
*used* when the range changes.

This tool builds buffers that force those branches: all five ranges, the full
14-bit ADC span, and a range transition roughly every 300 samples. The values
are not physically meaningful -- the fixture exists for branch coverage of the
frozen arithmetic, not for realism (``ppk2_raw_ampere.raw.gz`` covers realism).

D0 carries a short PPS pulse at each second boundary and D1 a 110-baud
serialized timestamp frame, so the decoders see the same signal shape they do on
the bench.

Deterministic: the same command always produces the same bytes.

Usage (from the repository root)::

    uv run python tests/tools/make_synthetic_fixture.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from golden_support import FIXTURES, write_fixture  # noqa: E402

PPK2_SAMPLE_RATE_HZ = 100_000
# Bytes per serial read, matching PPK2_API.get_data.
CHUNK_BYTES = 1024
# Timestamp serialization: 110 baud, 35-bit frame (32 data + start + parity + stop).
BAUDRATE = 110
FRAME_BITS = 35
# PPS pulse width in samples; PpsDetector rejects anything shorter than a few
# samples and would re-trigger on a pulse spanning several chunks.
PPS_PULSE_SAMPLES = 3
# A range transition every ~300 samples: often enough that the 3-sample
# after_spike window and the "consecutive_range_samples < 2" case both recur.
RANGE_PERIOD_SAMPLES = 300
# Sawtooth step through the 14-bit ADC codes; coprime with 2**14 so every code
# is visited.
ADC_STEP = 137


def build_second(second_index: int) -> bytes:
    """Build one second of raw 32-bit words."""
    bit_size = round(PPK2_SAMPLE_RATE_HZ / BAUDRATE)

    digital_0 = bytearray(PPK2_SAMPLE_RATE_HZ)
    for i in range(PPS_PULSE_SAMPLES):
        digital_0[i] = 1

    digital_1 = bytearray(b"\x01" * PPK2_SAMPLE_RATE_HZ)   # idle high
    timestamp = 1_700_000_000 + second_index
    frame = [0] + [(timestamp >> b) & 1 for b in range(32)]
    frame.append(sum(frame[1:]) % 2)                        # even parity
    frame.append(1)                                         # stop bit
    assert len(frame) == FRAME_BITS
    position = 5_000                                        # after the PPS pulse
    for bit in frame:
        digital_1[position:position + bit_size] = bytes([bit]) * bit_size
        position += bit_size

    words = bytearray()
    current_range = second_index % 5
    for i in range(PPK2_SAMPLE_RATE_HZ):
        if i % RANGE_PERIOD_SAMPLES == 0:
            current_range = (current_range + 1) % 5
        # Sawtooth across the full 14-bit span: every sample differs (so the
        # rolling averages keep moving) while staying compressible enough to
        # keep the committed fixture small. The step is coprime with 2**14, so
        # the ramp visits every ADC code.
        adc = (i * ADC_STEP) % (1 << 14)
        logic = digital_0[i] | (digital_1[i] << 1)
        word = adc | (current_range << 14) | (logic << 24)
        words += word.to_bytes(4, "little")
    return bytes(words)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=int, default=1,
                        help="whole seconds to generate (default: 1)")
    parser.add_argument("--out", type=Path, default=FIXTURES["synthetic"])
    args = parser.parse_args()

    blob = b"".join(build_second(i) for i in range(args.seconds))
    # Split into 1024-byte reads, as the reader process would; the last read is
    # short, which also exercises the get_samples remainder carry-over.
    chunks = [blob[i:i + CHUNK_BYTES] for i in range(0, len(blob), CHUNK_BYTES)]

    header = {
        "description": "Synthetic PPK2 buffers: all 5 measurement ranges, full "
                       "ADC span, frequent range transitions. Branch coverage "
                       "for the frozen arithmetic, not physically meaningful.",
        "generator": "tests/tools/make_synthetic_fixture.py",
        "adc_step": ADC_STEP,
        "seconds": args.seconds,
        "mode": "synthetic",
        # Nominal (uncalibrated) modifiers: the point is the arithmetic, and
        # pinning them here keeps the fixture reproducible without a device.
        "current_vdd": 3300,
        "adc_mult": 1.8 / 163840,
        "modifiers": {
            "Calibrated": True,
            "R": {"0": 1031.64, "1": 101.65, "2": 10.15, "3": 0.94, "4": 0.043},
            "GS": {str(i): 1.0 for i in range(5)},
            "GI": {str(i): 1.0 for i in range(5)},
            "O": {str(i): 0.0 for i in range(5)},
            "S": {str(i): 0.0 for i in range(5)},
            "I": {str(i): 0.0 for i in range(5)},
            "UG": {str(i): 1.0 for i in range(5)},
        },
        "spike_filter_alpha": 0.18,
        "spike_filter_alpha5": 0.06,
        "spike_filter_samples": 3,
    }
    write_fixture(args.out, header, chunks)
    print(f"wrote {args.out}: {len(chunks)} chunks, {len(blob)} bytes raw "
          f"(~{len(blob) // 4} samples), {args.out.stat().st_size} bytes gzipped")


if __name__ == "__main__":
    main()

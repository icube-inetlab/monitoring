"""Shared replay helpers for the golden-master fixtures.

A fixture (``tests/data/*.raw.gz``) holds PPK2 serial reads together with the
calibration state that decodes them. Replaying a fixture through the current
code and hashing the results is what proves an optimization left the
measurements untouched (ADR 0003).

Two fixtures are needed, because neither covers the other's ground:

* ``ampere``    -- a **real** bench capture (ampere-meter mode, PPS/PTP active).
  Realistic sample values and real D0/D1 signals, but the bench DUT draws a
  steady ~130 mA, so the capture never leaves measurement range 4 and never
  triggers a range switch.
* ``synthetic`` -- **generated** buffers that sweep all five measurement ranges,
  the full 14-bit ADC span and frequent range transitions, so the spike filter
  and rolling averages in ``get_adc_result`` are actually exercised. The values
  are not physically meaningful; the point is branch coverage of the frozen
  arithmetic.

Two digests are produced per fixture, because the two gates differ in strictness:

* ``samples`` / ``digital`` -- the **frozen measurement core**
  (:meth:`PPK2_API.get_samples`, :meth:`PPK2_API.digital_channels`), reached as
  the collector reaches it, through the PPK2 adapter's ``decode()`` (ADR 0013).
  Hashed from ``repr()`` of each float, so the comparison is bit-exact.
* ``rows`` -- the **output path** (``average_second_rows`` plus the line
  formatting). Hashed from the emitted line bodies, i.e. exactly the text a sink
  would write. An output-path change may move the underlying float as long as
  the emitted text is unchanged.

A third gate, ``collector``, pins the file ``data_collector()`` writes, labels
included (ADR 0015), when a capture with real PPS edges and Unix-time frames is
replayed through it chunk by chunk, each chunk with its read time:
:data:`COLLECTOR_FIXTURES`. ``ampere`` has no recorded read times; they are
derived from its PPS edges (:func:`derived_read_times`). ``pps60`` is a real 60 s
capture that recorded them (``capture_raw_fixture.py --read-times``); it feeds
this gate only, its size would make the per-sample digests above slow.

The fixture writers (``tests/tools/``) and the test read fixtures through this
module, so they cannot drift apart.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import tempfile
from pathlib import Path

from data_collector.data_collector import (
    MICROAMPS_PER_MILLIAMP,
    PPK2_SAMPLE_RATE_HZ,
    average_second_rows,
    data_collector,
)
from data_collector.decoders import PpsDetector, UnixTimeDecoder
from drivers.ppk2_adapter import Ppk2Device
from ppk2 import PPK2_API
from serialize import rs232_deserialize

DATA_DIR = Path(__file__).resolve().parent / "data"
GOLDEN_PATH = DATA_DIR / "ppk2_golden.json"

FIXTURES = {
    "ampere": DATA_DIR / "ppk2_raw_ampere.raw.gz",
    "synthetic": DATA_DIR / "ppk2_raw_synthetic.raw.gz",
}

# The captures whose D0/D1 carry real PPS edges and Unix-time frames, replayed
# through data_collector() (the synthetic fixture has neither).
COLLECTOR_FIXTURES = {
    "ampere": FIXTURES["ampere"],
    "pps60": DATA_DIR / "ppk2_raw_pps60.raw.gz",
}

# Bits per second of the Unix-time frames on D1, as data_collector() decodes them.
UNIX_TIME_BAUDRATE = 110

# Output rates the golden master pins. 100000 exercises the full-rate path (one
# row per sample), 1000 and 10000 the bucket-averaging path with different
# bucket sizes; 10000 is also the worst case for the averaging cost.
GOLDEN_RATES = (1000, 10000, 100_000)

# A fixed epoch: the golden master pins the formatting and the averaging, not
# the timestamp decode (which test_decoders.py covers).
GOLDEN_EPOCH = 1_700_000_000

# Fixture container version; bump if the on-disk layout changes.
FIXTURE_VERSION = 1


def write_fixture(path: Path, header: dict, chunks: list[bytes]) -> None:
    """Write the capture container: gzip(JSON header + ``\\n`` + raw blob)."""
    header = {**header, "version": FIXTURE_VERSION,
              "chunk_lengths": [len(c) for c in chunks]}
    payload = json.dumps(header, sort_keys=True).encode() + b"\n" + b"".join(chunks)
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wb", compresslevel=9) as f:
        f.write(payload)


def read_fixture(path: Path) -> tuple[dict, list[bytes]]:
    """Read a capture container back into ``(header, chunks)``.

    The chunk boundaries are restored exactly: ``get_samples`` carries a partial
    4-byte sample across calls via ``self.remainder``, so a replay with different
    boundaries would not reproduce the captured decode.
    """
    with gzip.open(path, "rb") as f:
        payload = f.read()
    head, _, blob = payload.partition(b"\n")
    header = json.loads(head)
    chunks = []
    offset = 0
    for length in header["chunk_lengths"]:
        chunks.append(blob[offset:offset + length])
        offset += length
    return header, chunks


def device_from_header(header: dict) -> PPK2_API:
    """Rebuild a decode-only ``PPK2_API`` from the captured calibration state.

    ``__init__`` is bypassed (it opens the serial port); only the attributes the
    decode path reads are restored, from the values in effect during the
    capture. The decode methods themselves are the real, untouched ones.
    """
    device = object.__new__(PPK2_API)
    device.modifiers = header["modifiers"]
    device.current_vdd = header["current_vdd"]
    device.adc_mult = header["adc_mult"]
    device.MEAS_ADC = device._generate_mask(14, 0)
    device.MEAS_RANGE = device._generate_mask(3, 14)
    device.MEAS_LOGIC = device._generate_mask(8, 24)
    device.rolling_avg = None
    device.rolling_avg4 = None
    device.prev_range = None
    device.consecutive_range_samples = 0
    device.spike_filter_alpha = header["spike_filter_alpha"]
    device.spike_filter_alpha5 = header["spike_filter_alpha5"]
    device.spike_filter_samples = header["spike_filter_samples"]
    device.after_spike = 0
    device.remainder = {"sequence": b"", "len": 0}
    return device


def decode_chunks(header: dict, chunks: list[bytes]) -> list[tuple[list[float], list[int], list[int]]]:
    """Replay every captured chunk through the frozen decode path, chunk by chunk.

    The decode-only ``PPK2_API`` is wrapped in the adapter's device, so the chunks
    take the collector's route (``Ppk2Device.decode``) into the frozen core.

    Returns one ``(samples, digital_channel_0, digital_channel_1)`` per chunk, in
    acquisition order.
    """
    device = Ppk2Device(device_from_header(header))
    return [device.decode(chunk) for chunk in chunks]


def decode_fixture(header: dict, chunks: list[bytes]) -> tuple[list[float], list[int], list[int]]:
    """The concatenated ``(samples, digital_channel_0, digital_channel_1)`` of
    :func:`decode_chunks`, for the whole fixture."""
    samples: list[float] = []
    channel_0: list[int] = []
    channel_1: list[int] = []
    for chunk_samples, chunk_0, chunk_1 in decode_chunks(header, chunks):
        samples += chunk_samples
        channel_0 += chunk_0
        channel_1 += chunk_1
    return samples, channel_0, channel_1


def derived_read_times(decoded: list[tuple[list[float], list[int], list[int]]]) -> list[float]:
    """Read times for a capture that did not record them, from its own signals.

    The first frame that decodes after a PPS edge names the second that edge
    opened; each sample is 10 us; a read returns once its chunk's last sample is
    in, so each chunk is given the time of its end. A real reader takes its time
    just before the read, within milliseconds of that (the ``pps60`` capture
    measures it).
    """
    pps = PpsDetector()
    frames = UnixTimeDecoder(bit_size=round(PPK2_SAMPLE_RATE_HZ / UNIX_TIME_BAUDRATE))
    position = 0
    edge = None
    anchor = None
    ends = []
    for samples, channel_0, channel_1 in decoded:
        found, index = pps.process(channel_0)
        if found:
            edge = position + index
        done, bits = frames.process(channel_1)
        if done and anchor is None and edge is not None:
            try:
                value = rs232_deserialize("".join(str(bit) for bit in bits),
                                          data_bits=32, parity="even", stop_bits=1)
            except ValueError:
                pass
            else:
                anchor = (edge, value)
        position += len(samples)
        ends.append(position)
    if anchor is None:
        raise ValueError("no Unix-time frame decodes after a PPS edge")
    edge, value = anchor
    return [value + (end - edge) / PPK2_SAMPLE_RATE_HZ for end in ends]


def read_times_of(header: dict, chunks: list[bytes]) -> list[float]:
    """Each chunk's read time: recorded by the capture, else derived."""
    if "read_times" in header:
        return header["read_times"]
    return derived_read_times(decode_chunks(header, chunks))


class _ReplayQueue:
    """The reader's queue, replayed: each chunk with its read time, then the None sentinel."""

    def __init__(self, chunks: list[bytes], read_times: list[float]):
        self.chunks = chunks
        self.read_times = read_times
        self.next = 0

    def get(self):
        if self.next == len(self.chunks):
            return None
        index = self.next
        self.next += 1
        return self.chunks[index], self.read_times[index]

    def qsize(self) -> int:
        return len(self.chunks) - self.next


def collector_digest(header: dict, chunks: list[bytes], read_times: list[float], rate: int) -> dict:
    """Line count and sha256 of the file data_collector() writes at ``rate`` rows/s.

    The chunks reach it as the reader queues them, each with its read time,
    through the PPK2 device's decode() into the frozen core.
    """
    device = Ppk2Device(device_from_header(header))
    digest = hashlib.sha256()
    count = 0
    with tempfile.TemporaryDirectory() as directory:
        out = Path(directory) / "rows.csv"
        data_collector(str(out), rate, device, _ReplayQueue(chunks, read_times))
        with out.open("rb") as rows:
            while block := rows.read(1 << 20):
                digest.update(block)
                count += block.count(b"\n")
    return {"count": count, "sha256": digest.hexdigest()}


def compute_collector_digests(header: dict, chunks: list[bytes]) -> dict:
    """The ``collector`` expectation of one capture, at each of :data:`GOLDEN_RATES`."""
    read_times = read_times_of(header, chunks)
    return {str(rate): collector_digest(header, chunks, read_times, rate) for rate in GOLDEN_RATES}


def format_rows(epoch: int, rows) -> list[str]:
    """Format averaged rows exactly as the collector does (line body, no terminator)."""
    return [f"{epoch}.{offset_us:06d} ; {current_mA:.4f}" for offset_us, current_mA in rows]


def emitted_lines(samples: list[float], rate: int) -> list[str]:
    """Emit the measurement lines for a fixture, one whole second at a time.

    Feeding whole seconds is what the collector does, so the bucket sizes are
    the real ones and the full-rate single-element fast path is genuinely
    exercised.
    """
    lines: list[str] = []
    for start in range(0, len(samples) - PPK2_SAMPLE_RATE_HZ + 1, PPK2_SAMPLE_RATE_HZ):
        one_second = samples[start:start + PPK2_SAMPLE_RATE_HZ]
        lines += format_rows(GOLDEN_EPOCH, average_second_rows(one_second, rate))
    return lines


def compute_digests(header: dict, chunks: list[bytes]) -> dict:
    """Build the golden expectation for one fixture.

    ``samples``/``digital`` pin the frozen core; ``rows`` pins the emitted text
    of the output path at each of :data:`GOLDEN_RATES`.
    """
    samples, channel_0, channel_1 = decode_fixture(header, chunks)

    rows_hashes = {}
    for rate in GOLDEN_RATES:
        lines = emitted_lines(samples, rate)
        rows_hashes[str(rate)] = {
            "count": len(lines),
            "sha256": hashlib.sha256("\n".join(lines).encode()).hexdigest(),
        }

    return {
        "sample_count": len(samples),
        "samples_sha256": hashlib.sha256(
            "\n".join(repr(value) for value in samples).encode()
        ).hexdigest(),
        "digital_sha256": hashlib.sha256(
            bytes(channel_0) + b"|" + bytes(channel_1)
        ).hexdigest(),
        # Kept readable so a mismatch can be eyeballed without a replay.
        "first_samples": [repr(v) for v in samples[:5]],
        "last_samples": [repr(v) for v in samples[-5:]],
        "milliamp_divisor": MICROAMPS_PER_MILLIAMP,
        "rows": rows_hashes,
    }


def measurement_ranges(chunks: list[bytes]) -> list[int]:
    """Extract the per-sample measurement range recorded in a fixture.

    Used by the tests to assert that the synthetic fixture really does cover the
    range-switching branches of ``get_adc_result`` (the real bench capture does
    not: its DUT draws a steady current and never leaves range 4).
    """
    blob = b"".join(chunks)
    return [
        min((int.from_bytes(blob[i:i + 4], "little") & 0x1C000) >> 14, 4)
        for i in range(0, len(blob) - 3, 4)
    ]

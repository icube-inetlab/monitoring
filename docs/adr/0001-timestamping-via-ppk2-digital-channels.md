# ADR 0001 -- Timestamping via the PPK2 digital channels

Status: Accepted

## Context

The goal is to timestamp current samples with microsecond accuracy. The PPK2
streams current samples and the state of its digital input channels through the
**same acquisition clock**. Stamping samples from the host clock after the fact
would be subject to USB transfer jitter and buffering, losing the alignment
between a timestamp and the sample it refers to.

The host (a Raspberry Pi compute module) is disciplined to a PTP Grand Master, so
its system clock is accurate, but that accuracy still has to be transferred *into
the sample stream*.

## Decision

Use two PPK2 digital channels as an in-band time reference:

- **D0** carries a **PPS** (Pulse Per Second) signal: one rising edge per second
  marks the exact second boundary *inside* the sample stream.
- **D1** carries the **serialized Unix time**: a separate process
  (`unix_time/unix_time.py`) emits `int(time.time())` once per whole second as an
  RS232 frame (32 data bits, even parity, 1 stop bit) bit-banged on GPIO17 at 110
  baud, wired to D1.

`data_collector` detects the PPS edge (`PpsDetector`) to delimit each second and
decodes the Unix time (`UnixTimeDecoder`) to label it, then averages the second's
samples into evenly spaced rows whose microsecond offsets are derived from the
sample index within the second.

## Consequences

- The timestamp and the samples it labels share the acquisition clock, so the
  alignment is independent of USB/host jitter -- this is what makes microsecond
  offsets meaningful.
- The system depends on external wiring (PPS → D0, GPIO17 → D1) and on the host
  clock being PTP-disciplined; without that infrastructure, use `--no-pps-ptp`
  (system-time stamps, full rate, no averaging; since
  [ADR 0008](0008-selectable-rate-no-pps-ptp.md), `-s` selects its rate by
  averaging consecutive samples).
- Decoding the serialized time is non-trivial: it is an RS232 bitstream spread
  across PPK2 sample chunks, handled by the stateful `UnixTimeDecoder`. This is a
  sensitive, well-tested area (see ADR 0003/0005).
- The 110-baud rate (≈909 digital samples per bit at the 100 kHz full rate) is a
  deliberate trade-off: slow enough to be decoded reliably from the digital
  channel within one second.

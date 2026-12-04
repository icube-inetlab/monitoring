# ADR 0024 -- MCP39F511N: the accumulation interval as a parameter

Status: Accepted (2026-11-18), amended by addenda A1 (2026-11-18: N picked by
`-s`) and A2 (2026-11-19: monitoring's run start); implemented in the driver
(mcp39f `f07afb7` to `15c7821`) and in monitoring; bench-validated on
2026-11-19 and 2026-11-20 (the driver's M14 to M16, V5; the mains cut M15 with
a finding on the chip's first results after its restart). The node on
an x86_64 dev PC (Ubuntu 24.04) was updated on 2026-11-19

Decided by the maintainer on 2026-11-18, before and at the checkpoint of a bench
characterization (P1). Reverses the MCP39F driver's read-only policy (the
driver's `docs/protocol.md`, "Read-only policy") for one register.

## 1. Context

The MCP39F511N computes every output over 2^N line cycles, N being its
accumulation interval parameter (register 0x00A8, u16, read/write; datasheet
DS20005473B, section 5.2). The factory value, kept in flash, is 4: one result
every 16 cycles, 320 ms at 50 Hz, about 3.1 results per second per series. The
datasheet's accuracy figures assume 16 cycles (table 1-1, note 1) and give no
upper bound for N.

The driver is read-only on the device and refuses any N but 4
(`mcp39f/probe.py`). The maintainer asked for N as a parameter, defaulting to
one result per line cycle (N=0, about 50 results per second at 50 Hz), N=4 kept
as validated and N=1..3 included. 100 results per second cannot be had: N=0 is
the shortest interval, one line cycle.

Today's timing rules fail below N=4. The silence threshold, a result period
minus two 20 ms polls, is 0 at N=1 and negative at N=0, where every poll would
start a new segment; the 20 ms poll equals the N=0 period. A write's reply, a
lone ACK, is not a reply the driver knows.

P1 measured N=0..4 on the x86_64 dev PC (ADM00706 board, two monitors as
loads, the Adecwatts MV2 as the simultaneous reference). The test sent the
ID probe, the driver's reads and the five writes below. Section 4 summarizes
the measurements.

## 2. Decision

### Configuration

Each `[[device]]` of the driver's TOML takes `accumulation_n`, an optional
integer from 0 to 4, default 0, read at every run start. Any other value
(another integer, a boolean, a float, a string) is refused with its location
before the port opens: 0 to 4 are the values P1 validated. No monitoring,
service or GUI option sets it.

### Write policy

The allowlist gains exactly five frames, the writes of N = n for n = 0..4:
`A5 0A 41 00 A8 4D 02 0n 00 cs`, cs = 0xE7 + n (set the pointer to 0x00A8,
write two bytes LSB first). The expected reply is a lone ACK, `06`. Every other
write stays refused before any byte leaves: other registers, save to flash
(0x53, which copies every read/write register, calibration included), the
EEPROM and the calibration commands. None of the five holds `A5` after its
first byte, so the rule that the header only starts a frame still holds.

The value is volatile: it is never saved to flash, and a restart of the chip (a
mains cut) reloads N=4.

### Run start

`read`, `capture` and monitoring's `open` probe the chip as today (ID probe,
configuration read), then compare its N with the configured one. When they
differ, the driver sends the one write, requires the lone ACK, and reads the
configuration again, which must show the configured N. Anything else and the
run does not start (`device_init_failed`, the message naming the reply). A run
configured with N=4 on a chip left at another N writes 4.

### Transition

Each write gives exactly one invalid result (P1, six writes): the interval in
progress when the chip takes the write keeps its old length but is scaled with
the new N. Voltage and current are off by the square root of 2^(old - new),
the powers by 2^(old - new), and the line frequency is wrong too (910 V and 16
times the power after 4 to 0; 0.71 times the voltage and half the power after
each step up). That result comes at most one period of the old N after the ACK, and the
results after it are valid at the new period.

After a write the poller therefore takes no baseline before one period of the
old N (the N read before the write) plus two polls of the new grid have passed
since the ACK: about 340 ms from N=4 to N=0. The invalid result is then at most
the baseline, never emitted.

### Chip restart during a run

At each restoration after a silence, the poller reads N again; when it differs
from the configured one, it writes it (then the transition rule) and an event
names the N found and the N set. Before each `UNCHANGED` reading it also reads
N: a different N is a restart the silence rule missed, handled the same way,
in a new segment.

After a run, N is left as set; the next mains cut restores 4. `check` stays
read-only: it prints the chip's N and the configured one, and no longer
refuses an N other than 4.

### Timing per N

| N | Result period (50 Hz) | Poll grid | A result may have been lost | `UNCHANGED` deadline | `-s` |
|---|---|---|---|---|---|
| 0 | 20 ms | 10 ms | when the corrected span of two consecutive valid reads of frame A exceeds one period | last change + k periods + 2 polls | 1..50 |
| 1 | 40 ms | 20 ms | same | same | 1..25 |
| 2 | 80 ms | 20 ms | same | same | 1..12 |
| 3 | 160 ms | 20 ms | same | same | 1..6 |
| 4 | 320 ms | 20 ms | as today: polls failed, or two valid polls apart, for the period minus 2 polls | as today | 1..3 |

- The corrected span of reads i and j is `t_done(j) - t_send(i) - 3.73 ms`:
  the chip read its registers after read i's 8-byte request had left and before
  read j's 35-byte reply started, 0.69 and 3.04 ms at 115200 baud. A result can
  only be lost when two updates fall between two such reads. Failed polls count
  the same way from the last valid read: at N=0 one failed read (100 ms reply
  timeout) already spans several periods, turns the poll silent, and the next
  valid answer starts a new segment.
- The rule can fire without a lost result when the host stalls: on P1's 10 ms
  grid at N=0 it did twice in about 26000 pairs (a 14.6 ms late wake-up, a
  15.2 ms reply), about once every 2 to 4 minutes on that PC. Each firing costs
  one result (the next answer is a baseline) and starts a segment. Kept
  (maintainer, 2026-11-18); the bench validation measures the rate through the
  driver, and a high rate reopens the grid or the rule.
- The period follows the measured line frequency, as today.
- N=4 keeps every rule it was validated with.

### Frame B

Frame B is read right after the frame A that showed a change, as today. P1 saw
one straddle in about 20500 N=0 results (Q2, S1 and S2 of the next cycle, S off
by under 1 %) and none at N=1..4; the docs state that rate.

### Rows per second

`-s` takes 1..50 // 2^N for the device's configured N (50, 25, 12, 6, 3),
checked when the configuration loads, before the port opens; the driver's
static `samples_range` becomes (1, 50). An averaging bucket without a result
gives no row, as the MV2's master series above 25 rows per second. Without
`-s`, every result is a row.

### Timestamps

The method is unchanged: a result is stamped with the first read showing it.
It appeared in the registers at most one poll plus the reply before that: the
grid (10 ms at N=0, 20 ms at N=1..4) plus the reply (the longest in P1: 15.2 ms
at N=0, 12.3 ms at N=1..4).

### Captures

`capture` logs the configuration read and the write; `replay` takes N from the
capture, and a capture without them (every capture made before this ADR) is
N=4 and stays replayable.

## 3. Consequences

- The driver writes to the device for the first time: one register, five exact
  frames, volatile, read back; a refused or failed write stops the run before
  any row. The write audit (`strace`, M13 of the driver's
  `docs/hardware-testing.md`) must show a write only at a run start or a
  restart, and only when N differed.
- N=0 gives 16 times the rows of N=4: a full rich run of both channels writes
  about 600 rows per second instead of 37. Consumers, including the GUI, need
  to handle the higher row rate and the larger CSV output.
- Accuracy below N=4 is measured, not specified (section 4).
- Rollback: a driver older than this ADR refuses N other than 4. Before going
  back, run this driver with `accumulation_n = 4` or cut the board's mains.
  Until the node on the x86_64 dev PC (`monitoring-mcp39f`) runs this driver,
  the chip must stay at N=4 for it. P1 left it there.
- Unchanged and out of scope: 60 Hz mains, N above 4, the energy counters,
  anything saved to flash.
- Validation: the driver's tests from this ADR (every N, every write outcome,
  refusals leaving the chip alone, every other frame refused, restarts, N=4
  unchanged, old captures replayed), then on the bench per N: the opt-in tier,
  live runs at N=0 (every result, `-s 1`, `25`, `50`) and N=4 (`-s 3`), a
  service run, a mains cut re-applying N, the write audit.

## 4. P1 measurements (2026-11-18)

Six writes (4 to 0, 0 to 1, 1 to 2, 2 to 3, 3 to 4, 4 to 0), each answered by a
lone `06` after 1.7 to 1.9 ms (5.9 ms when it met a computation) and read back
at once. After a mains cut the chip answered with N=4. The calibration targets
and the system and event configuration were unchanged afterwards.

| N | Grid | Results in 60 s | Period | Misses | Frame B straddles | Bias against N=4 (I, P) |
|---|---|---|---|---|---|---|
| 0 | 5, 10, 20 ms | 2998-3000 | 20.0 ms | 0 | 1 of about 20500 | +0.11 %, -0.05 to -0.08 % |
| 1 | 20 ms | 1499 | 40.0 ms | 0 | 0 | +0.22 to +0.25 %, -0.09 to -0.14 % |
| 2 | 20 ms | 750 | 80.1 ms | 0 | 0 | +0.07 to +0.10 %, 0.00 to -0.02 % |
| 3 | 20 ms | 375 | 160.1 ms | 0 | 0 | -0.04 to -0.11 %, +0.09 to +0.17 % |
| 4 | 5, 10, 20 ms | 187-188 | 320.2 ms | 0 | 0 | reference (five windows) |

- Bias: each window's MCP39F / MV2 ratio, same epoch window, against the mean of
  the five N=4 windows, whose own spread is up to 0.29 % (I) and 0.47 % (P);
  voltage within 0.01 % at every N. Reactive power has no MV2 reference.
- No exported-power sign bit, the power factor equal to P / S, S never below P,
  at every N; polling every 5 ms changed nothing at N=4 or N=0. A third-party
  tool reported wrong power factors and negative power at N=0, and trouble
  polling faster than 10 ms; neither showed on this board.
- The corrected span exceeded a period on 2 of about 26000 pairs of the 10 ms
  grid at N=0 (host stalls, no result lost), on none of the 5 ms grid's 8991
  and on every pair of the 20 ms grid; at N=1..4 on 20 ms, at most 0.67 period.
- With both monitors off (standby currents of 28 to 50 mA), 4329 N=0 results
  without two identical in a row. A load drawing exactly zero was not tried.
- `-s` at its bound: 0 to 0.6 % empty buckets at N=0 (none up to 39 to 50 by
  window), 0.2 % at N=1, 0.3 % at N=2, none at N=3 and N=4.
- Mains cut at N=0: zeros on the chip's reserve for 1.3 s, silent for the cut,
  then zeros and two unanswered gaps of about 310 ms during its start-up, as at
  N=4, then N=4.

## Addenda

### A1 -- `-s` picks N; the settle, the guard and the write event as built (2026-11-18)

Decided by the maintainer on 2026-11-18 while planning the driver (P3), after a
stress test of the design. It replaces the "Configuration" section and
amends "Run start", "Transition", "Chip restart during a run" and "Rows per
second".

- **N is not exposed.** There is no TOML key (`accumulation_n` is refused as
  an unknown key). A run's `-s S`, 1..50 for every run (the service's
  `samples`), picks N = the largest of 0..4 with `50 // 2^N >= S`: 1-3 -> 4,
  4-6 -> 3, 7-12 -> 2, 13-25 -> 1, 26-50 -> 0. Without `-s`, N=0: every
  line-cycle result is a row. N thus follows each run; "no monitoring,
  service or GUI option sets it" no longer holds. The write happens at a
  run's start, never in a check: `mcp39f check` and monitoring's `--check`
  stay read-only. The static `samples_range` (1, 50) stands; the per-N `-s`
  bound is gone.
- **Settle.** The poll that wrote is the new segment's baseline. Until the
  deadline (the write's return, plus one period of the old N, plus two polls
  of the run's grid), a change gives no row, frame B or `UNCHANGED` reading;
  the first valid frame A sent at or after the deadline takes the comparison
  bytes again and ends the settle. The rows are those of "takes no baseline
  before": the invalid result is never emitted, even when no read fell
  between its arrival and the deadline. A settle follows every write sent,
  whatever its reply. Inside a settle a stall starts no segment (at N=0 the
  write poll alone lasts 13 to 25 ms).
- **Event.** `accumulation_n_set` (`n_found`, `n_set`) for every write the chip
  acknowledged: the run start's, carried by the run's first reading, and each
  one of the restart guard, carried by the reading of the poll that wrote (a
  failed poll when the read-back failed).
- **Guard failures.** Mid-run, a failed step (no valid answer to the N read,
  the write or the read-back; a read-back showing another N, new fault reason
  `not_applied`) is a failed poll, and the next valid answer runs the guard
  again. Nothing is written inside a settle, so writes are at least a settle
  apart. Only a chip N outside 0..4 ends the run (an error). At the run start
  any failure still stops the run.
- **Every N.** The guard runs at N=4 too; N=4's timing rules are unchanged.
- **Loss rule at N=0..3.** "Consecutive valid reads": the reference is the last
  valid frame A read, whatever its poll did next. A result whose frame B
  failed and that gives way to another one is a lost result (a new segment).

For the effort's later phases, the node on the x86_64 dev PC needs no TOML
change, and its runs get N=0 unless a client sends `samples`. This supersedes
configuring N per device in the node's TOML and rejecting `samples` above
`50 // 2^N`.

### A2 -- Monitoring's run start (2026-11-19)

Decided by the maintainer on 2026-11-19 while planning monitoring's side (P4).

- **Where N is written.** The adapter's `start()` calls the driver's
  `set_accumulation_n` with the N the run's `-s` picks (A1's table; without
  `-s`, N=0). `start_workers` starts a records device before forking its
  collector and reader (ADR 0021), so both inherit the meter as set: the run
  record's `meter.accumulation_n` is the run's N, and the reader's detection
  runs at it with the start's write (its settle; the `accumulation_n_set`
  event on the run's first reading). Samples drivers keep their order. The
  MV2's `start()` stays a no-op.
- **Open and check.** `open()` probes without writing, as `monitor.py
  --check` needs. It refuses a chip whose N is outside 0..4
  (`device_init_failed`), as the driver's `check` does, so a check fails where
  the run would.
- **A failed start.** A write or read-back failure stops the run before any
  worker starts: `device_init_failed` (a missing port: `device_not_found`), the
  port released, no output line. N is left as the chip holds it.
- **Mid-run.** The restart guard finding an N outside 0..4 ends the run: the
  output's summary has `end_reason` `error`, and monitoring reports
  `device_init_failed`, as for a lost port (`port_lost`).
- **One run per open.** `--hold` and `--power-only` are refused for records
  drivers, so every run opens the chip and checks N at its own start.
- **Averaging buckets.** With `-s`, a bucket's events (`device_silent`
  included) come out when the bucket closes, that is when the meter answers
  again. Kept and documented (2026-11-19).

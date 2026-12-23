# ADR 0014 -- Hold DUT power across acquisitions (amends 0011)

Status: Accepted (2026-10-15), amended by
[ADR 0020](0020-stop-ends-acquisitions-power-off-ends-dut-power.md)

> **Amendment (ADR 0020).** `stop` no longer ends the innermost session: it
> ends only an acquisition, and answers `not_running` while `powering`. A
> `power_off` command ends the hold, refused while an acquisition runs inside
> it, so neither a run ending on its own nor a second client can turn a `stop`
> into a power-off. `--stop` likewise ends only an acquisition; `--power-off`
> ends a `--power-only` or `--hold` process.

## Context

Every session powers the DUT on when it starts and off when it ends: an
acquisition (`stop_workers` sends `power_off`) as well as a `power_only`
session ([ADR 0011](0011-power-only-as-a-control-command.md)). Then the
process exits and `PPK2_API.close` sends `RESET`. A `start` during a
`power_only` session gets `already_running`: the PPK2 takes a single owner.

Some DUTs cannot take that. The WiFi card measured on `wifi-sut-1` (ADR 0013,
A19) loses its firmware whenever its 3.3 V is cut while its host runs, and
only a full cold power cycle of the bench brings it back. Every `stop` thus
costs someone at the bench. The maintainer's need (2026-10-15): power the DUT
once, then run `start` and `stop` as often as wanted, each acquisition at its
own rate, from monitoring-viz or any client, with the DUT powered throughout.

Two designs were possible:

- **A, one owner process.** A long-lived `monitor.py` keeps the PPK2 open
  and powered and runs the acquisitions on command, starting and stopping
  the PPK2's sampling (`AVERAGE_START` / `AVERAGE_STOP`) but never its DUT
  power (`DEVICE_RUNNING_SET`).
- **B, hand-off.** The power-holding process exits without `power_off` and
  without `RESET`; each acquisition reopens the port, skips `power_on` and
  `power_off`, and exits without `RESET`. It needs a driver change and relies
  on the PPK2 keeping DUT power while no process has its port open.

A bench test on `wifi-sut-1` decided between them (2026-10-15, PPK2
`FC637F17`, ampere meter, 3300 mV, the WiFi card as DUT, its health watched
from its host: PCIe link state every 50 ms, a ping every 200 ms over the
card, kernel log). No repository code was involved; a probe used the PPK2
adapter's open and configure path.

| Test | Result |
|---|---|
| T1: one process, DUT power on, three 20 s sampling windows separated by 10 s with sampling stopped | the card stayed associated: link up throughout, no missed ping (largest gap 0.25 s), no kernel message; each window full (1 999 872 samples) at a steady 107 to 110 mA |
| T3: close the port without `power_off` and without `RESET`, the process exits | the PPK2 cut DUT power within about 0.3 s: last ping reply 0.13 s after the close, link down 0.28 s after it; the card's firmware was lost |

T3 rules out B as designed. It also settles a question this ADR had to
answer anyway: a session killed by `SIGTERM` or `SIGKILL` (the service's
escalation) sends no `power_off`, yet the DUT does not stay powered without
an owner, because closing the port cuts it. The likely trigger is the DTR drop
of the tty's default `HUPCL`; it was not isolated, and only this PPK2's
firmware was tested.

## Decision

**Option A. Every `power_only` session holds the DUT power and accepts
acquisitions.** No new action and no new parameter (maintainer, 2026-10-15).

### Protocol

- **`power_only`**: same params as before (`driver` `ppk2` only, `device`,
  `mode`, `voltage`, `debug`, `verbose`). The service spawns
  `monitor.py --hold` instead of `-P`, so the reply's `argv` starts with
  `--hold`. State `powering`, as before.
- **`start` while `powering`** runs an acquisition inside the hold:
  - only when the hold is `ampere_meter`; a `source_meter` hold keeps
    answering `already_running` (a source-meter hold is the maintainer's
    decision, not taken here);
  - `driver`, `device`, `mode` and `voltage` are the hold's: absent, they take
    the hold's values; given, they must equal them, otherwise
    `invalid_params`. The voltage cannot differ: it is the `current_vdd` of
    the PPK2's calibration (`get_adc_result`), and changing it would mean
    reconfiguring the PPK2 under a powered DUT. `device` is compared with the
    serial the hold actually opened;
  - `time`, `samples`, `pps_ptp`, `debug` and `verbose` are the
    acquisition's own, validated as for any `start`;
  - the reply carries a new `session_id` and the acquisition's `argv`. It is
    sent once the hold has the command, as a standalone `start` is answered
    once spawned: an acquisition that fails ends within seconds, the state
    returns to `powering` and the reason is in the service's log. The
    service first waits, bounded, for the hold to report `ready`.
- **`stop` ends the innermost session.** During an acquisition inside a hold
  it ends the acquisition, with the drain and the stop tokens of an ordinary
  acquisition (`graceful`, `terminated`, `killed`); the state returns to
  `powering` and the DUT stays powered. With no acquisition running it ends
  the hold: `powered_off`, as before. An acquisition with a `time` ends on its
  own and the state returns to `powering`.
- **`status`**: `state` keeps its three values: `running` during an
  acquisition (inside a hold or not), `powering` in a hold with no
  acquisition, `idle`. `session_id` and `started_at` identify the current
  session: the acquisition's while one runs, the hold's otherwise. A new field
  `hold` is `null` without a hold, and otherwise
  `{"session_id", "started_at", "device", "mode", "voltage"}`, the values an
  acquisition inside it inherits.
- **Unchanged**: a `start` from `idle` powers the DUT on and off with its
  session, with the same `argv` as today; `power_only` with the PicoScope
  stays `invalid_params`; the error vocabulary is unchanged.
- **Service shutdown** ends a running acquisition (short drain ceiling, as
  today), then the hold, which powers the DUT off.

### `monitor.py --hold`

A service-facing mode; `-P` keeps its meaning on the command line.

- Takes the options `-P` takes (`--driver`, `--device`, `-m`, `-v`, `-d`,
  `-V`); refuses a driver without DUT power control, like `-P`.
- Opens, calibrates and configures the unit once, powers the DUT on, writes
  its own PID to `process.pid` and reports `ready` with the opened serial.
- Reads one JSON command per line on stdin and writes one JSON event per line
  on stdout (logs stay on stderr):
  - `start` with an acquisition `argv`, parsed by the same parser and checks
    as a command line; it writes to `--output-addr` or `-f`, never to stdout,
    which carries the events (the service always passes `--output-addr`),
    and must not set what the hold owns (`--driver`, `--device`, `-m`, `-v`)
    or another action (`-P`, `--hold`, `--stop`, `--check`,
    `--list-drivers`). The acquisition runs on the existing
    `start_workers` / `stop_workers`, forked from the hold, without
    `power_off`; reported as `started`, then `ended` (with the driver error,
    if the reader failed with one);
  - `stop`: `SIGALRM` to the acquisition's reader, its own stop path as with
    `--stop` today, then the usual ordered teardown and drain.
- **Abort is a signal, `SIGUSR2` to the hold**, not a command: during the
  drain the hold is blocked in `stop_workers` and reads no input, and a
  thread reading it would make the hold multi-threaded when it forks the
  next acquisition (deadlock risk; Python 3.12 warns). The first `SIGUSR2`
  sends `SIGTERM` to the acquisition's workers, the next `SIGKILL`; the hold
  survives and reports `ended`.
- Ends the hold on end of input, `SIGTERM`, `SIGINT`, or `SIGALRM` (`--stop`):
  stops a running acquisition as `stop` does, then `power_off`, `close`
  (`RESET`), removes `process.pid`.
- The workers do not keep the handlers they inherit from the hold: in a
  worker the hold's handler restores the previous disposition and re-raises,
  so a worker reacts to a signal as it does today; the reader installs its
  own `SIGALRM` handler as today. `process.pid` holds the hold's PID
  throughout; the hold restores it if an acquisition's error path removed
  it. Before the next fork, the hold closes and joins the previous
  acquisition's queue, whose feeder thread would otherwise make it
  multi-threaded.

### Service

- Keeps the hold process with its stdin and stdout piped, and the
  acquisition running inside it as a sub-state (its id, its start time).
- An acquisition's `stop` inside a hold reuses the drain policy of
  `service/stopping.py` (progress on the ingest stream, the same budgets),
  waiting for `ended` instead of a process exit. Without progress it aborts
  (`SIGUSR2`, `terminated`), then aborts again (`killed`), which keeps the
  DUT powered; only a hold that still does not answer is killed with its
  process group, which then powers the DUT off (T3), and the state becomes
  `idle`.
- A hold that dies (crash, kill) ends both sessions: `idle`, and the DUT
  unpowered by the PPK2 itself, once the service has ended the hold's workers
  (A9). A service that dies closes the hold's input, which ends the hold and
  powers the DUT off.

## Consequences

- **The DUT keeps its power across acquisitions.** One cold cycle per
  measurement campaign instead of one per `stop`, on a DUT like the WiFi card.
- **No measurement change.** The frozen core and the driver are untouched,
  and so is the submodule. Each acquisition's collector is forked from a hold
  that never decodes, so it starts from the same post-open driver state as a
  fresh process; the calibration is read once per hold instead of once per
  acquisition, on the same open unit.
- **Protocol changes, all additive for existing flows.** A `start` during
  `powering` used to get `already_running` and now acquires (`ampere_meter`
  holds); `status` gains `hold`; the `power_only` reply's `argv` names
  `--hold`. A single client that never sends `start` while `powering` sees no
  difference. monitoring-viz disables Start while powering, so it keeps
  working and opts in when it enables Start there. `client_example` has no
  `power_only`.
- **Two clients can surprise each other.** A client's `stop` meant to power
  the DUT off ends another client's acquisition instead; it reads `graceful`
  and `status` still says `powering`. A second `stop` ends the hold.
- **An older node** answers a `start` during `powering` with
  `already_running`, as before; nothing to undo.
- **A killed session powers the DUT off** (T3), a hold or an acquisition
  alike: there is no state in which the DUT stays powered with no process
  owning it. That closes the SIGTERM/SIGKILL question for this PPK2's firmware.
- **`monitor.py` grows a control loop** and the service a sub-state; both are
  covered by default-tier tests with a fake device and a fake hold (and the
  real `monitor.py` behind the real service, a fake unit in place of the
  PPK2), and by the bench run below. The associated card under load across
  `start` and `stop` ran later (A2).
- **Not decided here**: acquisitions inside a `source_meter` hold, changing
  the voltage or the mode inside a hold, and `--hold` for interactive use.

## Bench validation (2026-10-15)

`wifi-sut-1`'s service on this ADR's code (`1ba29a7`, relaunched at 21:22),
PPK2 `FC637F17`, `ampere_meter`, 3300 mV, PPS/PTP, driven through its tunnel
with a passive consumer recording the data endpoint. Nobody was at the bench,
so the DUT was the WiFi card as it was since T3: powered through the PPK2 with
its host up and its firmware not running, a passive load of about 84 mA
(A19: 85 to 90 mA). The power detector was the card's PCIe link, read on the
LattePanda every 50 ms (root port `00:1c.0`, DLActive): a cut drops it, and it
retrains about 0.6 s after power returns, firmware or not.

| Step | Reply, state | PCIe link | Rows |
|---|---|---|---|
| `power_only` (`device`, `mode`, `voltage`) | argv `--hold --device FC637F17 -m ampere_meter -v 3300`; `powering`; `ready` 0.6 s later | up 0.62 s after the reply | - |
| `start` 1000 S/s, `stop` 60 s later | argv `-s 1000 --output-addr ...`; `graceful` in 0.27 s; `powering` | up | 58 whole seconds of exactly 1000 rows; 83.7 mA (81.9 to 85.7) |
| `start` 10 kS/s, `stop` 60 s later | `graceful` in 0.26 s; `powering` | up | 58 s of exactly 10 000 rows; 84.5 mA |
| `start` 1000 S/s, `time` 30 | ends on its own; `powering` | up | 29 s of exactly 1000 rows; 84.9 mA |
| `stop` | `powered_off` in 0.14 s; `idle` | down 0.11 s after the request | - |
| Control: `start` from `idle`, 1000 S/s, `stop` 20 s later | argv as before ADR 0014 (`--device ... -m ampere_meter -v 3300 -s 1000 ...`); `graceful` | up 0.64 s after the start, down 0.10 s after the stop | 18 s of exactly 1000 rows; 86.1 mA |

The link stayed up, without a single transition, from the hold's start to its
stop, across three acquisitions, their starts and their stops; the control
session cycled it as every session of its own does. Every run's rows sit on
the exact grid of its rate, in contiguous seconds, strictly increasing, at
the load's level from the first row. The service logged no warning and no
error.

Outcome: the DUT keeps its power across acquisitions inside a power-only
session, at 1000 S/s and 10 kS/s with PPS/PTP timestamps, and a session of
its own still powers it on and off. Not run: the associated card under load
(iperf3 and the phased WiFi load) across `start` and `stop`, which needs the
maintainer for its cold cycle.

## Addenda

### A1 -- Tech-debt fixes (2026-10-15)

A tech-debt audit of this ADR's code (`a732236` to `74f1fd0`) found an
unreleased start, hazards in the abort path and drift between the hold and the
service. Commits `d068f83` to `705a9f4` fix them; the decision is unchanged.
Each finding that rested on reasoning was first reproduced by a failing test.

- **A start or a teardown the device fails.** `start_workers` now terminates
  and joins the workers it had started, and `stop_workers` lets the collector
  drain even if the device fails to stop. Inside a hold, such a start is
  `rejected` and the DUT stays powered; such a teardown ends the run with its
  error. Both used to end the hold and leave it hanging at exit, because
  multiprocessing joined the orphaned collector.
- **A run whose output ends.** A collector that ends under a running reader
  (its output failed) now ends the run: the hold terminates the reader and the
  timestamp sender, and `ended` reports "the acquisition's output ended
  (collector exit code N)". Before, the reader read for nobody until a `stop`.
  Once the queue's pipe was full, it could not even exit: it blocked joining
  its feeder thread. The hold acts on the collector's end once, and not after
  an abort, which escalates on its own. It repeats the reader's SIGTERM until
  the reader exits, as it repeats `stop`'s SIGALRM: an output that fails at
  once can end while the reader is still being forked. The first version
  (`c38897a`) kept watching the ended collector, so it spun and kept signalling
  the reader, even during an abort. CI pipeline 717420 failed on that;
  `395c043` fixes it.
- **The feeder thread after an abort.** The `None` sentinel now goes to a
  live collector only, and an aborted run's collector is joined first. Before,
  an abort with the pipe full left the hold with a blocked feeder thread, so
  every later acquisition forked from a multi-threaded process; this section's
  "Before the next fork" rule did not hold. One case remains, accepted by the
  maintainer: during an acquisition's drain the sentinel is queued, then the
  collector stalls and is aborted with the pipe full. The blocked thread then
  stays: a daemon thread that holds no lock a forked child uses.
- **The abort** signals the workers through `Process.terminate()` and
  `kill()`, which skip a worker the teardown has already reaped; a raw PID
  could belong to another process by then.
- **`debug` and `verbose`** are now the acquisition's own, as decided above.
  Parsing a run's options no longer configures the hold's logging: the first
  run's level used to stick, or never apply. For the run's duration the root
  level is the more verbose of the run's and the hold's. A run's options are
  parsed without `-h`, whose help went to stdout, the event stream.
- **`ampere_meter` only** is also enforced by `monitor.py --hold`, the final
  authority on every option. Before, only the service enforced it.
- **The service** waits for the hold's `ready` before taking its control lock,
  so other clients' commands no longer wait up to 30 s behind a start.
  `hold_settings` goes through the argv's own checks.
- `HOLD_ABORT_SIGNAL` and `HOLD_ACQUISITION_MODE` live in `limits.py`, which
  both sides share.

Bench (2026-10-15, 23:43 to 23:47): `wifi-sut-1`'s service on `88b3e71`
(the copy hashed as the commit's, 226 files; relaunched at 23:41). Same
setup as the bench above: PPK2 `FC637F17`, `ampere_meter`, 3300 mV, the
card as a passive load, its PCIe link read on the LattePanda every 50 ms.
The node's PTP client has had no master since 18:10, its grandmaster
unreachable; that includes the 21:22 bench above. So in both benches the
PPS edges and the Unix times came from the free-running PHC, to which
phc2sys held the system clock. The rows are consistent with each other,
not traceable to UTC.

| Step | Reply, state | PCIe link | Rows |
|---|---|---|---|
| `power_only` (`device`, `mode`, `voltage`) | argv `--hold ...`; `powering`; `ready` 0.6 s later | up 0.68 s after the request | - |
| `start` 1000 S/s with `debug`, `stop` 60 s later | `graceful` in 0.26 s; `powering` | up | 59 s of exactly 1000 rows; 83.3 mA |
| `start` 10 kS/s, `stop` 60 s later | `graceful` in 0.26 s; `powering` | up | 58 s of exactly 10 000 rows; 84.3 mA |
| `start` 1000 S/s, `time` 30 | ends on its own; `powering` | up | 29 s of exactly 1000 rows; 84.6 mA |
| `start` with `mode` `source_meter` | `invalid_params`; `powering` | up | - |
| `stop` | `powered_off` in 0.28 s; `idle` | down 0.24 s after the request | - |
| Control: `start` from `idle`, 1000 S/s, `stop` 20 s later | `graceful` | up 0.64 s after the start, down 0.09 s after the stop | 18 s of exactly 1000 rows; 85.7 mA |

Every run's rows are strictly increasing, on the grid of their rate, in
contiguous seconds. The service logged no warning and no error. The hold's
DEBUG and INFO lines appear only during the `debug` run: before and after
it the hold logs at its own level, WARNING. Each run starts with the
collector's usual synchronization warnings (a short first PPS period, a
first Unix time unreadable or implausible), as the standalone control does
and as the 21:22 bench did. Outcome: A1 changes nothing the bench above
observed, and a run's `debug` applies to that run only.

### A2 -- The associated card under load (2026-10-16)

The benches above ran with the card's firmware dead, a passive load. This one
ran with the card associated and under load, across `start` and `stop` inside
one hold, the maintainer at the bench for the cold cycle.

Setup: `wifi-sut-1`'s service on `17e84e7`, the code of `395c043` (A1); the
copy hashed as the commit's, 226 files; relaunched at 14:06. PPK2 `FC637F17`,
`ampere_meter`, 3300 mV, PPS/PTP, driven through its tunnel, a passive
consumer recording the data endpoint. The grandmaster was back since 13:45
(rebooted): `wifi-sut-1` SLAVE since 13:45:59, the LattePanda SLAVE after its
cold boot, the two clocks within 1 ms of each other. A 20 s standalone run
before showed the PPS alive (periods of 99 996 to 99 999 samples). The cold
cycle followed ADR 0013 A19: the LattePanda shut down, both supplies off,
`power_only`, then the devkit, then the LattePanda; the card associated at the
first boot.

Watched on the LattePanda: the PCIe link (DLActive) every 50 ms, a ping to
the WiFi gateway through `wlp1s0` every 0.2 s, and the kernel's `brcmf`,
`pcie` and `wlp1s0` lines. The load, on the LattePanda: idle 20 s, an
unlimited UDP flood to the gateway's discard port for 60 s, idle 20 s, one
load cycle (10 s phases: idle, unlimited, idle, 10 MB/s, idle, 2 MB/s), idle
20 s. The flood replaces A19's iperf3, whose server refused connections.

Inside one hold, from 14:20 to 14:36: four acquisitions at 1000 S/s, 10 kS/s,
1000 S/s and 10 kS/s, each a `start`, 5 s, the load, 5 s, a `stop`, 10 s
apart; then one 120 s flood across a `stop` and a `start`: 1000 S/s from its
3rd to its 43rd second, 10 kS/s from its 53rd to its 113th.

| Criterion | Result |
|---|---|
| PCIe link | up from the LattePanda's boot to the end, no transition |
| Association | lease and `COMPLETED` throughout; no `brcmf` kernel line after the boot's, no `Timeout` |
| Ping, 4826 requests | no gap at any of the 12 starts and stops (a reply every 0.2 s within 2 s of each, the longest interval 0.26 s); 3 lost mid-run, 2 under the loop's load and 1 in an idle |
| Control | every `start` `ok`, then `running`; every `stop` `graceful` in 0.25 to 0.51 s, then `powering` |
| Rows | six acquisitions: every whole second exactly 1000 or 10 000 rows, contiguous, strictly increasing, on the grid of its rate |
| Logs | no service warning or error; the collector's usual synchronization lines at each start (a short first PPS period, a first Unix time unreadable or implausible), then PPS periods of 99 995 to 99 999 samples |

Per phase, the mean over the full phases of both acquisitions at each rate.
P is a nominal 3.3 V x I: the PPK2's own drop is not subtracted.

| Phase | Sent | 1000 S/s: I mean, peak | 10 kS/s: I mean, peak | P mean | A19, 1000 S/s |
|---|---|---|---|---|---|
| Unlimited flood, 60 s | 25.1 / 26.2 MB/s | 680, 824 mA | 702, 1046 mA | 2.25 / 2.32 W | iperf3: 702 mA |
| f1, unlimited | 25.5 / 26.2 MB/s | 675, 788 mA | 685, 806 mA | 2.23 / 2.26 W | 675 mA |
| f2, capped at 10 MB/s | 10.2 / 10.3 MB/s | 461, 751 mA | 471, 767 mA | 1.52 / 1.55 W | 462 mA |
| f3, capped at 2 MB/s | 1.9 MB/s | 253, 694 mA | 254, 733 mA | 0.84 W | 256 mA |
| Idle, settled (from +2 s) | the ping | 118, 619 mA | 120, 1042 mA | 0.39 / 0.40 W | 56 mA |
| The flood across the stop and the start | 26 MB/s | 702 mA (39 s) | 739 mA (59 s) | 2.32 / 2.44 W | - |

Observations:

- The loaded phases match A19's within 3 %, at both rates.
- 10 kS/s shows peaks a 1 ms average smooths: up to 1.05 A in the flood,
  against 0.82 A at 1000 S/s.
- The idle reads 118 to 120 mA, twice A19's 56 mA. Here the ping crossed
  the link five times a second; it likely kept the radio out of its power
  save. Not verified. *ADR 0013 A20 confirms the ping: in one session, the
  card idles at 49 mA without it and at 108 mA with it.*
- The grandmaster's reboot: its `phc2sys` set its PHC from its system clock
  16 s after boot, before NTP's first synchronization at 35 s. Between the
  two it served a time 2.96 days old, then stepped 256 037 s forward.
  `wifi-sut-1`'s units (`--step_threshold=1`) followed both steps and were
  back on time at 13:46:20. The LattePanda's ptp4l, without a step threshold,
  stepped once onto the old time and then slewed at its limit: its system
  clock read 2026-10-13 until the cold boot. A session started in that window
  would carry that date. Both were fixed the same day: the LattePanda's
  ptp4l now steps too, and the grandmaster's PTP units wait for NTP
  (`docs/hardware-validation.md`, Benches).

Outcome: inside one power-only session, the associated card stays powered and
associated, under load, across acquisitions started and stopped at 1000 S/s
and 10 kS/s, with exact rows. The hold was left powering at the maintainer's
request.


### A3 -- A standalone run whose output ends (2026-10-19)

A1 ends a run inside a hold on its collector's end. A standalone run
(`monitor.py` without `--hold`, and the service's acquisitions outside a
hold) did not, and could never end on its own.

- **How it hung.** A collector whose output fails exits at once: `make_sink`
  raises `OSError` for an unwritable `-f` or a refused `--output-addr` (an
  unreachable host after the sink's 5 s connect timeout). It removes
  `process.pid` and exits 1; a collector that crashes later ends the same
  way. The reader read on for nobody. Once the queue's pipe was full, every
  chunk it read stayed in its memory, and its exit could not finish: the
  queue's finalizer joins the feeder thread, blocked on the full pipe. With
  `-t`, the teardown powered the DUT off and stopped the device, then waited
  for the reader forever, the unit still open. Without `-t`, it read forever.
- **What a stop saw.** The parent writes `process.pid` after the collector has
  forked, so the file may survive the collector's removal. If it survived, it
  names the reader: `--stop` signals it in vain, and the service's `stop`
  escalates after `GRACEFUL_STOP_TIMEOUT_S`, `terminated`. If the collector
  removed it after it was written, as in every reproduction here, `--stop`
  finds no process, and the service's `stop`, without a PID, sends SIGTERM to
  the group at once and reports `graceful`, which was wrong.
- **Decision (maintainer, 2026-10-19).** A standalone run ends on its
  collector's end, as a hold's run does. It is torn down as usual,
  `process.pid` is removed with `-t` or not, and `monitor.py` logs "the
  acquisition's output ended (collector exit code N)", the text of the hold's
  `ended`, and exits with status 1. Any non-zero collector exit counts, as in
  the hold. A reader's driver error, if there is one, stays the reported
  cause.
- **How.** `run_acquisition` waits for the reader through `_wait_for_reader`,
  on the reader's and the collector's sentinels, for at most `-t`. A
  collector that ends first under a running reader gets the hold's
  `_end_reading`: SIGTERM to the timestamp sender, and SIGTERM to the reader,
  repeated until it exits. The reader's `reader_session()` teardown does not
  run, as inside a hold. This wait moved out of `stop_workers`, which the
  hold calls once its reader has ended. So after `-t` the teardown still
  starts on time, without waiting for a reader still flushing its backlog.
  `main` reports the new `OutputEndedError`.
- **The service.** The service streams to its own ingest, so it meets this
  only when its ingest is not listening or the collector crashes. The
  session then exits by itself with status 1 (`_reap` logs it), and a later
  `stop` is `not_running`.

Tests (2026-10-19): `TestOutputEnd` in `tests/test_monitor.py` runs `main` in a
child Python with a fake device that reads 64 KiB every 10 ms, more than the
pipe holds. It covers `-f` and `--output-addr`, each with `-t 30` and without.
All four cases failed before the fix: still running at 10 s, with no
`process.pid`. A scratch `-t 2` run was still running 12 s later: the DUT
off, the device stopped, the collector a zombie, the reader alive with its
feeder thread. With the fix, each case ends within the 10 s, with status 1,
the line above, no `process.pid` and no process left. Default tier: 1013
passed, 26 skipped; `test_monitor.py` and `test_monitor_hold.py` passed ten
times in a row. Not benched: the path is driver-neutral and no hardware was
used.

### A4 -- A stop right after a start (2026-10-19)

A1 repeats the hold's `stop` SIGALRM, since one that reaches the reader while
it is being forked is lost. The same issue was reported for `--stop` and the
service's `stop` of a standalone run, which would then escalate after
`GRACEFUL_STOP_TIMEOUT_S` and reply `terminated`. Neither loses the signal.

- **Where the signal is lost.** In a forked child, CPython clears the signals
  its C handler recorded before the child's after-fork step. A signal sent then
  is lost only if the child inherited a Python handler: inside a hold, the
  hold's `on_signal`. A standalone parent installs no SIGALRM handler, so until
  `reader()` installs its own, the reader has the default disposition: an early
  SIGALRM kills it (exit code -14), and the run tears down as after any stop,
  with status 0. Measured with a `fork` context, the signal sent the moment the
  fork returned: with the default disposition, 148 of 150 children killed, 2
  stopped by their own handler, none lost; with the hold's handler, 29 of 30
  lost on one CPU and 30 of 30 on all, killed through `on_signal` 0.5 ms after
  the fork, stopped by their own handler 2 ms after it.

| Stop | Signals | Lost | What follows |
|---|---|---|---|
| `--stop`, standalone | the reader | never | the run ends, status 0 |
| the service's `stop`, standalone | the reader | never | `graceful` |
| the hold's `stop` (the service's, inside a hold) | the reader | within about 0.5 ms of its fork | repeated every `HOLD_POLL_S` (A1) |
| `--stop`, or the service's `stop`, of a hold | the hold | never: its handlers precede `process.pid` | the hold ends |

- **What a stop right after a start meets instead.** `process.pid` is written
  once `monitor.py` has started: imports, `open_device`, DUT power, 0.1 s,
  `start_workers`. A stop before then finds no PID. `--stop` logs "No process
  is currently running." and exits 1; the run goes on. The service's `stop`
  sent SIGTERM to the group at once and reported `graceful`, though nothing was
  drained: a reader already forked may have queued rows the collector never
  wrote.
- **Decision (maintainer, 2026-10-19).** Neither `--stop` nor the service
  repeats the signal: it is not lost outside a hold, and the service only has
  the PID's number, which may name another process by then. A service `stop`
  that finds no PID now reports `terminated` for an acquisition; a power-only
  session keeps `powered_off`, with no measurements to lose. `--stop` is
  unchanged. Accepted: a `-t` run that has removed `process.pid` but not yet
  exited, for a few milliseconds, is reported `terminated` too.
- **Tests.** `TestStopRightAfterStart` in `tests/test_monitor.py` sends
  SIGALRM to the reader the moment its fork returns, before `process.pid` is
  written: the run ends with status 0 and no process left. It passed before
  the change; it guards the default disposition. With a no-op SIGALRM handler
  in the parent (scratch, not committed), 10 of 10 runs were still running at
  10 s; as committed, 10 of 10 ended, the reader with exit code -14.
  `test_a_stop_before_process_pid_reports_terminated` in
  `tests/test_service_stop.py` stops a stand-in that has not written
  `process.pid`: `graceful` before the fix, `terminated` after. Default tier:
  1015 passed, 26 skipped; `test_monitor.py`, `test_monitor_hold.py` and
  `test_service_stop.py` passed ten times in a row. Not benched: no hardware
  path changed.

### A5 -- Tech-debt audit of the run lifecycle and the stop policy (2026-10-20)

A tech-debt audit of the code A1 to A4 changed since `705a9f4`:
`monitor.py`'s run lifecycle (`_wait_for_reader`, `_output_end`,
`OutputEndedError`, the hold's `_serve_hold`, `_stop_run`, `_end_reading` and
`_finish_run`; no split of the module, maintainer), and `service/stopping.py`
and `service/protocol.py`. The decisions are unchanged.

- **Fixed:** `_wait_for_reader` reached `wait` as
  `multiprocessing.connection.wait`, an attribute that exists only because
  the module also imports `Connection` from there (`691c09d`).
- **A run whose output fails after `-t` hangs in its teardown. Reported, not
  fixed** (the maintainer's rule for a production bug). A3 watches
  the collector only while `_wait_for_reader` waits, for at most `-t`. After
  that, `stop_workers` waits for the reader with a plain `join()`. A reader
  whose final flush is blocked on a full pipe (a collector slower than real
  time, at full rate) exits only once the collector reads. If the collector
  ends then (a crash, or `-f` failing mid-run), the reader never exits and the
  run hangs. Reproduced in a child Python as `TestOutputEnd` runs it: `-t 1`,
  the collector stopped (`SIGSTOP`) 0.3 s in so the pipe fills, then killed
  2 s in. 6 s later the parent waits in `do_wait`, the reader in a futex (its
  feeder thread), the collector a zombie, `process.pid` present. The TCP sink
  swallows a send error and drops rows instead (`sinks.py`), so a refused
  `--output-addr` mid-run does not trigger it. Inside a hold, `stop` waits the
  same way (`_stop_run`): the service's drain policy then aborts the run
  (`SIGUSR2`), which ends it; a bare `--hold` user is left waiting.
- **Not changed, out of the scope:** a teardown that the device fails
  (`device.stop()` raising, a PPK2 unplugged mid-run) propagates out of
  `run_acquisition` before `process.pid` is removed, so the next run is refused
  until the file is deleted, as the startup message says. Older than A1;
  recorded as open work alongside the hang.
- `stopping.py`'s outcomes match A4's table and `docs/service-protocol.md`;
  `protocol.py` had nothing to fix.

No hardware path changed. V1 ran on `custom-22` on `0fd8225`, which carries
the fix, and passed (ADR 0016's bench).

### A6 -- A run whose output ends during its teardown (2026-10-20)

A5 reported two teardown defects and left them to the maintainer. Both are
fixed; the decision is unchanged.

- **The hang.** A reader whose last reads fill the queue's pipe exits only
  once the collector has read them. Two waits for the reader did not watch
  the collector: `stop_workers`'s plain `join()`, reached after `-t` by a
  standalone run, and the hold's `_stop_run`, reached by `stop` and by the
  hold's own end. A collector that ended in either wait (a crash, an output
  failing mid-run) left the run waiting forever. Without `-t`, a standalone
  run's wait already watched it (A3).
- **Decision (maintainer, 2026-10-20).** Every wait for the reader watches
  the collector. If the collector ends first, the reader is ended as in A3
  (`_end_reading`), but not after an abort, which escalates on its own (A1).
  A standalone run exits with status 1 and logs "the acquisition's output
  ended (collector exit code N)", with no `process.pid` left; inside a hold,
  `ended` carries that error and the hold goes on. Only the reader's unsent
  rows are lost, which had nowhere to go. Rejected: a timeout on the reader's
  join, which cannot tell a slow drain from a dead collector, the reason the
  service's drain policy has no wall-clock budget.
- **How.** `stop_workers` waits through `_join_reader`: on the reader's and
  the collector's sentinels, then `_end_reading` if the reader is still
  running. `_stop_run` checks the collector's exit code at each
  `HOLD_POLL_S`, between its SIGALRMs.
- **A teardown the device fails** (`OSError`, `MonitoringDriverError`: an
  unplugged PPK2's `toggle_DUT_power` or `stop_measuring`) used to propagate
  out of `run_acquisition` with `process.pid` left, so the next CLI run was
  refused. Decision (maintainer, 2026-10-20): the run removes it and
  re-raises; the error is reported as before. Without `-t`, `--stop` had
  already removed it. The service was not affected: it removes a stale file
  before each spawn and after each session. Making the reader's driver error
  the reported cause, as `_finish_run` does inside a hold, would change
  nothing today: the PPK2's reader fails with a raw `SerialException`, and
  the PicoScope's parent-side teardown does nothing.

Tests (2026-10-20), each failing before its fix:
`TestOutputEndInTeardown` in `tests/test_monitor.py` stops the collector
(`SIGSTOP`) the moment its fork returns and kills it as the teardown stops
the device, `-t 1`. Before: still running at 10 s. After: status 1, the line
above with exit code -9, no `process.pid`, no process left.
`test_a_run_whose_output_ends_during_its_stop_ends` in
`tests/test_monitor_hold.py` (a "dying" collector that stalls until the
reader has left its session, then exits with code 3) sends `stop` once the
pipe is full. Before: no event within 10 s. After: `ended` with the error,
the hold's `process.pid` kept, the hold ending with status 0.
`TestTeardownFailure` (`device.stop()` raising `OSError`, `-t 1`): before,
`process.pid` left; after, removed. The unit tests' fake workers gained a
sentinel and an exit code (`workers_ended`). Default tier: 1107 passed, 26
skipped; `test_monitor.py` and `test_monitor_hold.py` passed ten times in a
row. Not benched: the path is driver-neutral and no hardware was used.

### A7 -- A reader that fails without a driver error (2026-12-22)

- **Gap.** A reader that crashed (an unplugged PPK2's raw `SerialException`) or
  was killed ended its run as a complete one: status 0, or `ended` without an
  `error` inside a hold. Without `-t` it also left `process.pid`, which refused
  the next run. And a `process.pid` that could not be written (a full disk)
  left the workers running, the exit waiting for them.
- **Decision (maintainer, 2026-12-22).** Once the collector ended well, any
  reader exit code but 0 and -SIGALRM (a stop that reaches the reader before
  its handler is set) is an error: "the acquisition's reader failed (exit code
  N)", with status 1, or in `ended` inside a hold. A driver error the reader
  sent and an abort keep their own report.
- **How.** `_output_end` looks at the reader's exit code after the collector's.
  `start_workers` writes the acquisition's `process.pid` itself, so a write
  that fails ends the workers as any failed start does. A run removes the file
  only while it names that run: after `--stop`, the next one may have written
  its own. The service's `stop` of a run that failed replies `terminated`.

### A8 -- Ctrl-C ends a foreground acquisition as `--stop` does (2026-12-23)

- **Gap.** A terminal's Ctrl-C sends `SIGINT` to `monitor.py` and to its
  workers alike: each died in a traceback, the last rows lost and `process.pid`
  left, which refused the next run; only the port's closing cut the DUT's power
  (T3). A `SIGINT` to `monitor.py` alone left its workers acquiring, the DUT
  powered.
- **Decision (maintainer, 2026-12-23).** Either one ends the run as `--stop`
  does: the last rows are written, the DUT powered off, `process.pid` removed.
  The exit status is `--stop`'s: 0, or 1 if the reader or the collector failed.
  The first Ctrl-C says so on stderr; the next ones change nothing, since the
  rows are still being written: Ctrl-\ gives up on them. One that comes while
  the workers start is acted on once they exist; one that comes earlier, while
  the unit is opened, interrupts the command as before, since nothing runs yet.
  A `SIGINT` ignored at launch (a script's `monitor.py ... &`) stays ignored.
  `--power-only`, `--hold` and the service's stops are unchanged.
- **How.** `run_acquisition` blocks `SIGINT` while it forks its workers, which
  inherit the block and drain undisturbed. Its handler then sends the reader
  `--stop`'s `SIGALRM`, and has `SIGINT` ignored until the process has exited:
  a run can be over a few tens of milliseconds later, and a second `SIGINT`
  during the interpreter's exit would still change the exit status.

**Bench (2026-12-23)**, a PPK2 in ampere-meter mode, runs without `-t`, before
and after the fix on the x86_64 dev PC (`--no-pps-ptp -s 1000`):

| `SIGINT` | Before | After |
|---|---|---|
| to the group, once or three times in a row | killed by it, a traceback, `process.pid` left, no power-off sent | status 0 in 0.06 s, the last row within 1 ms of the signal, power-off sent, nothing left |
| to `monitor.py` alone | still acquiring 8 s later | the same, in 0.03 s |
| to the group, as the workers start | killed by it, as above | status 0 in 0.03 s, no row |

On `custom-22` with PPS/PTP (`-s 100`), after the fix: status 0 in 0.11 to
0.22 s in the same four cases, the last whole second written, GPIO17 an input
again. On both hosts the next run works. The DUT's power was not observed,
neither host showing a DUT on USB.

### A9 -- A hold killed from outside ends, with its workers (2026-12-23)

- **Gap.** "A hold that dies ends both sessions" (Decision) did not hold
  during an acquisition. The workers of a `--hold` process killed alone
  (`SIGKILL`, the out-of-memory killer) went on acquiring, the DUT powered.
  They also kept the hold's stdout open: the service never saw its end, stayed
  `running`, and never answered `stop`.
- **Decision (2026-12-23).** Once a `monitor.py` has been ended by a signal, the
  service kills what is left of its process group: within 0.25 s for a hold, at
  once for an acquisition outside one, before another session can start. The
  session then ends as any other: `idle`, `hold: null`, the run in `last_run`,
  a waiting `stop` answered `terminated`, a later one `not_running`. The rows
  not yet written are lost. The DUT loses its power as the PPK2's port closes
  (T3).
- **How.** `stopping.kill_orphans` watches the process's exit status, not
  asyncio's `wait()`, which also waits for the pipes to close. A normal end
  kills nothing, and neither does one by `SIGTERM`: the service's own goes to
  the whole group, where the timestamp sender may still be releasing its GPIO.
  Not covered: an outside `SIGTERM` to the `monitor.py` of an acquisition
  outside a hold, alone (a hold handles `SIGTERM` itself), and a service that
  shuts down before it has seen the exit.

**Bench (2026-12-23)**, a PPK2 in ampere-meter mode, the hold killed by
`SIGKILL` under a run. Before, on the x86_64 dev PC: `stop` without a reply in
12 s, `running`, both workers left. After, there and on `custom-22` with
PPS/PTP: `stop`, sent right after the kill, answered `terminated`, the workers
gone after 0.02 s, `idle`, a second `stop` `not_running`, and the next run
streaming 0.9 s (PPS/PTP: 2.7 s) after its start.

### A10 -- A run ends when its collector or its reader dies (2026-12-23)

- **Gap.** Two deaths with the queue's pipe full still hung a run for ever, a
  hold with the DUT powered.
  - *The collector's.* A1's check, `is_alive()`, still says True for an instant
    while the collector exits, and a collector can also die once the `None`
    sentinel is queued. Nobody reads the sentinel then: the queue's feeder
    thread stays blocked on the pipe, and the process's exit, or the hold's
    `join_thread()`, waits for it. 3 to 16 of 300 runs under load.
  - *The reader's.* Killed while its write waits for room, it leaves the queue's
    lock held, and half a chunk in the pipe if the chunk is larger than a page
    (the PicoScope's; the PPK2's 1 KiB reads go in whole): no sentinel can
    follow, and the collector waits for good. It happened every time, and is the
    likely out-of-memory case: a collector that falls behind fills the pipe, and
    the backlog grows in the reader's memory.
- **Decision (maintainer, 2026-12-23).** The run ends in every case, with status
  1 or an `error` in `ended`, as A3 and A7 say. When it is the reader that was
  killed, the rows of every chunk whole in the pipe are written; the backlog in
  its memory is lost with it.
- **How.** The collector's process sentinel replaces `is_alive()`, and the queue
  of a collector that failed is no longer waited for (`cancel_join_thread`).
  After a reader that failed, `stop_workers` queues no `None`: it closes the
  parent's writing end of the pipe, the last one, and `RunQueue.get` turns the
  end of the pipe, half a chunk before it or not, into the `None` the collectors
  end on. A run whose reader ends normally still ends on the sentinel, so it
  does not depend on every copy of the writing end being closed.
- **Rejected.** To give the collector 10 s once the pipe is empty, then terminate
  it: it lost what a `-f` file still buffered and the last averaged row, waited
  for nothing, and left a blocked thread in the hold.
- **Accepted.** Inside a hold, a collector that dies with the sentinel waiting for
  room leaves its feeder thread blocked, as A1 accepts for an abort during the
  drain. `RunQueue` and `stop_workers` use the queue's private `_writer`, which
  Python 3.12 to 3.14 have.

**Bench (2026-12-23)**, on the x86_64 dev PC, a PPK2 in ampere-meter mode
(`--no-pps-ptp -s 1000`), the collector stopped for 1 s, then the reader killed
and the collector resumed. Before, by `SIGKILL` or `SIGTERM`: still running 20 s
later, `process.pid` left. After: status 1 in 0.11 s, "the acquisition's reader
failed (exit code -9)" (or -15), nothing left, the next run complete. A collector
killed under the run or during `--stop`: status 1 in less than 0.1 s.

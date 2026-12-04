# ADR 0017 -- End a PPS/PTP acquisition that sees no PPS edge

Status: Accepted (maintainer, 2026-10-20); implemented 2026-10-20

## Context

In PPS/PTP mode each second is labelled from the PPS edges on D0 (ADR 0015):
without an edge, no row can be labelled. A PPS dead before the run has met the
bench three ways: the PPK2's logic port without its VCC reference (ADR 0013
A19), a PPS armed before `ptp4l` was SLAVE (A23), and the container recreated
after the host units that had armed it were stopped
(`docs/hardware-validation.md`, "A dead PPS"). Such a run:

- wrote no row; `status` said `running`, `data_lag_s` and `data_age_s` null;
- logged `no pps after 100050 samples` at ERROR on every chunk once 100 050
  samples had passed without an edge: about 380 lines a second on
  `wifi-sut-1` (A19: 30 231 in 80 s, about 1.3 MB of service log a minute),
  about 300 on `custom-22` (A23), with or without `-V`;
- ended as a success: a timed run at its `-t` with status 0, an untimed one on
  `stop` with `graceful`, one inside a hold with an `ended` event whose
  `error` was null. Nothing told a client.

A healthy start logs none of those lines since `fdcdc9e` (A24's nine starts,
first periods up to 91 437 samples; A23's 40 528). A19's starts logged about
290 each: a first edge about 0.1 s in, then 174 315 samples to the next, a
pattern not seen since and not explained. The longest gap without an edge seen
at a healthy start is about 1.85 s.

A PPS that stops mid-run and comes back is handled by the labeller: the long
period's rows are dropped (`missed PPS edge`) and the labels keep counting. No
PPS lost on the bench has come back by itself: each needed a re-arm or a
reboot.

## Decision (maintainer, 2026-10-20)

1. **Log the missing PPS once per second.** `PpsDetector` logs `no pps after
   <n> samples` once per expected period past its window, n = 100 050,
   200 050, ...; an edge starts the count over (`16d22ce`).
2. **End the run after 10 s without an edge**, at the start or mid-run. Once
   `NO_PPS_TIMEOUT_S` (10) seconds of samples pass without an edge, the
   collector logs `no PPS edge on D0 for 10 s: ending the acquisition`, closes
   its output (rows already written stay) and exits with `NO_PPS_EXIT_CODE`
   (2; 1 stays the generic failure) (`190024f`).
3. **Name the cause, keep the CLI's statuses.** monitor.py's path for a
   collector that ends under a running reader (ADR 0014 A3, A6) tears the run
   down; `_output_end` reports `the acquisition ended: no PPS edge on D0 for
   10 s (collector exit code 2)`. A standalone run exits 1, as for any other
   failure; inside a hold the `ended` event's `error` carries the text and the
   DUT stays powered.

The limit counts samples, not time: a collector behind real time (0.82 x at
full rate, A20) or a slow open (the PicoScope's 3.5 s) does not shorten it. A
gap of exactly 10 s is still a missed edge. The PicoScope's D0 goes through the
same collector; `--no-pps-ptp` is unchanged.

Alternatives: one line when the gap starts and one when the PPS returns
(nothing in the log while it lasts); end only when no edge comes within 10 s
of the start (a PPS lost mid-run would again run on silently); a distinct
monitor.py status (a new code in the CLI's contract, which the service only
logs).

## Consequences

- With no PPS, nine `no pps after` lines, then the end, about 10 s after the
  first sample, instead of 380 lines a second for as long as the run lasted.
- The service: a standalone run returns to `idle`, one inside a hold to
  `powering`, with no data and the reason in the service log, as a start that
  fails on the node does (`docs/service-protocol.md`). No protocol field
  changes; monitoring-viz sees the run end as it sees those.
- A PPS outage of more than 10 s mid-run ends the run, where its return would
  have resumed the labels with those seconds dropped.
- A run with its PPS is unchanged: the golden master (the `ampere` and
  `pps60` replays through `data_collector()`) is identical.
- Tests, default tier: `tests/test_decoders.py` (the log rate, its restart),
  `tests/test_pps_collector.py` (no edge from the start, a PPS lost mid-run, a
  gap of exactly the limit), `tests/test_monitor.py` (`TestNoPpsEdge`: a timed
  and an untimed standalone run on the real PPS/PTP collector) and
  `tests/test_monitor_hold.py` (a run inside a hold); 1133 passed, 26 skipped.

## Bench validation (2026-10-20)

On `custom-22` (CM4, PPK2 `E761E53F` in ampere-meter wiring), `190024f` synced
to the node. The container `monitoring-service` owned PTP (ptp4l SLAVE) and the
PPS throughout and was never stopped. Each run: `monitor.py` on the host,
PPS/PTP, `-t 30 -s 100 -V`.

| Run | PPS | Result |
|---|---|---|
| R1 | as found | status 0; 29 contiguous seconds of exactly 100 rows on the 10 ms grid; PPS periods 99 996 to 100 004 after the first, partial one; only the startup fault, no `no pps after` |
| R2 | the PHC's periodic output off: `docker exec monitoring-service /opt/monitoring/bin/testptp -d /dev/ptp0 -p 0` | status 1, 10.8 s after launch; no row; `no pps after` 100 050 to 900 050 (nine lines), the collector's end line, then `the acquisition ended: no PPS edge on D0 for 10 s (collector exit code 2)`; no `process.pid`, no process left |
| R3 | re-armed with ptp4l SLAVE: `testptp -d /dev/ptp0 -p 1000000000` | status 0; as R1, periods 99 997 to 100 002 |

The re-arm alone revived the PPS: the container was not restarted. The
node's before and after snapshots differ only in timestamps, our own files
and the PPK2's USB device number.

Not benched: a run inside a hold (the node's service is the container's image,
older than ADR 0013) and the PicoScope; both take the same paths, covered by
the tests above.

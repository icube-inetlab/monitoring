# ADR 0017 -- End a PPS/PTP acquisition that sees no PPS edge

Status: Accepted (maintainer, 2026-10-20); implemented 2026-10-20; amendment 1
(maintainer, 2026-12-16)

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
period's rows are dropped (`missed PPS edge`) and the labels keep counting
(since ADR 0015's amendment 5, a period spanning a single missed edge is
written as two seconds instead). No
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

## Amendment 1 (maintainer, 2026-12-16): end a run whose labels never anchor

A run can see its PPS edges and still write nothing. Without an on-time Unix
time frame on D1 the labeller never anchors (ADR 0015) and closes every period
unlabelled. On 2026-12-13, `custom-23`'s first PPS/PTP run after about
2 h 50 min with its PPK2 idle detected its 20 PPS edges but accepted no Unix
time (its frames failed to decode or decoded to values not on time): no row,
and exit 0 at `-t` (`docs/hardware-validation.md`, "The first open of an idle
PPK2"). A run without a timestamp sender, with D1 unwired, or whose frames are
read too late to be on time would end the same way: as a success, as a run
without PPS did before this decision.

1. **End the run after 10 s without an anchor.** The collector counts the
   samples it reads while the labels hold no anchor: none taken yet, or the
   anchor dropped because its own period was off its length (ADR 0015,
   amendment 4). It checks after each chunk's frames, and any anchor taken, a
   frame before the first PPS edge included, starts the count over. Once more
   than `NO_UNIX_TIME_TIMEOUT_S` (10) seconds of samples have passed, it logs
   `no on-time Unix time on D1 for 10 s: ending the acquisition`, closes its
   output (rows already written stay) and exits with `NO_UNIX_TIME_EXIT_CODE`
   (3). A D1 lost after the anchor changes nothing: the labels go on counting
   from the PPS edges.
2. **Name the cause.** monitor.py reports `the acquisition ended: no on-time
   Unix time on D1 for 10 s (collector exit code 3)`. As for code 2, a
   standalone run exits 1; inside a hold the `ended` event's `error` carries
   the text and the DUT stays powered; the service returns to `idle`, or to
   `powering` inside a hold.

The limit counts samples, as the no-PPS one does. The maintainer first chose
10 PPS periods; the review of that rule found two faults, and the maintainer
moved to samples. A D0 that misfires reports an edge in every chunk that holds
a high sample, once more than 13 samples have passed since the last edge, so
10 periods could pass in about 30 ms. And an on-time frame that anchored in
the ninth period, whose period was then off its length, would have ended the
run at once, blaming a valid frame.

A run without any PPS edge reaches both limits in the same chunk and ends with
code 2, the no-PPS check coming first; with on-time frames, a pre-edge anchor
held, it ends with code 2 too. The count goes by whole reads, so the end comes
within one read of the limit (256 samples for the PPK2, about 4 900 for a
PicoScope). A run that ends at `-t` before reaching either limit ends as
before: with no row and exit 0 if it never anchored, as can a PicoScope run
whose 3.5 s open leaves less than 10 s of samples within `-t`. A first on-time
frame completed after the read that crosses the limit used to anchor the run
and let it write its later seconds; the run has ended by then. On the
benches a healthy start anchors within its first seconds (ADR 0026's bench
runs wrote 18 or 19 seconds of a 20 s run). `--no-pps-ptp` and the records
drivers are unchanged, and so is a run whose labels anchor in time: the golden
master is identical.

Bench (2026-12-16, `custom-22` and `custom-23`, the code of `9080231` synced
to each node's checkout): healthy starts ended as before, with no code-3 end.
PPS/PTP runs of 20 s at `-s 100` wrote 1900 and 1800 rows (100 per second)
and of 30 s at full rate 2 800 002 and 2 800 013 rows, exit status 0. The
first PPS/PTP run after about 3 h idle saw no PPS edge on either node and
ended with code 2, `the acquisition ended: no PPS edge on D0 for 10 s
(collector exit code 2)`, exit status 1: the first-open pitfall of
[hardware-validation.md](../hardware-validation.md). No bench run reached
the no-anchor limit; the tests cover it.

# ADR 0009 -- Keep the increment-only timestamp correction; warn on likely drift

Status: Superseded by [ADR 0015](0015-label-seconds-from-the-pps-count.md)
(labels from the PPS count, resync on three agreeing on-time frames;
implemented 2026-10-19)

## Context

In PPS/PTP mode the timestamp series is anchored by the first validated Unix
decode (ADR 0005) and then advanced one second at a time. On every subsequent
decode, `data_collector()` compares the decoded value to `epoch + 1`:

- if it equals `epoch + 1`, the anchor advances to it;
- otherwise the decode is treated as untrustworthy and the anchor is simply
  incremented (`epoch += 1`).

This **increment-only** correction only ever moves the anchor forward by one and
never re-questions it. A review raised the question of whether it should instead
**resync** to the decoded value on a genuine multi-second gap (e.g. a burst of
missed PPS beats), which increment-only never recovers from -- the series would
stay permanently offset by the size of the gap.

The catch is telling the two causes of a non-sequential decode apart:

- a **genuine gap** -- the anchor has fallen behind true time; the decode is
  correct and an independent PTP-disciplined clock confirms it;
- a **corrupt frame** -- a bit-flip in the RS232 frame on D1. Increment-only is
  *robust* to this: the next clean second decodes as `epoch + 1` and the series
  self-corrects, off by at most one second transiently.

A naive resync inverts that robustness: a corruption whose value happens to land
near the real time would be trusted and would inject a **permanent** drift that
increment-only would have absorbed. The plausibility window cannot fully separate
a small-offset corruption from a real gap.

## Decision

**Keep the increment-only correction unchanged** -- it favours robustness against
frame corruption, which matches the project's accuracy-first priority. Do **not**
resync the anchor from a single non-sequential decode.

Add **observability only**: when a non-sequential decode still matches the local
PTP clock within a tight window (`DRIFT_WARNING_SKEW_S = 2 s`), log a
`possible timestamp drift` warning before applying the usual increment. A decode
that matches the wall clock but disagrees with `epoch + 1` is the signature of a
genuine drift (the clock confirms the value; the anchor does not), whereas a
corrupt decode sits far from the wall clock and raises no such warning. The
window is tighter than the 15 s anchor skew (ADR 0005) because a running stream
is already time-disciplined.

## Consequences

- **No behaviour change**: output timestamps are identical; only an extra warning
  log is emitted in the drift case. Covered by hardware-free tests in
  `tests/test_pps_collector.py` (a clock-confirmed non-sequential decode warns but
  still increments; a corrupt-like `+5` jump increments with no warning).
- Genuine multi-second gaps are now **visible** to operators (a logged warning)
  instead of silent, without risking a corruption-induced permanent drift.
- Automatic resync is **explicitly deferred**. A safe version would need
  confirmation across several agreeing clock-checked decodes (a two-strike scheme)
  rather than trusting one; it is out of scope until drift is observed on the
  bench frequently enough to justify the added state and risk.
- This refines ADR 0005: the "increment-only, never re-questioned" correction is
  retained by design, now with a drift-detection warning layered on top.

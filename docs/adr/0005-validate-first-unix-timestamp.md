# ADR 0005 -- Validate the first decoded Unix time against the local clock

Status: Accepted, revised by [ADR 0015](0015-label-seconds-from-the-pps-count.md)
(the first-frame gate moved to the read time, about 1 s; implemented
2026-10-19)

## Context

In PPS/PTP mode the timestamp series is **anchored** by the first successfully
decoded Unix time. Subsequent seconds are expected to be `previous + 1`; if a
later decode disagrees it is corrected by incrementing the anchor. This means the
correction logic only ever moves the anchor *forward* and never re-questions it.

On the bench, the serialized time on D1 was observed to decode incorrectly on the
**first** frame in roughly half of the runs (e.g. a value like 4160749567). Because
the first decode anchors everything, a corrupt anchor produced timestamps that
were sequential but **entirely wrong**, while every correct later decode was
rejected as "inconsistent".

## Decision

Before anchoring, validate the first decoded value against the **local
PTP-disciplined clock**: accept it only if it is within `FIRST_TIMESTAMP_MAX_SKEW_S`
(15 s) of `int(time.time())`. An implausible first value is logged and ignored,
and the collector keeps waiting for a valid first decode. Once anchored, the
existing `t+1` sequential correction is unchanged.

## Consequences

- A single corrupt first frame can no longer poison the entire series; the anchor
  is trustworthy because it is cross-checked against an independent, accurate
  clock.
- This relies on the host clock being PTP-disciplined (the normal deployment).
  The 15 s window tolerates normal skew while rejecting gross corruption.
- Validated on the bench: correct anchors accepted, an aberrant first decode
  rejected. The check is in `data_collector()` and covered by the `rpi4` tier.

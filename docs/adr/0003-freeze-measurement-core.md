# ADR 0003 -- Freeze the measurement core; optimize only the output path

Status: Accepted, amended by [ADR 0010](0010-bind-decode-constants-per-buffer.md)
and [ADR 0026](0026-spread-each-pps-period-over-its-second.md)

> **Amendment (ADR 0010).** The arithmetic below is still frozen. What ADR 0010
> relaxes is the rule that *nothing* in those functions may change: obtaining the
> inputs to the arithmetic differently (binding immutable lookups once per buffer
> rather than once per sample) is now allowed, provided the golden-master test
> proves the output bit-identical. The "residual ~1.7x real time" recorded below
> was measured before that change.

> **Amendment (ADR 0026).** The output path's rows change on purpose: each
> PPS period's samples are spread over its second instead of placed on a fixed
> grid. The golden master was regenerated for that decision; the frozen core
> and the rule for the output path's optimizations are unchanged.

## Context

Measurement accuracy is the project's first priority. The current values come
from the driver's ADC-to-current conversion (`get_adc_result`: calibration
modifiers + spike filtering) and the raw parsing in `get_samples` /
`digital_channels` / `_convert_source_voltage`. This arithmetic is floating-point
and order-sensitive: any change (reordering, vectorization, different rounding)
can shift the measured values.

At the same time, full-rate processing was too slow (~5× real time), creating a
backlog and leaving processes running past the requested duration. Profiling
showed the cost was in the **output path** (averaging into ~100k buckets and
writing ~100k lines/second), not in the per-sample decode.

## Decision

Treat the measurement core as **frozen**: `get_adc_result`,
`_convert_source_voltage`, `get_samples`, `digital_channels` keep their arithmetic
**byte-for-byte identical**. Cleanups there are limited to comments, local names
and type annotations.

Optimize only the **output path**, and only with changes proven to produce
**identical output**:
- skip `statistics.mean` for single-element buckets (`mean([x]) == x` exactly);
- guard the per-second debug line behind `logger.isEnabledFor(DEBUG)`;
- write each second's CSV rows in a single `write` call.

Any change touching the core (e.g. a future ADC micro-optimization) must be
validated by a **golden-master** equivalence test: capture real raw buffers,
record the outputs, replay them after the change and assert byte-identical
results.

## Consequences

- Measurement results are preserved across all refactors and the driver cleanup;
  this was verified by golden-master replay (10240 samples identical).
- Full-rate throughput improved from ~5× to ~1.7× real time. The residual ~1.7×
  is the per-sample ADC conversion, left un-vectorized **on purpose** -- vectorizing
  it (e.g. numpy) would change the float arithmetic and is therefore out of scope
  unless equivalence is proven. A possible non-arithmetic micro-optimization is
  recorded as open work.
- New contributors must not "simplify" the averaging fast-paths or the core
  without re-proving equivalence.

# ADR 0010 -- Allow non-arithmetic optimization of the decode path, gated by a golden master

Status: Accepted

Amends [ADR 0003](0003-freeze-measurement-core.md) (which stands: the arithmetic
itself is still frozen).

## Context

ADR 0003 froze `get_adc_result`, `_convert_source_voltage`, `get_samples` and
`digital_channels`, allowing only comment, local-name and annotation changes. It
recorded a residual cost of "~1.7x real time" at full rate and left the
per-sample decode un-vectorized on purpose.

That residual has since become a user-visible defect rather than an internal
note. A consumer streaming from the service (`monitoring-viz`) reported a plot
lagging further and further behind, in bursts. Measuring the collector on the
CM4 bench showed the cause is not the streaming path at all:

| Output rate | Collector speed (before) |
|---|---|
| 1000 S/s | 0.86x real time |
| 10000 S/s | 0.60x real time |
| 100000 S/s | 0.76x real time |

Below 1.0x the queue between `reader` and `data_collector` grows without bound,
the delivered timeline falls behind wall clock by an amount proportional to run
length, and `stop` has to drain that backlog before it can reply. Two other
changes (`exact_mean` in the output path, and a stop path that waits on drain
progress) fixed the data loss and the reporting, but not the underlying deficit:
`get_samples` alone was **885 ms of CPU per second of acquired data**, 74-80% of
the whole budget. No amount of output-path work can fix that; ADR 0003's letter
forbids touching it.

Profiling showed that most of that time is not arithmetic. Per raw sample, i.e.
100 000 times per second, the code performed:

- 14 dict lookups to fetch 7 calibration terms (`self.modifiers["O"][range]`, …),
- a `str()` conversion of the range index, used only to key those dicts,
- 3 `_get_masked_value` method calls, each with 2 dict lookups,
- repeated `self.` attribute reads for immutable values.

None of that participates in the result. All of it is re-derived, unchanged, for
every sample.

## Decision

Relax ADR 0003 as follows.

**Still frozen:** the arithmetic. Same operations, same operand order, same
rounding. `_convert_source_voltage`, `digital_channels` and the ADC formula and
spike filter of `get_adc_result` are unchanged expressions.

**Now allowed:** changing *how the inputs to that arithmetic are obtained*, when
it does not change the values -- binding immutable lookups once per buffer instead
of once per sample, inlining a field extraction, aliasing a bound method.

**Mandatory gate:** any such change must be proven by the golden-master test
(`tests/test_golden_master.py`) on **both** fixtures, plus the bench tiers. The
golden master is no longer optional or manual: it replays recorded PPK2 buffers
and pins `get_samples` / `digital_channels` output *bit for bit* (digest over
`repr()` of every float), and the emitted measurement lines separately.

**Still out of scope:** vectorization (numpy), reassociating the float
expressions, or any change that alters a value. Those remain forbidden without a
new decision.

## Consequences

The decode path now binds its constants once per buffer (`_decode_context`), and
the calibration terms are read into a per-range tuple (`_range_modifiers`)
instead of being looked up term by term per sample. `get_adc_result` keeps its
signature and behaviour and delegates to `_adc_result`, which holds the
arithmetic in one place.

Measured on the CM4, replaying the real bench capture:

| Output rate | Before | After |
|---|---|---|
| 1000 S/s | 0.86x | **1.20x** |
| 10000 S/s | 0.60x | **1.08x** |
| 100000 S/s | 0.76x | **0.96x** |

End to end against the service, a 30 s run at 1000 S/s now streams at **1.000x**
real time with `data_lag_s` at 0.18 s and a `stop` that replies in 0.25 s with no
backlog at all (it was 0.85x, and a 20 s run took 3.39 s to stop).

Two consequences worth recording:

- **The gate immediately earned its keep.** Removing the `str()` conversion left
  a `current_range == "4"` comparison in the spike filter that had silently
  become false, disabling the range-4 rolling average. The golden master caught
  it on the synthetic fixture; the real bench capture did not, because the bench
  DUT draws a steady current and never changes measurement range. A fixture that
  forces all five ranges is therefore part of the gate, not a nicety.
- **Full rate is still marginally below real time** (0.96x replayed, 0.912x live).
  The remaining cost there is the output path -- ~294 ms/s formatting 100 000
  rows -- not the decode. A long full-rate acquisition still accumulates a
  backlog, six times slower than before; the advice to prefer a reduced
  `--samples` for long sessions stands.

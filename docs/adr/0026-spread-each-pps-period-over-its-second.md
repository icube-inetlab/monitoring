# ADR 0026 -- Spread each PPS period's samples over its second (amends 0003, 0013)

Status: Accepted (maintainer, 2026-12-12); implemented 2026-12-12 (`2ae6070`);
bench-validated on `custom-22` and `custom-23` (below)

## Context

In PPS/PTP mode the PPS edges on D0 bound each second, and each PPS period is
written under its Unix second (ADR 0015). `average_second_rows` turned the
period's N samples into rows `<label>.<offset_us> ; <current_mA>`, with the
offsets on a fixed grid:

- **N up to `-s`** (at full rate, N up to 100 000): one row per sample, sample
  j at `j * (1 000 000 // N)` = 10 j us. A period of N < 100 000 samples ended
  early: a 99 998-sample second's last row was at `.999970`, 30 us before the
  next second's `.000000` instead of one sample. Sample j was stamped
  `j * 10^6 / N - 10 j` us before its position, 20 us at the end of that
  second.
- **N above `-s`** (at full rate, N > 100 000): `split_list` cut the period into
  `-s` buckets and gave the extra samples to the first ones, bucket i at
  `i * (1 000 000 // -s)`. At full rate the first N - 100 000 rows were
  two-sample means, and each later row held a sample N - 100 000 places
  further on: for 100 003 samples, row 3 held sample 6, taken 60 us into the
  second, and was stamped 30 us; the error shrank to nothing at the end of the
  second. At a reduced rate the bucket boundaries drifted the same way, by up
  to N mod `-s` samples.

Each device counts its samples on its own clock. A PPS period holds 99 996 to
100 004 samples on the PPK2 benches in steady state (ADR 0013, 2.6), 99 997 to
100 003 in the golden master's captures, and the count differs from node to
node and from second to second. So nearly every written second carried an
error of up to 20-40 us, more than the +/-10 us that timing comparisons across
nodes need. The grid also gave two nodes' rows shared timestamps for samples
taken at different instants: with 99 997 and 100 003 samples in a second, both
nodes wrote a row at `.000100`, the first node's sample 10, taken at 100 us,
and the second's sample 13, taken at 130 us.

ADR 0013 A8 recorded the full-rate rule as a maintainer decision ("one row per
sample, at most 100 000; the output path is unchanged"), and ADR 0003 allows
only identical-output changes to the output path. This decision changes the
output on purpose.

## Decision

The PPS edges are the source of truth for the second boundaries, and the N
samples between two edges are spread over that second: they are taken as
evenly spaced on the device's clock, sample j lying j / N of the way through
it.

1. **Full rate** (`-s 100000`), and any period that holds no more samples than
   `-s`: one row per sample, N rows, none merged, no gap. Sample j is at
   `j * 10^6 / N` us, rounded half up.
2. **Reduced rate R below N**: R buckets, bucket i holding samples
   `floor(i N / R)` up to `floor((i + 1) N / R) - 1`. Their sizes differ by at
   most one sample, and the longer ones are spread evenly over the second
   instead of gathered at its start. Each row is its bucket's mean, stamped at
   the bucket's first sample: `floor(i N / R) * 10^6 / N` us, rounded half up.
3. **Rounding**: half up, in integers, `(2 * s * 10^6 + N) // (2 * N)` for
   sample s: exact and within 0.5 us of the sample's position. The rows of a
   second start at `.000000`, strictly increase and stay below the next
   second (for any period of up to 10^6 samples).
4. A period of exactly 100 000 samples gives the previous output byte for
   byte at full rate (the 10 us grid) and at every R that divides 100 000 (the
   `10^6 / R` grid). At another R its rows change too: the old buckets were
   front-loaded and the old grid was `i * (10^6 // R)`.
5. Unchanged: the labels, the anchoring, the resync and the dropped periods
   (ADR 0015 and its amendments), the row format, the value of a one-sample
   row, the bucket mean (`exact_mean`), the `not enough samples` warning, and
   `--no-pps-ptp` mode (ADR 0008), whose rows keep their system-time
   timeline. The PicoScope goes through the same collector (ADR 0013, 2.1) and
   gets the same rule.
6. `split_list` has no caller left and is removed.

## Consequences

- **Rows per period.** A written PPS period gives N rows at full rate, 99 500
  to 100 500 (ADR 0015, amendment 4), and min(R, N) at a reduced rate R, as
  before. A Unix second can still hold two periods' rows after a resync by -1
  (amendment 4's "not handled"). A consumer that needs to know it has every
  row compares its count with the run's `rows` (the `stop` reply, `status`'s
  `last_run`; ADR 0018), not with 100 000 a second.
- **Offsets.** They leave the 10 us grid whenever N != 100 000. At a reduced
  rate a row's first sample lies on the grid point `i * 10^6 / R` or less than
  one sample (10.05 us at most) before it; for an R that divides 10^6 the
  row's offset is 0 to 10 us before the grid point. V1's check
  (`docs/hardware-validation.md`) allows that.
- **Across nodes.** Two nodes' rows share timestamps when both periods hold the
  same number of samples, not otherwise: at full rate, pair them by nearest
  instant within half a sample (5 us); at a reduced rate, by second and row
  index (row i covers the same fraction of the second on every node, its first
  sample less than one sample before `i * 10^6 / R`), not by equal timestamps.
  `monitoring-viz-rs`'s bench table joins nodes on equal whole-microsecond
  timestamps: its maintainers get a handoff request.
- **What stays within a sample.** A real PPS edge falls anywhere in the 10 us
  before the period's first sample, so `.000000` is 0 to 10 us after the true
  edge, as before. The spread assumes a constant sample rate within each
  second; the device's clock rate changes far too slowly for that to matter.
  A period that amendment 4 writes after a spurious edge within 500 samples of
  a real one starts at that edge, up to 5 ms late, as before; its rows are now
  spread over the whole second, so that error shrinks to nothing at its end.
- **Reduced-rate values.** A row still averages N / R samples (+/- 1), but
  when N mod R != 0 the samples in each bucket change, and so do the means.
- **Golden master.** The `collector` digests change: both captures hold periods
  of N != 100 000. The `fixtures` digests, which feed exact 100 000-sample
  windows at rates that divide 100 000, do not. They were regenerated with
  `tests/tools/make_golden.py --force` for this decision, after both captures
  were replayed through the previous and the new code at R = 1, 3, 7, 100,
  1000, 10 000, 99 999 and 100 000: the same labels at every R, every
  100 000-sample period unchanged at the R that divide 100 000, every row as
  rules 1-3 give.
- **Cost.** One integer division per full-rate row, and no more merging. On
  `custom-22` (CM4), building one second's full-rate rows took 71-75 ms for a
  period of up to 100 000 samples and 231-239 ms for a longer one (the
  `split_list` path); it now takes 95-105 ms for either. The benches give
  periods above 100 000 samples in 40-60 % of their seconds, so the average
  cost per second goes down. `tests/tools/bench_collector_throughput.py`, which
  feeds exact 100 000-sample windows, shows only the other side: 983 to
  1036 ms of collector CPU per second of data at full rate on the same node
  (+5 %); reduced rates are unchanged.
- **A dropped long period.** A period of up to 10^6 samples (a PPS missing for
  up to 10 s, ADR 0017) is spread like any other before the labeller drops it:
  about 10^6 rows built and discarded, where `split_list` built 100 000.

## Bench check (2026-12-12)

V1 on `custom-22` and `custom-23` (CM4, PPK2 in ampere-meter mode, host PTP
units), run from a checkout beside the idle service container, with
`2ae6070`'s collector, after the same runs on `3226282`:

- Default tier on arm64, the modules this decision touches (collector,
  decoders, golden master, `--no-pps-ptp`, PicoScope pipeline): 446 passed,
  1 skipped on each node; device tier, ampere-safe: 5 passed, 2 skipped;
  `--check` names each PPK2; `--no-pps-ptp -s 1000`: rows 1 ms apart.
- PPS/PTP, 30 s at full rate and 20 s at `-s 100` and `-s 1000` on each node:
  contiguous, strictly increasing seconds (28 and 29 at full rate, 18 or 19
  at the reduced rates), PPS periods of 99 997 to 100 003 samples. At full
  rate each second held exactly its period's N rows (99 998 to 100 002), each
  offset `j * 10^6 / N` rounded half up, the last at `.999990`. At the reduced
  rates each second held exactly `-s` rows, each 0 to 10 us before its grid
  point. The only timestamp faults were at startup (`unable to find first
  unix time`, `Ignoring first Unix time`), as in the runs on `3226282`.
- The runs on `3226282` met the previous rule exactly: 99 998 and 99 999 rows
  for the short periods, 100 000 for the others, all on the 10 us grid.

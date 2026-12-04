# ADR 0008 -- Selectable sampling rate in `--no-pps-ptp` mode

Status: Accepted

## Context

`monitor.py -s/--samples` (1–100000, default 100000) selects the number of
output rows per second. The two collectors treat it differently:

- **PPS/PTP mode** (`data_collector`): averages each PPS-delimited second into
  `-s` buckets via `average_second_rows()` (`data_collector/data_collector.py`),
  producing `-s` timestamped rows/second.
- **`--no-pps-ptp` mode** (`data_collector_noptp`): **accepts `samples_per_sec`
  but ignores it** -- it emits *every* raw sample at the fixed full rate (10 µs
  spacing, `SAMPLE_INTERVAL_US`), stamped on a continuous system-time timeline
  (`first_timestamp + index * interval`). See
  `data_collector/data_collector.py:301-306`.

So `monitor.py -s 100 --no-pps-ptp` still emits ~100 000 rows/s. The help text and
docs currently state this ("`--samples` is ignored / always full rate"). The
full-rate output is large (~4.3 MB for 2 s) and often heavier than needed when a
user only wants a light, lower-rate CSV without the PPS/PTP wiring.

## Decision

Make `-s` effective in `--no-pps-ptp` mode by **decimate-averaging** the full-rate
stream down to `samples_per_sec` rows/second, keeping the existing continuous
system-time timeline for timestamps.

- Decimation factor `D = max(1, round(PPK2_SAMPLE_RATE_HZ / samples_per_sec))`
  (e.g. 1000 raw samples → 1 row for `-s 100`). Each output row = mean of `D`
  consecutive raw samples (µA → mA), timestamped at the bucket's **first** sample
  time (`first_timestamp + bucket_start_index * interval`). First-sample stamping
  matches the PPS-mode convention: `average_second_rows` places bucket *i* at
  offset `i * (1 s / samples_per_sec)`, i.e. the bucket start.
- `-s 100000` (`D = 1`) keeps the historical per-sample output path as a distinct
  branch, so the full-rate output stays **byte-for-byte identical** by
  construction; the single-element fast path of `average_second_rows`
  (`bucket[0]` instead of `mean`) is reused for the final one-sample flush.

## Consequences / constraints

- **Byte-identical full-rate path (golden rule).** With `D = 1` the output must be
  unchanged. Prove it with a golden master (replay a real captured buffer
  before/after) and assert it in a test. The frozen measurement core
  (`ppk2/ppk2.py`) is untouched.
- **Cross-chunk carry-over (main risk).** A `D`-sample bucket straddles `q.get()`
  chunk boundaries, so the collector carries the partial bucket (samples + start
  index) between loop iterations -- the same class of stateful handling as the
  decoders. Get this wrong and buckets misalign at chunk edges.
- **Warm-up interaction.** `NOPTP_WARMUP_S` skips the first samples while keeping
  the global index continuous; buckets are built from **kept** samples only and
  start at the first kept sample, on the absolute timeline.
- **End-of-stream.** The final partial bucket is **flushed** as one averaged row
  (the tail of the acquisition is kept, not dropped).
- **Non-divisor rates** (e.g. `-s 3`, `-s 30000`): integer `D` via `round()`; the
  effective rate (`PPK2_SAMPLE_RATE_HZ / D`) is logged when it differs from the
  request. PPS-mode behaviour is unchanged.
- **Docs/tests.** "`--samples` ignored" removed from the `-npps` help
  (`monitor.py`), README, `tests/README.md`, and `documentation/monitoring_FR.md`.
  The reduced-rate `rpi4` assertions gained a PPS-grid alignment check, since row
  count alone no longer distinguishes PPS mode from the `--no-pps-ptp` fallback.
- The socket/streaming sink (service mode) benefits identically (lower line rate).

## Validation plan

- **Unit tests** (default tier): `D = 1` byte-identical to the current raw output
  on a fixed synthetic buffer; correct averaged values for `D = 1000`/`100` on
  known inputs; a bucket straddling two chunks; warm-up + bucketing; final
  partial-bucket flush; a non-divisor rate.
- **Bench** (CM4 `rpi4B-2` over SSH, ampere-meter only):
  `acquire --no-pps-ptp -s 100` → ~100 rows/s, continuous timeline, plausible
  ~mA; and confirm `-s 100000 --no-pps-ptp` matches a pre-change capture
  byte-for-byte.

# ADR 0015 -- Label each second from the PPS count, judge frames by their read time (revises 0005, supersedes 0009)

Status: Accepted (2026-10-16); implemented 2026-10-19 (`e72eb26`), with the
amendments below

## Context

In PPS/PTP mode `data_collector()` labels each PPS period with `epoch`, and
advances `epoch` only when a frame decodes from D1
([ADR 0001](0001-timestamping-via-ppk2-digital-channels.md)): to the decoded
value when it equals `epoch + 1`, by one otherwise
([ADR 0009](0009-keep-increment-only-timestamp-correction.md)). The first
frame anchors the series if it lies within 15 s of the clock
([ADR 0005](0005-validate-first-unix-timestamp.md)), and a non-sequential
decode within 2 s of the clock logs `possible timestamp drift` (ADR 0009).
Both checks read the clock when the collector processes the chunk.

ADR 0013 A20 and A21 found three faults on `wifi-sut-1`:

- **A frameless period keeps the previous label.** When the sender skipped a
  second (its log write blocked on the SD card, A21), one period decoded no
  frame. Two periods went under one label, a second of 200 000 rows, and
  every later row was labelled a second early, with a `corrected value: time
  inconsistency` each second to the run's end.
- **A late first frame anchors the run.** R1's first frame started 1.85 s
  late and decoded in the next period. The 15 s gate accepted it, and the
  whole run was labelled two seconds early.
- **The clock is read at processing time.** At full rate the collector runs
  at about 0.82 x real time, tens of seconds behind by a run's end (A20). Its
  drift check missed a real drift (A20) and passed a frame with two bit
  errors (A21). A corruption of one second always falls inside its 2 s
  window.

The sender is fixed (`e38b32d`, its bench pending): it never writes its log
on the frame's path, sends the second it slept to, and sends no frame that
would start more than 0.5 s after its second. A frameless period can still
happen (a late wake-up), and the collector must label it right. ADR 0009
deferred a resync until "confirmation across several agreeing clock-checked
decodes" was justified; A20 and A21 justify it.

## Decision

Labels come from the PPS count. Frames only anchor and check them, and every
clock comparison uses the time the reader read the chunk.

1. **Read time in PPS mode.** The reader pairs each read with the system time
   taken just before it, `(raw, t)`, as it already does in `--no-pps-ptp`
   mode: one queue item format for both modes. The raw bytes and their decode
   do not change.
2. **On time.** A frame is on time when the chunk that completed it was read
   during the second it carries: `int(t) == value`. A frame takes 318 ms and
   starts at most 0.5 s after its second, so it completes by about 0.82 s; a
   PPK2 read follows its samples by milliseconds. The PicoScope's read
   latency is measured at its next bench, and this window is amended only if
   it needs slack.
3. **Anchor.** The first on-time frame anchors the series: its period gets its
   value. This replaces ADR 0005's 15 s gate at processing time by a gate of
   about a second on read time. A frame that is not on time (late, corrupt, a
   previous run's leftover) never anchors, whatever its value.
4. **Labels.** Each later PPS period gets `anchor + round(n / 100 000)`, `n`
   being the samples from the anchor period's opening edge to this period's
   opening edge. A frameless period gets its label like any other. A period
   of about two nominal ones (a missed PPS edge) advances the label by two,
   and its rows are dropped, with an error naming both labels: no edge marks
   the second inside it. Amendment 5 writes a single missed edge's period as
   two seconds. Amendment 6 moves the label by each written period's own
   seconds, and counts `n` from the closing edge of the last period written.
5. **Frames judged against their period.** After the anchor, each decode in
   period P is one of:
   - equal to P's label: it confirms it (today's `UNIX time (IN)` line);
   - equal to P's label minus one: a late frame, warned and ignored;
   - a second frame in P: warned and ignored;
   - anything else, or a deserialize error: a mismatch, logged as an error
     and counted; the labels do not move.

   A frameless period is warned, with its label.
6. **Resync.** Three consecutive periods whose frames are all on time and all
   differ from their labels by the same offset `d` move the labels by `d` from
   the next period on, with a warning naming `d` and the first relabelled
   second. Any other period in between restarts the count: a frameless
   period, a late or duplicate frame, a mismatch, or an on-time frame with
   another offset. Rows already emitted keep their labels. One corrupt frame
   cannot do it: it would take three corruptions agreeing on one offset, each
   on time.
7. **Drift check.** ADR 0009's `possible timestamp drift` warning goes: an
   on-time frame that disagrees with its label is that drift, now judged on
   read time and acted on by item 6.

Rows keep their format (`<label>.<offset_us> ; <mA>`) and their averaging
(`average_second_rows`). This ADR revises ADR 0005 (the first-frame gate) and
supersedes ADR 0009 (labels no longer advance on frames; a resync replaces
increment-only).

## Consequences

- **Normal runs unchanged.** With every frame on time and every period
  nominal, the labels are today's (the anchor, then one more per period), and
  the emitted rows byte-identical. A collector-level golden master proves it:
  a real PPS/PTP capture (raw chunks and their read times) replayed through
  `data_collector()` before and after. Today's golden master pins only the
  averaging and the formatting, under a fixed epoch. Its fixture: first the
  `ampere` capture (4 PPS edges and D1 frames, about 3 whole seconds) with
  read times derived from its edges; then a longer real capture with its read
  times (about 60 s), taken at the collector's bench.
- **Fault fixtures**, hardware-free: a frameless period, a late frame, a late
  first frame, a missed PPS edge, a corrupt frame, a resync, a first frame
  left over from a previous run.
- **Logs.** `corrected value: time inconsistency` and `possible timestamp
  drift` disappear; new lines name frameless periods, late and duplicate
  frames, mismatches and resyncs. `docs/hardware-validation.md` ("Checking
  the output", Pitfalls) changes with them. The rows and the service protocol
  do not change.
- **The queue item** in PPS mode becomes `(raw, t)`: the reader, the
  collector and the tests that feed it (`tests/test_pps_collector.py`, the
  PicoScope pipeline tests, `tests/tools/`) change together. The frozen core
  (`ppk2/ppk2.py`, ADR 0003) is not touched.
- **Leftover samples** (a run inside a hold can start on the previous run's
  samples): a stale second can no longer anchor a run, whatever its age.
- **Bench**: A21's R1 conditions and a rerun of A20's F1 on `wifi-sut-1`,
  each run labelled clean from its first row to its last.

## The draft's open points (maintainer, 2026-10-16)

1. A double period: its rows are dropped, with an error (not split).
   Amended by amendment 5: a single missed edge is split.
2. The on-time window: exactly `int(t) == value`; the PicoScope's latency is
   measured before any slack is added.
3. The golden master's fixture: derived read times now, a real capture with
   read times at the collector's bench.
4. The resync's count: any other period in between restarts it.

## Amendments (2026-10-19, implementation)

Decided with the maintainer before the code:

1. **A frame before the first PPS edge.** It anchors when on time, but the
   partial period it completes in has no edge to start its offsets from (the
   old code wrote it with its offsets spread over a whole second): that period
   is not written, and the first edge opens the frame's second plus one. Neither
   golden-master capture anchors there.
2. **A frame equal to its label minus one** is late only when it is not on
   time. On time, it says the labels are a second ahead: a mismatch with offset
   -1, which counts toward the resync.
3. **A spurious short period** (an extra edge splitting a second) gets no new
   handling: the cumulative count keeps every later label right; the split
   second goes out as computed, one label possibly twice (open). Superseded
   by amendment 4.

Measured: a PPK2 read starts 0.7 to 3.9 ms (median 1.8 ms) after its chunk's
last sample (the `pps60` capture below, `wifi-sut-1`), well inside item 2's
window.

The labels live in `SecondLabeller` (`data_collector/decoders.py`); the
collector calls it at each frame and each PPS edge. Its log lines:

| Line | Level | Meaning |
|------|-------|---------|
| `FIRST Unix time found: <s>` | INFO | the anchor (`(before the first PPS edge: ...)` for amendment 1) |
| `Ignoring first Unix time <v> read at <t>: not on time; ...` | WARNING | a first frame that is late, corrupt or a leftover |
| `unable to find first unix time after <n> seconds, ...` | ERROR | a first frame that does not deserialize |
| `UNIX time (IN): <s>` | INFO | a frame confirming its period |
| `second <s>: no Unix time frame` | WARNING | a frameless period, labelled all the same |
| `UNIX time (IN): <v> late in second <s>; ignored` | WARNING | the previous second's frame, not on time |
| `UNIX time (IN): <v> is a second frame in second <s>; ignored` | WARNING | a duplicate |
| `UNIX time (IN): <v> does not match second <s> (read at <t>); labels kept` | ERROR | a mismatch |
| `second <s>: Unix time deserialize error; labels kept` | ERROR | a frame that does not deserialize |
| `missed PPS edge: a period of <n> samples; split into seconds <s> and <s+1>` | WARNING | a single missed edge: the period written as two seconds, split at its midpoint (amendment 5) |
| `missed PPS edge: a period of <n> samples; seconds <s> to <s'> dropped` | ERROR | a period the count advances by three seconds or more, or by two with a half more than 500 samples off 100000 (amendment 5) |
| `PPS period off its length: <n> samples, not 100000 +- 500; second <s> dropped` | ERROR | any other period more than 0.5 % off its length (amendment 4) |
| `the anchor's period is off its length: waiting for another on-time Unix time frame` | ERROR | that period was the anchor's: the series anchors again (amendment 4) |
| `labels resynced by <d> s from second <s>: 3 consecutive on-time frames agree` | WARNING | the resync |

Golden master: `84c1968` pins the file `data_collector()` writes on two real
captures replayed with read times, `ampere` (read times derived from its
edges) and `pps60` (60 s, `wifi-sut-1`, 2026-10-19, read times recorded), at
1000, 10 000 and 100 000 rows/s, recorded on the old collector; it passes
unchanged on `e72eb26`.

Bench (ADR 0013 A22, `wifi-sut-1`): A21's R1 conditions and a rerun of A20's
F1 on `e72eb26`, each labelled clean from its first row to its last.

## Addenda

### A1 -- Tech-debt fixes (2026-10-19)

A tech-debt audit of the timestamp path, which no earlier audit covered since
`e72eb26` and `e38b32d` (`data_collector/decoders.py`,
`data_collector/data_collector.py`, `reader/reader.py`,
`unix_time/unix_time.py`), found eight points. Commits `67b5a87` to `3415a75`
fix them. The decision is unchanged, and so are the labels and the rows: the
golden master passes unchanged after each commit.

- **`process.pid` is `monitor.py`'s.** Both collectors removed `process.pid`
  when their output failed to open (ADR 0014 A3), a leftover from before the
  hold. Inside a hold the file is the hold's, and the hold wrote it back only
  once the run was torn down. In between, `--stop` and the service found no
  PID, and the startup check would admit a second run while the hold owned the
  unit. Found by reasoning, not seen on a bench; a test of each collector
  reproduced it first. The collectors no longer touch the file, the hold's
  rewrite goes, and `PID_FILE` moves to `monitor.py`.
- **One frame layout.** The collector took the frame's 110 baud, its 32 data
  bits, even parity and stop bit from literals beside the sender's named
  constants (`1b1284a`). It now imports the sender's, and a test pins
  `TIMESTAMP_FRAME_BITS` (35) to the length of the frame they make.
- **`--no-pps-ptp` averages with `exact_mean`**, as the PPS path has since
  `fb1075b`. The golden master does not replay this mode, so a test pins the
  file at `-s 1000` and `-s 14286`, the final partial bucket included, to the
  one `statistics.mean` writes, on the old code and the new. On the dev PC
  (x86), over 10 s of random samples, the time per second of samples drops
  from 51 to 32 ms at 1000 rows/s and from 133 to 47 ms at 10 000; not
  measured on a CM4.
- Smaller: one `_open_sink` for both collectors; the PPS detector takes the
  collector's rate, as the labeller does; the decoders annotated; a dead
  store, trailing whitespace and three stale docstrings (the decoders,
  `data_collector_noptp`, `unix_time`'s D1).

Not changed, by rule or already filed: the collectors' length (exempted), the
`no pps after` flood (fixed since ADR 0017), the per-device warm-up (open),
and the `PPS period` warning below 100 000 samples (documented in
`docs/hardware-validation.md`).
`SecondLabeller` matches items 2 to 6 of the decision and the amendments, and
the reader had nothing to fix.

Bench: none run then. The timestamp path keeps its values (the frame
constants, the detector's rate). V1 ran on `custom-22` on `0fd8225`, which
carries these fixes, on 2026-10-20 and passed all six steps; at `-s 100`, 19
contiguous seconds of exactly 100 rows, PPS periods of 99 998 to 100 002
samples, only the startup fault (ADR 0016's bench).

## Amendment 4 (maintainer, 2026-12-05): a period off its length is dropped

This supersedes amendment 3. A spurious PPS edge split a second into two
periods: the collector spread each part's rows over a whole second, and one
label was written twice, its rows starting again at `.000000`, so the
timestamps went backwards with only a `PPS period` warning.

- Once anchored, a period more than 0.5 % off its nominal length
  (`PERIOD_TOLERANCE` in `data_collector/decoders.py`: 99 500 to 100 500
  samples are written) is not written, with the error `PPS period off its
  length`, unless the count advances by two seconds or more over it, which
  stays a `missed PPS edge`. Each part of a split second is judged on its
  own: a spurious edge more than 500 samples from both real ones drops both
  parts; one within 500 samples of a real edge drops only the short part, and
  the other is written under its own second. A gap the count rounds to one
  second is dropped too.
- Its samples still count: every later label stays what it would have been.
  Its frames are judged as before, but it does not count toward a resync: it
  restarts the count of agreeing periods.
- If it is the anchor's own period, whose opening edge may be the spurious
  one and from which every later label would count, the anchor goes too:
  nothing is written until the next on-time frame anchors the series again.
- The bound is twice the largest shift seen: a PTP transient on `custom-22` on
  2026-10-12 (the one ADR 0013, section 2.6, leaves out) gave periods of
  99 759 to 100 089 samples. The steady state is 99 996 to 100 004, the golden
  master's captures 99 997 to 100 003, and the golden master passes
  unchanged.
- Not handled: a spurious edge just before a real one can hide it (the
  detector takes one edge per chunk); and a resync by -1, which moves the
  labels back a second, still writes one label twice, as before.

Bench: V1 on `custom-22` and `custom-23` on `03fc9f6` (2026-12-05), with a
300 s run at `-s 1000` on each: 299 contiguous seconds of exactly 1000 rows,
no period dropped, PPS periods of 99 997 to 100 003 samples.

## Amendment 5 (maintainer, 2026-12-19): a single missed edge is split

This amends open point 1 for one case. A 24 h PPS/PTP run at `-s 100` on
`custom-22`, `custom-23` and `cm5` (2026-12-18/19, `fbf4bff`) found three
missed PPS edges, all on `custom-22`. Each gave one period of 200 000 to
200 002 samples, while `ptp4l` stayed SLAVE with its usual offsets and the D1
frames of both seconds arrived on time; each time the collector dropped two
seconds of real samples. `custom-23` and `cm5` missed none.

- **The rule.** Once anchored, a period over which the count advances by
  exactly two seconds, from `s` to `s + 2`, is written as two seconds when its
  halves, `n // 2` and `n - n // 2` samples (the floor buckets of
  `average_second_rows`), each lie within `PERIOD_TOLERANCE` of the nominal
  length, 99 500 to 100 500 samples: a period of 199 000 to 201 000 samples.
  The first half goes under `s`, the second under `s + 1`, each spread over
  its own second as any period is (ADR 0026), with the warning `missed PPS
  edge: a period of <n> samples; split into seconds <s> and <s+1>`. The
  `missed PPS edge` prefix stays, so searches of the log for it still match.
  `SecondLabeller.close_period` still returns one label, the first second's;
  its `closed_seconds` attribute reads 2 for such a period, and the collector
  writes the two halves.
- **Still dropped.** A period over which the count advances by three seconds
  or more, or by two with a half outside the tolerance (140 000 or 249 000
  samples, say), keeps the error `seconds <s> to <s'> dropped`. A PPS absent
  for several seconds points to a fault in the chain, such as a PTP relock,
  and no edge says where its seconds lie.
- **Unchanged.** The labels (the period after a split is `s + 2`, or where a
  resync moves it, as for any period), the anchor (a missed edge in the
  anchor's own period keeps it, and that period is split too), the frames'
  judgement (a frame of the inner second after one of the first still logs
  `is a second frame ...; ignored`), the resync count (as before, one
  agreeing on-time frame counts and a second frame restarts it), the `PPS
  period off its length` rule and ADR 0017's 10 s end.
- **Accuracy.** The split takes the PPK2's rate as constant over the two
  seconds and puts the missing edge at the midpoint. Before the rounding to a
  whole sample, the boundary it gives differs from where the real edge would
  have been, `e_mid`, by `e_mid - (e_start + e_end) / 2`: half the difference
  between the two seconds' real lengths, the edge-to-edge PPS jitter every
  period already carries; rounding an odd `n` down adds at most half a sample.
  In the same run the one-second periods had a standard deviation of about
  1.2 samples (about 12 us) on `custom-22` and `custom-23`, behind switches
  that are not PTP-aware, and spread over at most one sample (10 us) on
  `cm5`, behind a transparent clock.
- **Not handled.** The labels count `round(n / 100 000)` over all the samples
  since the reference edge. With a mean period above the nominal one,
  `100 000 + d` samples, that rounding moves by a whole second after about
  `50 000 / d` periods and logs a false `missed PPS edge` on a period of about
  one nominal length: about 9 h on `cm5`, which logged one in that run. Such a
  period never meets the rule and is still dropped; that fault is a separate
  one, fixed by amendment 6. Nor does the split change what a label is worth: a frame of
  the inner second, on time, that anchors the series in a period spanning a
  missed edge gives that whole period its value, so both halves go out a
  second late, as every later period already did before this amendment, until
  a resync; and a split that completes a resync by -1 still writes one label
  twice (amendment 4).

The golden master's captures, `ampere` and `pps60`, hold no missed edge, and
the golden master passes unchanged.

Bench (2026-12-19, `custom-22` and `custom-23`, CM4, PPK2 in ampere-meter
mode, host PTP units), run from a checkout of the change beside the idle
service:

- Eight modules (`test_data_collector`, `test_decoders`, `test_golden_master`,
  `test_noptp`, `test_picoscope_pipeline`, `test_pps_collector`,
  `test_pps_ptp`, `test_pps_split_replay`): 691 passed, 6 skipped on each
  node; device tier, ampere-safe: 5 passed, 2 skipped; `--check` names each
  PPK2; `--no-pps-ptp -s 1000`: rows 1 ms apart.
- PPS/PTP, 30 s at full rate and 20 s at `-s 100` and `-s 1000` on each node:
  contiguous, strictly increasing seconds (28 and 29 at full rate, 19 at the
  reduced rates), PPS periods of 99 997 to 100 003 samples, every second's
  rows as ADR 0026 gives them (one per sample at full rate, the last at
  `.999990`; exactly `-s` at the reduced rates). No `missed PPS edge`, and no
  fault but the startup ones (`unable to find first unix time`, `Ignoring
  first Unix time`). The first PPS/PTP run on each node, after about three
  hours with its PPK2 idle, had every edge.
- A missed edge cannot be provoked on these benches: the split is covered by
  the tests, among them a replay of the `pps60` capture with one PPS pulse
  masked, whose two split seconds hold the recording's samples in order.

## Amendment 6 (maintainer, 2026-12-19): labels count from the last period written

Item 4 counts every label from the anchor period's opening edge, `anchor +
round(n / 100 000)` over all the samples since. A PPK2 whose period averages
`100 000 + d` samples against the PPS (its crystal's offset: about +1.55 on
`cm5`, about +0.47 on `custom-22` in amendment 5's 24 h run) adds `d` samples
to that count each second, and after about `50 000 / |d|` periods the
rounding moves by a whole second:

- **d > 0.** The period where it moves, of about one nominal length, reads as
  a missed PPS edge: its rows are dropped with the `missed PPS edge: ...
  dropped` error, the labels then sit a second ahead, three on-time frames
  resync them by -1, and that resync writes one label twice (amendment 4).
  The 24 h run showed it once on `cm5`, after about 9 h (a period of 100 001
  samples, three mismatched frames, a -1 resync); `custom-22` would show it
  after about 29 h.
- **d < 0.** The rounding moves back: two periods get one label, so one
  label is written twice, and the labels sit a second behind until a +1
  resync.
- **A dropped period that is not a whole number of nominal ones** (lost
  samples, a PPS step) leaves its remainder in the count. When the remainder
  leans the way of the drift the move comes sooner: after a period of 149 000
  samples, about 650 periods later at d = +1.55.

The decision:

- **A period of one second moves the label by one.** A period within 500
  samples of the nominal length is written as one second, and the next
  period's label is its label plus one, whatever the count gives.
- **Any other period counts.** Its samples add to the count from the
  reference edge, and the next period's label is the reference label plus
  that count in whole nominal periods, a half-way count rounded up (Python's
  `round` took a half-way count up or down with the parity of its whole
  part). Amendment 5's split keeps its rule on that count: when the label
  moves by exactly two and each half is within 500 samples of the nominal
  length, the period is written as two seconds. Any other such period is
  dropped, logged as before: `missed PPS edge: ... dropped` when the label
  moves by two or more over it, `PPS period off its length` otherwise. The
  parts of a second split by a spurious edge still add up to that second
  (amendment 4), and a longer gap still moves the labels by its rounded
  length.
- **The reference edge moves.** The closing edge of each period written, as
  one second or as two, becomes the reference edge, and the next period's
  label the reference label.
- **The anchor's own period** is the period that holds the anchoring frame,
  or, for a frame before the first edge (amendment 1), the period that edge
  opens. Off its length, it still drops the anchor (amendment 4); an off-length
  period anywhere else drops only its own second.

So the count's offset and a dropped period's remainder no longer outlive the
next period written, and the labels written never repeat or go back, except
by a resync to an earlier second (a negative offset; amendment 4). Unchanged: the rows and the log lines (none
is added; a run's lines differ only where its labels do), the anchor, the
frames' judgement, the resync (it moves the labels by its offset; a period
written then takes the moved labels as its reference), amendment 5's split
point, and ADR 0017's ends. A run's labels differ from the old count's only
where that count carried a fraction of a period, from the rate's offset or a
dropped period's remainder, or held exactly half a period, which `round`
could take down: never in a run of periods within 500 samples of nominal
until the old count's rounding moved. The golden master's captures, `ampere`
and `pps60`, pass unchanged. The count can still move by rounding over about
`50 000 / |d|` consecutive dropped periods (about 9 h on `cm5`), during which
no row is written; the frames' resync can correct it once periods are written
again.

- **Not handled.** A written period's closing edge is taken as a real PPS
  edge. A written period lies within 500 samples of the nominal length (each
  half of a split within 500 of it), so its closing edge is a real edge or
  close to one, unless several edges around it are faulty: two spurious edges
  about a nominal length apart around a missed real one (three PPS faults
  within two seconds) make a period of nominal length whose closing edge is
  spurious, and the labels after it can sit a second off until a resync. Near
  a half-way count, after a dropped period that leaves about half a period
  (a PPS step of about half a second), an edge a few hundred samples off can
  move the next label either way: a second may be skipped (the old count
  could write one twice there) until a resync.

Replayed before the code was committed: the periods and frames that the three
nodes' logs of amendment 5's 24 h run record, fed in their logged order
through `SecondLabeller` as it was and as amended. As it was, `cm5`'s false
edge, its three mismatches and its resync come back line for line; as
amended, `cm5` gets 86 399 contiguous seconds and no fault, and `custom-22`
(its three real missed edges split) and `custom-23` are unchanged.

Bench (2026-12-19, `custom-22` and `custom-23`, CM4, PPK2 in ampere-meter
mode, host PTP units), run from a checkout of the change beside the idle
service:

- Eight modules (`test_data_collector`, `test_decoders`, `test_golden_master`,
  `test_noptp`, `test_picoscope_pipeline`, `test_pps_collector`,
  `test_pps_ptp`, `test_pps_split_replay`): 822 passed, 6 skipped on each
  node; device tier, ampere-safe: 5 passed, 2 skipped; `--check` names each
  PPK2; `--no-pps-ptp -s 1000`: rows 1 ms apart.
- PPS/PTP, 30 s at full rate and 20 s at `-s 100` and `-s 1000` on each node:
  contiguous, strictly increasing seconds (29 at full rate, 19 at the reduced
  rates), PPS periods of 99 997 to 100 005 samples, every second's rows as
  ADR 0026 gives them (one per sample at full rate, the last at `.999990`;
  exactly `-s` at the reduced rates). No `missed PPS edge`, and no fault but
  the startup one (`unable to find first unix time`). The throw-away first
  PPS/PTP run on each node, after about 6 h with its PPK2 idle, ended without
  writing a row, as the idle-PPK2 pitfall of docs/hardware-validation.md
  describes (`custom-23`: no PPS edge on D0 for 10 s; `custom-22`: no
  on-time Unix time on D1 for 10 s).
- These short runs cannot show the fault: the old count takes about 9 h on
  `cm5`, and about 29 h on `custom-22`, to move. The replay above
  and the tests cover it (periods averaging 100 000 + d samples for d =
  +1.55, -1.2 and +-400, past the old count's move; a dropped period's
  remainder; half-way counts, and counts either side of half a period for an
  odd nominal period).

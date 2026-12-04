# ADR 0012 -- Frame the Unix-time decoder from the protocol, not from chunk shape

Status: Accepted

## Context

`UnixTimeDecoder` recovers the serialized Unix time from digital channel D1. Each
bit spans `bit_size` digital samples (909 nominal), while the reader delivers
fixed 256-sample chunks (`SERIAL_READ_SIZE` / 4 bytes per sample), so a single bit
always spans several chunks and a run of equal bits spans more.

The original implementation carried the trailing fragment of a chunk in
`self.remain` and, on the next chunk, merged that fragment's *length* into the
first run of the new chunk without checking that the two had the same **level**:

```python
current_bits[0] = (current_bits[0][0], current_bits[0][1] + self.remain[1])
```

When a bit edge landed exactly on a chunk boundary the carried fragment belonged
to the opposite level. Its samples were credited to the wrong run, so the
finished run's bits vanished and the following run was inflated: the frame lost
its alignment.

The phase between the serializer and the USB read boundaries is arbitrary -- the
PPK2 reads are locked neither to the PPS nor to the serializer -- so this is not
an exotic case. Replaying the recorded bench capture at each of the 256 possible
alignments corrupted a frame in **64 of them**. Most corruptions were caught by
the parity check in `rs232_deserialize` and absorbed by the increment-only
correction (ADR 0009), but some decoded to a *parity-valid* value one second off,
which also passes the plausibility gate of ADR 0005. On the anchor decode that
silently shifts every timestamp of the acquisition by one second.

The defect was observable on the bench: 20-second acquisitions logged
`possible timestamp drift: decoded <t+2> is clock-confirmed but epoch is <t>`,
i.e. whole frames lost, on roughly every run.

Two related framing gaps had the same root cause. Acquisition beginning while the
line was already low latched onto a partial run and mis-framed, and the decoder
failed outright for chunk sizes above `bit_size` (outside the production chunk
size, but the tests exercised it).

## Decision

**Count a run only when it ends.** A run's length is accumulated across as many
chunks as it spans and floor-divided by `bit_size` exactly once, when a level
change proves the run complete. Dividing a partial run and carrying the remainder
separately -- what the previous code did -- discards that remainder every time.

**Derive framing from the protocol rather than from chunk shape.** A frame is
`TIMESTAMP_FRAME_BITS` (35) bits and opens with the *low* start bit. Two rules
follow, both in `UnixTimeDecoder._close_run`:

- A **high** run longer than a whole frame cannot lie inside one; it can only be
  the gap between frames. Whatever was collected so far is therefore mis-framed
  noise and is dropped.
- For the same reason a frame never opens on a high run, so high runs seen while
  nothing has been collected yet are leading idle and are discarded. The first
  bit kept is always a start bit.

Both thresholds derive from `TIMESTAMP_FRAME_BITS`; neither is a tuned constant.

Deliberately **not** adopted: syncing on "a chunk that starts high and contains a
falling edge" (the previous heuristic, which depends on the chunk size) or on any
falling edge (which latches onto data-bit boundaries and can lock onto a wrong
alignment indefinitely). Both were implemented and both failed on the bench while
passing every offline test; see Consequences.

## Consequences

- **Recovery is bounded by one inter-frame gap, i.e. one second**, from any
  state, including an acquisition that starts mid-frame. Previously a mis-framed
  decoder could stay mis-framed.
- **No change on correctly-framed input.** Replaying both golden fixtures through
  the decoder yields byte-identical timestamps, and the golden master (ADR 0003)
  is untouched.
- The bench acquisitions that previously logged a timestamp fault on every run
  now log none: three consecutive 20-second acquisitions produced zero
  deserialization errors, zero implausible anchors, zero inconsistencies and zero
  drift warnings; a 30-second run produced 29 contiguous seconds at exactly the
  requested row rate.
- The two related gaps close as a side effect: a mid-frame start is discarded
  instead of mis-framed, and framing no longer depends on the reader chunk size.
- **Offline tests were not sufficient to validate this change**, which is the
  main lesson for future work in this area. Two earlier attempts passed every
  synthetic sweep, the re-phased real capture and the full suite, yet failed to
  anchor at all on hardware. What separated them was a live capture from the
  bench replayed from thousands of arbitrary start offsets -- the state a fixture
  starting at a clean boundary never reproduces. Any change here must be
  validated on the bench in addition to the golden-master replay in
  [ADR 0003](0003-freeze-measurement-core.md).
- Regression coverage lives in `tests/test_decoders.py`
  (`TestUnixTimeDecoderChunkAlignment`): every alignment over a full period, at
  several chunk sizes, plus mid-stream starts. Thirteen of these fail against the
  previous implementation.
- Incidental measurement from the live capture, worth knowing before touching
  this code: the real bit period is about **918** samples, not the nominal 909.
  Floor division absorbs the ~1% excess for runs shorter than about 100 bits,
  which is why the nominal value works; rounding instead of flooring would break
  on long runs.

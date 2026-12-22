# ADR 0018 -- A run ends with its stream; its row count tells a consumer it has every row

Status: Accepted (maintainer, 2026-10-20); implemented 2026-10-20, with the
amendments below

## Context

ADR 0013 A17, run R3: a PicoScope run at full rate, read through an SSH tunnel
carrying 1.47 MB/s. `status` turned `idle` 11 s before the last rows reached
the client, and `service/client_example.py`, which stops at its first 0.5 s
gap in the data once the run is no longer `running`, lost about 8 s of rows.

`idle` (or `powering`, inside a power-only session) meant only that the run's
process had exited, or that the hold had reported `ended` (ADR 0014). Nothing
said where the rows were. At that moment they can still be:

| Where | How much |
|---|---|
| the ingest socket, on loopback, not yet read by the service: the service learns of the exit from the child's exit, and of a hold's run's end from the hold's stdout, both independent of the ingest stream | normally milliseconds; up to the socket's buffer after a stop's drain |
| the service's own write buffer for each consumer: the broker does not wait for a consumer (`docs/service-protocol.md`, "The broker has no backpressure") | unbounded: in R3, about 11 s x 1.47 MB/s, some 16 MB |
| the node's socket buffer, the tunnel, the network, the consumer's own buffer | a few MB: seconds behind a slow link |

A17's "`idle` says the service has written its buffers out" was therefore
wrong: most of R3's tail was still in the service. No consumer could tell it
had every row: the data stream is a broker stream that never ends, and nothing
counted the rows. monitoring-viz loses its tail the same way, and earlier: it
closes its data socket as soon as `stop` replies, or as soon as its sweep
sees `idle` or `powering`.

## Decision (maintainer, 2026-10-20)

1. **A run ends with its stream.** An acquisition stays `running` until its
   process has exited (or, inside a power-only session, the hold has reported
   its end) **and** its ingest stream has reached its end, every byte handed to
   the broker. Until then:
   - `status` says `running`, with the run's `session_id`;
   - a `start` or `power_only` gets `already_running`, so two runs' streams
     never mix on the broker;
   - a `stop` ends that run: once its process has ended, the reply waits for
     its stream and says `graceful`, instead of `not_running`, or, inside a
     power-only session, instead of ending the session.

   A stream still open once its process has ended, with nothing delivered for
   `GRACEFUL_STOP_TIMEOUT_S` (10 s), is closed and the run ends without it, as
   cut short (a process outside the service holding the socket) (`021f1b2`).
2. **Count the rows.** The broker counts each run's complete lines (its
   newlines; a final line cut short is not a row). Once the run has ended:
   - the `stop` that ended it replies with `rows`, beside `stop`; a `stop`
     that ends a power-only session (`powered_off`) has none;
   - `status` carries `last_run`, `{"session_id", "rows"}`, the last run that
     ended, until the next one ends; `null` before the first.

   `idle` (or `powering`) then promises that every row of the run has been
   handed to every connected consumer; `rows` tells a consumer when it has
   read them all, whatever the link (`fedbc17`).
3. **The consumer's rule.** Connected before `start`, a consumer counts the
   lines it reads. Once the run is over (the `stop` reply, or `status` no
   longer `running` with `last_run.session_id` its run), it reads until it has
   `rows` lines. If nothing arrives for a long while before that, the rows
   missing are lost and it says how many. `client_example` follows the rule,
   giving up after 30 s without a row and then exiting 1; on a node older
   than this ADR (no `last_run`) it keeps its old one (`b1e0ab4`).
4. **monitoring-viz** is to adopt the same rule.

Alternatives:

- An end-of-run line on the data stream after the run's last row (for
  instance `# end <session_id> rows=<n>`): exact for any consumer, even one
  that reconnected mid-run, through TCP ordering; but the data endpoint would
  no longer carry only measurement lines. monitoring-viz would skip it; a
  consumer that stores the lines as they come would store it too, and a new
  consumer would need to tell an old node from a run without an end.
- `idle` only once every consumer's buffer in the service is empty: no new
  field, but the bytes in the kernels and the tunnel stay uncovered, and one
  stalled consumer would keep the node `running` and refuse the next `start`.
- A new rule in `client_example` only (read until the socket stays quiet for
  some seconds): no protocol change, still a guess, and monitoring-viz keeps
  losing its tail.

## Consequences

- Compatible: `rows` and `last_run` are new fields, which old consumers
  ignore (monitoring-viz reads replies by key); the data lines are unchanged.
- A consumer that connected after the run's first row, or reconnected during
  it, cannot get every row, and knows how many it lacks.
- `status` says `running` a few milliseconds longer than before, after the
  process has ended; a `stop` replies that much later; a `start` in that window
  is refused where it used to be accepted.
- A `stop` that reaches a run in that window ends the run, not the power-only
  session around it, as `status` said it would.
- The cost on the stream is one count of the newlines in each ingest read.
- Tests, default tier: `tests/test_service.py` (a run whose process hands its
  stream to a child, ended by itself or by a `stop`; a hold that reports the
  end before the stream ends; a `stop` in that window inside a hold; the
  counts in the `stop` reply and `last_run`, standalone and inside a hold),
  `tests/test_broker.py` (`TestRowCount`), `tests/test_service_stop.py` (each
  stop outcome counts the rows the consumer received) and
  `tests/test_client_example.py` (every row behind a slow link; a link that
  stops, the gap named); 1144 passed, 26 skipped.

## Amendment (maintainer, 2026-10-20, after the tests)

1. **A start the power-only session refuses is a run.** A `start` inside a
   power-only session is answered `ok`, with a `session_id`, once the session
   has the command (ADR 0014). If the session then refuses it (`rejected`:
   the acquisition could not start) or the run fails, that run ends like any
   other: `last_run` names it, with `rows` 0 when it sent none, so a consumer
   following decision 3 sees its run end. This is `fedbc17`'s behavior,
   pinned by `tests/test_service.py::test_a_start_the_hold_refuses_or_fails_returns_it_to_powering`;
   decision 2 did not say it for the refused case.
2. **Only whole lines are forwarded (2026-12-22).** The broker used to forward
   the fragment a run cut short leaves, and the next run's first line ran into
   it for a consumer still connected. It now holds a line back until its
   newline arrives (up to 64 KiB, longer than any row), and a new run starts
   without the fragment.

## Bench validation (2026-10-20)

On `custom-22` (CM4, PPK2 `E761E53F` in ampere-meter wiring), `659978e` synced
to the node. The container `monitoring-service` owned PTP and the PPS
throughout and was not touched. Our service ran beside it under the
maintainer's account from a checkout on the node, on `127.0.0.1:9100` and
`9101`, reached through an SSH forward from the dev PC. Each run:
`service/client_example.py --device E761E53F --time 30` (100 kS/s, PPS/PTP),
its rows compared with `last_run`, `status` polled every 0.25 s alongside.

| Run | Data path | Result |
|---|---|---|
| R1 | the SSH forward | exit 0; 2 899 987 rows printed, `last_run.rows` 2 899 987; 29 contiguous seconds on the 10 us grid, in order, each inner second 100 000 rows but one of 99 992, its PPS period; the client ended 0.8 s after the run left `running`: the forward kept up |
| R2 | the forward behind a local proxy at 1 MB/s that reads only as fast as it forwards, so the backlog stays in the service, as in A17 | exit 0; 2 899 962 rows printed, `last_run.rows` 2 899 962; checked as R1, inner seconds 99 997 to 100 000 rows; the run left `running` 48.4 s before the client ended: it read on for 48 s, as the count told it |

In both runs the service logged the process's exit and its stream's end in
the same millisecond: `monitor.py` joins its collector before it exits. The
node's before and after snapshots differ only in timestamps, our own files
and the PPK2's USB device number.

Not benched: a run inside a power-only session (covered by the tests above),
the PicoScope (the same service path), and monitoring-viz, which still needed
to adopt the rule.

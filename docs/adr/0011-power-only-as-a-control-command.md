# ADR 0011 -- Power-only as a control command (amends 0006)

Status: Accepted, amended by [ADR 0014](0014-hold-dut-power-across-acquisitions.md)
and [ADR 0020](0020-stop-ends-acquisitions-power-off-ends-dut-power.md)

> **Amendment (ADR 0014).** A `power_only` session now holds the DUT power and
> accepts acquisitions: a `start` while `powering` runs inside it (ampere-meter
> holds, with the hold's device, mode and voltage), and `stop` ends the
> innermost session. The service spawns `monitor.py --hold` instead of `-P`,
> so `monitor.py` is no longer unchanged by this command.
>
> **Amendment (ADR 0020).** `stop` no longer ends a power-only session: it
> answers `not_running` while `powering`. A `power_off` command ends it
> (`"stop": "powered_off"`), refused while an acquisition runs inside it.

## Context

[ADR 0006](0006-containerized-socket-service.md) deliberately exposes a **subset**
of the CLI over the control socket: what a remote consumer needs to acquire, and
nothing else. `-P`/`--power-only` was left out -- it acquires nothing, so it did
not look like part of an acquisition protocol -- and `docker/README.md` documented
a `docker exec … monitor.py --power-only` recipe instead.

A DUT cabled in **ampere-meter mode** is powered *through* the PPK2 and is dead
whenever the meter is not conducting. On such a bench, powering the DUT is not an
occasional maintenance act: it is a prerequisite for flashing it, i.e. part of
the normal loop around every measurement campaign.

The consumer GUI (`monitoring-viz`) reported that the omission costs more than it
saves. Its request and the two workarounds it rejected:

1. **Driving the `docker exec` recipe over ssh.** It requires per-node
   credentials in a client that otherwise speaks nothing but the two sockets, and
   it is deployment-specific: the recipe assumes the Docker deployment, while an
   `install.sh` node needs a different invocation. The consumer would have to
   know how each node was installed -- exactly what the service exists to hide.
2. **Emulating it with `start`** at a minimal rate. `monitor.py` calls
   `use_ampere_meter()` and `toggle_DUT_power("ON")` on the common path before
   the `power_only` branch, so this does power the DUT. But the node then reports
   `running`, issues a session id, streams data nobody consumes, and refuses a
   genuine acquisition with `already_running`. It makes `status` lie about what
   the bench is doing.

Both would be attempted by someone who had not read the caveats, and the second
is indistinguishable from a real acquisition to any other consumer.

The guard-file trap documented in `docker/README.md` pointed the same way: a
`start` arriving while an out-of-band power-only process is up unlinks
`process.pid`, orphaning that process beyond the reach of `--stop`. That race
exists precisely *because* the two paths do not share a single owner of the
device.

## Decision

Add a **`power_only`** control command, and a **`powering`** state to `status`.

- `power_only` spawns the same `monitor.py` with `-P`, taking `mode`, `voltage`,
  `debug` and `verbose`. The acquisition-only parameters (`time`, `samples`,
  `pps_ptp`) are **rejected** with `invalid_params` rather than ignored.
- `status` reports `state: "powering"`, with `session_id` and `started_at` like
  any session, and `data_lag_s` / `data_age_s` held at `null`. This is the part
  consumers need most: it distinguishes *busy powering, no data coming* from
  *acquiring* and from *idle*, so a client does not read the silence on the data
  socket as a fault.
- `stop` ends either kind of session and replies `"stop": "powered_off"` for a
  power-only one -- not `"graceful"`, which specifically asserts that measured
  data was flushed.
- One session of either kind at a time: the existing `already_running` /
  `not_running` vocabulary covers it, with a message naming which kind holds the
  device.

`monitor.py` is **unchanged**. Power-only already writes its own PID to
`process.pid` and tears down on `SIGALRM`/`SIGTERM`, which is the same contract
the service's stop path relies on for an acquisition.

## Consequences

- **The protocol is no longer strictly "acquisition only".** The line drawn by
  ADR 0006 moves from *what produces measurements* to *what owns the PPK2*. That
  is the honest boundary: every operation that takes the device must go through
  the one component that arbitrates it.
- **The guard-file race disappears for service-managed sessions.** Both commands
  go through the same lock and the same busy check, so a `start` can no longer
  orphan a power-only process. It remains possible only for a power-only run
  started out of band (`docker exec`), which is now the fallback rather than the
  documented procedure.
- **`docker stop` powers the DUT off cleanly.** The service's shutdown already
  stops the active session; a power-only session is now one of those, instead of
  an exec'd process that PID 1 never signals.
- **Deployment-independent.** A consumer powers a DUT the same way on a Docker
  node and an `install.sh` node, with no shell access to either.
- **A new `stop` token.** `powered_off` is a value existing clients did not
  expect. Preferred over reusing `graceful`, which would have made "the run is
  complete" mean two different things; the consumer that asked for the feature
  accepted handling it.
- **No measurement-path change**, no data-endpoint change, and no new failure
  mode for an acquisition: the drain heuristic is untouched, and the power-only
  stop is bounded separately (`POWER_ONLY_STOP_TIMEOUT_S`) because there is no
  stream whose progress it could observe.

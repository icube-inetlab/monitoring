# ADR 0006 -- Containerized socket service wrapping the CLI

Status: Accepted, amended by [ADR 0011](0011-power-only-as-a-control-command.md);
the same service also runs bare metal, as the systemd unit `monitoring-service`
([ADR 0019](0019-install-wizard-in-a-self-extracting-file.md)), and the PPS/PTP
stack may run outside its container ([ADR 0016](0016-archive-install-and-one-ptp-stack.md),
[ADR 0022](0022-pps-ptp-stack-in-its-own-container.md))

> **Amendment (ADR 0011).** The control protocol is still a subset of the CLI,
> but the boundary is no longer "only what produces measurements": `power_only`
> is exposed too, because every operation that *takes the PPK2* must go through
> the component that arbitrates it.

## Context

The monitoring is a CLI (`monitor.py`) that writes a CSV. A deployment needed a
containerized service on the RPi4/IOBoard4/PPK2 that is driven over a socket
(structured commands instead of CLI flags) and publishes the measurements in real
time to another component, with no CSV. The existing code had to be reused without
regressing the CLI, and the socket interface had to be extensible.

## Decision

Wrap the CLI rather than rewrite it:

- **Input**: a TCP **control** endpoint receives newline-delimited JSON commands
  (`start`/`stop`/`status`/`ping`). `start` is mapped to a `monitor.py` argv
  (`service/protocol.py`) and the acquisition runs as a **subprocess**, so the
  exact CLI path (detection, calibration, lifecycle, graceful stop) is reused.
- **Output**: a TCP **data** endpoint where consumers connect; the service is a
  **broker** that fans out the measurement lines. The subprocess streams them via
  a new `--output-addr HOST:PORT` option and a pluggable output sink
  (`data_collector/sinks.py`), instead of writing a CSV.
- **Output format**: the **existing plain-text lines** (`<epoch.us> ; <mA>`), to
  minimize network traffic and maximize reuse. The control channel uses JSON.
- **Transport**: TCP (local or exposed), chosen for remote consumers.
- **Time sync**: `ptp4l`/`phc2sys`/PPS run **inside** the container (no systemd;
  started from `docker/entrypoint.sh`), so the container is self-contained.

## Consequences

- The CLI is unchanged: `-f`/stdout output stays byte-for-byte identical; only an
  opt-in TCP sink was added (a small, well-contained seam in the measurement
  output path, covered by `tests/test_sinks.py`).
- Stopping reuses `monitor.py`'s graceful path (`SIGALRM` to the reader PID in
  `process.pid`), so the DUT is powered off cleanly on `docker stop`.
- The socket protocol is extensible: new `action`s or `params` keys can be added
  without breaking existing clients.
- Running PTP/PPS in the container requires `--network host` and elevated
  privileges (`SYS_TIME`, `NET_ADMIN`, `NET_RAW`, or `--privileged`); `phc2sys`
  disciplines the host `CLOCK_REALTIME` (not namespaced). See `docker/README.md`.
- Full-rate streaming inherits the known ~1.7× real-time limit (ADR 0003); prefer
  reduced `samples` for real-time consumption. (Historical, in the inverse
  convention: the run took 1.7 times real time. Since ADR 0010 full rate runs at
  0.96x real time, speed convention: `docs/architecture.md`, Performance note.)

## Amendment 1 (maintainer, 2026-12-05): a 35 s stop deadline

`docker stop` gives the container 10 s by default, and the bare-metal unit
(ADR 0019) had `TimeoutStopSec=10`; the service's own shutdown on `SIGTERM`
can take up to about 30 s (an acquisition inside a power-only session, ADR
0014: at worst a 10 s drain, two 5 s aborts, then the session's 5 s stop
and a 5 s escalation, `service/stopping.py`). A kill in between lost the
run's tail and skipped the DUT power-off. Both compose files set
`stop_grace_period: 35s`, the unit `TimeoutStopSec=35`, and
`install-docker.sh` stops and recreates the container with 35 s; the tests
derive the worst case from the service's constants, so a longer step fails
them until the deadline follows.

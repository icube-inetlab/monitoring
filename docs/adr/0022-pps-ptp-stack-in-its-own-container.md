# ADR 0022 -- The PPS/PTP stack in a container of its own (amends 0016)

Status: Accepted (maintainer, 2026-10-29); implemented 2026-10-29 (`d188e95`,
`077cf20`, `64cc9ae`), not yet bench-validated

## Context

The PPS/PTP stack is three pieces: the PHC's PPS output (`pps-enable`),
`ptp4l` (the NIC's PHC to the grandmaster) and `phc2sys` (the system clock to
the PHC). Since ADR 0016 it runs in one place, chosen at install: the host's
systemd units (`host`), the monitoring container's entrypoint (`container`),
or nowhere (`none`, ADR 0019).

The maintainer asked (2026-10-29) for "one container for monitoring, one for
the services": the stack in a container of its own, beside the monitoring
container (the TCP service and the acquisitions), offered by the wizard and by
both installers as a fourth place, beside `host`, `container` and `none`;
existing deployments unchanged.

What the current places cannot do:
- **The MV2 alone has no stack without host units.** With `DRIVERS=adecwatts`
  the monitoring container runs unprivileged (ADR 0021), so it cannot run the
  stack: `install-docker.sh` refuses `container` and defaults to `none`. An MV2
  run is timestamped on the host clock, whose absolute accuracy is then
  whatever NTP gives, unless the host units are installed.
- **Every update of the monitoring container restarts PTP.** An image update
  (`docker/README.md`, "Updating a deployed container") or a re-enumeration fix
  for the MV2 port (`up -d --force-recreate`) recreates the container, which
  restarts `ptp4l` and `phc2sys` and re-arms the PPS: PTP must re-converge
  before PPS/PTP timestamps can be trusted again.
- **A bare-metal install has the host units or nothing.** Its stack cannot run
  from the image's linuxptp (3.1.1) instead of the host's packages.

Nothing in the Python code depends on where the stack runs: the service maps
`pps_ptp` to `--no-pps-ptp` and checks no stack; a PPS/PTP acquisition reads D0
(the PHC's pin, hardware), D1 (GPIO17 through `/dev/gpiochip0`) and
`CLOCK_REALTIME`, which is not namespaced. The stack's place lives only in
`entrypoint.sh`, the compose files, the three scripts and their tests.

## Decision

Maintainer decisions of 2026-10-29: the approach below, with the answers of
section 8.

### 1. A fourth place: `ptp-container`

`--ptp ptp-container` (or `PTP_STACK=ptp-container`), in both installers and in
the wizard. `host`, `container` and `none`
are unchanged, as are both installers' defaults without a terminal (`install.sh`
host, `install-docker.sh` container, the MV2 alone none).

### 2. One image, two roles

The PTP container runs the monitoring image (`MONITORING_IMAGE_NAME`), which
already holds linuxptp, `testptp`, `ptp4l-compat.sh` and the re-arm logic.
`entrypoint.sh` gains `MONITORING_ROLE`: `service` (the default, today's
behaviour) or `ptp`, which runs the stack exactly as `container` does today
(arm, `ptp4l`, `phc2sys`, re-arm once SLAVE) and no service, waiting on its
supervisors. The monitoring container gets `MONITORING_PTP_STACK=ptp-container`,
which, as `host` and `none`, runs none of the stack (a log line names the PTP
container).

### 3. Compose: one project, a second service in an override

`docker/docker-compose.ptp.yml` defines the service `ptp`, beside `monitoring`
in the same project: container `${MONITORING_CONTAINER}-ptp`, `network_mode: host`
(the NIC), `init: true` (dropped by amendment 1), `restart: unless-stopped`, the device `/dev/ptp0`, and
the capabilities `SYS_TIME` (`phc2sys` sets `CLOCK_REALTIME`) and `NET_ADMIN`
(`ptp4l` turns on the NIC's hardware timestamping); `NET_RAW` and
`NET_BIND_SERVICE` (ports 319/320) are in Docker's default set. Not
privileged: to be proven on the bench, `privileged` being the fallback only if
it fails there (section 8).
No `depends_on`: the file stands alone (section 5), and no start order is
needed (a run started before SLAVE behaves as today). `install-docker.sh`
deploys it beside the manifest and lists it in the `.env`'s `COMPOSE_FILE`, as
it does the Adecwatts override; the two combine.

The monitoring container's privileges do not change: privileged for the PPK2
and the PicoScope (the PPK2's tty re-enumerates, a static device mapping would
lose it), unprivileged for the MV2 alone. The MV2 alone thereby gets a
disciplined `CLOCK_REALTIME` without host units, its runs still timestamped on
the host clock (ADR 0021).

### 4. `install-docker.sh --ptp ptp-container`

- The host's units in use are stopped and disabled, under ADR 0016's rule
  (consent on a terminal, `STOP_HOST_PTP=1` without one), as for `container`.
- Accepted with the MV2 alone (the point of it), where `container` is refused.
- Moving the stack between containers never runs two at once: when the
  deployment in place runs it in its monitoring container (its `.env` says
  `container`), that container is stopped before `up -d`, since Compose may
  start the new `ptp` service before it recreates `monitoring`. The reverse
  move (`ptp-container` to another place) removes the PTP container: `up -d
  --remove-orphans`.
- `--ptp-only` deploys the PTP container alone, for a bare-metal install
  (section 5): the image built as usual, `docker-compose.ptp.yml` alone as the
  deployment's manifest (`COMPOSE_FILE`), no monitoring container; refused with
  a driver setting that needs the monitoring container (`ADECWATTS_*`).

### 5. `install.sh --ptp ptp-container` (bare metal)

As `install.sh --ptp container` today, which installs no unit and leaves the
container to `install-docker.sh`: no host unit is installed, the host's units
in use are retired (consent, or `STOP_HOST_PTP=1`), and the stack is the PTP
container's, which `install-docker.sh --ptp-only` deploys, before or after,
run by hand. `install.sh --ptp host` keeps refusing while another `ptp4l`/`phc2sys`
runs (`foreign_ptp_processes` sees the PTP container's): the container that runs
the stack, `<name>` or `<name>-ptp`, is stopped first (section 7).

### 6. The wizard

- `ptp_choices`: `ptp-container` offered with the PPS/PTP stack available
  (CM4/CM5 with the PHC's output and `eth0`, ADR 0019 s3): on Docker always
  (MV2 alone included); on bare metal when a PTP container runs now (as
  `container` is offered there only when a container's stack runs now: "In
  the PTP container that runs it now").
- The consent screen before `STOP_HOST_PTP=1` applies to it as to `container`.
- Preselection: the place the deployment in place records (`.env`'s
  `MONITORING_PTP_STACK`, `/etc/default/monitoring-service` has none: the host
  units' state), else today's rule; `ptp-container` is never the default of a
  new install.
- Summary and next steps name the PTP container and `docker logs <name>-ptp`.

### 7. Never two stacks, now four places

| In place \ chosen | host | container | ptp-container | none |
|---|---|---|---|---|
| host units | kept | retired (consent) | retired (consent) | left, as today |
| the monitoring container's stack | that container stopped by hand, `install.sh --ptp host`, then `install-docker.sh --ptp host` to keep the Docker service | replaced (recreated) | that container stopped before `up -d` | `install-docker.sh` replaces it; `install.sh` leaves it |
| the PTP container | the same, `<name>-ptp` stopped by hand; `install-docker.sh` removes it (deployed alone: `docker compose down`) | removed (`--remove-orphans`) | replaced (recreated) | `install-docker.sh` removes it; `install.sh` leaves it |

### 8. The maintainer's answers (2026-10-29)

- The value's name: `ptp-container` (over `separate`, `own-container`).
- Bare metal: `install.sh` installs no unit and the PTP container comes from
  `install-docker.sh --ptp-only`, run by hand (section 5); rejected:
  `install.sh` deploying it itself at its end, which would add Docker to a
  bare-metal host as a side effect of a `--ptp` value.
- The PTP container's privileges: `SYS_TIME` + `NET_ADMIN` + `/dev/ptp0`,
  proven on the bench first; `privileged` only if that fails there.
- The wizard's preselection: as section 6; rejected: `ptp-container`
  preselected for the MV2 alone on a PPS-capable board.

## Consequences

- The MV2 alone in Docker can have PTP-disciplined time without host units.
- An update or recreate of the monitoring container alone (`up -d
  --force-recreate monitoring`, documented) leaves PTP and the PPS running; a
  full `install-docker.sh` run still recreates both (one image).
- One more container to watch (`docker logs <name>-ptp`); restarts are
  independent (`unless-stopped` on both, no ordering by the daemon after a
  reboot, none needed: a run started before SLAVE behaves as today).
- Moving the stack between places can leave the PPS dead although `testptp`
  reports success, as when host units were stopped before a container
  recreate. Re-arming once SLAVE is the repair, and only data proves the PPS
  (bench).
- Not changed: `monitor.py`, the service, the protocol, the host units,
  `ptp4l-compat.sh`, the re-arm's logic, every existing deployment.
- Tests (default tier, by the test agents): `tests/test_entrypoint_sh.py` (the
  role, the new stack value), `tests/test_install_docker_sh.py` (flag and
  variable, override, `.env`, the stop-before and `--remove-orphans` order,
  MV2 alone), `tests/test_install_sh.py` (flag and variable, no unit, retire,
  the PTP-only call), `tests/test_setup_sh.py` (the choice on each board and
  target, consent, preselection, command, summary); the compose files rendered
  with `docker compose config` where available.
- Bench: `custom-22` only (PPS wired; `custom-23`'s NE555 is lent), ampere-meter
  wiring, baseline restored; PPS proven by data in each place, and across a
  move `container` -> `ptp-container` -> `container`.

## Rejected alternatives

- **Replace `container`** by the PTP container: rejected by the maintainer
  (2026-10-29), existing deployments stay as they are.
- **A slim PTP image** (a Dockerfile stage with linuxptp and `testptp`, no
  Python): a second image to build, tag and test for a few hundred MB saved;
  deferred.
- **The MV2 alone on the host units** (`--ptp host`): exists, but puts linuxptp
  and three units on the host, which is what a Docker install avoids.

## Amendment 1 (2026-12-13): one tini

The image's entrypoint already runs tini (`ENTRYPOINT ["/usr/bin/tini", "--",
...]` in `docker/Dockerfile`), and Compose's `init: true` started a second one
in front of it: the container log warned that tini was not PID 1 (harmless,
zombies were reaped). The three Compose files (`docker-compose.yml`,
`docker-compose.deploy.yml`, `docker-compose.ptp.yml`) no longer set `init`,
so the image's tini is PID 1 in every role, as with a plain `docker run`
(unless the Docker daemon itself is configured to add an init). `docker stop`'s
`SIGTERM` reaches the entrypoint's process as before, from the one tini
instead of through two; the services' stop grace periods are unchanged.

Bench (2026-12-13, `custom-22` and `custom-23`, host PTP units and the
service deployed at `fbf4bff` with `install-docker.sh --ptp host`): one
tini as PID 1 (no `docker-init`, `HostConfig.Init` unset), the "not PID 1"
warning gone from the log, and a PPS/PTP run through the service
(`client_example --time 20 --samples 100`) of 1900 rows on each node; on
`custom-23`, an idle `docker stop` in 0.34 s, exit status 0, the service
logging its shutdown.

# Containerized monitoring service

A Docker image that runs the monitoring (the PPK2, and the PicoScope, the
Adecwatts MV2 or the MCP39F511N when the image is built with them) as a **service**: instead of the
`monitor.py` CLI writing a CSV, a small TCP front-end accepts **commands** on a
control socket and streams the **measurements** in real time on a data socket.

- Control endpoint (default `:9000`): newline-delimited JSON commands.
- Data endpoint (default `:9001`): plain-text measurement lines
  (`<epoch.microseconds> ; <mA>`), the same text the CLI prints.

By default the container also runs the PPS/PTP stack (`ptp4l`, `phc2sys`, PPS on
`/dev/ptp0`) itself -- see [entrypoint.sh](entrypoint.sh); the host's units, a
PTP container of its own, or no stack are the other choices (see *PTP: host vs.
container*).

The full command/response schema, the line format and the delivery timing a
consumer must expect (one-second blocks in PPS/PTP mode, a `stop` that waits for
the drain) are in
[../docs/service-protocol.md](../docs/service-protocol.md).

## Quick start (`install-docker.sh`)

For a one-shot, Docker-only deployment, use the
[install-docker.sh](../install-docker.sh) script at the repository root. It checks
for (and installs) Docker, clones the repository (or unpacks `--archive`, built by
`make-archive.sh`, for a host that cannot clone the repository) into a
temporary directory, builds the image, and starts the container with
`docker compose up -d`:

```sh
curl -fLO https://raw.githubusercontent.com/icube-inetlab/monitoring/main/install-docker.sh
chmod +x install-docker.sh
sudo ./install-docker.sh
```

The temporary source is removed afterwards; a deployment compose file
([docker-compose.deploy.yml](docker-compose.deploy.yml), image-only -- no `build:`
section) is copied to the deployment directory (`MONITORING_DOCKER_DIR`, default
`/opt/monitoring-docker`) so the container can be managed later, with a `.env`
beside it holding the Compose project, the image and container names, the
PPS/PTP stack and any endpoint given (Compose reads it from that directory). It
runs under the stable Compose project `monitoring`, so re-running the script is
idempotent (no duplicate container).

Environment overrides:

| Variable | Default | Purpose |
|----------|---------|---------|
| `MONITORING_DOCKER_DIR` | `/opt/monitoring-docker` | where the deployment compose file is installed |
| `MONITORING_IMAGE` | *(unset)* | pull this image reference instead of building (retagged to `MONITORING_IMAGE_NAME`) |
| `MONITORING_IMAGE_NAME` | `monitoring-service` | the image's local name |
| `MONITORING_CONTAINER` | `monitoring-service` | the container's name |
| `MONITORING_PROJECT` | `monitoring` | the Compose project |
| `MONITORING_CONTROL_ADDR`, `MONITORING_DATA_ADDR` | `0.0.0.0:9000`, `0.0.0.0:9001` | the service's endpoints |
| `REPO_URL` | `https://github.com/icube-inetlab/monitoring.git` | repository to clone |
| `REPO_REF` | *(unset)* | branch/tag/commit to check out after cloning |
| `ARCHIVE` | *(unset)* | build from this archive (path or URL; `.zip`, `.tar.gz`, `.tgz`) instead of cloning; same as `--archive`; refused with `REPO_URL` or `REPO_REF` |
| `PTP_STACK` | asked on a terminal, else `container` | `container`, `host`, `ptp-container` or `none`: where the PPS/PTP stack runs (see *PTP: host vs. container*); same as `--ptp` |
| `PTP_ONLY` | `0` | set to `1` to deploy the PTP container alone, for a bare-metal install (see *PTP: host vs. container*); same as `--ptp-only` |
| `STOP_HOST_PTP` | *(unset)* | set to `1` to stop and disable the host's PPS/PTP services without prompting |
| `DRIVERS` | `ppk2` | measurement drivers built into the image, among `ppk2`, `picoscope`, `adecwatts` and `mcp39f`; their submodules are fetched (see [Build](#build)) |
| `ADECWATTS_CONFIG`, `ADECWATTS_PORT` | *(unset)* | with `adecwatts` in `DRIVERS`, required: the host's Adecwatts TOML and the MV2's serial port (see [An Adecwatts MV2 host](#an-adecwatts-mv2-host)); refused without it, and with `--ptp-only` |
| `MCP39F_CONFIG`, `MCP39F_PORT` | *(unset)* | with `mcp39f` in `DRIVERS`, required: the host's MCP39F TOML and the meter's serial port (see [An MCP39F511N host](#an-mcp39f511n-host)); refused without it, and with `--ptp-only` |
| `GPIO_EXTRA` | from the board's model | the image's GPIO extra: `cm4`, `cm5`, or empty for none (see [Build](#build)) |

`sudo` drops the caller's environment, so give the variables after it:
`sudo DRIVERS=ppk2,picoscope ./install-docker.sh`. The names let a test
deployment run beside another one: `sudo MONITORING_IMAGE_NAME=monitoring-test
MONITORING_CONTAINER=monitoring-test MONITORING_PROJECT=monitoring-test
MONITORING_DOCKER_DIR=/opt/monitoring-test-docker
MONITORING_CONTROL_ADDR=127.0.0.1:9100 MONITORING_DATA_ADDR=127.0.0.1:9101
./install-docker.sh` (one container at a time can own the PPS/PTP stack and the
device).

Before it fetches the source or builds the image, `install-docker.sh` checks
the deployment in place and its neighbors (ADR 0019, amendment 5): the first
three checks below before any change, the container checks once Docker and
Compose are available (Docker installed first when it is missing).

- `MONITORING_DOCKER_DIR` is resolved once, physically (links before `..`, a
  relative path from the working directory): the files are written where
  Compose reads them.
- The `.env` there is read as Compose reads it, but for the edge cases the
  ADR lists; an unreadable one is refused, and so, naming the line, is one
  Compose refuses or one whose recorded stack, container or project holds a
  `$` outside single quotes (a comment included).
- Each file the run writes there (the `.env`, the manifest, a records
  driver's override and `<driver>.toml`, the PTP container's manifest) must
  be absent or a regular file, not a link.
- A container name the deployment needs (`MONITORING_CONTAINER`, and its
  `-ptp` name with `ptp-container`; with `--ptp-only`, the `-ptp` name only)
  that is held by a container other than a
  service container of its Compose project (another project's, one outside
  Compose, a one-off of `docker compose run`) is refused.
- Renaming the Compose project in place is refused while the project the
  `.env` records (`monitoring` when it records none) still has containers:
  take it down first (`docker compose -p <old> down --remove-orphans`), or
  keep `MONITORING_PROJECT=<old>`. So is a project new to the directory when
  any container, in any state and wherever it was created, carries its
  project label: its `up --remove-orphans` would recreate or remove them.
- With `container` or `ptp-container`, a running, restarting or paused
  container outside the project deployed (another project's, or one without
  a project) that runs a PPS/PTP stack (the environment entry
  `MONITORING_ROLE=ptp`, or the `monitoring` service with
  `MONITORING_PTP_STACK=container`) refuses the run, even with
  `STOP_HOST_PTP=1`: stop it first.

Manage the deployed service afterwards:

```sh
docker logs -f monitoring-service
docker compose -p monitoring -f /opt/monitoring-docker/docker-compose.yml down
```

If the host's systemd PPS/PTP services (from `install.sh`) are in use and the
container runs the stack, the script **offers to stop and disable them**
(`[Y/n]` prompt) to avoid a conflict (see *PTP: host vs. container* below); a run
without a terminal refuses unless `STOP_HOST_PTP=1`. `install-docker.sh` is the
Docker-only path; for a full bare-metal install use `install.sh` instead.

Inside the container, these variables steer the entrypoint and the service
(the deployment's compose file sets the first ones from its `.env`):

| Variable | Default | Meaning |
|---|---|---|
| `MONITORING_PTP_STACK` | `container` | the stack this container runs: `container`, or none of it for `host`, `ptp-container` and `none` ([entrypoint.sh](entrypoint.sh)) |
| `MONITORING_ROLE` | `service` | `service`, or `ptp` for the PTP container (the stack alone, no service; ADR 0022) |
| `MONITORING_CONTROL_ADDR`, `MONITORING_DATA_ADDR` | `0.0.0.0:9000`, `0.0.0.0:9001` | the service's endpoints |
| `PTP_IFACE`, `PTP_DEVICE` | `eth0`, `/dev/ptp0` | the NIC `ptp4l` runs on and the PHC whose periodic output is the PPS |
| `MONITORING_LOG_LEVEL` | `INFO` | the service's log level (`service/server.py`) |
| `MONITORING_DIR` | the repository root | where the service finds `monitor.py` and keeps `process.pid` |
| `SELFTEST`, `SELFTEST_PTP_WAIT` | unset, `15` | run pytest with these flags instead of the service, after that many seconds for PTP (the `docker` test tier) |

The development compose file ([docker-compose.yml](docker-compose.yml)) also
takes `MONITORING_GPIO_EXTRA` (default `cm4`), the image's `GPIO_EXTRA` build
argument.

## Updating a deployed container after a code change

The deployment compose file references the **prebuilt image only**, so
`docker compose up` never rebuilds: a new commit reaches the container only
through an explicit `docker build`. `install-docker.sh` deleted its temporary
clone, so build from a checkout of the repository on the host -- the bare-metal
one (`/opt/monitoring`, if `install.sh` also ran) does the job, as long as the
submodules of the image's drivers are checked out.

```sh
# 1) bring the checkout to the wanted commit (however this host receives it)
sudo git -C /opt/monitoring pull
sudo git -C /opt/monitoring submodule update --init --recursive ppk2   # + picoscope_mso, adecwatts

# 2) rebuild the image (build context = the repository root) with what the
#    deployed image has: its drivers and its board's GPIO extra (cm4, cm5, or
#    empty for none); the Dockerfile's defaults are DRIVERS=ppk2, GPIO_EXTRA=cm4
sudo docker build -f /opt/monitoring/docker/Dockerfile -t monitoring-service \
    --build-arg DRIVERS=ppk2 --build-arg GPIO_EXTRA=cm4 /opt/monitoring

# 3) swap the running container for one on the new image
docker compose -p monitoring -f /opt/monitoring-docker/docker-compose.yml up -d --force-recreate
```

`-p monitoring` is the Compose project `install-docker.sh` uses; without it,
Compose derives the project from the file's directory (`monitoring-docker`), does
not recognize the deployed container as its own, and tries to **create** one
instead of replacing it -- colliding with the fixed `container_name`. (A
deployment whose directory holds the `.env` install-docker.sh writes since ADR
0016 names its project there, `COMPOSE_PROJECT_NAME`.) Step 3 **interrupts any running acquisition** and restarts
the container's `ptp4l`/`phc2sys`, so do it between runs and let PTP re-converge
(check `docker logs -f monitoring-service` for the ptp4l `SLAVE` state) before
trusting the timestamps. With the PTP container (`ptp-container`, below), name
the service, `... up -d --force-recreate monitoring`: the PTP container keeps
running, and PTP and the PPS are left alone.

A host installed from an archive has no checkout to pull (`/opt/monitoring` has
no `.git`): run `install-docker.sh --archive <new archive>` again, with the
deployment's settings (its `.env` records them; the `MONITORING_*` names if
they were overridden). It rebuilds the image and replaces the container the
same way.

On a second host of the same architecture, copy the image instead of building it
twice, then run step 3 there. An image built with the PicoScope holds Pico's
`libps2000a`: build it on each node that runs it instead.

```sh
ssh <built-host> 'docker save monitoring-service:latest' | ssh <other-host> 'docker load'
```

## Architecture

```
control client --JSON---> :9000 +
                                |  service/server.py (asyncio)
data consumer ----------> :9001 +    start -> monitor.py --output-addr 127.0.0.1:<ingest>
                                |    broker fans the ingest lines out to consumers
                                +-> monitor.py -> reader / unix_time / data_collector
```

See [../docs/architecture.md](../docs/architecture.md) and the ADRs for the
measurement pipeline itself.

## Build

Build context is the repository root, with the submodule of each selected
driver checked out:

```sh
git submodule update --init --recursive ppk2
docker build -f docker/Dockerfile -t monitoring-service .

# with the PicoScope as well
git submodule update --init --recursive ppk2 picoscope_mso
docker build -f docker/Dockerfile --build-arg DRIVERS=ppk2,picoscope -t monitoring-service .

# on a host without PPS/PTP (a Pi 4B or 5, a PC): no GPIO extra
docker build -f docker/Dockerfile --build-arg GPIO_EXTRA= -t monitoring-service .
```

The `GPIO_EXTRA` build argument is the board's uv extra (lgpio + gpiozero):
`cm4` by default, `cm5`, or empty for none, on arm64 or x86_64 (ADR 0019). The
board's model is not visible at build time, so `install-docker.sh` picks it
from the host's, as `install.sh` does (`cm4` on a CM4, `cm5` on a CM5, none
elsewhere; `GPIO_EXTRA` overrides it). Without the extra, runs fall back to
`--no-pps-ptp`, the only mode a board without the PPS output pin or the GPIO
can run. The `DRIVERS` build argument selects the drivers, as
`install.sh`'s `DRIVERS` does: `ppk2` by default (the `ppk2` extra, pyserial),
`ppk2,picoscope` or `picoscope` for the PicoScope (the `picoscope` extra, plus
Pico's native `libps2000a` from Pico's apt repository,
`https://labs.picotech.com/picoscope7/debian/`). This project never
redistributes `libps2000a`: build such an image on the node that runs it, and
never push it to a registry. Build on the host that runs it (or with `docker
buildx --platform linux/arm64` for a Pi). `adecwatts` adds the Adecwatts MV2
driver (the `adecwatts` extra, pyserial; submodule `adecwatts`).

## An Adecwatts MV2 host

The MV2 is a records driver ([ADR 0021](../docs/adr/0021-record-drivers.md)):
the service needs its TOML, named by `MONITORING_ADECWATTS_CONFIG`, and the
container needs its serial port. `install-docker.sh` does both when
`DRIVERS` includes `adecwatts`, from two required settings:

```sh
sudo DRIVERS=adecwatts \
     ADECWATTS_CONFIG=/path/to/bench.toml \
     ADECWATTS_PORT=/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0 \
     ./install-docker.sh
```

The install wizard (`setup.sh`, the `.run` file) asks for both when the MV2 is
selected: the TOML's path, and the port among the CP2102 links of
`/dev/serial/by-id`.

It installs the TOML as `adecwatts.toml` and an override beside the manifest,
names the override in the `.env` (`COMPOSE_FILE`, so a `docker compose` run
from that directory uses both files), and starts both:

- **The MV2 alone** (`DRIVERS=adecwatts`):
  [`docker-compose.adecwatts.yml`](docker-compose.adecwatts.yml). Safe and
  explicit: the container is not privileged and sees one device, the MV2's
  port, at the same path inside and out, so one TOML serves the host and the
  container (the TOML must name the port as `ADECWATTS_PORT` does). Trade-off:
  the container refuses to start while that port is absent; after a USB
  re-enumeration, `docker compose ... up -d --force-recreate` maps it again.
  Unprivileged, the container cannot run the PPS/PTP stack: the stack is
  `none` by default, `host` and `ptp-container` are accepted, `container` is
  refused. MV2 runs are
  timestamped on the host clock anyway.
- **Beside another driver** (`DRIVERS=ppk2,adecwatts`, for instance):
  [`docker-compose.adecwatts-privileged.yml`](docker-compose.adecwatts-privileged.yml).
  The container stays privileged, as the other drivers and the PPS/PTP stack
  need, and mounts `/dev/serial` read-only: privileged mode copies the device
  nodes, not the `/dev/serial/by-id` links a TOML names its port by. Privileged
  root bypasses the port's exclusive mode (TIOCEXCL), so a reader on the host
  could open the port while the container reads it: keep one reader.

A TOML that is one of the files the deployment writes beside the manifest
(the manifest, the `.env`, an override, the PTP container's compose file,
whatever the stack, a `<driver>.toml`), or a `<driver>.toml` there that is
not a regular file (a link included), is refused before any change, for the
MCP39F511N's TOML as well.

One acquisition runs at a time on a node, whatever its driver.

## An MCP39F511N host

The MCP39F511N is the second records driver
([ADR 0023](../docs/adr/0023-driver-neutral-configuration.md)), deployed as
the MV2: the service reads its TOML from `MONITORING_MCP39F_CONFIG`, and the
container needs the meter's serial port (its UART bridge, an MCP2221 on the
ADM00706 board). `install-docker.sh` does both when `DRIVERS` includes
`mcp39f`, from two required settings:

```sh
sudo DRIVERS=mcp39f \
     MCP39F_CONFIG=/path/to/mcp39f.toml \
     MCP39F_PORT=/dev/serial/by-id/usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00 \
     ./install-docker.sh
```

It installs the TOML as `mcp39f.toml` and an override beside the manifest,
named in the `.env` after the MV2's (`COMPOSE_FILE`), with `MCP39F_PORT`:

- **Records drivers only** (`DRIVERS=mcp39f`, or `adecwatts,mcp39f` with both
  drivers' settings): [`docker-compose.mcp39f.yml`](docker-compose.mcp39f.yml),
  as the MV2 alone's: not privileged, the meter's port mapped at the same path
  inside and out (with the MV2, both ports); the PPS/PTP stack `none` by
  default, `host` and `ptp-container` accepted, `container` refused.
- **Beside the PPK2 or the PicoScope** (`DRIVERS=ppk2,mcp39f`, for instance):
  [`docker-compose.mcp39f-privileged.yml`](docker-compose.mcp39f-privileged.yml),
  as the MV2's privileged override: `/dev/serial` mounted read-only, and
  privileged root bypasses the port's exclusive mode: keep one reader.

The install wizard (`setup.sh`, the `.run` file) asks for both when the MCP39F
is selected: the TOML's path, and the port among the MCP2221 links of
`/dev/serial/by-id`.

## Run on a CM4 (or CM5) on an IO board, with a PPK2

PTP needs the host NIC, so use the host network (this also exposes the TCP ports
on the host). PTP/PPS, GPIO and USB need broad access:

```sh
docker run --name monitoring-service \
  --network host \
  --privileged \
  --stop-timeout 35 \
  -v /dev/bus/usb:/dev/bus/usb \
  -e PTP_IFACE=eth0 \
  monitoring-service
```

or with compose:

```sh
docker compose -f docker/docker-compose.yml up --build
```

### Permissions

`--privileged` is the simplest starting point: it grants every device present
when the container starts. To tighten it, drop `--privileged` and pass the
specific capabilities and devices instead:

- `--cap-add SYS_TIME` -- `phc2sys` disciplines `CLOCK_REALTIME` (shared with the
  host);
- `--cap-add NET_ADMIN --cap-add NET_RAW` -- `ptp4l` configures the NIC;
- `--device` for each device of the table below the host has, and for the
  PicoScope `--device-cgroup-rule 'c 189:* rmw'` (USB device nodes) beside the
  `/dev/bus/usb` mount.

Note: `phc2sys` sets the **host** clock (`CLOCK_REALTIME` is not namespaced).

### Devices

| Device | Used by | Purpose |
|--------|---------|---------|
| `/dev/ptp0` | testptp / ptp4l / phc2sys | PTP clock + PPS output |
| `/dev/ttyACM0` | PPK2 driver (pyserial) | PPK2 serial link |
| `/dev/gpiochip0` | gpiozero (lgpio) | GPIO17 -> digital D1 (serialized Unix time) |
| `/dev/bus/usb` (mounted) | PicoScope driver (`libps2000a`, libusb) | the unit's USB device |

If `PPK2_API.list_devices()` does not see the PPK2 with `--device` alone, run with
`--privileged` (it grants access to `/sys`, which pyserial uses to enumerate).

The PicoScope is reached through `/dev/bus/usb`, mounted from the host rather
than copied at the start, so a unit plugged in or re-enumerated afterwards,
under a new device number, stays reachable. The service runs as root in the
container, and the device nodes belong to root, so it needs no udev rule (Pico's
package writes one only where udev runs, not in the image). Nothing else may
hold the unit open: a PicoScope another process holds is invisible
(`device_not_found`).

### PTP: host vs. container

The PPS/PTP stack -- the PPS output (`pps-enable`), `ptp4l` and `phc2sys` -- runs
in **one** place, all of it (ADR 0016). Never run part of it on the host and part
in the container: two `ptp4l` instances fight over the NIC's PTP ports, two
`phc2sys` over `CLOCK_REALTIME`, and two PPS setups over the PHC's pin.
`MONITORING_PTP_STACK`, which `install-docker.sh --ptp` writes into the `.env`
(and exports to Compose, so that one inherited from the shell does not win),
chooses:

- `container` (the default): the entrypoint runs the three. The host's units
  (`install.sh`) must be stopped and disabled; `install-docker.sh` offers to do it
  (`sudo systemctl disable --now ptp4l-client.service phc2sys-client.service
  pps-enable.service` by hand).
- `host`: the container runs none of them, and reuses the host-disciplined
  `CLOCK_REALTIME` and the host's PPS. The three host units must be active
  (`sudo ./install.sh --ptp host`; the install wizard runs it first when they
  are not); `install-docker.sh --ptp host` refuses otherwise, before building.
- `none` (ADR 0019): no stack in the deployment, on a host without PPS/PTP (a
  Pi 4B or 5, a PC, a CM4 without a grandmaster). The container runs none of
  the three; `install-docker.sh --ptp none` neither checks nor retires the
  host's units and stops no container itself, but its `docker compose up -d
  --remove-orphans` recreates the monitoring container as needed and removes
  the project's former PTP container, if any. PPK2 and PicoScope
  acquisitions use `--no-pps-ptp`: by themselves in an image without the GPIO
  extra, through `pps_ptp: false` otherwise (the MV2 and the MCP39F511N
  timestamp their own lines and take no PPS/PTP).
- `ptp-container` (ADR 0022): the three run in a container of their own, the
  PTP container `<container>-ptp`
  ([docker-compose.ptp.yml](docker-compose.ptp.yml), the same image with
  `MONITORING_ROLE=ptp`), beside the monitoring container, which runs none of
  them. The PTP container is not privileged: `SYS_TIME` (`phc2sys`),
  `NET_ADMIN` (`ptp4l`'s hardware timestamping), `/dev/ptp0` and the host
  network. The host's units are retired as for `container`; it works with
  records drivers only (the MV2, the MCP39F), whose unprivileged container
  cannot run the stack.
  Recreating the monitoring container alone (an update, the MV2's port after a
  re-enumeration) leaves PTP and the PPS running; its logs:
  `docker logs -f <container>-ptp`. Moving to it from `container`
  (`--ptp-only` included) stops the old container, the one the `.env` in
  place names (the container name may change within the project), when it is
  that project's monitoring container and running or restarting, before the
  PTP container starts, so that two stacks never run at once; and every
  deployment runs `up -d --remove-orphans`, so moving away from it removes the
  PTP container. `--ptp-only` (`PTP_ONLY=1`) deploys the PTP container alone,
  for a bare-metal install whose stack it runs (`install.sh --ptp
  ptp-container`); it refuses the records drivers' settings (`ADECWATTS_*`,
  `MCP39F_*`) and requires none, whatever `DRIVERS`.

In each, `ptp4l` runs through `services/ptp4l-compat.sh`, which adds
`--ptp_minor_version=0` only where `ptp4l` accepts it: linuxptp 4.x (Debian 13)
sends PTP 2.1 by default, for which the CM4's PHY returns no transmit timestamp,
and `ptp4l` never reaches `SLAVE`; 3.1.1 (this Bookworm image) refuses the option.

### The PPS stops while the node keeps running

The periodic output of the NIC PHC has been observed to die on a long-running
node. Nothing in the logs points at it: `ptp4l` stays `SLAVE` and `phc2sys` keeps
sub-microsecond offsets, but the PPK2 no longer sees a pulse on D0, so an
acquisition in PPS/PTP mode writes no row: it logs `no pps after <n> samples`
about once a second, then ends after 10 s of samples without an edge with
`no PPS edge on D0 for 10 s: ending the acquisition` (collector exit code 2,
[ADR 0017](../docs/adr/0017-end-a-pps-ptp-acquisition-without-pps.md)); the
service is `idle` again (or `powering` inside a power-only session). The same
acquisition with `--no-pps-ptp` streams normally, which is the quickest way to
tell this apart from a PPK2 or wiring fault.

Re-arming the output repairs it in place -- no reboot, no NIC restart:

```sh
docker exec monitoring-service /opt/monitoring/bin/testptp -d /dev/ptp0 -L0,2
docker exec monitoring-service /opt/monitoring/bin/testptp -d /dev/ptp0 -p 1000000000
```

Timestamps then land exactly on second boundaries again (`1786014328.000000`),
which is the signature to check. `entrypoint.sh` does this by itself at every
start, once `ptp4l` reports `SLAVE` (`PPS_REARM_TIMEOUT`, `PPS_REARM_INTERVAL`),
so restarting the container is the other way out.

## Status

Validated end-to-end on the CM4 bench (Raspberry Pi Compute Module 4): the arm64
image builds, the in-container PTP converges (ptp4l SLAVE, phc2sys offset ~tens of
ns), a real PPK2 acquisition streams over the data socket with PPS-aligned Unix
timestamps, and `docker stop` powers the DUT off cleanly.

Built with `DRIVERS=ppk2,picoscope`, validated on the PicoScope testbed (CM4,
PS2206B MSO): the service's PicoScope sessions in the container, with
`pps_ptp` false and true, give what they give bare metal
([ADR 0013](../docs/adr/0013-multi-driver-monitoring-architecture.md), addendum
A13). `sudo DRIVERS=ppk2,picoscope ./install-docker.sh` deploys it end to end,
through Debian's `docker-compose` 1.29.2 and through Compose v5.6.0 without
buildx (addendum A14).

With the host's units (`--ptp host`): validated on CM4 bench nodes, PPS
proven by data
([docs/hardware-validation.md](../docs/hardware-validation.md#benches)). The PTP
container (`--ptp ptp-container`, `--ptp-only`,
[ADR 0022](../docs/adr/0022-pps-ptp-stack-in-its-own-container.md)) is tested
in the default tier only: its bench has not run yet.

## Commands (control endpoint)

```
-> {"action":"start","params":{"time":30,"mode":"ampere_meter","voltage":3300,"samples":1000,"pps_ptp":true}}
<- {"status":"ok","session_id":"...","argv":["-t","30","-m","ampere_meter","-v","3300","-s","1000","--output-addr","127.0.0.1:NNNNN"]}
-> {"action":"status"}   <- {"status":"ok","state":"running","session_id":"...","started_at":...,"consumers":1,...}
-> {"action":"stop"}     <- {"status":"ok","stop":"graceful","rows":12000}
-> {"action":"ping"}     <- {"status":"ok"}
-> {"action":"power_only","params":{"voltage":3300}}
<- {"status":"ok","session_id":"...","argv":["--hold","-m","ampere_meter","-v","3300"]}
-> {"action":"power_off"} <- {"status":"ok","stop":"powered_off"}
```

The `params` mirror the CLI options (`time`, `mode`, `voltage`, `samples`,
`pps_ptp`, `debug`, `verbose`, and the driver selection `driver`, `device`,
`pico_range_mv`, `pico_shunt_ohm`, `pico_gain`, `format`, `channels`); all are optional and fall back
to the CLI defaults, except `pico_shunt_ohm` and `pico_gain`, which a
`"driver": "picoscope"` start requires. An absent `driver` is the PPK2, with the
argv it always had. A PicoScope `start` needs an image built with `picoscope`
in `DRIVERS` ([Build](#build)); in another it is answered `ok`, then its session
ends with the error in the service's log. See
[Selecting the driver](../docs/service-protocol.md#selecting-the-driver-driver-device-pico_-format-channels). Invalid values get
`{"status":"error","code":"invalid_params","message":"..."}`. A second `start`
while one runs gets `code:"already_running"`. The full mapping is in
[../service/protocol.py](../service/protocol.py).

The service exposes a **subset** of the CLI: the measurements always stream on
the data socket (`-f`/`--file` CSV output is replaced by `--output-addr`).

## Power-only mode

Powering a DUT cabled in ampere-meter mode without acquiring (to flash firmware,
see [docs/usage.md](../docs/usage.md#programming-a-dut-cabled-in-ampere-meter-mode)) is
a control command, `power_only` ([ADR 0011](../docs/adr/0011-power-only-as-a-control-command.md)),
ended by `power_off` ([ADR 0020](../docs/adr/0020-stop-ends-acquisitions-power-off-ends-dut-power.md)):

```
-> {"action":"power_only","params":{}}   <- {"status":"ok","session_id":"...", ...}
-> {"action":"status"}                   <- {"status":"ok","state":"powering", ...}
   ... flash the DUT from the host (esptool, pio run -t upload, ...) ...
-> {"action":"power_off"}                <- {"status":"ok","stop":"powered_off"}
```

`status` reports `powering` (not `running`) and no `data_lag_s`, since nothing is
being measured. A `start` during a power-only session acquires inside it, the
DUT staying powered, and `stop` then ends that acquisition only
([ADR 0014](../docs/adr/0014-hold-dut-power-across-acquisitions.md)); `stop`
never ends the session, and `power_off` is refused while an acquisition runs
inside it.
`power_only` during an acquisition gets `already_running`. `docker stop` ends a
power-only session and powers the DUT off, like any other. Details in
[../docs/service-protocol.md](../docs/service-protocol.md#power_only-powering-a-dut-without-acquiring).

### Without the service

The CLI still does this on its own, which is the route on a node with no service
running (or an `install.sh` deployment -- see the
[docs/usage.md](../docs/usage.md#programming-a-dut-cabled-in-ampere-meter-mode)). Inside the
container:

```sh
# DUT powered, no acquisition (returns immediately, the process stays in background)
docker exec -d -w /opt/monitoring monitoring-service .venv/bin/python monitor.py --power-only

# power the DUT off again
docker exec -w /opt/monitoring monitoring-service .venv/bin/python monitor.py --power-off
```

`-w /opt/monitoring` is required: the `process.pid` guard file that `--power-off`
reads is relative to the working directory, and that is where the service keeps
it too.

Caveats, all of them consequences of bypassing the service while it is running -
prefer the `power_only` command, which has none of them:

- **Do not send `start` while an out-of-band power-only process is active.** The
  service unlinks a stale `process.pid` before spawning, so the `start` reply is
  still `{"status":"ok"}` but the acquisition fails to open the PPK2, which the
  power-only process holds open (an exclusive open, after its retries):
  `status` goes back to `idle`, no line is streamed, *and* the power-only
  process is orphaned -- its PID file is gone, so `--power-off` can no longer reach it.
  Recover with `docker exec monitoring-service /bin/sh -c "kill -ALRM <pid>"`
  (SIGALRM ends power-only cleanly and powers the DUT off). The service's own
  `power_only` sessions are not affected: a `start` runs inside one.
- Conversely, starting power-only during an acquisition fails on monitor.py's
  PID guard (the acquisition's `process.pid`).
- Stop an out-of-band power-only **before** `docker stop`: only PID 1 gets the
  SIGTERM, and an exec'd process is not one of its children, so it is SIGKILLed
  with the container and the DUT is not powered off cleanly.

## Example clients

[service/README.md](../service/README.md) gives one demo per command and flow
(start and stop, `status`, `power_only`, acquisitions inside a power-only
session, the PicoScope), how to reach a node, and each demo's expected output.
[service/client_example.py](../service/client_example.py) starts a run and prints
the streamed measurements:

```sh
python -m service.client_example --time 10 --voltage 3300 --samples 100
# (against a remote host:)  --control-addr PI:9000 --data-addr PI:9001
```

`--driver`, `--device`, the `--pico-*` options, `--format` and
`--channels` select the driver, its unit and its lines as the CLI's do; options left out are left to the service's defaults.

Or by hand:

```sh
# stream the measurements
nc <pi> 9001 &
# start a 10 s acquisition at 3300 mV, 100 samples/s
printf '{"action":"start","params":{"time":10,"voltage":3300,"samples":100}}\n' | nc <pi> 9000
```

## Shutting down

`docker stop` sends `SIGTERM` to the service, which stops the active session
gracefully before exiting: `SIGALRM` to the process `monitor.py` recorded in
its PID file (an acquisition's reader, or a power-only session's hold), its
own stop path: the acquisition or the hold ends, and a PPK2 powers its DUT
off. A session that does not end in time is escalated to `SIGTERM`, then
`SIGKILL`, of its process group.

That shutdown can take about 30 s: the acquisition's backlog drains for up to
10 s, then each escalation step waits 5 s, and an acquisition inside a
power-only session ends before the session itself (`service/stopping.py`).
Docker kills a container still running 10 s after `SIGTERM` by default, which
can cut the flush short or, inside a power-only session, come before the DUT
is powered off, so both compose files set `stop_grace_period: 35s`,
`install-docker.sh` stops and recreates the container with the same budget,
and a plain `docker run` takes `--stop-timeout 35`. The bare-metal unit
(`services/monitoring-service.service`) has `TimeoutStopSec=35` for the same
reason. Stop a container created without it (by an older install, or a
`docker run` without the option) with `docker stop -t 35`.

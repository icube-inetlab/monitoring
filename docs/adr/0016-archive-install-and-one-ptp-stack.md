# ADR 0016 -- Install from an archive; the PPS/PTP stack on the host or in the container, never split

Status: Accepted (maintainer, 2026-10-20); implemented 2026-10-20

## Context

Both installers fetched the code by cloning the repository from the forge.
The forge was private then: a host without credentials for it (the bench's
`custom-22`, for one) could not be installed, and the project could not be
handed to anyone outside it.

The PPS/PTP stack is three pieces: the PHC's PPS output (`pps-enable`),
`ptp4l` (the NIC's PHC to the grandmaster) and `phc2sys` (the system clock to
the PHC). `install.sh` installed them as host units, always; the container's
entrypoint ran the same three, always. `install-docker.sh` stopped the host's
units when it found them active, but did not disable them, so a reboot brought
them back beside the container's: two `ptp4l` on the NIC, two `phc2sys` on
`CLOCK_REALTIME`, two PPS setups on one pin. Without a terminal it only warned.
The only documented way to keep the host's stack with the container was to edit
`entrypoint.sh`.

And the host units did not work on Debian 13 (ADR 0013 A15): linuxptp 4.x
sends PTP 2.1 by default, the CM4's BCM54210PE returns no transmit timestamp
for a 2.1 Delay_Req, and `ptp4l` loops from UNCALIBRATED to FAULTY.
`--ptp_minor_version=0` fixes 4.x, but linuxptp 3.1.1 (Debian 12, the image's
base) refuses it. `custom-22` ran on a drop-in that added it.

## Decision

Maintainer decisions of 2026-10-20:

1. **An archive in place of a clone.** `install.sh` and `install-docker.sh`
   take `--archive PATH|URL` (or `ARCHIVE`), a `.zip`, `.tar.gz` or `.tgz`; the
   format follows the extension, and `unzip` is installed if missing.
   `make-archive.sh` builds it from a checkout: the commit checked out and each
   driver submodule checked out, each at the commit the project pins (another
   commit is refused, a submodule not checked out is left out), under one
   top-level `monitoring/`, with `ARCHIVE_VERSION` naming the commits.
   - Committed content only (`git archive`). This excludes
     local, unversioned agent instructions, bench results and `.venv`.
     `documentation/data/` (112 MB of the report's raw CSV) is left out, as
     `.dockerignore` leaves it out of the image, for about 10 MB instead of 120.
   - The installers refuse an archive without `monitor.py`, or without a
     selected driver's submodule; `install-docker.sh` also one without
     `docker/`, and `REPO_URL` or `REPO_REF` given with an archive.
   - `install.sh` replaces `/opt/monitoring`'s code and keeps its `.venv` and
     `bin/` (uv, testptp); it refuses to overwrite a git checkout there.
   - The `ppk2` driver is GPL-2.0, and its `LICENSE` travels with it, as in a
     clone (ADR 0002): the archive is an aggregate, like the repository.
     *Superseded by [ADR 0002](0002-ppk2-driver-as-gpl-submodule.md)
     amendment 1: an archive that includes `ppk2/` is treated as a combined
     work under GPL-2.0 as a whole.*
2. **One place for the whole PPS/PTP stack**, chosen at install: `--ptp
   host|container` (or `PTP_STACK`); on a terminal the installer asks, and
   without one it keeps its earlier behaviour (`install.sh` host,
   `install-docker.sh` container). Never a mix:
   - `install.sh` host installs the three units, and refuses while a `ptp4l` or
     `phc2sys` that is not its units' runs (a container's stack). container
     installs none, and stops and disables the host's units in use; it asks
     first, and refuses without a terminal unless `STOP_HOST_PTP=1`.
   - `install-docker.sh` container stops and disables (no longer only stops)
     the host's units in use, under the same rule; without a terminal it now
     refuses, where it warned. host refuses before any change unless the three
     host units are active, and the container runs none of the stack.
   - The entrypoint reads `MONITORING_PTP_STACK` (`container`, the default, or
     `host`). The deployment compose file passes it from the `.env`
     `install-docker.sh` writes beside it.
3. **`ptp4l` through `services/ptp4l-compat.sh`**, in the unit and in the
   entrypoint: it adds `--ptp_minor_version=0` when `ptp4l
   --ptp_minor_version=0 -v` succeeds. ptp4l parses its options in order, so
   4.x accepts the option and `-v` exits 0, while 3.1.1 rejects it (exit 255).
   Observed on Debian 12 (3.1.1) and 13 (4.2) containers, 2026-10-20. The probe
   runs at every start, so a linuxptp upgrade needs no reinstall; `exec` keeps
   the PID that systemd and the entrypoint's supervisor watch.
4. **Deployment names.** `install-docker.sh` takes the image, container and
   Compose project names (`MONITORING_IMAGE_NAME`, `MONITORING_CONTAINER`,
   `MONITORING_PROJECT`) and the endpoints (`MONITORING_CONTROL_ADDR`,
   `MONITORING_DATA_ADDR`); the compose files interpolate them, defaulting to
   the earlier fixed values. The `.env` records them with
   `COMPOSE_PROJECT_NAME`, so a later `docker compose` in that directory finds
   the same project without `-p`. A test deployment then runs beside a
   deployment it must not touch.

## Consequences

- A host with no access to the forge installs from a file copied to it; the
  `custom-22` bench below was installed that way.
- A host's clock and PPS have one owner whatever the install order; a
  non-interactive `install-docker.sh` on a host whose units are in use now
  fails instead of deploying a conflict, until `STOP_HOST_PTP=1` or `--ptp
  host`.
- `install.sh` on Debian 13 brings up a working `ptp4l` without a drop-in; the
  image's 3.1.1 runs as before.
- Not changed: the host's `pps-enable` arms the PPS once, at boot or install,
  before `ptp4l` reaches SLAVE, and never re-arms it, where the entrypoint
   re-arms it once SLAVE (`17cf473`). Reported and left open at the time.
   A1 fixed it.
- Tests: `tests/test_install_sh.py`, `tests/test_install_docker_sh.py` (both
  extended), `tests/test_entrypoint_sh.py` and `tests/test_make_archive.py`, all
  default tier.

## Bench validation (2026-10-20)

On `custom-22` (CM4, Debian 13, kernel 6.18 rpt, PPK2 `E761E53F` in
ampere-meter wiring), the maintainer away. The node has no credentials for the
forge: every install below came from `make-archive.sh`'s archives of `0fd8225`
(10.6 MB `.zip`, 10.5 MB `.tar.gz`), copied to it with the two scripts. Its
monitoring-viz deployment ended first (the hold had ended, the service was
idle; the maintainer chose no relaunch), then V1 ran on the node's host units
as found, and their drop-in, units and linuxptp were removed. Each run: PPS/PTP,
20 s at `-s 100`, ampere meter.

| Step | Result |
|---|---|
| V1 on `0fd8225`, the host units as found | all six steps pass: arm64 default tier 1104 passed, 26 skipped; device tier 5 passed; `--check`; 19 contiguous seconds of exactly 100 rows, PPS periods 99 998 to 100 002; `--no-pps-ptp` at 1 ms; `--power-only` and `--stop` |
| T1 `install.sh --archive <zip> --ptp host`, no terminal | installed in 1 min (uv, CPython 3.12, the build tools, `testptp` from master, linuxptp 4.2); ptp4l runs as `/usr/sbin/ptp4l --ptp_minor_version=0 ...` with no drop-in, SLAVE 10 s after start; `sudo monitoring`: 19 seconds of 100 rows, PPS periods 99 999 to 100 002 |
| T1 again over `ssh -tt`, `.tar.gz`, `host` typed at the prompt | reinstalled over the earlier tree, its `.venv` kept; its own units' ptp4l accepted |
| T2 `install.sh --ptp container` with the units active | refused without a terminal, nothing changed; with `STOP_HOST_PTP=1` installed, then the three units stopped and disabled |
| T3 `install-docker.sh --archive <zip> --ptp container`, names `monitoring-test`, endpoints 127.0.0.1:9100/9101 | built and started in 4.5 min beside the baseline's stopped container and image, both untouched; ptp4l 3.1.1 in the image runs without the option, SLAVE, PPS re-armed; through the service, 19 seconds of 100 rows |
| T4 `install.sh --ptp host` with the container's stack running | refused, naming its `ptp4l` and `phc2sys`; `docker compose -f <deploy dir>/docker-compose.yml down` without `-p` found the project through the `.env` |
| T4 `install-docker.sh --ptp host` with `phc2sys-client` stopped | refused before building, naming it |
| T4 `install-docker.sh --archive <zip> --ptp host`, the units active | the container runs only `service.server`; the host's ptp4l (4.2, with the option) and phc2sys are the only ones; through the service, 19 seconds of 100 rows, only the startup fault |

Every PPS/PTP run's rows are contiguous, strictly increasing and on the 10 ms
grid; each logged only the startup fault (a first Unix time unreadable or not
on time). Validation found that the system-wide `monitoring` ran only as
root because its venv's CPython was under `/root`. The issue predated this ADR
and was reported and left open until A2. The systemd tag for the wrapper's
stdout lines was `ptp4l-compat.sh` (fixed with `SyslogIdentifier=ptp4l`). The
host's PPS armed before SLAVE stayed alive here: the PHC kept the output the
earlier units had armed (ADR 0013 A25).

Afterwards the node went back to its 2026-10-12 baseline: the test container,
image and build cache removed, the install's tree, units, CLI, linuxptp, root's
uv files and the 13 packages it added removed, the `monitoring-service`
container started. One package stays upgraded: `libexpat1` 2.8.3 to 2.9.0, a
Debian security update pulled in with `libexpat1-dev`.

## Addenda

### A1 -- The host's `pps-enable` re-arms the PPS once `ptp4l` is SLAVE (2026-10-20)

`pps-enable.service` armed the PHC's periodic output once, at boot, before
`ptp4l` was SLAVE, and never again; `install.sh` even started it before the
PTP client units. An output armed that early can stay dead without an error
(ADR 0013 A23, A25). The container's entrypoint re-arms it once SLAVE
(`17cf473`); the host stack did not. The maintainer chose (2026-10-20) one
script in the existing unit, over a separate re-arm unit or a script shared
with the entrypoint:

- **`services/pps-enable.sh`** (`855529d`), which the unit now runs: it arms
  the PPS, asks `pmc -u -b 0 'GET PORT_DATA_SET'` every 2 s for `portState
  SLAVE`, at most 60 s (`PPS_REARM_INTERVAL`, `PPS_REARM_TIMEOUT`, the
  entrypoint's names and defaults), then arms it again; without SLAVE in time
  it re-arms anyway. A failed `testptp` still fails the unit (A4). The unit
  stays a oneshot with `RemainAfterExit=yes`, now `After=ptp4l-client.service`
  (ordering only), its journal tag `pps-enable`. `systemctl restart
  pps-enable` returns once re-armed. Unit names are unchanged, so are both
  installers' lists and the undo.
- **`install.sh` starts the PTP client units first** (`90a4224`), then
  `pps-enable`, whose wait then sees a running `ptp4l`.
- The same `pmc` query serves linuxptp 3.1.1 (the image, since `17cf473`)
  and 4.2 (the bench below). The entrypoint is unchanged.
- Tests (default tier): `tests/test_pps_enable_sh.py`, the script against stub
  `testptp`, `pmc` and `sleep` and the unit's text; `tests/test_install_sh.py`,
  the order. Each failed before its fix.

**Bench** on `custom-22` (CM4, Debian 13, linuxptp 4.2, PPK2 `E761E53F` in
ampere-meter wiring), from `make-archive.sh`'s archives of `0988f32` (before
the fix) and `90a4224`, the container stopped. Each run: `sudo monitoring -m
ampere_meter -t 20 -s 100 -V`, PPS/PTP, 2 min after the stack settled; times
CEST.

| Step | Result |
|---|---|
| `install.sh --ptp host`, `0988f32`, no terminal; R1 | `pps-enable` armed at 11:35:15, `ptp4l` started at 11:35:31 and was SLAVE at 11:35:40; R1: 19 seconds of 100 rows, PPS periods 99 996 to 100 003 |
| reboot 1, nothing restarted; R2 | `pps-enable` armed before `ptp4l` started; `ptp4l` then stepped the PHC by about 1.79e9 s (its first summary: max 1 792 489 162 388 323 328 ns, the PHC restarting near zero); R2: 19 seconds of 100 rows, PPS periods 99 997 to 100 002. A23's dead PPS **not reproduced** |
| `install.sh --ptp host`, `90a4224`, over it; R3 | `ptp4l` restarted at 11:42:45, then `pps-enable`: armed at 11:42:49, `ptp4l` SLAVE at 11:42:54.96, re-armed at 11:42:55.66; R3: 19 seconds of 100 rows, 99 997 to 100 002 |
| reboot 2, nothing restarted; R4 | `ptp4l-client` started, then `pps-enable`; armed, SLAVE at 11:46:08.99, re-armed at 11:46:10.29, the unit finished (9.65 s, `systemd-analyze blame`); R4: 19 seconds of 100 rows, 99 997 to 100 002 |
| baseline back, the container's stack; R5 | the entrypoint re-armed once SLAVE; R5: 18 seconds of 100 rows (two first frames rejected), 99 997 to 100 003 |

Every run's rows are contiguous, strictly increasing and on the 10 ms grid,
with only the startup fault. The fix runs as designed, at install and at boot.
What leaves an early-armed PPS dead is still unknown: here one armed before a
1.79e9 s step of the PHC survived it. The re-arm once SLAVE is the repair the
container has used since `17cf473`, and the one that revived A23's.

Afterwards the node went back to its baseline: the units, the tree, the CLI,
root's uv files (and the line uv's installer appends to root's `.bashrc` and
`.profile`, its `.zshrc` and fish configuration), the 12 packages the install
added and `linuxptp` back to removed-with-config, as found; the
`monitoring-service` container started. The before and after snapshots differ
only in times, PIDs, the PPK2's USB number and the service's ephemeral port.

### A2 -- `monitoring` runs for every user: uv and its CPython under `/opt/monitoring` (2026-10-20)

Found at this ADR's bench, older than it: `install.sh` runs `uv sync` as root,
and `.python-version` pins 3.12 (lgpio's prebuilt wheel), which neither Debian
12 (3.11) nor 13 (3.13) ships. uv downloaded CPython into its default
directory, `/root/.local/share/uv/python`; the environment's `python` is a
symlink to it, and `/root` is mode 700: `monitoring` failed for every other
user (`Permission denied`, exit 126), `sudo monitoring` worked. uv's official
installer, which `ensure_uv` ran, also left `uv` and `uvx` in root's
`~/.local/bin`, a line sourcing its `env` in root's `.bashrc` and `.profile`, a
`.zshrc`, a fish configuration and an install receipt; `ensure_uv` then
searched for uv to copy it. The install tier missed it all: it ran `monitoring`
as root. The maintainer chose (2026-10-20):

- **CPython under `/opt/monitoring/.python`** (`000d8d0`): `setup_python_env`
  exports `UV_PYTHON_INSTALL_DIR` (default `${INSTALL_DIR}/.python`, which a
  caller may override); `install_from_archive` keeps `.python` as it keeps
  `.venv`; `.gitignore` and `.dockerignore` list it.
- **An earlier install's environment is recreated** when `runuser -u nobody`
  cannot run its `python`. uv keeps an environment whose interpreter still
  satisfies 3.12, so a reinstall alone kept the link into `/root` (the install
  tier's second `uv sync` only checked the packages).
- **uv's installer, unmanaged** (`d1d46e7`): `UV_UNMANAGED_INSTALL` puts `uv`
  and `uvx` straight into `/opt/monitoring/bin`, edits no shell profile and
  writes no receipt; the search and copy are gone, and `PATH` no longer
  includes root's `~/.local/bin`.
- **uv's cache stays in `/root/.cache/uv`**: never needed to run, reused by a
  reinstall.

An install from before A2 keeps what the earlier installer left in root's home;
remove it by hand if unwanted: `/root/.local/bin/{uv,uvx,env,env.fish}`,
`/root/.local/share/uv`, the `env` line in `.bashrc` and `.profile`, `.zshrc`
(when uv created it), `/root/.config/fish/conf.d/uv.env.fish` and
`/root/.config/uv`. Undoing an install now takes its units, `/opt/monitoring`
(CPython included), `/usr/local/bin/{monitoring,uv}`, root's `.cache/uv` and the
packages it added. The image's CPython moves to `/opt/monitoring/.python` as
well; its container runs as root, otherwise unchanged (not rebuilt here).

Tests: in the default tier, `tests/test_install_sh.py` (the variable uv
receives, the probe's three cases, the archive keeping `.python`, `ensure_uv`
against a stub of uv's installer with an empty `HOME`); in the install tier,
`tests/install/Dockerfile` installs as an earlier version did (CPython in
root's home), reinstalls over it, checks that root's home holds nothing of uv's
installer, and runs `monitoring --help` and `--list-drivers` as `nobody`. Each
failed before its fix, the install tier with exit 126.

**Bench** on `custom-22` (CM4, Debian 13, PPK2 `E761E53F` in ampere-meter
wiring), the maintainer away, from `make-archive.sh`'s zip of `d1d46e7`, the
container stopped; times CEST.

| Step | Result |
|---|---|
| `install.sh --archive <zip> --ptp host`, no terminal | `uv` and `uvx` installed to `/opt/monitoring/bin`; the venv's `python` resolves to `/opt/monitoring/.python/cpython-3.12.15-linux-aarch64-gnu/bin/python3.12`; root's home gained only `.cache/uv`, `.bashrc` and `.profile` unchanged (607 and 132 B); `ptp4l` SLAVE, the PPS re-armed at 12:18:02 |
| Under the maintainer's account (groups `dialout`, `gpio`), no `sudo` | `monitoring --list-drivers`: `ppk2 (default): usable`; 2 min after SLAVE, `monitoring -m ampere_meter -t 20 -s 100 -V`, PPS/PTP: 18 seconds of 100 rows (two first frames rejected), PPS periods 99 996 to 100 003 |

The rows are contiguous, strictly increasing and on the 10 ms grid, with only
the startup fault. Afterwards the node went back to its baseline: the units,
the tree, the CLI, root's `.cache`, the 12 packages the install added and
`linuxptp` back to removed-with-config; the `monitoring-service` container
started (SLAVE, PPS re-armed). `dpkg -l` and root's home are as before.
The before and after snapshots differ only in times, PIDs, the PPK2's USB
number and the service's ephemeral port.

### A3 -- A fourth place: the PTP container (2026-10-29)

[ADR 0022](0022-pps-ptp-stack-in-its-own-container.md) adds `ptp-container`
beside `host`, `container` and `none`: the whole stack in a container of its
own, beside the monitoring container. Decision 2's rule is unchanged, one place
and never a mix, now across the host's units, the monitoring container and the
PTP container; the defaults without a terminal are unchanged.

### A4 -- A PPS the kernel refuses fails `pps-enable` (2026-12-23)

- **Gap.** `testptp` answers a refused request (`-L`, the pin's function; `-p`,
  the periodic output) with an error message alone, and exits 0. So A1's "a
  failed `testptp` still fails the unit" held for an unopenable `/dev/ptp0`
  only: with the PPS refused, the unit read `active`, and the container's
  entrypoint did not warn.
- **Decision (2026-12-23).** Both scripts take any line `testptp` writes on
  stderr as a failure. `pps-enable.sh` exits with status 1 and the unit reads
  `failed`, the kernel's reason in its journal; the entrypoint logs its warning
  and goes on, as for any other failure. Rejected: looking for the `okay` of an
  accepted request, whose wording may change in the `testptp.c` the host builds
  from Linux's `master`.
- **Consequence.** `install.sh --ptp host` stops where it starts `pps-enable`
  on a host whose clock refuses the PPS. The wizard already offers no PPS/PTP
  stack on a clock without a periodic output.

**Bench (2026-12-23)**, `custom-22` (CM4), its own `testptp`, a wrapper asking
for pin 9, which the PHC does not have:

| Command | Result |
|---|---|
| `testptp -d /dev/ptp0 -L9,2` | `PTP_PIN_SETFUNC: Invalid argument` on stderr, status 0 |
| `pps-enable.sh`, before | status 0, re-armed once `ptp4l` was SLAVE, as if the PPS were on |
| `pps-enable.sh`, after | status 1 at the first refusal, the message on stderr |
| the entrypoint's arming, after | `warning: testptp -L0,2 failed`, then the periodic output requested |
| `pps-enable.sh`, after, on the real pin | both armings accepted, status 0; two PPS/PTP runs follow, 18 and 19 seconds of 100 rows |

# ADR 0019 -- An install wizard in one self-extracting file, offering only what the host can use

Status: Accepted (maintainer, 2026-10-20); implemented and bench-validated
2026-10-20, with amendment 1 below; amendment 2 (2026-11-06) implemented,
not bench-validated; amendments 3 (2026-12-03) and 4 (2026-12-06)
implemented; wizard follow-ups F01-F06 below

## Context

Since ADR 0016 a host without access to the forge installs from an archive,
but the person installing still has to know which installer to run
(`install.sh` for bare metal, `install-docker.sh` for Docker), which flags and
variables to give (`--archive`, `--ptp host|container`, `STOP_HOST_PTP`,
`DRIVERS`, `MONITORING_*`), and which of them this host can use at all.

Two facts decide most of it:
- **Board.**
  - Only a CM4 or a CM5 has the PHC's PPS output pin (`sync_out`). The PPS/PTP mode also needs the GPIO that sends the serialized Unix time (GPIO17 to D1).
  - A Pi 4B or a Pi 5 has no `sync_out`.
  - A host that is not a Raspberry Pi has no such GPIO.
  - Runs there can only use `--no-pps-ptp`. They fall back to it by themselves when gpiozero is absent (`monitor.py` `_resolve_ppsptp`), which `install.sh` arranges by installing the GPIO extra on a CM4 or CM5 only.
- **The PPS/PTP stack in place** (ADR 0016): the host's units, a container's stack, or none.

Beside these, the Docker image could not serve a host without PPS/PTP. It
forced the `cm4` extra, and its entrypoint knew only `container` and `host`.
On bare metal, the TCP service (ADR 0006) ran only by hand (`setsid`), so it
did not survive a reboot.

## Decision

Maintainer decisions of 2026-10-20:

1. **A whiptail wizard, `setup.sh`.**
   - It sits at the repository root, beside the two installers.
   - It probes the host, offers only the options the host can use, asks what is left, and shows the installer's command.
   - It then runs that installer with every answer as a flag or a variable. Stdin is `/dev/null` and `DEBIAN_FRONTEND=noninteractive`, so the installer asks nothing.
   - whiptail is used, rather than Python, so nothing must be installed before the wizard runs. It is the newt front end of debian-installer and raspi-config, and is present on the bench's Debian 13 nodes.
   - Cancel or Esc goes back one step (amendment, 1).
   - `--dry-run` probes and asks, prints the command, and changes nothing. It runs without root.
   - The output is appended to `/var/log/monitoring-install.log`.
2. **One file to copy: `make-archive.sh -o X.run`.**
   - The file is a POSIX `sh` header, followed by the same `.tar.gz` that `-o X.tar.gz` writes.
   - The header holds the payload's size and sha256 and refuses a damaged copy.
   - `sudo sh X.run [--dry-run]` unpacks the payload into a temporary directory, then runs its `setup.sh --archive <the payload>`.
   - `sh X.run --extract DIR` only unpacks it, for the installers' own flags.
   - The `.zip` default is unchanged.
3. **Board policy, from `/proc/device-tree/model`.**

   | Model | PPS/PTP stack offered |
   |---|---|
   | Compute Module 4 | yes, if `/dev/ptp0` has a periodic output and `eth0` exists |
   | Compute Module 5 | the same; a note says direct USB loses PPK2 samples and asks for an external USB 2.0 or USB 3 hub, powered or bus-powered |
   | Raspberry Pi 4 / 400, 5 / 500, older models | no (no `sync_out`); the Pi 5 note retains the reported USB loss and says its hub workaround is unvalidated |
   | anything else | no (no GPIO for the serialized Unix time) |

   - The PHC probe reads sysfs only (`/sys/class/ptp/ptp0/n_periodic_outputs`, `/sys/class/net/eth0`), since `ethtool` is not installed on the nodes. The units and the entrypoint use `ptp0` and `eth0`.
4. **The stacks offered** follow ADR 0016's rules, never two stacks. `none` is always offered.

   | Target | `host` | `container` |
   |---|---|---|
   | bare metal | no `ptp4l`/`phc2sys` outside the host's units | such a stack runs (a container's) |
   | Docker | the host's three units are active, or `install.sh --ptp host` can install them first (amendment 2) | always |

   - When the chosen stack is `container` and the host's units are in use, a consent screen precedes `STOP_HOST_PTP=1`.
   - The wizard reads the PTP state through `install.sh`'s own `host_ptp_units_in_use` and `foreign_ptp_processes`.
5. **No PPS/PTP is the installer's business only; `monitor.py` is unchanged.**
   - Bare metal with `none` is `INSTALL_SERVICES=0`.
   - On a board without the GPIO extra, runs fall back to `--no-pps-ptp` by themselves.
   - On a CM4 or CM5 with `none`, gpiozero is installed, so the final screen says to give each acquisition `--no-pps-ptp` (CLI) or `pps_ptp: false` (service).
6. **Docker on any arm64 or x86_64 host.**
   - The Dockerfile's `GPIO_EXTRA` build argument (default `cm4`, so a manual build is unchanged) replaces the forced `cm4`. Empty installs no GPIO extra.
   - `install-docker.sh` picks it from the board as `install.sh` does: `cm4` on a CM4, `cm5` on a CM5, none elsewhere. `GPIO_EXTRA` overrides it.
   - **Behavior change:** an image built by `install-docker.sh` on a Pi 4B no longer carries gpiozero. Its runs fall back to `--no-pps-ptp`, which is the only mode that board can run.
   - `install-docker.sh --ptp none` checks and retires nothing, and writes `MONITORING_PTP_STACK=none`.
   - The entrypoint accepts `none` and runs no stack, as with `host`.
7. **The TCP service as a host unit.**
   - `install.sh --tcp-service` (`TCP_SERVICE=1`) installs `services/monitoring-service.service`. The unit runs `python -m service.server` in `/opt/monitoring` as root, as the container does.
   - The endpoints go to `/etc/default/monitoring-service` (`MONITORING_CONTROL_ADDR`/`DATA_ADDR`).
   - `KillMode=mixed` and `TimeoutStopSec=10` mirror tini under `docker stop`: SIGTERM to the server, which ends its run, then SIGKILL to what remains (35 s since ADR 0006, amendment 1).
   - Without the flag, an installed unit is left as it is.
8. **Other wizard steps:**
   - drivers, preselected from the USB devices present (PPK2 `1915:c00a`, Pico vendor `0ce9`), never excluded;
   - a warning for the PicoScope on bare metal without `libps2000a`;
   - adding the `sudo` user to the existing groups among `dialout` and `gpio`;
   - for Docker, the image, container and project names, the deployment directory and the endpoints (ADR 0016 s4), so that a test deployment leaves another one's files alone;
   - warnings for ports already in use and download hosts that do not answer;
   - installing `curl`, which the installers use and never install.

## Consequences

- One file, copied by any means, installs a host without the forge, and the
  person installing needs to know neither the installers nor their flags.
  Both installers keep working on their own: the wizard only builds their
  command.
- A host without PPS/PTP (a Pi 4B or 5, a PC) gets an install without the
  stack, in Docker as well; an install never offers a stack the board cannot
  use.
- The installs still download what ADR 0016 listed: apt packages, uv,
  CPython, PyPI packages, testptp.c, and Docker with its base image. The
  wizard only warns when a host does not answer.
- No uninstall: the undo lists of ADR 0016 A2 and `services/README.md` still
  apply.
- Initial wizard validation used fake CM5 and Pi 5 device-tree models.
  On 2026-11-02 and 2026-11-06, raw and pipeline tests validated the USB hub
  workaround on a CM5 Lite / IO Board 5 with three hubs (one externally
  powered, two bus-powered, one of them USB 3.0); this was acquisition
  validation, not a new wizard installation. Pi 5 hardware and Docker on
  x86_64 remain unvalidated on a bench. See [hardware validation](../hardware-validation.md#cm5-usb-hub-workaround).

## Tests

Separate test agents added default-tier coverage in `tests/test_setup_sh.py`
(probes against fake device-tree, sysfs and `/dev` trees for each board class,
choices, commands, every screen on a pty with a whiptail stub that answers
only what a screen offers, dry runs as root and without curl). They also
extended `tests/test_install_sh.py`, `tests/test_install_docker_sh.py`,
`tests/test_entrypoint_sh.py` and `tests/test_make_archive.py`. The wizard runs
from a copy beside stub
installers, so a bug cannot reach the real installer. Hardening found one bug,
fixed before the first commit: after a Docker "Change" then "Keep", or with
bare-metal endpoints left over, the summary showed names and endpoints the
command did not pass; "Keep" now keeps the values shown, which the command
passes whenever one differs from `install-docker.sh`'s default. Default tier:
1465 passed, 21 skipped.

## Bench validation (2026-10-20)

On `custom-22` (CM4, Debian 13, PPK2 `E761E53F` in ampere-meter wiring),
from `make-archive.sh -o monitoring-ae44272.run` (10.6 MB, both drivers),
copied to the node; the wizard's answers came from a queue-driven stand-in for
whiptail under `script`, the installers ran as they would for a person. Each
acquisition: 20 s, `-s 100`, ampere meter, PPS/PTP, through the TCP service
with `service/client_example.py`, 2 min after `ptp4l` was SLAVE; times CEST.
The node's container service held an open-ended acquisition (3300 mV,
1000 S/s, no consumer, started 16:25, not ours); the maintainer had it
stopped first (`stop`: graceful). It was powering the node's ESP32 DUT, which
stays unpowered afterwards, at the maintainer's choice.

| Step | Result |
|---|---|
| Dry runs (before the commit; PC x86_64, then `custom-22` with its container's stack running) | PC: no PPS/PTP ("not a Raspberry Pi"), both targets, Docker with `--ptp none`; `custom-22`: CM4, `/dev/ptp0 (bcm_phy_ptp)`, 1 periodic output, the container's `ptp4l`/`phc2sys` seen, so bare metal offered `container` and `none`, not `host`; nothing written on the node |
| `.run` | `--extract` gives the `.tar.gz`'s tree; one flipped payload byte is refused; the temporary directory is removed |
| x86_64 image, `GPIO_EXTRA=` (dev PC) | no gpiozero, `ppk2` usable; `MONITORING_PTP_STACK=none` runs only `service.server` |
| B1: container stopped; `sudo sh X.run`, bare metal, `host`, the TCP unit on 127.0.0.1:9100/9101 | 11 screens; installed in 1 min; the three PTP units and `monitoring-service` active, `ptp4l` SLAVE, the PPS re-armed 19:54:38; `monitoring --list-drivers` under the maintainer's account: `ppk2` usable; through the unit's service: 18 seconds of exactly 100 rows (the startup fault only) |
| B2: `sudo sh X.run`, Docker, `container` after the consent screen, names `monitoring-test`, `/opt/monitoring-test-docker`, 127.0.0.1:9200/9201 | 16 screens; built and started in 4.4 min; the host's PTP units stopped and disabled, the container's `ptp4l`/`phc2sys` the only ones, SLAVE 20:02:13 and the PPS re-armed; `.env` in the test directory, the baseline's `/opt/monitoring-docker` untouched; through its service: 18 seconds of exactly 100 rows |

Every run's rows are contiguous, in order and on the 10 ms grid. Afterwards
the node went back to its baseline: the test deployment, its image and its 8
build-cache entries, the units and `/etc/default/monitoring-service`,
`/opt/monitoring`, `/usr/local/bin/{monitoring,uv}`, root's `.cache`, the 12
packages the install added and `linuxptp` back to removed-with-config; the
`monitoring-service` container started, SLAVE, the PPS re-armed. `dpkg -l` is
identical. The before and after snapshots differ in times, PIDs, the PPK2's
USB number, the container's start, and the DUT's USB device, absent with
its power.

## Amendment 1 (maintainer, 2026-10-20, after the bench)

1. **Esc goes back one step on every screen.** On a yes/no question whose No
   is an answer (the bare-metal TCP service, the groups, Docker's
   Change/Keep), Esc counted as No and the wizard moved on; it now goes back,
   as on the menus, inputs and the other yes/no screens, and changes no
   answer. Only the No button (or Keep) answers no.
2. **The consent to stop the host's PTP units focuses Back** (`--defaultno`):
   Enter alone never stops and disables them. Back or Esc returns to the
   PPS/PTP menu without `STOP_HOST_PTP`.
3. **An empty `FORCE_EXTRA` installs no GPIO extra.** `install.sh` no longer
   reads the board model when `FORCE_EXTRA` is set but empty, so an image
   built with `GPIO_EXTRA=` (decision 6) gets no gpiozero even where a build
   could see `/proc/device-tree/model`; checked before on x86_64 only. Unset,
   the model decides, as before.
4. **shellcheck runs in CI.** The `pytest` job installs shellcheck, and the
   shellcheck tests of `tests/test_setup_sh.py` and `tests/test_install_sh.py`
   fail instead of skipping there when it is missing.

## Amendment 2 (maintainer, 2026-11-06): the host's units for a Docker install

The bench nodes `custom-22`, `custom-23` and `wifi-sut-1` run the PPS/PTP
stack in the host's units and the TCP service in Docker. Each was installed by
hand in two runs: `install.sh --ptp host`, then `install-docker.sh --ptp
host`. The wizard offered `host` to Docker only when the three units were
already active (decision 4), so it could not install that layout on a host
without them.

1. **`host` on Docker when the units can be installed.** With the PPS/PTP
   stack available, the Docker target offers `host` when the host's three
   units are active, as before, or when `install.sh` can install them: no
   `ptp4l`/`phc2sys` runs outside the host's units, and bare metal is a
   possible target (decision 4's bare-metal `host` rule, and
   `/opt/monitoring` is not a git checkout that an archive would overwrite).
2. **Two commands, one run.** When `host` is chosen on Docker and the three
   units are not all active, the wizard runs `install.sh --ptp host` first
   (the same drivers and source; no TCP unit, since the container serves the
   endpoints), then `install-docker.sh --ptp host`. Stdin is `/dev/null` for
   both. A failed `install.sh` stops the run before `install-docker.sh`; the
   exit status is the failed installer's. The summary and the log show both
   commands. Neither installer changes: `install.sh` installs the whole
   bare-metal tree (`/opt/monitoring`, its environment, the `monitoring`
   command) as on the bench nodes, and `systemctl restart pps-enable` returns
   once the oneshot unit is active, so `install-docker.sh`'s check finds the
   three units active.
3. **Not offered while a container runs the stack.** `install.sh --ptp host`
   refuses then (ADR 0022 s7). The PPS/PTP screen says to stop that
   container first and run the wizard again. The wizard still only runs
   the installers: it stops no container itself.
4. **Preselection.** Units in use but not all active now preselect `host`,
   since it is offered, as does a `.env` recording `host`. A new install
   without units never preselects the `host` that would install them: it
   still preselects `container`, and `none` with the Adecwatts MV2 alone
   (maintainer, 2026-11-06), as before this amendment.

Rejected (maintainer, 2026-11-06):
- An `install.sh` mode installing the units alone (the tree, `testptp`,
  linuxptp and the three units, without uv, the environment and the
  command). It needs installer code and tests for a few hundred MB saved, and
  the bench nodes use the environment that the full install gives.
- Having the wizard stop a container that runs the stack, after a consent
  screen. If `install.sh` then failed, the host would have neither the
  service nor PTP.

## Amendment 3 (maintainer, 2026-12-03): a re-run keeps the deployment's settings

Found by reading the code: on a re-run, the Docker Change/Keep screen (F05)
listed the wizard's own defaults, not the settings of the deployment in place.
Only its PPS/PTP stack was read back, for the preselection (amendment 2). Keep
over a deployment recorded on 127.0.0.1 passed no endpoints, and
`install-docker.sh` rewrote its `.env` without them: the service then listened
on 0.0.0.0.

1. **The `.env` is read.** When the deployment directory
   (`/opt/monitoring-docker`, or `MONITORING_DOCKER_DIR`) holds a `.env`, the
   wizard reads its Compose project, image and container names, its control
   and data endpoints, the Adecwatts MV2's port and its PPS/PTP stack, as
   Compose does: the last assignment of a name wins, even empty, and a
   missing or empty one is `install-docker.sh`'s default. These values are
   the wizard's first answers: the Change/Keep screen lists them, Change
   starts from them, Keep keeps them, the container probes look for the
   recorded container, the MV2's port menu preselects the recorded link when
   it is offered, and the PPS/PTP menu the recorded stack (amendment 2). A
   directory typed under Change is not read; an unreadable `.env` (a dry run
   without root) counts as none.
2. **Keep passes them all.** With a `.env` read, the command passes the six
   settings, even those equal to the defaults, so that neither an installer
   default nor the environment replaces what the screen showed.
3. **No silent widening.** A recorded value the wizard's own checks refuse (a
   quoted one, or one with a carriage return or a comment) is listed as read
   and marked; Keep is refused until Change replaces it.
4. **The deployment's own TOML is refused.** On Docker, the MV2's TOML screen
   refuses the deployment's copy, `<directory>/adecwatts.toml`, or a link to
   it: `install-docker.sh` copies the TOML there, and its `cp` fails on the
   same file after the image build.

Tests (default tier, by the test agents; each failed before the change):
`tests/test_setup_sh.py`.

## Amendment 4 (maintainer, 2026-12-06): answers kept, the command as the installers' settings, Docker's rules

The maintainer settled the four questions the test agents raised on
2026-10-21, and approved the changes below to the code of amendment 3.

1. **Cancel or Esc on the target or PPS/PTP menu changes no answer.** They
   emptied the answer: coming back, the menu focused its
   default, and Enter could turn Docker into bare metal, or none into
   container. Both menus now keep the answers they had when the step was
   entered (the PPS/PTP step also the consent to stop the host's units), and
   focus the earlier answer while it is offered. (In a step of several
   inputs, such as Docker's Change, a value already accepted stays after a
   later Esc, as before.)
2. **A message box never moves the wizard.** It has only OK: Esc dismisses it
   as OK does, and the step goes on. Esc on the PicoScope warning went back
   to the target menu.
3. **The TCP service question focuses No** until it is answered Yes in the
   run, then the earlier answer: a root network service stays opt-in. This
   was the behavior; it is now the rule.
4. **`install.sh` refuses a `FORCE_EXTRA` other than `cm4`, `cm5` or empty**
   before any change, as `install-docker.sh` refuses `GPIO_EXTRA`. Before,
   any non-empty value reached `uv sync --extra` after the clone and the
   build tools, where an unknown one failed.
5. **The installers' settings come from the wizard's command only, and the
   command shown is the one run.** Each is `env [-u NAME]...
   DEBIAN_FRONTEND=noninteractive NAME=value... bash <installer> <flags>`,
   shown word by word with `printf %q` in the summary, the dry run's output
   and the log. `env -u` removes each installer setting, and each variable
   their compose files interpolate, that the wizard's environment would pass
   on and the command does not set (the list is `INSTALLER_SETTINGS` in
   `setup.sh`; other variables, a proxy or `DOCKER_HOST` say, pass through).
   Before, `PTP_ONLY=1`,
   `INSTALL_SERVICES=0`, `TCP_SERVICE=1`, `STOP_HOST_PTP=1` or a `MONITORING_*`
   name reached an installer unseen, and the printed line lacked the cleanup
   the run used; a quoted assignment (a TOML path with a newline) now pastes
   as an argument of `env`, not as a command name. `MONITORING_DOCKER_DIR`
   stays the wizard's input, the deployment it reads: when it is not
   `install-docker.sh`'s default, the command passes the six Docker settings,
   also on a fresh install. Shell options inherited through the environment
   (`allexport`, `xpg_echo`, `nocasematch`) are switched off first: they
   would change what the wizard exports, prints or accepts.
   `install-docker.sh` exports the stack it validated as
   `MONITORING_PTP_STACK`, which Compose reads before the `.env`.
6. **Docker's and Compose's rules.** A Compose project name has no dots
   (Compose refuses them), an image name may carry a `:tag`, a container name
   has two characters at least; an endpoint's host does not start with `-`;
   a deployment directory typed under Change has no `.` or `..` component
   (a launch `MONITORING_DOCKER_DIR` is taken as given). The checks are ASCII
   in every locale (a range such as `a-z` would follow its collation). A
   recorded container name the wizard refuses never reaches `docker ps
   --filter`, a regular expression. The `.env` is read as Compose reads it
   also when it starts with a byte-order mark, when `:` separates a name from
   its value, or when blanks stand around the separator or end the value, by
   the wizard and by `install-docker.sh`, line by line; for the wizard,
   quotes, a CR or a comment still mark a name or an endpoint (amendment 3). The note on a stack already
   running shows only when `container` is offered.
7. **The old stack, as its `.env` runs it.** Moving to `ptp-container` from
   `container`, `install-docker.sh` stops the container the old `.env` names,
   also when the deployment was renamed, running or restarting, before it
   writes any file of the new deployment: a failed stop leaves the old `.env`
   for a retry. It takes the old values as Compose applies them (a quoted
   value ends at its closing quote, a comment or a final CR is dropped; no
   stack recorded is the manifest's `container`). A records TOML that is a file the deployment
   writes (by inode, or by path once `.`, `..` and links are resolved, the
   directory possibly not created yet), and a `<driver>.toml` there that is
   not a regular file (a link included), are refused before any change.
8. **Pasteable last screen, TOML paths the unit keeps.** The next steps name
   the Compose project (`docker compose -p <project> ps`, the project's
   running containers, the PTP container's included) and quote the TOML
   paths of the bare-metal `--driver-config` hints. The data endpoint's
   prefill keeps the current data port when that endpoint is valid, else
   takes 9001.
   On bare metal, `install.sh` and the wizard refuse a TCP unit's TOML
   ending with a space or a tab (systemd strips them) and, with an archive,
   one inside `/opt/monitoring`, which the archive install replaces, a link
   there included, wherever it points.

Kept open (edge cases, not fixed):
- `install-docker.sh` does not detect a stack run by another deployment's
  container, which neither the old nor the new `.env` names; the wizard's
  hardware screen, which lists the `ptp4l`/`phc2sys` running outside the
  host's units, stays the only warning. Renaming the Compose
  project in place leaves the old project's containers, and an unrelated
  container that took the old container's name after a `compose down` would
  be stopped (no label check).
- An archive reinstall with the TCP unit keeps the earlier TOML line of
  `/etc/default/monitoring-service` when no TOML is given, even when it
  points inside `/opt/monitoring`; a TOML given through a directory link
  inside `/opt/monitoring` that leads outside it is accepted, though the
  archive install removes that link.
- The wizard reads the `.env` line by line: a quoted value spanning lines is
  not modeled.

Tests (default tier, by the test agents; each failed before the change,
except those of 3 and of the "Installed, but adding USER to GROUPS failed"
screen, which pin earlier behavior): `tests/test_setup_sh.py`,
`tests/test_install_sh.py`, `tests/test_install_docker_sh.py`.

## Wizard follow-ups F01-F06 (2026-11-02 validation)

On 2026-11-02, the maintainer ran the downloaded `.run` wizard on
an x86_64 dev PC (Ubuntu 24.04) with an Adecwatts MV2, using Docker with
PPS/PTP set to `none`. The validation recorded five pieces of wizard
feedback (F01-F05).
Separately, the maintainer reported a testptp download failure (F06). F01-F05
were fixed in `08decc3`, and F06 in `0f2fe6f` and `43705e4`. The current
behavior is described in [docs/installation.md](../installation.md).

| Id | Found | Fix |
|----|-------|-----|
| F01 | the welcome screen named only the PPK2 and the PicoScope | it names the Adecwatts MV2 too, and PPS/PTP as conditional on the host |
| F02 | repeated colons in the PPS/PTP unavailability wording | one label separator, then a sentence with the reason |
| F03 | the data endpoint's IP had to be typed again | it follows the control endpoint's IP (port kept) until edited on its own |
| F04 | the TOML prompt did not say where the template is, nor how to edit it | "Use existing TOML" or "Save example TOML" to a persistent path, never overwriting |
| F05 | the Docker Change/Keep screen hid the current values | six labeled settings with their values; Keep keeps exactly those (on a re-run, the deployment's: amendment 3) |
| F06 | testptp download failure, below | bounded retries and checked downloads (installation.md, "testptp source acquisition") |

F06, as reported on 2026-11-02 by the maintainer: an earlier bare-metal wizard
install on Raspberry Pi IO Board hardware with PPS/PTP failed while fetching
testptp, with approximately "too many requests from your network". The
original log, exact HTTP status, board model and incident date are not
available. The failure was not reproduced during this validation, and the
simulated failure tests of its fix do not establish its cause. The b38c28e
`.run` used for this validation does not contain the fix.

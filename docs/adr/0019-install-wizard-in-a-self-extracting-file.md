# ADR 0019 -- An install wizard in one self-extracting file, offering only what the host can use

Status: Accepted (maintainer, 2026-10-20); implemented and bench-validated
2026-10-20, with amendment 1 below; amendment 2 (2026-11-06) implemented,
not bench-validated; amendments 3 (2026-12-03) and 4 (2026-12-06)
implemented; amendment 5 (2026-12-07 to 2026-12-11) implemented, a Docker
install through the wizard validated on an x86_64 dev PC (2026-12-11);
amendment 6 (2026-12-22) implemented; wizard follow-ups F01-F06 below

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
  - Runs there can only use `--no-pps-ptp`. They fall back to it by themselves when gpiozero is absent (`monitor.py`), which `install.sh` arranges by installing the GPIO extra on a CM4 or CM5 only.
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
   - `install-docker.sh --ptp none` checks and retires nothing of the host's PPS/PTP units (amendment 5, decision 2), and writes `MONITORING_PTP_STACK=none`.
   - The entrypoint accepts `none` and runs no stack, as with `host`.
7. **The TCP service as a host unit.**
   - `install.sh --tcp-service` (`TCP_SERVICE=1`) installs `services/monitoring-service.service`. The unit runs `python -m service.server` in `/opt/monitoring` as root, as the container does.
   - The endpoints go to `/etc/default/monitoring-service` (`MONITORING_CONTROL_ADDR`/`DATA_ADDR`).
   - `KillMode=mixed` and `TimeoutStopSec=10` mirror tini under `docker stop`: SIGTERM to the server, which ends its run, then SIGKILL to what remains (35 s since ADR 0006, amendment 1).
   - Without the flag, an installed unit is left as it is.
8. **Other wizard steps:**
   - drivers, preselected from the USB devices present (PPK2 `1915:c00a`, Pico vendor `0ce9`), never excluded;
   - a warning for the PicoScope on bare metal without `libps2000a`;
   - on bare metal only, adding the non-root user who ran `sudo` to the existing groups among `dialout` and `gpio` that it is not in yet;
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
  validation, not a new wizard installation. Pi 5 hardware remains
  unvalidated on a bench; Docker on x86_64 was validated through the wizard
  on an x86_64 dev PC (follow-ups F01-F06, and amendment 5). See [hardware validation](../hardware-validation.md#cm5-usb-hub-workaround).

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
   directory typed under Change is not read (its settings are not loaded:
   amendment 5, decision 6, rule 6); an unreadable `.env` (a dry run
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
   the wizard and by `install-docker.sh`, line by line (superseded by
   amendment 5, decision 6); for the wizard,
   quotes, a CR or a comment still mark a name or an endpoint (amendment 3). The note on a stack already
   running shows only when `container` is offered.
7. **The old stack, as its `.env` runs it.** Moving to `ptp-container` from
   `container`, `install-docker.sh` stops the container the old `.env` names
   (narrowed by amendment 5, decisions 10 and 11),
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
   there included, wherever it points (extended by amendment 5, decisions 13
   and 14).

Kept open after amendment 4 (resolved in amendment 5):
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

## Amendment 5 (maintainer, 2026-12-07 to 2026-12-11): the `.env` as Compose reads it, each deployment's own containers, TOMLs outside the replaced tree

A review of the wizard and of both installers after amendment 4 found the
edge cases below, among them every case amendment 4 kept open. The
maintainer decided the open choices (decisions 6, 7, 11 and 12, and the
wording of the messages of 10 and 11); the other details follow the review's
recommendation. Each installer refusal below comes before that installer
changes anything, except that `install-docker.sh`'s container checks
(decisions 10 to 12) run once Docker and Compose are available, Docker being
installed first when it is missing. No refusal undoes what ran before it:
the wizard's own steps (a saved TOML template, its log, `curl`) or, for a
Docker install with the host's units, the `install.sh` run of amendment 2.

The tests cite these decisions by the labels in parentheses: C5 to C17, one
per commit, and the edge cases of the review that each fixes, E1 to E12,
with D5 for the dry run and D6 for the `--ptp none` documentation; a
decision's numbered rules are cited by number ("C8 rule 5").

CI and documentation:

1. **The wizard's fr_FR.UTF-8 cases run in CI.** Its validators are checked
   under C.UTF-8 and fr_FR.UTF-8 (amendment 4, decision 6), but the CI image
   had only the first, so the fr_FR.UTF-8 cases were skipped there unseen.
   The `pytest` job now generates fr_FR.UTF-8 (maintainer, 2026-12-07), and
   in CI a case whose locale is missing fails instead of skipping
   (`tests/ci_support.py`'s rule; elsewhere it still skips).
2. **(D6) The documentation as the installers run.** `docs/architecture.md`
   and `docker/README.md` are ASCII; the wizard and the image offer the
   MCP39F511N as well as the MV2. `install-docker.sh --ptp none` skips the
   checks and the retirement of the host's PPS/PTP units (the "checks and
   retires nothing" of the original decision 6), still runs the deployment
   checks below, writes `MONITORING_PTP_STACK=none` and stops no container
   itself; its `docker compose up -d --remove-orphans` removes the project's
   former PTP container. Default-tier cases pin, over a `container`,
   `ptp-container` and `host` deployment in place, that it queries and retires
   no host unit, stops or removes no container itself, and runs one `up -d
   --remove-orphans` without the PTP manifest (the tests' Docker stub does
   not act out the orphan removal).

The wizard:

3. **(C5, D5) A dry run never installs whiptail.** With whiptail missing, a
   dry run as root asked to install it with `apt-get` and did so on `y`,
   though its welcome screen promises that nothing changes. A dry run now
   stops in its preflight with `[ERROR] whiptail is missing: sudo apt-get
   install whiptail` (status 1) before reading any answer; a real run as
   root keeps the opt-in install. The earlier checks (root for a real run, a
   terminal, `apt-get`) keep their order and messages.
4. **(C6, E12) A typed deployment directory names more than the root.** `/`
   was refused, but `//` and `///` were accepted, so a Change could deploy at
   the filesystem root. A directory typed under Change now holds a character
   other than `/`, and the refusal names that rule; trailing and doubled
   slashes of a valid path are passed as typed. A launch
   `MONITORING_DOCKER_DIR` is still taken as given.
5. **(C7, E11) A TOML path is checked in `install.sh`'s order.** The wizard
   checked "readable file" first, so a missing bare-metal path holding a
   newline or a backslash, or ending with a space or a tab, got another
   diagnostic than `install.sh` gives. For a non-empty TOML of the
   bare-metal TCP unit, the wizard now names the first rule `install.sh`
   would name: the characters `/etc/default/monitoring-service` cannot hold,
   then the file itself, then, with an archive, the install tree (decision
   13). It checks the absolute path the installer receives and names the
   value as typed. On Docker the order stays the file, then the deployment's
   own copy (amendment 3). An empty value gets `Not a readable file: ` (a
   space after the colon). The messages are unchanged.
6. **(C8, E8, E9) The `.env` is read as Compose v5.8.1 reads it**
   (maintainer decision). Both readers, the wizard's and
   `install-docker.sh`'s, took the file line by line (amendment 4, decision
   6), so a quoted value spanning lines (E8), a statement after a closing
   quote, Compose's trimming (E9: an EM SPACE (U+2003) ending a value, say)
   or a name Compose refuses were read otherwise than Compose reads them.
   One reader, `install-docker.sh`'s, which the wizard calls since amendment 6
   (it held a copy before), now follows Compose's grammar,
   but for the edge cases kept open below: an optional byte-order mark, the
   `export` forms, names checked as Compose checks them (a file Compose
   refuses is refused), a comment starting at ` #` (a space, then `#`), the
   last assignment winning. Its rules:
   1. The file is split into statements as Compose splits it: a quoted
      value owns every line up to its closing quote (backslash escapes
      included), so an assignment-looking line inside it assigns nothing,
      and a statement may follow a closing quote on its line. Names are
      compared after Compose's trimming. Every rule holds byte-wise in every
      locale.
   2. Each reader takes a quoted value from its opening to its closing
      quote, newlines included, and an unquoted one without the white space
      ending it (an EM SPACE (U+2003) included) except a CR, its comment
      kept. The wizard thus no longer marks an endpoint followed by an EM
      SPACE (Keep passes it without), and still marks a quoted value, a CR
      or a comment (amendment 3).
   3. `install-docker.sh` then applies Compose's reading: the text between
      the quotes (escapes not decoded), or the unquoted value cut at its
      first ` #` and stripped of the white space ending it, a CR included.
   4. A NUL byte, which a shell string cannot hold, is read as the byte
      0x01: in a name it refuses the file, as Compose does.
   5. `install-docker.sh` reads the old `.env` once, right after the root
      check, and takes the old stack, container and project from that
      reading only. Before any change it refuses an unreadable file, `[ERROR]
      Cannot read <dir>/.env.`, and, as `[ERROR] <dir>/.env, line <N>:
      <reason>: fix or remove it.`, first the first statement Compose
      refuses (`an unterminated quoted value, which Compose refuses`, `<N>`
      the line where it opens, or `an invalid name, which Compose refuses`),
      else the earliest final assignment of `MONITORING_PTP_STACK`,
      `MONITORING_CONTAINER` or `COMPOSE_PROJECT_NAME` whose raw value is
      not single-quoted and holds a `$`, even in its comment
      (`MONITORING_PTP_STACK=container # $NOTE` is refused): `<KEY> holds a
      '$', which Compose replaces`. As the wizard does, it switches off the
      `allexport`, `nocasematch` and `xpg_echo` options a caller passes on.
   6. The wizard reads the launch directory's `.env` the same way when it is
      a readable file. From a file rule 5 refuses for its syntax or a `$`, it
      loads no setting: its Docker settings screen names the line (`...
      install-docker.sh refuses the file. Fix or remove it, or Change the
      deployment directory.`), and Keep waits for a Change. Under Change, a
      directory whose readable `.env` rule 5 refuses so is refused, and the
      settings of an accepted one are not loaded (amendment 3). The wizard
      does not mirror the installer's other refusals: an unreadable `.env`
      counts as none, one that is not a file is ignored, and a link to a
      readable file is read, where `install-docker.sh` refuses all three
      (rule 5, decision 9).
   7. The settings screen shows a recorded value on one line: its first 200
      characters, then `...` when it is longer, a newline in them then shown
      as `<LF>` and a backslash as `<backslash>`, a CR as is; so do the
      `Recorded <KEY>=<value>` lines of decision 7. The installers receive
      values whole.
   8. Large files stay quick: 20000 blanks around a value, a quoted value of
      2000 lines, 500 assignments or a 240000-byte value each measured well
      under a second; the tests bound each at 10 s.
7. **(C9, E10) A refused recorded port or stack asks for a replacement**
   (maintainer decision). A recorded `ADECWATTS_PORT`, `MCP39F_PORT` or
   `MONITORING_PTP_STACK`, from a `.env` decision 6 accepts, that Compose
   reads otherwise than written (quoted, a CR or a newline, a ` #` comment,
   a `$`; a stack holding a `$` gets here only single-quoted, rule 5
   refusing the file otherwise) matched no menu item and silently lost its
   preselection. The menu that owns it, the selected driver's port menu on
   Docker once its links are listed or Docker's PPS/PTP menu, now says
   `Recorded <KEY>=<value> is not accepted: choose a replacement.` and
   offers a first, focused `(replace)` item that does not advance. Only a
   real choice ends the refusal (for a stack that asks the consent to stop
   the host's units, once it is given); Back and Esc keep the earlier
   answers. Where PPS/PTP is unavailable, the Docker settings screen names
   the refused stack and the forced `none`. A clean recorded port still
   preselects its link only when that link is offered (amendment 3).

`install-docker.sh`:

8. **(C10, E5) One physical deployment directory.**
   `MONITORING_DOCKER_DIR` was used as given: through a link followed by
   `..`, the installer wrote under the link target's parent while Compose
   read its `-f` files from the link's own parent. The directory is now
   resolved once, physically, right after the arguments are parsed and
   before any check that uses it (links before `..`, as `realpath -m` does;
   a relative value from the working directory; a final newline kept), and
   that one path serves the old `.env` read, every write, the records TOML
   checks of amendment 4 and the `-f` files of the deployment's Compose
   commands (the image build uses the manifest of the temporary source
   tree). Without `realpath -m` (macOS), an existing directory is resolved
   with `cd -P` (`CDPATH` ignored) and a missing one is made absolute as
   given.
9. **(C11, E4) Deployment files that are not regular files are refused.** A
   directory, FIFO, socket or link at the place of a file the run writes in
   the deployment directory made `cp` write into it or through it, block,
   or fail after the image build. The `.env`, `docker-compose.yml` (unless
   `--ptp-only`), each selected records driver's override and
   `<driver>.toml` and, with `ptp-container`, `docker-compose.ptp.yml` must
   be absent or a regular file that is not a link, or the run stops:
   `[ERROR] <dir>/<name> exists and is not a regular file: remove it
   first.` The type of a file the run does not write is not checked; the
   records TOML check of amendment 4 still compares a TOML with every
   deployment file, `docker-compose.ptp.yml` included whatever the stack.
10. **(C12, E3) Only the deployment's own old container is stopped.**
    Moving from `container` to `ptp-container` (`--ptp-only` included)
    stopped whatever container held the name the old `.env` records
    (amendment 4, decision 7). The old and new container names may differ
    within one project (decision 11 refuses a change of project). Its
    rules:
    1. On such a move (the old `.env` recording `container`, or no stack),
       the old container is stopped only when a running or restarting
       container has the exact recorded name (one leading `/` dropped, as
       Docker does) and the old project's labels: that project, service
       `monitoring`, one-off `False` (never a one-off of `docker compose
       run`). It is stopped by the full ID its query returned.
    2. Before any change, each container name the new deployment needs is
       checked: `<container>` unless `--ptp-only`, and `<container>-ptp`
       with `ptp-container` (with `--ptp-only`, that name only). One `docker
       ps -a` query per name lists its holders' project and one-off labels,
       JSON-quoted; a holder passes only with the project deployed and the
       one-off label exactly `False` (a missing label reads `""` and fails).
       Otherwise: `[ERROR] The container name <name> is taken by a container
       that is not a service container of the Compose project <project>:
       remove or rename it first.` A name Docker cannot hold is not queried.
    3. A failed stop still leaves the old `.env` for a retry.
11. **(C13, E2) No in-place project rename, no project in use elsewhere**
    (maintainer, 2026-12-07: refuse, with the remedy). Deploying another
    Compose project in a directory whose `.env` records one that still has
    containers left them running beside the new ones, and a project new to
    the directory that already had containers elsewhere had them recreated
    or removed by `up --remove-orphans`. A `.env` whose
    `COMPOSE_PROJECT_NAME` is missing or empty records the project
    `monitoring`. A failing `docker ps` ends the run, and the maintainer
    accepted the wording of these messages and of decision 10's on
    2026-12-08. Its rules, before any change:
    1. The `.env` records another project, which still has containers (any
       state): refused, `[ERROR] <dir>/.env records the Compose project
       <old>, which still has containers: take it down first (docker compose
       -p <old> down --remove-orphans), or keep MONITORING_PROJECT=<old>.`
       (`down` alone leaves the one-off containers of `docker compose run`.)
    2. The project deployed is new to the directory (no `.env`, or one
       recording another project) and the Docker daemon has containers with
       its project label, in any state, wherever they were created: refused,
       `[ERROR] The Compose project <project> already has containers of
       another deployment: choose another MONITORING_PROJECT, or take that
       one down first.`
    3. A same-project rerun, a rename after the old project was taken down,
       and a new project without containers proceed.
12. **(C14, E1) No stack beside another deployment's** (maintainer,
    2026-12-07: refuse). Two PPS/PTP stacks would share the NIC and the
    clock. With `container` or `ptp-container` (`--ptp-only` included), a
    running, restarting or paused container outside the project deployed
    (another project's, or one without a project label, reported as `none`)
    refuses the run when it runs a stack: the whole environment entry
    `MONITORING_ROLE=ptp`, or the service label `monitoring` with the whole
    entry `MONITORING_PTP_STACK=container`. `[ERROR] A PPS/PTP stack already
    runs in <name> (Compose project <project>): stop it first (two
    ptp4l/phc2sys would share the NIC and the clock).` `STOP_HOST_PTP=1`
    does not lift it; `host` and `none` are not concerned. The containers
    are classified from one `docker container inspect` by full ID, on whole
    environment entries, the service label and the state.

`install.sh`:

13. **(C15, E7) A TOML reached through the install tree is refused.** With
    an archive, the TCP unit's TOML was refused only when the file, its
    links resolved, or its name, its directory's links resolved, lay in
    `/opt/monitoring` (amendment 4, decision 8). A final link in the tree
    pointing outside was caught, but not a path through a directory link in
    the tree that leads outside (`/opt/monitoring/cal/m.toml`, `cal` a link
    to `/srv/cal`), nor one through a link elsewhere that enters the tree
    and leaves it again, though the archive install deletes that link and
    the unit keeps a broken path. `install.sh` now walks the path from `/`
    one component at a time, each link followed one hop at a time (a
    newline in a link target walked as is), and refuses the TOML when any
    step lies in the tree, on a component boundary (`/opt/monitoring-old`
    stays outside). The wizard calls the same check. Messages unchanged;
    without an archive, nothing changes.
14. **(C16, E6) A kept TOML line inside the replaced tree is refused.** An
    archive reinstall of the TCP unit keeps, for each records driver whose
    variable is not given, that driver's earlier line of
    `/etc/default/monitoring-service`, also one pointing through
    `/opt/monitoring`: the unit then restarted with a missing TOML. Right
    after the root check, before any change, the last line starting
    `<VAR>=` is now checked for each such driver, whatever `DRIVERS` holds,
    an absent or empty value skipped. A value through the tree, or a
    relative one (the unit runs in the tree), is refused, naming the
    variable and the remedy: `[ERROR] /etc/default/monitoring-service keeps
    <VAR>=<value>, inside /opt/monitoring, which the archive install
    replaces: give <VAR> a TOML outside it, or <VAR>= to remove the line.`
    A value with a leading or trailing space or tab, a CR or a backslash
    anywhere, or an opening quote is refused without a walk (`... which
    install.sh does not write that way: ...`). Giving a variable, even
    empty, lifts the check for its own driver only: the other driver's kept
    line can still stop the install. A safe line, or a run without an
    archive or without the TCP unit, changes nothing.
15. **(C17) No shell error on a host without a device tree** (at the
    maintainer's request, after the validation below). On a host without
    `/proc/device-tree/model` (a PC), `board_model`'s input redirection
    failed before its `2>/dev/null` applied, so both installers printed a
    Bash diagnostic, the script and line number followed by
    `/proc/device-tree/model: No such file or directory`, into the install
    output. Their standard error is now silenced first, as `setup.sh`
    already did; the model read and the GPIO extra it selects are
    unchanged.

The list kept open after amendment 4 is resolved: the quoted value spanning
lines by decision 6 (E8); another deployment's stack, the project renamed in
place and the old container's name by decisions 12, 11 and 10 (E1, E2, E3);
the TOML through a link and the kept TOML line by decisions 13 and 14 (E7,
E6).

Kept open (edge cases, not fixed):
- In the `.env`:
  - escapes inside a quoted value are not decoded (`install-docker.sh`
    compares the text between the quotes);
  - a NUL byte in a value is read as the byte 0x01 (a shell string holds no
    NUL);
  - a non-ASCII character in a name, other than white space and the
    byte-order mark, is taken as a letter, where Compose refuses a
    non-letter such as the euro sign;
  - a bare name (no `=`) takes its value from Compose's environment, not
    the file: neither reader gives it one;
  - an interpolation error in a value the installers do not read (`${B`,
    say) is reported by Compose only;
  - a bare `export` as the file's last bytes, without a newline, is refused
    here and accepted by Compose;
  - pathological shapes may take seconds to read (thousands of blanks
    inside an unquoted value, hundreds of quoted assignments on one line);
  - a recorded value too long for one argument (about 128 KiB) makes
    whiptail fail on Change's input box and on a menu item that shows it in
    full (the `ptp-container` item names the container): fix the file by
    hand.
- A launch `MONITORING_DOCKER_DIR` that is relative, or names a missing
  directory before `..`: the wizard reads the `.env` the kernel finds there,
  `install-docker.sh` the one at the physically resolved path (decision 8).
- The settings screen's 200-character cut counts characters in a UTF-8
  locale and bytes in the C locale, where it may split a multibyte character
  (display only).
- The old container's query of a move to `ptp-container` stays in the
  deploy step, after the source fetch, the build and any retirement of the
  host's units: a Docker daemon failing then ends the run there, before any
  file of the deployment is written.
- A link put in place of a deployment file or of the `.env` after the
  checks can redirect a later write: the deployment directory may belong to
  another user, and on macOS the installer runs without root.
- Two installer runs at once on one Docker daemon can both pass decision
  12's check.
- A container of the same project but of another service, holding the old
  monitoring container's name, is left by the stop (decision 10, rule 1);
  `up --remove-orphans` removes it only when its service is not in the new
  manifests.
- A `.env` copied from another deployment directory with the same project
  passes as a same-project rerun (the project's working directory is not
  compared).
- Decision 12 classifies a one-off container of `docker compose run` by its
  environment like any other: another project's one-off that inherited the
  stack's marker refuses the run; one of the project deployed is not
  foreign.
- Decision 12's message shows the other project's name as JSON quotes it (a
  backslash or a double quote escaped).
- Decisions 13 and 14 walk on past a missing component or one that is not a
  directory (such a path is broken anyway, and is refused once it reaches
  the tree). The walk follows at most 40 links: a path still outside the
  tree then is not refused by them. A given TOML meets the readability check
  before the walk, which refuses a looping one; a kept line has no
  readability check, and stays.
- They are conservative: a path through the tree is refused even where the
  archive install would not delete it (`.venv`, `.python` and `bin` are
  kept; the target of a linked `/opt/monitoring` is not cleaned).
- A device-tree model whose read fails partway (an I/O error) still yields
  its first part, as before decision 15.

Validation (2026-12-11, x86_64 dev PC, Ubuntu 24.04): the maintainer ran the
wizard from a checkout at `ae37756` (decisions 1 to 12) with
`MONITORING_DOCKER_DIR=/opt/monitoring-multi-docker`: Docker, the drivers
`ppk2` and `mcp39f`, the MCP39F511N's port its MCP2221 `/dev/serial/by-id`
link, its TOML, PPS/PTP `none`; Change: image, container and project
`monitoring-multi`, endpoints `127.0.0.1:9200` and `127.0.0.1:9201`. The
command shown, `env ... bash install-docker.sh --ptp none`, was the one run;
it exited 0. The compose files were `docker-compose.yml` and
`docker-compose.mcp39f-privileged.yml` (privileged, the PPK2 being
selected), on the host network. No group question was asked: the wizard
asks it on bare metal only. The user was already in `dialout`, and the PC
has no `gpio` group. Through the service, with `service.client_example`,
10 s each:
- the PPK2 `CEEE1D3DB694` in ampere-meter mode, no DUT, `--no-pps-ptp` at
  `-s 100`, twice: 950 rows each (the first 0.5 s skipped, as
  [docs/architecture.md](../architecture.md) says), about 0 mA, every row
  received;
- the MCP39F511N (ADM00706 board, MCP2221 bridge) on mains: a rich run of
  5799 records, 1001 of 1001 polls valid, 227.5 to 228.5 V, 6.4 and 6.5 mA
  on its two channels; legacy runs with `--channels m0.ch1` and `m0.ch2`,
  500 rows each; a legacy run without `--channels` refused as documented
  (the TOML enables two channels, a legacy line carries one).

Finding: `install-docker.sh` printed a Bash diagnostic ending in
`/proc/device-tree/model: No such file or directory` on this PC (harmless:
GPIO extra none); decision 15 (`4a26a9d`) fixes it. The deployment was
removed afterwards. See [hardware validation](../hardware-validation.md#status).

Dry run (2026-12-12, same PC, checkout at `3226282`): `sudo ./setup.sh
--dry-run` with the MCP39F511N (its outlets empty) showed every screen as
expected and the command with `--ptp none` (below the summary box's fold), exited 0, and
installed and wrote nothing: the two deployment directories kept on the PC
stayed byte-identical. The Adecwatts MV2's dry run waits for access to the
machine that now holds it.

Tests (default tier, by the test agents, on each changed behavior and on
the behavior it keeps, such as a real run's whiptail prompt or a
same-project rerun; the `--ptp none` cases of decision 2 pin earlier
behavior only; in CI, the C.UTF-8 and fr_FR.UTF-8 cases fail when their
locale is missing): `tests/test_setup_sh.py`, `tests/test_install_sh.py`,
`tests/test_install_docker_sh.py`.

## Amendment 6 (maintainer, 2026-12-22): the tree an archive replaces, one `.env` reader

1. **Nothing kept inside the replaced tree.** Amendment 5 refused a TOML there
   on bare metal only. On Docker with the host's units to install, `install.sh`
   runs first and replaces the tree too: a TOML or a deployment directory in it
   was accepted, then deleted. Both are now refused there, the directory in
   place included, on Keep.
2. **An archive's tree is updated by an archive only.** Without `--archive`,
   `install.sh` cannot clone over it and stops: the wizard no longer offers
   bare metal there, nor to install the host's units, and says why.
3. **Two endpoints, two ports.** The data endpoint's port must differ from the
   control endpoint's when they are typed; Back on the second keeps both as
   they were.
4. **One `.env` reader.** The wizard sources `install-docker.sh` in a subshell
   and takes its refusal and its raw values, in place of a copy of 190 lines.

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

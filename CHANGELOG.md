# Changelog

Notable changes, newest first. A `v*` tag on a commit of `main` that passed CI
there makes a release, a pre-release when the tag holds a hyphen (ADR 0025).
Entries name their decision records in [docs/adr/](docs/adr/README.md);
`git log` holds the history since the publication. The commits and the
`legacy/*` branches cited below belong to the development history before it,
kept in the laboratory's internal repository.

## Unreleased

### Runs and the service: failures reported, stops that drain

Changed:
- Ctrl-C ends an acquisition as `--stop` does: the last rows are written, the
  DUT is powered off, `process.pid` is removed and the exit status is 0. It
  lost the last rows and left `process.pid`, which refused the next run; a
  `SIGINT` to `monitor.py` alone left its workers acquiring (ADR 0014, A8).

Fixed:
- PPK2: a run whose voltage or mode cannot be sent to the unit fails with
  `device_init_failed`; it was only logged, and the run went on with the
  previous ones. So does one whose DUT power-on or start command cannot be sent.
- A run ends whenever its collector dies: with the queue's pipe full,
  `monitor.py` could stay at its exit for ever, after its error message, and a
  hold could stop answering with the DUT powered. A reader killed while the
  pipe is full (the out-of-memory killer) hung the run each time; the
  collector now writes what the pipe holds, and the run ends with exit status 1,
  or `ended` with an `error` inside a hold (ADR 0014, A10).
- Service: when the `monitor.py` of a run or a hold is killed from outside, its
  workers are ended and the service goes back to `idle`; they went on
  acquiring, the DUT powered, and `stop` never answered (ADR 0014, A9).
- A PPS request the kernel refuses fails `pps-enable`, and the container's
  entrypoint warns; both read as armed (ADR 0016, A4).
- A reader that crashes or is killed (a PPK2 unplugged mid-run) ends the run
  with exit status 1, or `ended` with an `error` inside a hold, as `the
  acquisition's reader failed (exit code N)`; it was status 0, and without
  `-t` it left `process.pid` (ADR 0014, A7).
- A `process.pid` that cannot be written (a full disk) ends the run with its
  error, `--power-only` with the DUT off: a run never exited, `--power-only`
  left the DUT powered.
- PPK2: a malformed calibration answer is refused and asked for again; it was
  accepted, the currents then computed with default resistances. A second
  without data no longer adds a made-up sample, nor starts the timeline of a
  `--no-pps-ptp` run.
- `process.pid` is removed only by the run or session it names: a late end or
  a late `stop` could delete the next one's.
- Service: a `stop` that comes as a timed run's reader ends lets the run drain
  instead of killing it, and a run that failed is stopped as `terminated`, not
  `graceful`; a last line cut short no longer runs into the next run's first
  one (ADR 0018); an IPv6 endpoint (`[::1]:9000`) works, `[::1]` with the
  default port.

Removed:
- The `not enough samples` warning, which nothing could trigger any more (ADR
  0026).

### MCP39F511N: a clock set back no longer gives `-s` rows earlier times

Fixed:
- With `-s`, a host clock set back between two segments while the last values
  were still being averaged gave the next rows earlier times: the new segment
  now starts at the last time given out, as it does without `-s`.

### Installers: nothing lost in the replaced tree, no test tools in an install

Fixed:
- The wizard refuses a TOML or a deployment directory inside `/opt/monitoring`
  whenever an archive replaces that tree, on Docker with the host's units too:
  it was accepted, then deleted. It no longer offers bare metal over an
  archive's tree without an archive, and wants two different ports (ADR 0019,
  amendment 6).
- `install-docker.sh` refuses an invalid `MONITORING_PROJECT` before any change,
  and ends on commands that name the deployment it made.
- `install.sh --ptp host` beside a container's stack names the steps that work
  (ADR 0022), and a failed archive install leaves no temporary copy.
- `setup.sh` started by a relative path (`bash dir/setup.sh`) with an exported
  `CDPATH` finds its own directory.
- The update commands of `docker/README.md` use the deployment's own `.env`:
  the previous ones made a records-only container privileged and dropped its
  port and its TOML.

Changed:
- Installs and images no longer carry pytest and ruff (`INSTALL_DEV=1` adds
  them). The containers' logs are bounded, from the next `install-docker.sh` run.

### PPS/PTP: no false missed PPS edge on a long run

Fixed:
- A long PPS/PTP run no longer moves its labels by a second once the PPK2's
  rate offset has added up to half a period (after about 9 h at +1.55
  samples per second, 28 h at +0.5): a period of about 100 000 samples is no
  longer dropped as a `missed PPS edge`, followed by three mismatched frames
  and a resync that wrote one second twice; below the nominal rate, two
  periods are no longer written under one second. A period within 500
  samples of 100 000 always moves the label by one, and the label after any
  other period counts from the closing edge of the last period written, so a
  dropped period's remainder no longer carries past the next period written
  either (ADR 0015, amendment 6).

### PPS/PTP: a single missed PPS edge split into two seconds

Changed:
- A PPS period that spans a single missed edge (the PPS count advances by
  two over it, and each half, `n // 2` and `n - n // 2` samples, is within
  500 samples of 100 000) is no longer dropped: its first half is written
  under its second and the rest under the next, each spread over its own
  second, with the warning `missed PPS edge: a period of <n> samples; split
  into seconds <s> and <s+1>` (ADR 0015, amendment 5). Any other period
  spanning missed edges, a longer gap included, is still dropped with the
  `missed PPS edge: ... dropped` error.

### PPS/PTP: non-finite samples written, a run that never anchors ends

Fixed:
- A NaN or infinite sample in a reduced-rate bucket of two or more samples no
  longer ends the collector (exit status 1), in PPS/PTP and `--no-pps-ptp`
  modes alike: the bucket's row reads `nan`, `inf` or `-inf`, as a row of a
  single sample already did (ADR 0026, amendment 2). Finite rows are
  unchanged.

Changed:
- A PPS/PTP run whose labels hold no anchor for 10 s of samples (no on-time
  Unix time on D1, at its start or after its anchor was dropped) ends, logged
  as `the acquisition ended: no on-time Unix time on D1 for 10 s (collector
  exit code 3)`: a standalone run exits 1, a run inside a hold ends with that
  error and the DUT stays powered (ADR 0017, amendment 1). Such a run used to
  go on writing nothing until a frame anchored it, and exit 0 at `-t`.

### Installers and Docker: bounded archive downloads, one tini

Fixed:
- `install.sh` and `install-docker.sh` bound an `http(s)` archive's download
  (three retries for transient errors, a 10 s connection timeout, 600 s per
  transfer, a 900 s retry budget, redirects to `http(s)` only) and accept it
  only on curl's exit 0 and a final HTTP 2xx; a long `Retry-After` used to
  block the install, and Debian 13's curl 8.14.1 can exit 0 when it gives up
  on a 503 whose `Retry-After` exceeds the remaining retry budget. A refused download names the URL, the final
  HTTP status and curl's exit code, and nothing is unpacked.
- The Compose files no longer set `init: true` beside the image's tini
  entrypoint, which started a second tini and a "not PID 1" warning
  (ADR 0022, amendment 1).

### PPS/PTP rows spread over each second (ADR 0026)

Fixed:
- In PPS/PTP mode the samples of each PPS period are spread over its second:
  at full rate sample j of a period of N samples is at
  `j * 1 000 000 / N` us rounded half up, N rows, none merged and no gap before the
  next second; the rows used to sit on a fixed 10 us grid, up to 20-40 us
  from their samples' positions by the end of a second whose period was not
  exactly 100 000 samples.
- At a reduced rate R, bucket i holds samples `floor(i N / R)` to
  `floor((i + 1) N / R) - 1`, its row stamped at its first sample: for an R
  that divides 1 000 000, 0 to 10 us before the old `i * 1 000 000 / R` grid
  point.

Changed:
- Each written PPS period gives one full-rate row per sample, 99 500 to
  100 500 rows, no longer at most 100 000. A period of exactly 100 000
  samples gives the same rows as before at full rate and at an `-s` that
  divides 100 000. Labels and the row format are unchanged; the PicoScope
  gets the same rule.
- The rows of a PPS period that is not written (before the anchor, off its
  length, spanning missed edges and not split into two seconds) are no
  longer built, nor its
  `not enough samples` warning logged: that warning no longer appears in
  PPS/PTP mode, at startup included (ADR 0026, amendment 1).
- Full-rate rows take their offsets from those kept for the last 16 period
  lengths instead of a division per row: a CM4 microbenchmark builds a
  second's rows for periods of 99 996 to 100 004 samples in 58-59 ms instead
  of 94-95 ms (ADR 0026, amendment 1).

## 0.1.0 (2026-12-05)

### The repositories move to GitHub

Changed:
- The project and its four drivers move to
  [github.com/icube-inetlab](https://github.com/icube-inetlab): `install.sh`
  and `install-docker.sh` clone `https://github.com/icube-inetlab/monitoring.git`
  (`install-docker.sh`'s `REPO_URL` still overrides it); the driver submodules
  keep their relative URLs.
- The documentation links the drivers' documents by their GitHub URLs, and
  `monitoring.run` downloads from the latest GitHub release when it carries one.
- The public history starts from a fresh root commit; the development commits
  and branches the documents cite belong to the history before it (ADR 0025).
- The PPK2 driver is a fork of IRNAS/ppk2-api-python whose history replays
  each dated revision of the driver on the upstream commit it was copied from;
  its README lists the changes by month (ADR 0025, ADR 0002's phase 2).
- CI runs on GitHub Actions on the project's self-hosted runner: the default
  tier and ruff on every push to a branch, then the wizard's `.run` when both
  pass, the `install` tier on demand. A `v*` tag on a commit of `main` that
  passed CI builds the release's `monitoring.run` and publishes the release
  with it (ADR 0025).

### The PicoScope driver in the third-party notices

Added:
- `THIRD_PARTY_NOTICES.md` lists the PicoScope driver, `picoscope-api-python`.

### The MCP39F511N in the install wizard (ADR 0023)

Added:
- The wizard offers the MCP39F511N: an `mcp39f` item (an MCP2221 is reported,
  never ticked), its TOML (an existing one, or the bundled example saved to a
  persistent path) and, on Docker, its serial port among the MCP2221 links.
  The commands pass `MCP39F_CONFIG` and `MCP39F_PORT` on Docker,
  `MONITORING_MCP39F_CONFIG` on bare metal with the TCP unit.
- On Docker, either TOML screen refuses the deployment's copy of any selected
  driver's TOML: with both drivers, the install replaces `adecwatts.toml`
  before it reads the MCP39F's TOML.

Changed:
- With records drivers only on Docker (the MV2, the MCP39F511N or both), the
  PPS/PTP menu offers no `container` and a new install preselects `none`. An
  earlier PPS/PTP answer that Back to the drivers withdraws gives way to the
  preselection.

### Install wizard: a re-run keeps the Docker deployment's settings (ADR 0019, amendment 3)

Fixed:
- On a re-run, the Docker Change/Keep screen lists the names and endpoints the
  deployment records in its `.env`, and Keep passes them all; it showed the
  defaults, so Keep moved a deployment bound to 127.0.0.1 to 0.0.0.0. A
  recorded value the wizard cannot pass is marked and must be changed first;
  the MV2's port menu preselects the recorded port.
- On Docker, the MV2's TOML screen refuses the deployment's own copy, which
  made `install-docker.sh` fail after the image build.
- A value starting with `-` in an input, or in the box refusing it, no longer
  makes whiptail exit as if on Cancel.

### MCP39F511N accumulation interval N (ADR 0024)

Changed:
- The `mcp39f` driver was pinned at `15c7821`: a run's `-s` (the service's
  `samples`), now 1 to 50, picks the chip's accumulation interval N (1-3:
  N=4, one result every 320 ms at 50 Hz; 26-50 and none: N=0, one result
  per line cycle, about 50 per second). The run's start writes N when the
  chip holds another (one allowlisted volatile register, read back); `open`
  and `--check` never write and refuse a chip N outside 0..4.
- `start_workers` starts a records device before forking its workers, so
  both inherit what its start set (ADR 0024 A2).
- A chip found mid-run at an N outside 0..4 ends the run with
  `device_init_failed` and the summary's `end_reason` `error`.

### MCP39F511N deployment (ADR 0023)

Added:
- `install-docker.sh` deploys the MCP39F511N from `MCP39F_CONFIG` and
  `MCP39F_PORT`: `docker-compose.mcp39f.yml` (unprivileged, with records
  drivers only) or `docker-compose.mcp39f-privileged.yml` (beside the PPK2 or
  the PicoScope).
- `install.sh --tcp-service` writes `MONITORING_MCP39F_CONFIG`, set, kept or
  removed on its own beside the MV2's line.

Fixed:
- `install-docker.sh --ptp-only` with `adecwatts` in `DRIVERS` no longer
  requires the MV2's settings, which it refuses.
- The wizard no longer passes MCP39F settings from its own environment to the
  installers.

### MCP39F511N registration (ADRs 0021 and 0023)

Added:
- Fourth opt-in driver `mcp39f`, submodule and pyserial extra; required
  TOML resolutions, named devices, neutral configuration/channel options.
- Records adapter for host-clock legacy/rich output: at registration about
  3.125 results/s (N=4 at 50 Hz) and optional 1..3 rows/s per series; ADR 0024
  later made N selectable and `-s` 1 to 50. No DUT power control or PPS/PTP.
- MCP39F suite in the default tier; real hardware behind `--run-mcp39f`.
- At registration: a bare-metal installer map only (Docker deployment refused,
  `MONITORING_MCP39F_CONFIG` not managed by the TCP installer); deployment and
  wizard support came later in this release (the entries above).

Validated on hardware through monitoring
([docs/hardware-validation.md](docs/hardware-validation.md)).

Fixed:
- MCP39F serial draining retries signal interruptions without writing the
  request twice, so a normal stop does not become a false lost-port failure.
- A silent chip's mains guidance is carried in the monitoring error's hint.

### Driver-neutral configuration (ADR 0023)

Changed (breaking):

- `monitor.py` takes `--driver-config` and `--channels` instead of
  `--adecwatts-config` and `--adecwatts-channels`; the client example takes
  `--channels`. No old aliases remain. `--dr` through `--drive` and `--c` /
  `--ch` are now ambiguous; use full option names.
- `Config.driver_config` / `Config.channels` and `DeviceSettings.config_path`
  replace the Adecwatts-specific fields. Configuration files and channel
  selection are independent capabilities, both disabled by default. The MV2
  enables both; samples-driver settings and output stay unchanged.
- The service's constructor and argv builder accept a `driver_configs` mapping
  in place of one Adecwatts path. Node configuration comes from a separate
  `MONITORING_<DRIVER>_CONFIG` per eligible driver; client paths are ignored.
  `MONITORING_ADECWATTS_CONFIG`, MV2 installer/Docker settings, and wire
  `channels` keep their names. Drivers without selection now report
  `'channels' does not apply to driver <driver>: it has no channel selection`.

### The license position (ADR 0002, amendment 1)

Changed:
- The documentation states the license position instead of an open question:
  this project stays BSD-3-Clause, and a copy that includes the GPL-2.0 PPK2
  driver is under GPL-2.0 as a whole. The driver states who modified it and
  since when, and that upstream grants version 2 only.

### Documentation: the README for users, the rest in docs/

Changed:
- The README keeps what a user needs (what it is, installing, a quick start,
  the options, where to go next); the driver selection, models, error codes,
  output and timestamps, wiring and the power-only flashing recipe moved to
  [docs/usage.md](docs/usage.md), the `install.sh` options and the PicoScope
  SDK steps to [docs/installation.md](docs/installation.md). Nothing was
  dropped.

### The wizard installs the host's PTP units for Docker (ADR 0019, amendment 2)

Changed:
- On Docker, the wizard offers the host PPS/PTP stack also when the host's
  units are not active yet. It then runs `install.sh --ptp host` (the
  bare-metal install without the TCP unit) before
  `install-docker.sh --ptp host`, and stops if `install.sh` fails. This
  option is not offered while a container runs the stack, or where an
  archive would overwrite a git checkout in `/opt/monitoring`.

### The PPS/PTP stack in a container of its own (ADR 0022)

Added:
- `--ptp ptp-container` (`PTP_STACK=ptp-container`) in `install-docker.sh`,
  `install.sh` and the wizard: the PPS/PTP stack runs in the PTP container
  `<container>-ptp` (`docker/docker-compose.ptp.yml`, the same image with
  `MONITORING_ROLE=ptp`, unprivileged: `SYS_TIME`, `NET_ADMIN`, `/dev/ptp0`)
  beside the monitoring container, which runs none of it. It works with the
  Adecwatts MV2 alone, and recreating the monitoring container leaves PTP and
  the PPS running.
- `install-docker.sh --ptp-only` (`PTP_ONLY=1`) deploys the PTP container alone,
  for a bare-metal install with `install.sh --ptp ptp-container`.

Changed:
- Every `install-docker.sh` deployment runs `up -d --remove-orphans`; moving the
  stack from the monitoring container to the PTP container stops the former
  first.
- The wizard preselects the PPS/PTP stack the Docker deployment in place
  records in its `.env`.

### Installers: the CM5's USB hub, the testptp download, the wizard's endpoints

Changed:
- On a CM5, the wizard's hardware note asks to connect the PPK2 through an
  external USB 2.0 or USB 3 hub, powered or bus-powered: plugged in directly,
  it loses about 16.6 % of its samples
  ([docs/hardware-validation.md](docs/hardware-validation.md#cm5-usb-hub-workaround)).
- The wizard's data endpoint follows the control endpoint's IP (its own port
  kept) until edited on its own; the Docker Change/Keep screen lists its six
  settings with their values; the MV2's TOML screen offers an existing TOML or
  saving the bundled example to a persistent path, never overwriting; the
  welcome screen names the supported drivers.

Fixed:
- `install.sh` fetches `testptp.c` with bounded retries and timeouts, checks
  the transfer, the HTTP status and a non-empty file before compiling, names
  the URL, the reference and the failure, and keeps the installed helper when
  the download or the build fails
  ([docs/installation.md](docs/installation.md#testptp-source-acquisition)).

### Installers: the Adecwatts MV2's TOML and port (ADR 0021, A1)

Fixed:
- `install.sh --tcp-service` no longer loses the TCP unit's
  `MONITORING_ADECWATTS_CONFIG` line at a reinstall: it keeps it, writes the
  one `MONITORING_ADECWATTS_CONFIG` gives (a readable TOML), and removes it
  when the variable is set but empty.
- The install wizard asks for the MV2's TOML (on Docker, and on bare metal
  with the TCP unit) and, on Docker, its serial port among the CP2102 links of
  `/dev/serial/by-id`, and passes them to the installer: the one-file install
  with the MV2 no longer stops in `install-docker.sh`'s "needs
  ADECWATTS_CONFIG" error. `ADECWATTS_CONFIG`/`ADECWATTS_PORT` set around the
  wizard are no longer passed on.

### Adecwatts: fixes (ADR 0021)

Fixed:
- A configuration with long multi-byte names, groups or tags could make the
  rich `run` record exceed 64 KiB and end the run at its first line. The
  driver's text limits now count UTF-8 bytes (names and groups 64, tags 32,
  the port 4096), serial numbers take 1 to 16 digits and 6I ids 1 to 999,
  so every valid configuration fits.
- The records collector closes its output when the device's code raises: a
  file keeps the lines written before.
- The driver's `read` and `replay` commands end their output with a `summary`
  (`end_reason` `error`) and close it when an exception stops them; `read`
  stops its reader.
- The driver reads the host clocks between two monotonic reads in every
  anchor, its own command line included, and dates a run from its first read
  itself (`Pipeline(start_mono_ns=)`): monitoring's adapter no longer depends
  on the order of the driver's clock readings. Output unchanged: replays and
  a deterministic live replay of the test captures are byte-identical.

### Records drivers: the Adecwatts MV2 / 6I (ADR 0021)

Added:
- The Adecwatts MV2 / 6I mains wattmeter (`--driver adecwatts`, submodule
  `adecwatts/`, extra `adecwatts`): voltage, current and power per channel, one
  value per mains half-cycle, host-clock timestamps; its TOML through
  `--driver-config`, its channels through `--channels` (ADR 0023's names).
- Records drivers: a driver that timestamps and formats its own lines
  (`DriverEntry.pipeline`, `RecordDriver`, `RecordDevice`,
  `data_collector_records`); `--format legacy|rich`, rich being one JSON
  record per line.
- The service: `format` and `channels` in `start`, the node's TOML from
  `MONITORING_ADECWATTS_CONFIG`; `client_example --format
  --channels`; `install-docker.sh` with `ADECWATTS_CONFIG` and
  `ADECWATTS_PORT`, and its compose overrides; the wizard offers `adecwatts`.

Changed:
- `-s` omitted means every value for a records driver (the PPK2 and the
  PicoScope keep 100 000); `--f` no longer abbreviates `--file` (it matches
  `--format` too).
- `rows` counts a rich run's every line, its `run`, `event` and `summary`
  records included; the service's lag figures read a rich line's `t`.

### Multi-driver (ADR 0013 to 0020)

Added:
- The PicoScope 2000A MSO driver (`--driver picoscope`, submodule
  `picoscope_mso/`), behind a device-agnostic driver interface (`drivers/`);
  `--device`, `--list-drivers`, `--check`, and the `error[<code>]` failures
  (ADR 0013).
- Power-only sessions keep the DUT powered across the acquisitions started
  inside them: `monitor.py --hold`, `start` during `powering`, `status.hold`
  (ADR 0014).
- Install from an archive (`make-archive.sh`, `--archive`) and choose where the
  PPS/PTP stack runs (`--ptp host|container`) (ADR 0016).
- Each run's row count: `rows` in the `stop` reply, `last_run` in `status`
  (ADR 0018).
- The install wizard (`setup.sh`) in one self-extracting `.run` file; the
  Docker image on any arm64 or x86_64 host (`GPIO_EXTRA`, `--ptp none`); the
  TCP service as a systemd unit (`install.sh --tcp-service`) (ADR 0019).
- One service demo per control command and flow: `service/status_example.py`,
  `power_only_example.py` and `hold_example.py` beside `client_example.py`,
  which now reports its row count; their use in `service/README.md`.
- `CONTRIBUTING.md`, this changelog, and `docs/installation.md`, which holds
  the installers' details that left the README.

Changed:
- Each second is labelled from the PPS count, and the D1 frames are judged by
  the time they were read (ADR 0015; revises 0005, supersedes 0009).
- The PPS/PTP stack runs on the host or in the container, never split between
  the two (ADR 0016).
- An image that `install-docker.sh` builds on a Pi 4B no longer carries
  gpiozero: its runs use `--no-pps-ptp`, the only mode that board can run
  (ADR 0019).
- The README is reorganized for users; the timestamping details moved to
  `docs/architecture.md`.
- **Breaking:** `stop` ends only an acquisition and never a power-only
  session (`not_running` while `powering`); the new `power_off` command ends
  the session, refused while an acquisition runs inside it. Likewise
  `monitor.py --stop` ends only an acquisition and the new `--power-off` a
  `--power-only` or `--hold` process; `process.pid` records the process's
  kind. A client that powered the DUT off with `stop` now leaves it powered
  (ADR 0020).

Fixed:
- A PPS/PTP acquisition whose D0 sees no PPS edge for 10 s ends, instead of
  running without delivering anything (ADR 0017).
- `idle` no longer comes before a run's last rows have reached the service,
  and a consumer behind a slow link reads the whole run (ADR 0018).
- A run whose output ends, during the run or its teardown, no longer hangs
  (ADR 0014, addenda A3 and A6).
- A `stop` for a run that has just ended on its own, or a second client's
  `stop`, no longer powers the DUT off; a hold's refusal of such a `stop` no
  longer ends the next run (ADR 0020).

### Before ADR 0013 (the former `main`, now `legacy/v2`)

ADRs 0001 to 0012: timestamps from the PPK2's digital channels, the GPL-2.0
driver as a submodule, the frozen measurement core and its golden master, the
opt-in test tiers, the containerized socket service, ampere-meter mode by
default, the selectable rate in `--no-pps-ptp` mode, power-only as a control
command, and the Unix-time decoder framed from its protocol.

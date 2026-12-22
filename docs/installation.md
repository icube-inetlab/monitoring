# Installation details

The [README](../README.md#installation) gives the commands; this page says
what each installer does. Decisions: [ADR 0016](adr/0016-archive-install-and-one-ptp-stack.md)
(archive, one PPS/PTP stack) and
[ADR 0019](adr/0019-install-wizard-in-a-self-extracting-file.md) (the wizard).
Docker deployments: [docker/README.md](../docker/README.md); the host's
systemd units: [services/README.md](../services/README.md).

## The install wizard (`setup.sh`)

The wizard (`setup.sh`, also runnable from a checkout or an unpacked archive,
and the entry point of a `.run` file) first detects the hardware, then offers
only what this host can use:

| Host | PPS/PTP stack offered |
|---|---|
| Raspberry Pi CM4 | yes, when `/dev/ptp0` has a periodic output (the PPS) and `eth0` exists |
| Raspberry Pi CM5 | the same; connect the PPK2 through an external USB hub or the Waveshare USB HAT: plugged in directly, it loses samples |
| Raspberry Pi 4B / 400, 5 / 500, older | no: no PPS output pin (`sync_out`) |
| not a Raspberry Pi (a PC) | no: no GPIO for the serialized Unix time |

On a CM5, a PPK2 plugged directly into a USB port loses part of its samples.
Connect it through an external USB hub, or through the Waveshare USB HAT:
both were tested and validated on a CM5. If an acquisition then fails with
`device_not_found` right after the previous one ended, replug the hub: some
hubs miss the PPK2's re-enumeration at the end of an acquisition. Pi 5
hardware was not tested; its missing PPS output pin and existing GPIO
limitations still apply. See
[hardware validation](hardware-validation.md#cm5-usb-hub-workaround).

It asks for bare metal (`install.sh`) or Docker (`install-docker.sh`, arm64
or x86_64), the drivers (preselected: `ppk2`, and `picoscope` when found on
USB; a CP2102, the Adecwatts MV2's generic USB-serial chip, and an MCP2221, the MCP39F511N
board's, are reported but never ticked),
where the PPS/PTP stack runs (host, container, a container of its own or none,
never two: ADR 0016, ADR 0022; not the monitoring container with records
drivers only on Docker, the Adecwatts MV2, the MCP39F511N or both, ADR 0021,
ADR 0023; on bare metal, the PTP container only when one
runs; preselected: the place the deployment in place uses, its `.env`'s or
its units', even when they are not all active; a new install gets `host` on
bare metal, `container` on Docker, or `none` there with records drivers
only), the TCP service as a systemd unit on bare metal, the Docker names and endpoints, the
Adecwatts MV2's and the MCP39F511N's TOML and serial port, and, on bare
metal only, adding the non-root user who ran `sudo` to those of `dialout` and
`gpio` that exist and it is not in yet. With the MV2 on Docker it asks for its
TOML (a readable file on this host) and its port, among the CP2102 links of
`/dev/serial/by-id` (the TOML must name the port that way); on bare metal it
asks for the TOML only with the TCP unit, which reads it. The MCP39F511N's
two screens follow and work the same way, its port among the MCP2221 links.
It then shows the installer's command (two, `install.sh` first, for Docker with the host's units still to
install; below), runs it as shown, and logs to `/var/log/monitoring-install.log`.
The command starts with `env`, which sets the answers and unsets each
installer setting the wizard's own environment would otherwise pass on
(`PTP_ONLY`, `TCP_SERVICE`, `MONITORING_*`, ...; ADR 0019, amendment 4):
the installers' settings come from the answers only, other variables pass
through. The printed lines use Bash quoting and this run's paths (a `.run`
removes its temporary files when it ends); of two commands, run the second
only once the first succeeded. Cancel or Esc goes back one step; on the
target and PPS/PTP menus it changes no answer, and on a message box it is
the same as OK.
`--dry-run` probes and asks, prints the command, and changes nothing: without
whiptail it stops and names the package, where a real run as root offers to
install it (ADR 0019, amendment 5).

On Docker, `host` is offered when the host's three PPS/PTP units are active,
or when `install.sh` can install them: no container runs the stack (stop it
first, then run the wizard again), and `/opt/monitoring` is neither a git
checkout that an archive would overwrite nor, without an archive, a tree that
an archive installed: only another archive updates that one. The same holds
for bare metal. When the units are not all active, the wizard
runs `install.sh --ptp host` first, then `install-docker.sh --ptp host`
(ADR 0019, amendment 2). The `install.sh` run is the whole bare-metal install
without the TCP unit: `/opt/monitoring`, its environment, the `monitoring`
command and the three units. If it fails, the wizard stops there and does not
run `install-docker.sh`.

The data endpoint initially inherits the control endpoint's IP and keeps its
own port (9001 when its current value is not a valid endpoint). Both
endpoints remain editable. Once a separate data IP is chosen,
later control edits preserve it. Docker's Change/Keep screen lists all six
current settings separately; Keep retains the values shown, including edits
made earlier in the wizard. On a re-run, the values shown are those the
deployment in place records in its `.env` (names, endpoints; its MV2 and
MCP39F ports are preselected), and Keep passes them all: a deployment bound to 127.0.0.1 stays
there. A recorded value the wizard cannot pass as is (quoted, for instance)
is marked, and Keep waits until Change replaces it (ADR 0019, amendment 3).
The `.env` is read as Compose reads it (a quoted value may span lines). From
a `.env` that `install-docker.sh` would refuse (one Compose refuses, or a `$`
in its recorded stack, container or project) the wizard reads no setting:
the screen names the line, and Keep waits for a Change (fix or remove the
file, or choose another directory). A recorded MV2 or MCP39F port or PPS/PTP
stack that Compose would read otherwise than written (quoted, a comment, a
`$`) is named on its Docker menu, whose first item, `(replace)`, waits for a
real choice (ADR 0019, amendment 5).
The names follow Docker's and Compose's rules (a Compose project: lowercase
letters, digits, `_` and `-`; an image name may carry a `:tag`; a container
name has two characters at least), an endpoint's host does not start with
`-`, and a deployment directory typed under Change has no `.` or `..`
component and does not consist only of slashes (`/`, `//`...).
`MONITORING_DOCKER_DIR` given to the wizard names the deployment directory it
reads; when it is not `/opt/monitoring-docker`, Keep passes the six settings.
With an archive, whenever `install.sh` runs (on Docker too, for the host's
units), neither a TOML nor the deployment directory may be reached through
`/opt/monitoring` at any step (a link there, wherever it points, or one
elsewhere leading into it): the install replaces that tree.
On Docker, a TOML screen refuses the deployment's copy of any selected
driver's TOML, which the install replaces. On bare metal, the TCP unit's TOML
cannot hold a newline or a backslash, nor end with a space or a tab;
`install.sh` refuses them too, and the wizard names the first rule broken in
`install.sh`'s order (ADR 0019, amendment 5).

For the MV2, choose **Use existing TOML** or **Save example TOML**. The latter
copies `adecwatts/examples/adecwatts.example.toml` from the bundled source to
a persistent path, defaulting to `adecwatts.toml` in the directory from which
the wizard was started. Its parent directory must already exist and be
writable. Existing files and symlinks are refused, as are destinations inside
a `.run` file's temporary extraction directory. When started through sudo,
the invoking user owns the copy. Edit its serial port, device serial numbers,
modules and channels in another terminal, then choose **Use existing TOML**
and select the configured file. For the MCP39F511N, the same choice saves
`mcp39f/examples/mcp39f.example.toml` (default `mcp39f.toml`): edit its serial
port, device name, channels and the board's register resolutions
(`mcp39f/docs/configuration.md`). Saving does not select the template as a
configured device or start installation. A saved example remains after
canceling the wizard; dry-run only describes saving and writes nothing.

Without a PPS/PTP stack, acquisitions use `--no-pps-ptp`: on a board without
the GPIO extra they fall back to it by themselves; on a CM4/CM5 installed with
`none`, give it to each run (`pps_ptp: false` through the service).
`sh monitoring.run --extract DIR` only unpacks the archive, for the
installers' own flags.

## `install.sh` (bare metal, system-wide)

Run as root (`sudo ./install.sh`) from a checkout or an unpacked archive. The
script:

- clones the project into `/opt/monitoring`, checking out the submodule of each
  selected driver only, or installs it from an archive (`--archive`,
  [below](#installing-from-an-archive)). A clone already there keeps its
  commit: to update, `sudo git -C /opt/monitoring pull` first;
- creates and configures the Python environment in `/opt/monitoring/.venv`
  using `uv`, with the board extra (`cm4`/`cm5`) and each selected driver's
  extra, on the Python 3.12 the project pins (a CPython that uv downloads, when
  it needs one, goes into `/opt/monitoring/.python`);
- installs `uv` and `uvx` into `/opt/monitoring/bin` (uv's installer, run so
  that it leaves root's home and shell profiles alone; only uv's cache stays in
  `/root/.cache/uv`);
- with the host PPS/PTP stack (`--ptp host`, the default without a terminal):
  installs `testptp` into `/opt/monitoring/bin`, then installs and starts the
  PTP client services (`ptp4l-client.service`, `phc2sys-client.service`) and
  the `pps-enable.service` systemd service (PPS configuration on `/dev/ptp0`,
  again once `ptp4l` is SLAVE);
- creates a system-wide `monitoring` command in `/usr/local/bin` that runs
  `/opt/monitoring/monitor.py` using the project virtual environment. Any user
  can run it, without `sudo`, given access to the devices (on a Raspberry Pi
  OS host: the `dialout` group for the PPK2's serial port, `gpio` for the
  GPIO).

```sh
sudo ./install.sh                                         # the PPK2; asks where the PPS/PTP stack runs
sudo DRIVERS=ppk2,picoscope ./install.sh --ptp host       # both drivers, the host's PPS/PTP units
sudo ./install.sh --tcp-service                           # also the TCP service, as a systemd unit
```

Its options and variables (`sudo` drops the caller's environment: give them
after it, `sudo DRIVERS=ppk2,picoscope ./install.sh`):

| Option or variable | Meaning |
|---|---|
| `DRIVERS` | the drivers to install, comma-separated: `ppk2` (default), `picoscope`, `adecwatts`, `mcp39f` ([Drivers](#drivers)) |
| `--ptp host`, `container` or `ptp-container` (`PTP_STACK`) | where the PPS/PTP stack runs, never split ([One PPS/PTP stack](#one-ppsptp-stack)); asked on a terminal, else `host` |
| `INSTALL_SERVICES=0` | install no PPS/PTP unit, for a host without PPS/PTP |
| `STOP_HOST_PTP=1` | with a container's stack, stop and disable the host's units without asking |
| `--tcp-service` (`TCP_SERVICE=1`) | the TCP service as the unit `monitoring-service` ([below](#the-tcp-service-unit)), with `MONITORING_CONTROL_ADDR`, `MONITORING_DATA_ADDR` and each records driver's TOML, `MONITORING_ADECWATTS_CONFIG` and `MONITORING_MCP39F_CONFIG` |
| `--archive FILE` or URL (`ARCHIVE`) | install from an archive instead of a clone ([below](#installing-from-an-archive)) |
| `FORCE_EXTRA=cm4` or `cm5` | the board's extra instead of the detected one; set but empty: no GPIO extra; any other value is refused before any change |
| `TESTPTP_REF` | the Linux ref `testptp.c` is fetched from (default `master`; [below](#testptp-source-acquisition)) |
| `BUILD_TESTPTP=1` | build `testptp` even with `INSTALL_SERVICES=0` (the Docker image does) |
| `SKIP_CLONE=1` | use the code already in `/opt/monitoring` (an image build) |
| `INSTALL_DEV=1` | also install the dev group (pytest, ruff), to run the tests in an image |
| `UV_PYTHON_INSTALL_DIR` | where uv puts the CPython it downloads (default `/opt/monitoring/.python`) |

The MV2's TOML is `MONITORING_ADECWATTS_CONFIG` here, for the TCP unit;
`install-docker.sh` takes `ADECWATTS_CONFIG` and `ADECWATTS_PORT` instead
([docker/README.md](../docker/README.md#an-adecwatts-mv2-host); ADR 0021 A1).

### One PPS/PTP stack

The PPS/PTP stack (`pps-enable`, `ptp4l`, `phc2sys`) runs in one place, all of
it: on the host (its systemd units), in the container of `install-docker.sh`,
or in the PTP container of `install-docker.sh --ptp-only` (ADR 0022), never
split (ADR 0016). On a terminal the script asks which; `--ptp host`, `--ptp
container` or `--ptp ptp-container` (or `PTP_STACK`) answers in advance. With
`container` or `ptp-container` it installs no unit, and stops and disables the
host's units if they are in use: it asks first, and a run without a terminal
refuses unless `STOP_HOST_PTP=1`. For `ptp-container`, deploy the PTP container
with `sudo ./install-docker.sh --ptp-only` (the same source: a clone or
`--archive`), before or after. With `host` it refuses to start while another
`ptp4l` or `phc2sys` runs, such as a container's. `ptp4l` runs through
`services/ptp4l-compat.sh`, which adds `--ptp_minor_version=0` where linuxptp
knows it (4.x, Debian 13): without it the CM4's PHY never lets `ptp4l` reach
`SLAVE`. `INSTALL_SERVICES=0` installs no PPS/PTP unit, for a host without
PPS/PTP.

### testptp source acquisition

`install.sh` downloads `testptp.c` from raw.githubusercontent.com before
compiling it. The archive does not include that source and the installer keeps
no source cache. `TESTPTP_REF` still defaults to `master` on the host; the
Docker build selects `v6.1` for its older kernel headers.

Downloads use HTTP failure handling and up to three retries for transient
errors, with a 10-second connection timeout, a 60-second limit per transfer,
and a 180-second retry budget. curl honors Retry-After within that policy;
the last transfer may finish up to one transfer limit beyond the retry budget.
The installer requires a successful transfer, final HTTP 2xx and nonempty
content before invoking gcc. Failures name the source URL, reference, final
HTTP status (or absence of a response) and curl exit code; exhausted retries
and compiler failures have separate messages.

A failed acquisition or build preserves the installed helper and prevents
installation/start of dependent PPS/PTP units. Successful builds replace the
helper through a staged file in its destination directory. Temporary source
and staging files are cleaned without replacing the caller's cleanup traps.
Host PPS/PTP installation needs this helper, so a persistent download failure
still aborts installation; the application environment may already exist.

This behavior answers a reported, not reproduced, download failure: follow-up
F06 in [ADR 0019](adr/0019-install-wizard-in-a-self-extracting-file.md), section
"Wizard follow-ups F01-F06".

### Drivers

`DRIVERS` selects the measurement drivers to install, comma-separated, among
`ppk2`, `picoscope`, `adecwatts` and `mcp39f`. It defaults to `ppk2`, so a plain
`sudo ./install.sh` installs what it always did (the `ppk2` submodule and its
`ppk2` extra, which holds `pyserial`):

```sh
sudo DRIVERS=ppk2 ./install.sh              # the default
sudo DRIVERS=picoscope ./install.sh         # the PicoScope only
sudo DRIVERS=ppk2,picoscope ./install.sh    # both
sudo DRIVERS=adecwatts ./install.sh         # the Adecwatts MV2 only
sudo DRIVERS=mcp39f INSTALL_SERVICES=0 ./install.sh  # MCP39F CLI, host clock
```

`install.sh` does not install Pico's `libps2000a`
([below](#picoscope-sdk-libps2000a)).
Installing decides only which drivers can be loaded; `--driver` selects one at
run time, and `monitoring --list-drivers` shows which are usable.

#### PicoScope SDK (`libps2000a`)

The PicoScope driver runs on Pico Technology's native library `libps2000a`,
which this project never redistributes. On Debian or Raspberry Pi OS it comes
from Pico's apt repository, which must be added first (as the Docker image
does):

```sh
sudo curl -fsSL https://labs.picotech.com/Release.gpg.key \
    -o /usr/share/keyrings/picotech-archive-keyring.asc
echo "deb [signed-by=/usr/share/keyrings/picotech-archive-keyring.asc] https://labs.picotech.com/picoscope7/debian/ picoscope main" \
    | sudo tee /etc/apt/sources.list.d/picoscope7.list
sudo apt update
sudo apt install libps2000a
```

If `ldconfig -p | grep libps2000a` then prints nothing, run `sudo ldconfig`, or
the driver reports the library as not found. The bench's source and version,
and what the package installs: the driver's
[README](https://github.com/icube-inetlab/picoscope-api-python/blob/HEAD/README.md#installing-libps2000a).

The Adecwatts MV2 needs a TOML that declares the device, its modules and its
channels (`adecwatts/examples/adecwatts.example.toml`;
`adecwatts/docs/configuration.md`); `monitoring --driver adecwatts
--driver-config <toml> --format rich --check` checks it against the device. The
user reading its port needs the `dialout` group. The TCP service unit reads it from
`MONITORING_ADECWATTS_CONFIG` in `/etc/default/monitoring-service`: without
it, the service refuses an `adecwatts` start (ADR 0021). `install.sh` writes
that line:

```sh
sudo DRIVERS=adecwatts MONITORING_ADECWATTS_CONFIG=/path/to/bench.toml ./install.sh --tcp-service
```

The TOML must be a readable file (a relative path is taken from the current
directory); the variable is refused without `--tcp-service`, and a non-empty
one without `adecwatts` in `DRIVERS`. A later `--tcp-service` install without
the variable keeps the line already there; set but empty
(`MONITORING_ADECWATTS_CONFIG=`), it removes it, whatever `DRIVERS` holds.
With an archive, the line kept for each records driver whose variable is not
given, whatever `DRIVERS` holds, is refused before any change when its path
goes through `/opt/monitoring` or is relative, or when it has a leading or
trailing space or tab, a CR, a backslash or an opening quote: give that
variable a TOML outside the tree, or set it empty (ADR 0019, amendment 5).

### MCP39F511N

`DRIVERS=mcp39f` installs the submodule and pyserial extra. Copy/adapt
`mcp39f/examples/mcp39f.example.toml`, including the board's required register
resolutions (`mcp39f/docs/configuration.md`), then run:

```sh
monitoring --driver mcp39f --driver-config /path/to/mcp39f.toml --format rich --channels m0.ch1,m0.ch2 -t 10
```

The model is MCP39F511N, at 50 Hz; each run's `-s` picks the chip's
accumulation interval (ADR 0024). `--device` selects the
TOML device name. The user reading its port needs the `dialout` group. The TCP
service unit reads the TOML from `MONITORING_MCP39F_CONFIG` in
`/etc/default/monitoring-service`: without it, the service refuses an `mcp39f`
start (ADR 0023). `install.sh` writes that line under the MV2's rules above:

```sh
sudo DRIVERS=mcp39f MONITORING_MCP39F_CONFIG=/path/to/mcp39f.toml ./install.sh --tcp-service
```

Each records driver's line is set, kept or removed on its own: an install that
gives one of the two variables leaves the other's line as it was. On Docker,
`install-docker.sh` takes `MCP39F_CONFIG` and `MCP39F_PORT`
([docker/README.md](../docker/README.md#an-mcp39f511n-host)). The wizard asks
for its TOML and, on Docker, its port ([above](#the-install-wizard-setupsh)).

### The TCP service unit

`--tcp-service` (or `TCP_SERVICE=1`) also installs the TCP service as the
systemd unit `monitoring-service` (ADR 0019), its endpoints
(`MONITORING_CONTROL_ADDR`, `MONITORING_DATA_ADDR`, default `0.0.0.0:9000` and
`0.0.0.0:9001`) in `/etc/default/monitoring-service`, rewritten at each such
install, with the records drivers' TOML lines ([Drivers](#drivers),
[MCP39F511N](#mcp39f511n)). A TOML path ending with a space or a tab is
refused (systemd would strip it from that file), and so is, with an archive,
a TOML reached through `/opt/monitoring` at any step (the file there, a link
there wherever it points, or a link elsewhere that leads into it), which the
archive install replaces, whether given or kept from an earlier install
([Drivers](#drivers)). Managing and
removing it:
[services/README.md](../services/README.md#the-tcp-service-on-the-host-monitoring-serviceservice).

## Installing from an archive

A host that cannot clone the repository installs from an archive instead of
a clone (ADR 0016), built with `make-archive.sh` on a machine with a checkout and its
driver submodules. It holds the commit checked out and each driver submodule
checked out, at the commit the project pins (committed files only;
`documentation/data/` is left out).

- `--archive` (or `ARCHIVE`) takes a path or an `http(s)` URL. A `.zip` needs
  `unzip`, which the scripts install if missing.
- An existing `/opt/monitoring` keeps its `.venv`, `.python` and `bin/`, and
  its code is replaced; a git checkout there is refused.
- With `--tcp-service`, a records driver's TOML whose path goes through
  `/opt/monitoring`, given or kept in `/etc/default/monitoring-service`, is
  refused before any change ([above](#the-tcp-service-unit)).
- A `.venv` that another user cannot run (made by an earlier `install.sh`, its
  CPython under `/root`) is recreated.
- `ARCHIVE_VERSION` in the installed tree names each commit.

`make-archive.sh -o X.run` writes a self-extracting file instead: a POSIX `sh`
header holding the payload's size and sha256 (a damaged copy is refused),
followed by the same `.tar.gz` as `-o X.tar.gz`. `sudo sh X.run` unpacks it
into a temporary directory and runs its `setup.sh --archive <the payload>`.

When the latest GitHub release carries `monitoring.run` as an asset, it
downloads without an account:

```bash
curl -fLO https://github.com/icube-inetlab/monitoring/releases/latest/download/monitoring.run
```

# IoT Power Monitoring Tool (PPK2, PicoScope MSO, Adecwatts MV2, MCP39F511N)

## Description
This tool measures the current an IoT device (the DUT) draws and timestamps
each PPK2/PicoScope sample with microsecond accuracy. Four acquisition drivers are
available, selected at run time:

- `ppk2` (the default): the Nordic Power Profiler Kit II (PPK2), which either
  supplies the DUT (source mode) or measures an externally powered one
  (ampere-meter mode), up to about 1 A, with automatic ranging.
- `picoscope`: a PicoScope 2000A MSO mixed-signal oscilloscope reading a current
  sensor (a shunt and an amplifier) on its channel A. It measures an externally
  powered DUT over a range set by the sensor and the input range, for instance
  above the PPK2's 1 A.
- `adecwatts`: an Adecwatts MV2 mains wattmeter with its 6I extensions: RMS
  voltage per phase, RMS current and active power per channel, one value per
  mains half-cycle (100 per second at 50 Hz), on up to 9 modules. A *records*
  driver ([ADR 0021](docs/adr/0021-record-drivers.md)): it timestamps its
  values on the host clock (no PPS/PTP) and formats its own lines, the legacy
  `<t> ; <mA>` of one channel or rich JSON records of many
  ([`adecwatts/README.md`](https://github.com/icube-inetlab/adecwatts-api-python/blob/HEAD/README.md)).
- `mcp39f`: an MCP39F511N dual-channel mains meter. Host-clock records of
  shared voltage/frequency and current, active/reactive/apparent power and
  power factor per channel: one result per line cycle (about 50 per second at
  50 Hz) without `-s`; `-s` sets the chip's accumulation interval for the run
  ([ADR 0024](docs/adr/0024-mcp39f-accumulation-interval-parameter.md)).
  Legacy selects one channel; rich includes all selected series
  ([`mcp39f/README.md`](https://github.com/icube-inetlab/mcp39f-api-python/blob/HEAD/README.md)).

The PPK2 and the PicoScope deliver 100 000 samples per second and take the
time in band, on two digital inputs: a PPS (Pulse Per Second) on D0 marks each
second, and the serialized Unix time on D1 labels it. The design:
[docs/architecture.md](docs/architecture.md) and
[ADR 0013](docs/adr/0013-multi-driver-monitoring-architecture.md).

## Motivation
The connected objects of a testbed (M3, A8, LoPy 4 / ESP32, OpenMote...) are
each administered by a gateway, a Raspberry Pi compute module. This tool adds
fine-grained energy measurement to that gateway without modifying the objects.
Stamping samples on the host after the fact would carry the USB transfer
jitter; the PPS and the Unix time travel in the sample stream itself, from a
PTP-disciplined clock, so each timestamp stays aligned with the sample it
labels ([ADR 0001](docs/adr/0001-timestamping-via-ppk2-digital-channels.md);
the project report:
[documentation/monitoring_FR.md](documentation/monitoring_FR.md), in French).

## Features
- Monitor the power consumption of an IoT device with a PPK2 or a PicoScope 2000A MSO, chosen with `--driver`; measure mains loads with an Adecwatts MV2 / 6I (`--driver adecwatts`, voltage, current and power per channel, `--format rich`)
- Timestamp measurements with microsecond-level accuracy from a PPS and the serialized Unix time on two digital channels; `--no-pps-ptp` stamps them with the system time, on any host
- The PPS/PTP stack on the host (systemd units), in the service's container, or in a container of its own, never split ([ADR 0016](docs/adr/0016-archive-install-and-one-ptp-stack.md), [ADR 0022](docs/adr/0022-pps-ptp-stack-in-its-own-container.md))
- Save measurement data to a file, or stream it to a TCP endpoint
- Adjustable sampling rate, and on the PPK2 voltage and mode (ampere meter by default)
- Power a DUT cabled in ampere-meter mode without acquiring, to flash its firmware for instance (`--power-only`)
- A TCP service (Docker or a systemd unit): JSON control commands, one data stream for every consumer, power-only sessions that keep the DUT powered across acquisitions ([ADR 0014](docs/adr/0014-hold-dut-power-across-acquisitions.md)), and each run's row count, so a consumer knows it has every row ([ADR 0018](docs/adr/0018-end-a-run-with-its-stream-and-count-its-rows.md))
- Check an installation and a unit (`--list-drivers`, `--check`) without acquiring
- Install from one file, through a wizard that offers only what the host can use ([ADR 0019](docs/adr/0019-install-wizard-in-a-self-extracting-file.md))
- Debug and verbose logging for detailed execution tracking

## Installation

### Requirements
- Python 3.12 or newer; [uv](https://docs.astral.sh/uv/) is recommended.
- For PPS/PTP timestamps: a Raspberry Pi CM4 or CM5 on an IO board, whose PHC
  is disciplined by PTP and outputs a PPS, wired as in
  [docs/usage.md](docs/usage.md#channel-mapping-and-wiring), with the board's
  extra (`cm4` or `cm5`: gpiozero and lgpio). On a CM5, connect the PPK2
  through an external USB 2.0 or USB 3 hub: plugged in directly, it loses
  samples ([docs/installation.md](docs/installation.md#the-install-wizard-setupsh)).
  Without PPS/PTP, `--no-pps-ptp` stamps samples with the system time.
- For each driver used:

| Driver | Hardware | Python dependencies (extra) | Native library | Submodule |
|--------|----------|-----------------------------|----------------|-----------|
| `ppk2` | a Nordic PPK2 over USB | pyserial (`ppk2`) | none | `ppk2/` (GPL-2.0) |
| `picoscope` | a PicoScope 2206B MSO over USB, a current sensor on CH A | picosdk 1.1 and numpy (`picoscope`) | Pico's `libps2000a` ([install](docs/installation.md#picoscope-sdk-libps2000a)) | `picoscope_mso/` (BSD-3-Clause) |
| `adecwatts` | an Adecwatts MV2 tri master (and 6I extensions) over its USB-serial CP2102, 50 Hz mains, a TOML that declares it | pyserial (`adecwatts`) | none | `adecwatts/` (BSD-3-Clause) |
| `mcp39f` | an MCP39F511N, 50 Hz mains, UART bridge and required resolution TOML | pyserial (`mcp39f`) | none | `mcp39f/` (BSD-3-Clause) |

### The install wizard (one `.run` file)
The simplest install: a single file, copied to the host by any means (no clone
of the repository needed), runs a debian-installer-like wizard
(ADR 0019). Build it on a machine with a checkout and its driver submodules:

```sh
./make-archive.sh -o monitoring.run          # the archive and the wizard, in one file
scp monitoring.run pi@host:
ssh -t pi@host sudo sh monitoring.run        # or: sudo sh monitoring.run --dry-run
```

Or, when the latest GitHub release carries one, download it:
[monitoring.run](https://github.com/icube-inetlab/monitoring/releases/latest/download/monitoring.run)
([docs/installation.md](docs/installation.md#installing-from-an-archive)).

The wizard detects the board and the PPS/PTP stack in place, and offers a
PPS/PTP stack only on a CM4 or CM5 whose PHC has a PPS output. It asks for
bare metal or Docker, the drivers, where the PPS/PTP stack runs, the TCP
service and the endpoints (with the Adecwatts MV2 or the MCP39F511N, its TOML
and, on Docker, its serial port), then shows the installer's command and runs
it (on Docker with the host's units still to install, two: `install.sh --ptp
host`, then `install-docker.sh --ptp host`), logging to
`/var/log/monitoring-install.log`.
The hosts, the screens and `--extract`:
[docs/installation.md](docs/installation.md#the-install-wizard-setupsh).

### The installers
- **Bare metal**, as root from a checkout: `sudo ./install.sh` installs the
  project into `/opt/monitoring` with its environment, the PPS/PTP units when
  the stack runs on the host, and a `monitoring` command that any user with
  access to the devices can run (`dialout` for the PPK2, `gpio` for the GPIO).
  `DRIVERS=ppk2,picoscope,adecwatts,mcp39f` selects the drivers, `--ptp host`,
  `container` or `ptp-container` the stack, `--tcp-service` adds the TCP
  service as a systemd unit. Options and variables:
  [docs/installation.md](docs/installation.md#installsh-bare-metal-system-wide).
- **Docker**: `install-docker.sh` installs Docker if needed, builds the image
  from a transient clone (or `--archive`) and starts the service's container;
  only a compose manifest and its `.env` stay on the host, in
  `/opt/monitoring-docker`. The PPS/PTP stack runs in the container by
  default (`--ptp container`); `--ptp host` uses the host's units,
  `--ptp ptp-container` a container of its own, `--ptp none` none, and
  `--ptp-only` deploys that PTP container alone, for a bare-metal install. It
  builds on arm64 and x86_64 hosts; an image with the PicoScope holds Pico's
  `libps2000a` and is never published. Options, updates and the PTP choice:
  [docker/README.md](docker/README.md).

  ```sh
  curl -fLO https://raw.githubusercontent.com/icube-inetlab/monitoring/main/install-docker.sh
  chmod +x install-docker.sh
  sudo ./install-docker.sh                   # the PPK2; DRIVERS=ppk2,picoscope adds the PicoScope
  ```
- **Without access to the repository**: both installers take `--archive`, a
  `.zip` or `.tar.gz` that `./make-archive.sh -o monitoring.zip` builds on a
  machine with a checkout (ADR 0016):
  [docs/installation.md](docs/installation.md#installing-from-an-archive).

### From a checkout (uv)
Each driver lives in its own repository, mounted here as a git submodule:

```sh
git clone --recurse-submodules https://github.com/icube-inetlab/monitoring.git
cd monitoring
uv sync --extra cm4 --extra ppk2                     # the PPK2, on a CM4
uv sync --extra cm4 --extra ppk2 --extra picoscope   # the PPK2 and the PicoScope
uv sync --extra adecwatts                            # the Adecwatts MV2 (host clock: no board extra needed)
uv sync --extra mcp39f                               # the MCP39F511N (host clock)
```

`uv sync` removes the packages of the extras it is not given, so name every
extra in use each time. Without uv, `pip install -r requirements.txt` installs
pyserial; the file's commented lines list the packages of the other extras.
Clone without `--recurse-submodules` and check out only the drivers you need
with `git submodule update --init ppk2` (or `picoscope_mso`, `adecwatts`, `mcp39f`); a
`git pull` that moves a driver's pin needs `git submodule update --recursive`.
A driver whose submodule is not checked out reports `driver_not_installed`,
with that command as its hint.

## Quick start
A PPK2 in ampere-meter wiring (the DUT on its own supply, the PPK2 in series),
on a host installed with `install.sh`; from a checkout, `uv run python
monitor.py` takes the same options:

```sh
monitoring --list-drivers                  # which drivers this host can load, and why not
monitoring --check                         # ok: ppk2/PPK2: serial <serial> at /dev/ttyACM0
monitoring -t 30 -s 1000 -f out.csv        # 30 s, 1000 rows per second, PPS/PTP timestamps
monitoring -t 30 -s 1000 -npps -f out.csv  # the same with system-time stamps, no PPS/PTP needed
monitoring --stop                          # from another shell in the same directory: end a run early
```

Each row is `<unix time> ; <current in mA>`, e.g. `1785062959.001000 ; 84.1234`.
`--stop` finds the run through the `process.pid` file it leaves in its working
directory. Through the TCP service, the same acquisition is
`python -m service.client_example --time 30 --samples 1000`
([service/README.md](service/README.md)). What `--check` and `--list-drivers`
print: [docs/usage.md](docs/usage.md#checking-an-installation).

## Usage
```sh
python monitor.py [-t TIME] [-m MODE] [-f FILE | --output-addr HOST:PORT] [-v VOLTAGE] [-s SAMPLES]
                  [-d] [-V] [-npps] [-P] [--hold]
                  [--driver NAME] [--device SERIAL] [--check | --list-drivers | --stop | --power-off]
                  [--pico-range-mv MV] [--pico-shunt-ohm OHM] [--pico-gain GAIN]
                  [--format {legacy,rich}] [--driver-config PATH] [--channels IDS]
```

### Command-Line Arguments
| Argument | Description |
|----------|-------------|
| `-t`, `--time` | Duration of the monitoring session (seconds); omitted, until `--stop` |
| `-m`, `--mode` | Measurement mode: `source_meter` or `ampere_meter` (default: `ampere_meter`). `source_meter` powers the DUT from the PPK2 and must be requested explicitly. |
| `-f`, `--file` | Output file to store measurements; omitted, stdout |
| `--output-addr` | Stream measurements as plain-text lines to a TCP `HOST:PORT` endpoint instead of writing a file/stdout (used by the service; mutually exclusive with `-f`) |
| `-v`, `--voltage` | PPK2 only: source voltage in mV (800 - 5000, default: 5000) |
| `-s`, `--samples` | Sampling rate (1 - 100000, default: 100000). With records drivers: rows per second per series, 1 - 100 (`adecwatts`) or 1 - 50 (`mcp39f`, which picks the chip's accumulation interval from it); omitted, every value |
| `-d`, `--debug` | Enable debug mode |
| `-V`, `--verbose` | Enable verbose mode |
| `-npps`, `--no-pps-ptp` | Disable PPS/PTP time synchronization (used by default): timestamp with system time on a continuous timeline anchored on the first read. `--samples` selects the output rate (consecutive raw samples are averaged; full rate by default) |
| `-P`, `--power-only` | Only power the DUT, without acquiring: keep the PPK2 conducting so a DUT cabled in ampere-meter mode stays powered (e.g. to flash firmware from another shell). Runs until Ctrl-C, SIGTERM, or `--power-off` |
| `--hold` | The service's power-only session: power the DUT, then run acquisitions on the JSON commands read from stdin, keeping the DUT powered between them; events go to stdout ([ADR 0014](docs/adr/0014-hold-dut-power-across-acquisitions.md)). Use the service's `power_only` rather than running it by hand |
| `-stop`, `--stop` | Stop the running acquisition. Refuses a `--power-only` or `--hold` process, which holds the DUT power ([ADR 0020](docs/adr/0020-stop-ends-acquisitions-power-off-ends-dut-power.md)) |
| `--power-off` | End the running `--power-only` or `--hold` process, powering the DUT off (a `--hold` process stops its running acquisition first). Refuses an acquisition; with no process, does nothing |
| `--driver` | Acquisition driver: `ppk2` (default), `picoscope`, `adecwatts` or `mcp39f`; see [Selecting a driver and a unit](docs/usage.md#selecting-a-driver-and-a-unit) |
| `--device` | Serial number (configured device name for MCP39F) of the unit to use when several units of the driver are connected; with several connected and no `--device`, the run stops with `multiple_devices` |
| `--list-drivers` | List the registered drivers and whether each is usable on this machine, then exit (touches no hardware) |
| `--check` | Check the driver, the options and the unit (detection, open, calibration, configuration), print `ok: <driver>/<model>: serial <serial>` (followed by ` at <port>` when reported), then exit without powering the DUT or acquiring |
| `--pico-range-mv` | PicoScope CH A input range, +/- mV: one of the unit's model's ranges (20 to 20000 on the 2206B MSO; default: 1000). The ADC has 8 bits: choose the smallest range that does not clip |
| `--pico-shunt-ohm` | Resistance of the current sensor's shunt, in ohms; required with `--driver picoscope`, no default |
| `--pico-gain` | Gain of the amplifier between the shunt and CH A; required with `--driver picoscope`, no default. The current is CH A's volts / (shunt * gain) |
| `--format` | Line format of a records driver (`adecwatts`, `mcp39f`): `legacy` (default; one channel, `<t> ; <mA>`) or `rich` (one JSON record per line). The PPK2 and the PicoScope write legacy lines only |
| `--driver-config` | Configuration file of a driver that requires one; TOML for `adecwatts` or `mcp39f` (see each driver's `docs/configuration.md`) |
| `--channels` | Channel ids to acquire, comma-separated, when the driver supports selection; with `adecwatts`, e.g. `m0.ch1,m1.ch2`, with `mcp39f`, `m0.ch1,m0.ch2`; defaults to the TOML's enabled channels (legacy needs exactly one) |

`--stop`, `--power-off`, `--list-drivers` and `--check` are mutually exclusive.

Use the full `--driver`, `--driver-config`, `--channels` and `--check` names.
With the neutral options, `--dr` through `--drive` and `--c` / `--ch` are
ambiguous. The former `--adecwatts-config` and `--adecwatts-channels` names
are removed, without aliases ([ADR 0023](docs/adr/0023-driver-neutral-configuration.md)).

### Examples
Start monitoring with a 30-second duration, saving results to `output.csv`, 50000 samples per second, 3300 mV:
```sh
python monitor.py -t 30 -f output.csv -v 3300 -s 50000
```

The same with the PicoScope and the nominal current sensor (0.025 ohm, gain
12), 1000 rows per second:
```sh
python monitor.py --driver picoscope --pico-shunt-ohm 0.025 --pico-gain 12 -t 30 -f output.csv -s 1000
```

An Adecwatts MV2 for 60 s, the master's channel 1 and the first 6I's channel 1,
as rich JSON records:
```sh
python monitor.py --driver adecwatts --driver-config mv2.toml --format rich --channels m0.ch1,m1.ch1 -t 60 -f mv2.ndjson
```

Read both MCP39F channels as rich records, with a TOML written from
`mcp39f/examples/mcp39f.example.toml` (adapt its name, port and required
register resolutions to the board):

```sh
python monitor.py --driver mcp39f --driver-config mcp39f.toml --format rich --channels m0.ch1,m0.ch2 -t 60 -f mcp39f.ndjson
```

The installers deploy the MCP39F as the MV2: `install.sh --tcp-service` with
`MONITORING_MCP39F_CONFIG`, `install-docker.sh` with `MCP39F_CONFIG` and
`MCP39F_PORT` ([docs/installation.md](docs/installation.md#mcp39f511n)), and
the install wizard offers it.

Power a DUT cabled in ampere-meter mode to flash it, then power it off:
```sh
python monitor.py --power-only     # in one shell; flash from another
python monitor.py --power-off      # or Ctrl-C in the first shell
```

### More on usage
[docs/usage.md](docs/usage.md): the driver selection and what each driver
accepts, the supported models, the error codes, the output and its
timestamps, the wiring, and flashing a DUT cabled in ampere-meter mode.

## Configuration
- **Installers**: their options and variables, in
  [docs/installation.md](docs/installation.md) (`install.sh`, the wizard) and
  [docker/README.md](docker/README.md) (`install-docker.sh`, the container's
  variables).
- **The bare-metal TCP service**: its endpoints and the MV2's TOML in
  `/etc/default/monitoring-service`
  ([services/README.md](services/README.md#the-tcp-service-on-the-host-monitoring-serviceservice)).
- **A Docker deployment**: its `.env` in `/opt/monitoring-docker`, which
  records the names, the endpoints and the PPS/PTP stack
  ([docker/README.md](docker/README.md)).
- **The Adecwatts MV2**: a TOML that declares the devices, modules and
  channels ([`adecwatts/docs/configuration.md`](https://github.com/icube-inetlab/adecwatts-api-python/blob/HEAD/docs/configuration.md),
  example `adecwatts/examples/adecwatts.example.toml`).
- **MCP39F511N**: required TOML register resolutions and named devices
  ([`mcp39f/docs/configuration.md`](https://github.com/icube-inetlab/mcp39f-api-python/blob/HEAD/docs/configuration.md)); validated
  at 50 Hz only.
- **PTP**: the clients and the grandmaster
  ([documentation/config_EN.md](documentation/config_EN.md)).

## The TCP service
The monitoring also runs as a service: a **control** endpoint takes one JSON
command per line, mapped to the CLI options, and a **data** endpoint streams the
measurement lines to every connected consumer, across runs. It runs in Docker
(`install-docker.sh`) or bare metal (`install.sh --tcp-service`, or
`python -m service.server`).

| Endpoint | Default | Payload |
|---|---|---|
| control | `0.0.0.0:9000` | newline-delimited JSON, one reply per command |
| data | `0.0.0.0:9001` | the rows, as in [Output and timestamps](docs/usage.md#output-and-timestamps) |

Its commands are `ping`, `status`, `start` (an acquisition; inside a
power-only session while one runs), `power_only` (power the DUT and keep it
powered across acquisitions), `stop` (end the acquisition, with its row
count) and `power_off` (end the power-only session). A client that sends no
`driver` gets the PPK2, as before; a consumer has every row of a run once it
has read the `rows` the service counted for it.

- The protocol, its replies and the delivery timing a consumer must expect:
  [docs/service-protocol.md](docs/service-protocol.md).
- One demo per command and flow, and how to reach a node:
  [service/README.md](service/README.md).
- The Docker deployment: [docker/README.md](docker/README.md); the host's
  units: [services/README.md](services/README.md).

## Limitations
- The PPK2 and the PicoScope deliver 100 000 samples per second; `-s` only
  reduces the output rows. Higher rates are later work (ADR 0013, 2.1).
- Adecwatts MV2: one value per mains half-cycle (25 per second for the
  master's, 100 for each 6I's), host-clock timestamps only, 50 Hz only, one
  device per run; one acquisition per node, so an MV2 run excludes a PPK2 run
  from the same checkout or service; validated with a master and 3 6I on one
  RJ chain (`adecwatts/docs/capabilities.md`).
- MCP39F511N: one result per 2^N mains cycles, N picked by `-s` (ADR 0024):
  every cycle (about 50 per second) without `-s`, every 16 (about 3.1 per
  second) at `-s` 1 to 3; accuracy below 16 cycles is measured, not specified.
  Host-clock timestamps only, 50 Hz only, one meter per run; its only write is
  that volatile register (no calibration, no energy counters, nothing saved to
  flash); one acquisition per node, as for the MV2. Against the MV2 on the same loads its voltage and current differ by
  more than the two meters' summed percentage terms, and which meter is off is
  not known (`mcp39f/docs/capabilities.md`).
- The resolution is one sample (10 us), and one 110-baud frame per second carries
  the time, so a lost frame takes up to one second to recover.
- PicoScope: an 8-bit ADC (choose the smallest range that does not clip), CH A
  only, no DUT supply or power control (ampere-meter wiring only), the PS2206B
  MSO only, about 6 s of detection and 3.5 s of open before the first sample,
  and its current readings are not validated yet: the nominal current sensor
  is still a prototype (ADR 0013, A19). Every pending check:
  [docs/hardware-validation.md](docs/hardware-validation.md#status).
- At full rate the PPK2's collector runs marginally below real time on the CM4,
  so long full-rate runs build a backlog; prefer a reduced `-s` for long
  sessions ([docs/architecture.md](docs/architecture.md#performance-note)).

## Development
The hardware-free tests and the lint, as CI runs them:

```sh
uv run --extra ppk2 --extra picoscope --extra adecwatts --extra mcp39f pytest
uv run ruff check                # --fix sorts the imports
```

The hardware tiers and their prerequisites:
[tests/README.md](tests/README.md); the manual bench procedures (V1 to V5):
[docs/hardware-validation.md](docs/hardware-validation.md). How to contribute:
[CONTRIBUTING.md](CONTRIBUTING.md); notable changes:
[CHANGELOG.md](CHANGELOG.md).

## Documentation
- [docs/usage.md](docs/usage.md): drivers, models, error codes, output and timestamps, wiring
- [docs/installation.md](docs/installation.md): what each installer does
- [docker/README.md](docker/README.md): the Docker deployment and the PPS/PTP stack choices; [services/README.md](services/README.md): the host's systemd units
- [docs/service-protocol.md](docs/service-protocol.md): the TCP service's protocol; [service/README.md](service/README.md): its demos
- [docs/architecture.md](docs/architecture.md): the components, the data flow, the process model
- [docs/hardware-validation.md](docs/hardware-validation.md): the benches, the wiring, the validation procedures
- [docs/adr/](docs/adr/README.md): the decisions, and why
- [docs/project-handover.md](docs/project-handover.md): the state of the project, its risks and debt
- [documentation/monitoring_FR.md](documentation/monitoring_FR.md): the project report (French)
- [CHANGELOG.md](CHANGELOG.md): notable changes

## License
This project is distributed under the BSD 3-Clause License.

See the `LICENSE` file for the full license text.

Distributed with the GPL-2.0 PPK2 driver (`ppk2/`, below), the program as a
whole is under GPL-2.0; this project's own files keep their BSD-3-Clause
terms and may be reused alone on them (ADR 0002, amendment 1).

## Third-party components
The PPK2 serial driver is **not part of this BSD-3-Clause repository**. It lives
in a separate repository, licensed under the **GNU General Public License v2.0
(GPL-2.0)**, and is consumed here as a **git submodule** mounted at `ppk2/`. It is
derived from [ppk2-api-python](https://github.com/IRNAS/ppk2-api-python) by
Institute IRNAS.

The PicoScope 2000A MSO driver (`picoscope_mso/`, from the BSD-3-Clause
repository `picoscope-api-python`, which builds on Yann Florance's original
PicoScope acquisition), the Adecwatts MV2 / 6I driver (`adecwatts/`, from the
BSD-3-Clause repository `adecwatts-api-python`) and the MCP39F511N driver
(`mcp39f/`, from the BSD-3-Clause repository `mcp39f-api-python`) are git
submodules too. The
PicoScope runs on Pico Technology's `picosdk` Python wrappers (ISC, installed
by the `picoscope` extra) and Pico's native `libps2000a` (Pico's end-user
license), neither of which this project redistributes; the MV2 and the MCP39F
run on pyserial (BSD-3-Clause).

[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) gives the precise provenance,
the modifications made and the applicable license obligations, and
[ACKNOWLEDGEMENTS.md](ACKNOWLEDGEMENTS.md) the attribution.

## Author and Copyright

Yacine Zemali - ICube Laboratory, Université de Strasbourg

- Original software and architecture: Copyright (c) 2025-2026 Yacine Zemali and ICube Laboratory
- Refactored and maintained version: Copyright (c) 2026 Yacine Zemali and ICube Laboratory

This project was refactored and improved with the assistance of AI-based software
engineering tools, including Claude Opus 4.8 and Claude Opus 5.5. All design
decisions, validation, testing, review, and final acceptance of modifications
remain under the responsibility of the project maintainer.

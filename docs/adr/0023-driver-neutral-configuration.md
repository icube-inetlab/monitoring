# ADR 0023 -- Driver-neutral configuration and channel selection

Status: Accepted (2026-11-16); implemented in P4 (`2cc1902` to `bb0cba9`,
2026-11-16/17), then used by the MCP39F registration (`c3d8bef` to `2469b66`)

Approved as phase P4 of the MCP39F driver effort. Amends the configuration
interfaces of ADRs 0013 and 0021; the measurement pipelines are unchanged.

## 1. Context

ADR 0021 introduced the first records driver, Adecwatts, with device-specific
names in shared settings, CLI options and service configuration. The planned
MCP39F511N driver also needs a configuration file and channel selection.
Extending the name checks would couple each shared layer to each new meter.

A records pipeline does not imply either feature: existing records drivers
can use neither. Pipeline selection already belongs to the driver registry.

## 2. Decision

### Independent capabilities

Add `DriverCapabilities.config_file` and `channel_selection`, both `False`
by default. Adecwatts declares both `True`; PPK2 and PicoScope retain their
existing capabilities with both new flags `False`. These flags govern the
configuration and channel options independently of the driver's name and
pipeline. The registry remains the only authority for pipeline selection.

A driver with `config_file=True` requires a nonempty configuration path; another
driver refuses a given configuration option, including an empty value.
`channel_selection=True` allows channel selection; another driver refuses a
given selection. Drivers with neither flag remain usable without either
option. These checks happen before hardware access.

### Neutral CLI and settings

Replace `--adecwatts-config PATH` and `--adecwatts-channels IDS` with
`--driver-config PATH` and `--channels IDS`, without compatibility aliases.
The fields become `Config.driver_config`, `Config.channels` and
`DeviceSettings.config_path`; `DeviceSettings.channels` is unchanged.
`service.client_example` likewise uses `--channels`.

Generic `-s` help describes a driver's supported range without naming
Adecwatts. `ADECWATTS_SAMPLES_MAX` stays the MV2-specific bound in `limits.py`.
Rich output, rate rules, timestamps, formatting, calibration and measurement
arithmetic are unchanged.

### Node-owned service configuration

`MonitoringService(driver_configs=...)` and
`build_start_argv(params, output_addr, driver_configs=None)` take an optional
`Mapping[str, str]` keyed by driver name, replacing their `adecwatts_config`
arguments. The service copies its constructor's mapping. At startup, for each
entry of handwritten `CAPABILITIES` with `config_file=True`, it reads
`MONITORING_<DRIVER>_CONFIG` (uppercase driver name). Missing or empty values
mean that driver is unconfigured. A selected driver receives only its own
path; unrelated entries supply no fallback. Direct CLI runs still require
their configuration option explicitly.

Paths remain exclusively the node's configuration, never client parameters.
An absent path refuses a start before spawning. Client path keys cannot
configure a driver or override its path; this adds no general unknown-key
policy. Configuration is checked before channels, preserving error order.

Split `_adecwatts_args` into `_config_args` and `_channels_args`; rename
`ADECWATTS_CHANNEL_ID` to `CHANNEL_ID`. Keep `CAPABILITIES` handwritten so
service validation imports no hardware adapter.

The wire key `channels` stays unchanged. Its grammar remains comma-separated
`m<module id>.ch<index>` items, each matched against
`m[0-9]+\.ch[0-9]+` after stripping whitespace; forward the original value.
A supporting driver treats `null` as omission. A driver without selection
rejects the key's presence, including `null`, with:

```text
'channels' does not apply to driver <driver>: it has no channel selection
```

Channel availability remains the adapter's responsibility. Generated argv
retains its order with the renamed options.

### Compatibility and deployment boundaries

Old CLI names are refused (exit 2). With argparse's existing abbreviations,
`--dr`, `--dri`, `--driv`, `--drive`, `--c` and `--ch` become ambiguous (exit 2);
the pre-existing `--f` ambiguity remains. Service `start.argv` exposes the
new names. The channel-refusal text replaces the Adecwatts-only message.
Client JSON names do not change. In P7, update the Rust visualization
client's simulator to match the new messages and argv.

Keep `MONITORING_ADECWATTS_CONFIG` and every MV2 installer and Docker name
and behavior. Update the wizard's CLI hint and installer's comment; MCP39F
deployment and wizard support remain deferred. Preserve historical bench
records, adding dated migration notes.

A driver that requires a configuration file and switches DUT power is
unsupported: holds pass no configuration path. One acquisition per checkout
and per service remains the limit. The container on
an x86_64 dev PC (Ubuntu 24.04) keeps its self-consistent image until the
maintainer redeploys it. P4 changes no node or container.

## 3. Consequences and validation

P5 can register MCP39F without changing `monitor.py`, `service/server.py`,
`drivers/base.py` or `service/client_example.py`. Test independent flag
combinations, name-independent validation, per-driver path isolation, mapping
ownership, null/empty values and refusals without state changes.

PPK2 and PicoScope settings, argv, files and streams must remain byte-identical.
Gate every monitoring commit from its archive with pinned submodules, the
default pytest tier and Ruff. Also run a 10-second MV2 host smoke with the
neutral CLI and rich output. Separate agents author and harden tests;
reference fixtures remain untouched.

Shared validation and argv construction carry medium regression risk despite
unchanged measurement code. This local bench cannot run PPK2 V1, so that
hardware-validation gap remains open. Decoder, timestamp and calibration
changes are outside P4.

### MV2 host validation (2026-11-17)

The 10-second rich run on the x86_64 dev PC with `--driver-config` passed:
13,250 measurement rows across all 17 configured series, 1,002 accepted
frames, no missing frames, no rejected bytes or queue drops, and
monotonically ordered timestamps. The run released the port and removed its
PID file. The permanent container was untouched.

### MCP39F registration and live validation (2026-11-17)

P5 registered `mcp39f` (`c3d8bef` to `2469b66`) without changing
`monitor.py`, `service/server.py`, `drivers/base.py` or
`service/client_example.py`, as section 3 required. P6 ran V5 on the x86_64 dev PC
(`docs/hardware-validation.md`): `--driver-config` and `--channels` from
`monitor.py`, and a service started by hand whose only driver configuration
was `MONITORING_MCP39F_CONFIG`; that node refused `driver: adecwatts` as not
configured. The PPK2 V1 gap above remains open.

### MCP39F deployment through the installers (2026-11-18)

Section 2 left MCP39F deployment and wizard support deferred. The maintainer
decided (2026-11-17) to deploy it through the installers first, with the MV2's
settings as the model (ADR 0021 A1), and the wizard later:

- `install-docker.sh` takes `MCP39F_CONFIG` (the host's TOML, deployed beside
  the manifest as `mcp39f.toml`) and `MCP39F_PORT` (a character device; its
  `/dev/serial/by-id` path kept as given): both required with `mcp39f` in
  `DRIVERS`, refused without it, set but empty taken as unset, every refusal
  before the root check and any change. The MV2 alone's rule now covers
  records drivers only (`adecwatts`, `mcp39f`, either or both): unprivileged
  overrides (`docker-compose.mcp39f.yml` maps the meter's port at the same
  path), the PPS/PTP stack `none` by default, `container` refused. Beside the
  PPK2 or the PicoScope: `docker-compose.mcp39f-privileged.yml` (`/dev/serial`
  read-only). `COMPOSE_FILE` lists the MCP39F's override after the MV2's, and
  the `.env` gets `MCP39F_PORT`.
- `--ptp-only` deploys no monitoring container: it refuses either records
  driver's settings (ADR 0022 s4) and now requires none, so `DRIVERS=adecwatts
  --ptp-only`, which the MV2's requirement had made impossible, works too
  (maintainer, 2026-11-17).
- `install.sh --tcp-service` writes `MONITORING_MCP39F_CONFIG` under ADR 0021
  A1's rules; each records driver's line is set, kept or removed on its own,
  the MV2's first. The warning that the installer did not manage it is gone.
- The wizard keeps the three MCP39F names of its own environment out of the
  installers, as it does the MV2's; it did not offer the driver yet (next
  addendum).

MV2 names, texts and behavior are otherwise unchanged. Tests (default tier,
by the test agents; each failed before its change): `tests/test_install_docker_sh.py`,
`tests/test_install_sh.py`, `tests/test_setup_sh.py`.

### The MCP39F511N in the wizard (2026-12-03)

The maintainer decided (2026-12-03) to offer the MCP39F511N in the install
wizard, with the MV2's screens as the model (ADR 0021 A1):

- The drivers checklist has an `mcp39f` item, "Microchip MCP39F511N". The
  board's USB bridge, an MCP2221 (`04d8:00dd`), is a generic chip: it is
  reported as found, never ticked.
- With records drivers only on Docker (`adecwatts`, `mcp39f`, or both), the
  PPS/PTP menu offers no `container`, which `install-docker.sh` refuses, and a
  new install preselects `none`. An earlier answer that Back to the drivers
  withdraws gives way to the preselection.
- Two screens follow the MV2's: the TOML (an existing one, or the bundled
  `mcp39f/examples/mcp39f.example.toml` saved as shipped: a run's `samples`
  picks N, ADR 0024 A1), on Docker and on bare metal with the TCP unit; the
  port, on Docker only, among the `/dev/serial/by-id` links whose tty's USB
  device is an MCP2221. A CDC ACM tty's `device` is the USB interface, so the
  USB device is one level up, where a CP2102's is two.
- The commands get `MCP39F_CONFIG` and `MCP39F_PORT` on Docker,
  `MONITORING_MCP39F_CONFIG` on bare metal with the TCP unit, after the MV2's;
  the summary and the last screen name them. The wizard's own environment is
  still no source.
- A Docker deployment's recorded `MCP39F_PORT` preselects its link, and the
  TOML screen refuses the deployment's own `mcp39f.toml`, as for the MV2
  (ADR 0019, amendment 3). With both drivers, either TOML screen refuses
  either copy: `install-docker.sh` replaces `adecwatts.toml` before it reads
  the MCP39F's TOML.

MV2 texts and behavior are unchanged. Tests (default tier, by the test agents;
each failed before the change): `tests/test_setup_sh.py`.

### PPK2 V1 (2026-12-05)

V1 ran on `custom-22` and `custom-23` on `03fc9f6`, which carries this ADR's
argument changes: steps 2 to 5 pass, and step 6 through the processes and
`process.pid`, the DUTs' power not observed (`docs/hardware-validation.md`,
V1). That closes the gap noted above for this ADR's argument checks and argv.
The arm64 default tier's one failure, an installer test that depended on
curl's version, is fixed by `2c7473e`.

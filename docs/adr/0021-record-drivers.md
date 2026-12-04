# ADR 0021 -- Record drivers: a driver that timestamps and formats its own lines (amends 0013)

Status: Accepted (maintainer, 2026-10-27);
implemented 2026-10-28 (the Adecwatts effort, pushed at `8e6dbd3`); amended by
addendum A1 (2026-10-29, the installers)

Amended by [ADR 0023](0023-driver-neutral-configuration.md) (2026-11-16):
neutral CLI/settings and per-driver service configuration replace the
Adecwatts-specific interfaces below; records and measurements are unchanged.

## Context

ADR 0013, 2.1 fixed one data contract for every driver: 100 000 samples per
second, current in microamperes, D0 carrying the PPS and D1 the serialized Unix
time. The pipeline timestamps the samples; `monitor.py` and the collector
refuse a driver that declares another rate.

The Adecwatts MV2 master with its 6I extensions (driver `adecwatts-api-python`,
submodule `adecwatts/`) is a mains wattmeter. It streams one frame per mains
half-cycle (100 per second at 50 Hz), and each frame carries the RMS voltage of
up to three phases and the RMS current and active power of up to 6 channels
per module, for up to 9 modules. It has no digital input, so PPS/PTP
timestamping is impossible; its driver timestamps on the host clock (device
clock plus a sliding-minimum envelope of the arrival times, one realtime anchor
per segment), aligns the master's values with the 6I values of the same
half-cycle, suppresses invalid values and formats its own lines: `legacy`
(`<t> ; <mA>`, one channel) or `rich` (NDJSON, one self-describing record per
value, plus `run`, `event` and `summary` records). Its documents
(`adecwatts/docs/`) hold the frame, the timing and the formats.

Feeding it through the samples contract would mean inventing 100 000 samples
per second and D0/D1 edges, and would lose the voltage, the power and every
channel but one.

## Decision

### 1. Two pipelines, chosen by the registry

`drivers.registry.DriverEntry` gains `pipeline`: `"samples"` (the default) or
`"records"`. `registry.pipeline_of(name)` returns it, and `"samples"` for a
name that is not registered, so an unknown `--driver` still fails as before,
through `load_driver`. It is the only source of truth: no capability and no
`isinstance` test decides the pipeline.

- **samples**: the ADR 0013, 2.1 contract, unchanged. PPS/PTP or system time;
  legacy output only.
- **records**: the driver timestamps and formats its own lines, and the
  pipeline writes them as they come. `--format legacy` (the default) or
  `rich`. PPS/PTP does not apply: no `unix_time` process.

### 2. The contract (`drivers/base.py`, `limits.py`)

- `DriverCapabilities.samples_range: tuple[int, int] | None = None`: the `-s`
  bounds of a records driver. The existing entries leave it None.
- The MV2 declares `sample_rate_hz=100`, `modes=()`,
  `source_voltage_mv=None`, `dut_power_control=False` and
  `samples_range=(1, ADECWATTS_SAMPLES_MAX)`, with `ADECWATTS_SAMPLES_MAX = 100`
  in `limits.py`.
- The sample-rate refusal (`monitor.device_settings`, and the collectors'
  `_check_sample_rate`) applies to samples drivers only.
- New protocols:
  - `RecordDriver`: `name`, `capabilities`, `detect(settings)` and
    `open(info, settings)`. `detect` takes the settings because the units come
    from the driver's configuration file.
  - `RecordDevice`: in the parent, `power_on()` and `power_off()` (no-ops),
    `start()`, `stop()`, `close()`; in the reader, `reader_session()` and
    `read()`, which returns within 0.5 s and raises `DeviceInitError` on a port
    error (only a `MonitoringDriverError` reaches the parent), possibly after
    returning once a marker of its own that its `lines()` takes as the end of
    the output (section 5); in the
    collector, `lines(chunk) -> list[str]` and `final_lines() -> list[str]`;
    and `plain_lines: bool`, true when its lines take a plain `\n` terminator
    in every sink.
  - `Driver.detect()` is unchanged, so the PPK2 and PicoScope adapters and the
    test fakes stay as they are.
- `DeviceSettings` gains `adecwatts_config`, `output_format`, `channels` and
  `rows_per_s`. They stay None for samples drivers, whose settings tests
  compare exactly. `DeviceInfo` gets no field: `PicoScopeUnit` subclasses it.

### 3. `monitor.py`

- New options: `--format {legacy,rich}`, `--adecwatts-config PATH`,
  `--adecwatts-channels IDS`. `--f` stops being an accepted abbreviation of
  `--file`, since it now matches `--format` too.
- `-s` defaults to None and is resolved in `process_arguments`:
  `DEFAULT_SAMPLES` for samples drivers, None (every value) for records
  drivers. A `--hold` acquisition's options are parsed the same way.
- A records driver gets `ppsptp=False` at parse time, logged at INFO, without
  the gpiozero warning.
- `device_settings` refuses, before any hardware is touched, with
  `invalid_configuration`: `--format rich` for a samples driver;
  `--adecwatts-config` or `--adecwatts-channels` for another driver; an
  `adecwatts` run without `--adecwatts-config`; an `-s` outside the driver's
  `samples_range`. `-m`, `-v`, `--power-only` and `--hold` are refused by the
  existing capability checks.
- `_hold_run_config` refuses the three new options.
- `open_device` calls `detect(settings)` for a records driver, `detect()` for
  a samples one. `--device` is the serial number the driver reports (the MV2
  master's).
- `start_workers` tests the pipeline first: a records run starts no
  `unix_time` process and runs `data_collector_records`, with the same
  arguments as the other collectors.

### 4. The records collector (`data_collector/records.py`)

It skips the rate check and opens its output through `open_sink`, so an
output that cannot open exits 1 and the parent raises `OutputEndedError`; it
never exits 2, which means "no PPS edge" (ADR 0017). It writes
`device.lines(chunk)` for every queued chunk until the None sentinel, then
`device.final_lines()`, then closes its sink. An exception in the device's
code closes the sink too (a file keeps the lines written before: the forked
collector exits through `os._exit`, which flushes nothing), then ends the
collector with status 1, an output end as any other.

`sinks.make_sink(..., plain=False)`: with `plain=True` (a device whose
`plain_lines` is true, the rich format) every sink terminates a line with
`\n`; otherwise the legacy terminators stay unchanged (`" \n"` in a file,
`"\r\n"` on stdout, `"\n"` on TCP), which the golden master and
`tests/test_sinks.py` pin.

### 5. The MV2 adapter (`drivers/adecwatts_adapter.py`)

- `detect(settings)` loads the TOML and returns its `[[device]]` entries whose
  port exists, as model `MV2`, serial = the device's serial number (the
  master's), location = the port.
- `open` selects the channels, opens the port read-only and exclusively,
  probes it (frames seen, block count against the configuration) and keeps
  the selection. The port is opened in the parent and reaches the reader
  through `fork`, as the PPK2's; `reader_session()` drops the input buffered
  before it, and the parent's `stop()` releases the port once the reader has
  left it (`monitor.py` closes no device after a run, and the port's
  exclusive mode would otherwise outlive the run while any process still
  holds it). The driver's `Pipeline` is built in the collector, at its first
  chunk, so its clock anchor and its `run` record belong to the run, not to
  the open; the run is dated from that chunk's read (its monotonic stamp, the
  driver `Pipeline`'s `start_mono_ns`), not from the collector's call, else
  the whole first segment would be shifted forward by the queue's latency
  (`t` never decreases below the `run` record's). The driver reads the clocks
  once for both the run's date and the first segment's anchor, each reading
  bracketed by two monotonic reads, so neither the few nanoseconds between
  two readings nor a preemption shifts or skews the first segment.
- Errors, with hints (the `dialout` group, the Docker device mapping, the RJ
  topology): a configuration or channel-selection error is
  `DriverConfigurationError`; a missing port is `DeviceNotFoundError`; a
  permission, busy port, no frame or block-count mismatch is
  `DeviceInitError`.
- End of run: the reader stops on its `SIGALRM` (`-t` or `--stop`), so the
  `summary` record's `end_reason` is `signal`. A port lost while reading is
  queued once as a marker, which ends the driver's pipeline with `end_reason`
  `port_lost`; the next `read()`, or the end of `reader_session()` if the run
  stops first, raises the `DeviceInitError`, so the run fails as any reader
  failure does.

### 6. The service

- `service/protocol.py`: a `CAPABILITIES` entry per registered driver, in
  registry order. `mode` emits nothing for a driver without modes and is
  refused when given. `samples` is checked per pipeline: absent emits nothing
  for a records driver; given, it must be within the driver's
  `samples_range`. `pps_ptp: true` is refused for a records driver; absent or
  false emits nothing. `format`: absent or `legacy` emits nothing, so every
  PPK2 argv stays byte-identical; `rich` for records drivers only.
  `channels` maps to `--adecwatts-channels`. The hold and power-only builders
  refuse the new parameters.
- `service/server.py` reads `MONITORING_ADECWATTS_CONFIG` at start-up and
  passes it as `--adecwatts-config`; an `adecwatts` `start` is refused while it
  is unset. The path never comes from a client.
- `service/broker.py`: the progress parse recognises a rich line by its
  `{"t":` prefix (one optional space after the colon) before the legacy
  `" ; "` split; `INGEST_TAIL_MAX_BYTES` rises to 65536 (a rich line is under
  64 KiB).
- **Rows (amends the counting of ADR 0018)**: `rows` and `last_run.rows` count
  the lines of the stream, whatever they carry. For a rich run that includes
  the `run`, `event` and `summary` records, so `rows` still tells a consumer
  when it has every line.

### 7. Build, install, Docker

- `.gitmodules`: `adecwatts` -> `../adecwatts-api-python.git`. The extra
  `adecwatts = ["pyserial>=3.5"]`; the driver's tests join the testpaths; ruff
  excludes the submodule, as the other two; a `--run-adecwatts` tier and its
  marker (the real MV2).
- `install.sh` and `install-docker.sh` map `adecwatts` to its submodule.
  `install-docker.sh` with the MV2 needs `ADECWATTS_CONFIG` (the host's TOML)
  and `ADECWATTS_PORT`, and deploys the TOML and the
  `docker/docker-compose.adecwatts.yml` override beside the manifest: not
  privileged, the port mapped at the same path inside and out (one TOML
  serves both), the TOML mounted read-only and named by
  `MONITORING_ADECWATTS_CONFIG`. The container then refuses to start without
  the MV2. Mixed hosts keep `privileged` and bind-mount `/dev/serial`
  read-only: privileged mode copies the device nodes, not their by-id links.
- `setup.sh` offers `adecwatts`; a CP2102 (`10c4:ea60`) is shown as found but
  left unticked, since the chip is generic.

### Amendments to ADR 0013

- **2.1**: the 100 kS/s contract is the samples pipeline's. A records driver
  delivers timestamped, formatted lines instead (sections 1 and 2 above).
- **"Adding a future driver"**: a records driver also sets
  `DriverEntry.pipeline = "records"`, implements `RecordDriver` and
  `RecordDevice`, declares its `-s` bounds in `samples_range`, and takes its
  own options in `monitor.py` and `service/protocol.py`. The reader is
  unchanged; the collector is `data_collector_records`.

## Consequences

- PPK2 and PicoScope runs: only the dispatch and the option resolution change,
  never the measurement arithmetic; their argv, files and streams stay
  byte-identical, which the default tier (golden master included) holds. No
  PPK2 bench run (V1) is possible in this effort. That residual risk is
  recorded as open work.
- One acquisition per node, as before (one PID file, one service session): an
  MV2 run excludes a PPK2 run from the same checkout.
- An MV2 legacy line has the shape of a PPK2 line, so the current consumers
  plot it unchanged; its value is an RMS AC current, not a DC one.
- A records run's timestamps are the host clock's (`docs` of the driver:
  relative precision about a millisecond, absolute precision the host clock's);
  `pps_ptp` is false in its `run` record.
- Rejected alternatives: a fake 100 kS/s stream (invents data, loses V, P and
  every channel but one); a second program beside `monitor.py` (duplicates the
  PID file, the service, the installers and the Docker image).

## Addenda

### A1 -- The installers carry the MV2's TOML and port (2026-10-29)

Found by the review of the installers' Adecwatts support (2026-10-29): the MV2
was installable, but its TOML did not reliably reach the service.
- `install.sh --tcp-service` rewrote `/etc/default/monitoring-service` with the
  endpoints only, so the `MONITORING_ADECWATTS_CONFIG` line added there by hand
  was lost at every reinstall or update, and the service then refused
  `adecwatts` starts.
- The wizard never asked for the TOML or the port. On Docker, `build_command`
  passed `ADECWATTS_CONFIG`/`ADECWATTS_PORT` only from its own environment,
  which `sudo sh monitoring.run` resets, so the one-file install ended in
  `install-docker.sh`'s "needs ADECWATTS_CONFIG" error after the summary. On
  bare metal with the TCP unit, the unit was installed without its TOML.

The maintainer decided (2026-10-29):
- **`install.sh`: set and keep.** `MONITORING_ADECWATTS_CONFIG=<toml>` (a
  readable file; a relative path is taken from the start directory; no
  newline or backslash, which the EnvironmentFile syntax would alter) is
  written to the unit's environment file, in place of an earlier line. It is
  refused before any change without `--tcp-service` or without `adecwatts` in
  `DRIVERS`. Unset, the last such line of the earlier file is kept verbatim;
  set but empty, it is removed (refused without `--tcp-service`, accepted with
  any `DRIVERS`: how a node leaves the MV2). The file is complete before the
  unit restarts.
- **The wizard asks, its screens the only source.** Two steps after the
  service's: the TOML (an input, refused on screen unless a readable file, and
  on bare metal with a backslash), with `adecwatts` on Docker and on bare
  metal with the TCP unit; the port, on Docker only, among the
  `/dev/serial/by-id` links whose tty's USB device is the CP2102 `10c4:ea60`
  (none: Rescan or Back). Docker gets `ADECWATTS_CONFIG` and `ADECWATTS_PORT`,
  bare metal with the unit `MONITORING_ADECWATTS_CONFIG`; Cancel or Esc goes
  back one step and changes no answer; the wizard's own environment no longer
  reaches the command, and the summary and the final screen name both.

Tests (default tier, by the test agents): `tests/test_install_sh.py`
(`TestAdecwattsConfig`) and `tests/test_setup_sh.py` (the two screens on a pty,
`cp2102_ports` against fake udev and sysfs trees laid out as the dev PC's, the
command, summary and next steps, the real installers' checks on the wizard's
commands); each failed before the fix.

### A2 -- With `-s N`, the first bucket can precede the `run` record (2026-11-17)

Found by the MCP39F driver's live validation (`mcp39f/docs/hardware-testing.md`,
M7) and seen on the MV2 too: with `-s N`, a row's `t` is its bucket's start on
the epoch grid, so when a run starts inside its first bucket, that bucket's
rows carry a `t` earlier than the `run` record's, by less than 1/N s (481 ms
for the MCP39F, 264 ms for the MV2, at `-s 1`). Every other line keeps section
5's rule (`t` never decreases below the `run` record's). The maintainer chose
to document the exception rather than change the drivers (2026-11-17): both
drivers' `docs/output-formats.md` state it.

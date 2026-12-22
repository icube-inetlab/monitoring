# Architecture

This document describes the components of the energy-monitoring tool, their
responsibilities, the main data flows and the major design choices. It targets a
developer (human or AI) discovering the project. For the rationale behind
specific decisions, see the [Architecture Decision Records](adr/). The French
end-user/validation report lives in [`documentation/monitoring_FR.md`](../documentation/monitoring_FR.md).

## Purpose

Acquire the power consumption of an IoT device with a **Nordic Power Profiler Kit
II (PPK2)** or a **PicoScope 2000A MSO** and timestamp every sample with
**microsecond accuracy**; measure mains loads with an **Adecwatts MV2 / 6I**
or a **Microchip MCP39F511N**.
Accuracy of the measured current is the project's first priority. The hardware
sits behind a driver boundary (`drivers/`): the pipeline that timestamps,
averages and writes is the same for every samples device (the PPK2, the
PicoScope); a records driver (the MV2 or MCP39F, ADR 0021) timestamps and formats its own
lines, which the records pipeline writes ([below](#drivers----device-agnostic-driver-interface)).

## Major design choices (summary)

| Choice | Why | ADR |
|--------|-----|-----|
| Timestamping via the device's **digital channels** (PPS on D0, serialized Unix time on D1), first on the PPK2, then on PicoScope PORT0 | The sample stream and the time reference share the same acquisition clock, so the second boundary is located *inside* the sample stream | [0001](adr/0001-timestamping-via-ppk2-digital-channels.md) |
| PPK2 driver kept as a **separate GPL-2.0 git submodule** | Keep the BSD-3-Clause tree free of GPL source | [0002](adr/0002-ppk2-driver-as-gpl-submodule.md) |
| **Measurement core is frozen**; only the output path is optimized | Preserve bit-for-bit measurement results | [0003](adr/0003-freeze-measurement-core.md) |
| The **arithmetic** stays frozen, but how its inputs are obtained may be optimized, gated by a **golden master** | The per-sample decode kept the collector below real time; re-deriving immutable lookups per sample is not part of the result | [0010](adr/0010-bind-decode-constants-per-buffer.md) |
| **Opt-in hardware test tiers** | Keep CI and dev machines hardware-free while still testing on the bench | [0004](adr/0004-opt-in-hardware-test-tiers.md) |
| Each second **labelled from the PPS count**; the D1 frames only anchor and check the labels, judged by the time their chunk was read (revises 0005, supersedes 0009) | A skipped or late frame must not shift the rest of the run, and a corrupt, late or stale frame must not anchor it | [0015](adr/0015-label-seconds-from-the-pps-count.md) |
| **Several drivers** behind one interface, selected at run time; the PicoScope driver a separate BSD-3-Clause submodule; the main process never loads Pico's SDK | A second device (above 1 A, fixed ranges) without duplicating the pipeline, nor imposing its proprietary SDK on PPK2 users | [0013](adr/0013-multi-driver-monitoring-architecture.md) |

## Components

### `monitor.py` -- orchestrator and CLI
- Parses arguments into a frozen `Config` dataclass (`process_arguments`, which
  accepts an injectable `argv` for testing).
- Selects and opens the hardware through `drivers/` (ADR 0013 S5) and imports
  neither the PPK2 driver nor pyserial:
  - `load_driver(--driver)`, `ppk2` when the option is omitted;
  - `device_settings` checks the driver's `DriverCapabilities` before any
    hardware is touched: a `sample_rate_hz` other than the contract's 100 000
    is `invalid_configuration`, then `-m`, `-v` and `-P`: a mode it does not
    offer, a voltage outside its range or given to a driver that does not supply
    the DUT, or `-P`/`--hold` without DUT power control is `invalid_configuration`. An
    omitted `-m`/`-v` takes its default (`ampere_meter`, 5000 mV) only for a
    driver with that capability, so `Config` keeps them as given (None when
    omitted). The `--pico-*` options (S12) are refused for any driver but
    `picoscope`; there `--pico-shunt-ohm` and `--pico-gain` are required and
    positive, and `--pico-range-mv` defaults to 1000 (`limits.py`). They reach
    the driver as `DeviceSettings.range_mv`, `shunt_ohm` and `gain`;
  - `select_device` picks the unit among those `detect()` reports: the one
    `--device SERIAL` names, else the only one connected (`device_not_found`,
    `multiple_devices`);
  - `open(info, settings)`, then `power_on()`.

  Detection, calibration and the open retries live in the PPK2 adapter
  (`drivers/ppk2_adapter.py`, below).
- Reports every driver failure (`MonitoringDriverError`) on stderr as
  `error[<code>]: <driver>[/<model>]: <message>`, then `hint: <fix>` when the
  error has one, and exits with status 1. Argument errors that do not depend on
  the driver keep their `Error: ...` line and usage.
- `--list-drivers` loads each registered adapter and prints whether it is
  usable, touching no hardware. `--check` runs the open path above, prints
  `ok: <driver>/<model>: serial <serial> at <location>` and releases the unit
  (`close()`) without powering the DUT or acquiring. `--stop`, `--power-off`,
  `--list-drivers` and `--check` are mutually exclusive, and `--check` honours the PID-file guard
  so it never opens a unit a run is using.
- Spawns the worker processes, and starts, stops and powers off the device
  through its `Device`. Owns the process lifecycle and the `process.pid` file.
  A start that fails terminates and joins the workers it had started (a
  worker left running would block the process's exit), and a device that
  fails to stop still lets the collector drain; the run then removes
  `process.pid` and the error propagates (ADR 0014 A6).
- Runs the reader as `read_until_stopped` (S12): a `MonitoringDriverError`
  raised there, where the PicoScope opens and streams its unit, comes back
  through a pipe. The parent tears the run down as usual, removes `process.pid`
  and reports the error as above, exit status 1. A reader that fails without
  one (a crash, a kill) ends the run with status 1 too, logged as "the
  acquisition's reader failed (exit code N)" (ADR 0014 A7).
- Waits for the reader for at most `-t`, and ends the run on its collector's
  end (`_wait_for_reader`, ADR 0014 A3). A collector that ends under a running
  reader (its output failed: an unwritable `-f`, a refused `--output-addr`)
  gets the reader and the timestamp sender terminated, as inside a hold. The
  run is torn down as usual, `process.pid` is removed, and `monitor.py` logs
  "the acquisition's output ended (collector exit code N)" and exits with
  status 1. A PPS/PTP collector that saw no PPS edge for 10 s ends the same
  way, with exit code 2, logged as "the acquisition ended: no PPS edge on D0
  for 10 s (collector exit code 2)" (ADR 0017). Before, once the queue's
  pipe was full the reader could not even exit, so the run never ended, with
  `-t` or without. A PPS/PTP collector whose labels held no anchor for 10 s of
  samples ends the same way too, with exit code 3, logged as "the acquisition
  ended: no on-time Unix time on D1 for 10 s (collector exit code 3)" (ADR
  0017, amendment 1). After `-t` the teardown
  watches the collector the same way while it waits for a reader still
  flushing its last reads (`_join_reader`, ADR 0014 A6).
- `--hold` (`hold_until_ended`, ADR 0014), the service's power-only session:
  opens the unit and powers the DUT once, then runs acquisitions on JSON
  commands read from stdin (`start` with an acquisition's options, `stop`) and
  reports `ready`, `started`, `ended` and `rejected` (naming the refused
  command, `cmd`) as JSON lines on stdout.
  Each acquisition forks its workers through `start_workers` and ends through
  `stop_workers(power_off=False)`: only the device's measuring starts and
  stops. Its queue's feeder thread is joined before the next fork, and the
  `None` sentinel goes to a live collector only, so an aborted run leaves no
  thread in the hold. A collector that ends under a running reader (its
  output failed, or it saw no PPS edge or no Unix time to anchor on: ADR 0017
  and its amendment 1) ends the run: the reader and the timestamp sender are
  terminated, and `ended` carries the collector's exit code, or the missing
  PPS or Unix time by name. `stop` does the
  same if the collector ends while it waits for the reader (`_stop_run`,
  ADR 0014 A6). A start the
  device fails is `rejected`, a teardown it fails ends the run with that
  error, and the hold goes on either way. The hold's options (`--driver`,
  `--device`, `-m`, `-v`) cannot be given to an acquisition, which writes to
  `--output-addr` or `-f`, never stdout; its options are parsed without `-h`,
  and its `-d`/`-V` set the root log level (the more verbose of its own and
  the hold's) for its duration only. Only an `ampere_meter` hold acquires.
  `process.pid` holds the hold's PID. `SIGUSR2` aborts the running acquisition
  (`SIGTERM` to its workers, then `SIGKILL`) and keeps the hold; end of input,
  `SIGINT`, `SIGTERM` or `SIGALRM` end it: the running acquisition is stopped,
  then the DUT powered off and the unit closed. The hold's signal handler,
  inherited by the workers, restores their previous disposition and re-raises,
  so they react to a signal as without a hold.

### `reader/reader.py` -- device read loop
- Tight loop that reads raw chunks from the device and pushes them onto the
  inter-process `Queue`: `read()` inside the device's `reader_session()`. For the
  PPK2 a chunk is one 1024-byte serial read (`get_data()`), and the session
  flushes stale input before the first one. For the PicoScope the session opens
  and streams the unit, and a chunk is a `picoscope_mso.Samples`, CH A counts
  and PORT0 words, 4864 samples about every 48 ms.
- It pairs each read with the system time taken just before it, in both modes:
  the anchor of the `--no-pps-ptp` timeline, and in PPS/PTP mode the time the
  collector judges each frame by (ADR 0015).
- Stops on `SIGALRM` (either the `--time` timer or an explicit `--stop`). It is
  the process whose PID is stored, so stopping it stops the acquisition.

### `data_collector/` -- decode, timestamp, average, write
- `data_collector()` consumes the queue. For each chunk it calls the device's
  `decode()`, which returns the current samples in uA and channels D0 and D1; for
  the PPK2 that is the driver's `get_samples()` then `digital_channels()`.
- Both collectors first refuse a device whose declared `sample_rate_hz` is not
  `PPK2_SAMPLE_RATE_HZ` (100 000), exiting with status 1 before opening the
  output: the decoders and the timelines below assume that rate (ADR 0013).
  `monitor.py` refuses such a driver earlier, before detection
  (`device_settings`).
- `PpsDetector` (in `decoders.py`) locates the PPS rising edge on D0 -- the exact
  one-second boundary inside the sample stream. With no edge for 100 050
  samples it logs `no pps after <n> samples`, then once per second of samples.
  After 10 s of samples without an edge (`NO_PPS_TIMEOUT_S`), at the start or
  mid-run, the collector ends the run with exit code 2 (`NO_PPS_EXIT_CODE`):
  no row can be labelled without one, and the rows already written stay
  (ADR 0017).
- `UnixTimeDecoder` (in `decoders.py`) decodes the serialized Unix time on D1
  using RS232 bitstream decoding (each bit spans `bit_size` digital samples). A
  run of equal bits spans several reader chunks, so it is counted only once it
  ends; framing comes from the protocol -- a frame opens on the low start bit,
  and a high run longer than a whole frame is the inter-frame gap -- so the
  decoder resyncs within one second from any state (ADR 0012).
- `SecondLabeller` (in `decoders.py`) gives each PPS period its Unix second
  (ADR 0015). A frame is *on time* when the chunk that completed it was read
  during the second it carries (`int(t) == value`); the first on-time frame
  anchors the series (a frame before the first PPS edge anchors the period that
  edge opens, and the partial period before it is not written). A period
  within 0.5 % of 100 000 samples is written as one second and moves the label
  by one, so a frameless period keeps its own second. The samples of any other
  period add to a count from the reference edge, and the next period's label
  is the reference label plus that count in whole periods, a half-way count
  rounded up: a period over which it moves by two or more (a missed edge) is
  dropped with an error, unless it moves by exactly two and each half of the
  period's `p` samples (`p // 2`, `p - p // 2`) is within 0.5 % of 100 000:
  that single missed edge is written as two seconds split at the midpoint,
  with a warning (ADR 0015 amendment 5). Any other period more than 0.5 % off
  100 000 samples is dropped too (a second split by a spurious edge, ADR 0015
  amendment 4); its samples still count, it counts toward no resync, and in
  the anchor's own period it drops the anchor. The closing edge of each period
  written becomes the reference edge, so neither the PPK2's rate offset nor a
  gap's remainder adds up over a long run (ADR 0015 amendment 6).
  Each frame is judged against its period's label: confirmed (`UNIX time (IN)`),
  late, a second frame, or a mismatch (an error; the labels stay); three
  consecutive periods whose single frame is on time and off by one same offset
  move the labels by it from the next period on. Once more than 10 s of
  samples (`NO_UNIX_TIME_TIMEOUT_S`) have passed with no anchor held, never
  taken or dropped, the collector ends the run with exit code 3
  (`NO_UNIX_TIME_EXIT_CODE`): no row can be labelled, and the rows already
  written stay; any anchor taken starts the count over (ADR 0017, amendment
  1).
- One PPS period's samples are spread over its second as `--samples` rows,
  one per sample at full rate, each stamped at its first sample's position
  (`average_second_rows`, ADR 0026), and written as
  `timestamp.offset_us ; current_mA`.
- `data_collector_noptp()` is the `--no-pps-ptp` variant: it stamps samples with
  system time on a continuous timeline anchored on the first read, and averages
  `PPK2_SAMPLE_RATE_HZ / --samples` consecutive raw samples per row (ADR 0008);
  at the default full rate it emits every raw sample unchanged.

### `serialize/serialize.py` -- RS232 codec + GPIO TX
- Pure RS232 (de)serialization (`rs232_serialize`, `rs232_deserialize`,
  `calculate_parity`) with no hardware dependency.
- GPIO bit-banging helpers (`rs232_init_gpio`, `rs232_send`, ...) import `gpiozero`
  **lazily** so the pure functions remain importable and testable without GPIO.

### `unix_time/unix_time.py` -- per-second time emitter
- Every whole second it serializes the second it slept to (32 data bits, even parity,
  1 stop bit) and bit-bangs it on **GPIO17** at **110 baud**. This GPIO is wired
  to the device's D1 digital input (PORT0 D1 on the PicoScope). GPIO is initialized inside the function (no
  import-time side effect).
- A frame that would start more than 0.5 s after its second is not sent, since it
  would end after the next PPS edge: that second gets no frame (WARNING `not
  sent`).
- Its log records are queued, after the frame, and written by a thread of their
  own: a log write blocked on the host's disk never delays a frame (ADR 0013
  A21).

### `ppk2/` -- PPK2 serial driver (GPL-2.0 submodule)
- The `PPK2_API` class: serial transport, ADC-to-current calibration
  (`get_adc_result`), source-voltage conversion, raw sample/digital parsing
  (`get_samples`, `digital_channels`). Derived from
  [IRNAS/ppk2-api-python](https://github.com/IRNAS/ppk2-api-python). See
  [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).

### `picoscope_mso/` -- PicoScope 2000A MSO driver (BSD-3-Clause submodule)
- The `picoscope-api-python` repository, mounted like `ppk2/` (ADR 0013, 2.4,
  S8). `sdk.py` loads picosdk's `ps2000a` on first use (`check_loadable()` for a
  helper process); `models.py` maps a variant to its `ModelSpec` (the PicoScope
  2206B MSO, recorded from a bench unit).
- Discovery (S9): `device.py` lists the units no process holds open
  (`enumerate_units`) and identifies each one (`identify`, `discover`: open by
  serial, variant, `MaximumValue`, close), returning plain data.
- Streaming (S10, S11): `device.open_stream(serial, range_mv)` keeps the unit
  open for a `with` block, sets CH A to DC coupling on a range of its model,
  enables PORT0 (D0..D7) at a logic threshold of about 1.37 V, disables CH B
  and PORT1, and streams CH A and PORT0 at exactly 10 us (else
  `SampleIntervalError`), each into a one-second ring. `Stream.read()` returns
  the samples since the last read, about every 48 ms, as `Samples`: `ch_a`, an
  `array('h')` of ADC counts, and `port0`, an `array('H')` of PORT0 words, as
  many of each, sample for sample. `digital_line(port0, n)` returns line Dn as
  0 and 1 (D0 the PPS, D1 the Unix time, ADR 0013 2.5). CH A over range logs a
  warning at the first block and the count at the stop.
  `convert.adc_to_volts()` turns counts into volts from the range and
  `MaximumValue`, with numpy (the only module that imports it).
  `tools/capture_fixture.py` records reads into a fixture file (format 2: CH A
  and PORT0).
- `errors.py` holds `UnsupportedModelError`, `PicoStatusError` (a call's
  `PICO_...` status) and `SampleIntervalError`. The driver needs Pico's
  `picosdk` wrappers (ISC, the `picoscope` extra, with numpy) and Pico's native
  `libps2000a`, which this project never redistributes. See
  [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).

### `adecwatts/` -- Adecwatts MV2 / 6I driver (BSD-3-Clause submodule)
- The `adecwatts-api-python` repository, mounted like `picoscope_mso/` (flat
  layout: the repository root is the package). Read-only on the port: it never
  writes to the device. `transport.SerialPort` opens it exclusively (flock and
  TIOCEXCL); `probe` checks frames and block count against the TOML;
  `pipeline.Pipeline` turns bytes into lines (framing, decoding, validity,
  host-clock timing, the +2 half-cycle alignment, `-s` averaging, the legacy
  and rich formats). Its own docs (`adecwatts/docs/`) hold the protocol, the
  formats and the measured capabilities.

### `mcp39f/` -- MCP39F511N driver (BSD-3-Clause submodule)

- `mcp39f-api-python`, with only pyserial as a runtime dependency. A required
  TOML supplies named devices, channels and register resolutions. Only
  MCP39F511N and 50 Hz are enabled; the accumulation interval N (0..4)
  follows each run's `-s` (ADR 0024).
- On the meter: its ID probe and allowlisted register reads, plus five
  allowlisted frames writing N (volatile, read back), sent at a run's start
  and after a chip restart, only when the chip holds another N. A paced
  `Poller` returns picklable readings; the driver
  pipeline timestamps on the host, decodes/scales and formats legacy/rich
  records. No dependency on the Adecwatts driver.
- `drivers/mcp39f_adapter.py` opens/probes in the parent without writing
  (`--check`), writes the run's N in `start()`, which `start_workers` calls
  for a records device before forking its workers (ADR 0024, A2), builds the
  poller after fork in the reader (with the start's write, for its settle),
  and builds the pipeline in the collector at the first reading's monotonic
  timestamp. A picklable marker finalizes port loss (`port_lost`) or a chip N
  outside 0..4 (`error`) before the reader raises its mapped error.
  Stop/close release the port.
- Capabilities: nominal rate 50, output range 1..50 rows/s per series, config
  file and channel selection; no modes, source voltage, DUT power or PPS/PTP.
  Service startup discovers `MONITORING_MCP39F_CONFIG` through ADR 0023.

### `drivers/` -- device-agnostic driver interface
- The boundary between the pipeline and the hardware decided in
  [ADR 0013](adr/0013-multi-driver-monitoring-architecture.md). `monitor.py`
  opens the hardware through it (S3), and `reader` and `data_collector` read and
  decode through the `Device` it returns (S4); none of the three imports the
  PPK2 driver.
- `base.py`: the `Driver` protocol (`name`, `capabilities`, `detect()`,
  `open(info, settings)`) and the `Device` protocol, plus the plain-data
  `DeviceInfo`, `DriverCapabilities` and `DeviceSettings`. Each `Device` method
  belongs to one process: the parent powers, starts, stops and closes the unit;
  the reader brackets its reads in `reader_session()` and calls `read()`; the
  collector turns each chunk into `(current_uA, d0, d1)` with `decode()`. A
  `Device` also declares its `sample_rate_hz`, which the collector checks;
  `monitor.py` checks the driver's `capabilities.sample_rate_hz` before
  detection.
- Configuration and channel selection are independent `DriverCapabilities`
  flags, `config_file` and `channel_selection`, both false by default
  ([ADR 0023](adr/0023-driver-neutral-configuration.md)). The MV2 enables both;
  a records pipeline alone enables neither. `monitor.py --driver-config` and
  `--channels` become `Config.driver_config` and `Config.channels`, then
  `DeviceSettings.config_path` and `DeviceSettings.channels`. A required config
  is checked before detection; unsupported options are refused before hardware.
  Samples-driver settings keep these fields unset.
- The service stores node paths in `MonitoringService.driver_configs`, a mapping
  keyed by driver name. At startup it reads `MONITORING_<DRIVER>_CONFIG` only
  for registered drivers declaring `config_file`; the selected driver gets only
  its own path. Clients never supply that path. The service still runs one
  acquisition at a time, and a checkout still has one acquisition owner. Drivers
  combining a required configuration file with DUT power switching are unsupported.
- `errors.py`: `MonitoringDriverError` and one subclass per failure. Each error
  names the driver and the model when known, and carries a stable `code` (the
  table in ADR 0013, 2.1) and an optional `hint`, the fix, which `str()` leaves
  out. Errors are picklable, since a helper or reader process may raise them.
- `registry.py`: `DRIVERS` maps each driver name to a `DriverEntry` (adapter
  module, driver package = submodule path, pyproject extra, native library);
  `DEFAULT_DRIVER` is `ppk2`. `load_driver(name)` imports only that driver's
  adapter and returns its `DRIVER`. A failure becomes the error the user can
  fix, with a `hint`:
  - unknown name: `driver_not_registered`, listing the registered names;
  - absent or uninitialized submodule (an empty directory imports as a
    namespace package): `driver_not_installed`,
    `git submodule update --init <path>`;
  - missing third-party module: `driver_dependency_missing`,
    `uv sync --extra <extra>`;
  - picosdk's `CannotFindPicoSDKError` (native library not found) or
    `CannotOpenPicoSDKError` (found but not loadable: another architecture, a
    library it needs missing): `driver_dependency_missing`, naming the native
    library.

  Anything else, such as a missing adapter, propagates unchanged. The `ppk2`
  entry's extra is `ppk2` (S6), so without pyserial the PPK2 reports
  `driver_dependency_missing` with the hint `uv sync --extra ppk2`. The
  `picoscope` entry (S8): package `picoscope_mso`, extra `picoscope` (picosdk
  1.1, numpy), native library `libps2000a`.
- `base`, `errors`, `registry` and `spawn_helper` use the standard library only,
  so the package imports whichever drivers are installed, including none;
  importing the registry loads no adapter.
- `spawn_helper.py` (S9): `call(function, *args)` runs one function in a
  short-lived process started with `spawn` and returns its result, or raises its
  error, in the caller. The PicoScope adapter runs there every call that loads
  Pico's SDK, so the parent never loads it and each worker it forks loads its
  own (ADR 0013, addenda A1 and A3).
- `ppk2_adapter.py`: the PPK2 as `DRIVER` (S3). It holds the open path moved from
  `monitor.py`; a run with one connected PPK2 logs and retries as before, and
  since S5 a failure raises a driver error instead of exiting:
  - `detect_ppk2` returns every connected PPK2 as (port, serial), retrying while
    none is listed to ride out USB re-enumeration after a reset, and logs one
    `Found PPK2 at ... with serial number ...` line per unit. `detect()` reports
    them as `DeviceInfo` (model `PPK2`); `monitor.py` chooses.
  - `read_calibration` reads the calibration metadata **reliably**: flush stale
    bytes, retry up to 5 times, and report failure if the device never reports
    `Calibrated` (a silent failure would leave default modifiers in place and
    corrupt every measurement).
  - `open_ppk2` opens the detected port, takes its tty out of canonical mode
    (`configure_serial_line`) and reads the calibration; on any failure it
    **re-detects the chosen serial and re-opens** (the unit may come back under
    another node). A device released moments earlier is still listed while it
    re-enumerates, and its stale node either vanishes before the open (ENOENT)
    or opens and then fails every ioctl (EIO) -- neither is recoverable on that
    descriptor. Only a device that returns its calibration is accepted: a unit
    that never does raises `device_init_failed`, one that disappears
    `device_not_found`, and the run aborts rather than measure uncalibrated.
  - `open()` then applies the source voltage and mode (`configure_device`).
    `Ppk2Device` maps `power_on`/`power_off` to the DUT-power switch,
    `start`/`stop` to measuring and `close` to the driver's reset and release.
  - For the reader and the collector (S4), `Ppk2Device.reader_session()` flushes
    stale input, opens nothing (the unit reaches the reader through `fork`) and
    stops measuring once the reads end, error included: inside a hold the PPK2
    would otherwise queue samples for the next run while the collector drains
    (ADR 0013, A24). `read()` is `get_data()`, and `decode()` is
    `get_samples()` then `digital_channels()`. It declares `sample_rate_hz` =
    100 000.
- `picoscope_adapter.py`: the PicoScope as `DRIVER` (S8, S9). The parent never
  loads Pico's SDK; everything that does runs in the spawn helper:
  - importing the adapter checks there that the SDK loads
    (`picoscope_mso.sdk.check_loadable`) and raises its error again here, so
    `load_driver("picoscope")`, and `--list-drivers`, tell a missing submodule,
    extra or native library from an installed driver;
  - `detect()` runs the driver's `discover()` there and reports each unit as a
    `PicoScopeUnit`, a `DeviceInfo` carrying its variant and `MaximumValue`, and
    logs both. An unknown variant raises `unsupported_model` (the supported
    variants as hint), a failed SDK call `device_init_failed` with its status. A
    unit another process holds open is not listed, so `--check` during a run
    reports `device_not_found`.
  - `open()` touches no hardware: detection already identified the unit (a bare
    `DeviceInfo` is identified first). `--check` prints model and serial.

  - `open()` also checks `--pico-range-mv` against the unit's model
    (`invalid_configuration` naming it) and returns a `PicoScopeDevice` with the
    range and the transfer function. Its parent-side calls do nothing.
  - Acquisition (S12): `reader_session()` opens the unit in the reader with
    `picoscope_mso.open_stream(serial, range_mv)`, which loads the SDK there,
    and stops and closes it on exit; `read()` returns each `Samples`, which
    pickles. `decode()`, in the collector, converts CH A to volts
    (`picoscope_mso.convert`, loading numpy there) and multiplies them by
    `1 000 000 / (shunt_ohm * gain)` for microamperes; D0 and D1 are
    `digital_line(port0, 0)` and `(port0, 1)`. A read holds whole samples, so
    nothing carries over between reads.
  - In the reader, a failed SDK call or an interval other than 10 us is
    `device_init_failed`, and so is a poll failing mid-run, with its status
    (ADR 0013, addendum A5).

  Its capabilities: 100 000 samples/s, `ampere_meter` only, no DUT supply or
  power switch.
- Records drivers ([ADR 0021](adr/0021-record-drivers.md)): a `DriverEntry`
  with `pipeline="records"` (`registry.pipeline_of(name)`, "samples" for an
  unknown name) implements `RecordDriver` (`detect(settings)`, `open`) and
  `RecordDevice` instead: the parent's calls as above, the reader's
  `reader_session()` and `read()` (within 0.5 s; a port error raises
  `DeviceInitError`), and in the collector `lines(chunk)` and `final_lines()`,
  the driver's own timestamped, formatted lines, plus `plain_lines` (rich
  lines end with `\n` in every sink). `monitor.py` resolves `-s` (every value
  when omitted, within `capabilities.samples_range`), forces `ppsptp=False`,
  calls `detect(settings)`, and `start_workers` runs
  `data_collector.records.data_collector_records` with no `unix_time`
  process; it closes its output on an exception in the device's code too.
- `adecwatts_adapter.py`: the Adecwatts MV2 as `DRIVER`. `detect(settings)`
  lists the TOML's devices whose port exists (model `MV2`, serial = the
  master's, location = the port); `open()` selects the channels, opens the
  port in the parent (inherited by `fork`, as the PPK2's) and probes it (no
  frame or another block count: `device_init_failed`); a configuration or
  selection error is `invalid_configuration`, a missing port
  `device_not_found`. `reader_session()` drops the input buffered since the
  probe, and `stop()` releases the port once the reader has left it. The
  collector builds the driver's `Pipeline` at its first chunk, dated from
  that chunk's read. A port lost mid-run is queued once as a marker, which
  ends the output with `end_reason` `port_lost`, then raised; any other end is
  `signal`.
  Capabilities: 100 frames/s, no modes, no DUT supply or power switch, `-s`
  1 to 100.

### `service/` -- TCP service (Docker or a systemd unit)
- An optional front-end (used by the Docker image) that wraps the CLI: a control
  TCP endpoint receives JSON commands, maps them to a `monitor.py` argv
  (`service/protocol.py`) and runs the acquisition as a subprocess; a data TCP
  endpoint streams the plain-text measurement lines to consumers in real time
  (broker fan-out). The subprocess streams via `--output-addr` /
  `data_collector/sinks.py` instead of writing a CSV. The CLI itself is unchanged.
  See [adr/0006-containerized-socket-service.md](adr/0006-containerized-socket-service.md),
  [`docker/README.md`](../docker/README.md) and, for the consumer-facing
  contract, [service-protocol.md](service-protocol.md).
- Five modules, split by concern: `server.py` (the three endpoints, the session
  lifecycle and the control protocol), `protocol.py` (JSON command -> `monitor.py`
  argv, with the bounds shared from `limits.py`), `broker.py` (fan-out to the
  data consumers plus the delivery-lag tracking `status` reports, the run's
  row count and its open ingest streams, ADR 0018),
  `stopping.py` (the stop policy: drain while the acquisition keeps delivering,
  then escalate to the process group) and `hold.py` (the commands to and the
  events from a power-only session's `monitor.py --hold`, and the acquisition
  running inside it).
- `power_only` runs `monitor.py --hold` (ADR 0014): a `start` during it runs an
  acquisition inside it (`build_hold_start_argv`: the hold's driver, device,
  mode and voltage, inherited or required equal). `stop` ends only an
  acquisition and `power_off` only the session, each decided under the lock
  against the state at that moment (ADR 0020).
- `start` and `power_only` take a `driver` and a `device`, and a PicoScope
  `start` its `pico_*` params (ADR 0013, S13). `protocol.py` checks each request
  against `CAPABILITIES`, a copy of the drivers' capabilities (importing an
  adapter would load its driver), and leaves to the spawned `monitor.py` what
  only the node can tell: whether the driver is installed and a unit
  connected.

### `services/` + `install.sh` -- clock infrastructure

> **`service/` vs `services/`** -- the one-letter difference is easy to misread:
> the **singular** `service/` (above) is the Python TCP front-end; the **plural**
> `services/` (here) holds the systemd unit files. They are unrelated.

- The target board (Raspberry Pi CM4/CM5) runs as a **PTP client**:
  - `ptp4l-client.service` disciplines the NIC PHC to a PTP Grand Master,
  - `phc2sys-client.service` disciplines the system clock to the PHC,
  - `pps-enable.service` configures the PPS on `/dev/ptp0`, and again once
    `ptp4l` is SLAVE (`pps-enable.sh`, as the entrypoint does; ADR 0016 A1).
- That PPS/PTP stack runs in one place, all of it (ADR 0016): on the host, as
  these units, in the container, where `docker/entrypoint.sh` runs the same
  commands (`MONITORING_PTP_STACK=container`, the default; `host` runs none), or
  in a PTP container of its own beside the service's (`ptp-container`,
  `MONITORING_ROLE=ptp`, ADR 0022). The choices, and how to move between them:
  [docker/README.md](../docker/README.md), "PTP: host vs. container".
  `ptp4l` runs through `ptp4l-compat.sh`, which adds `--ptp_minor_version=0`
  where `ptp4l` accepts it (linuxptp 4.x, whose PTP 2.1 the CM4's PHY does not
  timestamp; 3.1.1 refuses the option).
- `install.sh` installs the project under `/opt/monitoring`, builds the `uv`
  environment (uv in `bin/`, a CPython it downloads in `.python`, none of it in
  root's home: ADR 0016 A2), installs a system-wide `monitoring` command that
  every user can run and, with the host
  stack (`--ptp host`), the services; with `--ptp container` or `--ptp
  ptp-container` it installs none and stops and disables the host's units in
  use. The `INSTALL_SERVICES` / `SKIP_CLONE` flags exist so it can be exercised
  inside a container (see the `install` test tier).
- Both installers take `--archive` (a `.zip`, `.tar.gz` or `.tgz`, path or
  URL) in place of a clone, for a host that cannot clone the repository;
  `make-archive.sh` builds it from a checkout: the commit and its driver
  submodules at their pinned commits (ADR 0016).
- `DRIVERS` (comma-separated among `ppk2`, `picoscope`, `adecwatts` and `mcp39f`, default `ppk2`)
  selects the drivers `install.sh` installs (ADR 0013 S6): it checks out only
  their submodules and runs `uv sync --extra cm4|cm5 --extra <driver>...`; a
  driver's extra bears its name. The default installs what earlier versions
  did. Pico's `libps2000a` is not installed by it. The image's `DRIVERS`
  build argument (default `ppk2`) passes the same selection to `install.sh`,
  and with `picoscope` the build also installs `libps2000a` from Pico's apt
  repository; `install-docker.sh` takes `DRIVERS` too, fetches those
  submodules and hands it to the build.
- The records drivers deploy alike (ADR 0021 A1, ADR 0023): `install.sh
  --tcp-service` writes each one's `MONITORING_<DRIVER>_CONFIG` line, set,
  kept or removed on its own; `install-docker.sh` takes each one's TOML and
  port (`ADECWATTS_*`, `MCP39F_*`) and deploys its compose override,
  unprivileged with records drivers only, privileged beside the PPK2 or the
  PicoScope. The wizard offers both.
- `setup.sh` is a whiptail wizard over the two installers (ADR 0019): it
  probes the board (`/proc/device-tree/model`: the stack only on a CM4/CM5
  whose `/dev/ptp0` has a periodic output), the stack in place, Docker, the
  USB devices; offers only what the host can use; then runs the installer with
  every answer as a flag or a variable, and none of their other settings
  from its own environment (the command shown is the one run: ADR 0019,
  amendment 4; for
  Docker with the host's units not yet installed, `install.sh --ptp host`
  first, then `install-docker.sh --ptp host`: amendment 2). `make-archive.sh -o X.run` wraps the archive and the
  wizard in one self-extracting file. A third stack value, `none`, runs no
  stack (`INSTALL_SERVICES=0` on bare metal, `--ptp none` for Docker); the
  image's `GPIO_EXTRA` build argument (`cm4`, `cm5` or none) lets it run where
  there is no PPS/PTP, an x86_64 host included. `install.sh --tcp-service`
  installs the TCP service as the host unit `monitoring-service.service`.

## Main data flow (PPS/PTP mode)

```
                         PTP Grand Master
                                | (network)
          ptp4l-client / phc2sys-client (or the container's own)
                                |  disciplines the PHC and the system clock
                                v
 unix_time process -- second slept to ---> RS232 serialize (110 baud)
        |                                         | bit-bang GPIO17
        |                                         v
        |                                   device D1
 PHC SYNC_OUT PPS --> NE555 (~30 us pulse) --> device D0
                                                  |
 device measures current -------------------------+ (same sample clock)
   (PPK2: its ADC; PicoScope: CH A)               v
 reader process -- (device.read(), read time) --> Queue
   (PPK2: raw 1024 B serial read; PicoScope: Samples, CH A counts + PORT0 words)
                                                  v
 data_collector process:
   device.decode -> current (uA), D0, D1
     (PPK2: get_samples, then digital_channels;
      PicoScope: CH A volts / (shunt * gain), PORT0 lines 0 and 1)
   PpsDetector(D0) -> one-second boundary
   UnixTimeDecoder(D1) -> Unix time
   SecondLabeller -> each period's second: anchor on the first on-time frame,
     then the PPS count; frames checked at their read time
   average_second_rows -> N rows/second
                                                  v
                  CSV / stdout / TCP: "epoch.offset_us ; current_mA"
```

The device is the PPK2 (D0 and D1 are bits 0 and 1 of its digital word) or the
PicoScope (PORT0 lines D0 and D1). The NE555 monostable stretches the PHC's 4 us
pulse, shorter than a 10 us sample, to about three samples
([`hardware-validation.md`](hardware-validation.md#wiring)).

In `--no-pps-ptp` mode the `unix_time` process, PPS and decoders are not used:
`reader` stamps each read with system time and `data_collector_noptp` writes
`--samples` decimate-averaged rows per second (raw samples at the default full
rate). This mode is forced automatically when `gpiozero`/`unix_time` is
unavailable (e.g. a non-Pi host).

### Timestamps, as the output shows them

**PPS/PTP mode (the default).** The PPS edge on D0 marks each second boundary
inside the sample stream, and the D1 frames give the seconds their Unix time
(ADR 0015): the first frame on time, read during the second it carries by the
host's PTP-disciplined clock, anchors the series; each later second is the
anchor plus the PPS periods counted since, and later frames only check it
(three on time agreeing on one offset move the labels). A decoder that lost
the frame resynchronizes within one second (ADR 0012). The PPS edges bound
each second, and its N samples are spread over it (ADR 0026): sample j lies
at `j * 1 000 000 / N` us rounded half up, and a row at a reduced rate R is the mean
of samples `floor(i N / R)` to `floor((i + 1) N / R) - 1`, stamped at its
first sample. Rows are written as `epoch.offset_us ; current_mA`. The
resolution is one sample, 10 us, for both drivers.

- **Rows per second.** At a reduced rate (`-s` below 100 000), exactly `-s` in
  each whole second that holds more than `-s` samples (one row per sample in
  a second that holds `-s` or fewer, as `-s 99999` can meet). At full rate (the default `-s 100000`), one row per
  sample of the PPS period, never merged: 99 998 rows for 99 998 samples,
  100 003 for 100 003, the last at `.999990` in both. Both devices hold about 100 000 samples per PPS
  period: 99 996 to 100 004 on the PPK2 benches, 99 997 to 100 003 on the
  PicoScope's. A period more than 500 samples off 100 000 is not written
  (ADR 0015, amendment 4); the other part of a split second may still be,
  under its label. A period spanning a single missed edge is the exception:
  it is written as two seconds, each holding half its samples (amendment 5).
- **Start.** Nothing is written before the anchor: the partial
  second before the first PPS edge is dropped, and a frame that is not on
  time (late, corrupt, a previous run's leftover) never anchors. The rows of
  a period that is not written are never built (ADR 0026, amendment 1).
- **Delivery.** Each second is written as one block, once the next PPS edge
  has arrived.
- **Current and time.** On the PPK2 the current and the digital bits share one
  sample word. On the PicoScope, CH A and PORT0 are sampled on one timebase;
  on the bench each PPS edge fell on the same sample on an analog channel and
  on D0 (ADR 0013, addendum A7).

**`--no-pps-ptp` mode.** No PPS or D1 is needed: the timeline starts at the
system time of the first read and advances 10 us per sample, the first 0.5 s
of samples skipped; `-s` averages consecutive samples into each row (ADR 0008).
Its timestamps are as accurate as the host clock at the first read, and then
assume exactly 10 us per sample. The mode is forced, with a warning, when
`gpiozero` or `unix_time` is unavailable (a host that is not a Pi, or an
environment without the `cm4`/`cm5` extra).

## Process model and lifecycle

`monitor.py` uses `multiprocessing` with three workers communicating over a single
`Queue`:
- `unix_time` (PPS/PTP mode only), `reader`, and `data_collector[_noptp]`.
- The PPK2 driver's own `PPK_Fetch` / `PPK2_MP` helpers are **not** used; this
  project owns its pipeline.
- The workers are started from an explicit **`fork`** context (`MP_CONTEXT`):
  `reader` and `data_collector[_noptp]` receive the already-open `Device` (for
  the PPK2, a `Ppk2Device` around its `PPK2_API`), so they must inherit the
  parent's serial file descriptor. Python 3.14 made
  `forkserver` the POSIX default, which pickles the device instead and makes the
  first read fail with `OSError 25` (inappropriate ioctl). The PicoScope's
  device holds no handle: the reader opens the unit, loading the SDK, and the
  collector loads numpy, while the parent loads neither (ADR 0013, addendum A1).
- Shutdown: `SIGALRM` stops `reader` (the PPK2's `reader_session()` stops
  measuring as it leaves) -> DUT power off + stop measuring ->
  `q.put(None)` signals `data_collector` to drain and exit (a collector that
  has already ended gets none) -> processes joined -> `process.pid` removed.
- In `--hold` mode the same workers are forked for each acquisition from the
  long-lived hold, and their shutdown skips the DUT power off: the DUT is
  powered off once, when the hold ends.

### The PicoScope's data path

The PicoScope keeps Pico's SDK out of the main process (ADR 0013, addenda A1
and A3): every call that loads it runs in a short-lived child started with
`spawn` (`drivers/spawn_helper.py`), or in a forked worker that loads its own.

1. **Loading.** `load_driver("picoscope")` imports the adapter, which runs
   `picoscope_mso.sdk.check_loadable` in the helper; a missing submodule,
   extra or `libps2000a` comes back as the registry's driver error.
2. **Detection.** `detect()` runs the driver's `discover()` in the helper:
   `ps2000aEnumerateUnits`, then for each unit `ps2000aOpenUnit`,
   `ps2000aGetUnitInfo` (the variant), `ps2000aMaximumValue` and
   `ps2000aCloseUnit`, about 1 s plus 3 s per unit. Each unit returns as a
   `PicoScopeUnit`, plain data. `open()` checks `--pico-range-mv` against the
   model table and touches no hardware; the parent's `power_on`, `start`,
   `stop`, `power_off` and `close` do nothing.
3. **Streaming, in the reader.** `reader_session()` calls
   `picoscope_mso.open_stream(serial, range_mv)`, which loads the SDK in the
   reader: `ps2000aOpenUnit` (about 3.5 s, inside `-t`), CH A on DC coupling
   (`ps2000aSetChannel`), CH B and PORT1 disabled, PORT0 at a threshold of 9000
   (`ps2000aSetDigitalPort`), one 100 000-sample ring per source
   (`ps2000aSetDataBuffer`), then `ps2000aRunStreaming` at 10 000 ns, any other
   interval being an error. `read()` polls `ps2000aGetStreamingLatestValues`
   every 10 ms; its callback copies each new block, 4864 samples about every
   48 ms, out of both rings, and the read returns them as a `Samples`, which
   pickles onto the queue. Leaving the session stops the stream and closes the
   unit (`ps2000aStop`, `ps2000aCloseUnit`), on error too.
4. **Decoding, in the collector.** `decode()` converts CH A to volts with
   `picoscope_mso.convert.adc_to_volts` (numpy, loaded there), multiplies them
   by `1 000 000 / (shunt_ohm * gain)` for microamperes, and extracts D0 and D1
   with `digital_line`. A read holds whole samples, so nothing carries over
   between reads. From there the pipeline is the PPK2's.
5. **Failures.** A driver error in the reader (a failed SDK call, a wrong
   interval, a poll failing mid-run) reaches the parent through a pipe
   (`read_until_stopped`); the parent tears the run down as usual, removes
   `process.pid`, prints the error and exits with status 1.

### Signals and the stop protocol

The lifecycle is driven by a few POSIX signals plus one in-band queue sentinel.
The single source of "who signals whom":

| Signal / message | Sender -> Receiver | Meaning |
|---|---|---|
| `SIGALRM` | internal `signal.alarm(--time)` -> `reader` | the requested duration elapsed; `reader` sets `time_elapsed` and leaves its loop |
| `SIGALRM` | `monitor.py --stop` / the service's `stop` -> `reader` (PID from `process.pid`) | external stop; identical teardown to the timer. One that reaches `reader` before it installs its handler kills it (the default disposition): same teardown |
| `None` (queue) | `monitor.main()` -> `data_collector[_noptp]` | end-of-stream: drain the remaining chunks and exit |
| `SIGINT` / `SIGTERM` / `SIGALRM` | terminal / `--power-off` / the service's `power_off` -> the `--power-only` or `--hold` process | end that mode (a hold first stops its running acquisition), then power the DUT off |
| JSON lines on stdin / stdout | the service <-> the `--hold` process | commands `start` / `stop`; events `ready` / `started` / `ended` / `rejected` |
| `SIGUSR2` | the service -> the `--hold` process | abort the acquisition running in the hold: `SIGTERM` to its workers, `SIGKILL` on the next; the DUT stays powered |

`process.pid` holds the PID that must receive the stop `SIGALRM`: the `reader`
during an acquisition, or the `--power-only` or `--hold` process in those modes;
its second line names which (`acquisition`, `power_only`, `hold`), so `--stop`
signals only an acquisition and `--power-off` only the others (ADR 0020).
That single convention is why the service stops both kinds of session the same
way; an acquisition inside a hold is stopped through the hold's `stop` command
instead. Note that
`SIGALRM` is **overloaded** -- the `--time` timer *and* the external stop both use
it -- so `reader` cannot tell them apart; by design, since both mean "stop now".

Normal PPS-mode teardown, in order: `SIGALRM` stops `reader` -> `unix_time` is
`terminate()`d (SIGTERM) -> DUT power off + `stop_measuring()` -> `reader` joined ->
`q.put(None)` drains `data_collector` -> processes joined -> `process.pid` removed.
In service mode the same `SIGALRM` path is tried first. A `stop` before
`process.pid` exists (the session still starting) has no PID to signal: the
service sends `SIGTERM` to the group at once and, for an acquisition, reports
`terminated` (ADR 0014 A4). The service then waits
for the subprocess to exit **for as long as it keeps delivering measurements**:
the last teardown step is `data_collector` flushing its queue backlog, and that
backlog grows with run duration, so a fixed wall-clock budget cannot bound it
without discarding measured data. It escalates only when nothing has been
delivered for `GRACEFUL_STOP_TIMEOUT_S` (the acquisition is stuck) or when the
`GRACEFUL_STOP_MAX_S` ceiling is reached, and the `stop` reply reports which of
the two happened. The escalation is `SIGTERM` then
`SIGKILL` **on the whole process group**, not just the main PID. `monitor.py` is
spawned with `start_new_session=True`, so it leads its own process group; killing
the group is required because its `multiprocessing` workers (one of which holds
the PPK2) would otherwise be orphaned and keep the device busy after the service
already reports `idle` -- the failure mode that made a full-rate stop leak the
acquisition.

An acquisition ends with its stream, not with its process
([ADR 0018](adr/0018-end-a-run-with-its-stream-and-count-its-rows.md)). Once
its process has exited, or the hold has reported its end, the service still
waits for its ingest connection to close, every row handed to the broker,
before `status` leaves `running` and before a `stop` replies; meanwhile a new
`start` is refused. A stream that delivers nothing more for
`GRACEFUL_STOP_TIMEOUT_S` is closed without its end (`terminated`). The broker
counts the run's rows, which the `stop` reply (`rows`) and `status`
(`last_run`) report: a consumer reads up to that count to know it has every
row, whatever its link.

A power-only session (`power_only` control command, [ADR 0011](adr/0011-power-only-as-a-control-command.md))
is a hold ([ADR 0014](adr/0014-hold-dut-power-across-acquisitions.md)). With no
acquisition inside it, it goes through the same path with one difference: it
has no backlog to flush, so the drain heuristic has nothing to observe and its
stop (`power_off`, the only command that ends it) is bounded by
`POWER_ONLY_STOP_TIMEOUT_S` instead. An acquisition inside it
is stopped by the hold's `stop` command under the same drain policy, which
waits for the hold's `ended` event instead of a process exit; without progress
the service aborts the acquisition (`SIGUSR2`) rather than kill the hold, which
would power the DUT off, and kills the hold's process group only if it does not
answer. One process owns the device at a time, which is what keeps the
`process.pid` guard consistent.

## Key constants and parameters

| Constant | Value | Meaning |
|----------|-------|---------|
| `PPK2_SAMPLE_RATE_HZ` | 100 000 | PPK2 full sampling rate; the rate every device must declare (ADR 0013) |
| sample interval | 10 us | 1 / full rate |
| serialized-time baud | 110 | RS232 rate on D1 (~909 digital samples/bit) |
| `TIMESTAMP_FRAME_BITS` | 35 | 32 data + start + parity + stop |
| `SAMPLE_LOSS_WARNING_RATIO` | 0.98 | warn below this fraction of expected samples/s |
| `SecondLabeller` `resync_after` | 3 | consecutive on-time frames, off by one same offset, that move the labels (ADR 0015) |
| `GRACEFUL_STOP_TIMEOUT_S` | 10 s | service: no measurements delivered for this long while stopping => escalate |
| `GRACEFUL_STOP_MAX_S` | 600 s | service: absolute ceiling on the stop drain |
| `POWER_ONLY_STOP_TIMEOUT_S` | 5 s | service: a power-only session has no backlog; force it after this |
| `HOLD_READY_TIMEOUT_S` | 30 s | service: how long a `start` during a power-only session waits for the hold to report the unit it opened |
| `PICO_DEFAULT_RANGE_MV` | 1000 | PicoScope CH A range, +/- mV, when `--pico-range-mv` is omitted (`limits.py`) |
| `PORT0_THRESHOLD` | 9000 | PicoScope PORT0 logic threshold, about 1.37 V (`picoscope_mso/device.py`) |
| `RING_SAMPLES` | 100 000 | PicoScope ring per source, one second of samples |
| `POLL_INTERVAL_S` | 0.01 s | PicoScope: pause after a poll that brought no samples |

## Dependencies

- Runtime: Python >= 3.12, no core dependency. Each driver's dependencies are an
  extra: `ppk2` = `pyserial`; `picoscope` = `picosdk` 1.1 + `numpy`, plus Pico's
  native `libps2000a`, installed from Pico's packages; `adecwatts` and
  `mcp39f` = `pyserial`. On the Pi target:
  `gpiozero` + `lgpio` (optional extras `cm4` / `cm5` in `pyproject.toml`).
- Dev/test: `pytest`. Environment and lockfile managed with `uv`.

## Performance note

The collector must consume a full 100 000 samples/s whatever the requested output
rate: decimation happens at the end, in `average_second_rows`. Below 1.0x real
time the `reader` -> `data_collector` queue grows without bound, the delivered
stream falls behind wall clock in proportion to run length, and `stop` has to
drain that backlog before it can reply.

Measured on a CM4 for ADR 0010
(`tests/tools/bench_collector_throughput.py`, replaying the golden-master
capture); speed is the data processed per second of run time, in times real
time, so below 1x means a backlog:

| Output rate | Speed | Dominant cost |
|-------------|-------|----------------|
| 1000 S/s | 1.20x | per-sample decode (`get_samples`, 74%) |
| 10000 S/s | 1.08x | decode, then `average_second_rows` |
| 100000 S/s | 0.96x | decode, then formatting 100 000 rows/s (~22%) |

Reduced rates now run above real time. **Full rate is still marginally below**,
where the remaining cost is the output path rather than the decode, so a long
full-rate acquisition still accumulates a backlog (six times slower than before)
- prefer a reduced `--samples` for long sessions. The ADC conversion is still
intentionally un-vectorized (ADR 0003); what changed is that its *inputs* are no
longer re-derived per sample (ADR 0010).

These figures are the PPK2's. The PicoScope's `decode()` converts CH A with
numpy, and extracting D0 and D1 costs about 47 ms per second of samples on the
CM4 (ADR 0013, addendum A4). Its full-rate runs kept up on the bench: a 20 s run
finished writing 0.3 s after the reader stopped, and the service reported a
`data_lag_s` of 0.037 s at full rate (addenda A5, A6).

# ADR 0013 -- Multi-driver monitoring architecture (PPK2, PicoScope MSO)

Status: Accepted (2026-10-12)

Amended by [ADR 0023](0023-driver-neutral-configuration.md) (2026-11-16):
independent configuration/channel capabilities and neutral settings, CLI and
per-driver service configuration; the measurement pipelines are unchanged.

Amended by [ADR 0026](0026-spread-each-pps-period-over-its-second.md)
(2026-12-12): each PPS period's samples are spread over its second; A8's
full-rate rule (at most 100 000 rows, a longer second averaged) is superseded.

Reviewed and accepted by the maintainer. The work proceeds in the narrowly
scoped sessions of section 6, on the `feat/multi-driver` branch. Findings that
change a decision here (the S9 fork-safety spike, the verified model table) are
recorded as addenda to this record.

## 1. Context

### Why a second device

The PPK2 has two limits that matter for some devices under test: it cannot
measure above about 1 A, and its automatic range switching cannot be controlled.
A colleague (Yann Florance) built an alternative sensor around a **PicoScope
2205 MSO**, a shunt resistor and an analog subtractor (the subtractor avoids a
short between the GPIO ground and the scope probe's negative terminal). It runs
on a Raspberry Pi CM4. The lab also intends to use the newer **PicoScope 2206B
MSO**. The lab's 2205 unit is the original **PS2205 MSO**, not the later 2205A
MSO.

### How the PPK2 integration works today

`monitor.py` detects one PPK2, opens it, reads its calibration (aborting rather
than measuring uncalibrated), applies mode and source voltage, powers the DUT,
then starts three workers from an explicit `fork` context:

- `unix_time` serializes `int(time.time())` every whole second as RS232
  (32 data bits, even parity, 1 stop bit, 110 baud) on GPIO17, wired to D1;
- `reader` pushes raw 1024-byte serial reads (`get_data`) onto a queue;
- `data_collector` decodes each chunk (`get_samples`, `digital_channels`),
  locates the PPS edge on D0 (`PpsDetector`), decodes the Unix time on D1
  (`UnixTimeDecoder`), averages each second into `--samples` rows
  (`average_second_rows`) and writes `epoch.offset_us ; current_mA`.

The PPS comes from the CM4 PHC, which PTP disciplines (ADR 0001). The first
decode is validated against the local clock (ADR 0005), later ones follow the
increment-only rule (ADR 0009), and framing derives from the protocol (ADR 0012).

PPK2 specifics currently live outside the driver in several places:

- `monitor.py`: detection, open, calibration, `stty`, power, mode and voltage,
  plus top-level `from ppk2 import` and `from serial import`;
- `reader/reader.py`: `ser.in_waiting`, `get_data`;
- `data_collector/data_collector.py`: `get_samples`, `digital_channels`,
  `PPK2_SAMPLE_RATE_HZ`, `SAMPLE_INTERVAL_US`;
- `limits.py`: PPK2 voltage bounds;
- `service/protocol.py`.

`get_samples` is **stateful** (it carries an incomplete sample across reads in
`self.remainder`), so decoding has to run in a single process that keeps that
state.

### The `picoscope` reference branch

The branch (33e2813) is reference material only; it is neither merged nor
modified. It forks from `legacy/v1`, not from this refactored `main`. It deletes
the PPK2 application and replaces it with `monitorPicoscope.py` and the packages
`core/`, `config/`, `processing/`, `network/` (Fluent Bit / InfluxDB), plus a C
sender built on pigpio in `timestamp/`.

What it does:

- `picosdk.ps2000a` streaming. CH A carries the current (via the sensor) and
  CH B the DUT voltage, both on the +/-5 V range by default. The digital PORT0
  logic threshold is set to 9000 counts (about 1.37 V).
- Three digital lines carry time: D0 is an 8 kHz PWM clock (GPIO22), D1 carries
  seconds (GPIO10) and D2 nanoseconds (GPIO17). A frame starts when D1 and D2
  are both high. Each bit lasts 20 clock periods and is sampled mid-bit, least
  significant bit first.
- The sender reads `clock_gettime` **before** `printf`, `strftime` and the GPIO
  setup, so the delay between that instant and the start edge is never measured
  and varies with user-space scheduling.
- Samples between two decoded frames are stamped with
  `linspace(ts1, ts2, N)`. That spreads them linearly and also stamps the
  block's last sample with `ts2`, which is the next block's first timestamp
  (an endpoint off-by-one).

Defects observed in the branch:

- The process that sends data is commented out, so no data is ever emitted.
- The shunt value is hard-coded to 1 ohm in `record()`.
- The code relies on module-level mutable state.
- The French report's specification table (16-bit, 1 GS/s, USB 3.0) does not
  describe a 2205 MSO.

Worth reusing:

- The ps2000a call sequence: `OpenUnit`, `SetChannel`, `SetDigitalPort`,
  `SetDataBuffers`, `RunStreaming`, `GetStreamingLatestValues` with a
  `StreamingReadyType` callback, `MaximumValue`, `Stop`, `CloseUnit`.
- The input-range table and the ADC-to-millivolt conversion.
- The copy from the driver's buffers into application buffers, wrap included.
- The evidence that the stack runs on a CM4.
- One process owns the SDK: the branch opens the scope in a child process and
  never calls the SDK from the parent.

### The two PicoScope models

Pico's "A API" (`ps2000a`) driver covers the PS2205 MSO, PS2205A MSO and
PS2206B MSO, so one software path serves both target models. Both have two
analog channels and sixteen digital channels in two ports (PORT0 = D0..D7,
PORT1 = D8..D15), an 8-bit ADC whose values are scaled to the range reported by
`MaximumValue`, and a USB 2.0 connection. Bandwidth differs (25 MHz for the
2205 MSO, 50 MHz for the 2206B MSO); that does not matter at 100 kS/s.

Not yet verified, and therefore filled in from the bench: the exact input
ranges per model, the `PICO_VARIANT_INFO` strings, the streaming limits, and
analog-offset support. *S9: the 2206B MSO's are in addendum A2; streaming
limits wait for S10.* *S10: 100 kS/s needs none (addendum A3).*

### Why drivers must be optional

The PicoScope needs a proprietary native library (`libps2000a`), the `picosdk`
Python wrappers, libusb access and numpy. Whether Pico's native driver runs on
the arm64 CM4 image is not confirmed (forum reports describe armhf-only
installs). A PPK2-only deployment must need none of this, and a PicoScope-only
deployment must need neither pyserial nor the GPL-2.0 PPK2 submodule.

## 2. Decision

### 2.1 Device-agnostic boundary

A new package `drivers/` in `monitoring` defines the boundary between the
application and the hardware.

`drivers/base.py`:

- `DeviceInfo(driver, model, serial, location)`: what detection returns.
- `DriverCapabilities(sample_rate_hz, modes, source_voltage_mv, dut_power_control)`:
  what a driver can do, used to validate options before any hardware is touched.
- `Driver` protocol: `name`, `capabilities`, `detect() -> list[DeviceInfo]`,
  `open(info, settings) -> Device`.
- `Device` protocol, split by the process that calls each method:
  - parent: `power_on()`, `power_off()`, `start()`, `stop()`, `close()`;
  - reader process: `reader_session()` (a context manager that brackets the
    acquisition) and `read()`, which returns one picklable chunk;
  - collector process: `decode(chunk)`, which returns
    `(current_uA: list[float], d0: list[int], d1: list[int])` and may keep state
    between calls.

`drivers/errors.py` defines `MonitoringDriverError`. Each instance names the
driver, the model when known, and carries a stable `code` token:

| Class | `code` | Raised when |
|---|---|---|
| `DriverNotRegisteredError` | `driver_not_registered` | the name is not in the registry |
| `DriverNotInstalledError` | `driver_not_installed` | the driver package (its submodule) is absent |
| `DriverDependencyError` | `driver_dependency_missing` | a Python dependency or the native SDK is missing |
| `DeviceNotFoundError` | `device_not_found` | no compatible unit is connected |
| `MultipleDevicesError` | `multiple_devices` | several units and no `--device` |
| `UnsupportedModelError` | `unsupported_model` | the unit identifies as a model the driver does not support |
| `DeviceInitError` | `device_init_failed` | open, calibration or configuration fails |
| `DriverConfigurationError` | `invalid_configuration` | an option is invalid for the selected driver or model |

The pipeline stays **device-agnostic**: `unix_time`, the decoders,
`average_second_rows`, the no-PPS timeline, the sinks and the service know
nothing about the hardware. Timestamping belongs to the pipeline, not to a
driver.

**Contract for this first version.** Every driver delivers exactly
**100 000 samples per second**, current in **microamperes** as floats, D0
carrying the PPS and D1 the serialized Unix time. The collector refuses a device
that declares another rate. Making the rate a per-driver parameter is later work
(it changes the decoders' `bit_size` and therefore needs the bench).
*Since the tech-debt audit of S1-S14 (2026-10-13), `monitor.py` also refuses
such a driver, from its capabilities, before detection: refused by the forked
collector alone, it left the reader queuing and the run ending with status 0.*
*Amended by ADR 0021 (2026-10-27): this contract is the samples pipeline's; a
records driver (the Adecwatts MV2) delivers timestamped, formatted lines.*

### 2.2 Registration and discovery

`drivers/registry.py` holds an explicit, static map from driver name to adapter
module, plus the default:

```python
DRIVERS = {
    "ppk2": "drivers.ppk2_adapter",
    "picoscope": "drivers.picoscope_adapter",
}
DEFAULT_DRIVER = "ppk2"
```

Adapters are imported lazily with `importlib`, only when selected or listed.
Import failures are classified:

- the driver package itself is missing (its submodule is not checked out):
  `driver_not_installed`, with a `git submodule update --init <path>` hint;
- a third-party module is missing: `driver_dependency_missing`, with a
  `uv sync --extra <name>` hint;
- `picosdk` raises `CannotFindPicoSDKError` (the native `libps2000a` library is
  not found) or `CannotOpenPicoSDKError` (it is found but cannot be loaded:
  built for another architecture, or a library it needs is missing):
  `driver_dependency_missing`, naming the library. *`CannotOpenPicoSDKError`
  was added in S8 (maintainer decision, 2026-10-12): an install step fixes it
  too, and left unclassified it would end `--list-drivers` with a traceback.*

Adding a driver means writing one adapter module and adding one registry line;
the orchestration does not change.
*Corrected after S14 (2026-10-13): a few restatements of the registry need the
driver too; see section 3, "Adding a future driver".*

### 2.3 Runtime selection

New command-line options:

- `--driver {ppk2,picoscope}`, defaulting to `ppk2`, so every existing
  invocation keeps its meaning;
- `--device SERIAL` to choose among several connected units;
- `--list-drivers` to print each registered driver and whether it is usable;
- `--check` to validate driver, dependencies, hardware, model and
  initialization, then exit without acquiring.

PicoScope options:

- `--pico-range-mv`, default 1000; the value must exist in the model's range
  table. *S12: the default was 5000 (maintainer, 2026-10-13; addendum A5).*
- `--pico-shunt-ohm` and `--pico-gain`, **required with no default**. A wrong
  transfer function would silently scale every sample, and the project already
  prefers aborting to measuring uncalibrated.

Validation against capabilities:

- `-m source_meter`, `-v` and `-P/--power-only` are rejected for a driver
  without those capabilities (the PicoScope does not power the DUT);
- `--pico-*` options are rejected unless `--driver picoscope` is given.

Errors are printed as `error[<code>]: <driver>[/<model>]: <message>` and the
process exits with status 1, as today.

The service gains a `driver` field in `start` and `power_only` later
(section 6, S13). An absent field means `ppk2`, so existing consumers are
unaffected.
*S13: `device` and the `--pico-*` options travel as params too, and the service
applies the checks above before spawning `monitor.py` (addendum A6).*

### 2.4 Repositories and submodule

- A new forge project, `icube-inetlab/picoscope-api-python`, default branch
  `main`, license BSD-3-Clause (decided; see section 8, question E).
- It contains a flat package `picoscope_mso/`. The name avoids `picoscope`,
  which is the import name of the unrelated `pico-python` package on PyPI:
  - `sdk.py`: lazy seam that loads `picosdk.ps2000a`;
  - `models.py`: the model table (2.7);
  - `device.py`: enumerate, identify, open by serial, configure, stream, stop,
    close;
  - `convert.py`: ADC to volts, vectorized; frozen by its own golden master once
    validated, as ADR 0003 does for the PPK2;
  - `errors.py`;
  - `tests/` with a fake SDK, runnable without `picosdk` installed;
  - `README.md`, `LICENSE`.
- `monitoring` mounts it as the submodule `picoscope_mso/` through the relative
  URL `../picoscope-api-python.git`, exactly as ADR 0002 does for `ppk2/`.
- The adapters (`drivers/ppk2_adapter.py`, `drivers/picoscope_adapter.py`) stay
  in `monitoring`: they implement the application's interface, and a driver
  repository must not import the application.
- Push order extends to both drivers: push the driver repository first, then
  `monitoring`, which pins its commit.

### 2.5 Data model and channel mapping

| Public signal | PPK2 | PS2205 MSO / PS2206B MSO |
|---|---|---|
| analog: current (uA) | calibrated ADC (frozen core) | CH A volts / (shunt_ohm * gain), DC coupling, range from the model table |
| D0: PPS | bit 0 of the digital word | PORT0 bit 0 |
| D1: Unix time, RS232 110 baud | bit 1 of the digital word | PORT0 bit 1 |
| unused | D2..D7 | CH B disabled; PORT0 D2..D7 ignored; PORT1 disabled |

The PORT0 logic threshold keeps the branch's validated 9000 counts (about
1.37 V), suitable for the CM4's 3.3 V signals.

The output line format is unchanged for both drivers:
`epoch.offset_us ; current_mA`.

**The branch's third digital line is not used at all.** Its D0 clock existed to
clock a software-timed, parallel seconds/nanoseconds transfer. Under the scheme
adopted here, the PPS edge marks the second boundary inside the sample stream
and the RS232 frame is asynchronous, timed by the known sample rate (ADR 0012),
so no clock line is needed. The existing `unix_time` sender is reused unchanged,
and both devices can be wired to the same PPS and GPIO17 lines.

### 2.6 Timestamps

- **Source.** The PPS edge from the PTP-disciplined CM4 PHC gives the sample
  index of each second boundary. The D1 frame labels that second with
  `int(time.time())`, under the ADR 0005 anchor gate and the ADR 0009
  increment-only rule. This is the PPK2 mechanism, unchanged.
- **Resolution.** One sample, i.e. 10 us, for both drivers. Offsets within the
  second come from `average_second_rows`, as today.
- **Analog/digital alignment.** On the PPK2 it holds by construction (analog
  value and digital bits share one 32-bit word). On the PicoScope MSO it is an
  **assumption**: analog and digital samples are taken on one timebase, so the
  PPS index applies directly to CH A. It is verified on the bench (S11) by
  feeding one edge to an analog channel and to D0.
- **Differences from the PPK2.** The PicoScope's sample clock is crystal
  controlled, so a PPS period should hold very close to 100 000 samples; the
  PPK2 measures about 99.8 % of nominal. In `--no-pps-ptp` mode both drivers
  anchor a continuous timeline on the first read's system time.
  *Corrected in S14 (2026-10-13): the PPK2 holds about 100 000 samples per PPS
  period too. Its V1 runs of 2026-10-12 on `custom-22` and `custom-23` (ten
  PPS/PTP runs, from base 35921d9 to S6) logged 190 whole periods of 99 996 to
  100 004 samples, mean 100 000.268, the first, partial period of each run and
  one PTP transient excluded.*
- **PS2205 MSO vs PS2206B MSO.** Same API and same 10 us interval, so no
  difference is expected; this is verified on each model.
- **Limitations.** 8-bit ADC resolution. One 110-baud frame per second, so
  resynchronization takes up to one second. The collector runs at about real
  time at full rate (see `docs/architecture.md`).
- **Extension points.** `sample_rate_hz` (higher rates, with `bit_size` derived
  from it); a pipeline-level seam for an alternative timestamp scheme on hosts
  without a PPS output, where a variant of the branch's scheme could return.

### 2.7 Supporting both PicoScope models

- One driver and one code path over the ps2000a API.
- `models.py` maps the `PICO_VARIANT_INFO` string to a `ModelSpec`: name, analog
  channels, digital ports, input ranges, streaming limits, analog-offset
  support. *S9: no streaming limit until a unit measures one (addendum A2).*
  *S10: 100 kS/s streams with no limit to record (addendum A3).*
- An unknown variant, or a ps2000a unit without digital ports, raises
  `UnsupportedModelError` naming the detected variant and serial.
- Model-specific code is added only where the bench shows a difference, and it
  stays inside the driver.
- The user never selects a model: the unit identifies itself, and `--device`
  chooses among several units.

## 3. Driver lifecycle and operational behavior

### Installation and enabling

- `install.sh` gains `DRIVERS` (comma-separated, default `ppk2`, so today's
  install is unchanged). It initializes only the selected submodules and runs
  `uv sync --extra cm4|cm5 --extra <driver>...`.
- `pyproject.toml` extras:
  - `ppk2 = [pyserial]` (moved out of the core dependencies);
  - `picoscope = [picosdk (pinned source), numpy]`.
- The PicoScope also needs Pico's native `libps2000a`, installed separately from
  Pico's packages and never redistributed by this project.
- A driver is **installed** when its submodule is present and its extra (and,
  for the PicoScope, the native library) is available. Installation decides
  only which drivers *can* be loaded; selection happens at runtime.

### Selecting a driver and a model

- `--driver` selects the driver (`ppk2` when omitted).
- `--device SERIAL` selects a unit when several are connected.
- The model is identified automatically and appears in logs, `--check` output and
  errors.

### Process model

- **PPK2: unchanged.** Opened in the parent, inherited by the workers through
  `fork`, decoded in the collector.
- **PicoScope: the parent never calls the native SDK.**
  - Detection and identification run in a short-lived helper process started
    with the `spawn` method; it returns plain data (`DeviceInfo`, the
    `MaximumValue`).
  - The streaming session (open by serial, configure, `RunStreaming`, read,
    `Stop`, `CloseUnit`) lives only inside `reader_session()`, in the reader
    process.
  - The reason: libusb and SDK threads do not survive `fork`. This is an
    assumption, which the branch's design also follows. S9 starts with a
    hardware spike: if the SDK proves fork-safe, the helper is dropped.
    *S9: the helper stays, and the parent never even loads the SDK; see
    addendum A1.* *S10: streaming works in the forked reader, and the threads
    A1 attributed to libps2000a are numpy's (addendum A3).*
  - `--stop` and SIGALRM keep their meaning: the reader leaves its loop and
    `reader_session()` stops and closes the unit.

### Error reporting

The table in 2.1 maps each failure to its class and code. For the PicoScope:

- `UnsupportedModelError` includes the detected variant;
- `DeviceInitError` includes the SDK status name (`PICO_...`);
- `DriverConfigurationError` names the model when a range is not valid for it.

*S12 (maintainer, 2026-10-13):* a poll that fails mid-run, from an unplugged
unit for instance, is `device_init_failed` too, with its status. These
failures happen in the reader, which sends the error to the parent; the parent
tears the run down and reports it (addendum A5).

### Multiple drivers, multiple devices

- Only the selected driver is loaded and probed; installed but unselected
  drivers are never touched.
- More than one unit of the selected driver without `--device` raises
  `MultipleDevicesError` listing serial and model. That is today's PPK2
  behaviour ("too many connected"), plus a way to choose.

### Adding a future driver

Write an adapter implementing `Driver` and `Device` that delivers the v1 data
contract, add one registry line and one extra, and optionally add a submodule
for the device code. Nothing in `monitor.py`, the reader, the collector or the
service changes.
*Corrected after S14 (2026-10-13, tech-debt audit): the code needs more. Every
driver also takes an entry in `service/protocol.py`'s `CAPABILITIES`, the
service's copy of the capabilities (A6; `tests/test_protocol.py` requires one
per registered driver), in `install.sh`'s `DRIVER_SUBMODULE`, with its
submodule in `.gitmodules` (`tests/test_install_sh.py` and
`tests/test_driver_registry.py` hold both to the registry), and in
`service/client_example.py`'s `--driver` choices, and (A13) in
`install-docker.sh`'s `DRIVER_SUBMODULE`, which `tests/test_install_docker_sh.py`
holds to the registry. A driver with options of its own, as the PicoScope's
`--pico-*` (2.3), also takes `DeviceSettings` fields
(`drivers/base.py`), their checks in `monitor.py` and their mapping in
`service/protocol.py` (A6). The reader and the collector do not change.*
*Amended by ADR 0021 (2026-10-27): a records driver also sets
`DriverEntry.pipeline = "records"`, implements `RecordDriver` and
`RecordDevice`, and declares its `-s` bounds in `samples_range`; its collector
is `data_collector_records`.*

## 4. Alternatives considered

1. **PicoScope logic directly in the application** (branches in `monitor.py`, or
   a second entry point like `monitorPicoscope.py`). Rejected: it duplicates the
   lifecycle and the pipeline and recreates the divergence the reference branch
   shows.
2. **PicoScope code in the `monitoring` tree instead of a submodule.** Rejected:
   it mixes bindings to a proprietary SDK into the core and gives the driver
   neither its own history nor its own tests. ADR 0002 is the precedent for a
   driver submodule.
3. **All drivers installed together.** Rejected: it forces a proprietary native
   SDK (unverified on arm64), libusb and numpy on every PPK2 user.
4. **Automatic hardware selection** (probe every driver, use what is connected).
   Rejected: ambiguous when several devices are present, the same command line
   could pick different hardware, and a PicoScope probe takes seconds. The
   `ppk2` default exists only for backward compatibility.
5. **Separate PS2205 MSO and PS2206B MSO drivers.** Rejected: one API covers
   both; a model table holds the differences.
6. **Exposing three digital channels.** Rejected: under the PPS + RS232 scheme
   the clock line has no role.
7. **The branch's three-line timestamp scheme with block interpolation.**
   Rejected: the timestamp is read in user space before the frame and the delay
   is never measured, and it needs a C/pigpio sender plus a new decoder. The
   PPS + RS232 path is already validated on the bench and gives sample-level
   edge accuracy.
8. **Python entry-point plugins for discovery.** Rejected for now: the project
   is not packaged (no `[build-system]`, flat layout, submodules imported by
   path). Revisit if drivers ever ship as separate distributions.
9. **The parent process owns the PicoScope SDK, as it does the PPK2.**
   Rejected: SDK and libusb state is not expected to survive `fork` (to be
   confirmed in S9). The reference branch avoids it too.

## 5. Consequences and risks

### For existing PPK2 users

- CLI, output (pinned by the golden master) and service contract are unchanged
  when `--driver` is omitted.
- A plain `uv sync` without extras no longer installs pyserial. `install.sh`,
  CI and the Dockerfile pass `--extra ppk2`.
- `tests/test_monitor.py` patches move from `monitor.*` to
  `drivers.ppk2_adapter.*`.

### PicoScope SDK and platform

- The native SDK is proprietary and needs libusb and udev permissions.
- arm64 support on the CM4 is unverified.
- Startup costs one extra open of the unit (detection, then the reader's open),
  about one to two seconds.
- A reader killed with SIGKILL leaves the unit unclosed; recovery on the next run
  is checked on the bench.

### Measurement

The PicoScope's ADC is 8-bit, so choose the smallest range that does not clip.
The streaming callback's `overflow` flag raises an over-range warning.

### Testing

- Hardware tests stay out of CI.
- A new opt-in tier, `--run-picoscope` (marker `picoscope`), joins the existing
  tiers (ADR 0004).
- The PS2206B MSO is validated when a unit is available.

### Forge and packaging

- The new project must allowlist the `monitoring` CI job token, as
  `ppk2-api-python` does.
- Its visibility must allow `install.sh`'s HTTPS clone.

### Licensing

- The colleague's original work is credited (`ACKNOWLEDGEMENTS.md`).
- `THIRD_PARTY_NOTICES.md` gains the `picosdk` wrappers and the Pico SDK end-user
  license.

### Deferred, each to its own session

- CH B voltage and power computation;
- rates above 100 kS/s;
- PicoScope support in the Docker image; *done (addenda A13 and A14)*;
- a timestamp scheme for hosts without PPS;
- a Fluent Bit / InfluxDB sink;
- merging `feat/multi-driver` into `main`, which is the maintainer's decision.

## 6. Incremental implementation plan

Branches:

- `monitoring`: `feat/multi-driver`, created from `main` 35921d9.
- Driver: `picoscope-api-python` `main`, a new repository with no protected
  history.

Each session implements one functionality, uses Conventional Commits separated
by concern, updates the documentation for its own scope, and keeps the default
tier green before every commit.

### S1 -- Driver interface and error taxonomy

- Repository: `monitoring`.
- Changes: `drivers/base.py`, `drivers/errors.py`; no caller changes.
- Acceptance:
  - importable without any driver installed;
  - every error carries driver, model and code.
- Tests: `tests/test_driver_errors.py`.
- Hardware: none.
- Depends on: this ADR.

### S2 -- Registry, lazy loading, import classification

- Repository: `monitoring`.
- Changes: `drivers/registry.py`.
- Acceptance: unknown, not-installed, dependency-missing and native-SDK-missing
  are distinguished.
- Tests: fake adapter modules through a monkeypatched registry and `sys.modules`.
- Hardware: none.
- Depends on: S1.

### S3 -- PPK2 adapter: detection, open, calibration, power

- Repository: `monitoring`.
- Changes:
  - move `detect_ppk2`, `read_calibration`, `open_ppk2`,
    `configure_serial_line`, `_close_quiet` and `configure_device` verbatim from
    `monitor.py` into `drivers/ppk2_adapter.py`;
  - `monitor.py` goes through `Driver`/`Device`, with no top-level `ppk2` or
    `serial` import.
- Acceptance:
  - same logs, retries and exit status;
  - `ppk2/ppk2.py` untouched.
- Tests:
  - retarget `tests/test_monitor.py`;
  - adapter tests with the existing fakes.
- Hardware: V1 (section 7).
- Depends on: S2.

### S4 -- Reader and collector through `Device`

- Repository: `monitoring`.
- Changes:
  - `reader.py` uses `reader_session()` and `read()`;
  - `data_collector*` use `decode()` and check the declared rate.
- Acceptance: **golden master byte-identical**. The expected files are
  unchanged; only the harness wraps `PPK2_API` in the adapter.
- Tests:
  - collector tests with a fake `Device`;
  - the `tests/test_pps_collector.py` harness.
- Hardware: V1.
- Depends on: S3.

### S5 -- Runtime selection and validation

- Repository: `monitoring`.
- Changes:
  - `--driver`, `--device`, `--list-drivers`, `--check`;
  - capability validation and `Config.driver` / `Config.device`;
  - PPK2 `--device` filtering.
- Acceptance:
  - omitted `--driver` means `ppk2`;
  - every error class is reported with its code.
- Tests: an argv matrix against a fake registry and fake detection.
- Hardware: V1 `--check`; unplugged PPK2 gives `device_not_found`.
- Depends on: S4.

### S6 -- Per-driver packaging and installation

- Repository: `monitoring`.
- Changes:
  - the `ppk2` extra;
  - `install.sh DRIVERS`;
  - `--extra ppk2` in `install-docker.sh`, the Dockerfile and CI.
- Acceptance:
  - the default install equals today's;
  - CI is green.
- Tests: `tests/test_install_sh.py`; the `--run-install` tier.
- Hardware: a fresh `install.sh` on the bench.
- Depends on: S5.

### S7 -- Create the driver repository

- Repository: `picoscope-api-python`.
- Changes:
  - `picoscope_mso/` skeleton (`sdk.py`, `models.py`, `errors.py`);
  - fake SDK and the `--run-picoscope` tier;
  - `README.md` and `LICENSE`.
  - The project is created on the forge by pushing to it; if the forge refuses,
    the maintainer creates the empty project.
- Acceptance: the suite passes without `picosdk` installed.
- Tests: unit tests against the fake SDK.
- Hardware: none.
- Depends on: this ADR.

### S8 -- Submodule, adapter stub, extra

- Repository: `monitoring`.
- Changes:
  - `git submodule add ../picoscope-api-python.git picoscope_mso`;
  - `testpaths`, the `picoscope` extra and the registry entry;
  - `THIRD_PARTY_NOTICES.md` and `ACKNOWLEDGEMENTS.md`.
  - The maintainer allowlists the CI job token on the new project.
- Acceptance: `--list-drivers` is correct in three states (no submodule, no
  extra, both present).
- Tests: registry state tests; CI collects the driver suite.
- Hardware: none.
- Depends on: S6, S7.

### S9 -- Discovery and model identification

- Repositories: both.
- Changes:
  - the fork-safety spike;
  - `enumerate_units` and `identify` (variant, serial, `MaximumValue`);
  - the model table;
  - adapter `detect` and `open` through the spawn helper, plus `--check`.
- Acceptance:
  - the PS2205 MSO is identified and its variant string recorded;
  - an unknown variant gives `unsupported_model`.
  - *Met on the PS2206B MSO, the unit on the bench (addendum A2).*
- Tests: fake SDK with 0, 1 and 2 units, an unknown variant, a non-MSO unit and
  an open failure.
- Hardware: V2 discovery.
- Depends on: S8.

### S10 -- Analog acquisition on CH A

- Repository: driver, plus a pin bump in `monitoring`.
- Changes:
  - channel configuration;
  - an actual sample interval of exactly 10 us, otherwise `DeviceInitError`;
  - the streaming callback and ring copy, adapted from the branch;
  - the over-range warning;
  - `convert.py`;
  - a fixture-capture tool.
- Acceptance:
  - a DC reference reads within tolerance;
  - no gaps in the sample stream.
  - *Met on the PS2206B MSO but for the DC reference, deferred while CH A
    carries a sine generator (addendum A3).*
- Tests: fake SDK covering chunking, wrap-around, overflow and an interval
  mismatch.
- Hardware: V2 analog.
- Depends on: S9.

### S11 -- Digital PORT0 acquisition and D0/D1 mapping

- Repository: driver, plus a pin bump.
- Changes: PORT0 only, the logic threshold, bit extraction.
- Acceptance:
  - static levels and edge counts are correct;
  - analog and digital samples align within one sample.
  - *Met on the PS2206B MSO: the unit takes the configuration and streams
    PORT0 beside CH A (addendum A4); D0 and D1 read their levels and edges,
    and each PPS edge falls on the same sample on CH B and D0 (addendum
    A7).*
- Tests: fake port words.
- Hardware: V2 digital and alignment.
- Depends on: S10.

### S12 -- Adapter decode and full pipeline

- Repository: `monitoring`.
- Changes:
  - `PicoScopeDevice.reader_session`, `read` and `decode`;
  - the transfer function and the `--pico-*` options.
- Acceptance: PPS/PTP and `--no-pps-ptp` acquisitions meet the V2 timestamp
  criteria.
  - *Partly met on the PS2206B MSO: `--no-pps-ptp` acquisitions through the
    whole pipeline and the next run after a SIGKILL pass (addendum A5), and
    so do PPS/PTP acquisitions at full and reduced rate (addendum A8); the
    unplug checks wait for someone at the bench.*
- Tests: a synthetic PicoScope stream driven through the real decoders.
- Hardware: V2 timestamps and failures; V3.
- Depends on: S11.

### S13 -- Service `driver` field

- Repository: `monitoring`.
- Changes:
  - `service/protocol.py` and `docs/service-protocol.md`;
  - capability checks (`power_only` with `picoscope` gives `invalid_params`).
- Acceptance: existing clients are unaffected.
  - *Met: an absent `driver` gives the argv it always gave, and bare-metal
    service runs with the PS2206B MSO pass, with `pps_ptp` false (addendum
    A6) and true (addendum A9).*
- Tests: `tests/test_protocol.py`, `tests/test_service.py`.
- Hardware: a bare-metal service run with the PicoScope.
- Depends on: S12.

### S14 -- Documentation and manual test procedures

- Repositories: both.
- Changes:
  - `README.md`: submodule init and update, per-driver and multi-driver
    install, SDK dependencies, supported models, selection, failures, channel
    mapping, timestamp behaviour and limitations;
  - `docs/architecture.md`, `docs/hardware-validation.md`, `tests/README.md`;
  - addenda to this ADR (spike result, verified model table).
- Acceptance: documentation review.
- Tests and hardware: none.
- Depends on: S13.

### S15 -- PS2206B MSO

*S9: this session now covers the PS2205 MSO, the PS2206B MSO having come first
(addendum A2).*

- Repositories: both.
- Changes: complete the model table; model-specific fixes stay inside the
  driver.
- Acceptance:
  - V2 passes on the PS2206B MSO;
  - with both units connected, `multiple_devices` is raised and `--device`
    selects one.
- Tests: model-table tests.
- Hardware: V2 on the PS2206B MSO.
- Depends on: S12 and a unit being available.

## 7. Hardware validation strategy

These procedures become `docs/hardware-validation.md` in S14. They complement
the automated tests and do not replace them. *S14: that document now holds
them, with their commands, the outcomes of the addenda below, what is still
pending and the bench's pitfalls; this section keeps them as accepted.*

### V1 -- PPK2 regression

Run after S3, S4, S5, S6 and S12, on the PPK2 bench nodes `custom-22` and
`custom-23` (Raspberry Pi 4; they replace `rpi4B-1`/`rpi4B-2`, retired on
2026-10-12). Their DUTs are externally powered: ampere-meter only, never source
mode. On both, the `monitoring-service` container owns PTP; a run that stops it
restores the node to the state it was found in.

- Default tier on arm64, and the ampere-safe `--run-ppk2` tier.
- PPS/PTP acquisition, `-s 100` for 20 s:
  - N-1 contiguous whole seconds;
  - exactly 100 rows per second;
  - strictly increasing, unique timestamps on the 10 000 us grid;
  - epoch near now;
  - faults only at startup.
- `--no-pps-ptp -s 1000` gives 1 ms spacing.
- `--power-only`, then `--stop`.
- The golden master.
- Known pitfall: after the host PTP units are (re)started, PTP needs time to
  settle, which once looked like a regression.

*After S12: passes on `custom-22` (addendum A10); on `custom-23` it waits for
its NE555, lent to `wifi-sut-1` (A7), and the unplugged PPK2 (S5) for someone
at the bench.*

### V2 -- PicoScope

The PS2205 MSO now; the PS2206B MSO in S15. *S9: the reverse (addendum A2).*

Wiring: PHC PPS to D0, GPIO17 to D1, a common ground, and the sensor output to
CH A.

Discovery:

- `--driver picoscope --check` prints model and serial.
- Unplugged: `device_not_found`.
- Two units connected: `multiple_devices`, and `--device` selects one.

Missing pieces:

- No `picoscope` extra: `driver_dependency_missing`.
- No native library (dev PC): the native-SDK message.
- Submodule deinitialized in a scratch clone: `driver_not_installed`.

Initialization:

- The actual sample interval is exactly 10 us.
- `MaximumValue` is logged.
- A range invalid for the model gives `invalid_configuration`.

Analog:

- A known DC level on CH A reads within the stated tolerance on three ranges.
  *S10: the tolerance is the data sheet's DC accuracy, +/-(3 % of full scale
  + 200 uV), plus the reference's own uncertainty; the check waits for a DC
  reference (addendum A3).*
- Clipping raises the over-range warning.

Digital:

- Static D0/D1 levels read correctly.
- A Pi PWM square wave on D0 gives the expected edge count.
- One edge fed to CH B (enabled for the test only) and to D0 lines up within
  one sample. *S11: the edge is the PHC PPS, wired to both (addendum A4).*

*S11: all three pass on the PS2206B MSO, the edge counts on the PPS (D0) and
on GPIO17 pulses (D1) (addendum A7).*

Timestamps, over a 60 s PPS/PTP run:

- Every PPS period is 100 000 +/- 10 samples; the actual figure is logged.
- Seconds are contiguous, with exactly `-s` rows per second. *At a reduced
  rate; at full rate a second holds one row per sample, at most 100 000
  (maintainer, 2026-10-13; addendum A8).*
- The first timestamp passes the ADR 0005 gate, and there are no
  inconsistencies.

*S12: pass on the PS2206B MSO at full rate and at `-s 100` (addendum A8), and
through the service at `-s 1000` (addendum A9).*

Failures:

- Unplugging mid-run tears down cleanly and removes the PID file.
- After the reader is killed with SIGKILL, the next run opens the unit.
  *S12: passes on the PS2206B MSO; unplugging waits for someone at the bench
  (addendum A5).*

### V3 -- Runtime selection

One host, both drivers installed, both devices on the same PPS and D1 lines:

- `--list-drivers` shows both.
- Sequential `--driver ppk2` and `--driver picoscope` runs each meet their
  criteria.
- Omitting `--driver` uses the PPK2.

## 8. Open questions

Each question blocks only the sessions listed.

- **A (S12).** What is the sensor's transfer function: shunt resistance,
  subtractor gain, expected current range? Does CH A see the subtractor output
  directly?
  *Partly answered (2026-10-12):* the sensor normally uses a 0.025 ohm shunt
  and an op-amp subtractor with a gain of 12. `--pico-shunt-ohm` and
  `--pico-gain` stay required (2.3). Still open: the expected current range.
  For now, CH A on `wifi-sut-1` is wired directly to a sine-wave generator
  (a temporary test setup); the sensor is reconnected later.
  *S12 (maintainer, 2026-10-13):* `--pico-range-mv` defaults to 1000, i.e.
  +/-3.3 A with the nominal sensor (addendum A5); the expected current range
  itself is still open.
  *Answered for the range (maintainer, 2026-10-14):* CH A sees the
  subtractor's output; the DUT, a PCIe WiFi adapter, is expected to peak at
  0.6 to 3 A, so `--pico-range-mv` 1000 stays. CH A is on the sensor, a
  breadboard prototype, since 2026-10-14. Still open: a validated current
  reading, the sensor being under debugging (addendum A17).
- **B (S7-S9).** How were `libps2000a` and `picosdk` installed on the
  colleague's CM4: arm64 or armhf image, package source, version?
  *Partly answered (2026-10-12)* by the testbed `wifi-sut-1`, a CM4 holding a
  checkout of the `picoscope` branch: arm64 Debian 12 (bookworm);
  `libps2000a` 2.2.158-5r6596 (arm64) from Pico's apt repository
  (`https://labs.picotech.com/picoscope7/debian/`, `picoscope main`), installed
  under `/opt/picoscope/lib` and absent from the `ldconfig` cache; `picosdk` 1.1
  from the package index, in a Python 3.11 venv. Still open: whether `picosdk`
  runs under the project's Python 3.12.
  *Answered in S9 (2026-10-12):* `picosdk` 1.1 runs under Python 3.12.15
  (uv-managed) on the testbed. Correction: `/opt/picoscope/lib` is in the
  `ldconfig` cache there, through a hand-written
  `/etc/ld.so.conf.d/picoscope.conf` (2026-10-06, not from Pico's package), so
  `libps2000a` is found without `LD_LIBRARY_PATH` (addendum A1).
  *Corrected in S14 (2026-10-13):* that file is not hand-written. The
  package's install script (`libps2000a.postinst`) writes it, and the udev
  rule `/etc/udev/rules.d/95-pico.rules` (`MODE="0666"` for Pico's USB vendor
  `0ce9`) too; both date from the package's install, 2026-10-06 16:27.
  `dpkg -S` names no package for either, since neither is in the package's
  file list. The script runs `ldconfig` before it writes the file, so a first
  install can leave the library out of the cache until the next `ldconfig`.
- **C (V2, V3).** Which host carries the PicoScopes? Is the CM4 PHC PPS
  available to wire to PicoScope D0? Can a PPK2 bench node (`custom-22` or
  `custom-23`) host the PS2205 MSO alongside its PPK2?
  *Partly answered (2026-10-12):* `wifi-sut-1` carries a 2000A-series unit (USB
  `0ce9:1016`; the exact model is confirmed in S9: a PS2206B MSO, addendum A2).
  It has a PHC (`/dev/ptp0`, `bcm_phy_ptp`) but no PTP/PPS units installed, and
  its D0/D1 wiring is unverified. Still open: the PPS wiring there, and one host
  with both devices for V3.
  *S11 (2026-10-13):* D0 and D1 are not wired yet. S11 asks for the PHC's
  PPS on D0 and on CH B, GPIO17 on D1, and a common ground; the wiring is
  postponed (addendum A4).
  *Amended (maintainer, 2026-10-13):* the PPS reaches D0 and CH B through a
  NE555 monostable that stretches `SYNC_OUT`'s 4 us pulse to about 30 us, as
  for the PPK2, not straight from `SYNC_OUT` (addendum A4).
  *Answered for the PPS (2026-10-13):* on `wifi-sut-1`, host PTP/PPS units
  discipline the PHC, and the PPS reaches D0 and CH B through the NE555
  monostable lent by `custom-23`, and GPIO17 reaches D1 (addendum A7). Still
  open: one host with both devices for V3.
- **D (S15).** When will a PS2206B MSO be available?
  *S9:* one is on `wifi-sut-1`; the question is now when the PS2205 MSO will be
  on a bench (addendum A2).
- **E (S7).** Is the license of `picoscope-api-python` BSD-3-Clause, and how is
  the original work credited?
  *Answered (2026-10-12):* BSD-3-Clause. The driver's README credits Yann
  Florance as the original work's author in its Acknowledgements, and
  `ACKNOWLEDGEMENTS.md` here follows in S8.
- **F.** Is a Fluent Bit / InfluxDB output required for PicoScope deployments?
  Proposed: out of scope; consumers read the service's data endpoint.

## 9. Addenda

### A1 -- Fork-safety spike (S9, 2026-10-12)

Question: can the SDK be used across `fork`, so that the spawn helper of
section 3 can be dropped? Since S8 the parent also loads `libps2000a` when it
imports the adapter, so the spike covers loading as well as calling.

Setup: `wifi-sut-1` (CM4, Debian 12 arm64), Python 3.12.15, `picosdk` 1.1,
`libps2000a` 2.2.158, one unit. Each scenario ran in a fresh interpreter, with
three successive children where it forks or spawns. Discovery calls only:
`EnumerateUnits`, `OpenUnit` by serial, `GetUnitInfo`, `MaximumValue`,
`MinimumValue`, `CloseUnit`. No streaming.

| Scenario | Result |
|---|---|
| One process, no fork | Loading `libps2000a` starts 3 native threads; an open unit adds `libusb_event` and 4 more (9 in all), and closing it returns to 4. Enumerate 1.2 s (2.3 s the first time), open 3.0 s. |
| Parent never loads the SDK; forked child loads and probes | Same as one process (4 threads, 9 open), 3/3. |
| Parent loads the SDK only (the S8 adapter); forked child probes | Discovery works 3/3, but the child has none of the 3 load-time threads (1, then 6 with the unit open). |
| Parent probes, then forks; child probes; parent probes again | All work, 3/3; the child and the parent both run without the load-time threads. |
| Parent loads the SDK; spawned child probes | Same as one process, 3/3. |
| A process holds the unit open; another (forked or spawned) probes | `EnumerateUnits` returns `PICO_NOT_FOUND`: a unit held elsewhere looks unplugged. |

A `fork` also ends the 3 load-time threads in the parent: they are gone half a
second after it, while the child still runs, and neither process ever starts
them again. Python 3.12 emits no fork warning for them.

So discovery works without the load-time threads, but whether streaming needs
them is unknown, since the spike did not stream. A process that loaded
`libps2000a` before forking leaves itself and its children an SDK without them;
one that never loaded it lets each child load a complete SDK. *Corrected in
A3: these 3 threads are numpy's OpenBLAS pool, which importing picosdk starts;
libps2000a starts none when it loads, and streaming works without them.*

**Decision (maintainer, 2026-10-12): the parent never loads `libps2000a`.**

- The spawn helper stays (`drivers/spawn_helper.py`) and also covers loading:
  importing the adapter checks in the helper that the SDK loads
  (`picoscope_mso.sdk.check_loadable`), and the helper's error is raised again
  in the parent, so `--list-drivers` and section 2.2's classification are
  unchanged. This replaces S8's `sdk.load()` at import.
- `detect()` runs the driver's discovery in the helper and returns each unit as
  plain data (a `DeviceInfo` carrying its variant and `MaximumValue`), so
  `open()` touches no hardware.
- The reader, forked from a parent that never loaded the SDK, loads it itself.
  S10 verifies that streaming works there.

Cost: `--check` takes 5.9 s on the CM4, for two helper processes, one
enumeration and one 3 s open. Section 5's estimate of one to two seconds per
extra open is about 3 s on this unit.

### A2 -- Verified model table (S9, 2026-10-12)

The unit on `wifi-sut-1` identifies as a **PicoScope 2206B MSO**, not the PS2205
MSO this record expected there. **Maintainer decision (2026-10-12):** S9
identifies and records the 2206B MSO, and the PS2205 MSO is recorded once a unit
is on a bench. S15 therefore covers the PS2205 MSO, and V2 runs on the 2206B MSO
first. S9's acceptance is met on the 2206B MSO.

Recorded from the unit, with no acquisition: `GetUnitInfo`, `MaximumValue` and
`MinimumValue`; `GetChannelInformation` (ranges) per channel; `SetDigitalPort`
with the port disabled; `GetAnalogueOffset` per range, DC coupling.

| Property | PicoScope 2206B MSO |
|---|---|
| `PICO_VARIANT_INFO` | `2206BMSO` |
| Serial (`PICO_BATCH_AND_SERIAL`) | `13033/0024` |
| `MaximumValue` / `MinimumValue` | 32512 / -32512 |
| Analog channels | 2 (CH C: `PICO_INVALID_CHANNEL`) |
| Digital ports | 2 (PORT2: `PICO_INVALID_DIGITAL_PORT`) |
| Input ranges, CH A and CH B | +/-20 mV to +/-20 V, 10 ranges (10 mV and 50 V refused) |
| Analog offset | +/-0.25 V (20 to 200 mV ranges), +/-2.5 V (0.5 to 2 V), +/-20 V (5 to 20 V) |
| Driver, USB, hardware | PS2000A Linux Driver 2.2.158.6596, USB 2.0, hardware 1 |
| Firmware | 1.3.3.0 / 1.0.57.0 |
| Calibration date | 24Mar26 |

`models.py` maps `2206BMSO` to a `ModelSpec` with these channels, ports, ranges
and analog-offset support. **Maintainer decision:** `ModelSpec` drops its
streaming limit until S10 measures one, since only streaming can.

V2 discovery on this unit, through `monitor.py --driver picoscope`:

- `--check` prints `ok: picoscope/PicoScope 2206B MSO: serial 13033/0024` and,
  with `-V`, logs `MaximumValue 32512`;
- with the table entry renamed (a scratch copy), `--check` reports
  `unsupported_model` for variant `'2206BMSO'`;
- with the unit held open by another process, `device_not_found`; an unknown
  `--device`, `device_not_found` listing the connected unit;
- a run without `--check` stops before any worker starts, since acquisition
  comes with S10 to S12.

Still to do by hand: unplugging the unit, which needs someone at the bench.

### A3 -- CH A streaming in a forked reader (S10, 2026-10-12)

Questions: does streaming work in a reader forked from a parent that never
loaded `libps2000a` (A1)? What does the unit deliver at 10 us, and does the
stream have gaps?

Setup: `wifi-sut-1`, the PS2206B MSO `13033/0024`, Python 3.12.15, `picosdk`
1.1, `libps2000a` 2.2.158. CH A is wired directly to a sine generator (the
temporary setup of question A): about 1 kHz (999.997 Hz in the scope's
timebase, where 10 kHz was expected), 2.40 V amplitude, a 48 to 88 mV offset
depending on the range. Each stream sets CH A to DC coupling, leaves CH B and
the digital ports as the SDK opens them, registers a 100 000-sample buffer,
asks `RunStreaming` for 10 000 ns with no trigger, no auto-stop and no
down-sampling, then polls `GetStreamingLatestValues`.

Spike: 30 s streams on the +/-20 V range, polled every 1 ms, each scenario in a
fresh interpreter.

| Scenario | Result |
|---|---|
| One process | 2/2 streams |
| The parent imports the adapter and runs `detect()` (spawned helpers, so it never loads `libps2000a`), then forks the streaming child: the reader's path | 3/3 |
| The parent loads `libps2000a`, then forks the streaming child | 3/3 |

In all 8 streams:

- `RunStreaming` sets exactly 10 000 ns.
- The callback runs on the polling thread, inside `GetStreamingLatestValues`:
  a first block of 96 to 576 samples, then 4864 samples about every 48.3 ms
  (at most 52.5 ms apart). Every call returns `PICO_OK`; a call with nothing
  new calls nothing back.
- Each block starts where the previous one ended. No block crosses the end of
  the buffer: the SDK ends one there and starts the next at index 0.
- 2 996 224 samples per stream, and 99 998.4 to 100 002.1 samples per second
  between the first and the last block.
- An open unit runs 5 threads of the SDK (`libusb_event` among them), 7 while
  streaming; closing it ends them.

**Correction to A1.** The 3 "load-time threads" are numpy's OpenBLAS pool:
importing `picosdk.ps2000a` imports numpy, which starts one thread per extra
core (3 on the CM4). `dlopen` of `libps2000a` alone starts no thread, and
`OPENBLAS_NUM_THREADS=1` removes all three. OpenBLAS stops its pool at each
`fork`, which is why A1 saw them vanish. Neither discovery nor streaming needs
them: the child of a parent that loaded the SDK streams as well as any.
**Maintainer decision (2026-10-12):** the A1 decision and the spawn helper stay
as they are; the explanations that blamed `libps2000a`'s threads are
corrected.

No gaps. Three checks, the third on the samples themselves:

- the SDK's block positions are contiguous (above);
- the sample count matches the elapsed time to within 2.1 samples per second,
  i.e. 63 samples over a 30 s stream;
- the sine's phase, fitted at one frequency over 1000-sample windows, stays
  continuous: the largest step between windows is 0.075 samples, so no gap
  other than a whole number of sine periods (100 samples). The count would
  show a gap of a few hundred samples, not necessarily one of 100. S11's PPS
  check (100 000 +/- 10 samples per period) closes that remaining doubt.

Driver (S10): `picoscope_mso.open_stream()` in a reader forked from a parent
that never loaded picosdk or numpy, its reads put on a queue for a forked
consumer, as the pipeline will in S12:

- 60 s on +/-5 V: 6 000 000 samples in 1293 reads, the reader at 1.9 % CPU
  (polling every 10 ms), the largest phase step 0.036 samples;
- 10 s on +/-1 V, below the sine's 2.4 V peaks: one warning at the first
  block, all 215 blocks counted over range and the count logged at the stop;
  clipped samples read +/-32512, i.e. `MaximumValue`, +/-1.000 V;
- the capture tool on +/-5 V, +/-10 V and +/-20 V, 4 s each, converted by
  `convert.py`: amplitudes 2.4071, 2.4032 and 2.4044 V, within 0.16 % of one
  another;
- the driver's `picoscope` tier on the testbed: 125 passed.

Implementation: `open_stream(serial, range_mv)` asks for the interval in
nanoseconds, so any interval other than exactly 10 000 ns raises
`SampleIntervalError` (`DeviceInitError` once the adapter streams, S12).
`read()` returns an `array('h')` of ADC counts, so the stream, unlike
`convert.py`, needs no numpy. The callback copies each block out of a
one-second ring, a block crossing its end included, although the SDK never
sent one. The first block over range logs a warning; the count of such blocks
is logged when the stream stops.

Outcomes:

- `ModelSpec` keeps no streaming limit: 100 kS/s streams on the 2206B MSO with
  no sign of one.
- **Maintainer decision (2026-10-12):** the DC-reference acceptance is
  deferred while CH A carries the generator, until a DC reference or the
  sensor front end is connected. Its tolerance is the data sheet's DC
  accuracy, +/-(3 % of full scale + 200 uV), plus the reference's own
  uncertainty. `convert.py`'s golden master waits for that check.
- **Maintainer decision (2026-10-12):** CI installs the `picoscope` extra, so
  numpy is there for the conversion tests; without numpy they are skipped.

### A4 -- PORT0 beside CH A (S11, 2026-10-13)

Questions: does PORT0 stream beside CH A at 10 us, sample for sample, and do
D0 and D1 read the levels and edges they carry?

Driver (S11): `open_stream()` sets CH A as in S10 and disables CH B; it enables
PORT0 at a logic threshold of 9000, about 1.37 V (2.5), and disables PORT1.
Each source streams into its own one-second ring, and the callback copies the
same positions out of both. `read()` returns `Samples(ch_a, port0)`: int16 ADC
counts and PORT0's uint16 words, as many of each, `port0[i]` being the sample
of `ch_a[i]`. `digital_line(port0, n)` returns line Dn as a list of 0 and 1,
the rest of each word ignored. The capture tool writes fixture format 2: every
CH A sample, then every PORT0 word.

**Maintainer decisions (2026-10-13):**

- `read()` returns the `Samples` dataclass; extracting D0 and D1 is a pure
  function, for the collector to call (S12).
- The capture tool records PORT0 too, in format 2, and reads no other version.
- V2's alignment check enables CH B in its bench script, which wraps the
  driver's `Stream`; the driver keeps CH B disabled and offers no test option.
- With the wiring postponed, S11 closes with its hardware acceptance pending,
  as S10's DC reference did.

Bench: `wifi-sut-1`, the PS2206B MSO `13033/0024`, Python 3.12.15, `picosdk`
1.1, `libps2000a` 2.2.158; CH A on the sine generator (question A), PORT0
unconnected.

- The unit takes the configuration: the driver's `picoscope` tier passes (151
  tests), its 3 s stream holding as many PORT0 words as CH A samples in every
  read; `monitoring` with `--run-picoscope`, 783 passed and 15 skipped.
- 10 s through the driver: 1 000 000 samples in 215 reads over 10.03 s, every
  read's CH A and PORT0 lengths equal. Every word reads 0: the eight open lines
  stay low with no edge, and the upper byte is 0.
- `digital_line()` takes 23.3 ms per 100 000 words on the CM4, so about 47 ms
  of collector time per second for D0 and D1 (S12).

Pending, until D0 and D1 are wired (the PHC's PPS to D0 and CH B, GPIO17 to D1,
a common ground):

- static levels: D1 driven low, then high, by GPIO17, with the PPS off;
- edge counts: a known number of GPIO17 toggles on D1, and one PPS edge per
  second on D0;
- alignment: each PPS edge on CH B against D0, within one sample;
- A3's remaining no-gap check: every PPS period 100 000 +/- 10 samples over
  120 s.

*Amended (maintainer, 2026-10-13):* the PPS does not go straight from
`SYNC_OUT` to D0 and CH B. Its 4 us pulse, fixed in the BCM54210PE, is shorter
than the 10 us sample interval, so most pulses would fall between two samples.
A NE555 monostable stretches it to about 30 us, three samples, as for the PPK2
(`documentation/monitoring_FR.md`, 6.2.3), and its output feeds both D0 and
CH B. Its fixed delay of about 255 ns is the same on both, so it does not
affect the alignment check.

### A5 -- PicoScope acquisition through the pipeline (S12, 2026-10-13)

Questions: does a PicoScope run go through the whole pipeline, reader,
collector and output file, as a PPK2 run does? Does the next run open the unit
after the reader was killed?

Adapter (S12): `PicoScopeDevice.reader_session()` opens the unit in the reader
process with `picoscope_mso.open_stream(serial, range_mv)`, which loads the SDK
there, and stops and closes it on exit, error included. `read()` returns each
`Samples` as it is, since it pickles. `decode()`, in the collector, converts CH
A with `picoscope_mso.convert.adc_to_volts`, which loads numpy there, then
multiplies by `1 000 000 / (shunt_ohm * gain)`, computed once, for microamperes;
D0 and D1 are `digital_line(port0, 0)` and `digital_line(port0, 1)`. A read
holds whole samples, so `decode()` carries nothing over to the next read. The
parent's calls (`power_on`, `start`, `stop`, `power_off`, `close`) have nothing
to do, and the parent loads neither the SDK nor numpy.

Options (2.3): `--pico-shunt-ohm` and `--pico-gain` are required, positive and
finite, `--pico-range-mv` defaults to 1000, and any other driver refuses all
three; all of this is checked before detection. `open()` then checks the range
against the unit's model: `invalid_configuration`, naming the model and its
ranges. `--check` needs the transfer function too, so it checks a run's whole
command line.

Errors: `monitor.py` runs the reader as `read_until_stopped`, which sends a
`MonitoringDriverError` to the parent through a pipe and exits with status 1.
The parent tears the run down as usual, removes the PID file and prints the
error, exit status 1. Any other reader error ends the reader as before, so a
PPK2 run is unchanged; a reader killed with SIGKILL sends nothing, and the run
ends with status 0 (both end it with status 1 since ADR 0014, A7). From the
driver: a failed SDK call is `device_init_failed`
with its status; an interval other than 10 us is `device_init_failed` naming
both intervals, without a status since the SDK accepted the call; an unknown
variant is `unsupported_model`.

`-t` counts from the reader's start, as for the PPK2, so it includes the unit's
open, about 3.5 s: `-t 20` streams about 16.5 s. Arming the alarm after the open
would let the reader outlive the parent's `join(timeout=-t)`, which then stops
`unix_time` while the reader still streams.

**Maintainer decisions (2026-10-13):**

- `--pico-range-mv` defaults to 1000 instead of 5000. With the nominal sensor
  (0.025 ohm, gain 12: 0.3 V per ampere), +/-1 V spans +/-3.3 A at about 26 mA
  per ADC step, where +/-5 V spans +/-16.7 A at about 130 mA per step. The
  expected current range (question A) is still open.
- A poll that fails mid-run is `device_init_failed` with its status; the
  taxonomy gains no code for failures during acquisition.
- `decode()` keeps no state but the converter, loaded once, and the scale.

Tests: `tests/test_picoscope_pipeline.py` streams a synthetic unit through the
driver's fake SDK: CH A the fake's ramp, the PPS on D0 as 3-sample pulses, each
second's Unix time serialized on D1 as `unix_time` sends it, noise on D2..D7, in
blocks of 576 then 4864 samples. The real reader, chunks pickled on the way,
and the real collectors and decoders write the output, checked row by row: in
PPS/PTP mode each second is labelled by its own frame, starts on its edge and
holds exactly `-s` rows; in `--no-pps-ptp` mode the timeline runs 10 us per
sample from the first read. Both at full and at a reduced rate.

Bench: `wifi-sut-1`, the PS2206B MSO `13033/0024`, Python 3.12.15, `picosdk`
1.1, `libps2000a` 2.2.158; CH A on the sine generator (question A), D0 and D1
unwired, so `--no-pps-ptp` only. The runs use `--pico-range-mv 5000
--pico-shunt-ohm 1 --pico-gain 1`, so each row's milliamperes are CH A's
millivolts.

- `monitoring` with `--run-picoscope`: 824 passed, 15 skipped.
- `--check` prints `ok: picoscope/PicoScope 2206B MSO: serial 13033/0024` and
  logs `MaximumValue 32512`. `--pico-range-mv 3000` gives
  `invalid_configuration` naming the model and its ranges; without
  `--pico-shunt-ohm` and `--pico-gain`, `invalid_configuration` before
  detection.
- 20 s at full rate (`-s 100000`): exit status 0, no warning. About 6 s from
  the command to the reader's start (the helper's enumeration and
  identification), then 3.5 s for the reader to open the unit. 1 603 760 rows,
  exactly 100 000 in each whole second, each 10 us after the previous one. The
  collector counted 1 653 760 samples (the 0.5 s warm-up included) over 16.51 s
  of streaming, 100 000 per second to within 0.2 %, the precision of this
  start and stop estimate. It finished 0.3 s after the reader stopped. The sine:
  1000.00 Hz, an amplitude of 2403 mV per 1000-sample window (2397 to 2416; S10's
  capture tool read 2407 mV on this range), an offset of 72 mV. Its phase over
  1603 windows of 1000 samples steps by 0.036 samples at most: no sample is
  missing.
- 20 s at `-s 1000`: 16 038 rows, exactly 1000 in each whole second, 1 ms apart
  to within 1 us (the absolute time formatted as a float, as for the PPK2). Each
  row averages 100 samples, one sine period, so the rows read the offset: 61 to
  79 mV.
- The reader killed with SIGKILL 10 s into a run at `-s 1000`, then 8 s into a
  run at full rate: each time the parent tore the run down within 0.11 s, with
  exit status 0, the PID file removed, no process left and the rows up to the
  kill written. The next `--check` passed and the next acquisition, 10 s,
  streamed normally, the unit on the same USB device. Neither kill fell in the
  reader's 3.5 s open: a reader killed inside `OpenUnit` might leave the unit
  needing a replug, and nobody was at the bench.

Pending:

- the PPS/PTP acquisition and V2's timestamp criteria, once D0 and D1 are wired
  (the PPS through the NE555 monostable, A4); the testbed's environment also
  needs `gpiozero` (`--extra cm4`), without which `monitor.py` falls back to
  `--no-pps-ptp`;
- V2's unplug checks: `device_not_found` with the unit unplugged, and a clean
  teardown removing the PID file when it is unplugged mid-run;
- V3, on one host with both drivers.

### A6 -- The service's driver field (S13, 2026-10-13)

Questions: can a service client select the PicoScope, its unit and its
transfer function as a CLI user does? Are existing clients unaffected?

Protocol (S13): `start` and `power_only` take `driver` and `device`, and `start`
takes `pico_range_mv`, `pico_shunt_ohm` and `pico_gain`; `service/protocol.py`
maps them to `--driver`, `--device` and the `--pico-*` options. An absent
`driver` means `ppk2`, and the argv names the driver only when it is not the
default, so an existing client's argv is unchanged. `pico_range_mv` defaults to
`limits.PICO_DEFAULT_RANGE_MV`, passed explicitly like the other defaults.

Before spawning `monitor.py`, the service checks each request as `monitor.py`
checks its options (2.3) and answers `invalid_params`: with `picoscope`, for
`power_only`, a `voltage` (no `-v` is passed), a mode other than `ampere_meter`,
and a `start` without `pico_shunt_ohm` and `pico_gain`; with `ppk2`, for any
`pico_*` param. It reads each driver's capabilities from
`service.protocol.CAPABILITIES`, a copy, because importing an adapter loads its
driver and the PicoScope's checks that the native SDK loads;
`tests/test_protocol.py` holds the copy equal to the adapters'. What only the
node can tell, whether the driver is installed, a unit connected, the range on
the model, `monitor.py` checks once spawned: the `start` is answered `ok`, the
session ends, `status` returns to `idle`, and the service's log holds the
`error[<code>]` line.

**Maintainer decisions (2026-10-13):**

- The PicoScope options are flat `start` params named after the CLI's:
  `pico_range_mv`, `pico_shunt_ohm`, `pico_gain`.
- `device`, the unit's serial, is an optional string in `start` and
  `power_only`, for any driver.
- The argv names the driver only when it is not the default: `"driver":
  "ppk2"` gives the argv of an absent `driver`.

Tests: `tests/test_protocol.py` maps and refuses each param per driver, and
compares `CAPABILITIES` with each adapter's; `tests/test_service.py` sends a
PicoScope `start` through the real service to a stand-in `monitor.py`, which
receives the argv the reply shows and streams, and sends each refusal, after
which nothing was spawned and the node is idle.

Bench: `wifi-sut-1`, the PS2206B MSO `13033/0024`, CH A on the sine generator
(question A), D0 and D1 unwired, so `pps_ptp: false` throughout. The service runs
bare metal using the checkout's `.venv` (Python 3.12.15),
control and data endpoints on the loopback, driven by a client that reads the
data endpoint throughout. The runs use `pico_range_mv` 5000, `pico_shunt_ohm` 1
and `pico_gain` 1, so each row's milliamperes are CH A's millivolts, as in A5.

- `monitoring` with `--run-picoscope`: 893 passed, 15 skipped.
- Refused with `invalid_params`, in about 1 ms, the node left idle with no PID
  file: `power_only` with `picoscope`; a PicoScope `start` without the transfer
  function, with a `voltage`, or with `source_meter`; `pico_gain` without a
  `driver`; `"driver": "ppk3"`.
- Answered `ok`, then failed on the node, `status` back to `idle` with no data
  and no PID file left, the error in the service's log:
  - `pico_range_mv` 3000: `invalid_configuration`, naming the model and its
    ranges, after 6.0 s;
  - `"device": "NOPE/0000"`: `device_not_found`, naming the connected unit,
    after 6.0 s;
  - no `driver`: the argv of an existing client (`-t 5 -m ampere_meter -v 5000
    -s 1000 --no-pps-ptp --output-addr ...`), then `device_not_found` for the
    `ppk2`, after 3.5 s; the testbed has no PPK2.
- `-t 20` at `-s 1000`, naming the unit: the first line 10.0 s after `start`
  (detection, then the reader's 3.5 s open), `idle` 27.0 s after it. 16 038
  rows, 1000 in each of the 15 whole seconds, each 1 ms after the previous one;
  values from 61.7 to 79.4 mV, the sine's offset, each row averaging one period
  as in A5. `data_lag_s` from 0.023 to 0.032 s.
- Untimed at full rate, stopped 15 s after the first line: meanwhile `start` and
  `power_only` get `already_running`, and `status` reports `running` with a
  `data_lag_s` of 0.037 s. `stop` replied `graceful` in 0.51 s. 1 511 344 rows,
  100 000 in each of the 14 whole seconds, each 10 us after the previous one;
  the sine at 999.99 Hz, an amplitude of 2399 mV per 1000-sample window (2393
  to 2411), an offset of 66 mV. Its phase over 1511 windows steps by 0.037
  samples at most: no sample is missing.
- The service stopped with SIGTERM while idle; the next `--check` passed, with
  no PID file left.

A PPS/PTP run through the service waits for the D0/D1 wiring, as S12's does
(addendum A5).

### A7 -- D0 and D1 on the PS2206B MSO (S11, 2026-10-13)

Questions: do D0 and D1 read the levels and edges they carry? Do CH B and D0
see each PPS edge on the same sample? Does every PPS period hold 100 000 +/- 10
samples (A3's remaining no-gap check)?

Wiring (maintainer, 2026-10-13): `SYNC_OUT`'s PPS through the NE555 monostable
of the PPK2 node `custom-23`, lent for these checks (A4's amendment), to D0 and
CH B; GPIO17 to D1; a common ground. CH A stays on the sine generator (question
A). Since the end of S13, `wifi-sut-1` runs the repository's host units
(`ptp4l-client`, `phc2sys-client`, `pps-enable`, with linuxptp 3.1.1), so its
PHC is disciplined and `SYNC_OUT` carries the PPS. Over the whole bench (A7 to
A9), ptp4l was SLAVE, with an rms of 1.5 to 24.9 us, and phc2sys's offsets
reached 49.7 us in absolute value: no PTP-aware switch, as on the PPK2 nodes.

Bench: `wifi-sut-1`, the PS2206B MSO `13033/0024`, Python 3.12.15, `picosdk`
1.1, `libps2000a` 2.2.158. The bench test streams through the driver with
CH A on +/-5 V and PORT0 at a threshold of 9000. It enables CH B for the
alignment check only.

| Check | Run | Result |
|---|---|---|
| D1 low | GPIO17 driven low (`pinctrl set 17 op dl`), 5 s | D1 0 in all 500 000 words |
| D1 high | GPIO17 driven high, 5 s | D1 1 in all 500 000 words |
| D1 edges | 25 pulses of GPIO17 (about 50 ms high, 50 ms low) inside a 20 s stream | 25 rising and 25 falling edges, pulses of 5827 to 5965 samples |
| D0 edges | the PPS, streams of 5, 10, 20 and 120 s | one rising edge per second in each, pulses of 3 or 4 samples |
| D0 low | the PPS on | low but for its pulses: high in 0.0036 % of the samples |
| Alignment | CH B and D0, 20 s | 20 rising and 20 falling edges on each; every CH B crossing of 1.37 V on the same sample as D0's edge |
| PPS periods | 120 s | 119 periods of 99 997 to 100 003 samples, mean 100 000.109 |

- **Maintainer decision (2026-10-13):** D0's static level is read low between
  the PPS pulses; the PPS is not turned off for it.
- The edge counts use the PPS on D0 and GPIO17 on D1, not V2's PWM square wave
  (A4).
- CH B reads the stretched pulse at 4.43 to 4.56 V, and 0.04 to 0.09 V between
  pulses, within its +/-5 V range.
- Every read holds as many PORT0 words as CH A samples; the upper byte is 0
  (PORT1 disabled). D2..D7, open and ignored (2.5), stay low but for
  one-sample pulses on D5: one in a 5 s stream, two in the 120 s one.
- One stream, started about 20 s after the previous one closed the unit, ended
  without a result and without opening the unit (no USB reset in the kernel's
  log); its error output was not kept. Its rerun, and every run after it,
  opened the unit.
- After the digital checks GPIO17 is back at its baseline, an input with a
  pull-down (`pinctrl get 17`: `ip pd | lo`). After the PPS/PTP runs (A8,
  A9), `unix_time` had left it an input without a pull.

Outcome: S11's acceptance is met on the PS2206B MSO. No PPS period differs from
100 000 samples by more than 3, which closes A3's remaining doubt: the stream
has no gap of a whole sine period (100 samples), nor of any SDK block (96
samples at least).

### A8 -- PicoScope PPS/PTP acquisition (S12, 2026-10-13)

Question: does a PPS/PTP acquisition through the whole pipeline meet V2's
timestamp criteria?

Setup: A7's wiring and PTP units. The testbed's environment now has the `cm4`
extra (`uv sync --extra cm4 --extra ppk2 --extra picoscope`: gpiozero 2.0.1,
lgpio 0.2.2.0), so `monitor.py` runs `unix_time` on GPIO17 instead of falling
back to `--no-pps-ptp`. Each run: `monitor.py --driver picoscope
--pico-range-mv 5000 --pico-shunt-ohm 1 --pico-gain 1 -t 60 -V`, so each row's
milliamperes are CH A's millivolts, as in A5. The output file was checked
against the `-V` log.

| Criterion | `-s 100000` | `-s 100` |
|---|---|---|
| Exit status, PID file | 0, removed | 0, removed |
| Whole seconds written | 55, contiguous | 56, contiguous |
| Rows per second | 100 000 in 45, 99 999 in 6, 99 998 in 4 | 100 in each |
| Offsets | each second on its own grid (`1 000 000 // rows` us) | each second on the 10 000 us grid |
| PPS periods, from the collector's log (the first, partial, excluded) | 55, 99 998 to 100 002, mean 100 000.164 | 56, 99 997 to 100 002, mean 100 000.125 |
| ADR 0005 gate | the first frame decoded as 2885681151, ignored; the next anchored | the first frame anchored |
| First second written | the anchor | the anchor |
| Each later decode | the previous + 1 (55) | the previous + 1 (55) |
| Each second written | one `unix_time` sent | one `unix_time` sent |
| Other warnings and errors | `not enough samples: one sec sample len = 80772` | none |
| Samples counted | 5 651 968 | 5 651 968 |

- The first second written starts 4.3 s (full rate) and 4.0 s (`-s 100`) after
  the reader's start: the unit's 3.5 s open, then the first PPS edge and the
  first frame.
- `not enough samples` is the partial second before the first PPS edge: the
  collector averages it, but writes nothing before the anchor. Startup only,
  as for the PPK2.
- At full rate, a second of fewer samples than `-s` gives one row per sample
  (`average_second_rows`), and a longer one averages its extra samples into
  100 000 rows. The PPK2, at about 99.8 % of nominal, gives about 99 800 rows
  per second at full rate; V1 checks `-s 100` only. *Corrected in S14: the
  PPK2 holds about 100 000 samples per period too (2.6), so the same rule
  gives it about 100 000 rows per second at full rate.*
- **Maintainer decision (2026-10-13):** V2's "exactly `-s` rows per second"
  applies to reduced rates. At full rate a second holds one row per sample, at
  most 100 000; the output path is unchanged (ADR 0003).
  *Superseded on 2026-12-12 by ADR 0026: at full rate a second holds one row
  per sample of its PPS period, never merged, spread over the second.*
- CH A: -2475 to +2615 mV at full rate, the sine; 51 to 69 mV at `-s 100`,
  where each row averages 1000 samples, ten periods, so it reads the offset.
- `monitor.py` logs a PicoScope run under PPK2 names: its `PPK2 USB` logger,
  and `turning off PPK2...` at the teardown. **Maintainer decision
  (2026-10-13):** deferred. *Done on 2026-10-13 (addendum A11):
  `monitor.py` logs under `Monitor`, and the teardown names the run's
  driver.*

Outcome: S12's PPS/PTP acceptance is met on the PS2206B MSO, at full and
reduced rate. Pending: V2's unplug checks, with someone at the
bench, and V3.

### A9 -- PPS/PTP through the service (S13, 2026-10-13)

Question: does a PPS/PTP session through the service meet V2's timestamp
criteria, as A8's command-line runs do?

Bench: A8's setup; the service runs bare metal as in A6, control and data
endpoints on the loopback. A standard-library client reads the data endpoint
throughout, sends one `start`, polls `status` every second until `idle`, and
never sends `stop`. The data were checked against the service log, which
holds `monitor.py`'s `-V` output.

The `start`: `driver` `picoscope`, `device` `13033/0024`, `pps_ptp` true,
`pico_range_mv` 5000, `pico_shunt_ohm` 1, `pico_gain` 1, `verbose` true, `time`
20, `samples` 1000. The reply's argv has no `--no-pps-ptp`: `--driver picoscope
--device 13033/0024 -t 20 -m ampere_meter -s 1000 -V --pico-range-mv 5000
--pico-shunt-ohm 1 --pico-gain 1 --output-addr 127.0.0.1:<ingest port>`.

- `ok` in 6 ms; the first data 11.3 s after `start`, `idle` 27.0 s after it;
  the session exited with code 0 and left no PID file.
- 16 000 rows: 16 contiguous whole seconds, 1000 rows in each, every second on
  the 1000 us grid.
- 16 PPS periods of 99 998 to 100 001 samples.
- The first frame anchored the series, and is its first second; each later
  decode is the previous + 1; each second written is one `unix_time` sent. No
  warning or error in the log.
- `data_lag_s` from 0.19 to 0.27 s while running, against 0.023 to 0.032 s in
  A6's `--no-pps-ptp` run: the PPS/PTP collector writes each second as a block
  once the next PPS edge has arrived.
- The service stopped with SIGTERM while idle, leaving no process and no PID
  file.

Outcome: the PPS/PTP service run that A6 left pending passes.

### A10 -- PPK2 regression after S12 (V1, 2026-10-13)

Question: does the PPK2 behave as before S12, which made the reader send a
driver error to the parent (A5)? Section 7 asks for V1 after S12.

Bench: `custom-22`, a Raspberry Pi 4 on Debian 13 arm64, the PPK2 `E761E53F`
at `/dev/ttyACM0`, its DUT externally powered: ampere-meter mode only.
`feat/multi-driver` at `f913912`, the `ppk2` driver at `de5501f`; the tracked
files copied to the node hash as the commit's. The environment:
`uv sync --extra cm4 --extra ppk2 --group dev` (Python 3.12.13, gpiozero
2.0.1, lgpio 0.2.2.0, pyserial 3.5), without the `picoscope` extra. PTP: the
`monitoring-service` container, left running and idle; ptp4l's rms read 12
and 19 us, and phc2sys's offsets reached 35 us, in the lines read before and
after the runs. The PPS on D0 through the node's NE555, GPIO17 on D1.

| Step | Command | Result |
|---|---|---|
| Default tier | `uv run --extra cm4 --extra ppk2 pytest` | 863 passed, 26 skipped, exit status 0, as on the dev PC; `tests/test_golden_master.py` alone: 22 passed |
| Device tier | `uv run --extra cm4 --extra ppk2 pytest --run-ppk2 -m ppk2 -k "not TestSourceModeSampling"` | 5 passed, 882 deselected, and 2 skipped: the modules that need numpy. On `ppk2/tests/test_device.py` alone, as after S6: 5 passed, 1 deselected |
| `--check` | `python monitor.py --check` | `ok: ppk2/PPK2: serial E761E53F at /dev/ttyACM0`, exit status 0 |
| Unknown unit | `python monitor.py --device NOSUCH00 --check` | `error[device_not_found]: ppk2: no unit with serial NOSUCH00 is connected (connected: E761E53F (PPK2))`, exit status 1 |
| PPS/PTP | `python monitor.py -t 20 -s 100 -V -f pps.csv` | pass, below |
| `--no-pps-ptp` | `python monitor.py -t 10 -s 1000 -npps -V -f nopps.csv` | exit status 0, 9502 rows, each 1000 us after the previous one; no warning |
| Power only | `python monitor.py --power-only -m ampere_meter -V`, then `python monitor.py --stop` in another shell 6 s later | the PID file held the power-only process's PID; `--stop` exited 0; the power-only process logged `Power-only mode ended; DUT power is off.` and exited 0; no PID file or process left |

The PPS/PTP run, against section 7's criteria:

| Criterion | Result |
|---|---|
| Exit status, PID file | 0, removed |
| Whole seconds written | 19, contiguous, 1791893710 to 1791893728 |
| Rows per second | 100 in each |
| Timestamps | strictly increasing and unique, every offset on the 10 000 us grid |
| Epoch | the first second 2 s after the run's start (`date +%s`: 1791893708) |
| PPS periods | the first, partial, 64 397 samples; then 19 of 99 998 to 100 003 |
| ADR 0005 gate | `Ignoring implausible first Unix time 134217727`, logged before the first frame was sent; the first frame, 1791893710, anchored the series and is its first second |
| Each later decode | the previous + 1 (19); the last, 1791893729, sent but not written, the run ending before the next edge closed its second |
| Each second written | one `unix_time` sent |
| Other warnings and errors | none |
| Samples counted | 2 000 128 |

- The figures match V1 after S6 on this node (2026-10-12, at `3251404`): 19
  seconds of 100 rows, PPS periods of 99 998 to 100 003 samples, the same gate
  rejection, 2 000 128 samples.
- Each acquisition ran its reader through S12's `read_until_stopped`; none
  raised, and each run ended with status 0. The error path itself, a driver
  error raised in the reader ending the run, is the default tier's
  (`tests/test_monitor.py`, with real forked workers).
- The `--no-pps-ptp` steps read none of 999 or 1001 us: whether they do
  depends on the start's fraction of a second (`docs/hardware-validation.md`,
  V1).
- The node is as it was found: the container never stopped, and the
  2026-10-12 baseline capture differs only where expected (the PPK2's USB
  device number and `/dev/ttyACM*` times after its re-enumerations, the user's
  own files). GPIO17 read `ip pn | lo` before and after.

Not run: `--check` with the PPK2 unplugged (`device_not_found`, S5), which
needs someone at the bench; V1 on `custom-23`, whose NE555 is lent to
`wifi-sut-1` (A7).

Outcome: V1 after S12 passes on `custom-22`; S12 leaves the PPK2's behaviour
unchanged.

### A11 -- Driver-neutral log names (2026-10-13)

Questions: does each run log under its own driver's name, not the PPK2's
(A8's deferral)? Does the PPK2 still meet V1's criteria?

Change (`bd97a95`): `monitor.py`'s logger is `Monitor`, where it was `PPK2
USB`. The teardown (`stop_workers`) and the power-only loop
(`power_dut_until_stopped`) log `turning off <driver>...`, with the run's
`--driver` name, where both logged `turning off PPK2...`. The parser's
description reads "Monitor the current a device under test draws, through the
selected acquisition driver (--driver).", and `--stop`'s help "Stop the
running acquisition or --power-only process.". The PPK2 adapter keeps its
`PPK2 USB` logger, so a PPK2 run still logs `Found PPK2 ...` under it, and the
`-m` and `-P` help texts still name the PPK2, the only driver with those
capabilities.

**Maintainer decisions (2026-10-13):**

- The logger has a fixed name, `Monitor`, like the pipeline's `Reader` and
  `Data collector`: `--stop`, the argument errors and the PID-file guard have
  no driver to name.
- The teardown names the driver as `--driver` takes it (`ppk2`,
  `picoscope`), not its model.
- The description names no device; `--driver`'s help lists the drivers.
- The `-h` output quoted in `documentation/monitoring_FR.md` is regenerated
  whole: it predated `--output-addr` and the driver options.

Tests: `tests/test_monitor.py` starts and tears down a PPK2 run and a
PicoScope run on fake workers: every line is `Monitor`'s, the teardown names
the driver, and no line names the PPK2. The power-only loop logs `turning off
ppk2...`, and neither the description nor `--stop`'s help names the PPK2.
Default tier: 866 passed, 26 skipped (`uv run --extra ppk2 pytest`); CI's
environment, with the `picoscope` extra: 904 passed, 20 skipped.

Bench: both nodes ran the tracked files of `bd97a95`, the copies hashed as
the commit's, and each run of record started at least a minute after its copy
(`docs/hardware-validation.md`, Benches). No container or service was stopped.

- `custom-22`, as in A10: the PPK2 `E761E53F`, ampere-meter mode, Python
  3.12.13, gpiozero 2.0.1, lgpio 0.2.2.0, pyserial 3.5, the
  `monitoring-service` container's PTP; ptp4l's rms read 10 to 16 us and
  phc2sys's offsets reached 29 us. `python monitor.py -m ampere_meter -t 20 -s
  100 -V -f pps.csv`.
- `wifi-sut-1`, as in A8: the PS2206B MSO `13033/0024`, Python 3.12.15,
  picosdk 1.1, the host's PTP units, CH A on the sine generator; ptp4l's rms
  read 11 to 21 us and phc2sys's offsets reached 31 us. `PICO -t 20 -s 100 -V
  -f pps.csv` (V2's `PICO`).

The log:

| | PPK2 | PicoScope |
|---|---|---|
| The driver's line | `INFO:PPK2 USB:Found PPK2 at /dev/ttyACM0 with serial number E761E53F` | `INFO:drivers.picoscope_adapter:PicoScope 13033/0024: PicoScope 2206B MSO (variant 2206BMSO), MaximumValue 32512` |
| `monitor.py`'s lines | 11, all `INFO:Monitor:` | 11, all `INFO:Monitor:` |
| The teardown | `INFO:Monitor:turning off ppk2...` | `INFO:Monitor:turning off picoscope...` |
| Lines naming the PPK2 | the driver's line only | none |

The runs, against V1's and V2's criteria:

| Criterion | PPK2 (V1) | PicoScope (V2) |
|---|---|---|
| Exit status, PID file | 0, removed | 0, removed |
| Whole seconds written | 19, contiguous, 1791897556 to 1791897574 | 16, contiguous, 1791897780 to 1791897795 |
| Rows per second | 100 in each, on the 10 000 us grid, strictly increasing | 100 in each, on the 10 000 us grid, strictly increasing |
| Epoch | the first second 2 s after the run's start (`date +%s`: 1791897554) | the first second 11 s after the run's start (1791897769): detection, the unit's open, then the first edge and frame |
| PPS periods | the first, partial, 77 865 samples; then 19 of 99 998 to 100 002 | the first, partial, 40 311 samples; then 16 of 99 997 to 100 003 |
| ADR 0005 gate | `unable to find first unix time after 0 seconds, value deserialization error`, before the first PPS edge; the first frame sent, 1791897556, anchored the series and is its first second | the first frame decoded, 1791897780, anchored the series and is its first second; the three sent before it were not written |
| Each later decode | the previous + 1 (18) | the previous + 1 (15) |
| Each second written | one `unix_time` sent | one `unix_time` sent |
| Other warnings and errors | none | none |
| Samples counted | 2 000 128 | 1 653 760 |

- The PPK2's figures match A10's: 19 seconds of 100 rows, PPS periods within
  99 998 to 100 003 samples, 2 000 128 samples. A10's startup line was
  `Ignoring implausible first Unix time 134217727`, also before the first
  frame was sent: a decode that does not deserialize and one the gate rejects
  are the same startup case, and `docs/hardware-validation.md` now lists both.
- The PicoScope's figures match A8's at `-s 100`, over 16 seconds instead of
  56; its sample count equals A5's 20 s run.
- A first PPK2 run, started 26 s after the copy, against the rule above, is
  not counted: exit status 0, the same log names, 18 whole seconds of 100
  rows, its first frame after the first PPS edge failing to deserialize
  (`unable to find first unix time after 1 seconds`).
- The nodes are as they were found. On `custom-22` the container never
  stopped, the 2026-10-12 baseline capture differs only where expected (the
  PPK2's USB device number and `/dev/ttyACM*` times, the container's age, the
  user's own files), and GPIO17 read `ip pn | lo` before and after. On
  `wifi-sut-1`, GPIO17 is back to `ip pd | lo`, which `unix_time` had left
  `ip pn`; the PTP units stayed active and SLAVE.

Not run on hardware: `--power-only`, whose `turning off ppk2...` line the
default tier checks.

Outcome: each run logs under `Monitor` and names its own driver; V1 still
passes on `custom-22`, and the PicoScope's PPS/PTP run meets V2's criteria.

### A12 -- Bench check after the tech-debt fixes (2026-10-13)

Question: do the PPK2 and the PicoScope still meet V1's and V2's criteria after
the fixes of the tech-debt audit of S1-S14 (`9bee76c` to `add48e7`): the
driver's fixture length check, the sample-rate check before detection, and the
tests moved?

Bench: both nodes ran the tracked files of `add48e7`, the `picoscope_mso`
driver at `45f4cf4`; the copies hashed as the commit's, and each run of record
started at least two minutes after its copy. No container or service was
stopped.

- `custom-22`, as in A10: the PPK2 `E761E53F`, ampere-meter mode, Python
  3.12.13, the `monitoring-service` container's PTP. The rerun is reported
  below.
- `wifi-sut-1`, as in A8: the PS2206B MSO `13033/0024`, Python 3.12.15,
  picosdk 1.1, the host's PTP units, CH A on the sine generator. `PICO` is
  V2's (`--pico-range-mv 5000 --pico-shunt-ohm 1 --pico-gain 1`).

| Step | PPK2 (`custom-22`) | PicoScope (`wifi-sut-1`) |
|---|---|---|
| `--check` | `ok: ppk2/PPK2: serial E761E53F at /dev/ttyACM0` | `ok: picoscope/PicoScope 2206B MSO: serial 13033/0024` |
| PPS/PTP, `-t 20 -s 100 -V` | pass on the rerun, below | pass, below |
| `--no-pps-ptp`, `-t 10 -s 1000 -V` | exit status 0, 9497 rows, each 1000 us after the previous; no warning | exit status 0, 6018 rows, each 1000 us after the previous; no warning |
| Fixture tool (F1) | -- | `capture_fixture` 2 s on +/-5 V: 43 reads, 200 000 samples, read back whole; a copy 4 bytes short refused (`799996 bytes of samples, where its chunk_lengths (200000 samples) need 800000`) |

The PPS/PTP runs, against V1's and V2's criteria:

| Criterion | PPK2 (V1), the rerun | PicoScope (V2) |
|---|---|---|
| Exit status, PID file | 0, removed | 0, removed |
| Whole seconds written | 18, contiguous, 1791920503 to 1791920520 | 16, contiguous, 1791920708 to 1791920723 |
| Rows per second | 100 in each, on the 10 000 us grid, strictly increasing | 100 in each, on the 10 000 us grid, strictly increasing |
| Epoch | the first second 2 s after the run's start (1791920501) | the first second 11 s after the run's start (1791920697), as in A11 |
| PPS periods | the first, partial, 29 176 samples; then 19 of 99 997 to 100 003 | the first, partial, 44 824 samples; then 16 of 99 997 to 100 002, mean 100 000.438 |
| ADR 0005 gate | `unable to find first unix time after 1 seconds`, twice, before the anchor; 1791920503 anchored the series and is its first second | the first frame decoded, 1791920708, anchored the series and is its first second |
| Each later decode | the previous + 1 (18); the last, 1791920521, sent but not written | the previous + 1 (15) |
| Other warnings and errors | none | none |
| Samples counted | 2 000 128 | 1 653 760 |
| PTP during the run | ptp4l's rms 2.6 to 19.2 us, phc2sys's offsets up to 33.3 us | ptp4l's rms 6.9 to 19.9 us, phc2sys's offsets up to 34.1 us |

- **The first PPK2 run is not counted.** Exit status 0, 19 contiguous seconds
  of 100 rows, PPS periods of 99 997 to 100 003 samples, but mid-run the frame
  of 1791920364 did not deserialize (`1791920364 <- corrected value:
  deserialize error`), a failure line of V1. The increment-only rule (ADR 0009)
  wrote that second under its right epoch. Around it ptp4l's rms read 9.6 to
  16.0 us and phc2sys's offsets -36.5 to +28.5 us: no PTP step. Nothing the
  audit changed is on that path (the `unix_time` sender, the decoders, the
  collector, the PPK2 adapter and driver). **Maintainer decision
  (2026-10-13):** rerun once; the rerun passed.
- The PPK2's figures match A11's but for the rerun's two startup frames that
  did not deserialize, which leave 18 whole seconds instead of 19 (A11's
  uncounted first run did the same). The PicoScope's match A11's, sample count
  included.
- The nodes are as they were found. On `custom-22` the container never
  stopped, the 2026-10-12 baseline capture differs only where expected (the
  PPK2's USB device number and `/dev/ttyACM*` times, the container's age, the
  user's own files), and GPIO17 read `ip pn | lo` before and after. On
  `wifi-sut-1`, GPIO17 is back to `ip pd | lo`, which `unix_time` had left
  `ip pn`; the PTP units stayed active and SLAVE.

Outcome: V1 passes on `custom-22` on the rerun, and the PicoScope meets V2's
criteria; the tech-debt fixes leave both drivers' acquisitions unchanged.

### A13 -- The PicoScope in the Docker image (2026-10-13)

Question: does the containerized service run the PicoScope as the bare-metal
one does (A6, A9)? Section 5 deferred it: the image installed the PPK2 driver
only, so a PicoScope `start` was answered `ok`, then failed in the service's
log.

Change (`70f7e52`, `65c43fd`, `8d1c6f1`):

- `docker/Dockerfile` takes a `DRIVERS` build argument, default `ppk2`, and
  passes it to `install.sh`. With `picoscope`, the build adds Pico's apt
  repository (`https://labs.picotech.com/picoscope7/debian/`, its armored key
  under `signed-by`), installs `libps2000a`, then runs `ldconfig`: the
  package's install script runs it before adding `/opt/picoscope/lib` to the
  loader's configuration (question B), and picosdk finds the library through
  the cache. In the image the script finds no `udevadm`, writes no udev rule
  and warns; none is needed there, the service running as root.
- `docker/docker-compose.yml` passes the environment's `DRIVERS` to the build.
- Both compose files listed the PPK2's `/dev/ttyACM0` among their devices, so
  the container could not start on a host without a PPK2. `privileged`
  already grants every device present at the start; the list moves into the
  commented minimal alternative, with the cgroup rule the PicoScope needs
  there (`c 189:* rmw`), and `/dev/bus/usb` is mounted from the host.
- `install-docker.sh` takes `DRIVERS` (default `ppk2`), refuses an unknown
  driver before any change, fetches the selected drivers' submodules through
  a `DRIVER_SUBMODULE` map of its own, and exports `DRIVERS` for the build.

**Maintainer decisions (2026-10-13):**

- The image's drivers are a build argument, `ppk2` by default; the PicoScope
  is opt-in. The default image is unchanged and carries nothing of Pico's; an
  image built with the PicoScope holds `libps2000a`, so it is built on the
  node that runs it and never published (section 3).
- `/dev/bus/usb` is mounted, so that a unit plugged in or re-enumerated after
  the start, under a new device number, stays reachable; the hard device list
  goes into the commented alternative.
- On `wifi-sut-1`, whose host units own PTP, the bench stops them while the
  container runs its own, and restores them afterwards.
- The bench builds on `wifi-sut-1` and removes every image it built there.

Tests: `tests/test_install_docker_sh.py` sources `install-docker.sh` with its
commands replaced by stub scripts: its map against the registry, the
submodules fetched for `ppk2`, `picoscope` and both, the `DRIVERS` the build
receives (the docker stub, a separate process, sees only an exported value),
and an unknown driver refused before any command. Default tier: 889 passed, 26
skipped (`uv run --extra ppk2 pytest`); CI's environment, with the `picoscope`
extra: 927 passed, 20 skipped. Removing the export, the submodule selection or
the refusal from the script fails 1, 3 and 7 of its 14 tests.

Bench: `wifi-sut-1`, the PS2206B MSO `13033/0024` (USB device 005 throughout),
CH A on the sine generator (question A), A7's wiring. Docker 20.10.24 (no
Compose, no buildx: the classic builder, and `docker run` with the deploy
compose file's settings). The tracked files of `8d1c6f1`, the `picoscope_mso`
driver at `45f4cf4`; the copy hashed as the commit's. The unchanged clients
and checks from A6 and A9 used loopback endpoints.

- Builds: `--build-arg DRIVERS=ppk2,picoscope` in 3 min (702 MB, Python
  3.12.15, picosdk 1.1, numpy 2.5.4, gpiozero 2.0.1, lgpio 0.2.2.0, pyserial
  3.5, `libps2000a` 2.2.158-5r6596); the default in 36 s from the cached base
  layer (638 MB).
- Entrypoint bypassed, the host's PTP untouched: in the PicoScope image,
  `ldconfig -p` lists `libps2000a.so.2` under `/opt/picoscope/lib`,
  `--list-drivers` reports both drivers usable, and `--check` gives `ok:
  picoscope/PicoScope 2206B MSO: serial 13033/0024`, `MaximumValue 32512`, in
  11 s. The same `--check` passes `--privileged` without the mount, and
  without `--privileged` with the mount and `--device-cgroup-rule 'c 189:*
  rmw'`; with the mount alone, `device_not_found`. In the default image,
  `--list-drivers`: `picoscope: not usable: error[driver_dependency_missing]:
  ... Python module 'picosdk' is missing`, the checkout holding the
  submodule (an `install-docker.sh` clone would not).
- The container: the host units stopped, `docker run -d --network host --init
  --privileged -v /dev/bus/usb:/dev/bus/usb -e PTP_IFACE=eth0`, the endpoints
  on the loopback. ptp4l SLAVE 8 s after the start, the PPS re-armed 1 s
  later; the runs began 2 min after.

`pps_ptp` false, A6's sequence:

| Step | A6, bare metal | The container |
|---|---|---|
| Refused with `invalid_params` (`power_only` with `picoscope`, no transfer function, a `voltage`, `source_meter`, `pico_gain` without a driver, `ppk3`) | in about 1 ms, idle, nothing spawned | the same, 1 ms each |
| `pico_range_mv` 3000 | `invalid_configuration`, naming the model and its ranges; idle after 6.0 s | the same; idle after 8.5 s |
| `"device": "NOPE/0000"` | `device_not_found`, naming the connected unit; 6.0 s | the same; 6.5 s |
| No `driver` | an existing client's argv, then `device_not_found` for the `ppk2`; 3.5 s | the same; 4.0 s |
| `-t 20 -s 1000`, naming the unit | first line 10.0 s after `start`, idle at 27.0 s; 16 038 rows, 1000 in each of 15 whole seconds, 1 ms apart | first line 10.4 s, idle at 27.0 s; 16 038 rows, 1000 in each of 16 whole seconds, 1 ms apart; values 49.0 to 68.2 mV (0.1 to 99.9 %), the sine's offset |
| Full rate, stopped 15 s after the first line | `already_running` meanwhile, `stop` graceful in 0.51 s; 100 000 rows in each of 14 whole seconds, 10 us apart; the sine at 999.99 Hz, 2399 mV; phase steps 0.037 samples at most | the same replies, `stop` graceful in 0.51 s, `data_lag_s` 0.028 s; 1 516 208 rows, 100 000 in each of 14 whole seconds; the sine at 999.995 Hz, an amplitude of 2395 mV per 1000-sample window (2390 to 2407), an offset of 55 mV; phase steps 0.035 samples at most |

- The full-rate rows step by 10 us, and by 9 or 11 us 86 363 times each:
  every timestamp is the first plus `i` times 10 us, plus 0 or 1 us. That is
  the float rounding V1 describes for `--no-pps-ptp` (999 or 1001 us at
  `-s 1000`, `docs/hardware-validation.md`), which depends on the start's
  fraction of a second; A6's run had none. The phase check shows no sample
  missing.
- No `process.pid` was left in the container's `/opt/monitoring` (A6's client
  checks the host's checkout, so the container was checked directly).

`pps_ptp` true, A9's session (`-t 20 -s 1000`, `verbose`, naming the unit):

| Criterion | A9, bare metal | The container |
|---|---|---|
| The reply | `ok` in 6 ms, the argv without `--no-pps-ptp` | `ok` in 3 ms, the same argv |
| Timing | first data 11.3 s after `start`, idle at 27.0 s | first data 11.4 s, idle at 27.0 s |
| Rows | 16 000: 16 contiguous whole seconds of 1000, on the 1000 us grid | the same |
| PPS periods | 16, 99 998 to 100 001 samples | 16, 99 999 to 100 002, mean 100 000.438 |
| ADR 0005 gate | the first frame anchored, the first second | the same |
| Later decodes | the previous + 1 | the previous + 1 (15) |
| Each second written | one `unix_time` sent | the same |
| Warnings and errors | none | none |
| `data_lag_s` | 0.19 to 0.27 s | 0.19 to 0.28 s |

- The container's PTP during the session: ptp4l's rms 10.6 to 30.5 us,
  phc2sys's offsets up to 62.5 us, above the host units' figures (A12: 19.9
  and 34.1 us), five minutes after the container's start; the structure
  criteria hold.
- `docker stop` took 0.3 s, the service logging `shutting down`, exit status
  0.

Restore: the host units started again, SLAVE in 11 s, then `systemctl restart
pps-enable`; 2 min later a bare-metal `PICO -t 20 -s 100 -V` wrote 15
contiguous seconds of 100 rows, PPS periods 99 997 to 100 002, its first
frame after the first edge not deserializing (the startup case of A11). GPIO17
back to `ip pd | lo`, which `unix_time` in the container had left `ip pn`.
Every image the bench built or pulled is removed: the Docker store holds the
`fluent-bit` image and container alone, as before, with no build cache; the
recorded state before and after differs only in its time.

Not run: a replug while the container runs (the mount's purpose), which needs
someone at the bench; `install-docker.sh` itself, which needs Docker Compose
(`wifi-sut-1` has none); the PPK2 through the new image, the default build's
`install.sh` step being the one it had.

Outcome: built with `DRIVERS=ppk2,picoscope`, the containerized service runs
the PicoScope as the bare-metal one does, with `pps_ptp` false and true; the
default image is unchanged.

### A14 -- `install-docker.sh` with the PicoScope, end to end (2026-10-13)

Question: does `install-docker.sh` with `DRIVERS=ppk2,picoscope` deploy, from
a clone, the containerized service A13 validated through `docker build` and
`docker run`? A13 left untested the clone with the selected drivers'
submodules, Compose passing `DRIVERS` to the build (`${DRIVERS:-ppk2}` in
`docker/docker-compose.yml`), the deploy compose file's container,
`STOP_HOST_PTP=1`, the removal of the temporary clone, and `docker/README.md`'s
"re-running the script is idempotent".

Correction to A13: `wifi-sut-1` has had Debian's `docker-compose` 1.29.2 since
2026-10-09 (`apt install docker-compose`, which brought `docker.io`), so
A13's "no Compose", and its reason for not running the script, were wrong.
`install-docker.sh`'s `ensure_compose` takes that command when
`docker compose` is missing.

No code changed. Bench: `wifi-sut-1`, the PS2206B MSO `13033/0024` (USB
device 005 throughout), CH A on the sine generator (question A), A7's wiring;
Docker 20.10.24 (Debian's `docker.io`), no buildx.

- The testbed cannot clone the forge, so its three repositories became bare
  mirrors there, filled from git bundles: `main`
  and `feat/multi-driver` at `e70d4b2`, and each driver's `main`, at the
  commits `e70d4b2` pins (`ppk2` `de5501f`, `picoscope_mso` `45f4cf4`). The
  relative submodule URLs resolve beside the mirror. The script came from the
  mirror, identical to the commit's.
- git 2.39 refuses `file://` for submodules (`protocol.file.allow` defaults to
  `user` since 2.38.1): `transport 'file' not allowed`. The runs allowed it
  through the environment only, `GIT_CONFIG_COUNT=1
  GIT_CONFIG_KEY_0=protocol.file.allow GIT_CONFIG_VALUE_0=always`; a clone of
  the forge over HTTPS does not need it. A clone as root checked the mirror
  before the runs.
- Both runs, non-interactive: `sudo -n env DRIVERS=ppk2,picoscope
  STOP_HOST_PTP=1 REPO_URL=file://<mirror>/monitoring.git
  REPO_REF=feat/multi-driver <the git variables> ./install-docker.sh`. Run 1
  with `docker-compose` 1.29.2, the host units running. Run 2 over run 1's
  deployment, with the Compose v5.6.0 plugin added (its release's static
  binary, checksum verified, in `/usr/local/lib/docker/cli-plugins/`), which
  `ensure_compose` prefers.

| Criterion | Run 1, `docker-compose` 1.29.2 | Run 2, Compose v5.6.0 |
|---|---|---|
| The script | exit 0 in 188 s; `Drivers: ppk2,picoscope`, `Using compose command: docker-compose` | exit 0 in 60 s; `Using compose command: docker compose` |
| Host PTP units | the three stopped (`STOP_HOST_PTP=1`), still enabled | already stopped, no warning |
| Clone | `feat/multi-driver`, `picoscope_mso` and `ppk2` at the pinned commits; removed afterwards | the same |
| Build | `DRIVERS` reached it: `install.sh` logs `Drivers: ppk2,picoscope` and `libps2000a` is installed; 702 MB | Compose's `buildx Docker CLI plugin not found: falling back to the classic builder`; the layers before `COPY` from the cache, the rest rebuilt from the new clone |
| Container | one `monitoring-service`, as the deploy file sets it: privileged, host network, init, `/dev/bus/usb` mounted, `unless-stopped`, project `monitoring`; the endpoints on `0.0.0.0:9000` and `9001`; the deployed file identical to `docker/docker-compose.deploy.yml` | recreated on the new image, still one, no name collision |
| PTP in the container | ptp4l SLAVE, then `ptp4l is SLAVE; re-arming PPS` | SLAVE 10 s after the container's creation, the PPS re-armed 1 s later |
| `--list-drivers`, `--check` (`docker exec`) | both usable; `ok: picoscope/PicoScope 2206B MSO: serial 13033/0024` in 6 s | the same, in 7 s |
| A6's sequence, `pps_ptp` false | as A13, below | not run |
| A9's session, `pps_ptp` true | as A13, below | as A13, below |
| `down` through the deploy file | - | the container removed in 0.8 s |

A6's sequence, run 1:

| Step | A13, the container | Run 1 |
|---|---|---|
| Refused with `invalid_params` | 1 ms each | the same |
| `pico_range_mv` 3000 | `invalid_configuration`; idle after 8.5 s | the same; 6.5 s |
| `"device": "NOPE/0000"` | `device_not_found`, naming the connected unit; 6.5 s | the same; 6.5 s |
| No `driver` | `device_not_found` for the `ppk2`; 4.0 s | the same; 4.0 s |
| `-t 20 -s 1000`, naming the unit | first line 10.4 s, idle at 27.0 s; 16 038 rows, 1 ms apart | first line 10.4 s, idle at 27.0 s; 16 038 rows, 1000 in each of 15 whole seconds, 1 ms apart |
| Full rate, stopped 15 s after the first line | `stop` graceful in 0.51 s, `data_lag_s` 0.028 s; 100 000 rows in each of 14 whole seconds; the sine at 999.995 Hz, 2395 mV; phase steps 0.035 samples at most | `already_running` meanwhile, `stop` graceful in 0.50 s, `data_lag_s` 0.032 s; 1 511 344 rows, 100 000 in each of 14 whole seconds; the sine at 999.987 Hz, 2396 mV per 1000-sample window (2389 to 2407), an offset of 69 mV; phase steps 0.033 samples at most |

A9's session (`-t 20 -s 1000`, `verbose`, naming the unit):

| Criterion | A13, the container | Run 1 | Run 2 |
|---|---|---|---|
| The reply | `ok` in 3 ms, the argv without `--no-pps-ptp` | `ok` in 2 ms, the same argv | `ok` in 3 ms, the same argv |
| Timing | first data 11.4 s, idle at 27.0 s | 11.2 s, 27.0 s | 11.2 s, 27.0 s |
| Rows | 16 000: 16 contiguous whole seconds of 1000, on the 1000 us grid | the same | the same |
| PPS periods | 16, 99 999 to 100 002 | 16, 99 997 to 100 002 | 16, 99 997 to 100 002 |
| ADR 0005 gate, later decodes | the first frame anchored, then the previous + 1 | the same | the same |
| Each second written | one `unix_time` sent | the same | the same |
| Warnings and errors | none | none | none |
| `data_lag_s` | 0.19 to 0.28 s | 0.18 to 0.28 s | 0.18 to 0.27 s |
| ptp4l rms, phc2sys offsets | 10.6 to 30.5 us, up to 62.5 us | 11.3 to 24.0 us, up to 35.5 us | 10.3 to 20.3 us, up to 40.8 us |

- No session left a `process.pid` in the container's `/opt/monitoring`.
- Neither Compose created a network (host network) or `/root/.docker`.
- Run 2 left run 1's image untagged (702 MB); `docker image prune`
  reclaims it.
- The script logs `Starting the service (docker compose up -d)` whichever
  command it runs.

Restore: run 2's `down`; the images the runs built or pulled removed, run 1's
included, so the Docker store holds the `fluent-bit` image and container
alone, with no build cache, and the same networks and volumes as before. The
Compose plugin and its directories removed, `/opt/monitoring-docker` removed;
`docker-compose` 1.29.2 left installed, as found. The host units started
again, SLAVE in 10 s, then `systemctl restart pps-enable`; 2 min later a
bare-metal `PICO -t 20 -s 100 -V` wrote 16 contiguous seconds of 100 rows,
PPS periods 99 996 to 100 003, no warning. GPIO17 back to `ip pd | lo`. The
recorded state before and after differs only in its time and the restarted
PTP processes' PIDs.

Not run: a replug while the container runs, which needs someone at the bench;
the script's Docker installation (`get.docker.com`), Docker being present;
the default `DRIVERS`; the interactive `[Y/n]` prompt.

Outcome: `install-docker.sh` with `DRIVERS=ppk2,picoscope` deploys the
PicoScope service end to end, with Debian's `docker-compose` 1.29.2 and with
Compose v5.6.0 without buildx; the deployed service meets A13's criteria, and
a rerun replaces the container.

### A15 -- Both drivers' services through SSH tunnels (2026-10-14)

Question: does the service, deployed bare metal on a PPK2 bench and on the
PicoScope bench, serve a client on another network the way monitoring-viz
will reach it, through SSH tunnels to endpoints on the nodes' loopback, and do
its PPS/PTP sessions meet the timestamp criteria with both drivers?

No code changed. Both nodes ran `feat/multi-driver` at `6d77d3c`, their copies
checked against the commit's tracked files by SHA-256 (211 files, CSVs
aside). On each, `setsid .venv/bin/python -m service.server` with
`MONITORING_CONTROL_ADDR=127.0.0.1:9000` and
`MONITORING_DATA_ADDR=127.0.0.1:9001`. The deployment is temporary: it serves
monitoring-viz until the maintainer ends that test, and does not survive a
reboot.

- `custom-22`: a Raspberry Pi Compute Module 4 Rev 1.1 by its device tree, as
  is `custom-23`; Debian 13, kernel 6.18.34+rpt-rpi-v8, Python 3.12.13, the
  PPK2 `E761E53F` in ampere-meter wiring. Its `monitoring-service` container
  stopped (kept), PTP moved to the host: Debian's linuxptp 4.2, the
  container's `testptp` copied to `/opt/monitoring/bin`, the repository's
  three units.
- `wifi-sut-1`: A9's bench (the PS2206B MSO `13033/0024`, CH A on the sine
  generator, the host units with linuxptp 3.1.1), kernel 6.12.109+rpt-rpi-v8,
  Python 3.12.15, picosdk 1.1, `libps2000a` 2.2.158.
- The client: the dev PC, on a network that reaches neither node.
  `custom-22`'s name does not resolve there, and its address answers neither
  TCP (including port 22) nor ICMP. One SSH tunnel per node, each through
  a jump host: `ssh -N -L 19000:127.0.0.1:9000 -L 19001:127.0.0.1:9001` to
  `custom-22`, and `-L 29000:... -L 29001:...` to `wifi-sut-1`.
  `service/client_example.py`, with `verbose` added to its `start` (it has no
  option for it), `--time 20 --samples 1000`, PPS/PTP.

**linuxptp 4.x on these PHYs.** With linuxptp 4.2, `ptp4l-client.service`
never reaches SLAVE: each Delay_Req ends in `timed out while polling for tx
timestamp`, then `UNCALIBRATED to FAULTY on FAULT_DETECTED`, in a loop;
`--tx_timestamp_timeout 100` changes nothing. linuxptp 4.x sends PTP 2.1
messages by default; with `--ptp_minor_version=0`, which the grandmaster
runs, ptp4l was SLAVE in 9 to 11 s, rms 10 to 18 us. A 2.1 Delay_Req's
transmit timestamp never arrives on the BCM54210PE. linuxptp 3.1.1 sends 2.0
and refuses the option (`unrecognized option '--ptp_minor_version=0'`), so
`wifi-sut-1` and the Bookworm image, both on 3.1.1, are unaffected. Support
for hosts installing linuxptp 4.x was still open. This deployment adds the
option through a drop-in, `/etc/systemd/system/ptp4l-client.service.d/`, the
unit file staying the repository's.

| Criterion | `custom-22`, PPK2 | `wifi-sut-1`, PicoScope |
|---|---|---|
| `ping`, `status` through the tunnel | `ok`, `idle` | `ok`, `idle` |
| The reply's argv | `-t 20 -m ampere_meter -v 5000 -s 1000 -V --output-addr ...`: no `--driver`, no `--no-pps-ptp` | `--driver picoscope --device 13033/0024 -t 20 -m ampere_meter -s 1000 -V --pico-range-mv 5000 --pico-shunt-ohm 1.0 --pico-gain 1.0 --output-addr ...` |
| Session | exit 0, 20.8 s after `start` | exit 0, 26.7 s after `start` (A9: idle at 27.0 s) |
| Rows | 18 000: 18 contiguous whole seconds of 1000, on the 1000 us grid, strictly increasing | 15 000: 15 such seconds |
| Epoch | the first second 2 s after the run's start | 11 s after it |
| PPS periods | the first, partial, 23 515; then 19 of 99 998 to 100 003 | the first, before the first second written, 99 522; then 15 of 99 997 to 100 002 |
| ADR 0005 gate, later decodes | `Ignoring implausible first Unix time` and `unable to find first unix time` at startup; the next frame anchored; then the previous + 1 | `unable to find first unix time` at startup; then as `custom-22` |
| Other warnings and errors | none | none |
| Samples counted | 2 000 128, as A10 | - |
| Values | 0.0012 to 97.65 mA, the DUT | 57.0 to 83.2 mA: CH A's offset, the 1 kHz sine averaged out at 1000 S/s |
| ptp4l rms, phc2sys offsets | 4.9 to 22.5 us, -37.5 to +32.6 us | 7.9 to 23.3 us, -45.6 to +38.2 us |
| `process.pid` afterwards | none | none |

Not run: full rate through the tunnels (the PPK2 nodes' 100 Mb/s links carry
PTP too), `pps_ptp` false, `custom-23` (left untouched). *`wifi-sut-1` at
10 kS/s and full rate through its tunnel: addendum A16. `custom-22` on
`17e84e7`, with the hold, since 2026-10-19: addendum A23.*

Outcome: both drivers' services, reached through SSH tunnels from another
network, pass the PPS/PTP timestamp criteria at 1000 S/s. A host with
linuxptp 4.x needs `--ptp_minor_version=0` on these PHYs.

### A16 -- The PicoScope at 10 kS/s and full rate through the tunnel (2026-10-14)

Question: A15 ran at 1000 S/s, where each row averages 1 ms, one period of
CH A's 1 kHz sine, so the rows read its offset; monitoring-viz found the same.
Does `wifi-sut-1`'s service, through its SSH tunnel, stream 10 kS/s and full
rate in real time, meet V2's timestamp criteria at both rates, and show CH A's
signal in the rows?

No code changed. A15's deployment, still running: the service from
`6d77d3c`, its copy checked again against the commit's tracked files (211
files identical by SHA-256), reached through A15's tunnel. The client:
`service/client_example.py` on the dev PC, `verbose` added to its `start` as
in A15. Its output went through a script recording when each second's rows
arrived; a second control connection polled `status` every 0.5 s for
`data_lag_s`. Each `start`: `driver` `picoscope`, `device` `13033/0024`,
`pps_ptp` true, `pico_range_mv` 5000, `pico_shunt_ohm` 1, `pico_gain` 1,
`verbose` true. Three sessions in sequence, the reply's argv as A15's but for
`-t` and `-s`.

CH A: the maintainer had replaced the 1 kHz sine with a triangle of about
2 Hz, about 4.7 V peak to peak, on the same generator (confirmed against its
settings, 2026-10-14).

| Criterion | 10 kS/s, `time` 30 | 100 kS/s, `time` 30 | 100 kS/s, `time` 120 |
|---|---|---|---|
| Session | exit 0; `idle` 36.8 s after the client's start | exit 0; 37.2 s | exit 0; 127.4 s |
| First data; the first second written | 11.7 s after the start; begins 10.3 s after it | 11.9 s; 10.2 s | 11.9 s; 10.3 s |
| Rows | 260 000: 26 contiguous whole seconds of 10 000, on the 100 us grid | 2 599 991: 26 contiguous seconds, 20 of 100 000, 4 of 99 999, 1 of 99 998, 1 of 99 997, on the 10 us grid | 11 599 942: 116 contiguous seconds, 87 of 100 000, 9 of 99 999, 12 of 99 998, 7 of 99 997, 1 of 99 996, on the 10 us grid |
| Timestamps | strictly increasing | strictly increasing | strictly increasing |
| PPS periods | the first, partial, 41 868; then 26 of 99 996 to 100 002 | 26 725; then 26 of 99 997 to 100 003 | 39 784; then 116 of 99 996 to 100 003 |
| ADR 0005 gate, later decodes | the first frame anchored the series and is its first second; then the previous + 1 | as at 10 kS/s | as at 10 kS/s |
| Other warnings and errors | none | `not enough samples` for the partial second before the first PPS edge (A8) | as at 100 kS/s, 30 s |
| `data_lag_s` | 0.30 to 0.40 s; median of the first ten polls 0.339, of the last ten 0.341 | 0.48 to 1.33 s; 0.535, 0.526 | 0.46 to 1.39 s; 0.542, 0.509 |
| Each second's last row on the dev PC, after the second's end | 0.32 to 0.44 s, median 0.36 | 0.62 to 1.30 s, median 0.71 | 0.60 to 1.47 s, median 0.67 |
| Through the tunnel | 0.31 MB/s | 3.13 MB/s | 3.02 MB/s, 348 MB |
| Service's resident memory, before and after | 22.1, 21.9 MiB | 21.9, 22.5 MiB | 22.5, 22.4 MiB |
| CH A | a 2.0000 Hz triangle; -2317 to +2447 mV; each second's mean 63 to 67 mV | 2.0000 Hz; -2382 to +2522 mV; 51 to 56 mV | 2.0000 Hz over 116 s; -2382 to +2522 mV; 47 to 53 mV |
| ptp4l rms, phc2sys offsets | 6.5 to 24.9 us, -52.4 to +27.4 us | 2.4 to 18.5 us, -32.3 to +33.9 us | 3.7 to 27.0 us, -43.5 to +34.2 us |
| `process.pid` afterwards | none | none | none |

- **Real time.** Each session went idle 6.8 to 7.4 s after its `time`,
  the 120 s one included: the unit's 3.5 s open, the first PPS edge and
  frame, then the last block. The lag at the end of each run equals its lag
  at the start, at both rates: no backlog builds over 120 s at full rate, and
  the service's memory does not grow, which it would if its unbounded write
  buffer held data the tunnel could not carry.
- **The spread of `data_lag_s` at full rate.** It is measured on the last
  line of the newest chunk forwarded. The PPS/PTP collector writes each second
  as one block once the next PPS edge has arrived (A9: 0.19 to 0.27 s at
  1000 S/s); a poll that falls early in a block of 100 000 rows reads that
  row's lag, up to 1.4 s. The rows' arrival times on the dev PC show the same
  spread; its clock was within 0.6 ms of the node's, measured over SSH.
- **CH A.** The frequency comes from the rows' timestamps, which follow the
  PPS; the odd harmonics, 0.113, 0.039 and 0.021 of the fundamental, are a
  triangle's 1/9, 1/25 and 1/49. sqrt(3) times the standard deviation gives an
  amplitude of 2.35 to 2.36 V at both rates: a 0.1 ms mean loses nothing at
  2 Hz. The 1 kHz sine's predicted shape at 10 kS/s (10 rows per period, its
  swing 1.6 % lower) was therefore not checked.
- The rows from both 30 s runs were gzipped.

Not run: the PPK2 at 10 kS/s or full rate through its tunnel (`custom-22` left
untouched), the 1 kHz sine at 10 kS/s.

Outcome: through its SSH tunnel, the PicoScope's service streams 10 kS/s and
full rate (about 3 MB/s) in real time over 120 s, and its PPS/PTP sessions
meet V2's timestamp criteria at both rates.

### A17 -- The current sensor on CH A, first session (2026-10-14)

Question: with CH A on the nominal current sensor (a 0.025 ohm shunt and an
op-amp subtractor with a gain of 12: 0.3 V per ampere, question A), does
`wifi-sut-1`'s service, through its SSH tunnel, still meet V2's timestamp
criteria, and does it read the DUT's current?

No code changed. A15's deployment, its service relaunched at 15:07:51 from
the same copy (`6d77d3c`; the files changed since, up to `22c015f`, are
documentation, installers, tests and the driver's README), after
`sudo systemctl restart pps-enable` with ptp4l SLAVE. The client and tools are
A16's. Each `start`: `driver` `picoscope`, `device` `13033/0024`, `pps_ptp`
true, `verbose` true, and either the nominal transfer function
(`pico_range_mv` 1000, `pico_shunt_ohm` 0.025, `pico_gain` 12: rows in mA)
or, to read the sensor's output itself, a shunt of 1 and a gain of 1 (rows in
CH A's mV).

The bench (maintainer, 2026-10-14): the DUT is a PCIe WiFi adapter in a
LattePanda Mu, through a PCIe adapter with its own supply, so the DUT has two
supplies, and nothing on the bench is earthed. The shunt sits on the
adapter's 3.3 V rail (high side). The subtractor, on a breadboard, runs on
+5 V from the Pi and -5 V from an ICL7660A inverter. The maintainer expects
peaks of 0.6 to 3 A, so the range stays 1000 mV (+/-3.33 A, about 26 mA per
ADC step).

**Timestamps.** Four sessions at the nominal transfer function, 1000 S/s,
`time` 30 (R1, R1b, R1c and z1 below), whatever CH A carried:

- exit 0 each, `idle` 6.8 to 7.0 s after the `time`;
- 25 or 26 contiguous whole seconds of exactly 1000 rows, on the 1000 us
  grid, strictly increasing;
- PPS periods 99 997 to 100 003 after the first, partial one;
- the first frame anchored the series (in R1 the ADR 0005 gate ignored an
  implausible first frame and the next one anchored), each later decode the
  previous + 1;
- `data_lag_s` 0.14 to 0.27 s, flat; ptp4l rms 1.3 to 24.0 us.

**CH A.** "1/1" is a shunt of 1 and a gain of 1; a DC level is the mean over
whole 20 ms periods, which cancels 50 Hz and its harmonics when nothing clips.

| Run | Time | Range, transfer function, rate | Bench | CH A |
|---|---|---|---|---|
| R1 | 15:08 | 1000 mV, nominal, 1000 S/s | as found | mean 9.4 mA; 1 ms rows 1.2 to 19.0 mA; no over-range |
| R3 | 15:17 | 1000 mV, nominal, 100 kS/s | changed after R1 (not recorded) | over range in 569 blocks: 99 % of the samples at full scale, 62 % at +, 37 % at -; 50 Hz |
| d1 | 16:11 | 20 V, 1/1, 10 kS/s | as R3 | -1663 to +2056 mV; 50, 150, 100 Hz |
| R1b | 16:20 | 1000 mV, nominal, 1000 S/s | as R3 | over range in 570 blocks; 1 ms rows -3.09 to +3.30 A; each second's mean about -417 mA |
| R1c | 16:22 | as R1b | a wire from the LattePanda's GND to the sensor's | as R1b: 568 blocks, about -427 mA |
| d2 | 16:30 | 5 V, 1/1, 10 kS/s | DUT on | -1233 to +1387 mV, std 563 mV; DC -120.8 mV |
| d3 | 16:42 | as d2 | DUT off, both supplies plugged in | -1242 to +1247 mV, std 563 mV; 50 Hz 597 mV, 150 Hz 249 mV; DC -152.6 mV |
| d4 | 16:50 | as d2 | both supplies unplugged | std 11.7 mV; 50 Hz 5.1 mV; DC +13.2 mV |
| z1 | 16:52 | 1000 mV, nominal, 1000 S/s | as d4 | mean 38.4 mA, each second 37.3 to 39.4 mA; 1 ms rows std 17.7 mA; no over-range |
| d5 | 17:00 | as d2 | DUT off, the LattePanda's supply only | DC +4053 mV, peaks capped near +4.49 V; std 340 mV; 50 Hz 378 mV |
| d6 | 17:04 | as d2 | DUT off, the PCIe adapter's supply only | DC -3505 mV; std 21.8 mV; no 50 Hz |
| d7 | 17:44 | as d2 | grounds rewired (continuity had failed, fixed) | DC -3479 mV; std 21.7 mV; 50 Hz under 7 mV |

- **The software reads CH A as it is.** At the nominal transfer function,
  every full-rate value of R3 is a whole number of ADC counts at
  1000 mV / 32 512 / 0.3 V/A = 0.10253 mA (within 0.0005 count), and z1's
  38.4 mA agrees with d4 converted by hand (13.2 mV / 0.3 = 44 mA) within the
  two ranges' offsets. The 50 Hz and the negative readings are on CH A before
  any conversion: d1 to d7 read the sensor's output in mV, and R1, through
  the same service at the same settings, showed neither. The `picoscope`
  branch also runs CH A with DC coupling (on +/-5 V), converts each sample
  the same way, keeps the sign and filters nothing; with its hard-coded
  1 ohm and gain of 1, d2's signal would read +/-1.3 "A", unclipped.
  monitoring-viz showed the same clipping and negative values (maintainer).
- **The 50 Hz came with the LattePanda's supply.** Present whenever it was
  plugged in (d2, d3, d5), the DUT on or off alike, absent without it (d4,
  d6), and gone once the grounds were rewired (d7). Twice per period, with
  opposite signs, a step of about 1.1 V decays over 3 to 4 ms, with a strong
  150 Hz: a voltage step coupled through a capacitance, as from an unearthed
  switching supply.
- **The subtractor leaves its linear range.** Each DUT supply alone drives it
  to one side (d5 toward +5 V, d6 toward -5 V); both together nearly cancel
  (d3), so d3's -152.6 mV is no zero, and d2 - d3 (+31.8 mV, 106 mA) no
  current. After the rewiring, with the DUT off, the output sits at -3.48 V
  (d7): a voltage, -11.6 A at 0.3 V/A. The maintainer suspects a wiring error
  on the breadboard. Debugging was left for the next session.
- A 4.5 kHz component, 16 to 19 mV, shows whenever the 50 Hz does not (d6,
  d7; 1 mV in d4): from the measurement side, probably the ICL7660A.

**Full rate through the tunnel (R3).** The tunnel carried 1.47 MB/s, against
3.1 MB/s in A16, so the client fell behind by 1.1 s every second while the
node's `data_lag_s` stayed at 0.5 s. `status` turned `idle` 11 s before the
last rows reached the client, and `client_example` stopped at its first
0.5 s gap in the data with about 8 s of rows still in transit: 18 contiguous
seconds of the 26 decoded (PPS 99 998 to 100 002), the last one cut at
19 500 rows. At the time, the report took `idle` to mean the service had
written its buffers out. A consumer behind a slow link could still have
rows to read. *ADR 0018 corrects this: `idle` said only that the run's process
had exited, and most of the tail was still in the service's write buffer.
A run now ends with its stream, and its row count tells a consumer when it
has every row.*

Not run: R2 (10 kS/s) and the DUT's current itself, the sensor first;
full rate through the tunnel at A16's throughput.

Outcome: with CH A on the sensor, the PPS/PTP sessions through the tunnel
meet V2's timestamp criteria at 1000 S/s. The current is not validated: the
sensor's output followed the floating, unearthed DUT supplies, and with the
grounds joined it saturates at -3.48 V with the DUT off. The breadboard is
debugged next.

### A19 -- A PPK2 on `wifi-sut-1`: the WiFi card's real consumption (2026-10-15)

(A18 is reserved for the PicoScope session of the same morning, still to be
recorded.)

Question: with a PPK2 in ampere-meter wiring in place of the PicoScope and its
sensor, does `wifi-sut-1`'s service read the WiFi card's current with valid
PPS/PTP timestamps through its tunnel, and what does the card draw?

No code changed. At about 16:00 the maintainer unplugged the PicoScope and
the breadboard sensor and wired a PPK2 (driver serial `FC637F17`, USB serial
`FC637F17E497`) across the measurement jumper of the card's PCIe devkit
board, which has its own supply: the card (Laird Sona IF573, BCM55560,
`brcmfmac`, in a LattePanda Mu) takes its 3.3 V through the PPK2. D0 takes the
PPS through the NE555 (A7), D1 GPIO17. Every session ran `ampere_meter`, with
`device` `FC637F17` and `pps_ptp` true. The service was A15's deployment
(copy `6d77d3c`): PID 44581, then, after the maintainer rebooted the node at
17:35, relaunched at 17:36:16 once ptp4l was SLAVE and the PPS re-armed
(`sudo systemctl restart pps-enable`). Clients: `client_example` through the
tunnel (`verbose` true), or monitoring-viz configured for the PPK2 (no
`driver`, `device` `FC637F17`, `ampere_meter`; argv
`--device FC637F17 -m ampere_meter -v 3300 -s 1000`), with a passive consumer
on the dev PC recording the data endpoint.

| Run | Time | Client, rate | Bench | Result |
|---|---|---|---|---|
| 1b | 16:32 | `power_only`, then `stop` | as wired | `powering`, then `"stop": "powered_off"`; the card enumerated on a rescan and its firmware loaded, then hung at its first scan |
| d1 | 16:36 | `client_example`, 10 kS/s, 150 s | as wired | 147 contiguous seconds of 10 000 rows, PPS 99 996 to 100 003; the current a 5.0 s sawtooth, 9 to 58 mA, with 50 Hz; the firmware failed to start |
| m1 | 17:31 | viz, 1000 S/s | the PPK2's ground joined to the DUT's | no PPS edge, no row in 80 s, 30 231 `no pps after 100050 samples`; stopped |
| p1 | 17:36 | `client_example`, 1000 S/s, 20 s | after the node's reboot | the same: no row, 7 322 lines |
| p2 | 18:02 | as p1 | the logic port's VCC wired to the Pi's +5 V | 17 s of exactly 1000 rows, PPS 99 997 to 100 002; card powered, not enumerated: 89.0 to 90.0 mA per second |
| m1b | 18:03 | viz, 1000 S/s | warm reboots of the LattePanda at 18:04 and 18:14 | timestamps clean; the firmware failed to start both times |
| m2 | 18:30 | viz, 1000 S/s | cold power cycles inside the session | first cycle 0 mA throughout (the PPK2 was not in the card's path; rewired); second cycle measured below |

- **Three bench faults, one at a time.** d1's sawtooth was the floating
  grounds: joined, the card reads a steady level. With the grounds joined, no
  PPS edge reached D0 until the logic port's VCC, its input reference, was
  wired to the Pi's +5 V (p2). In m2's first cycle the PPK2 read 0 mA while
  the card ran: it was out of the supply path.
- **The card cannot restart while its host runs.** Once its 3.3 V is cut with
  the LattePanda up, every later probe fails the same way:
  `brcmf_pcie_bus_readshared: Invalid shared RAM address 0xf5040afb`, then
  `FW failed to initialize` and `Firmware has halted or crashed`, the current
  flat near 81 mA for 12 s after a 113 to 117 mA spike. Seen after a PCI
  remove and rescan (d1), after two warm reboots (m1b) and after a warm reboot
  with the jumper closed and the PPK2 out of the path (18:20): not the PPK2.
  A full power cycle (both supplies off, then the devkit, then the LattePanda)
  brought it back at 18:25 (firmware in 1 s, associated in 5 s) and in m2's
  second cycle; m2's first cold boot loaded the firmware and hung at the
  first scan, with the wiring the maintainer then corrected.
- **PCIe.** The root port `00:1c.0` has no hotplug (`HotPlug-`; `_OSC`
  declines it), but reports the link (`LLActRep+`): with power back, the link
  trains alone within 0.6 s, after 0.3 s of flapping. A `remove` takes 0.9 to
  1.8 s; a rescan enumerates the card and `wlp1s0` appears 1.4 s later.
  Stopping `wpa_supplicant` while the dead card is still bound takes 83 s,
  0.07 s after the `remove`. A proposed watcher that removes the card on
  link down and rescans on link up therefore cannot recover it and was not
  installed.

At the time, every session powered the DUT off when it ended, and holding
power between sessions was still open. This bench measures the card inside
one session: `start` first, then power the devkit, then the LattePanda.

**Timestamps (m2, second cycle).** 514 contiguous seconds (18:34:58 to
18:43:31) of exactly 1000 rows, strictly increasing, on the 1000 us grid;
`data_lag_s` 0.18 s. Each session logged one
`unable to find first unix time ..., value deserialization error` at its
start and, after the first, partial period, one `PPS period` warning
(99 984, 99 988); d1 and p2 also show the
ADR 0005 gate ignoring an implausible first frame. The LattePanda's ptp4l
stayed `LISTENING` that boot (`FAULTY` at 3 s, never SLAVE), so its clock ran
free: 1.264 s ahead of the dev PC at 18:41:50, 1.249 s at 18:47:31
(4 ms round trip), `wifi-sut-1` 0.036 s behind it. Its event
and transmit-counter stamps are mapped onto the rows with a constant 1.300 s,
within 15 ms over the load; the current steps up in the 100 ms after iperf3's
start stamp.

**The card's boot (m2), 1000 S/s.**

| Step | Duration | I mean | I peak |
|---|---|---|---|
| Card powered, LattePanda off or in its firmware | 28 s | 86 mA | 88 mA |
| Kernel boot, before the WiFi driver | 1.5 s | 86 mA | 92 mA |
| Firmware download | 0.97 s | 103 mA | 147 mA |
| Firmware up to associated | 5.1 s | 141 mA | 554 mA |
| Associated to IPv4 lease | 5.9 s | 67 mA | 301 mA |

**Under load (m2).** After the lease, the LattePanda ran idle for 30 s, then
`iperf3 -u -b 0 -t 60` to a bench server (194 Mbit/s, 0.027 % lost), idle
for 30 s, two load cycles (10 s phases), then idle for 20 s. The loop is
split by the transmit counter. P is a nominal 3.3 V x I: the PPK2's own
drop is not subtracted.

| Phase | Sent | I mean | I peak | P mean | P peak |
|---|---|---|---|---|---|
| Idle, associated (3 windows, 6 loop phases) | 0 | 51 to 61 mA, 56 mA settled | 0.24 to 0.70 A | 0.17 to 0.20 W | 0.8 to 2.3 W |
| iperf3 UDP, unlimited | 25.0 MB/s | 702 mA | 822 mA | 2.32 W | 2.71 W |
| f1, unlimited flood | 26.5 MB/s | 675 mA | 806 mA | 2.23 W | 2.66 W |
| f2, flood capped at 10 MB/s | 10.2 MB/s | 462 mA | 736 mA | 1.52 W | 2.43 W |
| f3, flood capped at 2 MB/s | 2.0 MB/s | 256 mA | 681 mA | 0.85 W | 2.25 W |

After a flood, the idle carries a burst every 1.024 s, 8 to 14 ms long, up to
0.4 to 0.56 A: the PicoScope's "bursts every 1.024 s" of the same morning,
at about a ninth of its level.

**Against the PicoScope sensor** (run w1, 10 kS/s, the nominal 0.025 ohm and
gain of 12): idle 0.59 to 0.66 A, 30 MB/s 5.78 A, 10 MB/s 4.08 A, 2 MB/s
2.35 A, against 0.056, 0.675 (at 26.5 MB/s), 0.462 and 0.256 A here: ratios
11.2, 8.6, 8.8 and 9.2, peaks 9.0 to 9.4. A line through the four phases,
PicoScope = 8.33 x PPK2 + 0.19 A (residuals under 0.04 A), puts about
2.5 V per ampere on CH A where the sensor should give 0.3, plus an offset of
about 57 mV. Different runs on the same card, so a scale estimate, not a
calibration.

Observations:

- With no PPS edge on D0, a PPS/PTP session delivers no row at all and the
  collector logs `no pps after 100050 samples` about 380 times per second
  (m1: 30 231 lines in 80 s), growing the service's log by about 1.3 MB per
  minute. A run with the PPS present logs a burst of about 290 of them at its
  start, before its first valid Unix time (d1, p2). *Since ADR 0017 the line
  comes once per second, and the run ends after 10 s without an edge.*
- `-v` reaches `monitor.py` in `ampere_meter` too (5000, the service's
  default, or the viz's 3300), as on `custom-22`.

Not run: 10 kS/s and full rate on the card under load (each needs another
cold power cycle); the watcher. *10 kS/s inside a hold: ADR 0014 A2; full
rate inside a hold: addendum A20.*

Outcome: a PPK2 on `wifi-sut-1`, through the service and its tunnel at
1000 S/s, meets V1's timestamp criteria once its ground is common with the
DUT's and its logic port has a VCC reference. The card draws 56 mA idle,
0.70 A at 194 Mbit/s and 86 mA powered without a driver. The PicoScope
sensor reads about 8.3 times too high plus 0.19 A.

### A20 -- The WiFi card's idle without a ping, and its load at full rate (2026-10-16)

Question: ADR 0014 A2 read the associated card's idle at 118 to 120 mA, twice
A19's 56 mA, while a 5 Hz ping crossed its link. What does the card draw idle
with no traffic of ours, and does the ping account for the difference? And
what does A2's load read at full rate, with the consumer on the node itself?

No code changed. A2's setup, unchanged: `wifi-sut-1`'s service on `17e84e7`
(PID 19264), PPK2 `FC637F17`, `ampere_meter`, 3300 mV, PPS/PTP. Every
acquisition ran inside A2's hold (session `fd5bbcbf...`, powering since
14:17:20), which stayed on throughout and after. The consumer was a passive
recorder of the data endpoint on the node itself (127.0.0.1:9001), writing
the raw bytes; the rows were checked there. Before the runs: the card
associated (DLActive 1, `COMPLETED`, lease, no `Timeout`), both hosts SLAVE,
the LattePanda's clock within 0.3 ms of `wifi-sut-1`'s. Watched on the
LattePanda without any traffic: DLActive every 50 ms, the kernel's `brcmf`,
`pcie` and `wlp1s0` lines, and `wlp1s0`'s packet counters every second.

| Run | Time | Rate | Content |
|---|---|---|---|
| I1 | 16:11:07 to 16:13:15 | 1000 S/s | idle, 127 s, no traffic of ours |
| I2 | 16:16:15 to 16:17:27 | 1000 S/s | idle 5 s; A2's ping (every 0.2 s to the gateway through `wlp1s0`) for 60 s; idle 6 s |
| F1 | 16:17:37 to 16:20:52 | full rate (`samples` 100 000, `verbose`) | A2's load: idle 20 s, an unlimited UDP flood for 60 s, idle 20 s, one load cycle (10 s phases), idle 20 s |

The control connection of I1, through the viz's SSH tunnel, closed at
16:12:35 when another session restarted that tunnel. I1 was then stopped
from the node itself, with the same guard as every `stop` here: sent only
right after a `status` showing that run as `running`, since a `stop` with no
run inside ends the hold. I2 and F1 were controlled through a forward of
their own.

| Criterion | I1, I2 | F1 |
|---|---|---|
| Control | `start` `ok`, then `running`; `stop` `graceful` in 0.25 and 0.26 s, then `powering` | the same; the `stop` drained for 41 s |
| PCIe link, kernel | DLActive 1, no transition; no kernel line | the same |
| Rows | 127 and 71 whole seconds of exactly 1000 rows, contiguous, strictly increasing, on the 1 ms grid | 19 299 896 rows under 192 labelled seconds: 191 of 99 995 to 100 000 rows on the 10 us grid, contiguous, and one, 1792160340, of 200 000 rows: two PPS periods under one label (below) |
| PPS periods | a short first one, then 99 995 to 99 999 samples among those logged (below 100 000) | 193 whole periods of 99 995 to 100 003, after a partial first one |
| Logs | the collector's usual synchronization lines at each start | the same at its start, then `corrected value: time inconsistency` for each of the run's last 109 seconds |
| `data_lag_s` | about 0.2 s | 0.65 s at first, growing steadily to 35.8 s: about 0.82 x real time |

**The idle.** P is a nominal 3.3 V x I: the PPK2's own drop is not
subtracted.

| Phase | I mean | I median | I p99 | I peak | P mean |
|---|---|---|---|---|---|
| I1, no traffic of ours, 127 s | 49.2 mA | 46.5 mA | 107 mA | 242 mA | 0.16 W |
| I2, before the ping, 4.7 s | 48.6 mA | 46.6 mA | 90 mA | 182 mA | 0.16 W |
| I2, the ping, 59.9 s | 108.3 mA | 104.2 mA | 153 mA | 243 mA | 0.36 W |
| I2, after the ping, 6.5 s | 51.4 mA | 47.6 mA | 112 mA | 172 mA | 0.17 W |
| F1, before the flood, full rate, 20 s | 48.9 mA | 47.0 mA | 100 mA | 267 mA | 0.16 W |

With no traffic of ours, `wlp1s0` still sent one packet and received two
every 30 s.

**Under load (F1, full rate).** The loop's phases are split by the transmit
counter (A19), with the rows' labels corrected by +1 s (below).

| Phase | Sent | I mean, peak | P mean | A2, 10 kS/s | A19, 1000 S/s |
|---|---|---|---|---|---|
| Unlimited flood, 60 s | 26.6 MB/s | 684, 1067 mA | 2.26 W | 702, 1046 mA | iperf3: 702 mA |
| f1, unlimited | 25.5 MB/s | 675, 1074 mA | 2.23 W | 685, 806 mA | 675 mA |
| f2, capped at 10 MB/s | 10.2 MB/s | 461, 840 mA | 1.52 W | 471, 767 mA | 462 mA |
| f3, capped at 2 MB/s | 1.9 MB/s | 244, 800 mA | 0.81 W | 254, 733 mA | 256 mA |
| The loop's idles | 0 | 52 to 58 mA | 0.17 to 0.19 W | 124 mA, the ping on | 51 to 61 mA |
| Idle after the loop, 20 s | 0 | 52, 723 mA | 0.17 W | 120 mA, the ping on | 56 mA |

Observations:

- **The ping was A2's idle.** Without traffic of ours the card idles at
  49 mA. Under the 5 Hz ping it reads 108 mA, and again 51 mA within seconds
  of the ping's end. A2's 118 to 120 mA was the ping, and A19's 56 mA was
  close to the card's own idle.
- **Wake-ups every 102 ms.** At full rate the idle shows a burst every
  102 ms (176 of the 195 intervals in F1's first idle): the AP's beacon
  interval (`beacon_int` 100 TU, 102.4 ms). A 1 ms row mostly averages them
  away: I1 shows 15 excursions over its median + 100 mA in 127 s.
- **Full rate's peaks.** The loaded means are within 4 % of A2's 10 kS/s
  ones, and the peaks reach 1.07 A, against 1.05 A at 10 kS/s and 0.82 A at
  1000 S/s (A2).
- **Real time.** The full-rate run delivered about 0.82 x real time and
  fell 35.8 s behind over its 192 s, close to what
  `docs/service-protocol.md` documents for the PPK2's output path at
  100 000 S/s (about 0.86 x); its `stop` drained it, `graceful`, nothing
  lost.
- **A skipped second.** At 16:19 the PPS stayed regular (periods of
  99 997 to 100 002 around it); the Unix time did not. The sender logged
  1792160341, then 1792160343: it never sent 1792160342. In the collector,
  PPS period 84 decodes no frame, period 85 decodes 1792160341 and period 86
  1792160343. The collector advances its second only when a frame decodes
  (`data_collector.py`, the `time_found` branch). So period 84 kept the
  previous label: 1792160340, which holds 200 000 rows, the second period
  restarting at offset 0. Period 85's late 1792160341 passed as the next
  second. From period 86 on, each decoded second, one ahead of the
  collector's, was "corrected" increment-only (ADR 0009): 109
  `corrected value: time inconsistency`, to the run's end. Every row after
  the skip is therefore labelled one second early. With the LattePanda's
  events mapped 1 s later, the loop's phases read A2's levels. Without that
  shift, each 10 s idle takes in a second of the next flood (means 76 to
  113 mA, p99 at the flood's level), and each flood a second of idle (617,
  423 and 225 mA). Before the skip, the labels line up: the first idle ends
  clean at the flood's start. The collector's drift check, meant to flag a
  decode that matches the clock, compares with the clock at processing
  time, about 20 s late at that point of a run below real time: it could
  not fire. The sender, which sends `int(time.time())` after sleeping to
  each whole second, thus clocked out its 1792160341 frame about a second
  late, then resynchronized on the next second. Why is not known (A21 found
  it: the log line it writes before the frame blocked on the SD card). During F1
  the service had no client but this bench's, no SSH login reached the
  node, it was never throttled (`vcgencmd get_throttled` 0x0), and its
  kernel logged nothing; the node's CPU load was not recorded. The
  maintainer used monitoring-viz meanwhile, but it reached `wifi-sut-1`'s
  service only from 16:29.
- **Leftover samples.** The next acquisition inside the hold, the viz's
  (16:29:37, 1000 S/s), decoded 1792160452 as its first Unix time: the last
  second F1 measured, 8.7 min earlier. The ADR 0005 gate rejected it
  (`Ignoring implausible first Unix time 1792160452 (local clock
  1792160977)`), and no row precedes the first valid Unix time, so that
  run's rows should be clean; not checked, since they are not on the node.
  The gate accepts a first second within 15 s of the clock
  (`FIRST_TIMESTAMP_MAX_SKEW_S`). A leftover read by a run started within
  15 s of the previous `stop` would therefore anchor it on a stale second,
  with a `corrected value` every second from its start. The runs of A2 and
  of this bench, 10 s apart, show none, but whether a leftover can decode
  there was still an open question.

Not run: the burst every 1.024 s after a flood (A19), and the node's CPU
load at full rate.

Outcome: inside the hold, with a consumer on the node, the card idles at
49 mA with no traffic of ours and at 108 mA under a 5 Hz ping, which accounts
for A2's idle. At full rate its loaded levels match A2's within 4 % and its
peaks reach 1.07 A. The full-rate run met the PPS criteria but not the
timestamp ones: one skipped Unix second labelled its last 108 s one second
early. The card stayed powered and associated, and the hold was left
powering.

### A21 -- The skipped Unix second: the sender's log write blocks on the SD card (2026-10-16)

Question: why did A20's timestamp sender clock out 1792160341 about a second
late and never send 1792160342? Reproduce it at full rate, recording the
node's CPU load per process and the sender's timing, with a 10 kS/s control.

No code changed. A20's setup: `wifi-sut-1`'s service on `17e84e7` (PID
19264), PPK2 `FC637F17`, `ampere_meter`, 3300 mV, PPS/PTP. Every run ran
inside A2's hold (session `fd5bbcbf...`), which stayed `powering`
throughout and after, the card a passive load (associated, no traffic of
ours). Each run was a `start` with `samples` and `verbose` for 300 s, then a
`stop` sent only right after a `status` showing that run `running`, through
a forward of our own, with at least 30 s from a `stop`'s reply to the next
`start`. Before and after: the card associated (DLActive 1, `COMPLETED`, no
`Timeout`), both hosts SLAVE. Over the window phc2sys stayed within 57 us
and ptp4l's rms within 26 us, with no step, and the node's kernel logged
nothing.

Three instruments, none of them writing to the SD card:

- the sender, traced with `strace -f -ttt -T` from its start: each sleep,
  the signal it sends itself, its log `write()` and each GPIO ioctl;
- a `/proc` sampler (root):
  - every second, each process's CPU, the CPUs, `Dirty`/`Writeback` and the
    SD card's (`mmcblk0`) counters;
  - every 50 ms, the sender's state, wchan and current syscall, and its
    kernel stack once per episode of over 100 ms in D state or in a write;
- a canary that, on each whole second, timed a one-line write to a file on
  the SD card and another to a file on tmpfs.

| Run | Time | Rate | The rows went to |
|---|---|---|---|
| R0 | 17:43:17 to 17:44:17 | none (baseline) | - |
| R1 | 17:44:17 to 17:50:19 | full rate | the node's SD card (A20's recorder) |
| R2 | 17:50:51 to 17:55:51 | 10 000 S/s | the node's SD card |
| R3 | 17:56:31 to 18:02:30 | full rate | `/dev/null` |

| Criterion | R1 | R2 | R3 |
|---|---|---|---|
| Control | `start` `ok`, `running`; `stop` `graceful` after a 62.7 s drain, then `powering` | the same; 0.26 s | the same; 58.9 s |
| Sender's wake-up after the whole second | at most 2.2 ms | 0.6 ms | 1.6 ms |
| Its log `write()` | three over 100 ms: 1847, 641 and 610 ms | at most 1.5 ms | at most 1.9 ms |
| Frame start after the second | those three seconds at 1849, 643 and 612 ms; otherwise at most 12 ms | at most 3.3 ms | at most 10.3 ms |
| Canary's write to the SD card | three over 100 ms, in the same seconds: 1848, 639 and 610 ms | at most 2 ms | at most 2 ms |
| Canary's write to tmpfs | at most 0.24 ms | 0.44 ms | 0.28 ms |
| SD card | 1093 MB written, 16 bursts over 10 MB/s | 78 MB, no burst | 3 MB, no burst |
| CPU, % of one core | collector 98, reader 13, VS Code server 6, every other under 5; the four CPUs 37 % busy | collector 97, reader 14; 32 % | collector 99, reader 13; 33 % |
| `data_lag_s` | up to 50.0 s | 0.6 s | 48.4 s |
| Collector | anchored on a late frame: every row 2 s early (below); 210 `time inconsistency`, 22 `deserialize error` | 2 `time inconsistency`, 10 `deserialize error` (below) | none; 6 `deserialize error` |

Observations:

- **The stall is the log write.** Each second, the sender:
  1. sleeps to the whole second;
  2. reads `int(time.time())`;
  3. logs `UNIX time (OUT)`;
  4. clocks out its frame.

  That INFO line, logged only in `verbose` runs, is its only file write (all
  360 of R1's `write()` calls). It goes to fd 2, which the hold and its
  workers inherit from the service: the service log, on ext4 on the node's
  SD card. In each stall the sender sat in D state inside that `write()`:
  - at 17:44:20, in `fdget_pos`, waiting for the lock on the log's shared
    file position, which another writer of the log held while blocked
    itself;
  - at 17:46:08 and 17:47:54, in `do_get_write_access`, waiting for ext4's
    journal.

  The canary, writing its own file on the same card, blocked as long in the
  same seconds; its tmpfs write did not. The sender woke up within 2.2 ms of
  each second, so its CPU share was never the issue.
- **The trigger is the card's writeback.** Dirty data are written back once
  30 s old (`vm.dirty_expire_centisecs` 3000). So the rows the recorder
  wrote at full rate, about 2.5 MB/s, reached the card as one burst of about
  70 MB every 33 s. The card wrote them at about 30 MB/s, with up to 47 s of
  queue time per second. Ext4's journal commit waits behind such a burst,
  and so does every write that updates a file's time. Once the install below
  had been written out, R1 had eight bursts, every 33 to 34 s from 17:46:08,
  carrying only rows. Two of them stalled the log write, for 0.64 and 0.61 s.
  R2's rows, ten
  times fewer, and R3's, which never reached the card, caused no stall.
- **Why a second goes missing.** A frame takes 318 ms (35 bits at 110 baud,
  ADR 0001). One that starts more than about 0.68 s after its second ends
  after the next PPS edge: its own period then decodes no frame, and the next
  period decodes the late one. The sender, back from that frame after the
  edge, sleeps to the second after and never sends the one it missed. A20's
  F1 had the same conditions (full rate, `verbose`, the recorder writing to
  the node's card), and its skip is the far end of these stalls.
- **A late first frame anchors a whole run.** At 17:44:14, three seconds
  before R1's start, a VS Code client connected to the node (Remote-SSH,
  from a Mac) installed an extension, `mistralai.mistral-vibe-code` 1.23.0.
  It wrote 345 MB to the card within a minute, and its agent process
  `vibe-acp` then ran through R1. The install was not this bench's; the VS
  Code server's logs show nothing around F1 (16:19).
  - That burst stalled the log write for 1.85 s. Frame 1792165460 started
    1.85 s late and was decoded in the period of 1792165462; the sender sent
    1792165463 next.
  - It was R1's first valid decode. The ADR 0005 gate (15 s) accepted it, so
    R1's rows are labelled two seconds early from its start, with a
    `corrected value: time inconsistency` for most later seconds (210).
  - The drift check fired once at the start (`decoded 1792165463 is
    clock-confirmed but epoch is 1792165460`), and the series stayed
    increment-only (ADR 0009).
- **The drift check passed a corrupt frame.** In R1 a frame with two bit
  errors, which parity cannot see, decoded as 1792165493 instead of about
  1792165483. The collector, then about 10 s behind real time, found it
  `clock-confirmed`. A clock read at processing time passes a corrupt value
  as easily as it misses a genuine one (A20).
- **What the trace changed.** strace stops the sender at each syscall:
  - **Bit timing.** Its frames took 340 to 345 ms instead of 318, and in many
    frames one bit lasted 13 to 24 ms instead of 9.09. In R1, R2 and R3, 22,
    10 and 6 frames failed to deserialize. The node's logs hold 1343 untraced
    verbose seconds, and none of them failed. In R2 the frame of
    1792165886, corrupted, decoded as 1792165887 in its own period.
    Increment-only absorbed it (ADR 0009) and R2's rows passed. The drift
    check, though, called it `clock-confirmed`: a corruption of one second
    always falls inside its 2 s window.
  - **The self-signal.** Three of R1's 360 self-signals (`os.kill(getpid(),
    SIGUSR1)`) reached another of the sender's four threads, lgpio's
    notification thread. Each time, the main thread slept through its second,
    ran the handler on the next one and sent that second twice; 1792165636,
    1792165642 and 1792165648 were never sent. This was not seen untraced. The
    window exists, though: the signal goes to the process, not to its main
    thread, and Python runs the handler only in the main thread, once it is
    running.

  Neither touches the stalls, which the untraced canary saw too.
- **CPU.** The collector takes a whole core at both rates, which is why full
  rate runs below real time; the reader takes 13 %, everything else under
  6 %.

**Rows**, checked on the node:
- R2: 296 whole seconds of exactly 10 000 rows, contiguous, strictly
  increasing, on the 100 us grid: pass.
- R1: 29 499 886 rows labelled 1792165460 to 1792165759, over 292 whole
  seconds: fail.
  - Three labels hold two PPS periods each, about 200 000 rows.
  - Five labels are missing, and three seconds are off the 10 us grid.
  - Its labels start two seconds early, then move by a second at each
    period without a frame or with two decodes; most of those come from the
    trace.
- R3's rows were not kept.

The R1 and R2 recordings were 827 MB and 83 MB, respectively.

Outcome: the skipped second comes from the sender's `verbose` log line,
written between its clock read and its frame. It blocks on the node's SD card
while a writeback burst holds ext4's journal: here 0.6 to 1.85 s, against the
0.68 s that pushes a frame past the next PPS edge. A run without `verbose`
makes no such write. Two collector weaknesses turn one late frame into a
mislabelled run:
- it advances its second only on a decoded frame;
- it judges a frame by the clock at processing time, and anchors on any first
  frame within 15 s.

Maintainer decision (2026-10-16): fix the sender first, then the collector
under a new ADR, with a resync on agreeing on-time frames. Both were
recorded as open work.

### A22 -- The sender fix and ADR 0015's collector on the bench (2026-10-19)

Questions: does the sender fixed in `e38b32d` keep one frame per second while
the node's SD card stalls its log (A21)? Does ADR 0015's collector
(`e72eb26`) label real runs right, under A21's and A20's conditions?

Setup: `wifi-sut-1`'s service, PPK2 `FC637F17`, `ampere_meter`, 3300 mV,
PPS/PTP (host units, SLAVE throughout), the maintainer at the bench. Control
through a forward of our own; each `stop` sent only right after a `status`
showing our run `running`. Each code change took a hold swap:
- 10:42:04: a `stop` ended A2's hold `fd5bbcbf...` (the card died); the service
  was stopped, synced to `5400d24` (the sender fix, and the capture tool's
  fix below) and relaunched; hold `317434c3...` at 10:49:27, then a cold cycle
  (the card associated at 10:50:21);
- 11:21:44: the same to `e72eb26`; hold `b843d3e0...` at 11:37:26, a cold
  cycle, the card associated by 11:38:53. My `poweroff` at 11:22:08 cut a
  root SSH session open on the LattePanda since 11:16 (owner unknown).

Before and after each run: DLActive 1, `COMPLETED`, no `Timeout`.

**Capture.** Between the swaps, with the PPK2 free and the dead card as a
passive load, `capture_raw_fixture.py --seconds 60 --read-times` recorded
23 438 reads (6 000 128 samples, 5.3 MB gzipped) with the time taken before
each. The tool unpacked `detect_ppk2()`'s single pair, a list since
`e062078`: fixed in `5400d24`. A read starts 0.7 to 3.9 ms (median 1.8 ms)
after its chunk's last sample. The capture is the `pps60` fixture of the
collector's golden master (`84c1968`), recorded on the old collector; it
passes unchanged on `e72eb26`.

| Run | Code | Time | Conditions |
|---|---|---|---|
| S1 | `5400d24` | 10:51:29 to 10:56:29 | full rate, `verbose`, rows on the node's SD card, the canary, 350 MB written to the card at +60 s |
| S2 | `5400d24` | 10:58:07 to 11:00:07 | 10 000 S/s, `verbose`, rows on the SD card |
| C1 | `e72eb26` | 11:39:06 to 11:44:06 | S1's |
| C2 | `e72eb26` | 11:45:53 to 11:48:32 | A20's F1 (full rate, `verbose`, the same load on the LattePanda); stopped at 130 s by another client |
| C2b | `e72eb26` | 11:57:21 to 12:00:33 | F1 again, the viz closed |

| Criterion | S1 | S2 | C1 | C2 | C2b |
|---|---|---|---|---|---|
| Canary's SD writes over 0.68 s | 2.44 and 1.87 s during the run | none | 1.38 and 5.14 s | - | - |
| `UNIX time (OUT)`, contiguous; `not sent` | 364; 0 | 119; 0 | 364; 0 | 158; 0 | 234; 0 |
| Collector, after its anchor | no `corrected value`, no `deserialize error` | the same | 298 confirmations, no fault line | 128, none | 191, none |
| Rows: seconds, rows each, contiguous, on the grid | 299, 99 996 to 100 000: pass | 118, 10 000: pass | 299, 99 997 to 100 000: pass | 129: pass | 191, 99 996 to 100 000: pass |

Observations:

- **The sender holds through the stalls.** The canary's SD writes blocked up
  to 5.14 s, over seven times the 0.68 s that skips a second (A21), and no
  second went missing: the log thread blocked, the frames went out.
- **The new collector labels as the old one did** when nothing goes wrong:
  each run anchored on its first on-time frame and confirmed every later
  second. The faults it now handles did not occur, the fixed sender no
  longer producing them; their paths are covered by the fault fixtures.
- **The read-time gate at work.** C2 and C2b began with garbage decodes
  (3167539199, 3169488895, 2147483647), each logged `Ignoring first Unix time
  ... not on time`; the next frame anchored.
- **Under load (C2b)**, as in A20: the card drew 678 mA on average during
  the unlimited UDP flood (23.6 MB/s), 54 to 58 mA in the loop's idle
  phases.
- **Leftover samples.** S2 and C2b began with a first period of 133 283 and
  126 851 samples, 0.33 and 0.28 s more than their start's distance to the
  first edge, with 129 and 104 `no pps after` lines before it: samples taken
  before the start, inside the hold (an open issue at the time). C1 and C2
  did not (79 684 and 43 203). That partial period is never written.
- **Another client stopped C2.** From 11:47:46 a client polled `status`
  every 3 s through the node's loopback, the viz's pattern, and sent the
  `stop` at 11:48:04. Our next `status` showed the hold without our run, and
  the script sent nothing more.

The recordings totalled 2.5 GB.

Outcome: the sender fix and ADR 0015's collector pass on `wifi-sut-1`. The
node was left on `e72eb26` with hold `b843d3e0...` powering and the card
associated.

### A23 -- `custom-22` moves to the hold, and its PPS dies until a reboot (2026-10-19)

These observations are from a separate monitoring-viz session that drove
the node on 2026-10-19.

**Deployment.** A15's copy on `custom-22` (`6d77d3c`, service down since
2026-10-14 14:27) became `17e84e7`, the code `wifi-sut-1` ran (that of
`395c043`): `git archive 17e84e7`, then `rsync -a --checksum` into the node's
deployment directory without `--delete` (no file deleted or renamed since
`6d77d3c`, `pyproject.toml` and `uv.lock` unchanged, the venv kept), all 188
files matching the commit by SHA-256. The service was launched as in A15
(`setsid -f`), with `Service ready` at 11:34:35. It does not survive a reboot.
By maintainer decision, `power_only` is allowed there in `ampere_meter` only,
never `source_meter` (the DUT has its own supply). A hold was left running:
session `5e9a64c7...`, started 11:36:20, `E761E53F`, `ampere_meter`, 3300 mV.

**A dead PPS.** After the node's reboot of 2026-10-16, every PPS/PTP run,
standalone or inside a hold, wrote no row, its collector logging `no pps
after 100050 samples` about 300 times per second. With no container running
and the host units `ptp4l-client`, `phc2sys-client` and `pps-enable` active:
- `sudo systemctl restart pps-enable` with ptp4l SLAVE did not revive it;
- `sudo reboot` (boot 11:33:37), then `restart pps-enable` once `pmc` said
  `portState SLAVE`, did.

**The hold through the tunnel**, monitoring-viz's controller (`ampere_meter`,
PPS/PTP, no `device`, about 6 s a run):

| Step | Result |
|---|---|
| before | `idle`, `hold: null` |
| `power_only` | `ok` in 0.02 s; `powering`; `hold.device` null until the first `start` opened the unit, then `E761E53F` |
| `start` 1000 S/s inside | `ok` in 0.55 s; `running` |
| `stop` | `graceful` in 0.43 s; 5000 rows; `powering`, same hold |
| `start` 10 000 S/s inside | `ok` in 0.02 s |
| `stop` | `graceful` in 0.58 s; 40 000 rows; `powering`, same hold |
| `stop` with no run | `powered_off`, `idle`, `hold: null` |

Before that, a standalone 10 s run at 1000 S/s wrote 8000 rows on the
1000 us grid; PPS periods 40 528 (the first, partial), then 99 998 and
99 998; the only startup fault was `unable to find first unix time`.

Outcome: `custom-22` runs ADR 0014's hold for monitoring-viz, in
`ampere_meter` only, on code older than ADR 0015 (`17e84e7`); a PPS dead
after its reboot needed a second reboot.

### A24 -- The samples a run inside a hold starts on: the PPK2 queues them while the collector drains (2026-10-19)

Questions about the previous run's samples: where do samples taken before a
run's start sit inside a hold, why did only some of A22's starts carry them
(S2 and C2b, not C1 and C2), and should a run inside a hold discard them?

**Measure.** For a verbose run the PPS periods and the anchor are in the
service log. The samples before the anchored period's opening edge, minus
those the PPK2 took between its `AVERAGE_START` and that edge, are the ones
taken before the start:

    pre-start = (sum of the periods before the anchored edge)
                - (that edge - AVERAGE_START) x 100 000

`AVERAGE_START` is the service's `starting acquisition` time plus 0.119 s:
the hold's 0.1 s sleep, then its forks. The runs that are the first of their
hold (S1, C1, ADR 0014 A1's first) give about 0 with that offset, which
calibrates it to about +/- 1 500 samples.

**Every run after another in the same hold starts on them; A22 could not see
C2's.** From the logs of earlier benches:

| Run | The previous run in the hold | Pre-start samples |
|---|---|---|
| S1, C1, ADR 0014 A1's first | none | about 0 |
| S2 (A22) | S1, full rate, 66 s drain | 40 983 |
| C2 (A22) | C1, full rate, 65 s drain | 40 903 |
| C2b (A22) | C2, full rate | 39 551 |
| R2 (A21) | R1, full rate, 63 s drain | about 40 000 |
| R3 (A21) | R2, 10 kS/s | about 5 000 |
| F1 (A20) | I2, 1000 S/s | about 2 700 |

`no pps after` shows them only when they and the start's distance to the
next edge exceed 100 050 samples: S2 and C2b started 0.94 and 0.89 s before
an edge, C2 0.04 s. C2's log shows them all the same: a garbage frame read at
154.195 was processed before the edge of 154.000, so the stream ran at least
0.2 s late; the stale partial frame then took the first fresh frame's start
bits, that frame did not deserialize, and C2 anchored a second later.

**Where they sit.** `stop_workers` stopped measuring (`AVERAGE_STOP`) only
after the reader process had exited, and the reader exits only once its queue
has drained into the collector: 11 to 66 s after a full-rate run, which the
collector processes at about 0.82 x real time (A20), tenths of a second
otherwise. Until then the PPK2 sampled into a port nobody read.
- A standalone run then resets the PPK2 (`close`) and closes the port, which
  drops everything.
- A hold keeps the port open. The kernel's tty buffers hold a few KB (the
  line discipline's 4 KB, the USB serial driver's requests), then throttle the
  device, and `Ppk2Device.reader_session()` flushes them before the next run's
  first read.
- The rest stays in the PPK2: about 40 000 samples (0.4 s, 160 kB) after
  every long drain, a few thousand after a short one, through the stop and
  ten minutes of idle. The flush unthrottles the port, and the PPK2 sends them
  ahead of the fresh samples. That this queue is the PPK2's own rests on its
  size and its timing; its firmware is not visible from here.
- The hold keeps nothing: it never reads or decodes, pyserial keeps no read
  buffer on POSIX, `get_samples`' carry-over and the spike filter live in each
  forked collector, and each run has its own queue.

Before ADR 0015 such a leftover could anchor a run (A20: a frame 8.7 min
old). Since, PPS/PTP rows stay clean: a stale frame is never on time and the
partial first period is never written. What remained: up to about 130 `no
pps after` errors and garbage first frames at such a start, which
`docs/hardware-validation.md` had to list as expected; a first labelled
second sometimes lost (C2); a stream 0.4 s late at the start. And, by the
code, never benched: a `--no-pps-ptp` run inside a hold stamps its first
sample at its first read and counts the stale samples in its timeline, so
every row comes about 0.4 s late after a full-rate run.

**Decision (maintainer, 2026-10-19): stop measuring when the reads end.**
`Ppk2Device.reader_session()` sends `AVERAGE_STOP` as it leaves, right after
the reader's last read, error included (`fdcdc9e`). The PPK2 no longer
samples into an unread port, whatever its firmware does with a queue; the few
milliseconds in flight reach the kernel, and the next start's flush drops
them. The parent's `stop()` stays, a second `AVERAGE_STOP`: the open path
already sends one per calibration attempt. Standalone runs change their
command order (`AVERAGE_STOP`, the drain, DUT power off, `AVERAGE_STOP`), not
their data: nothing after the last read was ever read. The frozen core is not
touched. A drain of the port before each start inside a hold was the
alternative; it would work only if the PPK2 sends its queue while not
measuring, which nothing here shows.

**Bench (2026-10-19, the maintainer at the bench).** `wifi-sut-1`, PPK2
`FC637F17`, `ampere_meter`, 3300 mV, PPS/PTP (host units, SLAVE), the card
associated (a passive load, no traffic of ours). Control through a forward of
our own, the viz closed, no other control client. Every run `verbose` and
timed (`time`), so no `stop` was sent during the sequence. Runs: F, full rate
for 60 s; M, 10 kS/s for 20 s. Sequence: F1, 30 s idle, M1, 30 s, M2, F2, 2 min,
M3, F3, 10 min, M4; an idle counts from the end of the previous run's drain.

1. Before the change, inside A22's hold `b843d3e0...` on `e72eb26`, 15:55 to
   16:14.
2. The swap: a `stop` ended that hold at 16:16:01 (the card died); the
   service was stopped, synced to `2e2ee15` (190 files and the submodules'
   28 hashed as the commit's) and relaunched at 16:16:39; a standalone
   control run from idle (1000 S/s, 20 s, the card dead) anchored on its first
   edge and confirmed 18 seconds, with periods of 99 997 to 100 002. The
   LattePanda was shut down, both supplies cut, hold `1730218d...` started at
   16:20:32, then the devkit and the LattePanda powered: the card associated
   by 16:21:32.
3. After the change, inside hold `1730218d...`, 16:22 to 16:40.

| Run | The previous run | Pre-start samples, `e72eb26` | Pre-start samples, `fdcdc9e` |
|---|---|---|---|
| F1 | before: the viz's 1000 S/s runs; after: none | about 0 | about 0 |
| M1 | F1, 30 s idle | 38 929 | -1 260 |
| M2 | M1, 30 s idle | 1 551 | -1 437 |
| F2 | M2, no idle | 539 | 109 |
| M3 | F2, 2 min idle | 39 567 | -1 434 |
| F3 | M3, no idle | 443 | 140 |
| M4 | F3, 10 min idle | 39 258 | -1 185 |

The full-rate runs drained for 11 to 15 s, the 10 kS/s ones for under 0.4 s.

| Criterion | `e72eb26` | `fdcdc9e` |
|---|---|---|
| Pre-start samples after a full-rate run | 38 929 to 39 567, after 30 s, 2 min and 10 min of idle | within the measure's +/- 1 500 |
| `no pps after` | 84, in M3 | none |
| PPS periods past the first edge | 99 996 to 100 005, except M3's second, 121 952 | 99 996 to 100 005 |
| Faults past the anchor (`no Unix time frame`, `late`, `does not match`, `missed PPS edge`, `resynced`) | none | none |
| Service warnings and errors | none | none |

Observations:

- **The amount is the previous run's, not the idle's.** After a full-rate run
  the leftover was the same after 30 s and after 10 minutes; after a 10 kS/s
  run it was a few hundred to 1 500 samples.
- **A leftover can hold a PPS edge.** M3's 0.4 s held one of F2's edges: its
  first period was 9 015 stale samples, its second 121 952, the rest of them
  and the fresh ones up to the first fresh edge, with 84 `no pps after` lines
  past that stale edge. The anchor came at the next edge and the rows were
  not touched, but such a start breaks the rule that no `no pps after`
  follows the first edge.
- **The change removes the leftover** after full-rate and 10 kS/s runs alike,
  and the 18 standalone seconds of the control run show the new stop order
  changes nothing at a standalone run's start.

Not run: a `--no-pps-ptp` run inside a hold, whose 0.4 s shift is the code's
reading; the change removes its cause too. The rows were not recorded: the
criteria come from the service log.

Outcome: a run inside a hold started on what the PPK2 had queued while the
previous run's collector drained, about 0.4 s after a full-rate run, hidden
in the PPS/PTP rows by ADR 0015 and not elsewhere. Since `fdcdc9e` the reader's
session stops measuring after its last read, and a run inside a hold starts
on its own samples. The node was left on `2e2ee15` (service PID 28224) with
hold `1730218d...` powering and the card associated.

### A25 -- Tech-debt audit of the PPK2 session, the image and the unchanged modules (2026-10-20)

The remaining tech-debt pass after ADR 0015 A1: the PPK2 adapter's
`reader_session` (`fdcdc9e`, A24); the image, its compose files and
`install-docker.sh` since `add48e7` (A13, A14), in no earlier pass; and,
unchanged since the 2026-08-06 cleanup, `serialize/`, `data_collector/sinks.py`
and `service/broker.py`, with `services/*.service`, in no pass.

- `reader_session` is sound: its `stop_measuring()` in `finally` and the
  parent's `stop()` never write at the same time (the parent stops only once
  the reader has ended), and a read error still reaches the reader's exit,
  chained.
- Fixed: `install-docker.sh`'s hint named the `refactor` branch, and its
  header the PPK2 alone (`0eca0b5`). `.dockerignore` let
  local, unversioned agent instructions into an image built from a working
  checkout, and its header named only the install test's image (`0ef86c6`).
  `pps-enable.service` had French comments (`811672a`).
- `install-docker.sh` stopped the host's PPS/PTP units but did not disable
  them, so a reboot ran them beside the container's: fixed by ADR 0016, which
  the maintainer asked for the same day.
- **The host's `pps-enable` arms the PPS once, before `ptp4l` is SLAVE, and
  never re-arms it; the entrypoint re-arms it once SLAVE (`17cf473`). Reported,
  not fixed** (a production bug): an armed-too-early PPS stays dead
  without an error, as after `custom-22`'s reboot of 2026-10-19 (A23), until
  `systemctl restart pps-enable`. ADR 0016's bench did not reproduce it: the
  PHC kept the output armed by the earlier units.
- `serialize/`, `sinks.py` and `broker.py`: nothing to fix.

# Project Handover

A single entry point for a developer (human or AI) picking up this project after
several months. For depth, follow the links: [`architecture.md`](architecture.md),
the [ADRs](adr/), [`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md),
and the French validation report [`../documentation/monitoring_FR.md`](../documentation/monitoring_FR.md).

## Executive summary

A Python tool that measures the power consumption of an IoT device with a **Nordic
PPK2** or a **PicoScope 2000A MSO** (the driver is selected at run time, ADR 0013)
and timestamps each current sample with **microsecond accuracy**. Accuracy
of the measurement is the overriding priority. Timestamps are derived in-band from
the device's digital channels -- a **PPS** edge marks each second (D0) and the
**serialized Unix time** labels it (D1) -- on a Raspberry Pi (CM4/CM5) host
disciplined to a PTP Grand Master. A `--no-pps-ptp` fallback stamps with system
time on a continuous timeline (`-s` selects the output rate, ADR 0008). A
third driver, the **Adecwatts MV2 / 6I** mains wattmeter, is a *records*
driver (ADR 0021): it timestamps on the host clock and formats its own lines
(legacy, or rich JSON records of voltage, current and power per channel).
The fourth driver, **MCP39F511N**, uses the same records boundary and neutral
configuration/channel options (ADR 0023). It polls registers at 50 Hz, one
result per 2^N line cycles: N=0 (about 50 results/s) without `-s`, N set
from `-s` at each run's start, its only write (ADR 0024); required TOML
resolutions determine units.
It is validated on hardware through monitoring
([`hardware-validation.md`](hardware-validation.md)); the installers deploy it
(ADR 0023), and the install wizard offers it.

Maintained by a single developer. Recent work (the former `refactor` line) added
a test suite (there was none), fixed ~11 bugs, removed global state, isolated the
GPL driver as a submodule, and improved performance -- all while preserving
measurement results bit-for-bit. The multi-driver work (ADRs 0013 to 0023, see
[`CHANGELOG.md`](../CHANGELOG.md)) followed; both are on `main`. The previous
`main` and `testing` branches are archived as `legacy/v1` and `legacy/testing`,
and `main` before the multi-driver work (`35921d9`) as `legacy/v2`. Those
branches and the commits the documents cite belong to the development history
before publication, kept in the laboratory's internal repository; the public
history starts at the publication commit.

## Repository layout

- Orchestration: `monitor.py`. Workers: `reader/`, `data_collector/` (+
  `decoders.py`), `unix_time/`. Pure codec: `serialize/`.
- Driver: `ppk2/` -- a **GPL-2.0 git submodule** (the rest of the repo is
  BSD-3-Clause). Clone with `--recurse-submodules`.
- PicoScope driver: `picoscope_mso/` -- a **BSD-3-Clause git submodule**
  (`picoscope-api-python`, ADR 0013): discovery and identification, CH A and
  PORT0 streaming, the conversion to volts. The application acquires through
  it in both timestamp modes. On a PicoScope 2206B MSO the streaming,
  timestamps and digital channels are validated; current readings are not:
  the nominal current sensor is still a prototype (ADR 0013, A19), and the DC
  reference is pending. Status
  and pending checks:
  [`hardware-validation.md`](hardware-validation.md#status).
- Adecwatts driver: `adecwatts/` -- a **BSD-3-Clause git submodule**
  (`adecwatts-api-python`, ADR 0021), read-only on its serial port: framing,
  decoding, validity, host-clock timing, the legacy and rich formats, its own
  suite and docs. Validated from the host and through monitoring in Docker
  ([`hardware-validation.md`](hardware-validation.md)).
- MCP39F driver: `mcp39f/` -- **BSD-3-Clause git submodule**
  (`mcp39f-api-python`), with protocol, configuration, output and capability
  docs. Validated from the host and through a service
  ([`hardware-validation.md`](hardware-validation.md)). Installed as the MV2: `install.sh` (CLI, and the
  TCP unit with `MONITORING_MCP39F_CONFIG`) and `install-docker.sh`
  (`MCP39F_CONFIG`, `MCP39F_PORT`); wizard support deferred.
- Driver boundary: `drivers/` -- the device-agnostic interface, error taxonomy,
  driver registry, spawn helper and the PPK2, PicoScope, Adecwatts and MCP39F adapters (ADR 0013, 0021). `monitor.py` selects the driver
  and unit (`--driver`, `--device`), checks the options against the driver's
  capabilities and opens the unit through it, and the reader and collector read
  and decode through its `Device`.
- Ops: `setup.sh`, the install wizard over the two installers (ADR 0019), which
  `make-archive.sh -o X.run` wraps with the archive in one file;
  `install.sh`, the bare-metal install (`DRIVERS` selects the drivers it
  installs, among `ppk2`, `picoscope`, `adecwatts` and `mcp39f`, default `ppk2`;
  `--tcp-service` the TCP unit); `install-docker.sh`, the Docker deployment;
  `make-archive.sh`, the archive for hosts without repository access (ADR
  0016); `services/` (the PTP/PPS units and the TCP service unit). What each
  does: [`installation.md`](installation.md).
- TCP service: `service/` (TCP control/data front-end wrapping the CLI), run
  by `docker/` (image + entrypoint running the PPS/PTP stack, by default, and
  the service; ADR 0006, 0016, 0022) or by the systemd unit
  `monitoring-service`.
- Tests: `tests/` (opt-in tiers). CI: `.github/workflows/` (the default tier,
  ruff, the wizard's `.run`; the `install` tier on demand; the release's `.run`)
  on the project's self-hosted runner (ADR 0025).
- Docs: this `docs/` tree (architecture + ADRs) and the existing
  `documentation/` tree (French report, PTP config, captures, images).

## Major refactors already done

- **State and testability:** global config → frozen `Config` dataclass + `main()`;
  `detect_ppk2()` extracted; `process_arguments(argv=…)` injectable; stateful
  decoders extracted from `nonlocal` closures into `PpsDetector` / `UnixTimeDecoder`.
- **Bug fixes (high-impact):** reliable calibration read (flush + retry, else
  abort -- a silent failure mis-scaled current ~15×); first-Unix-time validation
  against the local clock (ADR 0005); sample-loss threshold made relative to the
  rate; `--stop` fixed; automatic `--no-pps-ptp` fallback when GPIO is absent;
  robust metadata read on slow USB CDC links.
- **Performance:** output path optimized (single-element-bucket fast path, guarded
  debug line, batched CSV writes) → full rate from ~5× to ~1.7× real time, output
  byte-identical. Those factors predate ADR 0010 and count the time taken per
  real second (the inverse of the speed now used); current speeds, in times real
  time (0.96x at full rate), are in
  [`architecture.md`](architecture.md#performance-note).
- **Licensing:** GPL driver extracted to its own repo and consumed as a submodule
  (ADR 0002); provenance/attribution documented. Driver later cleaned up and
  re-type-annotated, verified byte-identical by golden-master replay. The
  project stays BSD-3-Clause, and a distribution with `ppk2/` is under GPL-2.0
  as a whole (ADR 0002, amendment 1).
- **Tests/CI:** opt-in hardware tiers (ADR 0004); GitHub Actions for the default
  tier (ADR 0025).
- **Containerized service (ADR 0006):** a TCP front-end (`service/`, `docker/`)
  wrapping the CLI -- JSON control commands, a plain-text data stream, in-container
  PTP/PPS. The CLI is unchanged (an opt-in output sink was added). Validated
  end-to-end on the CM4 bench (build, PTP convergence, real acquisition, graceful
  `docker stop`). Note: don't run host PTP and the container's PTP at once.

## Current architecture

See [`architecture.md`](architecture.md). In short: `monitor.py` opens the
selected driver's unit and spawns `unix_time` (emits serialized time on
GPIO17 -> D1), `reader` (the device's reads -> queue), and `data_collector`
(the device's decode, then PPS-delimited per-second timestamp, average, CSV).
The driver in `ppk2/` does the serial transport and the frozen ADC-to-current
conversion; the one in `picoscope_mso/` streams CH A and PORT0 through Pico's
SDK, which only the reader loads.

## Known risks

1. **Full rate runs marginally below real time** (0.96x replayed, 0.912x live;
   ADR 0010). Long `-s 100000` acquisitions still build a backlog, so prefer a
   reduced `--samples` for long sessions. The remaining cost is the output path;
   the ADC arithmetic stays un-vectorized to protect accuracy (ADR 0003).
2. **CI is partial.** Only the default tier runs on every push to a branch,
   and the `install` tier on demand, on the project's self-hosted runner (ADR
   0025); the public repositories need no credentials for the submodule
   clones. The hardware tiers still need runners on the bench.
3. **Sensitive, subtle code:** the frozen measurement core and the stateful RS232
   decoders. Changes there must be validated on the bench and (for the core) by
   golden-master equivalence.

## Main technical debt

- Run the opt-in hardware tiers in CI once hardware runners are provisioned.
- Full-rate output path still marginally below real time (risk 1); the
  non-arithmetic decode optimization landed with ADR 0010.
- `documentation/monitoring_FR.md` is French-only; an English translation is
  planned.

## Recommended next steps

1. **Provision hardware runners** and enable the opt-in hardware tiers in CI
   (`ppk2`, `picoscope`, `adecwatts`, `mcp39f`, `rpi4`, `docker`; manual triggers
   for the invasive ones). The default tier runs on every push to a branch,
   the `install` tier on demand.
2. For any change to `ppk2/ppk2.py` or `decoders.py`: validate on the bench by V1
   of [`hardware-validation.md`](hardware-validation.md) (the ampere-safe device
   tier, `--run-ppk2 -m ppk2 -k "not TestSourceModeSampling"`, then its manual
   steps; `--run-rpi4` drives the PPK2 in source mode, for a source-mode bench
   only, none today) and, for the core, prove byte-identical `get_samples`
   output on real captured buffers.
3. For the drivers and the pipeline: follow the bench procedures of
   [`hardware-validation.md`](hardware-validation.md) (V1 to V5); its status
   table lists what is still pending.

## Working conventions (for contributors and AI agents)

- `main` is the reference branch. Automation may commit and fast-forward push the
  current branch; merging, rebasing, force-pushing and creating or switching
  branches stay the maintainer's. Submodule push order: **driver first**, then
  `monitoring`.
- **Conventional Commits**, separated by concern, attributed to the maintainer
  only -- no AI co-author/signature in commits (AI use is documented in the
  README).
- Everything is written in **English** (code, comments, docstrings, logs, docs,
  commit messages), except files whose name ends in `_FR` (e.g.
  `documentation/monitoring_FR.md`), which are French by declaration.
- Preserve functional behavior; treat the measurement core as frozen unless
  equivalence is proven.

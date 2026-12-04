# ADR 0004 -- Opt-in hardware test tiers

Status: Accepted, amended 2026-10-22 (the bench validation); CI on GitHub
Actions since ADR 0025

> **Amendment (2026-10-22).** The bench validation below
> (`--run-ppk2 --run-rpi4`) is unsafe on every current bench: the `rpi4` and
> `docker` tiers drive the PPK2 in source mode at 3300 mV, and each bench
> powers its DUT from its own supply, wired for ampere-meter mode only, where
> sourcing can damage hardware ([ADR 0007](0007-default-ampere-meter-mode.md)).
> The `ppk2` tier needs a DUT in source mode only for `TestSourceModeSampling`
> ([tests/README.md](../../tests/README.md)). A bench validates by V1 of
> [hardware-validation.md](../hardware-validation.md): the ampere-safe device
> tier (`--run-ppk2 -m ppk2 -k "not TestSourceModeSampling"`), then its manual
> steps. `--run-rpi4` and `--run-docker` are for a source-mode bench only, and
> there is none today.
>
> **Note (2026-11-06).** Two device tiers came later, with their drivers:
> `picoscope` (`--run-picoscope`: Pico's SDK and, for most tests, a PicoScope
> 2000A MSO; [ADR 0013](0013-multi-driver-monitoring-architecture.md)) and
> `adecwatts` (`--run-adecwatts`: an Adecwatts MV2 and its TOML in
> `ADECWATTS_TEST_CONFIG`; [ADR 0021](0021-record-drivers.md)). The `rpi4` and
> `docker` tiers' board is a CM4 (or CM5) on an IO board: a Pi 4B has no PPS
> output. The tiers as they are: [tests/README.md](../../tests/README.md).

## Context

Parts of the system need real hardware to test: a PPK2 over USB, a Raspberry Pi 4
with the IO Board and PPS/PTP setup, or a Docker daemon to exercise `install.sh`.
Most contributors and CI runners have none of these. The suite must stay green and
fast on a plain machine, yet still allow thorough hardware testing on the bench.

## Decision

Organize tests in **opt-in tiers** driven by pytest markers and flags
(`tests/conftest.py`):

| Tier | Marker | Flag | Requirement |
|------|--------|------|-------------|
| default | *(none)* | always | none |
| PPK2 | `ppk2` | `--run-ppk2` | a PPK2 over USB + a DUT in source mode (LED + ~150 Ω) |
| RPi4 / PPS-PTP | `rpi4` | `--run-rpi4` | Pi 4 + IO Board + PPS/PTP + a DUT in source mode |
| Install | `install` | `--run-install` | a Docker daemon |
| App image | `docker` | `--run-docker` | bench: RPi4 + PPK2 + DUT (source) + Docker |

`pytest_collection_modifyitems` skips a marked test unless its flag is passed, so
`uv run pytest` runs only the hardware-free tier. CI runs that default tier on
every branch (GitLab CI, then GitHub Actions since ADR 0025).

## Consequences

- CI and laptops stay green and fast; the pure logic (RS232, decoders, averaging,
  argument parsing, static `install.sh` checks) is fully covered without hardware.
- Hardware coverage is explicit and reproducible on the bench
  (`--run-ppk2 --run-rpi4`), where the full suite has been validated.
- To make this work, hardware dependencies are imported lazily and stateful logic
  was extracted into testable units (decoders, `Config`, injectable `argv`).
- Running the opt-in tiers in CI is deferred until self-hosted runners (Docker /
  hardware) are provisioned.

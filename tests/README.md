# Tests

The test suite is organized in **opt-in tiers** so the default tests can run on
any machine (or CI), while tests needing hardware or Docker are opt-in.

| Tier | Marker | Enabled by | Requirements |
|------|--------|------------|--------------|
| Pure software (default) | *(none)* | always | `curl` |
| PPK2 | `ppk2` | `--run-ppk2` | a PPK2 over USB **+ a DUT**; source mode (LED + ~150 Ω) only for `TestSourceModeSampling`, see [the driver suite](#driver-suite-ppk2tests) |
| PicoScope | `picoscope` | `--run-picoscope` | picosdk (`--extra picoscope`) and Pico's `libps2000a`; the discovery and streaming tests also need a supported PicoScope MSO over USB that no other process holds open, see [its driver suite](#driver-suite-picoscope_msotests) |
| Adecwatts MV2 | `adecwatts` | `--run-adecwatts` | an Adecwatts MV2 over USB and `ADECWATTS_TEST_CONFIG`, the TOML of that MV2 on this host (its `port` the device's path, its declared topology the real one); read only, see [its driver suite](#driver-suite-adecwattstests) |
| MCP39F | `mcp39f` | `--run-mcp39f` | an MCP39F511N meter over USB and `MCP39F_TEST_CONFIG`, its TOML on this host; `check` only reads, a run writes the chip's accumulation interval N at its start when the chip holds another (ADR 0024), the `-s 3` run last leaving the factory N=4; see the driver's `mcp39f/docs/hardware-testing.md` |
| PPS-PTP (CM4 or CM5) | `rpi4` | `--run-rpi4` | a CM4 (or CM5) on an IO board with PPS/PTP setup **+ a DUT in source mode** (LED + ~150 Ω) |
| Install (Docker) | `install` | `--run-install` | a working Docker daemon |
| App image (Docker) | `docker` | `--run-docker` | **bench only**: a CM4 (or CM5) on an IO board + PPK2 + DUT (source mode) + Docker |

Opt-in tiers are **skipped by default**: `conftest.py` adds the skip unless the
matching flag is passed.

GitHub Actions (the `pytest` job of `.github/workflows/ci.yml`) runs the
**default tier only** (`uv run --extra ppk2 --extra picoscope --extra adecwatts --extra mcp39f pytest`) on
every push to a branch of the repository (there is no pull request trigger: a
fork's pull request gets no run), on the project's self-hosted runner, as root
in the `ghcr.io/astral-sh/uv:python3.12-bookworm-slim` image; the `picoscope`
extra brings numpy, which the PicoScope driver's conversion tests need (they are
skipped without it). The job first installs shellcheck and curl: the shellcheck
tests of `test_setup_sh.py`, `test_install_sh.py`, `test_pps_enable_sh.py` and
`test_entrypoint_sh.py` (`shellcheck -S error`) fail without it when `CI` is set
and not empty (GitHub Actions sets `CI=true`), and skip without it elsewhere
(ADR 0019, amendment 1, item 4; the rule is `ci_support.py`'s, applied with its
own messages by `shellcheck_support.py`). The job also generates the fr_FR.UTF-8
locale (C.UTF-8 is built in): the wizard's C.UTF-8 and fr_FR.UTF-8 cases in
`test_setup_sh.py` fail without their locale when `CI` is set and not empty, and skip without it elsewhere (the same rule). The `install` tier only needs a Docker daemon: it
runs on demand (`workflow_dispatch`) through `.github/workflows/install-tier.yml`,
on the same runner with the host's Docker daemon, and that workflow fails when
the tier's build test is skipped. The `ppk2`, `rpi4` and `docker` tiers need the physical
bench (PPK2 + PPS/PTP, DUT), and the `picoscope` tier Pico's SDK and a PicoScope;
they are run manually for now; a dedicated CI runner on that hardware is planned
(open). The manual bench procedures that complement these tiers, V1 to
V5 (V1 to V3 from ADR 0013, V4 from ADR 0021, V5 from ADR 0023), are in
[`../docs/hardware-validation.md`](../docs/hardware-validation.md).

## Running the tests

Install the dev dependencies (pytest) and the PPK2 driver's extra (pyserial,
which the tests exercise), and run from the repository root:

```sh
uv sync --extra ppk2 --group dev        # or: pip install pytest pyserial
```

The `rpi4` tier also needs the board extra (`gpiozero` + `lgpio`). A
host installed by `install.sh` already has it; in a bare venv, add it **once**:

```sh
uv sync --extra cm4 --extra ppk2 --group dev    # (or --extra cm5)
```

`uv sync` removes the extras it is not given, so name every extra in use.
`uv run` does not prune them afterwards, so subsequent `uv run pytest --run-rpi4`
works without repeating `--extra`. Without `gpiozero`, `monitor.py` cannot use
PPS/PTP and falls back to `--no-pps-ptp` (system-time stamps), so the
PPS-aligned `rpi4` assertions fail.

```sh
# Pure-software tests only (default; safe everywhere)
uv run pytest

# Add the PPK2 device tests (PPK2 must be connected)
uv run pytest --run-ppk2

# The current benches (DUT on its own supply, ampere-meter only): the
# ampere-safe device tier, V1 step 2 of docs/hardware-validation.md
uv run --extra cm4 --extra ppk2 pytest --run-ppk2 -m ppk2 -k "not TestSourceModeSampling"

# Add the PicoScope tests (picosdk and libps2000a; most need a PicoScope MSO)
uv run --extra picoscope pytest --run-picoscope

# Add the Adecwatts MV2 tests (a real MV2 over USB; read only)
ADECWATTS_TEST_CONFIG=/path/to/mv2.toml uv run --extra adecwatts pytest --run-adecwatts

# Add the MCP39F meter tests (a real MCP39F511N over USB; its runs write the chip's N, ADR 0024)
MCP39F_TEST_CONFIG=/path/to/mcp39f.toml uv run --extra mcp39f pytest --run-mcp39f

# Add the PPS/PTP tests (run on the bench: a CM4 (or CM5) on an IO board)
# Source-mode bench only, none today (see below)
uv run pytest --run-rpi4

# Add the install.sh smoke test (builds a Docker image; needs a Docker daemon)
uv run pytest --run-install

# Add the application Docker image tests (bench only: a CM4 (or CM5) on an IO board + PPK2 + DUT + Docker)
# Source-mode bench only, none today (see below)
uv run pytest --run-docker

# The PPK2, PPS/PTP, install and Docker tiers together: source-mode bench only,
# none today (see below)
uv run pytest --run-ppk2 --run-rpi4 --run-install --run-docker
```

Every current bench powers its DUT from its own supply and wires its PPK2 for
ampere-meter mode only. There, run the ampere-safe device tier above, step 2 of
V1 in [`../docs/hardware-validation.md`](../docs/hardware-validation.md); V1's
later steps are manual. The `rpi4` and `docker` tiers, like
`TestSourceModeSampling`, drive the PPK2 in **source mode at 3300 mV**:
sourcing into an already-powered DUT can damage hardware (ADR 0007, see
[Notes](#notes)). They wait for a source-mode bench, of which there is none
today (not provisioned yet).

(If you are not using `uv`, replace `uv run pytest` with `python -m pytest`.)

## Layout

One module per subject, `test_<subject>.py`; its docstring says what it covers,
and `uv run pytest --collect-only -q` lists the cases. `test_pps_ptp.py`
(`rpi4`), `test_install.py` (`install`) and `test_docker_service.py` (`docker`)
are opt-in; the rest run in the default tier, which needs `curl`, a few also
holding opt-in cases. `*_support.py` hold shared fakes and helpers. Each
driver's suite is in its submodule, described below.

## Driver suite (`ppk2/tests/`)

The PPK2 driver is a submodule and carries its own tests: the calibration
formula and the spike filter, the buffer decoding and its partial-sample
carry-over, the exact command bytes, the metadata parsing and `readline`. They
are collected from here as well (`testpaths` lists `ppk2/tests`), so CI runs
them, and they can also run standalone from inside the submodule:

```sh
cd ppk2 && uv run pytest              # default tier
cd ppk2 && uv run pytest --run-ppk2   # + the real device
```

Its hardware tier drives the device in **ampere-meter mode**, except
`TestSourceModeSampling`. On a bench whose DUT has its own power supply, source
mode must never be enabled:

```sh
uv run pytest --run-ppk2 -k "not TestSourceModeSampling"
```

The division of labour with this directory: the driver suite pins the driver's
own behaviour on synthetic readings, `test_golden_master.py` below pins the
whole measurement output on recorded real buffers.

## Driver suite (`picoscope_mso/tests/`)

The PicoScope driver is a submodule too, with its own suite: the lazy loading of
Pico's SDK and the errors it lets through, discovery and identification with 0,
1 and 2 units, unsupported variants and failed calls, the model and range table,
CH A and PORT0 streaming (configuration, the 10 us interval, chunking, the
ring's wrap-around, PORT0 beside CH A, D0/D1 levels and edges, over range,
teardown), the conversion to volts, the fixture-capture tool, and the driver's errors, against a fake picosdk, so its default tier needs
neither picosdk nor `libps2000a`. The conversion tests need numpy and are
skipped without it. Its `picoscope` tier checks the range table and the fake's
status codes, enums and callback type against picosdk, discovers the real units
and streams one. `testpaths` lists `picoscope_mso/tests`, so CI runs it;
standalone, from inside the submodule:

```sh
cd picoscope_mso && uv run --no-project --python 3.12 --with pytest --with numpy pytest   # default tier
cd picoscope_mso && uv run --no-project --python 3.12 --with pytest --with picosdk pytest --run-picoscope
```

## Driver suite (`adecwatts/tests/`)

The Adecwatts MV2 / 6I driver (ADR 0021) is a submodule too, with its own suite
(its `tests/README.md`): the configuration's rules and located errors, the
framing, the decoding against an independent audit decoder's reference, the
validity causes and events, the half-cycle alignment, the host-clock timing, the
`-s` averaging, the legacy and rich formats, the serial transport and its open
probe, the read-only web UI check, and the `adecwatts` command end to end over a
pty (`python -m adecwatts.tools.pty_replay`), on synthetic streams and the real
captures of `adecwatts/tests/data/`. Its default tier opens no serial device.
Its `adecwatts` tier runs `adecwatts check` and a short read on the real MV2
named by `ADECWATTS_TEST_CONFIG`; the driver never writes to the port.
`testpaths` lists `adecwatts/tests`, so CI runs it; standalone, from inside the
submodule:

```sh
cd adecwatts && uv run pytest -q                                     # default tier
cd adecwatts && ADECWATTS_TEST_CONFIG=/path/to/mv2.toml uv run pytest --run-adecwatts
```

From here, the default tier collects it with the rest. Its conftest registers
`--run-adecwatts` unless this directory's conftest did first, so name `tests/`
before it when giving paths (the same holds for the other driver suites):

```sh
uv run --extra adecwatts pytest tests adecwatts/tests
ADECWATTS_TEST_CONFIG=/path/to/mv2.toml uv run --extra adecwatts pytest --run-adecwatts -m adecwatts
```

The division of labour with this directory: the driver suite pins the driver
itself, `test_adecwatts_adapter.py` the adapter that runs it under `monitor.py`
(ADR 0021, 5), and that run end to end.

pytest imports the test modules of `tests/`, `ppk2/tests/`,
`picoscope_mso/tests/`, `adecwatts/tests/` and `mcp39f/tests/` by their basename,
so their names must stay unique across the five directories. The MCP39F511N
driver's suite is described in its own
[`mcp39f/tests/README.md`](../mcp39f/tests/README.md).

## Golden master (`test_golden_master.py`)

ADR 0003 freezes the measurement arithmetic and only allows output-path
optimizations that are **proven** to produce identical output. This test is that
proof, and it runs in the default tier (no hardware) so CI enforces it.

It replays recorded raw PPK2 buffers through the current code, by the
collector's route (`Ppk2Device.decode()`, ADR 0013), and compares digests
against `tests/data/ppk2_golden.json`. Three gates, deliberately different
in strictness:

| Gate | Covers | Strictness |
|------|--------|------------|
| Frozen core | `get_samples`, `digital_channels`, `get_adc_result` | **bit** identical (digest over `repr()` of every float) |
| Output path | `average_second_rows` + line formatting | identical **emitted text** (the float may move, the written line may not) |
| Collector | `data_collector()` on a real PPS/PTP capture, each chunk with its read time: anchor, labels, rows | identical **written file** (ADR 0015: a normal run's rows stay byte-identical) |

Two fixtures, because neither covers the other's ground:

| Fixture | What it is | Why |
|---------|------------|-----|
| `ppk2_raw_ampere.raw.gz` | a real bench capture (ampere-meter, PPS/PTP active) | realistic values and real D0/D1 signals |
| `ppk2_raw_synthetic.raw.gz` | generated buffers, all 5 ranges, full ADC span | the bench DUT draws a steady current and **never leaves range 4**, so the range-switch and spike-filter branches of `get_adc_result` would otherwise be unpinned |

The collector gate replays `ppk2_raw_ampere.raw.gz`, with read times derived from
its PPS edges, and `ppk2_raw_pps60.raw.gz`, a real 60 s capture from a CM4 bench node
that recorded each read's time. `pps60` feeds only that gate and
`test_pps_split_replay.py`: its 6 M samples would make the per-sample digests slow.

### Regenerating

```sh
# On the bench (PPK2 + PPS/PTP): record a new real capture
uv run python tests/tools/capture_raw_fixture.py --seconds 4
# ... and the collector gate's 60 s capture with its read times
uv run python tests/tools/capture_raw_fixture.py --seconds 60 --read-times \
    --out tests/data/ppk2_raw_pps60.raw.gz

# Anywhere: regenerate the synthetic fixture (deterministic)
uv run python tests/tools/make_synthetic_fixture.py

# Recompute the expectation -- only when the change of reference is intended
uv run python tests/tools/make_golden.py --force
```

**Never regenerate the expectation to make a failing test pass.** A failure means
the measured values changed; that is the whole point of the gate.

### Throughput bench

`tests/tools/bench_collector_throughput.py` replays the same real capture and
reports the collector's per-stage CPU cost, normalized to one second of acquired
data. Above 1000 ms/s the collector cannot keep up: the queue grows, the stream
falls behind wall clock and `stop` has to drain the backlog. Run it **on the
target board**; figures from a development laptop are meaningless.

```sh
uv run python tests/tools/bench_collector_throughput.py
```

## Docker image tier (`--run-docker`) prerequisites

This tier validates the **application** Docker image (`docker/Dockerfile`, the
service), unlike `--run-install` (which only smoke-tests `install.sh`). It runs
**only on the dedicated test platform** and is **not** meant for developer laptops
or generic CI runners. It requires:

- a **CM4 (or CM5) on an IO board** as the host;
- a **PPK2** connected and configured;
- a **DUT** wired on the PPK2 output, used in **source mode**;
- **Docker** installed and working (the tests use `sudo docker` if the user is not
  in the `docker` group, and `sudo systemctl` to pause the host PPS/PTP services).

The tests build the image (with `INSTALL_DEV=1`), stop the host PPS/PTP services
for the duration (the container runs its own), and restore them afterwards. A
dedicated CI runner on this hardware (a CM4 or CM5 on an IO board + PPK2 + DUT) is planned so these tests
can run from the pipeline.

## Notes

- **DUT required (source mode).** The `rpi4` tier, and `TestSourceModeSampling`
  of the driver suite, drive the PPK2 in **source mode at 3300 mV** and assert a
  **non-zero current**: a Device Under Test must be wired on the PPK2 output,
  powered by the PPK2 itself. A simple resistive load works -- e.g. an **LED in
  series with a ~150 Ω resistor** (LED + R150). With no DUT (open output) the
  measured current is ~0 and these tests fail. On a bench whose DUT has its own
  supply, deselect them: sourcing into an already-powered DUT can damage
  hardware (see ADR 0007). The rest of the `ppk2` tier runs in ampere-meter mode.
- The PPK2 device fixture is class-scoped on purpose: re-opening the serial port
  per test races with `PPK2_API.__del__` (which resets the device) and causes
  "multiple access on port" errors.

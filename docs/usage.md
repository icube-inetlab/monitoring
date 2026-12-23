# Using the monitoring

The [README](../README.md#usage) gives the command line and its options; this
page says how a driver and a unit are chosen, what each device supports, what
the output holds, how the failures read, and how the devices are wired.
The TCP service takes the same options as JSON
([service-protocol.md](service-protocol.md)).

## Selecting a driver and a unit
- `--driver` selects the driver; omitted, it is `ppk2`, so every earlier
  command line keeps its meaning. Only the selected driver is loaded and
  probed: an installed but unselected driver is never touched.
- The unit identifies its model, which appears in logs, `--check` output and
  errors; a model is never selected by hand.
- With several units of the driver connected, `--device SERIAL` chooses one;
  without it, the run stops with `multiple_devices`, listing each unit's serial
  and model. `--check` prints the serial. MCP39F has no hardware serial:
  `--device NAME` selects its TOML device name, also reported as the serial.
- The options are checked against what the driver can do before any hardware is
  touched; a refusal is `invalid_configuration`:

| Option | `ppk2` | `picoscope` | `adecwatts` | `mcp39f` |
|--------|--------|-------------|-------------|-------------|
| `-m` | `ampere_meter` (default) or `source_meter` | `ampere_meter` only | refused: no modes | refused: no modes |
| `-v` | 800 to 5000 mV | refused: it does not supply the DUT | refused | refused |
| `-s` | 1 to 100000, default 100000 | as the PPK2 | 1 to 100 rows/s per series; omitted, every value | 1 to 50 rows/s per series, which pick the chip's accumulation interval N (ADR 0024); omitted, every result (N=0) |
| `-npps` | PPS/PTP or system time | as the PPK2 | ignored: always the host clock | ignored: always the host clock |
| `-P`, `--power-only`, `--hold` | yes | refused: it cannot switch the DUT's power | refused | refused |
| `--pico-range-mv` | refused | one of the model's ranges, default 1000 | refused | refused |
| `--pico-shunt-ohm`, `--pico-gain` | refused | required, positive | refused | refused |
| `--format` | `legacy` only | `legacy` only | `legacy` (default) or `rich` | `legacy` (default) or `rich` |
| `--driver-config`, `--channels` | refused | refused | the config is required; channels are optional | the config is required; channels are optional |

Configuration files and channel selection are independent driver capabilities
([ADR 0023](adr/0023-driver-neutral-configuration.md)). The MV2 and MCP39F support
both; the PPK2 and PicoScope support neither. A records pipeline alone enables
neither option. Use full option names: `--dr` through `--drive` and `--c` / `--ch` are now ambiguous; the old
`--adecwatts-config` / `--adecwatts-channels` names have no aliases.

- PicoScope start-up: detection runs in a short-lived helper process, so the
  main process never loads Pico's SDK. From the command to the reader's start
  it takes about 6 s (the helper's SDK check, about 1 s to list the units, then
  3 s to identify each one); the reader process then opens the unit to stream
  it, about 3.5 s more, which `-t` includes: `-t 20` streams about 16.5 s.

## Supported models
| Driver | Model | Identified as | Status |
|--------|-------|---------------|--------|
| `ppk2` | Nordic Power Profiler Kit II | `PPK2` | supported |
| `picoscope` | PicoScope 2206B MSO | variant `2206BMSO` | supported; streaming, timestamps and digital channels validated on the bench, current readings not yet (see [Limitations](../README.md#limitations)) |
| `picoscope` | PicoScope 2205 MSO | - | not yet: refused as `unsupported_model` until a unit is recorded on the bench |
| `adecwatts` | Adecwatts MV2 tri master + up to 8 6I | `MV2`, serial = the master's | master + 3 6I validated on the dev bench, 50 Hz only; the mono master and 60 Hz are refused (`adecwatts/docs/capabilities.md`) |
| `mcp39f` | Microchip MCP39F511N | chip ID `0x03`, serial = TOML device name | validated at 50 Hz, N=0 to 4 on the dev bench, through monitoring too, a mains cut at N=0 included ([V5](hardware-validation.md#v5----mcp39f511n)); other models refused |

Any other `ps2000a` unit, one without digital ports included, is refused as
`unsupported_model`, naming its variant. The PicoScope model table, with each
model's input ranges, is in the [driver's README](https://github.com/icube-inetlab/picoscope-api-python/blob/HEAD/README.md).

## Checking an installation
`--list-drivers` reports each driver and, when it cannot be loaded, why, with
the fix as a hint; it touches no hardware. `--check` then opens the unit and
releases it, without powering the DUT or acquiring:

```sh
python monitor.py --list-drivers
python monitor.py --check                                                      # the PPK2
python monitor.py --driver picoscope --pico-shunt-ohm 0.025 --pico-gain 12 --check
```

For instance, on a host with the `picoscope` extra but no `libps2000a`:

```
ppk2 (default): usable
picoscope: not usable: error[driver_dependency_missing]: picoscope: native library libps2000a cannot be found (PicoSDK (ps2000a) not found, check LD_LIBRARY_PATH)
  hint: install libps2000a from Pico's packages; this project does not redistribute it
```

A passing `--check` prints `ok: <driver>/<model>: serial <serial>`, followed by
` at <port>` when the driver reports a port, e.g.
`ok: picoscope/PicoScope 2206B MSO: serial 13033/0024`.

## Failures and error codes
A driver failure is printed as `error[<code>]: <driver>[/<model>]: <message>`,
followed by a `hint:` line when there is a known fix, and the process exits with
status 1. A failure during a run, in the reader that streams a PicoScope for
instance, is reported after the run's teardown, which removes `process.pid`.
Argument errors that do not depend on the driver keep their `Error: ...` line
and usage.

| Code | Meaning | Hint or fix |
|------|---------|-------------|
| `driver_not_registered` | `--driver` names no registered driver | the registered names |
| `driver_not_installed` | the driver's submodule is not checked out | `git submodule update --init <path>` |
| `driver_dependency_missing` | a Python dependency, or Pico's `libps2000a` (not found, or not loadable: another architecture, a library it needs missing) | `uv sync --extra <driver>` plus the extras in use; install `libps2000a` |
| `device_not_found` | no unit connected, or none with the `--device` serial (the connected ones are listed); a PicoScope another process holds open is not seen; for a records driver, no configured port exists (the message names no path) | connect or release the unit; for a records driver, check the TOML's port (prefer `/dev/serial/by-id/`) |
| `multiple_devices` | several units and no `--device` | `--device SERIAL` |
| `unsupported_model` | the unit identifies as a model the driver does not support; its variant is named | see [Supported models](#supported-models) |
| `device_init_failed` | opening, calibrating or configuring the unit fails; for the PPK2, a command to power the DUT on or to start measuring that cannot be sent; for the PicoScope, a failed SDK call (its `PICO_...` status named), an interval other than 10 us, or a poll failing mid-run, e.g. the unit unplugged; for the MV2, a port without permission or held by another process, no frame, another block count than the TOML declares, or the port lost mid-run; for the MCP39F, a port without permission or held by another process, no answer to the ID probe (the board's mains input off: the hint says so), or the port lost mid-run (USB unplugged) | the `dialout` group, the Docker device mapping, the RJ chain; for the MCP39F, the board's mains input, then a replug and a new run after a lost port |
| `invalid_configuration` | an option the driver or the model does not take, e.g. a `--pico-range-mv` the model lacks (its ranges are listed) | |

The codes are defined in
[ADR 0013](adr/0013-multi-driver-monitoring-architecture.md), section 2.1.

## Ending a run
A run ends after `-t` seconds. To end it earlier, or without `-t`:

- Ctrl-C in its terminal, or a `SIGINT` to the `monitor.py` process;
- `monitor.py --stop` from another shell in the same directory.

Both write the last rows, power the DUT off (PPK2) and remove `process.pid`,
and the run exits with status 0, or 1 if it had failed. A loop in a bash script
therefore goes on to its next run after a Ctrl-C. At a high rate the last rows
can take a while: further Ctrl-C change nothing, and Ctrl-\ gives up on them.
It then leaves `process.pid` behind, to delete by hand before the next run.

A run started in the background by a script (`monitor.py ... &`) ignores
Ctrl-C, as the shell asks: end it with `--stop`.

## Output and timestamps
Each row is `<unix time> ; <current in mA>`, e.g. `1785062959.001000 ; 84.1234`,
the same text in a file, on stdout and on the service's data endpoint; only
the line ending differs: `" \n"` (a trailing space) in a file, `"\r\n"` on
stdout, `"\n"` on the data endpoint. The current reads `nan`, `inf` or `-inf`
for a sample, or a bucket average, that is not finite (ADR 0026, amendment 2).
A records driver's rich lines end with `"\n"` everywhere.

- **PPS/PTP mode (the default).** The PPS edge on D0 marks each second inside
  the sample stream, and the D1 frames give the seconds their Unix time; a
  row's timestamp is `epoch.offset_us`, at the resolution of one sample, 10 us,
  for both drivers. The PPS edges bound each second and its samples are
  spread over it (ADR 0026): at full rate, one row per sample of the PPS
  period (about 100 000, not always exactly), sample j of N at
  `j * 1 000 000 / N` us rounded half up; at a reduced rate (`-s` below 100 000) each
  whole second that holds more than `-s` samples has exactly `-s` rows, each
  stamped at its first sample. Nothing is written before the first second
  whose frame arrived on time; a run whose labels hold no anchor for 10 s (no
  on-time frame yet, or its anchor dropped) ends with an error (ADR 0017,
  amendment 1). Each second is written as one block once
  the next PPS edge has arrived. A second whose PPS period is more than 0.5 %
  off 100 000 samples (a spurious PPS edge, a gap) is not written, with an
  error; the other part of a split second may still be, under its label. A
  period spanning a single missed PPS edge is written as two seconds, split
  at its midpoint, with a warning, once its closing edge arrives (ADR 0015,
  amendment 5).
- **`--no-pps-ptp` mode.** No PPS or D1 is needed: the timeline starts at the
  system time of the first read and advances 10 us per sample, the first 0.5 s
  of samples skipped; `-s` averages consecutive samples into each row (ADR
  0008). The mode is forced, with a warning, when `gpiozero` or `unix_time` is
  unavailable (a host that is not a Pi, or an environment without the
  `cm4`/`cm5` extra).
- **A records driver (`adecwatts`).** The driver stamps each value on the
  host clock (its device clock, a sliding-minimum envelope of the arrival
  times and one realtime anchor per segment; no PPS/PTP) and aligns the master
  and 6I values of one mains half-cycle on one timestamp. `legacy` writes the
  RMS current of one channel in mA, in the PPK2's line shape; `rich` writes
  one JSON record per line. The schema, the events and the validity rules are
  the driver's
  ([`adecwatts/docs/output-formats.md`](https://github.com/icube-inetlab/adecwatts-api-python/blob/HEAD/docs/output-formats.md)).

- **MCP39F records.** `--driver-config` supplies required voltage, current
  and power register resolutions. `--channels m0.ch1` selects one legacy
  current series; rich can select `m0.ch1,m0.ch2`. Each result uses the first
  read's monotonic return time and one realtime anchor per segment. The
  run's `-s` picks the accumulation interval N (ADR 0024): a result every 2^N
  line cycles, every 20 ms without `-s` (N=0) to every 320 ms at `-s` 1 to 3
  (N=4). The run's start writes N when the chip holds another; `--check`
  never writes. Polling is every 10 ms at N=0, 20 ms otherwise. Mains silence emits
  events and resumes in a new segment; after a mains return the chip's
  first results are not valid and no flag says so (zeros, then up to about
  400 V at N=0, after `AC_STATUS` has cleared). The run writes its N
  again if the restart changed it (an `accumulation_n_set` event). Port loss
  ends the run. No energy or calibration writes. With `-s N`, the first
  bucket's rows can precede the `run` record's `t` by less than 1/N s, as for
  the MV2, and a bucket's events come out when it closes, that is when the
  meter answers again. Formats and limits:
  [`mcp39f/docs/output-formats.md`](https://github.com/icube-inetlab/mcp39f-api-python/blob/HEAD/docs/output-formats.md),
  [`mcp39f/docs/capabilities.md`](https://github.com/icube-inetlab/mcp39f-api-python/blob/HEAD/docs/capabilities.md).

How the seconds are labelled and checked, and the sample counts measured on
the benches:
[architecture.md](architecture.md#timestamps-as-the-output-shows-them).

## Channel mapping and wiring
| Signal | PPK2 | PicoScope 2000A MSO |
|--------|------|---------------------|
| current | calibrated ADC (the frozen measurement core) | CH A volts / (shunt_ohm * gain), DC coupling, a range of the model |
| D0: PPS | bit 0 of the digital word | PORT0 bit 0 |
| D1: Unix time, RS232 110 baud | bit 1 of the digital word | PORT0 bit 1 |
| unused | D2..D7 | CH B disabled; PORT0 D2..D7 ignored; PORT1 disabled |

Both devices take the same signals, so one host can feed both: the PPS, from
the PHC's `SYNC_OUT` pin through a NE555 monostable that stretches it to about
three samples, to D0; GPIO17, on which `unix_time` sends each second's Unix
time, to D1; a common ground. The wiring in detail, and the bench procedures:
[hardware-validation.md](hardware-validation.md#wiring).

## Programming a DUT cabled in ampere-meter mode
This applies to the PPK2 only: the PicoScope cannot switch the DUT's power.
In ampere-meter wiring the PPK2 sits in series between the external supply and
the DUT, so the DUT is only powered while the PPK2 lets current flow -- a plain
flashing attempt with the PPK2 idle finds the DUT unpowered. Keep the PPK2
conducting from one shell:

```sh
python monitor.py --power-only     # DUT powered; hit Ctrl-C (or run --power-off) when done
```

and run the programming tool from another shell (`esptool`, PlatformIO core,
...):

```sh
esptool.py write_flash ...         # or: pio run -t upload
```

`--power-only` performs no acquisition (the acquisition options `-t`/`-f`/
`--output-addr` are rejected) and powers the DUT off again when it exits.

On a node running the socket service, do this through the `power_only` control
command instead of a shell -- same effect, and the service keeps the device
arbitrated (see [service-protocol.md](service-protocol.md#power_only-powering-a-dut-without-acquiring);
demo: `service/power_only_example.py`, [service/README.md](../service/README.md)).
Acquisitions can then start and stop inside that session while the DUT stays
powered ([ADR 0014](adr/0014-hold-dut-power-across-acquisitions.md)).

## Logging
Logs are printed to the console and can be enabled with `-d` (debug) or `-V`
(verbose) flags for more details. The TCP service's log level is
`MONITORING_LOG_LEVEL` ([docker/README.md](../docker/README.md)).

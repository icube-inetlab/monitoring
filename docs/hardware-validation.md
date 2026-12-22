# Hardware validation

Manual procedures that check the acquisition on real hardware, where the
automated tiers ([`../tests/README.md`](../tests/README.md)) cannot reach: PPS
and PTP, the wiring, the devices' own behaviour. They complement those tiers
and do not replace them. They come from section 7 of
[ADR 0013](adr/0013-multi-driver-monitoring-architecture.md) (V1 to V3), from
[ADR 0021](adr/0021-record-drivers.md) (V4) and from the MCP39F effort
([ADR 0023](adr/0023-driver-neutral-configuration.md), V5); the outcomes cited
below are ADR 0013's addenda (A2 to A25), where every bench run is recorded
with its setup, commands and figures, for V4 the effort's phases (P2, P5) and
the driver's procedures H1 to H19 ([V4](#v4----adecwatts-mv2)), and for V5
that effort's P6 and the driver's tests M1 to M16 ([V5](#v5----mcp39f511n)).
The commits cited here up to 2026-12-04 belong to the development history
before publication, kept in the laboratory's internal repository; the public
history starts at the publication commit, and later records cite its commits.

- **V1** checks that the PPK2 behaves as before after a change to the pipeline,
  the driver boundary or the install.
- **V2** validates the PicoScope 2000A MSO driver, once per model.
- **V3** checks runtime selection on one host carrying both devices.
- **V4** validates the Adecwatts MV2 / 6I records driver through monitoring
  ([ADR 0021](adr/0021-record-drivers.md)).
- **V5** validates the MCP39F511N records driver through monitoring, using
  the neutral configuration interface of ADR 0023. Run in P6 of the MCP39F
  effort (2026-11-17).

## Status

As of 2026-11-06.

| Check | PPK2 (V1) | PicoScope 2206B MSO (V2) | Adecwatts MV2 (V4) |
|-------|-----------|--------------------------|--------------------|
| Default tier on arm64, device tier | pass (A10) | pass (`--run-picoscope`, A4 to A6) | the driver's suite in the default tier (x86_64); `--run-adecwatts`: pass in the container (P5, H18) |
| `--check`, model and serial; unknown `--device` | pass (A10) | pass (A2, A5, A6) | the driver's `check` on the dev bench (P2, H1); through monitoring in the container: pass, an unknown `--device` gives `device_not_found` naming the connected master (P5, H2) |
| Unit unplugged: `device_not_found` | pending: someone at the bench | pending: someone at the bench | pass: an absent port and the USB out under a running container give `device_not_found` (P5, H10, H17) |
| Several units: `multiple_devices`, `--device` | - | pending: a second unit (S15) | one device per run; `--device` = the master's serial |
| Missing extra, native library, submodule | pass: no `ppk2` extra (S6) | pass on the dev PC (S14, below) | pending: not in H2-H19 |
| Interval exactly 10 us, `MaximumValue` logged, invalid range | - | pass (A2, A3, A5) | - |
| DC level on three ranges | - | pending: a DC reference on CH A (A3) | - |
| Current through the nominal sensor (0.025 ohm, gain 12) | - | fails: about 8.3 times a PPK2's reading on the same DUT, plus 0.19 A (A19); under debugging | monitor A across the 4 modules within spec over 30 min: 0.59 % on I, 0.17 % on P, the 1 % term alone (P5, H7) |
| Over-range warning | - | pass (A3) | - |
| D0/D1 levels, edge counts, CH B/D0 alignment, PPS periods | wired, in use | pass (A7) | not applicable: no digital input |
| PPS/PTP timestamps | pass (`-s 100`, A10, A11), through the service (A15), on `wifi-sut-1` through its tunnel at 1000 S/s (A19); fails at full rate on `wifi-sut-1` inside a hold: a skipped Unix second labelled the rest of the run a second early (A20); reproduced, the sender's `verbose` log write blocked by the node's SD card writing back rows recorded on the node, none with no rows on the card or at 10 kS/s (A21); sender fixed (`e38b32d`), pass under SD stalls up to 5.1 s (A22); collector: labels from the PPS count (ADR 0015, `e72eb26`), pass at full rate under SD stalls and under A20's load (A22); each PPS period spread over its second (ADR 0026, `2ae6070`): pass at full rate, `-s 100` and `-s 1000` on `custom-22` and `custom-23` (ADR 0026, bench check), again with rows built only for written periods (amendment 1, `201a4fa`), at full rate on each node's second attempt (the first found no PPS edge, with the previous code too: ADR 0026, bench check) | pass at full rate and `-s 100` (A8, A11), through the service (A9, A15), at 10 kS/s and full rate through an SSH tunnel (A16), with CH A on the current sensor at 1000 S/s (A17), in its container (A13, A14) | not applicable: host clock (ADR 0021); rates and latency on the host (driver P2), through monitoring on the host and in the container (P5) |
| `--no-pps-ptp` | pass (`-s 1000`, A10) | pass at full rate and `-s 1000` (A5, A6), in the service's container (A13, A14) | not applicable |
| `--power-only`, `--stop` | pass (A10); `power_only`, `stop` through the service (A19); both before ADR 0020; since ADR 0020, `--stop` refused and `--power-off` ending `--power-only`, and `power_only`, a stale `stop`, `power_off` refused mid-run then `powered_off`, through the service on `custom-22` (ADR 0020, bench validation) | not applicable: no DUT power control | `--power-only` refused; the service's `stop` mid-run: pass, the summary and every row received (P5) |
| DUT power held across acquisitions (`power_only`, then `start`/`stop`) | pass on `wifi-sut-1` at 1000 S/s and 10 kS/s, PPS/PTP, the card as a passive load (ADR 0014, bench validation), and again after the tech-debt fixes (A1), both with the node's PTP client masterless; with the card associated and under load (an unlimited UDP flood and a phased load) across 12 starts and stops in one hold (ADR 0014 A2); again across three acquisitions up to full rate, with a consumer on the node (A20); on `custom-22` through its tunnel at 1000 S/s and 10 kS/s (A23); runs inside a hold start on their own samples since `fdcdc9e`, on the PPK2's queue before (A24) | not applicable: no DUT power control | not applicable: no DUT power control |
| Every row of a run reaches a consumer behind a slow link (`last_run.rows`) | pass on `custom-22` at full rate, PPS/PTP, through an SSH forward and through a 1 MB/s link (ADR 0018, bench validation) | lost 8 s of rows through `wifi-sut-1`'s tunnel at full rate before ADR 0018 (A17); not run since | every service run's rows all received on the dev PC, 2384631 in the 30-min soak (P5); no slow link tried |
| Unplugged mid-run: clean teardown | - | pending: someone at the bench | the driver's capture ends on the lost port, exit 1 (P5, H17, master off); through monitoring: not run |
| Next run after a SIGKILLed reader | - | pass (A5) | pending: not in H2-H19 |
| Golden master | pass (default tier, A10); the collector's file on a 60 s capture from `wifi-sut-1` with its read times (A22); regenerated for ADR 0026's rows, pass on arm64 on `custom-22` and `custom-23` | pending: `convert.py`'s, after the DC reference | the driver's replay fixtures, against an independent decoder (default tier) |
| V3, both drivers on one host | pending: no host carries both devices | | - |

MCP39F status (2026-12-12):

| Check | MCP39F511N (V5) |
|-------|-----------------|
| Independent driver characterization | complete (P1-P3); `mcp39f/docs/hardware-testing.md` |
| Monitoring adapter, CLI and service on the live meter | pass (P6): `--check`, rich and legacy runs, `-s 1` and `-s 3`, a host-run service (start, stop, every line received, refusals); fake-meter coverage belongs to the default tier |
| Mapping, soak, rates, loss/recovery and write audit | pass (P6, M5-M13): channel 1 = monitor B; 30-min soak with 0 failed polls; mains and USB cycles; only allowed frames written. A mains return adds the chip's own start-up silences and artifacts (recorded) |
| Comparison with the MV2 (M4) | recorded: U -1.71 %, I +4.28 % and +4.09 %, P -1.87 % and -1.75 %; U and I outside the summed percentage terms; which meter is off is not known |
| Docker deployment | pass on an x86_64 dev PC (Ubuntu 24.04) on 2026-11-18 at `d7d55ff`. `install-docker.sh` deployed `monitoring-mcp39f` beside the MV2's container, unprivileged, its port mapped; `--check` and a 20 s rich run through its service at the same time as the MV2's, every row received. On 2026-12-11 at `ae37756`, beside the PPK2 in one privileged container (`docker-compose.mcp39f-privileged.yml`), installed through the wizard (below) |
| Accumulation interval N=0..3 (ADR 0024) | pass on the x86_64 dev PC (2026-11-19 and 2026-11-20, the driver's M14 to M16): every `-s` at the N it picks through the driver, `monitor.py` and a host-run service, the start's write only when the chip held another N, none from a check; a 30-min N=0 soak through the service with 0 failed polls, every line received and 3 false losses; a mains cut at N=0 (M15): N written back on the restoring reading, in a new segment; finding: the chip's first results after its start-up out of range (396 V, then 272 V) |
| Wizard | pass on the x86_64 dev PC on 2026-12-11 at `ae37756`: a Docker install of the MCP39F beside the PPK2, PPS/PTP `none`; its dry run with the MCP39F on 2026-12-12 at `3226282` (below) |

On 2026-12-11 the maintainer ran the install wizard on the x86_64 dev PC from
a checkout at `ae37756`
([ADR 0019](adr/0019-install-wizard-in-a-self-extracting-file.md), amendment
5): Docker, the `ppk2` and `mcp39f` drivers, the MCP39F's port its MCP2221
`/dev/serial/by-id` link and its TOML, PPS/PTP `none`, image, container and
Compose project `monitoring-multi` in `/opt/monitoring-multi-docker`,
endpoints `127.0.0.1:9200` / `127.0.0.1:9201`. The command it showed and ran,
`env ... bash install-docker.sh --ptp none`, exited 0: `docker-compose.yml`
and `docker-compose.mcp39f-privileged.yml` (privileged, since the PPK2 is
selected), on the host network; no group question, which the wizard asks on
bare metal only (the user is in `dialout`, and the PC has no `gpio` group).
Through its service (`service.client_example`, 10 s each): the PPK2
`CEEE1D3DB694` in
ampere-meter mode, no DUT, `--no-pps-ptp` at `-s 100`, twice: 950 rows each
(the first 0.5 s skipped), about 0 mA, every row received; the MCP39F511N on
mains: a rich run of 5799 records, 1001 of 1001 polls valid, 227.5 to
228.5 V, 6.4 and 6.5 mA on its two channels; legacy runs with `--channels
m0.ch1` and `m0.ch2`, 500 rows each, and without `--channels` refused as
documented (the TOML enables two channels, a legacy line carries one).
Finding: `install-docker.sh` printed a Bash diagnostic ending in
`/proc/device-tree/model: No such file or directory` (harmless: GPIO extra
none), fixed in `4a26a9d`. The
deployment was removed afterwards.

On 2026-12-12 the maintainer ran the wizard's dry run (`sudo ./setup.sh
--dry-run`) on the same PC from a checkout at `3226282`, with the MCP39F511N
(its outlets empty): every screen as expected, the summary showing the
command with `--ptp none` (below the summary box's fold: scroll to see it),
exit 0; nothing was installed or written, and the two deployment directories
kept on the PC stayed byte-identical. The Adecwatts MV2's dry run waits for
access to the machine that now holds it.

V1 ran after S6 on both PPK2 nodes (2026-10-12), and after S12, which changed
how the reader reports errors to the parent, on `custom-22` (A10, 2026-10-13).
It ran there again after `monitor.py`'s log names changed (A11), and on `0fd8225`
after the timestamp path's tech-debt fixes (ADR 0015 A1) and ADR 0016
(2026-10-20: all six steps pass; ADR 0016's bench). On `03fc9f6`
(2026-12-05), after ADR 0023's argument changes, ADR 0015 amendment 4 and
the 35 s stop deadline, it ran on both nodes. Steps 2 to 5 pass: at `-s 100`,
18 contiguous seconds of exactly 100 rows (the first frame rejected); a 300 s
run at `-s 1000` on each node gave 299 contiguous seconds of exactly 1000
rows, PPS periods of 99 997 to 100 003 samples and no period dropped. Step 6
passes through the processes and `process.pid` (`--stop` refused,
`--power-off` ending `--power-only`); the DUTs' power was not observed,
neither node's DUT showing it on USB. Step 1 gave 9517 passed and one failure,
`tests/test_testptp_fetch.py`'s long `Retry-After` case: the nodes' curl
8.14.1 exits 0 when it gives up retrying a 503. `2c7473e` judges that case by
the HTTP status, and the file then passes on both nodes.

The PicoScope 2205 MSO has not been on a bench yet: V2 runs on it in S15, and
until then the driver refuses it as `unsupported_model`.

## CM5 USB hub workaround

On a CM5 Lite / IO Board 5, connect the PPK2 through an external USB 2.0 hub
or USB 3 hub, powered or bus-powered, or through the Waveshare USB HUB HAT,
itself a USB 2.0 hub. Plugged directly into an IO Board 5 port, the PPK2
loses about 16.6 percent of its samples, on either port; behind each of the
three hubs tested and behind the HAT, on the same port, every sample
arrived. A USB 2.0 hub runs at 480 Mbit/s, which the USB specification calls
"high speed"; a USB 3 hub contains such a USB 2.0 hub, and the PPK2 (12
Mbit/s, "full speed") always rides that part. Kernel `6.18.50+rpt-rpi-2712`,
EEPROM `2026-09-25` (`1accd665`), monitoring `c87d885` and PPK2 driver
`de5501f` were unchanged across every run, as was the PTP configuration.
The wiring was unchanged across the runs on hubs A to C; the HAT was fitted
later, at a date not recorded.

| Connection | Linux topology (PPK2 at 12 Mbit/s behind it) | Raw, 3 x 30 s | PPS/PTP pipeline, `-s 1000` |
|---|---|---|---|
| Hub A, externally powered (2026-11-02) | two cascaded Genesys `05e3:0608` rev 85.32 hub devices, 480 Mbit/s, Single TT each | 100,005.8 to 100,006.1 samples/s; PPS 87/87; D1 87/87 | 30 s: 29,000 rows; 300 s: 299,000 rows; no errors |
| Hub B, bus-powered USB 2.0 (2026-11-06) | one Genesys `05e3:0608` rev 9.01, 480 Mbit/s, Single TT | 100,005.6 to 100,005.8; PPS 87/87; D1 87/87 | 30 s: 29,000 rows; 300 s: 299,000 rows; no errors |
| Hub C, bus-powered USB 3.0 (2026-11-06) | VIA VL812: its USB 2.0 part `2109:2812` rev 85.70 (480 Mbit/s, Single TT) carries the PPK2; its USB 3 part `2109:0812` (5 Gbit/s) stays idle | 100,005.8 to 100,006.0; PPS 87/87; D1 87/87 | 300 s: 299,000 rows, no errors; 30 s: 28,000 rows, startup frame ignored (below) |
| Waveshare USB HUB HAT (2026-12-06), powered from the IO Board's 40-pin header | one Terminus `1a40:0101` rev 1.11 hub device, 480 Mbit/s, Single TT, four ports; upstream by a USB cable to the IO Board 5 port the hubs used | 100,005.7 to 100,006.0; PPS 87/87; D1 87/87 | 30 s: 29,000 rows; 300 s: 299,000 rows; no errors |
| Direct, root bus 2 (2026-10-30) | PPK2 on an IO Board 5 port | 83,318 to 83,457 (16.54 to 16.68 percent lost); PPS 0/77; D1 0/86 | 30 s: 19,000 rows, 21 D1 errors, 4 missed PPS edges, timestamp gaps, 2 repeated seconds |
| Direct, root bus 4, the hubs' port (2026-11-06) | PPK2 on the port the hubs used | one capture: 83,347 (16.65 percent lost); PPS 0/23; D1 0/29 | - |

Raw rates count samples against the captures' read timestamps (gate: within
0.1 percent of 100,000). PPS: complete intervals within 50 samples of 100,000;
behind the hubs and the HAT every one held 100,001 or 100,002, except one
startup interval below. D1: steady-state frames whose serialized Unix time is valid
and on time. Pipeline: contiguous second blocks with exact 1 ms steps, no D1
error and no missed PPS edge; each run's initial partial PPS interval warns.

- **Startup frame.** Hub C's 30 s run started 60 ms before a PPS edge: its
  first D1 frame decoded as garbage and was ignored as not on time, its first
  complete PPS interval held 99,998 samples, and the CSV starts one second
  later (28 contiguous seconds instead of 29). This is the collector's
  startup path (`data_collector/decoders.py`), also seen on CM4 nodes
  without a hub in October 2026; the steady state was clean.
- **Missed re-enumeration behind hub C.** The PPK2 re-enumerates at the end
  of every acquisition. With its port empty, the hub runtime-suspends at once
  (`autosuspend_delay_ms` 0), and in 7 of 25 resets (6 of 20 in a dedicated
  test of short captures) it did not wake when the PPK2 reattached. The
  PPK2 then stays absent and the next acquisition fails with
  `device_not_found`, recording nothing. Anything that resumes the hub
  (reading its port's `disable` attribute in sysfs, or replugging the hub)
  brings the PPK2 back at once; the other resets reattached within 0.4 s. Hub B
  reattached after all 5 of its resets, and hub A's runs all found the PPK2.
  Behind the HAT, whose hub has the same autosuspend setting, the PPK2
  reattached after all 25 resets (20 short captures and the 5 acquisitions);
  the kernel reported its new device within 0.6 s of each disconnect.
  Disabling the hub's runtime autosuspend was not tested.
- **Power.** Both bus-powered hubs pass, so the hub needs no external
  supply. The CM5 logged a two-second under-voltage when hub C was
  hot-plugged and another at boot; none during any acquisition
  (`vcgencmd get_throttled` keeps both as sticky bits, `0x50000`). With the
  HAT powered from its 40-pin header, the CM5 logged no under-voltage
  (`get_throttled` read `0x0` before and after the HAT's runs), and none of
  the HAT's four ports reported an over-current.

The hub's transaction translator changes the full-speed scheduling path.
This is consistent with the [Raspberry Pi maintainer's observations](https://github.com/raspberrypi/linux/issues/6141#issuecomment-2457483587)
of direct-port bulk-IN polling gaps disappearing behind a hub, provisionally
attributed to microframe scheduling. The mechanism remains an explanation
consistent with the evidence, separate from the upstream DMA-corruption fix.
Pi 5 hardware was not tested, and its missing `sync_out` and existing GPIO
limitations remain.

DUT: externally supplied 5 V astable blinking LED circuit, 2 x 10 uF,
2 x 2N2222, 2 x 10 kOhm and 2 x 100 kOhm. High-side series measurement:
supply positive -> PPK2 current path -> DUT -> supply return. Ampere-meter
mode only. Raw: `tests/tools/capture_raw_fixture.py --seconds 30
--read-times` with explicit non-fixture paths, five seconds between runs.
Pipeline: `monitor.py --device D3955D0A -m ampere_meter -t N -s 1000 -V -f PATH`
for N = 30 and 300, two minutes after the raw-data transfer for PTP to
settle. Compare transport integrity across these sessions; DUT waveforms
need not match.

## Benches

| Host | Board, OS | Device | PTP owner | Notes |
|------|-----------|--------|-----------|-------|
| x86_64 dev PC | Ubuntu 24.04 | Since 2026-12-08: PPK2 `CEEE1D3DB694` (**ampere-meter only**, no DUT) and, since 2026-11-16, an MCP39F511N on an ADM00706 demo board (MCP2221 USB bridge, `/dev/serial/by-id/usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00`). Until 2026-12-07, when it moved to another machine: the Adecwatts MV2 tri master `02001109`, 6I `04001121` / `04001122` / `04001123`, the MCP39F on its two monitors | none; the PPK2 runs with `--no-pps-ptp`, records drivers use the host clock | No persistent container since 2026-12-06, when both were removed, their deployment directories kept. The wizard's Docker install of the PPK2 and the MCP39F ran here on 2026-12-11 and was removed afterwards ([Status](#status)). Until 2026-12-06: two persistent unprivileged containers, restart `unless-stopped`, both deployed by `install-docker.sh --ptp none` at `d7d55ff` on 2026-11-18: the MV2's `monitoring-service` (Compose project `monitoring`, `/opt/monitoring-docker`, control/data `127.0.0.1:9000` / `127.0.0.1:9001`; first installed through the maintainer-operated GitLab `.run` wizard on 2026-11-02, `b38c28e`, Adecwatts `fe22ecd`, whose thirty-second rich capture received all 39,728 records, 17 series, no lost frames or dropped data) and the MCP39F's `monitoring-mcp39f` (project `monitoring-mcp39f`, `/opt/monitoring-mcp39f-docker`, `127.0.0.1:9100` / `127.0.0.1:9101`; updated to `0512e90` on 2026-11-19 for ADR 0024's accumulation interval N). V5 ran the MCP39F through a service started by hand on 127.0.0.1:19000 / 19001, before its deployment. Installer follow-ups [F01-F06](adr/0019-install-wizard-in-a-self-extracting-file.md#wizard-follow-ups-f01-f06-2026-11-02-validation). |
| `custom-22` | Raspberry Pi CM4, Debian 13 arm64 | PPK2 `E761E53F` | host units (`ptp4l-client`, `phc2sys-client`, `pps-enable`), linuxptp 4.2, since 2026-11-06; the service in the `monitoring-service` container (`--ptp host`) | DUT externally powered: **ampere-meter only, never source mode**; `5b21b63` installed from an archive on 2026-11-07, PPS proven through the service (20 s at `-s 100`: 18 contiguous seconds of exactly 100 rows); before, `23a3772` from 2026-11-06 (until then the container ran the stack); no forge credentials on the node |
| `custom-23` | Raspberry Pi CM4, Debian 13 arm64 | PPK2 `E6F6FC62` | host units (`ptp4l-client`, `phc2sys-client`, `pps-enable`), linuxptp 4.2, since 2026-11-06; the service in the `monitoring-service` container (`--ptp host`) | DUT externally powered: **ampere-meter only, never source mode**; `5b21b63` installed from an archive on 2026-11-07, PPS proven through the service (20 s at `-s 100`: 19 contiguous seconds of exactly 100 rows); before, `23a3772` from 2026-11-06 (until then a pre-ADR-0013 image whose container ran the stack) |
| `wifi-sut-1` | Raspberry Pi CM4 on an IO Board 4, Debian 13 arm64 (since 2026-10-28: the former CM4, Debian 12, failed) | PPK2 `FC637F17` since 2026-10-15; its PicoScope 2206B MSO `13033/0024` and current sensor unplugged since then | host units (`ptp4l-client`, `phc2sys-client`, `pps-enable`), linuxptp 4.2; the service in the `monitoring-service` container (`--ptp host`) | the PPK2 in series with the 3.3 V of a PCIe WiFi card in a LattePanda Mu: **ampere-meter only** (A19); installed from an archive |
| `cm5` | Raspberry Pi CM5 Lite on an IO Board 5, Debian 13 arm64, kernel 6.18.50 (since 2026-10-29), EEPROM 2026-09-25 (updated 2026-10-30) | PPK2 `D3955D0A48FB` | host units (`ptp4l-client`, `phc2sys-client`, `pps-enable`), linuxptp 4.2; the service as the host unit `monitoring-service` (bare metal, `--ptp host --tcp-service`); `systemd-timesyncd` disabled | DUT externally powered: **ampere-meter only, never source mode**; installed from an archive; follows its own LAN's grandmaster (`d83add.fffe.dffc47`), not `custom-24`; PHC = the PHY's `/dev/ptp0` (`SYNC_OUT`). **USB hub workaround:** the PPK2 goes through an external USB 2.0 or USB 3 hub, powered or bus-powered, or the Waveshare USB HUB HAT; three hubs (2026-11-02, 2026-11-06) and the HAT (2026-12-06) pass, direct USB loses about 16.6 percent. The PPK2 sits behind the HAT, left in place after its validation on 2026-12-06; from 2026-11-06 until the HAT was fitted (date not recorded) it sat behind hub B (bus-powered USB 2.0, Genesys `05e3:0608` rev 9.01). See the CM5 USB hub workaround above |
| `custom-24` | Raspberry Pi CM5 Lite, Debian 13 arm64 | none: the PTP grandmaster | itself (`ptp4l-grandmaster`, `phc2sys-grandmaster`), linuxptp 4.2 | shared infrastructure, read-only for this project except its PTP units' boot order (2026-10-16) and its announced UTC offset (2026-10-20), both below; serves `eth0` (`custom-22`, `custom-23`) and VLAN 472 (`wifi-sut-1`) |

All three slaves follow `custom-24`, which has no external reference,
through switches that are not PTP-aware; `custom-22`, `custom-23` and
`custom-24` sit on 100 Mb/s ports. A read-only review on 2026-10-13 found:

- **Time source.** `phc2sys -s CLOCK_REALTIME -c eth0 -O 0` slaves the
  grandmaster's PHC (`/dev/ptp0`, the BCM54210PE PHY's clock) to its system
  clock, which nothing disciplines: an Ansible run synchronized it once from
  `ntp1.unistra.fr` on 2026-10-13 and left `systemd-timesyncd` stopped but
  enabled, so a reboot brings NTP back. `/dev/pps0` is the PPS source of the
  MAC's unused clock (`/dev/ptp1`) and records no event: there is no GNSS.
  The slaves' system clocks read 1.2 to 1.3 ms behind `ntp1.unistra.fr`
  (round trip 2.3 to 2.5 ms).
- **Boot order (2026-10-16).** A reboot at 13:45 brought NTP back, but both
  PTP units started 15 s after boot, after the network only. Until NTP's
  first synchronization, 35 s after boot, the grandmaster served the time
  its clock restored at boot: the one `systemd-timesyncd` saved when it was
  stopped on 2026-10-13, 2.96 days old. It then stepped 256 037 s forward.
  Slaves with `--step_threshold=1`, such as the units in `services/`,
  followed both steps; the LattePanda's ptp4l, without one, stayed days off
  (ADR 0014 A2). Since then, drop-ins order both units after
  `time-sync.target`, and `systemd-time-wait-sync`, enabled with a 5 min
  limit, holds that target until NTP's first synchronization; past the
  limit, PTP starts on the unsynchronized clock as before. Untested until
  the next reboot. Whether an Ansible playbook manages these units is not
  known: a run may revert the drop-ins.
- **What it announces.** clockClass 248, timeSource 0xA0 (internal
  oscillator), not traceable: all true. `ptpTimescale 1` is not: through
  `-O 0` the PHC holds UTC, not TAI. Until 2026-10-20 it also announced a
  37 s UTC offset, marked invalid. Our slaves ignore it (`phc2sys ... -O 0`,
  `services/`, `docker/entrypoint.sh`), but the testbed's standard client
  units (`phc2sys -s <if> -c CLOCK_REALTIME -w -m -q --step_threshold=1`, no
  `-O`), which other machines on this network run, applied it and read
  UTC - 37 s. Since 2026-10-20 11:55:58 UTC, by the maintainer's decision
  (one timescale on the whole network, UTC, with no client-specific
  setting), `utc_offset 0` in `ptp4l-gm.conf`'s `[global]` makes it announce
  `currentUtcOffset 0` (still marked invalid): a client that applies the
  announced offset (`phc2sys -a`, or `-w` without `-O`) now reads UTC too.
  The PHC and the grandmaster's `phc2sys -O 0` did not change: the
  `-O 0` slaves saw no step, ptp4l stayed SLAVE. The LattePanda, on the
  testbed's units since 09:00 UTC that day, stepped +37 s at 11:56:02 UTC:
  its timestamps from about 09:00 to 11:56 UTC on 2026-10-20 are UTC - 37 s.
  As with the boot-order drop-ins, an Ansible run may revert the setting. A
  GNSS-disciplined grandmaster is planned.
- **Profile.** Domain 0, UDPv4, end-to-end delay, hardware two-step
  timestamps, Sync every second and Announce every 2 s: what the slaves'
  defaults expect. `--ptp_minor_version=0` sends PTP 2.0 messages; no
  software in the chain needs it (linuxptp 3.1.1 and the kernel's classifier
  check only the major version), and its reason is not recorded; A15 found
  a likely one: with linuxptp 4.x's default, 2.1, a slave's BCM54210PE
  returns no transmit timestamp. Of
  `/etc/linuxptp/`, only `ptp4l-gm.conf` is in use.
- **Where the slaves' error comes from.** Reading the grandmaster's PHY clock
  over MDIO takes 210 to 220 us, sometimes about 150 us. phc2sys assumes the
  middle of that window, so each fast read shifts the measured offset by
  about 33 us and its servo kicks the PHC by up to 66 ppm (offsets 19 us rms
  since 2026-10-10). Every slave follows that wander. Over 5 minutes, the
  per-Sync ptp4l offsets of `custom-22`, `custom-23` and `wifi-sut-1` were
  16 us rms each, yet differed from one another by only 0.7 to 0.9 us rms
  (correlation 1.00), across different links and VLANs; an 8 s window
  without a fast read gave 94 ns rms. The slaves' phc2sys offsets (16 us rms)
  follow the same wander (correlation 0.88 to 0.97 between nodes), not their
  own PHC read delay (24 to 44 us, uncorrelated with the offset).
- **Transients.** Each millisecond event of 2026-10-12 (ptp4l rms up to
  22 ms, path delays in milliseconds) came within seconds of a bulk transfer
  to a bench node, sometimes on the node not receiving
  it, while the grandmaster's own offsets stayed under 76 us: queueing on the
  shared 100 Mb/s path. Leave a minute or two between a transfer to any of
  these nodes and a PPS/PTP run.

What this means for the data: a PPS edge comes from the slave's PHC, so it
carries ptp4l's error, plus any path asymmetry, which ptp4l cannot see.
Between nodes, the grandmaster's wander is common and largely cancels (under
1 us rms as ptp4l measures it; two nodes' PPS on one scope would measure it
directly); against UTC it does not, and it makes the PPS periods wander by a
few samples. The second label comes from the system clock (`unix_time`),
whose error of tens of microseconds is far inside its margin: the 318 ms
frame only has to complete within the second it labels. Judge PPS/PTP runs
on their structure (contiguous seconds, rows per second, grid, epoch), not on
sub-microsecond timing.

From 2026-10-13 the NE555 stretcher of `custom-23` was lent to `wifi-sut-1`
(A7), which made PPS/PTP runs on `custom-23` invalid. It is back: on
2026-11-06 a 20 s PPS/PTP run there at 100 rows/s gave 18 contiguous seconds
of exactly 100 rows, each starting at `.000000`.

A node is left as it was found: stopping a service or a container for a test
is fine, as long as it is restarted afterwards, and so is the GPIO17 state
(see [Pitfalls](#pitfalls)).

## Wiring

Both devices take the same three signals, so one host can carry both (V3):

| Signal | From | To | Notes |
|--------|------|----|-------|
| PPS | the PHC's `SYNC_OUT` pin (BCM54210PE), through a NE555 monostable | PPK2 D0, PicoScope PORT0 D0 | `SYNC_OUT`'s pulse is 4 us, fixed in the PHY, shorter than the 10 us sample interval; the NE555 stretches it to about 30 us (T = 1.1 R C), three samples, with a fixed delay of about 255 ns ([`../documentation/monitoring_FR.md`](../documentation/monitoring_FR.md), 6.2.3) |
| Unix time | GPIO17 (`unix_time`, RS232 110 baud, 32 data bits, even parity, 1 stop bit) | PPK2 D1, PicoScope PORT0 D1 | one frame per second |
| Ground | the Pi | the NE555, the device | common ground |
| Logic reference | the Pi's +5 V | PPK2 logic port VCC | sets the PPK2's input threshold; without it no edge reached D0 on `wifi-sut-1` (A19) |

- `pps-enable.service` arms the PPS: `testptp -d /dev/ptp0 -L0,2` (pin
  function), then `testptp -d /dev/ptp0 -p 1000000000` (one pulse per second),
  and again once ptp4l is SLAVE (`services/pps-enable.sh`).
- PicoScope PORT0's logic threshold is 9000 counts, about 1.37 V, suited to
  3.3 V logic; the NE555's pulse reads 4.43 to 4.56 V on CH B (A7).
- Current: the PPK2 sits in series with the DUT's supply (ampere-meter
  wiring), its ground joined to that supply's. The PicoScope reads a sensor on CH A: a shunt and an op-amp
  subtractor, nominally 0.025 ohm and a gain of 12, i.e. 0.3 V per ampere.
- For V2's alignment check only, the stretched PPS also goes to CH B.

## Preparing a session

1. **One PTP owner.** Either the host units or the container, never both. On
   a host with the units, `sudo pmc -u -b 0 'GET PORT_DATA_SET'` must report
   `portState SLAVE` before any PPS/PTP run.
2. **The PPS is armed after SLAVE.** Arming it earlier can leave it dead
   without an error. `pps-enable` and the container both re-arm it by
   themselves once ptp4l is SLAVE (`journalctl -u pps-enable -b`: `ptp4l is
   SLAVE; re-arming the PPS`; ADR 0016 A1). Before `90a4224` the host's did
   not: after a boot, once ptp4l was SLAVE, `sudo systemctl restart
   pps-enable`.
3. **The environment has the board extra.** On a CM4:
   `uv sync --extra cm4 --extra ppk2 --extra picoscope --group dev` (only the
   drivers the host carries). Without `gpiozero`, `monitor.py` warns
   `PPS/PTP (unix_time/gpiozero) is not available ... Forcing --no-pps-ptp
   mode` and a PPS/PTP run silently becomes a `--no-pps-ptp` one.
4. **Nothing holds the device.** No `process.pid` in the checkout, no service
   session (on the PPK2 nodes, `docker top monitoring-service` shows no
   `monitor.py`). A PicoScope held open by another process is not even listed.
5. **Note the node's state**: services, containers, `pinctrl get 17`.

Every run below logs to stderr; `-V` is needed for the `PPS period` and Unix
time lines the timestamp checks read. Output rows are
`<epoch>.<offset_us> ; <current_mA>`.

## Checking the output

The same checks serve V1 and V2, with `run.csv` the output (`-f`) and `run.log`
the stderr of a `-V` run:

```sh
# Rows per second: each written second gives N rows at full rate (99 500
# to 100 500), else min(-s, N), N being its PPS period or, for a period split
# at a single missed edge, its half; uniq -c adds up two periods written under
# one label (as after a resync by -1)
cut -d. -f1 run.csv | uniq -c
# Contiguous seconds: prints nothing when there is no gap
cut -d. -f1 run.csv | uniq | awk 'NR > 1 && $1 != p + 1 {print "gap after", p} {p = $1}'
# Strictly increasing, unique timestamps
cut -d' ' -f1 run.csv | LC_ALL=C sort -c -u && echo increasing
# Offsets at a reduced rate -s that divides 1 000 000: row i of each second at
# i * 1 000 000 / -s us or up to 10 us before it (ADR 0026; grid 10000 for -s 100)
awk -F'[. ]' -v grid=10000 '$1 != s {s = $1; i = 0} {g = i++ * grid} $2 > g || g - $2 > 10 {bad++} END {print bad + 0, "off the grid"}' run.csv
# PPS periods, in samples
grep -oE '^INFO.*PPS period = [0-9]+' run.log | grep -oE '[0-9]+$' | sort -n | uniq -c
# Timestamp faults: anything but the startup ones below is a failure
grep -E 'no Unix time frame|late in second|second frame in second|does not match|labels kept|missed PPS edge|off its length|labels resynced|no pps after|no on-time Unix time|Ignoring first Unix time|unable to find first' run.log
```

Expected (ADR 0015's log lines, from `e72eb26`, and its amendment 4's; older
runs log ADR 0005's and 0009's, `corrected value` and `possible timestamp
drift`):

- The first second written is the anchor, `FIRST Unix time found: <epoch>`
  (the next one when that line adds `before the first PPS edge`):
  a frame read during the second it carries, near `date +%s` at the start.
  Each later second is the previous plus one, counted from the PPS edges,
  and each is confirmed by `UNIX time (IN): <that second>`.
- At startup only: `Ignoring first Unix time <v> read at <t>: not on time`
  when the first frame decodes wrong, late or from before the start, or
  `unable to find first unix time` when it
  does not deserialize at all (the next on-time frame anchors; A10, A11).
  Before ADR 0026's amendment 1, also `not enough samples` at full rate when
  the partial second before the first PPS edge, never written, held fewer
  than 98 000 samples.
  Up to `e72eb26`, a run inside a hold that followed a full-rate run also
  logged up to about 130 `no pps after` lines around its first PPS edges: it
  started on about 0.4 s the PPK2 had queued before it, at times with one of
  the previous run's edges inside (A22, A24). Since
  `fdcdc9e` it starts on its own samples, as a standalone run does.
- No `no Unix time frame` (a frameless period: the sender skipped a second;
  its rows still carry their own second), `late in second`, `second frame in
  second`, `does not match` or `labels kept` (a frame that disagrees with its
  second; the labels stay), `missed PPS edge` (a warning when the count
  advances by exactly two and each half is within 500 samples of 100 000:
  the period split into two seconds; an error for any other advance of two
  or more: its rows dropped; ADR 0015 amendment 5; a period within 500
  samples of 100 000 is never one, amendment 6),
  `PPS period off its length` (a period more than 500 samples off 100 000,
  its rows dropped: a spurious PPS edge, a gap or a PTP step; ADR 0015
  amendment 4) or `the anchor's period is off its length`, `labels resynced`
  (three on-time frames moved the labels), and no `no pps after` past the
  first edge.
- `PPS period` lines below 100 000 samples are also logged as warnings:
  that is the detector's threshold, not a fault. The criterion is V2's
  100 000 +/- 10.
- At a reduced rate (`-s` below 100 000), exactly `-s` rows in each whole
  second that holds more than `-s` samples; for an `-s` that divides
  1 000 000, row i at `i * 1 000 000 / -s` us or up to 10 us before it. **At full rate a second holds one row per sample of its
  PPS period** (ADR 0026, which supersedes A8's "at most 100 000"): the rows
  per whole second are the `PPS period` values of the log (for a period
  split at a single missed edge, `n // 2` and `n - n // 2`), sample j of N at
  `j * 1 000 000 / N` us rounded half up. A second of 99 998 samples gives 99 998 rows,
  one of 100 003 gives 100 003, both ending at `.999990`; the offsets leave the
  10 us grid unless the period holds exactly 100 000 samples.

## V1 -- PPK2 regression

When: after a change to `monitor.py`'s open path, the reader, the collectors,
the decoders, `drivers/ppk2_adapter.py`, the PPK2 driver or the install. Run it
on `custom-22` and `custom-23`, in ampere-meter mode.

1. **Default tier on arm64**, golden master included:
   `uv run --extra cm4 --extra ppk2 pytest`.
2. **Device tier, ampere-safe**:
   `uv run --extra cm4 --extra ppk2 pytest --run-ppk2 -m ppk2 -k "not TestSourceModeSampling"`
   gives 5 passed, the rest deselected; without the `picoscope` extra, the
   two modules that need numpy also report as skipped (A10). Never
   `--run-rpi4` or `--run-docker` there: they drive the PPK2 in source mode.
3. **`--check`**: `python monitor.py --check` prints
   `ok: ppk2/PPK2: serial <serial> at /dev/ttyACM0`.
4. **PPS/PTP, `-s 100`, 20 s**:
   `python monitor.py -t 20 -s 100 -V -f run.csv 2> run.log`.
   Pass: 19 contiguous whole seconds (18 when the gate rejects the first
   frame), exactly 100 rows in each, on the 10 000 us grid or up to 10 us
   before it (ADR 0026), strictly
   increasing, the epoch near now, faults only at startup. On these benches
   a PPS period holds 99 996 to 100 004 samples (ADR 0013, 2.6).
5. **`--no-pps-ptp -s 1000`**: `python monitor.py -t 10 -s 1000 -npps -f run.csv`.
   Pass: 1 ms between rows. Some steps read 999 or 1001 us: the timestamps
   are `first + i * 10 us` in a float, whose resolution at today's epoch is
   about 0.24 us, printed to the microsecond.
6. **`--power-only`, then `--power-off`**: `python monitor.py --power-only` in
   one shell keeps the DUT powered; `python monitor.py --stop` in another is
   refused and the DUT stays powered; `python monitor.py --power-off` ends it,
   the DUT is powered off and `process.pid` is gone (ADR 0020).

## V2 -- PicoScope

Once per model: the PS2206B MSO since S9, the PS2205 MSO in S15. Every
PicoScope run needs the transfer function, so the bench runs use
`--pico-shunt-ohm 1 --pico-gain 1`: each row's milliamperes are then CH A's
millivolts. Below, `PICO` stands for
`python monitor.py --driver picoscope --pico-range-mv 5000 --pico-shunt-ohm 1 --pico-gain 1`.

### Discovery

| Check | Command | Pass | Status |
|-------|---------|------|--------|
| Model and serial | `PICO --check -V` | `ok: picoscope/PicoScope 2206B MSO: serial 13033/0024`; the log names the variant and `MaximumValue 32512` | pass (A2, A5) |
| Unknown variant | `PICO --check` with the model's entry renamed in a scratch copy of `picoscope_mso/models.py` | `unsupported_model`, naming the variant | pass (A2) |
| Held by another process | `PICO --check` while a stream runs | `device_not_found` | pass (A2) |
| Unknown `--device` | `PICO --device NOPE/0000 --check` | `device_not_found`, listing the connected unit | pass (A2, A6) |
| Unplugged | `PICO --check`, unit unplugged | `device_not_found` | pending: someone at the bench |
| Two units | `PICO --check`, then with `--device <serial>` | `multiple_devices` listing both, then `ok` for the one named | pending: S15 |

### Missing pieces

`python monitor.py --list-drivers` reports each, touching no hardware:

| State | Report |
|-------|--------|
| No `picoscope` extra (`uv sync --extra ppk2`) | `picoscope: not usable: error[driver_dependency_missing]: picoscope: Python module 'picosdk' is missing`, hint `uv sync --extra picoscope ...` |
| The extra, no `libps2000a` | `error[driver_dependency_missing]: picoscope: native library libps2000a cannot be found (...)`, hint to install it from Pico's packages |
| Submodule deinitialized (an empty `picoscope_mso/`) | `error[driver_not_installed]: picoscope: driver package 'picoscope_mso' is missing or not checked out`, hint `git submodule update --init picoscope_mso` |

All three pass on the dev PC (x86_64, Python 3.12, 2026-10-13, S14); the
default tier also covers them with a fake picosdk. A `libps2000a` installed
but missing from the `ldconfig` cache gives the second report too: see the
[installation details](installation.md#picoscope-sdk-libps2000a).

### Initialization

- The unit streams at exactly 10 us, or the run fails with
  `device_init_failed` naming both intervals. Pass (A3: `RunStreaming` sets
  10 000 ns in every stream).
- `MaximumValue` is logged (`-V`). Pass (A2, A5).
- A range the model lacks: `PICO --pico-range-mv 3000 --check` gives
  `invalid_configuration`, naming the model and its ranges. Pass (A5).

### Analog

- **DC level, pending.** With a DC reference on CH A, on three ranges, record
  4 s each with the driver's capture tool, from the directory above
  `picoscope_mso`:
  `python -m picoscope_mso.tools.capture_fixture --range-mv <range> --seconds 4 --out dc-<range>.raw.gz`,
  and convert the reads with `picoscope_mso.convert.adc_to_volts`. Pass: the
  mean within +/-(3 % of full scale + 200 uV) of the reference, plus the
  reference's own uncertainty (A3). Then freeze `convert.py` with a golden
  master built from one of these fixtures (pending).
- **Over range, pass (A3).** A signal above the range (the sine's 2.4 V peaks
  on +/-1 V) logs a warning at the first block over range and the count of
  such blocks when the stream stops; clipped samples read `MaximumValue`.

### Digital

All pass on the PS2206B MSO (A7), through a bench script that streams with the
driver's `Stream`, extracts D0 and D1 with `digital_line` and, for the
alignment only, enables CH B (the driver keeps CH B disabled and offers no
option for it, A4).

| Check | Procedure | Pass |
|-------|-----------|------|
| D1 static | `pinctrl set 17 op dl`, stream 5 s; then `op dh` | D1 0 in every word, then 1 |
| D0 static | stream with the PPS on | D0 low but for its pulses (the PPS is not turned off, maintainer decision, A7) |
| D1 edges | toggle GPIO17 a known number of times during a stream | as many rising and falling edges |
| D0 edges | stream 5 to 120 s | one rising edge per second, pulses of 3 or 4 samples |
| Alignment | the PPS on CH B and D0, 20 s | every CH B crossing of 1.37 V on the same sample as D0's edge |
| PPS periods | stream 120 s | every period 100 000 +/- 10 samples (99 997 to 100 003 measured) |

V2 first asked for a Pi PWM square wave on D0 for the edge count; the PPS on
D0 and GPIO17 pulses on D1 replace it (A4).

### Timestamps

A 60 s PPS/PTP run at full rate, and one at a reduced rate:

```sh
PICO -t 60 -s 100000 -V -f full.csv 2> full.log
PICO -t 60 -s 100 -V -f s100.csv 2> s100.log
```

Pass ([Checking the output](#checking-the-output)): every PPS
period 100 000 +/- 10 samples; contiguous seconds, `-s` rows in each at
`-s 100`, one row per sample of the PPS period at full rate (ADR 0026); the first frame
passes the ADR 0005 gate and every later decode is the previous plus one.
`-t` counts from the reader's start, which includes the unit's 3.5 s open, so
`-t 60` writes about 55 whole seconds. Pass on the PS2206B MSO (A8: periods
99 997 to 100 002).

`--no-pps-ptp`: `PICO -t 20 -s 1000 -npps -f run.csv` gives rows 1 ms apart,
and at full rate every sample 10 us apart. Pass (A5).

### Through the service

The service runs bare metal, its endpoints on the loopback:

```sh
MONITORING_CONTROL_ADDR=127.0.0.1:9000 MONITORING_DATA_ADDR=127.0.0.1:9001 \
    setsid .venv/bin/python -m service.server > service.log 2>&1 < /dev/null &
python -m service.client_example --driver picoscope --device 13033/0024 \
    --pico-range-mv 5000 --pico-shunt-ohm 1 --pico-gain 1 --time 20 --samples 1000 > rows.txt
```

The client prints the argv the service spawned (`--driver picoscope ...`,
without `--no-pps-ptp`), then the rows, and returns once `status` is `idle`.
Check `rows.txt` as above; for the `PPS period` and Unix time lines, send the
`start` with `"verbose": true` (the client has no option for it) and read
`service.log`, which holds `monitor.py`'s output. Pass: as for the command
line, and the session leaves no `process.pid`. A refused request
(`power_only` with `picoscope`, a `voltage`, no transfer function) is answered
`invalid_params` and spawns nothing. Pass with `pps_ptp` false (A6) and true
(A9).

**In the container.** The same client, against an image built with the
PicoScope ([`../docker/README.md`](../docker/README.md#build)) and run as the
deploy compose file does, its endpoints on the loopback. The container uses the
same ports and runs its own PTP: first stop the service above and, on a host
with them, the units, and restore them afterwards as in
[Preparing a session](#preparing-a-session):

```sh
docker build -f docker/Dockerfile --build-arg DRIVERS=ppk2,picoscope -t monitoring-service:pico .
sudo systemctl stop pps-enable ptp4l-client phc2sys-client
docker run -d --name monitoring-pico --network host --privileged --stop-timeout 35 \
    -v /dev/bus/usb:/dev/bus/usb -e PTP_IFACE=eth0 \
    -e MONITORING_CONTROL_ADDR=127.0.0.1:9000 -e MONITORING_DATA_ADDR=127.0.0.1:9001 \
    monitoring-service:pico
```

Wait for `ptp4l is SLAVE; re-arming PPS` in `docker logs monitoring-pico`,
then a minute or two, and read the log there instead of `service.log`. The
session's `process.pid` is the container's (`/opt/monitoring`), not the
host's. Pass as above, with `pps_ptp` false and true (A13). The container
`install-docker.sh` deploys with `DRIVERS=ppk2,picoscope` passes the same,
through `docker-compose` 1.29.2 or Compose v5 (A14).

### Failures

- **Unplugged mid-run, pending.** Unplug the unit during a run. Pass: the run
  tears down, removes `process.pid` and exits with status 1, reporting
  `device_init_failed` from `ps2000aGetStreamingLatestValues` with its status.
  The reader's `read()` has no stall timeout, so also check that it does not
  keep polling a unit that sends nothing.
- **Reader killed, pass (A5).** `kill -KILL` the reader (its PID is in
  `process.pid`) once the unit is open: the run ends within a fraction of a
  second, `process.pid` removed, the rows up to the kill written, status 1 (0
  when this was run, before ADR 0014's A7); the next `--check` and run open
  the unit. Never kill it during its 3.5 s
  open (see below).

## V3 -- Runtime selection

One host with both drivers installed (`DRIVERS=ppk2,picoscope`, plus
`libps2000a`) and both devices on the same PPS, GPIO17 and ground:

- `python monitor.py --list-drivers` shows both `usable`.
- `--driver ppk2` and `--driver picoscope` runs, one after the other, each
  meet their own criteria (V1 step 4, V2 timestamps).
- A run without `--driver` uses the PPK2.

Pending: no host carries both devices yet (ADR 0013, question C).

## V4 -- Adecwatts MV2

The MV2 is a records driver ([ADR 0021](adr/0021-record-drivers.md)): no
PPS/PTP, host-clock timestamps, legacy or rich lines. Its bench was the
x86_64 dev PC until 2026-12-07, with an MV2 tri master `02001109` and three 6I `04001121` to
`04001123` on one RJ chain, two loads (monitor A on the master's I1 and on ch1
of every 6I, monitor B on I2 and ch2), the master's CP2102 at
`/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0`.
The procedures, H1 to H19, and their results live in the driver's
[`docs/hardware-testing.md`](https://github.com/icube-inetlab/adecwatts-api-python/blob/HEAD/docs/hardware-testing.md); the
measured rates in its [`docs/capabilities.md`](https://github.com/icube-inetlab/adecwatts-api-python/blob/HEAD/docs/capabilities.md).
Through monitoring, on the host and in the container (unprivileged override,
`MONITORING_PTP_STACK=none`):

- `monitoring --driver adecwatts --driver-config <toml> --format rich --check`
  prints `ok: adecwatts/MV2: serial 02001109 at <port>`; `--list-drivers`
  shows `adecwatts: usable`. The default legacy format takes exactly one
  channel: with the bench TOML's eight, `--check` needs `--format rich` or
  `--channels`.
- A legacy run of one master channel writes about 25 rows/s, of one 6I channel
  about 100 rows/s, plausible mA; `-s 10` exactly 10 rows/s per series.
- A rich run across modules gives one `seq` per half-cycle and a `t` that
  never decreases; a 30-minute soak loses no frame.
- The service: `start` with `driver: adecwatts`, `stop`, `last_run.rows`
  equal to the lines received; a refused `pps_ptp: true`.
- Failures: a missing port (`device_not_found`), a wrong block count
  (`device_init_failed`, naming both counts), a busy port.

Status (2026-10-28): pass on the dev bench in P5 of the Adecwatts effort
(H2 to H19, the 5-min rate runs, the 30-min soak, the service's `stop` and
its refused `pps_ptp: true`), in the driver's `docs/hardware-testing.md`.
Not run: an image without the extra, the next run after a SIGKILLed reader,
an unplug in the middle of a monitoring run, a slow link (table above).

## V5 -- MCP39F511N

Host-only on the x86_64 dev PC, using spare loopback service ports: the permanent MV2
container and all bench services stay untouched. One owner per serial port.
The driver sent only the ID probe and allowlisted register reads. Its TOML
declares the board's register resolutions; 50 Hz and accumulation N=4 were
then the only ones supported. `--device` selects a configured name, not a
hardware serial. Since ADR 0024 each run's `-s` picks N (0..4) and its start
writes it (last bullet below).

P6 ran them on 2026-11-17 (driver `4a11963`, monitoring `553634c`, the
service on 127.0.0.1:19000/19001); commands, figures and verdicts are M4 to
M13 of the driver's
[`docs/hardware-testing.md`](https://github.com/icube-inetlab/mcp39f-api-python/blob/HEAD/docs/hardware-testing.md):

- Five-minute MCP39F and MV2 captures on the two monitors (M4): U -1.71 %,
  I +4.28 % and +4.09 %, P -1.87 % and -1.75 % against the MV2, recorded
  without changing calibration or acceptance limits. U and I exceed the sum
  of the two meters' percentage terms (1.5 % and 2 %); which meter is off is
  not known.
- With the maintainer operating each load (M5): channel 1 is monitor B,
  channel 2 monitor A; the MCP39F's edges came 41 to 298 ms after the MV2's,
  within one result period plus one poll.
- A 30-minute rich soak through the service (M6): 0 failed polls of 90001,
  every line received, latency to the consumer median 3.6 ms, CPU 4.8 % of a
  core. `-s 1` and `-s 3` in both formats (M7): exactly N rows per complete
  second per series; the first bucket's `t` can precede the run record's, as
  with the MV2.
- The host-run service (M8): `start` and `stop`, summary, received lines equal
  to `last_run.rows`, the port released; `pps_ptp`, `samples` 4 and an
  unconfigured driver refused, an undeclared channel refused by the run.
- Configuration, absent, permission and busy-port failures (M9). Mains cut at
  open and mid-run (M10): the mains hint, then silence and restore segments,
  plus two start-up silences of the chip and its first zero and 240 V
  results. USB unplugged mid-run (M11): `port_lost`, the next run works after
  the replug.
- The `--run-mcp39f -m mcp39f` tier (M12): pass. The transmitted bytes (M13):
  only the probe and the allowed read frames.
- The accumulation interval N (ADR 0024; 2026-11-19, driver `15c7821`,
  monitoring `a4ad8e5`, the service run on the host on 127.0.0.1:19200/19201;
  the driver's M14 and M16): every `-s` ran at the N it picks through the
  driver's CLI, `monitor.py` (rich and legacy) and the service, with the
  start's write and its `accumulation_n_set` event only when the chip held
  another N; 0 failed polls; about 50 results per second per series at N=0;
  the opt-in tier passed at N=0 and N=4. A 30-minute N=0 soak through the
  service: every line received, 3 false losses (one per 10 minutes, each one
  result and a new segment), monitoring's reader at 6.2 % of a core. The
  transmitted bytes: only the twelve requests, nothing written by a check.
- A mains cut mid-run at N=0, twice through `monitor.py` (2026-11-20, driver
  `113f607`, monitoring `1d42754`; the driver's M15 and M16): the restart
  guard wrote N=0 back on the restoring reading, which carried
  `device_restored` and `accumulation_n_set` (found 4, set 0) in a new
  segment; the first row 397 to 409 ms later; only the twelve requests, the
  second write 3.5 ms after that reading. Finding: the chip's first results
  after its start-up are out of range at N=0 (396 V, then 272 V, within
  100 ms after the settle; 5 % high at N=4 in M10) and are emitted. The
  follow-up remains open.

Formats and limits:
[`output-formats.md`](https://github.com/icube-inetlab/mcp39f-api-python/blob/HEAD/docs/output-formats.md),
[`capabilities.md`](https://github.com/icube-inetlab/mcp39f-api-python/blob/HEAD/docs/capabilities.md).

## Pitfalls

- **PTP settling.** After the PTP units or the container (re)start, the first
  acquisitions can write no rows or garbage on D1. Wait and rerun before
  suspecting the code: a 12-commit hardware bisect once passed on every
  commit, the tip working 15 minutes later.
- **Two PTP owners.** Two `ptp4l` fight over the NIC's PTP ports and two
  `phc2sys` over the system clock: stop the host units before starting the
  container's PTP, or keep the host's ([`../docker/README.md`](../docker/README.md),
  "PTP: host vs. container").
- **A dead PPS.** `testptp`'s `periodic output request okay` proves nothing.
  A PPS armed before ptp4l is SLAVE stays silent, and so did a container's
  once the host units that had armed it were stopped before the container
  was recreated; the collector then logs `no pps after 100050 samples`, once
  per second of samples, and after 10 s without an edge ends the run with
  `no PPS edge on D0 for 10 s`, exit status 1 (ADR 0017; before, the run went
  on with no row and ended as a success), while `--no-pps-ptp` still streams.
  Only the data shows the PPS. Re-arming it
  (`sudo systemctl restart pps-enable`, or restarting the container) usually
  revives it ([`../docker/README.md`](../docker/README.md)); twice, only a
  reboot did, the second time on `custom-22` after a reboot, with the host
  units: a reboot, then `restart pps-enable` once ptp4l was SLAVE (A23).
  `pps-enable` now does that re-arm by itself (ADR 0016 A1), whose bench saw
  a PPS armed before ptp4l's first PHC step survive it: the cause is unknown.
- **The first open of an idle PPK2.** Sometimes the first acquisition after
  the PPK2 has sat unused for hours misses D0 edges or gets no usable Unix
  time from D1, with the PPS armed and PTP steady; the cause is open. On
  2026-12-12, after about 2 h idle, both `custom-22` and `custom-23` ended
  their first PPS/PTP run with `no PPS edge on D0 for 10 s`; the next runs
  had every edge. On 2026-12-13, after about 2 h 50 min, `custom-23`'s first
  run detected its 20 PPS edges, one about 1024 samples late (periods
  101 022 then 98 973), but accepted no initial Unix time (frames failed to
  decode or decoded to values rejected as not on time): it wrote no row and
  still exited 0 (since ADR 0017 amendment 1 such a run ends after 10 s
  without an anchor, collector exit code 3). On `custom-22` a raw stream as the
  first open showed two PPS edges about 1024 samples late (periods 101 024
  then 98 977, 101 027 then 98 975), while the PPK2's 6-bit sample counter
  (bits 18-23 of each raw word) had no break over its 2 million samples: a
  shift of 1024 samples (4096 bytes) does not break it. In every case the
  next open was clean. Two later first opens on each node, after 2 h and
  3 h idle, were clean (raw streams with a 500 Hz square wave on D1, and on
  `custom-23` a PPS/PTP run), so the idle time alone does not explain it.
  So were the first opens of 2026-12-16 on both nodes, after about
  2 h 30 min idle: raw streams with every D0 period within 2 samples of
  100 000 and every host read 1024 bytes, then PPS/PTP runs of 1900 rows each.
  In `custom-22`'s raw stream of 2026-12-13 each late edge was exactly 1024
  samples late and the next period as much short (their sum unchanged), with
  no data repeated nearby. Later that day, about 3 h after those opens, the
  PPK2 device tier passed on both nodes (its checks open each PPK2 and sample
  briefly in ampere-meter mode); the first PPS/PTP run, 8 s later, saw no PPS
  edge on either node and ended with `no PPS edge on D0 for 10 s` (collector
  exit code 2), PTP steady; the next runs, 17 s later, had every edge.
  On 2026-12-19, after about 6 h idle, the first PPS/PTP runs failed on both
  nodes again: `custom-23` saw no PPS edge on D0 for 10 s (collector exit
  code 2); `custom-22` saw its PPS edges, but its frames either failed to
  deserialize or decoded to values far from the clock (their low bits all
  ones), so none anchored, and it ended with `no on-time Unix time on D1 for
  10 s` (collector exit code 3). The next runs, 5 s later, were clean.
  Plan a throw-away first run after an idle PPK2, and rerun once before
  suspecting the code.
- **PTP transients.** A PTP step (ptp4l rms in milliseconds) shifts PPS
  periods by hundreds of samples and can make the host's Unix time skip a
  second. A period more than 500 samples off 100 000 is dropped (`PPS period
  off its length`, ADR 0015 amendment 4; `missed PPS edge` when the count
  advances by two or more, split into two seconds when it advances by exactly
  two and each half is within 500 samples of 100 000, amendment 5).
  Check ptp4l's log around it and rerun.
- **A skipped Unix second.** Up to `4b2c974`, in a `verbose` run, the
  timestamp sender wrote a log line to the service log between reading the
  clock and clocking out its frame. While the node's SD card writes back a
  burst, such as rows recorded on the node at full rate or a large install,
  that write can block for over 0.68 s. The frame then ended after the next
  PPS edge and the sender skipped a second, with no PTP step (A20, A21).
  Since `e38b32d` the sender writes its log from a thread of its own and
  sends no frame that would start over 0.5 s late (`UNIX time (OUT): <s> not
  sent`): it kept one frame per second through SD stalls up to 5.1 s (A22).
  Up to `84c1968` the collector, keeping its own count, turned a frameless
  period into two PPS periods under one label and labelled every later row a
  second early, or anchored a whole run on a late first frame, with a
  `corrected value: time inconsistency` each second: discard such a run.
  Since `e72eb26` it labels each period from the PPS count (ADR 0015): a
  frameless period keeps its own second, with a `no Unix time frame`
  warning, and a frame not read during its own second never anchors.
- **Tracing the sender.** `strace` on the timestamp sender stretches its
  bits, one of them up to 24 ms instead of 9.09. In A21 that made 2 to 7 % of
  its frames fail to decode, and let three of its self-signals reach another
  thread. It times the sender well, but a traced run's timestamps say nothing
  about an untraced one.
- **The PicoScope's open.** `OpenUnit` takes about 3.5 s in the reader. A
  reader killed (SIGKILL) inside it may leave the unit needing a replug; one
  killed after it leaves nothing behind (A5). Once, a stream started about
  20 s after the previous one closed the unit could not open it, and its
  rerun could (A7): rerun once before suspecting the code.
- **A held unit is invisible.** While a process holds the PicoScope open,
  every other process sees `device_not_found`, `--check` included.
- **PPK2 re-enumeration.** A run started right after another can meet
  `EACCES` on `/dev/ttyACM0` while the PPK2 re-enumerates; the open path
  retries, logging a second `Found PPK2` line. Leave about 5 s between runs.
- **The PPK2's ground and logic reference.** With its ground apart from the
  DUT supply's, the PPK2 read a 5 s sawtooth of 9 to 58 mA from a WiFi card
  that draws a steady 86 mA; with the grounds joined but the logic port's
  VCC unwired, no PPS edge reached D0: a PPS/PTP session then delivered no
  row and logged `no pps after 100050 samples` about 380 times per second
  (A19); since ADR 0017 it logs it once per second and ends after 10 s. Wire
  both before suspecting the PPS.
- **An ampere-meter DUT is power-cycled at every session of its own.** A
  `start` from `idle` powers the DUT on at its start and off at its end, and
  the PPK2 resets when the process exits. A DUT that cannot restart while its
  host runs, like the WiFi card on `wifi-sut-1` (a full power cycle of its
  host, A19), is brought up inside a power-only session instead: `power_only`
  first, then power the devkit, then the LattePanda, then `start` and `stop`
  inside the session as often as needed (ADR 0014). Closing the PPK2's port
  cuts DUT power within 0.3 s, so a killed session powers the DUT off too.
- **Samples queued in the PPK2 inside a hold.** Up to `e72eb26` the PPK2 kept
  measuring until the collector had drained, 11 to 66 s after a full-rate run,
  and queued about 0.4 s it could not send; a hold keeps its port open, so the
  next run inside it started on them, whatever the idle between (A24). The
  PPS/PTP rows stayed clean (ADR 0015); the start logged `no pps after` and
  garbage first frames, and a `--no-pps-ptp` run would be stamped 0.4 s late.
  Since `fdcdc9e` the reader's session stops measuring after its last read.
  To check a start, compare the PPS periods before the anchored edge with the
  time from the start to that edge (A24).
- **GPIO17's baseline.** The digital checks drive GPIO17 by hand, and
  `unix_time` leaves it an input without a pull (`ip pn`). Restore the node's
  baseline afterwards; on `wifi-sut-1` that is an input with a pull-down:
  `pinctrl set 17 ip pd`, so that `pinctrl get 17` reads `ip pd | lo`.
- **`uv sync` prunes extras.** It removes every extra it is not given: a sync
  without `--extra cm4` drops `gpiozero`, and PPS/PTP falls back to
  `--no-pps-ptp` with only a warning.
- **Floating DUT supplies.** The current sensor's ground must be the ground of
  the rail its shunt sits on, joined to every DUT supply's ground. On an
  unearthed bench, a DUT supply left floating put a 50 Hz waveform of about
  2.5 V peak to peak on the subtractor's output, and either of two supplies
  alone drove it out of its linear range (A17). Before a current run, read
  the sensor's output itself with `--pico-shunt-ohm 1 --pico-gain 1` on the
  5000 mV range: no 50 Hz, and about 0 V with no current.

## Recording a run

Record each validation as an addendum to ADR 0013: the question, the setup
(host, unit and serial, Python, picosdk and `libps2000a` versions, wiring,
PTP state), the commands, a table of criteria and results, and any
maintainer decision. Keep scripts and raw data on the bench host and update
the status table above. A records driver's
validation (V4, V5) is recorded in its own repository's
`docs/hardware-testing.md` instead, with the same content, and summarized in
its section here.

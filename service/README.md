# Service demos

One small client per control command and flow of the TCP service
([docs/service-protocol.md](../docs/service-protocol.md)). They need only
Python 3.12's standard library: run them from the root of a checkout, on the
node or on any machine that reaches it.

| Demo | Command or flow | Command line |
|---|---|---|
| `client_example` | `start`, then `stop` on Ctrl-C; the PicoScope and the Adecwatts MV2 too | `python -m service.client_example --time 10 --samples 100` |
| `status_example` | `status`, with `hold` and `last_run` | `python -m service.status_example` |
| `power_only_example` | `power_only`, then `power_off` on Ctrl-C | `python -m service.power_only_example --voltage 3300` |
| `hold_example` | acquisitions inside a power-only session | `python -m service.hold_example --voltage 3300 --samples 1000 10000 --time 10` |

Every demo that reads data prints the rows verbatim on stdout and its progress
on stderr, so `> run.csv` keeps only the rows. `ping` needs no demo:

```sh
printf '{"action":"ping"}\n' | nc 127.0.0.1 9000     # {"status": "ok"}; Ctrl-C if nc waits
```

## Safety: ampere meter only

The demos default to `ampere_meter`: the DUT has its own supply and the PPK2
sits in series. `power_only_example` and `hold_example` send nothing else;
`client_example` sends `source_meter` only when given `--mode source_meter`.
On the bench nodes each PPK2 is wired in series with an externally powered
DUT: use `ampere_meter` only there, never `--mode source_meter` (the nodes:
[docs/hardware-validation.md](../docs/hardware-validation.md#benches)).

## Reaching the service

The demos default to `127.0.0.1:9000` (control) and `127.0.0.1:9001` (data),
the service's ports on the node itself. `--control-addr HOST:PORT` and
`--data-addr HOST:PORT` name others:

- a bare-metal unit's endpoints are in `/etc/default/monitoring-service`, a
  Docker deployment's in its `.env` (`MONITORING_CONTROL_ADDR`,
  `MONITORING_DATA_ADDR`; default `0.0.0.0:9000` and `0.0.0.0:9001`); a
  service started by hand (`python -m service.server`) reads the same two
  variables;
- from another machine, when the node's ports are reachable:
  `--control-addr node:9000 --data-addr node:9001`;
- otherwise, or when the service listens on `127.0.0.1` only, through an SSH
  forward, after which the defaults work:

```sh
ssh -N -L 9000:127.0.0.1:9000 -L 9001:127.0.0.1:9001 user@node
```

  With the local ports taken, forward others (`-L 19000:127.0.0.1:9000 -L
  19001:127.0.0.1:9001`) and pass `--control-addr 127.0.0.1:19000 --data-addr
  127.0.0.1:19001`. A tunnel slower than the run delivers its last rows late:
  the demos wait for them (below).

## The demos

### `client_example`: start and stop

```sh
python -m service.client_example --time 10 --samples 100      # a 10 s run, 100 rows per second
python -m service.client_example --samples 1000                # until Ctrl-C
```

```
# started session 9f2c51d0... (argv: ['-t', '10', '-m', 'ampere_meter', '-v', '5000', '-s', '100', '--output-addr', '127.0.0.1:NNNNN'])
1785062959.000000 ; 84.1234
1785062959.010000 ; 84.0981
...
# session 9f2c51d0...: 900 rows, all received
```

In PPS/PTP mode (the default) the rows arrive one second at a time, the
partial first second dropped: a 10 s run gives about 9 whole seconds.
`--no-pps-ptp` stamps them with the node's system time instead. `--device`
picks the unit when several are connected; `--voltage` is the PPK2's (default
5000 mV). Started while a power-only session is `powering`, its run runs
inside the session, which keeps the DUT powered after it: its Ctrl-C `stop`
ends only the run, and gets `not_running` once the run has ended on its own
(ADR 0020).

Exit status: 0 once every row the service counted has arrived; 1 when `start`
is refused (`start failed: {...}`), or when reading stops before the count
(`# incomplete: 12 of 900 rows of session 9f2c51d0... never arrived`): after
30 s without a row, or on a Ctrl-C once the run is over, while its last rows
are still arriving. A run that sent nothing, a PicoScope start on a node without
its driver for instance, ends `# session ...: 0 rows: the run sent none (the
service's log says why)`.

**The PicoScope.** The same demo, with the current sensor's transfer function,
which the service requires:

```sh
python -m service.client_example --driver picoscope --pico-shunt-ohm 0.025 --pico-gain 12 --samples 1000 --time 20
```

The first row comes about 10 s after `start` (11 s with PPS/PTP): the unit's
detection and its 3.5 s open come first, and `status` says `running`
meanwhile. `--pico-range-mv` sets CH A's range (default +/-1000 mV). The
PicoScope cannot power a DUT: `power_only` and the two demos below are PPK2
only.

**The Adecwatts MV2.** On a node whose service has its TOML
(`MONITORING_ADECWATTS_CONFIG`, ADR 0021), two channels as rich JSON records,
every value:

```sh
python -m service.client_example --driver adecwatts --format rich --channels m0.ch1,m1.ch1 --time 20
```

For a records driver the demo sends no `mode`, no `samples` unless
`--samples` is given off its default (1 to 100 rows/s per series), and
`pps_ptp` only with `--no-pps-ptp`. Without `--channels` the node's
enabled channels are taken (`--format legacy`, the default, needs exactly
one). The rows count every line, the `run`, `event` and `summary` records
included. The MV2 cannot power a DUT either.

`--channels` replaces the former `--adecwatts-channels` option, without an
alias. The wire field remains `channels`. Configuration paths come from the
node: the service reads a separate `MONITORING_<DRIVER>_CONFIG` for each
registered driver requiring a file. The MV2 still uses
`MONITORING_ADECWATTS_CONFIG`; the client cannot override it.

**The MCP39F511N.** The service reads its own `MONITORING_MCP39F_CONFIG` at
startup, which the installers set (`install.sh --tcp-service`,
`install-docker.sh`: [docs/installation.md](../docs/installation.md#mcp39f511n)).
A service run by hand takes it from its environment; the same client then
selects both channels:

```sh
MONITORING_MCP39F_CONFIG=/path/to/mcp39f.toml \
MONITORING_CONTROL_ADDR=127.0.0.1:19000 MONITORING_DATA_ADDR=127.0.0.1:19001 \
python -m service.server
```

From another shell:

```sh
python -m service.client_example --control-addr 127.0.0.1:19000 --data-addr 127.0.0.1:19001 --driver mcp39f --format rich --channels m0.ch1,m0.ch2 --samples 3 --time 20
```

Omit `--samples` for every result (one per line cycle, about 50/s), or
select 1..50 rows/s per series, which also picks the chip's accumulation
interval for the run (ADR 0024). Legacy selects one channel; `--device` is the TOML device name.
No DUT power control or PPS/PTP. Validated on hardware through such a
service (`docs/hardware-validation.md`).

### `status_example`: the service's state

```sh
python -m service.status_example
watch -n1 python -m service.status_example      # repeated
```

During a run inside a power-only session:

```
state: running
session: 7a1b0c3e...  started 2026-10-21 14:02:11 UTC
consumers: 1
data lag: 0.42 s, taken 0.18 s ago
hold: 4c1e88f2...  device FC637F17, ampere_meter, 3300 mV
last run: 9f2c51d0...  900 rows
```

`-` stands for a null field: `idle` has no session, `powering` no data lag.
`data lag` is how far the newest delivered row was behind the node's clock,
and how old that figure is (`docs/service-protocol.md`, `status`). `last run`
is the last run that ended and the rows it handed to the consumers. Exit
status 0; 1 on an error reply.

### `power_only_example`: power the DUT, without acquiring

```sh
python -m service.power_only_example --voltage 3300     # then flash the DUT from another shell
```

```
# power-only session 4c1e88f2... (argv: ['--hold', '-m', 'ampere_meter', '-v', '3300']): DUT powered; Ctrl-C powers it off
^C
# power_off: powered_off
```

The voltage enters the calibration of every acquisition run inside the
session, which keeps it. Exit status 0 once the DUT is powered off; 1 when:

- `power_only` is refused (`power_only failed: {...}`): another session holds
  the PPK2 (`already_running`), or a param is invalid;
- the session ends on its own (its process dies, or another client powers it
  off): `# the power-only session ended by itself: the DUT is no longer powered`;
- another client's acquisition is running inside the session
  (`# power_off: already_running`): the `power_off` is refused (ADR 0020), the
  DUT is still powered, and the demo says to stop that run, then power off,
  rather than doing it.

On a node older than ADR 0020, which answers `power_off` with `unknown_action`,
the demo sends `stop` instead (`# stop: powered_off`); that `stop` can end
another client's acquisition instead (`# stop: graceful`), and the demo then
says to stop again.

### `hold_example`: acquisitions inside a power-only session

```sh
python -m service.hold_example --voltage 3300 --samples 1000 10000 --time 10
```

```
# power-only session 4c1e88f2... (argv: ['--hold', '-m', 'ampere_meter', '-v', '3300']): DUT powered
# run 1: session 7a1b0c3e... (argv: ['-t', '10', '-s', '1000', '--output-addr', '127.0.0.1:NNNNN'])
# run 1: 9000 rows, all received
# run 2: session 0d93a6b1... (argv: ['-t', '10', '-s', '10000', '--output-addr', '127.0.0.1:NNNNN'])
# run 2: 90000 rows, all received
# power_off: powered_off
```

The rows of both runs go to stdout. The DUT stays powered from the
`power_only` to the final `power_off`, across both runs, each at its own rate;
the session holds the device and the voltage, so a run's `start` carries only
its own `time`, `samples` and `pps_ptp`, and `mode` (`ampere_meter`, the only
mode a run inside a session takes). Ctrl-C during a run ends that run
(`stop`), reads it to its count, then ends the session (`power_off`); a Ctrl-C once the run is over,
while its last rows are still arriving, stops reading them and names the gap
(exit 1). A run the session refuses or
that fails ends with 0 rows, and the next one starts. Exit status 0 once every
run is complete and the DUT is powered off; 1 when `power_only` or a `start`
is refused, a run is incomplete, or the session ends before the last run (no
`start` is sent then: from `idle` it would run outside the session).

The same flow from two shells: keep `power_only_example` running in one, and
run `client_example` in the other as often as needed; each of its runs runs
inside the session.

## Getting every row

The data endpoint outlives each run, so it never says when a run is over: the
control endpoint does (ADR 0018). A demo connects its data socket before its
`start`, counts the lines it reads, and once the run is over (the `stop`
reply, or `status` no longer `running` with `last_run.session_id` its run)
reads on until it has the `rows` the service counted. Behind a slow tunnel
that can be many seconds after the run has ended.

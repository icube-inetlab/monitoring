# Service protocol (TCP)

Reference for consumers of the TCP service (`service/server.py`, in Docker or as
the systemd unit `monitoring-service`; see
[ADR 0006](adr/0006-containerized-socket-service.md)). The CLI (`monitor.py`) is
unaffected by anything on this page.

Three endpoints:

| Endpoint | Default | Direction | Payload |
|----------|---------|-----------|---------|
| control | `0.0.0.0:9000` | request/response | newline-delimited JSON |
| data | `0.0.0.0:9001` | server → consumer | text lines: `<t> ; <mA>`, or a records driver's rich JSON records ([format](#data-endpoint-format)) |
| ingest | `127.0.0.1:<ephemeral>` | acquisition → server | the same lines, internal |

Only one process owns the PPK2 at a time, whatever its driver: an acquisition
(`start`) or a power-only session (`power_only`). A power-only session holds the
DUT power and runs acquisitions inside it, the DUT staying powered between them
([Acquisitions inside a power-only session](#acquisitions-inside-a-power-only-session)).
The data endpoint is a **broker**: it is stable across runs, every
connected consumer receives the same bytes, and a consumer may connect before
`start` and stay connected across several runs.

Nodes are expected to run the latest release: the protocol keeps no
compatibility with older nodes. New code adds no
older-node branch; the demos keep the fallbacks they already had
([service/README.md](../service/README.md)).

## Control commands

Send one JSON object per line; one JSON object comes back per line.

| Action | Params | Reply |
|--------|--------|-------|
| `ping` | - | `{"status": "ok"}` |
| `status` | - | see below |
| `start` | see [`service/protocol.py`](../service/protocol.py) and [Selecting the driver](#selecting-the-driver-driver-device-pico_-format-channels); during `powering`, [inside the power-only session](#acquisitions-inside-a-power-only-session) | `{"status": "ok", "session_id", "argv"}` |
| `power_only` | `driver` (`ppk2` only), `device`, `mode`, `voltage`, `debug`, `verbose` | `{"status": "ok", "session_id", "argv"}` |
| `stop` | - | ends the running acquisition only: `{"status": "ok", "stop": "graceful", "rows"}` (or `terminated`, `killed`) ([Knowing you have every row](#knowing-you-have-every-row)); `not_running` with none running, a power-only session included ([`stop` and `power_off`](#stop-and-power_off-decided-when-the-service-processes-them)) |
| `power_off` | - | ends the power-only session, powering the DUT off: `{"status": "ok", "stop": "powered_off"}` (or `terminated`, `killed`); `{"status": "ok", "stop": "already_off"}` with no session; `already_running` while an acquisition runs |

Errors are `{"status": "error", "code": "<token>", "message": "..."}` with
`code` one of `bad_json`, `bad_request`, `unknown_action`, `invalid_params`,
`already_running`, `not_running`.

### `stop` and `power_off`: decided when the service processes them

Ending a run and powering the DUT off are two commands
([ADR 0020](adr/0020-stop-ends-acquisitions-power-off-ends-dut-power.md)). The
service checks each against its own state when it processes it, under the lock
every command takes, so a client does not need a `status` first, and a state
that changed since its last `status` cannot turn one into the other:

| Command \ state | `idle` | `powering` | `running` inside a power-only session | `running` standalone |
|---|---|---|---|---|
| `stop` | `not_running` | `not_running`; the session and the DUT power untouched | ends the run, `rows`; the DUT stays powered; `powering` | ends the run, `rows`; its process ends, and with it the power it gave; `idle` |
| `power_off` | `"stop": "already_off"` | `"stop": "powered_off"`; `idle` | `already_running`; nothing changes | `already_running`; nothing changes |

- A `stop` for a run that has just ended on its own (its `time`, no PPS, a
  failure) gets `not_running` and changes nothing; `status`'s `last_run` has
  the run's `rows`.
- A run whose stream is still arriving is still `running` (ADR 0018): its
  `stop` waits for its rows; `power_off` is refused until it has ended.
- A repeated `stop` of one run gets the same reply as the first, which it
  waits for.
- `power_off` never cuts a run, another client's included: send `stop`, then
  `power_off`. A repeated `power_off` gets `already_off`.

### `status`

```json
{
  "status": "ok",
  "state": "running",
  "session_id": "…",
  "started_at": 1785062959.12,
  "consumers": 1,
  "data_lag_s": 3.4,
  "data_age_s": 0.2,
  "hold": null,
  "last_run": {"session_id": "...", "rows": 2600000}
}
```

| Field | Meaning |
|-------|---------|
| `state` | `running` (acquiring, inside a power-only session or not, until the run's last row has reached the service), `powering` (power-only, no acquisition inside it, no data), or `idle` |
| `session_id`, `started_at` | identify the current session: the acquisition while one runs, inside a power-only session too, else the power-only session; `null` when idle |
| `consumers` | connected data-endpoint clients |
| `data_lag_s` | how far the newest **delivered** measurement was behind the node's own clock when it was delivered; `null` when idle, while `powering`, or before the first line |
| `data_age_s` | seconds since that figure was taken, i.e. how fresh it is |
| `hold` | `null`, or, while a power-only session is live (`powering`, or `running` inside it): `{"session_id", "started_at", "device", "mode", "voltage"}`, the session and the settings an acquisition inside it keeps; `device` is the serial of the unit it opened |
| `last_run` | the last acquisition that ended, `{"session_id", "rows"}`: the rows it handed to the consumers; `null` before the first, kept until the next one ends ([Knowing you have every row](#knowing-you-have-every-row)) |

`data_lag_s` is measured entirely on the node (payload timestamp against the
node's clock), so it does **not** depend on the consumer's clock being
synchronized with the node's. A consumer comparing timestamps against its own
clock cannot make that distinction; this field is what to use instead.

Interpreting the pair:

- `data_lag_s` small and stable, `data_age_s` under ~1 s: healthy.
- `data_lag_s` growing steadily: the acquisition is producing slower than real
  time and a backlog is accumulating (see below).
- `data_age_s` growing while `data_lag_s` is frozen: the stream has stalled;
  the last figure is stale.

In the `powering` state both are `null` and stay `null`: there is nothing to
measure. See below.

## `power_only`: powering a DUT without acquiring

A DUT cabled in ampere-meter mode is powered *through* the PPK2, so it is dead
whenever the meter is not conducting -- including between runs. `power_only`
keeps it conducting until `power_off`
([ADR 0011](adr/0011-power-only-as-a-control-command.md), [ADR 0020](adr/0020-stop-ends-acquisitions-power-off-ends-dut-power.md)), with no acquisition,
or with acquisitions started and stopped inside it
([below](#acquisitions-inside-a-power-only-session), ADR 0014). Typical uses are
flashing firmware onto the DUT, and measuring a DUT that must not lose power
between runs.

```
-> {"action":"power_only","params":{"voltage":3300}}
                       <- {"status":"ok","session_id":"...","argv":["--hold","-m","ampere_meter","-v","3300"]}
-> {"action":"status"}  <- {"status":"ok","state":"powering","session_id":"...","data_lag_s":null,...}
… flash the DUT …
-> {"action":"power_off"}  <- {"status":"ok","stop":"powered_off"}
```

- **Params**: `driver`, `device`, `mode` and `voltage` as for `start`, plus
  `debug` / `verbose`. `time`, `samples`, `pps_ptp` and the `pico_*` params are
  **rejected** (`invalid_params`) rather than ignored -- none of them applies,
  and silently dropping a `time` would leave the DUT powered on a client that
  asked for a bounded run.
- **PPK2 only.** `"driver": "picoscope"` is rejected (`invalid_params`): the
  PicoScope measures an externally powered DUT and cannot switch its power.
- **No data-endpoint activity** while no acquisition runs inside it. A consumer
  polling `status` must treat `powering` as *busy but not streaming* and not
  read the silence on the data socket as a fault.
- **One owner at a time**: `power_only` during an acquisition, or during
  another power-only session, gets `already_running` (the message says which is
  holding the device). A `start` during an `ampere_meter` power-only session
  runs inside it (below); during a `source_meter` one it gets
  `already_running`. A `stop` with no acquisition running gets `not_running`
  and leaves the session powering.
- **`power_off`** ends it through the same graceful path as an acquisition's
  stop and powers the DUT off; the reply is `"stop": "powered_off"` (not
  `"graceful"`, which specifically means measurements were flushed). Service
  shutdown ends it too, so a `docker stop` leaves the DUT powered off cleanly.
- Do **not** emulate this with a `start` at a minimal rate. It powers the DUT
  identically, but the node then reports `running`, issues a session id, streams
  data nobody consumes, and refuses a genuine acquisition -- `status` would lie
  about what the bench is doing.

### Acquisitions inside a power-only session

A power-only session holds the DUT power; acquisitions start and stop inside it
as often as wanted, each at its own rate, and the DUT stays powered throughout
([ADR 0014](adr/0014-hold-dut-power-across-acquisitions.md)). For a DUT that
must not lose power between runs: the PPK2 only starts and stops measuring.

```
-> {"action":"power_only","params":{"device":"FC637F17","voltage":3300}}
<- {"status":"ok","session_id":"<hold>","argv":["--hold","--device","FC637F17","-m","ampere_meter","-v","3300"]}
-> {"action":"start","params":{"samples":1000}}
<- {"status":"ok","session_id":"<run 1>","argv":["-s","1000","--output-addr","127.0.0.1:NNNNN"]}
-> {"action":"stop"}   <- {"status":"ok","stop":"graceful","rows":12000}   state: powering, DUT powered
-> {"action":"start","params":{"samples":10000,"time":60}}
   ... 60 s later the run ends on its own                         state: powering
-> {"action":"stop"}   <- {"status":"error","code":"not_running",...}   state: powering, DUT powered
-> {"action":"power_off"}   <- {"status":"ok","stop":"powered_off"}     state: idle, DUT off
```

- **`ampere_meter` sessions only.** A `start` during a `source_meter`
  power-only session gets `already_running`.
- **The session's settings are kept.** `driver`, `device`, `mode` and
  `voltage` are the session's: absent from the `start`, they take its values;
  given, they must equal them, otherwise `invalid_params`
  (`'voltage' is held by the power-only session: 3300`). The voltage enters the
  PPK2's calibration, so it cannot change under a powered DUT. `status.hold`
  lists them; a client that always sends its panel's settings keeps working.
- **The run's own params**: `time`, `samples`, `pps_ptp`, `debug`, `verbose`,
  checked as for any `start`. The reply's `argv` holds only them; `debug` and
  `verbose` apply for the run's duration.
- **The reply** comes once the session has the command, as a `start` from
  `idle` is answered once spawned: a run that fails ends within seconds (the
  unit refusing to start or stop, the run's output failing), the state
  returns to `powering` with the DUT still powered, and the reason is in the
  service's log. Such a run, refused by the session or failed, still ends as a
  run: `last_run` names it, with `rows` 0 when it sent none
  ([ADR 0018](adr/0018-end-a-run-with-its-stream-and-count-its-rows.md),
  amendment 1). The first `start` waits, up to 30 s, for the session to have
  opened its unit, without holding up other clients' commands.
- **`stop` ends the running acquisition, never the session**: the same drain
  and stop tokens as any acquisition, the DUT staying powered; with none
  running, `not_running`, the session still powering (ADR 0020). An
  acquisition that has ended but whose last rows are still on their way to the
  service is still `running`: the `stop` waits for those rows and replies
  `graceful`, the DUT staying powered (ADR 0018). A second `start` while one
  runs inside gets `already_running`.
- **`power_off` ends the session**, only with no acquisition running inside
  it: during one it gets `already_running` and the run goes on.
- **`status`** says `running` during a run inside, with the run's `session_id`,
  and `powering` between runs, with the session's; `hold` describes the
  session in both.
- **Two clients share the session.** A client's `stop` can end another
  client's run (it reads `graceful`), but no `stop` powers the DUT off, and a
  `power_off` sent during another client's run is refused.
- **If the session's process dies**, both sessions end (`idle`) and the PPK2
  itself cuts DUT power, since its port closes; a service that dies takes the
  session down the same way.

## Selecting the driver: `driver`, `device`, `pico_*`, `format`, `channels`

`start` and `power_only` take a `driver` field
([ADR 0013](adr/0013-multi-driver-monitoring-architecture.md)): `ppk2`, the
Nordic PPK2, `picoscope`, the PicoScope 2000A MSO, `adecwatts`, the
Adecwatts MV2 / 6I, or `mcp39f`, the MCP39F511N dual-channel mains meter
([ADR 0021](adr/0021-record-drivers.md)).
Absent, it is `ppk2`, so a client that never sends it gets exactly what it got
before, `argv` included: the `argv` names the driver (`--driver picoscope`)
only when it is not the default.

| Param | Driver | `monitor.py` option | Value |
|-------|--------|---------------------|-------|
| `driver` | - | `--driver` | `ppk2` (default), `picoscope`, `adecwatts` or `mcp39f` |
| `device` | all | `--device` | serial number of the unit to open when several are connected (MV2: master's serial; MCP39F: TOML device name); absent, exactly one must be |
| `pico_range_mv` | `picoscope` | `--pico-range-mv` | CH A input range, +/- mV, a positive integer; default 1000 |
| `pico_shunt_ohm` | `picoscope` | `--pico-shunt-ohm` | the current sensor's shunt, in ohms, a positive number; **required** |
| `pico_gain` | `picoscope` | `--pico-gain` | the gain between the shunt and CH A, a positive number; **required** |
| `format` | `adecwatts`, `mcp39f` | `--format` | `legacy` (default: one channel, `<t> ; <mA>`) or `rich` (one JSON record per line) |
| `channels` | drivers with channel selection (`adecwatts`, `mcp39f`) | `--channels` | channel ids, comma-separated, as `"m0.ch1,m1.ch2"`; absent, the node configuration's enabled channels (legacy needs exactly one) |

Configuration files and channel selection are independent driver capabilities
([ADR 0023](adr/0023-driver-neutral-configuration.md)); a records pipeline alone
enables neither. At startup, the service reads `MONITORING_<DRIVER>_CONFIG`
for each registered driver that requires a configuration file. Its internal
`driver_configs` mapping keeps those paths separate; a start receives only its
driver's path, passed to `monitor.py` as `--driver-config`. The MV2 keeps
`MONITORING_ADECWATTS_CONFIG`; no client parameter can supply or replace it.
MCP39F uses `MONITORING_MCP39F_CONFIG`; its installer does not yet manage
that variable. Start a host-run service with it supplied explicitly.
The JSON `channels` field, its syntax and its null handling are unchanged.
A driver without channel selection refuses a supplied `channels` with
`'channels' does not apply to driver <driver>: it has no channel selection`
(with the selected driver's name in place of `<driver>`).

`time`, `debug` and `verbose` mean the same for every driver, and `samples` and
`pps_ptp` for the PPK2 and the PicoScope. The service checks each request
against what its driver can do before spawning anything, as `monitor.py` does,
and answers `invalid_params` for:

- with `picoscope`: a `voltage` (the PicoScope does not supply the DUT, so no
  `-v` is passed), a `mode` other than `ampere_meter`, a `start` without
  `pico_shunt_ohm` and `pico_gain` (a wrong transfer function would silently
  scale every sample, so neither has a default), and `power_only`;
- with `adecwatts`: a `mode` or a `voltage` (it has neither), `pps_ptp: true`
  (it timestamps its own lines on the host clock), a `samples` outside 1..100,
  a `channels` that is not a comma-separated list of ids, any `pico_*` param, `power_only`,
  and any `start` on a node whose service has no `MONITORING_ADECWATTS_CONFIG`
  (the configuration file is the node's, never a client's);
- with `mcp39f`: the same feature refusals as the MV2, with `samples` in
  1..50 and its own required `MONITORING_MCP39F_CONFIG` path;
- with `ppk2` or `picoscope`: `format: "rich"` and `channels`; with `ppk2`,
  any `pico_*` param.

### MCP39F511N: a polled records driver

Without `samples`, the MCP39F returns one result per line cycle (about 50
per second at 50 Hz). `samples`, 1..50 rows/s per series, also picks the
chip's accumulation interval N for the run (1-3: N=4, a result every 320 ms;
4-6: 3; 7-12: 2; 13-25: 1; 26-50: 0; ADR 0024 A1), written at the run's
start. An averaging bucket without a result gives no row, and a bucket's
events come out when it closes, that is when the meter answers again. A rich
run of both channels without `samples` writes about 600 rows/s. Legacy requires exactly
one channel; rich can select `m0.ch1,m0.ch2` and includes shared voltage and
frequency plus current, active/reactive/apparent power and power factor for
each selected channel. Each run includes model and register resolutions.

```json
{"action":"start","params":{"driver":"mcp39f","format":"rich","channels":"m0.ch1,m0.ch2","samples":3,"time":60}}
```

The service passes only its MCP39F path using `--driver-config`; the client
cannot provide it. Mains silence emits events, with a new segment on restore;
port loss ends the run. With the board's mains input off, `start` answers
`ok` and the run ends at once with 0 rows (`last_run.rows` 0); the reason, no
answer to the ID probe, is only in the service's log. Formats and flags:
[`mcp39f/docs/output-formats.md`](https://github.com/icube-inetlab/mcp39f-api-python/blob/HEAD/docs/output-formats.md).
Validated on hardware through a service at N=0 to 4 (the re-apply of N
after a mains cut through `monitor.py`), and deployed with `install-docker.sh`
([hardware-validation.md](hardware-validation.md)).

### The Adecwatts MV2: a records driver

The MV2 streams one frame per mains half-cycle (100 per second at 50 Hz); its
driver timestamps, aligns and formats its own lines
([ADR 0021](adr/0021-record-drivers.md); the driver's
`adecwatts/docs/output-formats.md` and `adecwatts/docs/capabilities.md`).
`samples` absent writes every value: 100 rows/s per 6I series, 25 per master
series (the master's values are fresh one frame in four); `samples` N (1..100)
writes one row per series every 1/N s. `pps_ptp` absent or false changes
nothing. The `argv` carries `--driver-config` with the node's file:

```
-> {"action":"start","params":{"driver":"adecwatts","format":"rich","channels":"m0.ch1,m1.ch1","time":60}}
<- {"status":"ok","session_id":"...","argv":["--driver","adecwatts","-t","60","--format","rich","--driver-config","/etc/monitoring/adecwatts.toml","--channels","m0.ch1,m1.ch1","--output-addr","127.0.0.1:NNNNN"]}
```

```
-> {"action":"start","params":{"driver":"picoscope","samples":1000,"pps_ptp":false,"pico_shunt_ohm":0.025,"pico_gain":12}}
<- {"status":"ok","session_id":"...","argv":["--driver","picoscope","-m","ampere_meter","-s","1000","--no-pps-ptp","--pico-range-mv","1000","--pico-shunt-ohm","0.025","--pico-gain","12","--output-addr","127.0.0.1:NNNNN"]}
```

What only the node can tell is checked by `monitor.py` once spawned: whether the
driver is installed there, whether a unit is connected, and whether its model has
the requested range. A `start` that fails one of these is answered `ok`, then the
session ends within seconds and `status` returns to `idle` with no data; the
reason is in the service's log, as `error[<code>]: <driver>[/<model>]: <message>`.
A Docker image built without the PicoScope (its default, `DRIVERS=ppk2`)
fails a `picoscope` start this way ([`../docker/README.md`](../docker/README.md#build)).

A PPS/PTP run (`pps_ptp` true, the default) whose D0 sees no PPS edge for 10 s
of samples, at its start or later, ends the same way
([ADR 0017](adr/0017-end-a-pps-ptp-acquisition-without-pps.md)): `idle`, or
`powering` inside a power-only session with the DUT still powered; the rows
already delivered stay; the service's log says `the acquisition ended: no PPS
edge on D0 for 10 s (collector exit code 2)`. Before, such a run stayed
`running` with `data_lag_s` null and delivered nothing until its `time` or a
`stop`.

A PPS/PTP run whose PPS edges come but whose labels hold no anchor for 10 s
of samples (no on-time Unix time on D1, at its start or after its anchor was
dropped) ends the same way
([ADR 0017](adr/0017-end-a-pps-ptp-acquisition-without-pps.md), amendment 1);
the service's log says `the acquisition ended: no on-time Unix time on D1 for
10 s (collector exit code 3)`. Before, it stayed `running` and delivered
nothing until a frame anchored it, its `time` or a `stop`.

A PicoScope that starts delivers its first line about 10 s after `start` (11 s
with `pps_ptp`): the unit's detection and its 3.5 s open come first, and
`status` reports `running` meanwhile
([ADR 0013](adr/0013-multi-driver-monitoring-architecture.md), A6 and A9).

The PPK2's and the PicoScope's data lines have the same format; an MV2 run's
are legacy lines of the same shape or rich records (below).

## Data endpoint format

One line per measurement, `\n`-terminated; a line that a run cut short leaves
unfinished is not sent. A PPK2 or PicoScope run, and an MV2 run in `legacy`
format, write:

```
<unix timestamp> ; <current in mA>
```

The current is `nan`, `inf` or `-inf` for a sample, or a bucket average, that
is not finite ([ADR 0026](adr/0026-spread-each-pps-period-over-its-second.md),
amendment 2).

The timestamp is absolute Unix time in both modes, so a consumer does not need
to know which mode is running:

| Mode | Timestamp source | Format |
|------|------------------|--------|
| PPS/PTP (default) | epoch decoded from D1 + the row's offset in the second | `<epoch>.<microseconds>` |
| `--no-pps-ptp` | system time of the first read + 10 µs per raw sample | `<seconds>.<6 decimals>` |

The line is the same text the CLI would write to its CSV or stdout, minus the
terminal-only carriage return. An MV2 legacy line is the RMS current of its one
channel, in mA (an AC current, not a DC one), stamped on the host clock.

An MV2 run in `rich` format writes one JSON object per line, whose first key
is always `"t"` (Unix time, 6 decimals): a `run` record first, then
`measurement` records (one value of one series each: `series`, `quantity`,
`unit`, `value`, `seq`, `flags`...), `event` records, and a `summary` record
last. Both records drivers use schema v1, additive changes only; `t` never
decreases, except that with `samples` N the first bucket's rows carry the
bucket start, which can precede the `run` record's `t` by less than 1/N s
([ADR 0021](adr/0021-record-drivers.md), A2). Their `docs/output-formats.md`
define the series, units and events.

## Delivery timing: what to expect

Two properties surprise consumers. Both are by construction, not faults.

### 1. In PPS/PTP mode the data arrives in one-second blocks

The collector holds a whole second of samples and emits it in a single write at
the PPS edge. That is required by the timestamping scheme: the second's
samples are spread over it, each row at its first sample's position, which
cannot be computed until the second's actual sample count is known
(`average_second_rows`, ADR 0026). Nothing downstream re-batches, so the socket is silent
for about a second and then delivers the whole second at once.

The cadence is **independent of the requested rate**: it is one block per
second at 1000 S/s and at 100000 S/s alike, only the block size changes. After
a single missed PPS edge, written as two seconds (ADR 0015, amendment 5), the
closing edge brings both seconds' blocks at once, after about two seconds of
silence.

`--no-pps-ptp` mode does not behave this way; it writes on every queue chunk,
i.e. every few milliseconds. A consumer that needs a steady trickle more than it
needs PPS-anchored timestamps should use that mode.

**A consumer must therefore not treat a ~1 s silence on the data socket as a
fault.** Size read timeouts accordingly (a few seconds, not a few hundred
milliseconds).

### 2. `stop` can take seconds to reply, and that is the drain

`stop` triggers the acquisition's own graceful teardown and waits for the
subprocess to exit. The last step of that teardown is the collector consuming
everything still queued and writing it out. So the reply time is roughly the
outstanding backlog divided by the drain rate.

Consequences for a client:

- **A slow `stop` is not losing data; it is finishing the write.** The lines
  that arrive after the `stop` request was sent are real measurements, and a
  client that reads until it has the reply's `rows` gets them all
  ([Knowing you have every row](#knowing-you-have-every-row)).
- The wait **grows with run duration** whenever the collector has been running
  below real time, because the backlog does. A client stop timeout that is a
  fixed few seconds will therefore start expiring on long runs even though the
  service is still making progress. Size it generously, and use the reply rather
  than a timeout to decide whether the run completed.
- `data_lag_s` from `status` is a usable estimate of how long the next `stop`
  will take.

The service keeps waiting for as long as the acquisition is still delivering
measurements. It only escalates to `SIGTERM`/`SIGKILL` when nothing has been
delivered for a while (the acquisition is stuck, so waiting would achieve
nothing) or when an absolute ceiling is reached. The `stop` field says which
happened:

| `stop` | Meaning |
|--------|---------|
| `graceful` | the acquisition flushed everything it had measured; the run is complete |
| `powered_off` | `power_off`: the power-only session ended cleanly and the DUT is powered off (nothing to flush) |
| `already_off` | `power_off` with no session: nothing to power off |
| `terminated` | it stopped delivering, or was still starting, and was `SIGTERM`'d; **the tail of the run is missing** |
| `killed` | it ignored `SIGTERM` and was `SIGKILL`'d; **the tail of the run is missing** |

`{"status": "ok"}` means the session was stopped and the device released, not
that the data is complete -- check `stop` for that.

Inside a power-only session, a run that stops delivering is aborted rather
than killed with its session: `terminated` and `killed` then leave the DUT
powered and the state `powering`. Only a session that does not answer the
abort is killed, which powers the DUT off (`idle`).

A power-only session has no backlog, so the wait above does not apply to its
`power_off`: it is bounded by a fixed `POWER_ONLY_STOP_TIMEOUT_S` and normally
returns in well under a second. `terminated` and `killed` then mean the session
was forced; the DUT is powered off all the same.

### 3. The broker has no backpressure, on purpose

`DataBroker._broadcast` ([`service/broker.py`](../service/broker.py)) writes each
ingest chunk to every connected consumer without
awaiting `drain()` and without a high-water mark. A consumer that reads slower
than the stream therefore accumulates in the **service's** write buffer, and
from that consumer's side the delay is indistinguishable from the node running
behind. There is no drop policy and no blocking policy: a slow consumer never
stalls the acquisition, and no consumer is ever silently dropped mid-run.

This was measured rather than assumed. Running the real GUI consumer and a
raw-socket probe against the same node simultaneously (20 s runs, PPS/PTP),
the two track each other to ~1% at both 1000 S/s and 100000 S/s,
and the probe reads no faster alone than with the GUI attached. The shortfall at
100000 S/s (~0.86x real time, as a speed: the convention of `architecture.md`, Performance note) is the acquisition's output path, which
`data_lag_s` reports; the broker contributes nothing measurable, and a second
attached consumer costs nothing measurable either.

The caveat is the one the measurement could not cover: both consumers kept up.
A consumer that genuinely cannot -- a slow link, a stalled reader -- still grows
the service's buffer without bound. Consumers on a constrained link should read
continuously and drop on their own side rather than relying on the broker to
throttle. Its backlog is still in the service, and on the link, when the run
ends: see below for how it knows when it has read it all.

## Knowing you have every row

The data endpoint never ends: it outlives the run. When a run ends, its last
rows can still be on their way to a consumer: in the service's write buffer
for that consumer (above), in the kernels' buffers, in a tunnel. Behind an SSH
tunnel slower than the run, a full-rate run ended 11 s before its last rows
reached the client ([ADR 0013](adr/0013-multi-driver-monitoring-architecture.md)
A17). So the end of a run is told on the control endpoint, with a count
([ADR 0018](adr/0018-end-a-run-with-its-stream-and-count-its-rows.md)):

- An acquisition stays `running` until its last row has reached the service.
  Once it is `idle` (or `powering`), every row of the run has been handed to
  every connected consumer; meanwhile a `start` gets `already_running`.
- `rows` counts the run's rows, as lines: in the reply of the `stop` that
  ended it, and in `status`'s `last_run`, with the run's `session_id`, once it
  has ended on its own. In a rich run every line counts, the `run`, `event`
  and `summary` records included ([ADR 0021](adr/0021-record-drivers.md)).

The rule, for a consumer connected to the data endpoint before its `start`:

1. Count the complete lines received.
2. The run is over when the `stop` reply comes back, or when `status` is no
   longer `running` and `last_run.session_id` is the run's (the `start` reply's
   `session_id`).
3. Read on until the count reaches `rows`. If nothing arrives for a long
   while before that, the rest is lost: report how many rows are missing.

```
-> {"action":"start","params":{"time":30}}   <- {"status":"ok","session_id":"9f..",...}
   ... rows on the data endpoint; the run ends on its own ...
-> {"action":"status"}   <- {"status":"ok","state":"idle",...,"last_run":{"session_id":"9f..","rows":2600000}}
   ... read on until 2 600 000 lines have arrived ...
```

A consumer that connected after the run's first row, or reconnected during
it, cannot get every row; the count tells it how many it lacks. `client_example`
follows the rule. A node older than ADR 0018 sends neither `rows` nor
`last_run`, and reports `idle` as soon as the run's process has exited: a
consumer then has nothing better than reading until the socket stays quiet.

## Minimal consumer

See [`service/client_example.py`](../service/client_example.py) for a working
example. Its `--driver`, `--device` and `--pico-*` options map to the params
above, e.g. `--driver picoscope --pico-shunt-ohm 0.025 --pico-gain 12`.
[`service/README.md`](../service/README.md) lists one demo per command and
flow (`status`, `power_only`, acquisitions inside a power-only session), with
their command lines and expected output.

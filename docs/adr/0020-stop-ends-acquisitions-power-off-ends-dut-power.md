# ADR 0020 -- `stop` ends an acquisition only; `power_off` ends the DUT power (amends 0011, 0014)

Status: Accepted (maintainer, 2026-10-22); implemented and benched 2026-10-22

## Context

Since ADR 0014, `stop` "ends the innermost session": the acquisition running
inside a power-only session if there is one, else the power-only session
itself, which powers the DUT off. The command meant two things, and which one
was decided by a state the client could not see at the moment it sent it:

- **A run that ends on its own.** A run inside a power-only session ends when
  its `time` elapses, when its PPS disappears (ADR 0017), or when it fails. A
  `stop` sent for that run just before or after (a user's Ctrl-C, a GUI's Stop
  button, a script ending a run it timed itself) found the state `powering` and
  powered the DUT off. `client_example`'s Ctrl-C did exactly this when the run
  ended as the key was pressed.
- **Two clients.** One client's `stop` meant to end its own run ended the
  power-only session when another client had stopped that run first.
- **Checking `status` first does not help.** The state can change between the
  `status` reply and the `stop`; only the service, when it processes the
  command, knows what the command will act on.

On the DUTs this was built for (ADR 0014: a WiFi card that dies at every power
cut and needs a full cold cycle of the bench), an unintended power-off loses
the session, not just a run. The CLI had the same shape: `monitor.py --stop`
signals whatever `process.pid` names, a `--power-only` or `--hold` process
included.

## Decision (maintainer, 2026-10-22)

Two commands, each with one effect, each decided by the service against its
state when it processes the command.

| Command \ state | `idle` | `powering` | `running` inside a power-only session | `running` standalone |
|---|---|---|---|---|
| `stop` | `not_running` | `not_running`; the session and the DUT power untouched | ends the run (drain, `rows`); the DUT stays powered; `powering` | ends the run (drain, `rows`); its process ends, and with it the power it gave (unchanged) |
| `power_off` | ok, `"stop": "already_off"` | ok, `"stop": "powered_off"` (or `terminated` / `killed` when forced); `idle` | `already_running`; nothing changes | `already_running`; nothing changes |

- **`stop` never ends a power-only session.** Its state check and its target
  are fixed under the service's lock: with no acquisition running (one that has
  ended on its own included) it answers `not_running` and changes nothing. A
  run that has ended but whose stream is still arriving (ADR 0018) is still
  running: the `stop` waits for its rows and replies `graceful`.
- **A repeated `stop` joins the stop in progress.** Every `stop` of one run
  gets the same reply, and the hold receives one `stop` command for it.
- **`power_off` is the only command that ends a power-only session**, through
  the existing graceful path (`SIGALRM`: the hold powers the DUT off, closes
  the unit, exits; the service escalates as before if it does not). It is
  refused while an acquisition runs, inside the session or standalone, so it
  never cuts a run, another client's included: the client sends `stop`, then
  `power_off`. Its check and its stop both run under the lock, so no `start`
  enters the session while it is being powered off. With no session there is
  nothing to power off: `already_off`, so a repeated `power_off` is harmless.
- **The reply keeps the `stop` field** for the outcome, so the
  `powered_off` / `terminated` / `killed` tokens mean what they meant. Error
  codes are unchanged (`not_running`, `already_running`); `already_off` is new.
- **A standalone acquisition is unchanged.** A `start` from `idle` powers the
  DUT for its run only; its `stop` ends the run and that power. A DUT that must
  stay powered between runs runs inside a power-only session (ADR 0014).
  Opening an implicit power-only session around every `start` was rejected: it
  changes what every existing client gets from `stop`.
- **The hold names the command it refuses.** The `rejected` event of
  `monitor.py --hold` carries `cmd`, and the service ends a not-yet-started
  acquisition only on a refused `start`. Before, a `stop` refused because its
  run had just ended, read after the next `start` had been sent, marked that
  new run ended while the hold ran it.
- **CLI.** `process.pid` holds the PID and, on the next line, the process's
  kind (`acquisition`, `power_only`, `hold`). `--stop` ends only an
  acquisition; a new `--power-off` ends only a `--power-only` or `--hold`
  process (a hold stops its running acquisition first, as on any end). A file
  without a kind (an older `monitor.py`'s) may name a process holding the DUT
  power: `--stop` refuses it, `--power-off` ends it. `--power-off` with no
  process exits 0. The service reads the PID from the file's first line.

## Consequences

- **The safe failure for older clients.** A client that powers the DUT off with
  `stop` now gets `not_running` and the DUT stays powered until it sends
   `power_off` (or the service stops). This affected the Rust visualization
   client's Power off action and its power off on window close. Its Python
   predecessor was no longer maintained.
- **Newer clients on older nodes.** A node older than this answers `power_off`
  with `unknown_action`; there, `stop` is the only way to end a power-only
  session. The demos fall back to one `stop` on that reply.
- **Two commands where there was one**: ending a run then the session is
  `stop` then `power_off`. `hold_example` and `power_only_example` send
  `power_off`; `client_example` is unchanged, and its Ctrl-C can no longer
  power a DUT off.
- **`power_off` holds the lock while the session stops**, bounded by
  `POWER_ONLY_STOP_TIMEOUT_S` and the escalation: other clients' commands wait
  for it, at most seconds. `status` takes no lock.
- **Unchanged**: the drain policy, the stop tokens, `status`, service shutdown
  (it still ends a run, then the session), and the measurement path.
- **Validation**: the default test tier, end to end through the real
  `monitor.py --hold` with a fake unit, and the bench below.

## Bench validation (2026-10-22)

`custom-22`, PPK2 E761E53F in ampere-meter wiring, 3300 mV; the node's
container left untouched, the change's service beside it on loopback ports.
The DUT power was read from the DUT itself: custom-22's ESP32 enumerates on the
node's USB (`303a:1001`) only while the PPK2 powers it. Runs at 1000 S/s,
`--no-pps-ptp`.

| Step | Reply | State | ESP32 on USB |
|---|---|---|---|
| `power_only` | ok | `powering` | yes |
| `stop` | `not_running` | `powering`, same session | yes |
| `start`, 5 s, ends on its own | ok | `powering`; `last_run.rows` 4503, 4503 received | yes |
| `stop` (stale) | `not_running` | `powering` | yes |
| `start`, then `power_off` 4 s in | `already_running` | `running` | yes |
| `stop` | `graceful`, `rows` 4065, 4065 received | `powering` | yes |
| `power_off` | `powered_off` | `idle` | no, within 1 s |
| `power_off` | `already_off` | `idle` | no |

CLI on the same node: `--power-only` wrote `process.pid` as
`<pid>\npower_only\n`; `--stop` exited 1, naming `--power-off`, with the DUT
still powered and the file kept; `--power-off` exited 0, the DUT unpowered and
the file removed; a second `--power-off` exited 0. The before and after
snapshots showed the node left as found, with the ESP32 unpowered.

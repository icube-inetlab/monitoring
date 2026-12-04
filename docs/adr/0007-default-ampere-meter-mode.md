# ADR 0007 -- Default to ampere-meter mode (fail-safe)

Status: Accepted

## Context

`monitor.py` exposes `-m {source_meter, ampere_meter}` (mirrored by the socket
service in `service/protocol.py`). Historically the default was `source_meter`.

The two modes drive the PPK2 very differently:

- **`source_meter`**: the PPK2 *powers* the DUT -- it sets a source voltage and
  enables its output (`set_source_voltage` + `use_source_meter` +
  `toggle_DUT_power("ON")`).
- **`ampere_meter`**: the PPK2 measures current *in series* from an external
  supply; it does not source voltage.

Many benches use an **externally-powered DUT** (e.g. an ESP32 with its own
supply), where the PPK2 must act **only** as an ampere meter. With a
`source_meter` default, a user who simply forgets `-m` makes the PPK2 source
voltage into an already-powered DUT -- a real risk of **hardware damage**.

The failure modes are asymmetric. If the intended setup is ampere mode and the
default is source mode, a forgotten flag is *dangerous*. If the default is
ampere mode and the user actually wanted source mode, a forgotten flag is merely
*wrong* (it measures ~0 current on an unpowered DUT) -- safe and immediately
obvious.

## Decision

Make **`ampere_meter` the default mode** everywhere the mode has a default: the
CLI (`monitor.py`), the socket service command mapping (`service/protocol.py`),
and the example client (`service/client_example.py`). Source mode now requires an
**explicit** opt-in: `-m source_meter` on the CLI, or `"mode": "source_meter"`
in a service `start` command.

## Consequences

- **Fail-safe default.** A forgotten `-m` never energizes the DUT. The worst
  case becomes an obviously-wrong ~0 current reading rather than potential
  hardware damage.
- **Breaking default change.** Any script or habit that relied on the implicit
  `source_meter` default must now pass `-m source_meter` explicitly. This is
  intentional: sourcing voltage should be a deliberate act.
- **Hardware tests are unaffected.** The source-mode test tiers already request
  source mode explicitly -- `tests/test_pps_ptp.py` passes `-m source_meter`, and
  `tests/test_ppk2.py` calls `use_source_meter()` on the driver directly -- so the
  documented LED + ~150 Ω source-mode bench keeps working. Only the unit tests
  that asserted the *default* value are updated.
- **Consistent with the ampere-only bench.** Matches the `rpi4B-2` setup and its
  local helper, which already forces `-m ampere_meter`.
- Documentation (README, `tests/README.md`, `docker/README.md`, the FR report,
  and the config notes) is updated to state the new default.

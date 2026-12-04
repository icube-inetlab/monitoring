"""Power-only demo for the monitoring service: power the DUT, keep it powered until Ctrl-C.

Sends ``power_only``, always in ``ampere_meter`` (the DUT has its own supply and
the PPK2 sits in series), so a DUT cabled through the PPK2 stays powered, to
flash its firmware from another shell for instance (ADR 0011). Ctrl-C sends
``power_off``, which powers it off (ADR 0020). Acquisitions another client
starts meanwhile run inside the session (ADR 0014); ``power_off`` is refused
while one runs, which this demo reports instead of insisting. A node older than
ADR 0020 does not know ``power_off``: there it sends ``stop``, which ends such
an acquisition first.

Usage:

    python -m service.power_only_example --voltage 3300
"""

from __future__ import annotations

import argparse
import sys
import time

from service.client_example import Control

POLL_INTERVAL_S = 1.0
# The `stop` tokens of an acquisition: on a node older than ADR 0020, a stop
# that ends one inside the session.
ACQUISITION_STOPS = ("graceful", "terminated", "killed")


def power_only_params(args: argparse.Namespace) -> dict:
    """The ``power_only`` params: ampere meter, the rest left to the service's defaults."""
    params: dict = {"mode": "ampere_meter"}
    optional = {"voltage": args.voltage, "device": args.device}
    params.update((name, value) for name, value in optional.items() if value is not None)
    return params


def session_holds(control: Control, session_id: str | None) -> bool:
    """Whether the power-only session ``session_id`` is still live."""
    status = control.command("status")
    if "hold" in status:
        return (status["hold"] or {}).get("session_id") == session_id
    # A node older than ADR 0014 has no `hold`: the session is the state's.
    return status.get("state") == "powering" and status.get("session_id") == session_id


def power_off_session(control: Control) -> int:
    """Send ``power_off`` to end the power-only session; 0 once it has powered the DUT off.

    A node older than ADR 0020 answers ``unknown_action``: it ends the session
    with ``stop``, sent once instead.
    """
    action = "power_off"
    reply = control.command(action)
    if reply.get("code") == "unknown_action":
        action = "stop"
        reply = control.command(action)
    token = reply.get("stop", reply.get("code"))
    print(f"# {action}: {token}", file=sys.stderr)
    if token == "powered_off":
        return 0
    if token == "already_running":
        print("# an acquisition is running inside the session; the DUT is still powered: "
              "stop it, then power off", file=sys.stderr)
    elif action == "stop" and token in ACQUISITION_STOPS:
        # Only an older node's stop ends a run; a forced power_off says
        # terminated or killed with the DUT powered off all the same.
        print("# that stop ended an acquisition inside the session; the DUT is still "
              "powered: stop again to power it off", file=sys.stderr)
    return 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Power the DUT through the monitoring service until Ctrl-C.")
    parser.add_argument("--control-addr", default="127.0.0.1:9000", help="HOST:PORT of the control endpoint.")
    parser.add_argument("--voltage", type=int, default=None,
                        help="Voltage in mV of the PPK2's calibration (default: the service's, 5000).")
    parser.add_argument("--device", default=None,
                        help="Serial number of the PPK2, when several are connected.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    with Control(args.control_addr) as control:
        reply = control.command("power_only", power_only_params(args))
        if reply.get("status") != "ok":
            print(f"power_only failed: {reply}", file=sys.stderr)
            return 1
        session_id = reply.get("session_id")
        print(f"# power-only session {session_id} (argv: {reply.get('argv')}): DUT powered; "
              "Ctrl-C powers it off", file=sys.stderr)
        try:
            while session_holds(control, session_id):
                time.sleep(POLL_INTERVAL_S)
        except KeyboardInterrupt:
            pass
        else:
            print("# the power-only session ended by itself: the DUT is no longer powered",
                  file=sys.stderr)
            return 1
    # A Ctrl-C between a command and its reply leaves that reply unread on
    # `control`: power off through a connection of its own.
    with Control(args.control_addr) as stopper:
        return power_off_session(stopper)


if __name__ == "__main__":
    raise SystemExit(main())

"""Acquisitions inside a power-only session: power the DUT once, run several acquisitions, power it off.

Sends ``power_only``, always in ``ampere_meter``, then one timed ``start`` per
``--samples`` rate. Each runs inside the session, the DUT staying powered
between them (ADR 0014), and is read as ``client_example`` reads a run: until
every row the service counted for it has arrived (ADR 0018). A final
``power_off`` ends the session and powers the DUT off (ADR 0020). Ctrl-C during
a run ends that run with ``stop``, reads it to its count, then ends the session.

Usage:

    python -m service.hold_example --voltage 3300 --samples 1000 10000 --time 10

The rows of every run go to stdout, verbatim; the progress goes to stderr.
"""

from __future__ import annotations

import argparse
import sys

from service.client_example import Control, RunReader, report
from service.power_only_example import power_off_session, power_only_params, session_holds


def run_params(args: argparse.Namespace, samples: int) -> dict:
    """The ``start`` params of one run; the session holds the device and the voltage."""
    return {"mode": "ampere_meter", "samples": samples, "time": args.time,
            "pps_ptp": not args.no_pps_ptp}


def run_all(control: Control, args: argparse.Namespace, hold_id: str | None) -> bool:
    """Run one acquisition per rate inside the session; False once one fails to give every row."""
    for number, samples in enumerate(args.samples, start=1):
        # A start once the session is gone would run on its own, powering the DUT on and off.
        if not session_holds(control, hold_id):
            print("# the power-only session has ended: no more runs", file=sys.stderr)
            return False
        with RunReader(args.data_addr) as reader:
            reply = control.command("start", run_params(args, samples))
            if reply.get("status") != "ok":
                print(f"# run {number}: start failed: {reply}", file=sys.stderr)
                return False
            session_id = reply.get("session_id")
            print(f"# run {number}: session {session_id} (argv: {reply.get('argv')})", file=sys.stderr)
            end = reader.read_run(control, session_id)
        report(f"run {number}", end)
        if not end.complete:
            return False
        if end.interrupted:
            return True
    return True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run acquisitions inside one power-only session of the monitoring service.")
    parser.add_argument("--control-addr", default="127.0.0.1:9000", help="HOST:PORT of the control endpoint.")
    parser.add_argument("--data-addr", default="127.0.0.1:9001", help="HOST:PORT of the data endpoint.")
    parser.add_argument("--voltage", type=int, default=None,
                        help="Voltage in mV of the PPK2's calibration (default: the service's, 5000).")
    parser.add_argument("--device", default=None,
                        help="Serial number of the PPK2, when several are connected.")
    parser.add_argument("--samples", type=int, nargs="+", default=[1000, 10000],
                        help="Samples per second of each run, one run per rate (default: 1000 10000).")
    parser.add_argument("--time", type=int, default=10, help="Duration of each run, in seconds (default: 10).")
    parser.add_argument("--no-pps-ptp", action="store_true",
                        help="Disable PPS/PTP (system-time stamps). PPS/PTP is used by default.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    with Control(args.control_addr) as control:
        reply = control.command("power_only", power_only_params(args))
        if reply.get("status") != "ok":
            print(f"power_only failed: {reply}", file=sys.stderr)
            return 1
        hold_id = reply.get("session_id")
        print(f"# power-only session {hold_id} (argv: {reply.get('argv')}): DUT powered",
              file=sys.stderr)
        try:
            complete = run_all(control, args, hold_id)
        except KeyboardInterrupt:
            complete = True
    # A Ctrl-C between a command and its reply leaves that reply unread on
    # `control`: power off through a connection of its own.
    with Control(args.control_addr) as stopper:
        stopped = power_off_session(stopper)
    return 0 if complete and stopped == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

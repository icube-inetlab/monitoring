"""Status demo for the monitoring service: one ``status``, one line per field.

Prints the state, the current session, the consumers, the data's lag, the
power-only session (``hold``, ADR 0014) and the last run's row count
(``last_run``, ADR 0018), and says so when the node is too old to report one.
Repeat it with ``watch -n1``.

Usage:

    python -m service.status_example --control-addr 127.0.0.1:9000
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

from service.client_example import Control

NONE = "-"


def _when(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _session(status: dict) -> str:
    session_id = status.get("session_id")
    if session_id is None:
        return NONE
    started_at = status.get("started_at")
    return session_id if started_at is None else f"{session_id}  started {_when(started_at)}"


def _data_lag(status: dict) -> str:
    lag = status.get("data_lag_s")
    if lag is None:
        return NONE
    age = status.get("data_age_s")
    return f"{lag:.2f} s" if age is None else f"{lag:.2f} s, taken {age:.2f} s ago"


def _hold(status: dict) -> str:
    if "hold" not in status:
        return "not reported (node older than ADR 0014)"
    hold = status["hold"]
    if hold is None:
        return NONE
    return (f"{hold.get('session_id')}  device {hold.get('device') or NONE}, "
            f"{hold.get('mode')}, {hold.get('voltage')} mV")


def _last_run(status: dict) -> str:
    if "last_run" not in status:
        return "not reported (node older than ADR 0018)"
    last_run = status["last_run"]
    if last_run is None:
        return NONE
    return f"{last_run.get('session_id')}  {last_run.get('rows')} rows"


def format_status(status: dict) -> list[str]:
    """The lines that describe a ``status`` reply."""
    return [
        f"state: {status.get('state')}",
        f"session: {_session(status)}",
        f"consumers: {status.get('consumers')}",
        f"data lag: {_data_lag(status)}",
        f"hold: {_hold(status)}",
        f"last run: {_last_run(status)}",
    ]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Print the monitoring service's status.")
    parser.add_argument("--control-addr", default="127.0.0.1:9000", help="HOST:PORT of the control endpoint.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    with Control(args.control_addr) as control:
        status = control.command("status")
    if status.get("status") != "ok":
        print(f"status failed: {status}", file=sys.stderr)
        return 1
    print("\n".join(format_status(status)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

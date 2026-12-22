"""Example client for the monitoring service.

Connects to the data endpoint, asks the control endpoint to start an acquisition,
prints the streamed measurement lines in real time, and sends ``stop`` on Ctrl-C.
Once the run is over it reads on until every row the service counted for it has
arrived, says how many, and exits 1 naming the rows that never did (ADR 0018).
The other demos (``status_example``, ``power_only_example``, ``hold_example``)
reuse its connections and its reading of a run; ``service/README.md`` gives
each one's use.

Usage (service reachable on localhost):

    python -m service.client_example --time 10 --voltage 3300 --samples 100

With a PicoScope, whose current sensor's transfer function the service requires:

    python -m service.client_example --driver picoscope --pico-shunt-ohm 0.025 --pico-gain 12 --time 10 --samples 1000

With an Adecwatts MV2 (a records driver, ADR 0021), on a node configured for it:

    python -m service.client_example --driver adecwatts --format rich --channels m0.ch1,m1.ch1 --time 10

The measurement lines are printed verbatim: ``<epoch.microseconds> ; <mA>``, or
a records driver's rich JSON records, one per line.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from dataclasses import dataclass

from drivers.base import DEFAULT_OUTPUT_FORMAT, OUTPUT_FORMATS
from drivers.registry import DEFAULT_DRIVER, DRIVERS, is_records
from limits import DEFAULT_MODE, DEFAULT_SAMPLES, MODES

CONTROL_PORT = 9000
DATA_PORT = 9001
# How long to wait for the rest of a run's rows once none arrives any more:
# generous, since a slow link delivers in bursts (ADR 0018).
TAIL_TIMEOUT_S = 30.0
# The data socket's read timeout, and how often a quiet stream polls `status`.
READ_TIMEOUT_S = 0.5
POLL_INTERVAL_S = 1.0


def parse_addr(value: str, default_port: int) -> tuple[str, int]:
    host, sep, port = value.rpartition(":")
    if not sep:
        return value, default_port
    if host.startswith("[") and host.endswith("]") and ":" in host:
        host = host[1:-1]  # IPv6
    return host, int(port)


def send_command(sock: socket.socket, reader, message: dict) -> dict:
    sock.sendall((json.dumps(message) + "\n").encode())
    return json.loads(reader.readline())


class Control:
    """A connection to the control endpoint: one JSON command, one JSON reply."""

    def __init__(self, addr: str) -> None:
        self.addr = addr
        self._sock = socket.create_connection(parse_addr(addr, CONTROL_PORT))
        self._reader = self._sock.makefile("r")

    def command(self, action: str, params: dict | None = None) -> dict:
        message: dict = {"action": action}
        if params is not None:
            message["params"] = params
        return send_command(self._sock, self._reader, message)

    def close(self) -> None:
        self._reader.close()
        self._sock.close()

    def __enter__(self) -> Control:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


@dataclass(frozen=True)
class RunEnd:
    """How a run ended, for its reader."""

    rows: int | None  # the service's count; None from a node older than ADR 0018
    received: int
    interrupted: bool  # Ctrl-C sent the stop

    @property
    def complete(self) -> bool:
        return self.rows is None or self.received >= self.rows


def run_state(control: Control, session_id: str | None) -> tuple[bool, int | None]:
    """Whether the run is over, and then its row count, if the node gives one."""
    try:
        status = control.command("status")
    except OSError:
        return True, None
    if status.get("state") == "running":
        return False, None
    # A node older than ADR 0018 has no `last_run`.
    last_run = status.get("last_run") or {}
    return True, last_run.get("rows") if last_run.get("session_id") == session_id else None


class RunReader:
    """One run's rows from the data endpoint: printed verbatim to stdout, and counted."""

    def __init__(self, addr: str) -> None:
        # Connect before the run starts so no early line is missed.
        self._sock = socket.create_connection(parse_addr(addr, DATA_PORT))
        self._sock.settimeout(READ_TIMEOUT_S)
        self._buffer = b""
        self.received = 0

    def close(self) -> None:
        self._sock.close()

    def __enter__(self) -> RunReader:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _recv(self) -> bytes | None:
        """What has arrived: b"" once the stream is closed, None if nothing within the timeout."""
        try:
            return self._sock.recv(65536)
        except socket.timeout:
            return None

    def _emit(self, chunk: bytes) -> None:
        self._buffer += chunk
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            self.received += 1
            sys.stdout.write(line.decode(errors="replace") + "\n")
            sys.stdout.flush()

    def read_run(self, control: Control, session_id: str | None) -> RunEnd:
        """Print the run's rows until it is over and every row it counted has arrived."""
        rows, interrupted = self._follow(control, session_id)
        try:
            if rows is None:
                self._read_until_quiet()
            else:
                self._read_rest(rows)
        except KeyboardInterrupt:
            # Ctrl-C while the run's last rows arrive: stop reading them; the
            # report names the rows not read.
            interrupted = True
        return RunEnd(rows, self.received, interrupted)

    def _read_until_quiet(self) -> None:
        """Read until nothing arrives within the read timeout: all a node without a count allows."""
        while chunk := self._recv():
            self._emit(chunk)

    def _follow(self, control: Control, session_id: str | None) -> tuple[int | None, bool]:
        """Print the run's rows until it is over; its row count, and whether Ctrl-C stopped it.

        The data endpoint is a persistent broker stream: it never sends an
        end-of-stream when a run finishes. So follow the *service state* instead
        of guessing from the duration: read until the run is no longer
        `running`. Its rows can still be on their way then, in the service's
        buffers, the kernel's or a slow link's (ADR 0018): ``_read_rest``
        reads on until as many rows as the service counted have arrived.
        """
        last_poll = time.time()
        try:
            while True:
                chunk = self._recv()
                if chunk:
                    self._emit(chunk)
                    continue
                # Stream momentarily quiet: poll the service until the run is over.
                # (Untimed runs stay running until the user interrupts with Ctrl-C.)
                if time.time() - last_poll >= POLL_INTERVAL_S:
                    last_poll = time.time()
                    over, rows = run_state(control, session_id)
                    if over:
                        return rows, False
        except KeyboardInterrupt:
            pass
        # A Ctrl-C between a command and its reply leaves that reply unread on
        # `control`: stop through a connection of its own.
        with Control(control.addr) as stopper:
            rows = None
            try:
                rows = stopper.command("stop").get("rows")
            except OSError:
                pass
            # The stop's reply counts the run's rows; without it (a node older than
            # ADR 0018, or a run that had already ended), follow the state.
            over = rows is not None
            while not over:
                chunk = self._recv()
                if chunk:
                    self._emit(chunk)
                over, rows = run_state(stopper, session_id)
        return rows, True

    def _read_rest(self, rows: int) -> bool:
        """Read until ``rows`` rows have arrived; False if they stop arriving first."""
        last_progress = time.monotonic()
        while self.received < rows:
            chunk = self._recv()
            if chunk is None:
                if time.monotonic() - last_progress > TAIL_TIMEOUT_S:
                    return False
                continue
            if not chunk:
                return False
            self._emit(chunk)
            last_progress = time.monotonic()
        return True


def report(label: str, end: RunEnd) -> None:
    """Say on stderr how many of the run's rows arrived."""
    if end.rows is None:
        message = f"{label}: {end.received} rows received; the node gives no count (older than ADR 0018)"
    elif not end.complete:
        message = f"incomplete: {end.rows - end.received} of {end.rows} rows of {label} never arrived"
    elif end.rows == 0:
        message = f"{label}: 0 rows: the run sent none (the service's log says why)"
    else:
        message = f"{label}: {end.rows} rows, all received"
    print(f"# {message}", file=sys.stderr)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Example client for the monitoring service.")
    parser.add_argument("--control-addr", default="127.0.0.1:9000", help="HOST:PORT of the control endpoint.")
    parser.add_argument("--data-addr", default="127.0.0.1:9001", help="HOST:PORT of the data endpoint.")
    parser.add_argument("--time", type=int, default=None, help="Acquisition time in seconds (default: until Ctrl-C).")
    parser.add_argument("--mode", choices=list(MODES), default=DEFAULT_MODE,
                        help="Measurement mode; not sent for a records driver, which has none.")
    parser.add_argument("--voltage", type=int, default=None,
                        help="Source voltage in mV, PPK2 only (default: the service's, 5000).")
    parser.add_argument("--samples", type=int, default=DEFAULT_SAMPLES,
                        help="Samples per second. At its default, not sent for a records driver, "
                             "which then writes every value.")
    parser.add_argument("--no-pps-ptp", action="store_true",
                        help="Disable PPS/PTP (system-time stamps; --samples still selects the rate). PPS/PTP is used by default.")
    parser.add_argument("--driver", choices=list(DRIVERS), default=None,
                        help=f"Acquisition driver (default: the service's, {DEFAULT_DRIVER}).")
    parser.add_argument("--device", default=None,
                        help="Serial number of the unit, when several of the driver's are connected.")
    parser.add_argument("--pico-range-mv", type=int, default=None,
                        help="PicoScope CH A input range, +/- mV (default: the service's, 1000).")
    parser.add_argument("--pico-shunt-ohm", type=float, default=None,
                        help="PicoScope current sensor's shunt, in ohms; required with --driver picoscope.")
    parser.add_argument("--pico-gain", type=float, default=None,
                        help="Gain between the shunt and CH A; required with --driver picoscope.")
    parser.add_argument("--format", choices=list(OUTPUT_FORMATS), default=None,
                        help=f"Line format of a records driver (default: the service's, {DEFAULT_OUTPUT_FORMAT}).")
    parser.add_argument("--channels", default=None, metavar="IDS",
                        help="Channel ids, comma-separated (m<module>.ch<index>; default: "
                             "the node configuration's enabled channels).")
    return parser.parse_args(argv)


def start_params(args: argparse.Namespace) -> dict:
    """The ``start`` params for ``args``; an option not given is left to the service's default.

    A samples driver always gets ``mode``, ``samples`` and ``pps_ptp``. A
    records driver (ADR 0021) has no mode, so none is sent; it writes every
    value without ``samples``, sent only off its default; and it takes no
    PPS/PTP, so ``pps_ptp`` is sent only with --no-pps-ptp.
    """
    if is_records(args.driver or DEFAULT_DRIVER):
        params: dict = {}
        if args.samples != DEFAULT_SAMPLES:
            params["samples"] = args.samples
        if args.no_pps_ptp:
            params["pps_ptp"] = False
    else:
        params = {
            "mode": args.mode,
            "samples": args.samples,
            "pps_ptp": not args.no_pps_ptp,
        }
    optional = {
        "time": args.time,
        "voltage": args.voltage,
        "driver": args.driver,
        "device": args.device,
        "pico_range_mv": args.pico_range_mv,
        "pico_shunt_ohm": args.pico_shunt_ohm,
        "pico_gain": args.pico_gain,
        "format": args.format,
        "channels": args.channels,
    }
    params.update((name, value) for name, value in optional.items() if value is not None)
    return params


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    with Control(args.control_addr) as control, RunReader(args.data_addr) as reader:
        response = control.command("start", start_params(args))
        if response.get("status") != "ok":
            print(f"start failed: {response}", file=sys.stderr)
            return 1
        session_id = response.get("session_id")
        print(f"# started session {session_id} (argv: {response.get('argv')})", file=sys.stderr)
        end = reader.read_run(control, session_id)
    report(f"session {session_id}", end)
    return 0 if end.complete else 1


if __name__ == "__main__":
    raise SystemExit(main())

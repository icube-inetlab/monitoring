"""Output sinks for the data collector.

The collector formats one measurement line per row as ``"<timestamp> ; <mA>"``
(the *body*). Where that body is written depends on the run mode:

* :class:`FileSink`   - the historical CSV file output (``-f``).
* :class:`StdoutSink` - the historical stdout output (no ``-f``).
* :class:`TcpTextSink`- streams the same text lines to a TCP endpoint (the Docker
  service ingest) so measurements can be consumed in real time instead of being
  written to a CSV.

Only the *terminator* differs between sinks, exactly as the previous inline code
did (``" \\n"`` for the file, ``"\\r"`` + ``print`` newline for stdout). The body
is built unchanged by the collector, so the file and stdout outputs stay
byte-for-byte identical to the previous implementation.

A records driver's rich lines (ADR 0021) are *plain*: every sink ends them
with ``"\\n"`` alone (``make_sink(..., plain=True)``), so a file or stdout holds
one JSON record per line.
"""

from __future__ import annotations

import logging
import socket
from typing import Iterable

logger = logging.getLogger("Data collector")


class RowSink:
    """Destination for formatted measurement lines (bodies without terminator)."""

    def write_rows(self, bodies: Iterable[str]) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class FileSink(RowSink):
    """Write measurement lines to a file, as ``"<body> \\n"`` (unchanged format).

    ``plain``: as ``"<body>\\n"`` instead (a records driver's rich lines).
    """

    def __init__(self, path: str, plain: bool = False):
        self._f = open(path, "w")
        self._terminator = "\n" if plain else " \n"

    def write_rows(self, bodies: Iterable[str]) -> None:
        # Single write per call: at full rate a second is ~100k rows, so per-row
        # writes would dominate the I/O time.
        self._f.write("".join(f"{body}{self._terminator}" for body in bodies))

    def close(self) -> None:
        self._f.close()


class StdoutSink(RowSink):
    r"""Print measurement lines to stdout, as ``print(body + "\r")`` (unchanged).

    ``plain``: as ``print(body)`` instead (a records driver's rich lines).
    """

    def __init__(self, plain: bool = False):
        self._suffix = "" if plain else "\r"

    def write_rows(self, bodies: Iterable[str]) -> None:
        for body in bodies:
            print(body + self._suffix)


class TcpTextSink(RowSink):
    r"""Stream the measurement lines (plain text, ``\n``-terminated) to a TCP peer.

    Same text as the stdout/file output (the terminal-only ``\r`` is dropped). The
    sink is a TCP *client*: it connects to the service ingest endpoint, which fans
    the lines out to the connected consumers.
    """

    def __init__(self, host: str, port: int, connect_timeout: float = 5.0):
        self._sock = socket.create_connection((host, port), timeout=connect_timeout)
        self._sock.settimeout(None)
        self._broken = False

    def write_rows(self, bodies: Iterable[str]) -> None:
        if self._broken:
            return
        data = "".join(f"{body}\n" for body in bodies).encode()
        if not data:
            return
        try:
            self._sock.sendall(data)
        except OSError as e:
            # The consumer/ingest went away: stop streaming but let the
            # acquisition finish cleanly rather than crashing it.
            logger.error(f"Output socket closed, dropping measurements: {e}")
            self._broken = True

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def make_sink(file_value: str | None, output_addr: tuple[str, int] | None,
              plain: bool = False) -> RowSink:
    """Build the output sink for a collector run.

    Priority: an explicit TCP output address (service mode) wins over a file,
    which wins over stdout. ``output_addr`` and ``file_value`` are mutually
    exclusive at the CLI level (see ``monitor.process_arguments``). ``plain``
    ends every line with ``"\\n"`` alone; the TCP sink always does.
    """
    if output_addr is not None:
        host, port = output_addr
        return TcpTextSink(host, port)
    if file_value:
        return FileSink(file_value, plain)
    return StdoutSink(plain)

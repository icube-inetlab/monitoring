"""The collector of a records driver (ADR 0021).

A records driver timestamps and formats its own lines, so this collector only
moves them from the device to the output: no rate check, no decoding, no
timestamping. It runs in its own process, as the samples collectors do, and
takes the same arguments.
"""

from __future__ import annotations

import logging
from multiprocessing.queues import Queue

from drivers.base import RecordDevice

from .data_collector import open_sink

logger = logging.getLogger("Data collector")


def data_collector_records(file_value: str | None, samples_per_sec: int | None,
                           device: RecordDevice, q: Queue,
                           output_addr: tuple[str, int] | None = None) -> None:
    """Write the device's lines for every chunk in ``q`` until the None sentinel, then its last lines.

    Args:
        file_value: output file (None: stdout, or the socket below)
        samples_per_sec: unused: the device applies its own rows per second,
            set when it was opened
        device: the opened records device, whose lines() turns each chunk into
            output lines and final_lines() returns those held to the end
        q: queue of the reader's items, each paired with its system read time:
            raw chunks, and once, when the port failed, the device's marker
            (:meth:`drivers.base.RecordDevice.read`)
        output_addr: optional (host, port); when set, the lines are streamed to
            that TCP endpoint instead of a file/stdout (service mode)

    An output that cannot be opened exits with status 1 (``open_sink``); this
    collector never exits with the samples collector's "no PPS edge" status.
    """
    sink = open_sink(file_value, output_addr, device.plain_lines)
    try:
        lines_written = 0
        while (item := q.get()) is not None:
            chunk, _read_time = item
            lines = device.lines(chunk)
            lines_written += len(lines)
            sink.write_rows(lines)
        lines = device.final_lines()
        lines_written += len(lines)
        sink.write_rows(lines)
        logger.info(f"Total lines written during acquisition: {lines_written}")
    finally:
        # On an error in the device's code too: the fork child exits through
        # os._exit, which flushes no file, so an unclosed sink loses its tail.
        sink.close()

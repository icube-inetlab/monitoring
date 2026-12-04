"""Serialize the current Unix second onto a GPIO pin, once per second.

Author: Yacine Zemali - ICube Laboratory

Runs as its own process next to the acquisition. On every whole second it
serializes that second as an RS232 frame and clocks it out on the TX pin, which
the device samples as digital channel D1 (PORT0 D1 on the PicoScope); the
collector decodes it back (see ``data_collector.decoders.UnixTimeDecoder``).
"""

from __future__ import annotations

import logging
import logging.handlers
import queue
import signal
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import FrameType
from typing import TYPE_CHECKING

from serialize import rs232_close_gpio, rs232_init_gpio, rs232_send, rs232_serialize

if TYPE_CHECKING:
    from gpiozero import DigitalOutputDevice

logger = logging.getLogger("Unix_time")

# Pin carrying the serialized timestamp to the device's D1 input.
TX_GPIO_PIN = 17
# Line rate of the serialized frame. A 35-bit frame therefore takes ~318 ms,
# which must stay well inside one second.
TX_BAUD_RATE = 110
# Frame layout: 32 data bits, even parity, one stop bit (see ADR 0001).
TIMESTAMP_DATA_BITS = 32
TIMESTAMP_PARITY = "even"
TIMESTAMP_STOP_BITS = 1
# Latest start of a frame after its second. A frame starting later than about
# 0.68 s (1 s minus its 318 ms) ends after the next PPS edge, where the
# collector would read it as the next second's (ADR 0013 A21): such a second
# gets no frame at all.
MAX_FRAME_START_DELAY_S = 0.5


@contextmanager
def _logging_off_the_frame_path() -> Iterator[None]:
    """Write this process's log records from a thread of their own.

    A log write can block for seconds while the host's disk writes back (ADR
    0013 A21: up to 1.85 s on an SD card). Here it only queues the record, and
    a listener thread hands it to the root handlers, so a stalled write never
    delays a frame. The records come out unchanged.
    """
    records: queue.SimpleQueue[logging.LogRecord] = queue.SimpleQueue()
    handler = logging.handlers.QueueHandler(records)
    # Without root handlers, logging falls back on lastResort: keep that.
    targets = logging.getLogger().handlers or [logging.lastResort]
    listener = logging.handlers.QueueListener(records, *targets, respect_handler_level=True)
    logger.addHandler(handler)
    logger.propagate = False
    listener.start()
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
        # Writes out what is still queued.
        listener.stop()


def _send_second(second: int, tx: DigitalOutputDevice) -> None:
    """Clock out ``second``'s frame, unless it is too late to start it."""
    delay = time.time() - second
    if delay > MAX_FRAME_START_DELAY_S:
        logger.warning(f"UNIX time (OUT): {second} not sent, {delay:.3f} s late")
        return

    serialized_unix_time = rs232_serialize(
        second,
        data_bits=TIMESTAMP_DATA_BITS,
        parity=TIMESTAMP_PARITY,
        stop_bits=TIMESTAMP_STOP_BITS,
    )
    rs232_send(serialized_unix_time, tx, baud_rate=TX_BAUD_RATE)

    # Logged after the frame, so that the frame's path is the same with or
    # without verbose logging.
    logger.info(f"UNIX time (OUT): {second}")
    logger.debug(f"Serialized data (OUT): {serialized_unix_time}")


def unix_time() -> None:
    """Emit the serialized Unix second on the TX pin until the process is stopped.

    The pin is initialized here, not at import time, so importing this module has
    no hardware side effect. SIGTERM is handled rather than left to the default
    disposition: ``monitor.py`` stops this process with ``Process.terminate()``,
    which runs no ``atexit`` hook, so without this the pin would never be
    released.

    Each frame carries the second the loop slept to, and is sent from the loop
    itself: a signal sent to this process may reach another of its threads
    (lgpio runs one), and the frame would then wait for the next second (ADR
    0013 A21).
    """
    tx = rs232_init_gpio(gpio_pin=TX_GPIO_PIN)

    def stop(signum: int, frame: FrameType | None) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)

    with _logging_off_the_frame_path():
        logger.info("Waiting for whole seconds...")
        try:
            while True:
                now = time.time()
                second = int(now) + 1
                time.sleep(second - now)
                _send_second(second, tx)
        finally:
            # Reached on SystemExit (terminate) and on KeyboardInterrupt alike:
            # leave the line low and hand the pin back instead of leaking it.
            rs232_close_gpio(tx)
            logger.info("UNIX time process stopped; TX pin released.")


if __name__ == "__main__":
    unix_time()

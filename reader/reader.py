"""Read raw chunks from the device and feed them to the collector queue.

Author: Yacine Zemali - ICube Laboratory

The reader is the acquisition hot path: it does nothing but pull raw chunks off
the device (:meth:`drivers.base.Device.read`, or a records device's
:meth:`drivers.base.RecordDevice.read`, inside its ``reader_session()``)
and push them onto the queue, so the collector (a separate process) never blocks
the device read. It stops when SIGALRM fires -- either from the ``-t/--time``
alarm it arms itself, or from ``monitor.py --stop``.
"""

import logging
import signal
from multiprocessing.queues import Queue
from time import time
from types import FrameType

from drivers.base import Device, RecordDevice

logger = logging.getLogger("Reader")


def reader(time_value: int | None, device: Device | RecordDevice, q: Queue,
           ppsptp: bool) -> None:
    """Read from the device into `q` until the sampling duration has elapsed.

    Args:
        time_value: sampling duration in seconds; None samples indefinitely
            (the run then ends on the SIGALRM sent by ``--stop``).
        device: the opened device to read from.
        q: queue the collector process consumes. Each read is paired with the
            system time taken just before it: it anchors the non-PTP timeline,
            and in PPS/PTP mode it tells the collector whether a frame was read
            during the second it carries (ADR 0015).
        ppsptp: whether PPS/PTP timestamping is in use (named in the log only).
    """
    # Set by the SIGALRM handler below; the sampling loops re-check it every read.
    time_elapsed = False

    def timer_handler(signum: int, stack: FrameType | None) -> None:
        """Stop sampling: the duration elapsed, or --stop signalled this process."""
        nonlocal time_elapsed
        time_elapsed = True

    signal.signal(signal.SIGALRM, timer_handler)

    if time_value is not None:
        signal.alarm(time_value)

    # The session prepares the device for reading (the PPK2 flushes stale input)
    # and tears it down on the way out, error included.
    with device.reader_session():
        logger.info(f"Starting reader process in {'PPS/PTP' if ppsptp else 'non-PPS/PTP'} mode")
        # At 100k samples/s this loop runs continuously; the time is taken
        # immediately before the read it goes with.
        while not time_elapsed:
            t = time()
            q.put((device.read(), t))

    logger.debug("Reader process finished.")

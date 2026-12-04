"""The service's side of a power-only session: a hold (ADR 0014).

A power-only session runs ``monitor.py --hold``, which keeps the DUT powered and
runs acquisitions on command: it reads one JSON command per line on its stdin
(``start`` with an acquisition's options, ``stop``) and writes one JSON event
per line on its stdout (``ready``, ``started``, ``ended``, ``rejected``). This
module speaks that protocol and keeps what the service needs from it: whether
the hold is ready and which unit it opened, and the acquisition running inside
it, if any.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .protocol import HoldSettings

logger = logging.getLogger("service")


@dataclass
class HoldAcquisition:
    """An acquisition running inside a hold, from the ``start`` sent to its end.

    ``lost`` means the hold itself went away before reporting the end.
    """

    session_id: str
    started_at: float
    started: bool = False
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    aborted: bool = False
    lost: bool = False
    error: str | None = None


class HoldChannel:
    """The commands to, and the events from, one ``monitor.py --hold`` process."""

    def __init__(self, proc: asyncio.subprocess.Process, settings: HoldSettings) -> None:
        self.proc = proc
        self.settings = settings
        # The unit the hold opened, as its ``ready`` event reports it.
        self.serial: str | None = None
        # Set by ``ready``, or once the hold is gone: then nothing will come.
        self.ready = asyncio.Event()
        self.acquisition: HoldAcquisition | None = None
        self._events = asyncio.create_task(self._read_events())

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None

    def begin(self, session_id: str) -> HoldAcquisition:
        """Record the acquisition a ``start`` about to be sent will run."""
        self.acquisition = HoldAcquisition(session_id=session_id, started_at=time.time())
        return self.acquisition

    async def send(self, command: dict[str, Any]) -> None:
        """Write one command to the hold.

        Raises:
            ConnectionError: the hold is gone.
        """
        self.proc.stdin.write((json.dumps(command) + "\n").encode())
        await self.proc.stdin.drain()

    def end(self, *, aborted: bool = False, lost: bool = False, error: str | None = None) -> None:
        """Mark the running acquisition ended, whatever ended it."""
        acquisition, self.acquisition = self.acquisition, None
        if acquisition is None:
            return
        acquisition.aborted, acquisition.lost, acquisition.error = aborted, lost, error
        acquisition.ended.set()
        logger.info("acquisition %s in the hold ended%s%s", acquisition.session_id,
                    " (aborted)" if aborted else " (hold lost)" if lost else "",
                    f": {error}" if error else "")

    async def _read_events(self) -> None:
        try:
            while line := await self.proc.stdout.readline():
                try:
                    event = json.loads(line)
                except ValueError:
                    logger.warning("hold: not an event: %r", line)
                    continue
                self._handle(event)
        finally:
            # The hold is gone: nothing more will become ready or end.
            self.ready.set()
            self.end(lost=True, error="the power-only session ended")

    def _handle(self, event: dict[str, Any]) -> None:
        name = event.get("event")
        if name == "ready":
            self.serial = event.get("serial")
            self.ready.set()
            logger.info("hold ready: %s", self.serial)
        elif name == "started":
            if self.acquisition is not None:
                self.acquisition.started = True
        elif name == "ended":
            self.end(aborted=bool(event.get("aborted")), error=event.get("error"))
        elif name == "rejected":
            logger.warning("hold refused a command: %s", event.get("message"))
            # Only a refused start ends the acquisition it was to run: a stop
            # refused because its run had just ended changes nothing, even
            # when the next start has been sent since.
            if event.get("cmd") == "start" and self.acquisition is not None \
                    and not self.acquisition.started:
                self.end(error=event.get("message"))
        else:
            logger.warning("hold: unknown event %r", event)

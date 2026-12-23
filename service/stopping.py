"""Bringing a running session down without losing what it measured.

Stopping an acquisition is not "signal it and wait a bit". After the stop signal
the collector still has to consume its queue backlog and write it out, and that
backlog grows with run duration, so a fixed wall-clock budget cannot bound it:
it used to expire mid-flush on long runs and the remainder of a real measurement
was silently thrown away. The escalation here is driven by *lack of progress*
instead, observed on the ingest stream.

Everything is a plain function over explicit arguments -- the process, its group,
the PID file, the broker whose delivery clock is the progress signal -- so this
policy can be read, and tested, without the rest of the service.

An acquisition inside a power-only session (a hold, ADR 0014) is stopped by the
same policy, but its end is the hold's ``ended`` event, not a process exit, and
its escalation aborts the acquisition rather than kill the hold, which would
power the DUT off. Only ``power_off`` stops the hold itself (ADR 0020).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path

from limits import HOLD_ABORT_SIGNAL

from .broker import DataBroker
from .hold import HoldAcquisition, HoldChannel

logger = logging.getLogger("service")

# How long the acquisition may deliver nothing before it is considered stuck.
GRACEFUL_STOP_TIMEOUT_S = 10.0
# Absolute ceiling on the whole drain, a backstop against an acquisition that
# keeps trickling forever. Generous: exceeding it means losing measured data.
GRACEFUL_STOP_MAX_S = 600.0
# How often the drain is re-checked while waiting.
STOP_POLL_INTERVAL_S = 0.25
# Grace given to SIGTERM before escalating to SIGKILL.
STOP_ESCALATION_TIMEOUT_S = 5.0
# How long a power-only session may take to stop before it is considered stuck.
# Stopped with no acquisition inside it (one inside is stopped first,
# stop_hold_acquisition), it has no backlog to flush: it only has to notice the
# signal (its command loop re-checks every monitor.HOLD_POLL_S), power the DUT
# off, close the unit and exit. Generous next to that, and unrelated to the
# acquisition drain.
POWER_ONLY_STOP_TIMEOUT_S = 5.0


async def stop_session(
    proc: asyncio.subprocess.Process | None,
    kind: str | None,
    pgid: int | None,
    pid_file: Path,
    broker: DataBroker,
    max_wait: float | None = None,
) -> str:
    """Stop the running session; return how it ended.

    ``"graceful"`` means an acquisition flushed everything it had measured;
    ``"powered_off"`` that a power-only session released the DUT cleanly.
    ``"terminated"`` and ``"killed"`` mean it was cut short instead -- for an
    acquisition, the tail of the measurements is lost. ``"idle"`` means there was
    nothing to stop.

    ``max_wait`` defaults to :data:`GRACEFUL_STOP_MAX_S`, read at call time so
    the ceiling stays configurable. It bounds the acquisition drain only; a
    power-only session has nothing to flush.
    """
    if max_wait is None:
        max_wait = GRACEFUL_STOP_MAX_S
    if proc is None or proc.returncode is not None:
        return "idle"
    outcome = "powered_off" if kind == "power_only" else "graceful"
    # Graceful stop: SIGALRM to the PID in process.pid (monitor.py's own stop
    # path -- the reader during an acquisition, the hold in power-only mode),
    # so it tears down cleanly and powers the DUT off.
    if not signal_reader(pid_file):
        logger.warning("no process.pid; terminating the session group directly")
        killpg_quiet(pgid, signal.SIGTERM)
        if kind != "power_only":
            # SIGTERM cuts an acquisition short: one still starting drains
            # nothing. A power-only session has no measurements to lose.
            outcome = "terminated"

    if not await _wait_for_stop(proc, kind, broker, max_wait):
        # It is not making progress any more. Escalate to the whole process
        # group, not just the main PID: monitor.py's multiprocessing workers
        # (one of which holds the PPK2) live in that group and would
        # otherwise be orphaned, keeping the device busy after we report idle.
        logger.warning("sending SIGTERM to the session process group")
        killpg_quiet(pgid, signal.SIGTERM)
        outcome = "terminated"
        try:
            await asyncio.wait_for(proc.wait(), timeout=STOP_ESCALATION_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.error("session did not stop; sending SIGKILL to the process group")
            # killpg while the main PID is still unreaped: the pgid stays
            # reserved, so this cannot race a recycled PID. proc.wait() then
            # reaps main; the killed workers are reaped by init.
            killpg_quiet(pgid, signal.SIGKILL)
            outcome = "killed"
            await proc.wait()
    logger.info("%s stop: %s", kind or "session", outcome)
    return outcome


async def _wait_for_stop(
    proc: asyncio.subprocess.Process, kind: str | None, broker: DataBroker, max_wait: float
) -> bool:
    """Wait for the session to exit on its own; False if it has to be forced.

    A power-only session produces no measurements, so the drain heuristic below
    has nothing to observe and would always time out. It only has to notice the
    signal, power the DUT off and exit, which is a bounded wait.
    """
    if kind == "power_only":
        try:
            await asyncio.wait_for(proc.wait(), timeout=POWER_ONLY_STOP_TIMEOUT_S)
        except asyncio.TimeoutError:
            logger.warning("power-only session did not exit on the stop signal")
            return False
        return True
    return await _wait_for_drain(lambda: proc.returncode is not None, broker, max_wait)


async def stop_hold_acquisition(
    hold: HoldChannel, acquisition: HoldAcquisition, pgid: int | None, broker: DataBroker,
    max_wait: float | None = None,
) -> str:
    """Stop ``acquisition``, running inside ``hold``, keeping the hold; return how it ended.

    The hold's ``stop`` (its own SIGALRM to the acquisition's reader), then the
    drain policy of :func:`stop_session`, until the hold reports ``ended``.
    Without progress the acquisition is aborted (``terminated``), then aborted
    again (``killed``): the hold kills its workers and the DUT stays powered.
    Only a hold that still does not answer is killed with its process group,
    which powers the DUT off. An acquisition that has already ended reports how
    it did: ``graceful``, or ``terminated`` if the hold went away.
    """
    if max_wait is None:
        max_wait = GRACEFUL_STOP_MAX_S
    if not acquisition.ended.is_set():
        try:
            await hold.send({"cmd": "stop"})
        except ConnectionError:
            pass  # the hold is gone; its acquisition ends as lost
    outcome = "graceful"
    if not await _wait_for_drain(acquisition.ended.is_set, broker, max_wait):
        outcome = await _abort_hold_acquisition(hold, acquisition, pgid)
    elif acquisition.lost:
        outcome = "terminated"
    logger.info("acquisition in the hold stop: %s", outcome)
    return outcome


async def _abort_hold_acquisition(
    hold: HoldChannel, acquisition: HoldAcquisition, pgid: int | None,
) -> str:
    """Abort the hold's stuck acquisition; kill the hold only if it does not answer."""
    for outcome in ("terminated", "killed"):
        if acquisition.ended.is_set():
            return outcome
        logger.warning("aborting the acquisition inside the hold (%s)", outcome)
        try:
            os.kill(hold.proc.pid, HOLD_ABORT_SIGNAL)
        except ProcessLookupError:
            break
        try:
            await asyncio.wait_for(acquisition.ended.wait(), timeout=STOP_ESCALATION_TIMEOUT_S)
            return outcome
        except asyncio.TimeoutError:
            continue
    logger.error("the hold does not answer; killing its process group (the DUT loses power)")
    killpg_quiet(pgid, signal.SIGKILL)
    await hold.proc.wait()
    return "killed"


async def kill_orphans(proc: asyncio.subprocess.Process) -> None:
    """Once ``proc`` has exited, kill the workers it left if it was killed alone (ADR 0014 A9).

    Killed from outside (``kill -9``, out of memory), a monitor.py leaves its
    acquisition's workers running: they keep the device and, forked from a hold,
    its stdout, so its end never shows. ``returncode`` is polled for the same
    reason: ``proc.wait()`` returns only once the pipes are closed too. Without
    pipes it returns at once, before another session can start.
    """
    exited = asyncio.ensure_future(proc.wait())
    while proc.returncode is None:
        await asyncio.wait({exited}, timeout=STOP_POLL_INTERVAL_S)
    # Not after a SIGTERM: stop_session's went to the workers too, and the
    # timestamp sender may still be releasing its pin.
    if proc.returncode < 0 and proc.returncode != -signal.SIGTERM:
        killpg_quiet(proc.pid, signal.SIGKILL)


async def wait_for_stream_end(broker: DataBroker) -> bool:
    """Wait for an ended run's ingest stream to end, for as long as it delivers (ADR 0018).

    The run's process has exited, or the hold has reported the run's end, but
    its last rows may still be on their way to the service. False if the stream,
    still open, stopped delivering or ran past :data:`GRACEFUL_STOP_MAX_S`.
    """
    return await _wait_for_drain(lambda: not broker.ingest_open, broker, GRACEFUL_STOP_MAX_S,
                                 wake=broker.ingest_ended)


async def _wait_for_drain(
    finished: Callable[[], bool], broker: DataBroker, max_wait: float,
    wake: asyncio.Event | None = None,
) -> bool:
    """Wait for the acquisition to end, for as long as it keeps draining.

    Progress -- measurements still arriving on the ingest socket -- is the honest
    signal that the flush is advancing; see the module docstring for why a fixed
    budget cannot be used instead. ``finished`` says whether it has ended: its
    process exited, or, inside a hold, the hold reported it.

    Returns True if the acquisition ended on its own, False if it stopped making
    progress or ran past ``max_wait``. ``wake``, set when ``finished`` may have
    become true, ends a wait between two checks early.
    """
    started = time.monotonic()
    last_progress = started
    last_seen = broker.last_payload_at
    while not finished():
        now = time.monotonic()
        if broker.last_payload_at != last_seen:
            last_seen = broker.last_payload_at
            last_progress = now
        if now - last_progress > GRACEFUL_STOP_TIMEOUT_S:
            logger.warning(
                "no measurements delivered for %.0f s while stopping; "
                "the acquisition is not draining any more",
                now - last_progress,
            )
            return False
        if now - started > max_wait:
            logger.error(
                "acquisition still draining after %.0f s; giving up "
                "(the tail of this run will be lost)", now - started,
            )
            return False
        if wake is None:
            await asyncio.sleep(STOP_POLL_INTERVAL_S)
        else:
            try:
                await asyncio.wait_for(wake.wait(), timeout=STOP_POLL_INTERVAL_S)
            except asyncio.TimeoutError:
                pass
    return True


def unlink_quiet(path: Path) -> None:
    """Remove the PID guard file, tolerating its absence."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning("could not remove %s: %s", path, e)


def killpg_quiet(pgid: int | None, sig: int) -> None:
    """Send ``sig`` to process group ``pgid``; ignore an already-dead group."""
    if pgid is None:
        return
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def signal_reader(pid_file: Path) -> bool:
    """Send SIGALRM to the PID recorded in ``pid_file`` (graceful stop).

    The PID is the file's first line; monitor.py writes its process's kind
    on the next one (ADR 0020). True too when that process has just ended (a
    timed run's reader): the rest of the run still drains. False without a PID.
    """
    try:
        pid = int(pid_file.read_text().partition("\n")[0])
    except (FileNotFoundError, ValueError):
        return False
    try:
        os.kill(pid, signal.SIGALRM)
    except ProcessLookupError:
        pass
    return True

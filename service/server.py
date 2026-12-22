"""Asyncio TCP service wrapping the monitor.py CLI.

Three TCP endpoints:

* **control** (default ``0.0.0.0:9000``): newline-delimited JSON commands
  (``start`` / ``power_only`` / ``stop`` / ``power_off`` / ``status`` /
  ``ping``). ``start`` maps
  its parameters, the driver among them, to a ``monitor.py`` argv (see
  :mod:`service.protocol`) and launches the acquisition as a subprocess;
  ``power_only`` launches the same program in its DUT-powering mode, which
  acquires nothing.
* **data** (default ``0.0.0.0:9001``): consumers connect here and receive the
  plain-text measurement lines in real time (the same text ``monitor.py`` would
  otherwise print/CSV). The service is a broker: the endpoint is stable and fans
  the lines out to every connected consumer.
* **ingest** (loopback, ephemeral): the ``monitor.py`` subprocess connects here
  (``--output-addr``) and streams its measurement lines, which the broker forwards
  to the data consumers.

Only one process owns the PPK2 at a time, whatever its driver: an acquisition,
or a power-only session. A power-only session holds the DUT power and runs
acquisitions inside it on command (``monitor.py --hold``, ADR 0014; see
:mod:`service.hold`): a ``start`` during it acquires while the DUT stays
powered. ``stop`` ends only an acquisition, and ``power_off`` only a power-only
session with no acquisition inside it (ADR 0020); each is decided against the
state when the service processes it, so a ``stop`` that arrives once its run
has ended acts on nothing. Stopping a process reuses ``monitor.py``'s own
graceful path: a ``SIGALRM`` to the PID recorded in ``process.pid`` makes it
tear down cleanly (DUT power off, stop measuring) instead of being killed. For
an acquisition the reply waits for that teardown, whose last step is the
collector flushing its queue backlog, so a ``stop`` on a long run legitimately
takes seconds; the reply says whether the flush completed. A power-only session
has nothing to flush and powers off promptly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import time
import uuid
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from limits import HOLD_ACQUISITION_MODE

from . import stopping
from .broker import DataBroker
from .hold import HoldAcquisition, HoldChannel
from .protocol import (
    CAPABILITIES,
    CommandError,
    HoldSettings,
    build_hold_start_argv,
    build_power_only_argv,
    build_start_argv,
    hold_settings,
)

logging.basicConfig(
    level=os.environ.get("MONITORING_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("service")

# Where monitor.py lives; also the cwd for the subprocess so its process.pid
# (used by the graceful stop) is created in a known place.
MONITORING_DIR = Path(os.environ.get("MONITORING_DIR", Path(__file__).resolve().parent.parent))
MONITOR_PY = MONITORING_DIR / "monitor.py"

# The stop policy -- how long a session may take to wind down, and when it is
# escalated -- lives in service/stopping.py; it is reached through the module
# (`stopping.X`) rather than imported by value so its budgets stay adjustable.

# How long a start during a power-only session waits for the hold to report the
# unit it opened: detection and the open retries ride out a USB re-enumeration.
HOLD_READY_TIMEOUT_S = 30.0


@dataclass
class Run:
    """An acquisition, from its start until its stream has ended (ADR 0018).

    Its process exiting, or the hold reporting its end, is not enough: its last
    rows may still be on their way to the service. ``over`` is set once its
    ingest stream has ended too, every row handed to the broker.
    """

    session_id: str
    started_at: float
    # The hold's record of it, for a run inside a power-only session.
    acquisition: HoldAcquisition | None = None
    over: asyncio.Event = field(default_factory=asyncio.Event)
    # Its stream was closed before its end: the tail of the run is lost.
    cut: bool = False
    # The rows it handed to the consumers, once over.
    rows: int = 0
    # The stop that ends it, once one is asked: a repeated stop joins it.
    stopping: asyncio.Task | None = None


def parse_addr(value: str, default_host: str, default_port: int) -> tuple[str, int]:
    """Parse ``HOST:PORT`` (either part optional, an IPv6 host in brackets) into ``(host, port)``."""
    host, sep, port = value.rpartition(":")
    if not sep:
        return default_host, int(value) if value else default_port
    if host.startswith("[") and host.endswith("]") and ":" in host:
        host = host[1:-1]
    return (host or default_host), (int(port) if port else default_port)


class MonitoringService:
    def __init__(
        self,
        control_addr: tuple[str, int],
        data_addr: tuple[str, int],
        monitor_cmd: list[str] | None = None,
        cwd: Path = MONITORING_DIR,
        ingest_host: str = "127.0.0.1",
        driver_configs: Mapping[str, str] | None = None,
    ):
        self.control_addr = control_addr
        self.data_addr = data_addr
        self.ingest_host = ingest_host
        self.monitor_cmd = monitor_cmd or [sys.executable, str(MONITOR_PY)]
        self.cwd = cwd
        # Node-owned paths, copied so the caller cannot change a running service's
        # configuration. Never client parameters (ADR 0023).
        self.driver_configs = dict(driver_configs) if driver_configs is not None else {}
        # monitor.py writes here (relative to its cwd) the PID its graceful stop
        # signals: an acquisition's reader, or a power-only session's hold.
        self._pid_file = cwd / "process.pid"

        # Fan-out of the measurement stream to the data consumers, and the
        # delivery-lag figures `status` reports (see service/broker.py).
        self._broker = DataBroker()
        self._proc: asyncio.subprocess.Process | None = None
        # Process-group id of the running acquisition. monitor.py is spawned with
        # start_new_session=True, so it leads its own group; the stop path signals
        # the whole group to also reap its multiprocessing children (see _stop_session).
        self._pgid: int | None = None
        # What the running subprocess is doing: "acquisition" or "power_only".
        # The two are stopped the same way but report different states. A
        # power-only session has measurements to flush or lag figures to report
        # only while an acquisition runs inside it (self._hold.acquisition).
        self._session_kind: str | None = None
        self._session_id: str | None = None
        self._started_at: float | None = None
        # The power-only session's channel to its hold (ADR 0014), and the
        # acquisition running inside it; None for an acquisition of its own.
        self._hold: HoldChannel | None = None
        # The current or last acquisition, and the task that follows it to its
        # stream's end.
        self._run: Run | None = None
        self._run_follower: asyncio.Task | None = None
        # The last acquisition that ended, as `status` reports it.
        self._last_run: dict | None = None
        self._lock = asyncio.Lock()

        self._ingest_server: asyncio.AbstractServer | None = None
        self._data_server: asyncio.AbstractServer | None = None
        self._control_server: asyncio.AbstractServer | None = None
        self.ingest_port: int | None = None

    # ----- lifecycle -----------------------------------------------------

    async def start_servers(self) -> None:
        self._ingest_server = await asyncio.start_server(
            self._handle_ingest, self.ingest_host, 0
        )
        self.ingest_port = self._ingest_server.sockets[0].getsockname()[1]
        self._data_server = await asyncio.start_server(
            self._handle_data, self.data_addr[0], self.data_addr[1]
        )
        self._control_server = await asyncio.start_server(
            self._handle_control, self.control_addr[0], self.control_addr[1]
        )
        # Reflect the actually-bound ports (relevant when a port of 0 was asked).
        self.control_addr = self._control_server.sockets[0].getsockname()[:2]
        self.data_addr = self._data_server.sockets[0].getsockname()[:2]
        logger.info(
            "Service ready: control=%s:%s data=%s:%s ingest=127.0.0.1:%s",
            *self.control_addr, *self.data_addr, self.ingest_port,
        )

    async def aclose(self) -> None:
        """Stop the active session and shut the servers down.

        The drain gets a short ceiling here, unlike an explicit ``stop``: the
        service itself is going away (it was signalled, or the container is being
        torn down), so it cannot wait minutes for a long backlog to flush. An
        acquisition inside a hold ends first, then the hold, which powers the
        DUT off.
        """
        if self._holding() and self._hold.acquisition is not None:
            await stopping.stop_hold_acquisition(self._hold, self._hold.acquisition, self._pgid,
                                                 self._broker,
                                                 max_wait=stopping.GRACEFUL_STOP_TIMEOUT_S)
        await self._stop_session(max_wait=stopping.GRACEFUL_STOP_TIMEOUT_S)
        for server in (self._control_server, self._data_server, self._ingest_server):
            if server is not None:
                server.close()
        self._broker.close_consumers()

    # ----- control protocol ----------------------------------------------

    async def _handle_control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        logger.info("control client connected: %s", peer)
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                response = await self._dispatch(line)
                writer.write((json.dumps(response) + "\n").encode())
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            logger.info("control client disconnected: %s", peer)

    async def _dispatch(self, line: bytes) -> dict:
        try:
            message = json.loads(line)
        except json.JSONDecodeError as e:
            return {"status": "error", "code": "bad_json", "message": str(e)}
        if not isinstance(message, dict):
            return {"status": "error", "code": "bad_request", "message": "command must be an object"}

        action = message.get("action")
        if action == "ping":
            return {"status": "ok"}
        if action == "status":
            return self._status()
        if action == "start":
            return await self._start(message.get("params") or {})
        if action == "power_only":
            return await self._power_only(message.get("params") or {})
        if action == "stop":
            return await self._stop()
        if action == "power_off":
            return await self._power_off()
        return {"status": "error", "code": "unknown_action", "message": f"unknown action: {action!r}"}

    def _status(self) -> dict:
        live = self._proc is not None and self._proc.returncode is None
        in_hold = self._hold.acquisition if self._holding() else None
        # Only an acquisition streams: a power-only session with none inside it
        # is busy but silent, and a consumer must be able to tell that from a
        # stalled acquisition. An acquisition lasts until its stream has ended
        # (ADR 0018); one inside the hold, from the start sent to it.
        run = self._unfinished_run() or in_hold
        data_lag_s = data_age_s = None
        if run is not None and self._broker.last_payload_at is not None:
            # How far the newest delivered measurement was behind the node's own
            # clock when it was delivered. Both clocks are this node's, so the
            # figure is independent of the consumer's clock -- which is the point:
            # a consumer cannot tell "the node is behind" from "our clocks differ"
            # by looking at timestamps alone.
            data_lag_s = round(self._broker.last_payload_at - self._broker.last_payload_time, 3)
            # Freshness of that figure. The PPS/PTP collector emits one block per
            # second, so an age above ~1 s means the stream has actually stalled.
            data_age_s = round(time.time() - self._broker.last_payload_at, 3)
        # The current session: the acquisition while one runs, inside a hold too.
        if run is not None:
            state, session_id, started_at = "running", run.session_id, run.started_at
        elif live:
            state, session_id, started_at = "powering", self._session_id, self._started_at
        else:
            state, session_id, started_at = "idle", None, None
        return {
            "status": "ok",
            "state": state,
            "session_id": session_id,
            "started_at": started_at,
            "consumers": self._broker.consumer_count,
            "data_lag_s": data_lag_s,
            "data_age_s": data_age_s,
            "hold": self._hold_status() if self._holding() else None,
            "last_run": self._last_run,
        }

    def _hold_status(self) -> dict:
        """The power-only session, whose settings an acquisition inside it keeps."""
        settings = self._hold.settings
        return {
            "session_id": self._session_id,
            "started_at": self._started_at,
            "device": self._hold.serial or settings.device,
            "mode": settings.mode,
            "voltage": settings.voltage,
        }

    def _holding(self) -> bool:
        """True while a power-only session (a hold) is live."""
        return self._hold is not None and self._hold.alive

    def _unfinished_run(self) -> Run | None:
        """The acquisition whose stream has not ended yet, if any (ADR 0018)."""
        run = self._run
        return run if run is not None and not run.over.is_set() else None

    def _begin_run(self, session_id: str, started_at: float, ended: Awaitable[object],
                   acquisition: HoldAcquisition | None = None) -> None:
        """Record an acquisition just started; ``ended`` completes when it has ended."""
        self._run = Run(session_id, started_at, acquisition)
        self._run_follower = asyncio.create_task(self._follow_run(self._run, ended))

    async def _follow_run(self, run: Run, ended: Awaitable[object]) -> None:
        """Mark ``run`` over once it has ended and its stream has ended too.

        A stream still open that delivers nothing more is closed without its
        end; no other run can start meanwhile, so it can only be this run's.
        """
        await ended
        if not await stopping.wait_for_stream_end(self._broker):
            logger.warning("closing the stream of acquisition %s before its end", run.session_id)
            self._broker.abandon_ingest()
            run.cut = True
        run.rows = self._broker.rows
        self._last_run = {"session_id": run.session_id, "rows": run.rows}
        logger.info("acquisition %s: its stream has ended, %d rows", run.session_id, run.rows)
        run.over.set()

    async def _start(self, params: dict) -> dict:
        await self._wait_for_hold()
        async with self._lock:
            if self._holding():
                reply = await self._start_in_hold(params)
                if reply is not None:
                    return reply
            busy = self._busy_error()
            if busy is not None:
                return busy
            try:
                argv = build_start_argv(params, (self.ingest_host, self.ingest_port),
                                        self.driver_configs)
            except CommandError as e:
                return {"status": "error", "code": e.code, "message": e.message}
            return await self._spawn(argv, "acquisition")

    async def _power_only(self, params: dict) -> dict:
        """Keep the PPK2 conducting so the DUT stays powered, without acquiring.

        Same subprocess, same stop path; it simply never streams. Running it
        through the service (rather than a shell inside the container) is what
        keeps the ``process.pid`` guard consistent: the busy check below is the
        one place that knows the device is taken.
        """
        async with self._lock:
            busy = self._busy_error()
            if busy is not None:
                return busy
            try:
                argv = build_power_only_argv(params)
                settings = hold_settings(params)
            except CommandError as e:
                return {"status": "error", "code": e.code, "message": e.message}
            return await self._spawn(argv, "power_only", settings)

    async def _wait_for_hold(self) -> None:
        """Wait, bounded, for a hold that can acquire to report its unit. Never under ``self._lock``.

        Detection and the open retries ride out a USB re-enumeration, which
        takes seconds: under the lock, every other client's command would wait
        too. :meth:`_start_in_hold` then finds the hold ready, or refuses.
        """
        hold = self._hold if self._holding() else None
        if hold is None or hold.settings.mode != HOLD_ACQUISITION_MODE:
            return
        try:
            await asyncio.wait_for(hold.ready.wait(), timeout=HOLD_READY_TIMEOUT_S)
        except asyncio.TimeoutError:
            pass

    async def _start_in_hold(self, params: dict) -> dict | None:
        """Run an acquisition inside the power-only session (ADR 0014). Call under ``self._lock``.

        Returns the reply, or None if the hold went away meanwhile: the device
        is then free, and the start proceeds as from idle.
        """
        hold = self._hold
        if hold.settings.mode != HOLD_ACQUISITION_MODE:
            return {"status": "error", "code": "already_running",
                    "message": f"a DUT is being powered (power-only mode) in {hold.settings.mode}; "
                               f"acquisitions inside it need {HOLD_ACQUISITION_MODE}"}
        if hold.acquisition is not None or self._unfinished_run() is not None:
            return {"status": "error", "code": "already_running",
                    "message": "an acquisition is already running"}
        # Set by ready, or by the hold's end: _wait_for_hold waited for either.
        if not hold.ready.is_set():
            return {"status": "error", "code": "already_running",
                    "message": "a DUT is being powered (power-only mode); "
                               "the unit is not open yet"}
        if not hold.alive:
            return None
        try:
            argv = build_hold_start_argv(params, hold.settings, hold.serial,
                                         (self.ingest_host, self.ingest_port))
        except CommandError as e:
            return {"status": "error", "code": e.code, "message": e.message}
        acquisition = hold.begin(uuid.uuid4().hex)
        # Never report the previous acquisition's lag against this one.
        self._broker.reset()
        logger.info("starting acquisition %s inside the hold: %s", acquisition.session_id,
                    " ".join(argv))
        try:
            await hold.send({"cmd": "start", "argv": argv})
        except ConnectionError:
            hold.end(lost=True, error="the power-only session ended")
            return None
        self._begin_run(acquisition.session_id, acquisition.started_at,
                        acquisition.ended.wait(), acquisition)
        return {"status": "ok", "session_id": acquisition.session_id, "argv": argv}

    def _busy_error(self) -> dict | None:
        """Reject a new session while one is live; the PPK2 takes a single owner.

        Returns the error reply, or None if the device is free. An acquisition
        whose stream has not ended yet still holds it, so that two runs' streams
        never mix on the broker (ADR 0018).
        """
        if self._unfinished_run() is not None:
            return {"status": "error", "code": "already_running",
                    "message": "an acquisition is already running"}
        if self._proc is None or self._proc.returncode is not None:
            return None
        message = ("a DUT is being powered (power-only mode)"
                   if self._session_kind == "power_only"
                   else "an acquisition is already running")
        return {"status": "error", "code": "already_running", "message": message}

    async def _spawn(self, argv: list[str], kind: str, hold: HoldSettings | None = None) -> dict:
        """Launch monitor.py and record the session. Call under ``self._lock``.

        ``hold`` is a power-only session's: its commands and events go through
        the process's stdin and stdout (:class:`HoldChannel`).
        """
        # A stale PID file would make monitor.py refuse to start.
        stopping.unlink_quiet(self._pid_file)
        cmd = [*self.monitor_cmd, *argv]
        logger.info("starting %s: %s", kind, " ".join(cmd))
        piped = hold is not None
        self._proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(self.cwd),
            stdin=asyncio.subprocess.PIPE if piped else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if piped else None, start_new_session=True,
        )
        self._hold = HoldChannel(self._proc, hold) if hold is not None else None
        # start_new_session=True makes the child a session/group leader, so
        # its pgid equals its pid; capture it now to signal the whole group
        # (including the multiprocessing workers) on stop.
        try:
            self._pgid = os.getpgid(self._proc.pid)
        except ProcessLookupError:
            self._pgid = self._proc.pid
        self._session_kind = kind
        self._session_id = uuid.uuid4().hex
        self._started_at = time.time()
        # Never report the previous session's lag against the new one.
        self._broker.reset()
        asyncio.create_task(self._reap(self._proc, self._session_id))
        if kind == "acquisition":
            self._begin_run(self._session_id, self._started_at, self._proc.wait())
        return {"status": "ok", "session_id": self._session_id, "argv": argv}

    async def _stop(self) -> dict:
        """End the running acquisition; never a power-only session (ADR 0020).

        Decided under the lock, against the state at that moment: with no
        acquisition running -- one that has ended on its own included -- it is
        ``not_running`` and changes nothing, a power-only session staying up
        with its DUT powered. A repeated stop joins the one in progress, so a
        run is stopped once and every stop of it gets the same reply.
        """
        async with self._lock:
            run = self._unfinished_run()
            if run is None:
                message = "no acquisition is running"
                if self._holding():
                    message += "; the power-only session keeps the DUT powered (power_off ends it)"
                return {"status": "error", "code": "not_running", "message": message}
            if run.stopping is None:
                live = self._proc is not None and self._proc.returncode is None
                in_hold = self._hold.acquisition if self._holding() else None
                run.stopping = asyncio.create_task(self._end_run(run, in_hold, live))
        # Shielded: a client that goes away must not cancel the stop other
        # clients wait for.
        outcome = await asyncio.shield(run.stopping)
        # The run's rows: a consumer that has read as many has every row.
        return {"status": "ok", "stop": outcome, "rows": run.rows}

    async def _end_run(self, run: Run, in_hold: HoldAcquisition | None, live: bool) -> str:
        """Stop ``run`` and wait for its stream's end; return how it ended.

        ``in_hold`` and ``live`` are the state the stop was decided on: the
        acquisition running inside the hold, if any, and whether a process
        was running. Only a standalone acquisition's process is stopped here;
        the hold around a run inside it is left powering.
        """
        if in_hold is not None:
            outcome = await stopping.stop_hold_acquisition(self._hold, in_hold, self._pgid,
                                                           self._broker)
        elif run.acquisition is not None or not live:
            # The run has ended, only its stream is still arriving: nothing to
            # signal, and the stop is the run's, not the hold's around it.
            outcome = "terminated" if run.acquisition is not None and run.acquisition.lost \
                else "graceful"
        else:
            # A standalone acquisition, whose process is the session: no
            # other session can start while its run is unfinished.
            outcome = await self._stop_session()
        await run.over.wait()
        # "graceful" means the acquisition flushed everything it had measured.
        # Anything else means it was cut short and the tail of the
        # measurements is missing -- which used to be reported as a plain
        # success.
        if run.cut and outcome == "graceful":
            outcome = "terminated"
        return outcome

    async def _power_off(self) -> dict:
        """End the power-only session, powering the DUT off (ADR 0020).

        Only with no acquisition running inside it: one running, or whose
        stream has not ended, gets ``already_running`` and nothing changes.
        With no session there is nothing to power off: ``already_off``, so a
        repeated power_off is harmless. Decided and carried out under the
        lock, so no acquisition can start inside the session meanwhile; the
        session's stop is bounded (``stopping.POWER_ONLY_STOP_TIMEOUT_S``).
        """
        async with self._lock:
            if self._unfinished_run() is not None:
                return {"status": "error", "code": "already_running",
                        "message": "an acquisition is running; stop it before power_off"}
            if self._proc is None or self._proc.returncode is not None:
                return {"status": "ok", "stop": "already_off"}
            # A live process with no unfinished run is a power-only session:
            # a standalone acquisition's run lasts as long as its process.
            # "powered_off" means it released the DUT cleanly.
            return {"status": "ok", "stop": await self._stop_session()}

    async def _reap(self, proc: asyncio.subprocess.Process, session_id: str) -> None:
        code = await proc.wait()
        logger.info("session %s exited with code %s", session_id, code)
        if self._session_id == session_id:
            stopping.unlink_quiet(self._pid_file)

    async def _stop_session(self, max_wait: float | None = None) -> str:
        """Stop the running session; return how it ended (see `stopping`)."""
        return await stopping.stop_session(
            self._proc, self._session_kind, self._pgid,
            self._pid_file, self._broker, max_wait,
        )

    # ----- data endpoints -------------------------------------------------

    async def _handle_data(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        self._broker.add_consumer(writer)
        logger.info("consumer connected: %s (%d total)", peer, self._broker.consumer_count)
        try:
            # Consumers are read-only; wait until the client disconnects.
            await reader.read()
        except ConnectionError:
            pass
        finally:
            self._broker.discard_consumer(writer)
            writer.close()
            logger.info("consumer disconnected: %s (%d left)", peer, self._broker.consumer_count)

    async def _handle_ingest(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # The monitor.py subprocess connects here and streams measurement lines.
        self._broker.open_ingest(writer)
        try:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                self._broker.handle_chunk(chunk)
        except ConnectionError:
            pass
        finally:
            self._broker.close_ingest(writer)
            writer.close()


async def _amain() -> None:
    control_addr = parse_addr(os.environ.get("MONITORING_CONTROL_ADDR", "0.0.0.0:9000"), "0.0.0.0", 9000)
    data_addr = parse_addr(os.environ.get("MONITORING_DATA_ADDR", "0.0.0.0:9001"), "0.0.0.0", 9001)
    # Each configuration-capable driver gets only its own non-empty node path
    # (ADR 0023). No hardware adapter is loaded to inspect these capabilities.
    driver_configs = {}
    for driver, capabilities in CAPABILITIES.items():
        if capabilities.config_file:
            config = os.environ.get(f"MONITORING_{driver.upper()}_CONFIG")
            if config:
                driver_configs[driver] = config
    service = MonitoringService(control_addr, data_addr, driver_configs=driver_configs)
    await service.start_servers()

    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, shutdown.set)
    await shutdown.wait()
    logger.info("shutting down")
    await service.aclose()


def main() -> None:
    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

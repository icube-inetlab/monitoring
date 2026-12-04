"""Helpers for the tests of the service's demo clients (``service/*_example.py``).

A demo runs in a child Python against the real :class:`MonitoringService` of
the test's event loop, whose "monitor.py" is a stand-in of ``service_support``:
its Ctrl-C is then a real SIGINT, and a demo that hangs is killed at the test's
deadline instead of hanging the suite. Its control connection goes through a
:class:`ControlProxy`, which records every command it sent and every reply, per
connection (what the demo did, not what it says it did), and can make the node
look older than ADR 0014 or 0018 by dropping fields from its replies, or older
than ADR 0020 by answering as such a node did (no ``power_off``). Its data
connections can go through a :class:`DataLink`, which counts them, notes a
``start`` sent before the run's data connection, and can stop carrying one of
them, as a link that stops delivering, or carry them slower than the run.
"""

from __future__ import annotations

import ast
import asyncio
import itertools
import json
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from service_support import cmd, hold_log, make_service, wait_consumers

REPO = Path(__file__).resolve().parent.parent

# The fields a node older than each ADR does not send, by the action replied to.
OLDER_THAN_ADR_0018 = {"status": ("last_run",), "stop": ("rows",)}
OLDER_THAN_ADR_0014 = {"status": ("hold", "last_run"), "stop": ("rows",)}

# Module globals set in the demo's process before its main() runs: bounded,
# quicker waits. Polling more often changes no outcome, only how soon it shows.
FAST = {
    "service.client_example.TAIL_TIMEOUT_S": 5.0,
    "service.client_example.READ_TIMEOUT_S": 0.2,
    "service.client_example.POLL_INTERVAL_S": 0.1,
    "service.power_only_example.POLL_INTERVAL_S": 0.1,
}

# Runs one demo's main() with the settings given; SIGINT raises KeyboardInterrupt
# as at a terminal, whatever disposition the test runner's process left it.
_LAUNCHER = """\
import importlib, json, signal, sys
signal.signal(signal.SIGINT, signal.default_int_handler)
for name, value in json.loads(sys.argv[1]).items():
    module_name, attr = name.rsplit(".", 1)
    module = importlib.import_module(module_name)
    assert hasattr(module, attr), name + " does not exist"
    setattr(module, attr, value)
raise SystemExit(importlib.import_module(sys.argv[2]).main(sys.argv[3:]))
"""

# A measurement line as the stand-ins write them.
ROW = r"\d+\.\d{6} ; 7\.8000"


async def until(predicate: Callable[[], object], what: str, timeout: float = 10) -> None:
    """Wait until ``predicate()`` holds; fail naming ``what`` after ``timeout`` s."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(f"timed out after {timeout} s waiting for {what}")
        await asyncio.sleep(0.02)


class Demo:
    """A demo's child process: its stdout and stderr lines as they come, and its exit."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self.out: list[str] = []
        self.err: list[str] = []
        self._readers = [asyncio.create_task(self._collect(proc.stdout, self.out)),
                         asyncio.create_task(self._collect(proc.stderr, self.err))]

    @classmethod
    async def launch(cls, module: str, argv: list[str], settings: dict) -> Demo:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _LAUNCHER, json.dumps(settings), f"service.{module}", *argv,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=REPO,
            env={**os.environ, "PYTHONPATH": str(REPO), "PYTHONUNBUFFERED": "1"})
        return cls(proc)

    @staticmethod
    async def _collect(stream: asyncio.StreamReader, lines: list[str]) -> None:
        while line := await stream.readline():
            lines.append(line.decode(errors="replace").rstrip("\n"))

    @property
    def running(self) -> bool:
        return self.proc.returncode is None

    def err_line(self, prefix: str) -> str | None:
        """Its first stderr line that starts with ``prefix``."""
        return next((line for line in self.err if line.startswith(prefix)), None)

    async def wait_err(self, prefix: str, timeout: float = 10) -> str:
        """Its first stderr line starting with ``prefix``, once it has written it."""
        await until(lambda: self.err_line(prefix) is not None or not self.running,
                    f"a stderr line starting {prefix!r}", timeout)
        await asyncio.sleep(0.05)  # let a just-exited demo's last lines in
        line = self.err_line(prefix)
        if line is None:
            raise AssertionError(f"the demo exited ({self.proc.returncode}) without "
                                 f"{prefix!r}; stderr: {self.err}")
        return line

    async def wait_out(self, count: int, timeout: float = 10) -> None:
        await until(lambda: len(self.out) >= count or not self.running,
                    f"{count} stdout lines", timeout)
        if len(self.out) < count:
            raise AssertionError(f"the demo exited ({self.proc.returncode}) after "
                                 f"{len(self.out)} stdout lines; stderr: {self.err}")

    def interrupt(self) -> None:
        """Ctrl-C."""
        self.proc.send_signal(signal.SIGINT)

    async def finish(self, timeout: float = 30) -> int:
        """Its exit status; killed, and the test failed, if it is still running at ``timeout``."""
        try:
            code = await asyncio.wait_for(self.proc.wait(), timeout)
        except asyncio.TimeoutError:
            await self.kill()
            raise AssertionError(f"the demo was still running after {timeout} s; "
                                 f"stdout: {self.out[-5:]}, stderr: {self.err}") from None
        await asyncio.gather(*self._readers)
        return code

    async def kill(self) -> None:
        if self.running:
            self.proc.kill()
            await self.proc.wait()
        await asyncio.gather(*self._readers)


@dataclass
class Exchange:
    """One command a client sent through the proxy, and the reply."""

    conn: int  # the client's connection, numbered from 1 in the order they were made
    command: dict
    upstream: dict | None = None  # the reply as the service (or the older node) sent it
    reply: dict | None = None  # the reply as the client was sent it
    # An older node's own reply to a command it does not know, which never reaches the service.
    local: dict | None = None

    @property
    def action(self) -> str | None:
        return self.command.get("action")


class ControlProxy:
    """The control endpoint seen through a recorder.

    ``strip`` maps an action to the reply fields to drop (a node older than an
    ADR); ``rewrite(exchange, reply)`` may replace a reply. ``before(exchange)``
    is awaited before a command reaches the service, ``after(exchange)`` once
    the service has replied and before the client is sent the reply.
    ``withhold(exchange)``, while set, holds back the first reply it matches
    until :meth:`release`: the client is then sent it late, as a reply that was
    still on its way when the client gave up waiting for it.

    ``older_than_adr_0020`` makes the node one that has no ``power_off``: it
    answers it ``unknown_action`` and does nothing (a ``ping`` reaches the
    service in its place, keeping the replies in order), and its ``stop`` ends
    the innermost session, as ``stop`` did then: the running acquisition, else
    the power-only session. That ``stop`` reaches the service, then, if it
    found no acquisition, a ``power_off``, whose reply is the stop's unless
    there was no session either. For clients that wait for each reply before
    their next command, as the demos do.
    """

    def __init__(self, upstream: tuple[str, int], strip: dict | None = None,
                 rewrite: Callable[[Exchange, dict], dict] | None = None,
                 older_than_adr_0020: bool = False) -> None:
        self._upstream = upstream
        self._strip = strip or {}
        self._rewrite = rewrite
        self._older_than_adr_0020 = older_than_adr_0020
        self.before: Callable[[Exchange], Awaitable[None]] | None = None
        self.after: Callable[[Exchange], Awaitable[None]] | None = None
        self.withhold: Callable[[Exchange], bool] | None = None
        self.held: Exchange | None = None
        self.exchanges: list[Exchange] = []
        self._release = asyncio.Event()
        self._numbers = itertools.count(1)
        self._tasks: set[asyncio.Task] = set()
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> str:
        """Start listening; its ``HOST:PORT``."""
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"{host}:{port}"

    def release(self) -> None:
        self._release.set()

    async def aclose(self) -> None:
        self._release.set()
        if self._server is not None:
            self._server.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def sent(self, action: str | None = None) -> list[Exchange]:
        """The commands sent, in order; only those of ``action`` if given."""
        return [e for e in self.exchanges if action is None or e.action == action]

    def conn_of(self, action: str) -> int | None:
        """The connection the first ``action`` command was sent on."""
        return next((e.conn for e in self.exchanges if e.action == action), None)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = next(self._numbers)
        up_reader, up_writer = await asyncio.open_connection(*self._upstream)
        pending: asyncio.Queue[Exchange] = asyncio.Queue()
        task = asyncio.create_task(self._pass_replies(up_reader, up_writer, writer, pending))
        self._tasks.add(task)
        try:
            while line := await reader.readline():
                exchange = Exchange(conn, json.loads(line))
                self.exchanges.append(exchange)
                if self.before is not None:
                    await self.before(exchange)
                if self._older_than_adr_0020 and exchange.action == "power_off":
                    exchange.local = {"status": "error", "code": "unknown_action",
                                      "message": "unknown action: 'power_off'"}
                    line = b'{"action": "ping"}\n'
                pending.put_nowait(exchange)
                up_writer.write(line)
                await up_writer.drain()
        except (ConnectionError, ValueError):
            pass
        finally:
            # The service answers what it was sent, then sees the end.
            try:
                up_writer.write_eof()
            except (OSError, RuntimeError):
                up_writer.close()

    async def _pass_replies(self, up_reader, up_writer, writer, pending) -> None:
        try:
            while line := await up_reader.readline():
                exchange = pending.get_nowait()
                exchange.upstream = json.loads(line) if exchange.local is None else exchange.local
                if (self._older_than_adr_0020 and exchange.action == "stop"
                        and exchange.upstream.get("code") == "not_running"):
                    up_writer.write(b'{"action": "power_off"}\n')
                    await up_writer.drain()
                    off = json.loads(await up_reader.readline())
                    if off.get("stop") != "already_off":
                        exchange.upstream = off
                dropped = self._strip.get(exchange.action, ())
                reply = {k: v for k, v in exchange.upstream.items() if k not in dropped}
                if self._rewrite is not None:
                    reply = self._rewrite(exchange, reply)
                exchange.reply = reply
                if self.after is not None:
                    await self.after(exchange)
                if self.withhold is not None and self.withhold(exchange):
                    self.withhold = None
                    self.held = exchange
                    await self._release.wait()
                writer.write((json.dumps(reply) + "\n").encode())
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()
            up_writer.close()


class DataLink:
    """The data endpoint through a link: it counts the connections made through it.

    ``cut`` maps a connection's number (from 1) to how many complete lines the
    link carries on it; then it carries 10 bytes of the next line and nothing
    more, as a link that stops delivering, while the service goes on writing.
    ``pace``, ``(size, pause)``, makes it slower than the run: it carries at
    most ``size`` bytes, then pauses ``pause`` s, the rest waiting in its buffers.
    """

    def __init__(self, service, cut: dict[int, int] | None = None,
                 pace: tuple[int, float] | None = None) -> None:
        self._service = service
        self._cut = cut or {}
        self._pace = pace
        self.accepted = 0
        self._connecting = 0
        self._upstreams: set[tuple] = set()
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"{host}:{port}"

    def close(self) -> None:
        if self._server is not None:
            self._server.close()

    def settled(self) -> bool:
        """Every connection made through the link is one of the service's consumers.

        Read from the broker's consumers (private): a count cannot tell a
        consumer just added from one about to be discarded.
        """
        peers = {w.get_extra_info("peername") for w in self._service._broker._consumers}
        return self._connecting == 0 and self._upstreams <= peers

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.accepted += 1
        lines_left = self._cut.get(self.accepted)
        self._connecting += 1
        try:
            up_reader, up_writer = await asyncio.open_connection(*self._service.data_addr)
        finally:
            self._connecting -= 1
        address = up_writer.get_extra_info("sockname")
        self._upstreams.add(address)

        async def forward() -> None:
            nonlocal lines_left
            size, pause = self._pace or (65536, 0)
            while data := await up_reader.read(size):
                if lines_left is None:
                    writer.write(data)
                elif lines_left >= 0:
                    end, position = len(data), 0
                    while lines_left > 0 and (newline := data.find(b"\n", position)) >= 0:
                        position, lines_left = newline + 1, lines_left - 1
                    if lines_left == 0:
                        end, lines_left = min(len(data), position + 10), -1
                    writer.write(data[:end])
                await writer.drain()
                if pause:
                    await asyncio.sleep(pause)

        forwarding = asyncio.create_task(forward())
        try:
            await reader.read()  # the client's end of the connection
        except ConnectionError:
            pass
        finally:
            forwarding.cancel()
            await asyncio.gather(forwarding, return_exceptions=True)
            self._upstreams.discard(address)
            up_writer.close()
            writer.close()


class Node:
    """The real service with a stand-in "monitor.py", for a demo to talk to.

    Its control endpoint is reached through a :class:`ControlProxy`
    (``control``); its data endpoint directly, or through a :class:`DataLink`
    given ``link``, ``cut`` or ``pace`` (``data``). The test's own commands go
    straight to the service on a connection of its own; only the demo's see a
    node ``older_than_adr_0020``.
    """

    def __init__(self, tmp_path: Path, source: str, name: str = "fake_monitor.py", *,
                 strip: dict | None = None, rewrite=None, cut: dict[int, int] | None = None,
                 pace: tuple[int, float] | None = None, link: bool = False,
                 older_than_adr_0020: bool = False) -> None:
        self.tmp_path = tmp_path
        self.service = make_service(tmp_path, source, name)
        self._strip, self._rewrite = strip, rewrite
        self._older_than_adr_0020 = older_than_adr_0020
        self._use_link = link or cut is not None or pace is not None
        self._cut, self._pace = cut, pace
        self.link: DataLink | None = None
        # Through the link: the starts (numbered from 1) the demo sent before
        # the run's data connection had reached the service.
        self.unconnected_starts: list[int] = []
        self.demos: list[Demo] = []
        self._consumers: list[asyncio.StreamWriter] = []
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> Node:
        await self.service.start_servers()
        self.proxy = ControlProxy(self.service.control_addr, self._strip, self._rewrite,
                                  self._older_than_adr_0020)
        self.control = await self.proxy.start()
        if self._use_link:
            self.link = DataLink(self.service, self._cut, self._pace)
            self.data = await self.link.start()
            self.proxy.before = self._run_connected
        else:
            self.data = "%s:%d" % self.service.data_addr
        self._cr, self._cw = await asyncio.open_connection(*self.service.control_addr)
        return self

    async def __aexit__(self, *exc_info) -> None:
        for demo in self.demos:
            await demo.kill()
        for writer in (*self._consumers, self._cw):
            writer.close()
        await self.proxy.aclose()
        if self.link is not None:
            self.link.close()
        await self.service.aclose()

    async def _run_connected(self, exchange: Exchange) -> None:
        """Hold a ``start`` until the run's data connection reaches the service.

        A demo connects before it sends ``start``; through the link that
        connection takes a few more steps than the ``start`` itself might. A
        demo that opens no connection for the run before its ``start``, or
        opens it only after the reply, is let through after 5 s, and the
        start's number noted in ``unconnected_starts``.
        """
        if exchange.action != "start":
            return
        runs = len(self.proxy.sent("start"))
        try:
            await until(lambda: self.link.accepted >= runs and self.link.settled(),
                        "the run's data connection", timeout=5)
        except AssertionError:
            self.unconnected_starts.append(runs)

    async def demo(self, module: str, *argv: str, settings: dict | None = None) -> Demo:
        demo = await Demo.launch(module, list(argv), FAST if settings is None else settings)
        self.demos.append(demo)
        return demo

    async def cmd(self, action: str, params: dict | None = None) -> dict:
        """One command on the test's own connection."""
        message: dict = {"action": action}
        if params is not None:
            message["params"] = params
        async with self._lock:
            return await cmd(self._cr, self._cw, message)

    async def status(self) -> dict:
        return await self.cmd("status")

    async def wait_status(self, predicate: Callable[[dict], bool], timeout: float = 10) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate(status := await self.status()):
            if loop.time() > deadline:
                raise AssertionError(f"status never matched: {status}")
            await asyncio.sleep(0.05)
        return status

    async def power_only(self, params: dict | None = None) -> str:
        """A power-only session of the test's, once its hold has opened its unit; its id."""
        reply = await self.cmd("power_only", params or {})
        assert reply["status"] == "ok", reply
        await self.wait_status(lambda s: (s.get("hold") or {}).get("device") == "FAKE0001")
        return reply["session_id"]

    async def consumer(self) -> asyncio.StreamReader:
        """A data consumer of the test's, registered with the service."""
        before = self.service._broker.consumer_count
        reader, writer = await asyncio.open_connection(*self.service.data_addr)
        self._consumers.append(writer)  # a writer collected closes its connection
        await wait_consumers(self.service, before + 1)
        return reader

    def hold_log(self) -> list:
        """The hold stand-in's log: its commands by name, its aborts and its end."""
        return [entry.get("cmd", entry) for entry in hold_log(self.tmp_path)]


def assert_ampere_meter_only(proxy: ControlProxy) -> None:
    """Every ``start`` and ``power_only`` the demo sent asked for ampere_meter; none source_meter.

    The demo must have sent at least one of them: otherwise nothing was checked.
    """
    asked = [e for e in proxy.sent() if e.action in ("start", "power_only")]
    assert asked, f"no start or power_only was sent: {proxy.sent()}"
    for exchange in asked:
        assert exchange.command.get("params", {}).get("mode") == "ampere_meter", exchange
    assert "source_meter" not in json.dumps([e.command for e in proxy.sent()])


def argv_shown(line: str, prefix: str, suffix: str) -> list:
    """The argv list a demo's line shows between ``prefix`` and ``suffix``."""
    assert line.startswith(prefix) and line.endswith(suffix), line
    return ast.literal_eval(line[len(prefix):len(line) - len(suffix)])

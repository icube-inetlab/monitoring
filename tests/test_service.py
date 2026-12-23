"""Integration tests for the monitoring service: sessions, fan-out, control.

The stop policy has its own module (``test_service_stop.py``) and the ingest
line tracking its own (``test_broker.py``). The stand-in ``monitor.py`` scripts
and the async helpers live in ``service_support.py``.
"""

import asyncio
import itertools
import json
import logging
import os
import re
import resource
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from drivers import registry
from drivers.base import DriverCapabilities
from service import client_example, protocol, server, stopping
from service.hold import HoldChannel
from service.protocol import HoldSettings
from service.server import MonitoringService
from service_support import (
    BACKLOGGED_MONITOR_FAKE_UNIT,
    BURST_MONITOR,
    CLOSED_HOLD,
    DEAF_MONITOR,
    DISPATCHING_MONITOR,
    FAILING_HOLD,
    FAKE_HOLD,
    FAKE_MONITOR,
    FAKE_MONITOR_WITH_KIND,
    GATED_DRAINING_MONITOR,
    GATED_HOLD,
    GUARDED_MONITOR,
    HANDOFF_MONITOR,
    LAGGING_MONITOR,
    LATE_HOLD,
    LINGERING_MONITOR_TEMPLATE,
    NEVER_READY_HOLD,
    READER_GONE_TEMPLATE,
    REAL_MONITOR_FAKE_UNIT,
    REFUSING_HOLD,
    SIGNAL_LOGGING_MONITOR,
    SLOW_OFF_HOLD,
    SPLIT_MONITOR_TEMPLATE,
    STARTING_MONITOR,
    STRAY_MONITOR,
    UNCONNECTED_WORKER_MONITOR,
    assert_pid_gone,
    cmd,
    group_alive,
    guarded_service,
    hold_log,
    make_service,
    proc_alive,
    read_pid,
    stop_then,
    wait_consumers,
)


def test_start_fanout_guard_and_stop(tmp_path):
    async def scenario():
        service = make_service(tmp_path, FAKE_MONITOR)
        await service.start_servers()
        try:
            # Two consumers connect to the data endpoint before the run starts.
            r1, w1 = await asyncio.open_connection(*service.data_addr)
            r2, w2 = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 2)

            cr, cw = await asyncio.open_connection(*service.control_addr)

            started = await cmd(cr, cw, {"action": "start", "params": {"samples": 1000}})
            assert started["status"] == "ok"
            assert started["argv"][:2] == ["-m", "ampere_meter"]
            assert started["argv"][-2] == "--output-addr"

            # Both consumers receive the same streamed lines (broker fan-out).
            # Every line, in order -- not just the first: a broker that forwards
            # the head of the stream and then drops or reorders the rest would
            # satisfy a first-line-only check while losing measurements.
            expected = [f"1718450000.{i:06d} ; 7.8000\n".encode() for i in range(5)]
            for reader in (r1, r2):
                lines = [await asyncio.wait_for(reader.readline(), timeout=5)
                         for _ in range(5)]
                assert lines == expected

            # A second start is rejected while one acquisition is running.
            again = await cmd(cr, cw, {"action": "start", "params": {}})
            assert again["code"] == "already_running"

            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "running"

            stopped = await cmd(cr, cw, {"action": "stop"})
            assert stopped["status"] == "ok"
            assert service._proc.returncode is not None  # graceful stop worked

            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "idle"

            for w in (w1, w2, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(("value", "addr"), [
    ("[::1]:9000", ("::1", 9000)),
    ("[fe80::1%eth0]:9000", ("fe80::1%eth0", 9000)),
    ("127.0.0.1:9000", ("127.0.0.1", 9000)),
    (":9000", ("0.0.0.0", 9000)),
    ("9000", ("0.0.0.0", 9000)),
    ("host:", ("host", 9001)),
    ("::1:9000", ("::1", 9000)),  # unbracketed: the last group is the port
])
def test_parse_addr(value, addr):
    assert server.parse_addr(value, "0.0.0.0", 9001) == addr


@pytest.mark.parametrize("host", ["::1", "fe80::1%eth0"])
def test_a_bracketed_ipv6_literal_alone_takes_the_default_port(host):
    """The default port given (7000: neither endpoint's own), never the last group."""
    assert server.parse_addr(f"[{host}]", "0.0.0.0", 7000) == (host, 7000)
    assert client_example.parse_addr(f"[{host}]", 7000) == (host, 7000)


@pytest.mark.parametrize(("suffix", "port"), [(":9000", 9000), ("", 9001)],
                         ids=["with-port", "alone"])
@pytest.mark.parametrize("host", ["[node]", "[127.0.0.1]", "[]"])
@pytest.mark.parametrize("parse", [
    lambda value: server.parse_addr(value, "0.0.0.0", 9001),
    lambda value: client_example.parse_addr(value, 9001),
], ids=["service", "client"])
def test_a_bracketed_host_that_is_no_ipv6_literal_is_not_altered(parse, host, suffix, port):
    """Refused, or passed on as written: never another host than the one given."""
    try:
        addr = parse(host + suffix)
    except ValueError:
        return
    assert addr == (host, port)


def test_a_session_started_as_a_stop_returns_keeps_its_process_pid(tmp_path, monkeypatch):
    """The stop removes no process.pid: it may be the next session's by then.

    A run is over, and the next one can start, up to a poll before the reply of
    the stop that ended it. That poll is made long enough here for the next run
    to be up, and to be stopped gracefully in its turn, through its process.pid.
    Its monitor.py refuses to start on a stale one, as a killed run leaves.
    """
    monkeypatch.setattr("service.stopping.STOP_POLL_INTERVAL_S", 3.0)
    pid_file = tmp_path / "process.pid"
    pid_file.write_text("4242\nacquisition\n")

    async def scenario():
        service = make_service(tmp_path, GUARDED_MONITOR)
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            (c1r, c1w), (c2r, c2w) = [
                await asyncio.open_connection(*service.control_addr) for _ in range(2)]
            assert (await cmd(c1r, c1w, {"action": "start", "params": {}}))["status"] == "ok"
            await read_rows(reader, 5, quiet=0.05)
            first = asyncio.create_task(cmd(c1r, c1w, {"action": "stop"}))
            await wait_status(c2r, c2w, lambda s: s["state"] == "idle")

            assert (await cmd(c2r, c2w, {"action": "start", "params": {}}))["status"] == "ok"
            await read_rows(reader, 5, quiet=0.05)
            recorded = f"{service._proc.pid}\nacquisition\n"
            assert pid_file.read_text() == recorded
            assert await first == {"status": "ok", "stop": "graceful", "rows": 5}
            assert pid_file.exists(), "the first run's stop removed the second's process.pid"
            assert pid_file.read_text() == recorded

            monkeypatch.setattr("service.stopping.STOP_POLL_INTERVAL_S", 0.05)
            assert await cmd(c2r, c2w, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                                "rows": 5}
            await wait_until(lambda: not pid_file.exists(), "process.pid to be removed")
            for w in (writer, c1w, c2w):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_control_validation_responses(tmp_path):
    async def go():
        service = MonitoringService(
            ("127.0.0.1", 0), ("127.0.0.1", 0), monitor_cmd=["/bin/true"], cwd=tmp_path,
        )
        assert (await service._dispatch(b"not json\n"))["code"] == "bad_json"
        assert (await service._dispatch(b'{"action":"nope"}\n'))["code"] == "unknown_action"
        assert (await service._dispatch(b'{"action":"stop"}\n'))["code"] == "not_running"
        # Nothing to power off: harmless, nothing spawned or signalled (ADR 0020).
        assert await service._dispatch(b'{"action":"power_off"}\n') == {"status": "ok",
                                                                        "stop": "already_off"}
        assert service._proc is None
        assert (await service._dispatch(b'{"action":"ping"}\n'))["status"] == "ok"
        assert (await service._dispatch(b'42\n'))["code"] == "bad_request"

    asyncio.run(go())


def test_status_reports_the_delivery_lag(tmp_path):
    """A run whose payload trails the node clock is visible in ``status``."""
    async def scenario():
        service = make_service(tmp_path, LAGGING_MONITOR, "lagging_monitor.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)

            assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
            await asyncio.wait_for(reader.readline(), timeout=5)

            deadline = asyncio.get_event_loop().time() + 5
            while (status := await cmd(cr, cw, {"action": "status"}))["data_lag_s"] is None:
                if asyncio.get_event_loop().time() > deadline:
                    raise AssertionError("status never reported a delivery lag")
                await asyncio.sleep(0.05)

            # The stand-in stamps its lines 4 s in the past; allow for scheduling.
            assert abs(status["data_lag_s"] - 4.0) < 1.0
            # The stream is live, so the figure is fresh.
            assert status["data_age_s"] < 2.0

            assert (await cmd(cr, cw, {"action": "stop"}))["status"] == "ok"
            # Lag fields are per-session and do not leak into the idle state.
            idle = await cmd(cr, cw, {"action": "status"})
            assert idle["state"] == "idle"
            assert idle["data_lag_s"] is None

            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


async def wait_status(cr, cw, predicate, timeout: float = 5) -> dict:
    """Poll ``status`` until ``predicate`` holds for it; return it."""
    deadline = asyncio.get_event_loop().time() + timeout
    while not predicate(status := await cmd(cr, cw, {"action": "status"})):
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError(f"status never matched: {status}")
        await asyncio.sleep(0.05)
    return status


def test_power_only_reports_powering_and_stops_cleanly(tmp_path):
    """The DUT-powering session is visibly busy but not streaming.

    A consumer polling `status` must be able to tell it from a running
    acquisition, or it reads the silence on the data socket as a fault.
    """
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)

            started = await cmd(cr, cw, {"action": "power_only", "params": {"voltage": 3300}})
            assert started["status"] == "ok"
            assert started["session_id"]
            # A hold: acquisitions can run inside it (ADR 0014).
            assert started["argv"] == ["--hold", "-m", "ampere_meter", "-v", "3300"]

            pid = await read_pid(tmp_path / "process.pid")

            # Once the hold has opened its unit, status names it.
            status = await wait_status(cr, cw, lambda s: s["hold"]["device"] == "FAKE0001")
            assert status["state"] == "powering"
            assert status["session_id"] == started["session_id"]
            assert status["started_at"] is not None
            assert status["hold"] == {"session_id": started["session_id"],
                                      "started_at": status["started_at"], "device": "FAKE0001",
                                      "mode": "ampere_meter", "voltage": 3300}
            # Nothing is being measured, so there is no lag to report; a consumer
            # must not read these as a stalled stream.
            assert status["data_lag_s"] is None and status["data_age_s"] is None

            stopped = await cmd(cr, cw, {"action": "power_off"})
            assert stopped == {"status": "ok", "stop": "powered_off"}
            # Over by the reply: its process has exited, its process.pid is gone.
            assert not proc_alive(pid)
            assert not (tmp_path / "process.pid").exists()
            # Through monitor.py's graceful path: SIGALRM to the PID on the first
            # line of its process.pid, which has its kind next (ADR 0020).
            assert (tmp_path / "ended_by.txt").read_text() == "SIGALRM"

            idle = await cmd(cr, cw, {"action": "status"})
            assert (idle["state"], idle["session_id"], idle["hold"]) == ("idle", None, None)
            assert idle["last_run"] is None
            # Powered off already: a second power_off acts on nothing.
            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "already_off"}
            again = await cmd(cr, cw, {"action": "status"})
            assert (again["state"], again["hold"], again["last_run"]) == ("idle", None, None)
            assert service._proc.pid == pid  # nothing spawned since
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_acquisitions_start_and_stop_inside_a_hold(tmp_path):
    """The DUT stays powered while acquisitions start and stop at will (ADR 0014).

    One hold process throughout; `stop` ends each run, `power_off` the session (ADR 0020).
    """
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)

            held = await cmd(cr, cw, {"action": "power_only", "params": {"voltage": 3300}})
            pid = await read_pid(tmp_path / "process.pid")

            started = await cmd(cr, cw, {"action": "start", "params": {"samples": 1000}})
            assert started["status"] == "ok"
            assert started["session_id"] != held["session_id"]
            assert started["argv"] == ["-s", "1000", "--output-addr", f"127.0.0.1:{service.ingest_port}"]
            await asyncio.wait_for(reader.readline(), timeout=5)

            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"]) == ("running", started["session_id"])
            assert status["hold"]["session_id"] == held["session_id"]
            # A second start, like a second power_only, waits for this one to end.
            again = await cmd(cr, cw, {"action": "start", "params": {}})
            assert again == {"status": "error", "code": "already_running",
                             "message": "an acquisition is already running"}
            assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["code"] == "already_running"

            stopped = await cmd(cr, cw, {"action": "stop"})
            assert stopped["stop"] == "graceful" and stopped["rows"] >= 1
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"]) == ("powering", held["session_id"])
            assert (status["data_lag_s"], status["data_age_s"]) == (None, None)

            # Another rate, the held settings repeated as a client's panel sends them.
            again = await cmd(cr, cw, {"action": "start", "params": {
                "samples": 10000, "voltage": 3300, "mode": "ampere_meter", "device": "FAKE0001"}})
            assert again["argv"][:2] == ["-s", "10000"]
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "running"
            assert (await cmd(cr, cw, {"action": "stop"}))["stop"] == "graceful"

            # The same hold process all along; only the power_off ends it.
            assert (tmp_path / "process.pid").read_text() == f"{pid}\nhold\n"
            assert (await cmd(cr, cw, {"action": "power_off"}))["stop"] == "powered_off"
            await assert_pid_gone(pid)
            assert [entry.get("cmd", entry) for entry in hold_log(tmp_path)] == [
                "start", "stop", "start", "stop", {"hold": "ended"}]
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "idle"
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


async def read_rows(reader, rows: int, quiet: float = 0.3) -> list[bytes]:
    """Read ``rows`` lines, then check that no further line follows within ``quiet`` s."""
    lines = [await asyncio.wait_for(reader.readline(), timeout=5) for _ in range(rows)]
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(reader.readline(), timeout=quiet)
    return lines


async def count_rows_until_quiet(reader, quiet: float = 0.3, timeout: float = 10) -> int:
    """Count the complete lines that arrive until none has for ``quiet`` s."""
    deadline = asyncio.get_event_loop().time() + timeout
    count = 0
    while True:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=quiet)
        except asyncio.TimeoutError:
            return count
        if not line:
            raise AssertionError("the data endpoint closed")
        count += 1
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError(f"rows still arriving after {timeout} s")


class RecordingConsumer:
    """A consumer registered with the service's broker directly, in place of a socket.

    What it holds at any instant is what the service has handed to its
    consumers, with no kernel buffer or network in between.
    """

    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data += data

    def close(self) -> None:
        pass


@pytest.mark.parametrize("source", [FAKE_MONITOR, FAKE_MONITOR_WITH_KIND],
                         ids=["bare-pid", "pid-and-kind"])
def test_the_stop_reply_and_status_count_the_runs_rows(tmp_path, source):
    """A consumer reads up to the run's row count to know it has every row (ADR 0018).

    The stop reaches the run by monitor.py's graceful SIGALRM whether its
    process.pid holds a bare PID (an older monitor.py) or the PID then its kind
    (ADR 0020): a PID it could not read would end the run ``terminated``.
    """
    async def scenario():
        service = make_service(tmp_path, source)
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            assert (await cmd(cr, cw, {"action": "status"}))["last_run"] is None

            started = await cmd(cr, cw, {"action": "start", "params": {}})
            await asyncio.wait_for(reader.readline(), timeout=5)
            # Until it ends, the last run is the one before: none here.
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["last_run"]) == ("running", None)

            assert await cmd(cr, cw, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                              "rows": 5}
            assert len(await read_rows(reader, 4)) == 4
            status = await cmd(cr, cw, {"action": "status"})
            assert status["last_run"] == {"session_id": started["session_id"], "rows": 5}
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_run_inside_a_hold_counts_its_rows(tmp_path):
    """Each run inside a hold has its own count; the hold's power_off has none (ADR 0018).

    Each ends on a line cut short: no row, and no part of the next run's first one.
    """
    row = re.compile(rb"\d{10}\.\d{6} ; 7\.8000\n")

    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            await cmd(cr, cw, {"action": "power_only", "params": {}})

            last_run = None
            for _ in range(2):
                started = await cmd(cr, cw, {"action": "start", "params": {}})
                rows = [await asyncio.wait_for(reader.readline(), timeout=5)]
                # While this run runs, the last run is still the one before it.
                running = await cmd(cr, cw, {"action": "status"})
                assert (running["state"], running["last_run"]) == ("running", last_run)
                stopped = await cmd(cr, cw, {"action": "stop"})
                assert stopped["stop"] == "graceful"
                rows += await read_rows(reader, stopped["rows"] - 1)
                assert len(rows) == stopped["rows"]
                assert [line for line in rows if not row.fullmatch(line)] == []
                status = await cmd(cr, cw, {"action": "status"})
                assert status["state"] == "powering"
                assert status["last_run"] == {"session_id": started["session_id"],
                                              "rows": stopped["rows"]}
                last_run = status["last_run"]

            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "powered_off"}
            # The last run stays reported once the node is idle.
            assert (await cmd(cr, cw, {"action": "status"}))["last_run"] == status["last_run"]
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


async def wait_until(predicate, what: str, timeout: float = 5) -> None:
    """Poll ``predicate`` until it holds; fail naming ``what`` otherwise."""
    deadline = asyncio.get_event_loop().time() + timeout
    while not predicate():
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


@pytest.mark.parametrize("ending, status, outcome", [
    ("by_itself", 0, None), ("stop", 0, "graceful"), ("stop", 1, "terminated"),
], ids=["by_itself", "stop", "stop-failed"])
def test_a_run_stays_running_until_its_stream_ends(tmp_path, ending, status, outcome):
    """The run's process ends before its rows are read: the run waits for them (ADR 0018).

    Until its stream ends the run is still the node's: ``running`` with its id,
    a ``start`` refused so two runs' streams never mix on the broker, and a
    ``stop`` that ends it rather than answering ``not_running``. That ``stop``
    is ``graceful`` only if the process, already gone, had exited with status 0.
    """
    source = HANDOFF_MONITOR.replace("os._exit(0)", f"os._exit({status})")

    async def scenario():
        service = make_service(tmp_path, source, "handoff_monitor.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"

            await wait_until(lambda: service._proc.returncode is not None, "the run's process to exit")
            assert not (tmp_path / "closed.txt").exists()  # its stream is still open
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"]) == ("running", started["session_id"])
            assert (await cmd(cr, cw, {"action": "start", "params": {}}))["code"] == "already_running"

            release = (tmp_path / "release-stream").touch
            if ending == "stop":
                stopped = await stop_then(service, cr, cw, release)
                assert stopped == {"status": "ok", "stop": outcome, "rows": 50}
                status = await cmd(cr, cw, {"action": "status"})
                assert status["state"] == "idle"
            else:
                release()
                status = await wait_status(cr, cw, lambda s: s["state"] != "running")
            # Over only once its stream has ended: every row is on its way to the consumer.
            assert (tmp_path / "closed.txt").exists()
            assert status["last_run"] == {"session_id": started["session_id"], "rows": 50}
            expected = [f"1718450000.{i:06d} ; 7.8000\n".encode() for i in range(50)]
            assert [await asyncio.wait_for(reader.readline(), timeout=5)
                    for _ in range(50)] == expected
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


# The same, each run's ``ended`` naming why it failed.
LATE_FAILED_HOLD = LATE_HOLD.replace(
    'emit("ended", aborted=False, error=None)',
    'emit("ended", aborted=False, error="the acquisition\'s reader failed (exit code 1)")')
assert LATE_FAILED_HOLD != LATE_HOLD

late_holds = pytest.mark.parametrize(
    "source, outcome", [(LATE_HOLD, "graceful"), (LATE_FAILED_HOLD, "terminated")],
    ids=["complete", "failed"])


@late_holds
def test_a_stop_inside_a_hold_waits_for_the_runs_stream(tmp_path, source, outcome):
    """The hold reports the run's end before its stream ends; the reply waits (ADR 0018).

    The run it reports failed while the stop waited is ``terminated``, not ``graceful``.
    """
    async def scenario():
        service = make_service(tmp_path, source, "late_hold.py")
        await service.start_servers()
        consumer = RecordingConsumer()
        service._broker.add_consumer(consumer)
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"
            assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"

            stopped = await stop_then(service, cr, cw, (tmp_path / "release-stream").touch,
                                      when=lambda: service._hold.acquisition is None)
            assert stopped == {"status": "ok", "stop": outcome, "rows": consumer.data.count(b"\n")}
            assert (tmp_path / "closed.txt").exists()
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "powering"
            assert (await cmd(cr, cw, {"action": "power_off"}))["stop"] == "powered_off"
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("status, outcome", [(0, "graceful"), (3, "terminated")],
                         ids=["complete", "failed"])
def test_a_run_that_ends_as_its_stop_comes_replies_how_it_ended(tmp_path, monkeypatch, status,
                                                                outcome):
    """The process, running when the stop was accepted, exits by itself before the stop
    signals it: the reply says how the run ended, never that there was nothing to stop."""
    source = READER_GONE_TEMPLATE.replace("@MODE@", "drain") + f"sys.exit({status})\n"
    stop_session = stopping.stop_session
    found_running = []

    async def exits_first(proc, *args):
        found_running.append(proc.returncode is None)
        (tmp_path / "release-stop").touch()
        await proc.wait()
        return await stop_session(proc, *args)

    async def scenario():
        service = make_service(tmp_path, source)
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
            await asyncio.wait_for(reader.readline(), timeout=5)

            monkeypatch.setattr(stopping, "stop_session", exits_first)
            stopped = await cmd(cr, cw, {"action": "stop"})
            assert found_running == [True]
            assert stopped == {"status": "ok", "stop": outcome,
                               "rows": int((tmp_path / "sent.txt").read_text())}
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@late_holds
def test_a_stop_during_a_runs_stream_tail_ends_the_run_not_the_hold(tmp_path, source, outcome):
    """A timed run inside a hold has ended, its stream not yet: ``stop`` is the run's (ADR 0018).

    ``status`` still says ``running``, so a client's ``stop`` meant for the run
    must not power the DUT off, even if the run failed: another can start.
    """
    async def scenario():
        service = make_service(tmp_path, source, "late_hold.py")
        await service.start_servers()
        consumer = RecordingConsumer()
        service._broker.add_consumer(consumer)
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            held = await cmd(cr, cw, {"action": "power_only", "params": {}})
            assert (await cmd(cr, cw, {"action": "start", "params": {"time": 1}}))["status"] == "ok"

            # The hold has reported the end of the run; its stream is still open.
            await wait_until(lambda: service._hold.acquisition is None, "the hold's ended event")
            assert not (tmp_path / "closed.txt").exists()
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "running"

            stopped = await stop_then(service, cr, cw, (tmp_path / "release-stream").touch)
            rows = consumer.data.count(b"\n")
            assert stopped == {"status": "ok", "stop": outcome, "rows": rows}
            assert (tmp_path / "closed.txt").exists()
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"]) == ("powering", held["session_id"])

            assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
            await wait_until(lambda: consumer.data.count(b"\n") > rows, "the next run's rows")
            assert (await cmd(cr, cw, {"action": "stop"}))["status"] == "ok"
            assert (await cmd(cr, cw, {"action": "power_off"}))["stop"] == "powered_off"
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["by_itself", "stop"])
def test_rows_are_complete_lines_however_the_stream_is_cut(tmp_path, ending):
    """Lines cut across the run's writes count once; its last line, cut short, is no row (ADR 0018)."""
    source = SPLIT_MONITOR_TEMPLATE.replace("@MODE@", "self" if ending == "by_itself" else "stop")

    async def scenario():
        service = make_service(tmp_path, source, "split_monitor.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            expected = [f"1718450000.{i:06d} ; 7.8000\n".encode() for i in range(40)]
            assert [await asyncio.wait_for(reader.readline(), timeout=5)
                    for _ in range(40)] == expected

            if ending == "stop":
                assert await cmd(cr, cw, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                                  "rows": 40}
                status = await cmd(cr, cw, {"action": "status"})
            else:
                status = await wait_status(cr, cw, lambda s: s["state"] != "running")
            assert status["state"] == "idle"
            assert status["last_run"] == {"session_id": started["session_id"], "rows": 40}
            # No 41st complete line ever comes: the one cut short never ends.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(reader.readline(), timeout=0.3)

            # Nor does it run into the next run's first row, on the same connection.
            following = tmp_path / "following_monitor.py"
            following.write_text(FAKE_MONITOR)
            service.monitor_cmd = [sys.executable, str(following)]
            assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
            assert await read_rows(reader, 5) == expected[:5]
            assert await cmd(cr, cw, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                              "rows": 5}
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_last_run_is_kept_until_the_next_run_ends(tmp_path):
    """Each run counts from zero; ``last_run`` stays the previous run's meanwhile (ADR 0018).

    Kept while the next run runs, and through a power-only session with no
    acquisition, whose ``power_off`` counts no rows.
    """
    timed = tmp_path / "fake_monitor.py"
    timed.write_text(FAKE_MONITOR)
    hold = tmp_path / "fake_hold.py"
    hold.write_text(FAKE_HOLD)

    async def scenario():
        service = make_service(tmp_path, BURST_MONITOR, "burst_monitor.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)

            # Run 1: 2000 rows, then it ends by itself.
            first = await cmd(cr, cw, {"action": "start", "params": {}})
            assert first["status"] == "ok"
            assert len(await read_rows(reader, 2000)) == 2000
            status = await wait_status(cr, cw, lambda s: s["state"] != "running")
            run1 = {"session_id": first["session_id"], "rows": 2000}
            assert (status["state"], status["last_run"]) == ("idle", run1)

            # Run 2: five rows, until stopped. While it runs, the last run is run 1.
            service.monitor_cmd = [sys.executable, str(timed)]
            second = await cmd(cr, cw, {"action": "start", "params": {}})
            assert second["status"] == "ok"
            await asyncio.wait_for(reader.readline(), timeout=5)
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"], status["last_run"]) == (
                "running", second["session_id"], run1)
            # Its own five rows, none of run 1's.
            assert await cmd(cr, cw, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                              "rows": 5}
            assert len(await read_rows(reader, 4)) == 4
            run2 = {"session_id": second["session_id"], "rows": 5}
            assert (await cmd(cr, cw, {"action": "status"}))["last_run"] == run2

            # A power-only session with no acquisition: neither it nor its end is a run.
            service.monitor_cmd = [sys.executable, str(hold)]
            assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"
            status = await wait_status(cr, cw, lambda s: s["hold"] is not None
                                       and s["hold"]["device"] == "FAKE0001")
            assert (status["state"], status["last_run"]) == ("powering", run2)
            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "powered_off"}
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["last_run"]) == ("idle", run2)
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("source", [FAKE_MONITOR, FAKE_HOLD], ids=["standalone", "hold"])
def test_a_command_refused_during_a_run_leaves_its_count_whole(tmp_path, source):
    """A ``start`` or ``power_only`` refused mid-run is no new run: its count goes on (ADR 0018).

    The run's ``rows`` stays every line it handed out, those before the refused
    commands included.
    """
    in_hold = source is FAKE_HOLD

    async def scenario():
        service = make_service(tmp_path, source, "fake_hold.py" if in_hold else "fake_monitor.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            if in_hold:
                assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            for _ in range(5):
                await asyncio.wait_for(reader.readline(), timeout=5)

            for refused in ({"action": "start", "params": {}},
                            {"action": "power_only", "params": {}}):
                assert (await cmd(cr, cw, refused))["code"] == "already_running"

            stopped = await cmd(cr, cw, {"action": "stop"})
            received = 5 + await count_rows_until_quiet(reader)
            assert stopped == {"status": "ok", "stop": "graceful", "rows": received}
            if not in_hold:
                assert received == 5  # FAKE_MONITOR's five rows
            status = await cmd(cr, cw, {"action": "status"})
            assert status["last_run"] == {"session_id": started["session_id"], "rows": received}
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_stop_once_the_run_has_ended_ends_nothing(tmp_path):
    """Nothing is running: ``not_running``, no ``rows``, and ``last_run`` untouched (ADR 0018)."""
    async def scenario():
        service = make_service(tmp_path, BURST_MONITOR, "burst_monitor.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            assert len(await read_rows(reader, 2000)) == 2000
            await wait_status(cr, cw, lambda s: s["state"] != "running")

            stopped = await cmd(cr, cw, {"action": "stop"})
            assert (stopped["status"], stopped["code"]) == ("error", "not_running")
            assert "rows" not in stopped and "stop" not in stopped
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["last_run"]) == (
                "idle", {"session_id": started["session_id"], "rows": 2000})
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["by_itself", "stop"])
@pytest.mark.parametrize("source", [HANDOFF_MONITOR, LATE_HOLD], ids=["standalone", "hold"])
def test_a_run_no_longer_running_has_handed_every_row_to_every_consumer(tmp_path, source, ending):
    """``idle`` or ``powering`` promises every row of the run has been handed out (ADR 0018).

    Both stand-ins end the run before its stream: the standalone run's process
    exits before its child writes the rows, the hold reports the run's end
    before its last row. When the run is seen over, the service has handed a
    consumer exactly ``rows`` lines; each consumer connected before ``start``
    then reads exactly as many, the same bytes, and nothing more.
    """
    in_hold = source is LATE_HOLD

    async def scenario():
        service = make_service(tmp_path, source, "tail_monitor.py")
        await service.start_servers()
        try:
            recorder = RecordingConsumer()
            service._broker.add_consumer(recorder)
            consumers = [await asyncio.open_connection(*service.data_addr) for _ in range(2)]
            await wait_consumers(service, 3)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            if in_hold:
                assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"
            # What the stream still owes once the run has ended: the standalone
            # child's rows, the hold's last one.
            release = (tmp_path / "release-stream").touch

            def run_ended():
                return (service._hold.acquisition is None if in_hold
                        else service._proc.returncode is not None)

            params = {"time": 1} if in_hold and ending == "by_itself" else {}
            started = await cmd(cr, cw, {"action": "start", "params": params})
            assert started["status"] == "ok"

            if ending == "stop":
                if in_hold:
                    await wait_until(lambda: b"\n" in recorder.data, "the run's first row")
                else:
                    await wait_until(run_ended, "the run's process to exit")
                stopped = await stop_then(service, cr, cw, release, when=run_ended)
                handed = recorder.data.count(b"\n")
                assert stopped["stop"] == "graceful"
                rows = stopped["rows"]
                status = await cmd(cr, cw, {"action": "status"})
            else:
                await wait_until(run_ended, "the run's end")
                assert (await cmd(cr, cw, {"action": "status"}))["state"] == "running"
                release()
                status = await wait_status(cr, cw, lambda s: s["state"] != "running")
                handed = recorder.data.count(b"\n")
                rows = status["last_run"]["rows"]
            assert (tmp_path / "closed.txt").exists()  # the run's stream had ended
            assert status["state"] == ("powering" if in_hold else "idle")
            assert status["last_run"] == {"session_id": started["session_id"], "rows": rows}
            assert handed == rows
            # The standalone stand-in writes 50 rows; the hold at least one, then its late one.
            if in_hold:
                assert rows >= 2
            else:
                assert rows == 50
            for reader, _ in consumers:
                # Time for a row handed out after the run's end to show.
                lines = await read_rows(reader, rows, quiet=1.0)
                assert b"".join(lines) == bytes(recorder.data)
            for _, w in consumers:
                w.close()
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_run_ended_by_its_holds_death_is_counted(tmp_path):
    """The run ends with its power-only session; ``last_run`` counts what it delivered (ADR 0018)."""
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"
            pid = await read_pid(tmp_path / "process.pid")
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            for _ in range(3):
                await asyncio.wait_for(reader.readline(), timeout=5)

            os.kill(pid, signal.SIGKILL)
            idle = await wait_status(cr, cw, lambda s: s["state"] == "idle")
            received = 3 + await count_rows_until_quiet(reader)
            assert idle["last_run"] == {"session_id": started["session_id"], "rows": received}
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["by_itself", "stop"])
def test_a_stream_left_open_ends_its_run_cut_short_and_counted(tmp_path, monkeypatch, ending):
    """Its process has ended, its stream delivers nothing more: the run ends without it (ADR 0018).

    Cut short, so the ``stop`` that ends it says ``terminated``; the rows the
    stream did deliver are counted, in the reply and in ``last_run``. The
    no-progress budget is shortened only once the run was seen going on, and its
    stop is under way: they need not fit in it.
    """
    def shorten():
        monkeypatch.setattr("service.stopping.GRACEFUL_STOP_TIMEOUT_S", 1.0)

    async def scenario():
        service = make_service(tmp_path, STRAY_MONITOR, "stray_monitor.py")
        await service.start_servers()
        child = None
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            child = await read_pid(tmp_path / "child.pid")
            for _ in range(7):
                await asyncio.wait_for(reader.readline(), timeout=5)
            await wait_until(lambda: service._proc.returncode is not None, "the run's process to exit")
            # The stream is still open: the run goes on, for now, and has not ended.
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["last_run"]) == ("running", None)

            if ending == "stop":
                assert await stop_then(service, cr, cw, shorten) == {
                    "status": "ok", "stop": "terminated", "rows": 7}
                status = await cmd(cr, cw, {"action": "status"})
            else:
                shorten()
                status = await wait_status(cr, cw, lambda s: s["state"] != "running")
            assert status["state"] == "idle"
            assert status["last_run"] == {"session_id": started["session_id"], "rows": 7}
            # Closed, not merely given up on: a row its holder writes now reaches
            # no consumer, so it can never mix into the next run's stream.
            (tmp_path / "write-late").touch()
            await wait_until(lambda: (tmp_path / "late.txt").exists(), "the stray row to be sent")
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(reader.readline(), timeout=0.3)
            assert (await cmd(cr, cw, {"action": "status"}))["last_run"] == {
                "session_id": started["session_id"], "rows": 7}
            for w in (writer, cw):
                w.close()
        finally:
            if child is not None:
                try:
                    os.kill(child, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await service.aclose()

    asyncio.run(scenario())


def test_the_service_holds_through_the_real_monitor_py(tmp_path):
    """End to end but for the unit: the service, monitor.py --hold, its workers, the stream.

    ``stop`` ends a run, never the unit's power: refused while powering, it
    ends each run with the DUT powered, and, sent once a timed run has ended
    by itself, it finds nothing to end. Only ``power_off`` powers the unit off
    and closes it, before the hold's process exits (ADR 0020).
    """
    def unit_log() -> list[str]:
        return (tmp_path / "unit.log").read_text().split()

    async def scenario():
        service = make_service(tmp_path, REAL_MONITOR_FAKE_UNIT, "monitor_fake_unit.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            held = await cmd(cr, cw, {"action": "power_only", "params": {"voltage": 3300}})
            assert (await wait_status(cr, cw, lambda s: s["hold"]["device"] == "FAKE0002"))[
                "state"] == "powering"
            # The hold's process.pid: its PID, then its kind.
            assert (tmp_path / "process.pid").read_text() == f"{service._proc.pid}\nhold\n"

            refused = await cmd(cr, cw, {"action": "stop"})
            assert (refused["status"], refused["code"]) == ("error", "not_running")
            assert "power_off" in refused["message"]
            assert unit_log() == ["power_on"]
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["hold"]["session_id"]) == ("powering",
                                                                       held["session_id"])

            for samples in (1000, 100):
                started = await cmd(cr, cw, {"action": "start",
                                             "params": {"samples": samples, "pps_ptp": False}})
                assert started["status"] == "ok"
                # Real rows, past the collector's warm-up.
                line = await asyncio.wait_for(reader.readline(), timeout=10)
                assert line.endswith(b" ; 1.0000\n")
                assert (await cmd(cr, cw, {"action": "status"}))["state"] == "running"
                assert (await cmd(cr, cw, {"action": "stop"}))["stop"] == "graceful"
                assert (await cmd(cr, cw, {"action": "status"}))["state"] == "powering"
                assert "power_off" not in unit_log()

            # A timed run ends by itself; a stop sent afterwards ends nothing.
            timed = await cmd(cr, cw, {"action": "start", "params": {
                "samples": 1000, "pps_ptp": False, "time": 1}})
            assert timed["status"] == "ok"
            over = await wait_status(cr, cw, lambda s: s["state"] != "running", timeout=15)
            assert (over["state"], over["last_run"]["session_id"]) == ("powering",
                                                                       timed["session_id"])
            stale = await cmd(cr, cw, {"action": "stop"})
            assert (stale["status"], stale["code"]) == ("error", "not_running")
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["hold"]["session_id"], status["last_run"]) == (
                "powering", held["session_id"], over["last_run"])
            assert unit_log() == ["power_on", "start", "stop", "start", "stop", "start", "stop"]

            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "powered_off"}
            # By the reply, the hold has powered the unit off, closed it and exited.
            assert service._proc.returncode is not None
            assert unit_log() == ["power_on", "start", "stop", "start", "stop", "start", "stop",
                                  "power_off", "close"]
            assert not (tmp_path / "process.pid").exists()
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(("params", "message"), [
    ({"voltage": 5000}, "'voltage' is held by the power-only session: 3300"),
    ({"mode": "source_meter"}, "'mode' is held by the power-only session: ampere_meter"),
    ({"device": "E6F6FC62"}, "'device' is held by the power-only session: FAKE0001"),
    ({"driver": "picoscope"}, "'driver' is held by the power-only session: ppk2"),
], ids=["voltage", "mode", "device", "driver"])
def test_a_start_inside_a_hold_keeps_its_settings(tmp_path, params, message):
    """Changing them would reconfigure the PPK2 under a powered DUT; refused, the hold goes on."""
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            await cmd(cr, cw, {"action": "power_only", "params": {"voltage": 3300}})
            refused = await cmd(cr, cw, {"action": "start", "params": params})
            assert refused == {"status": "error", "code": "invalid_params", "message": message}
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "powering"
            assert hold_log(tmp_path) == []  # nothing reached the hold
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_timed_acquisition_inside_a_hold_returns_it_to_powering(tmp_path):
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            await cmd(cr, cw, {"action": "power_only", "params": {}})
            assert (await cmd(cr, cw, {"action": "start", "params": {"time": 1}}))["status"] == "ok"
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "running"
            await wait_status(cr, cw, lambda s: s["state"] == "powering")
            assert (await cmd(cr, cw, {"action": "power_off"}))["stop"] == "powered_off"
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_source_meter_hold_still_excludes_acquisitions(tmp_path):
    """Acquisitions inside a source-meter hold are not decided (ADR 0014).

    Also covers the guard-file trap the CLI recipe has: `start` unlinks a stale
    process.pid before spawning, which would orphan a power-only process beyond
    the reach of a later stop. It cannot happen once both go through here.
    """
    acquisition = tmp_path / "fake_monitor.py"
    acquisition.write_text(FAKE_MONITOR)

    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)

            assert (await cmd(cr, cw, {"action": "power_only",
                                       "params": {"mode": "source_meter"}}))["status"] == "ok"
            pid = await read_pid(tmp_path / "process.pid")

            refused = await cmd(cr, cw, {"action": "start", "params": {}})
            assert refused == {"status": "error", "code": "already_running", "message":
                               "a DUT is being powered (power-only mode) in source_meter; "
                               "acquisitions inside it need ampere_meter"}
            assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["code"] == "already_running"

            # The refused start left the power-only session untouched: still
            # powering, still reachable by power_off.
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "powering"
            assert (tmp_path / "process.pid").read_text() == f"{pid}\nhold\n"
            assert (await cmd(cr, cw, {"action": "power_off"}))["stop"] == "powered_off"

            # And no power-only while an acquisition of its own holds the device.
            service.monitor_cmd = [sys.executable, str(acquisition)]
            assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
            refused = await cmd(cr, cw, {"action": "power_only", "params": {}})
            assert refused["code"] == "already_running"
            assert "acquisition" in refused["message"]
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_start_waiting_for_the_hold_holds_up_no_other_command(tmp_path, monkeypatch):
    """The wait for the hold's ready is outside the control lock, and bounded."""
    monkeypatch.setattr(server, "HOLD_READY_TIMEOUT_S", 2.0)

    async def scenario():
        service = make_service(tmp_path, NEVER_READY_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            other_r, other_w = await asyncio.open_connection(*service.control_addr)
            assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"

            start = asyncio.create_task(cmd(cr, cw, {"action": "start", "params": {}}))
            await asyncio.sleep(0.2)
            loop = asyncio.get_running_loop()
            asked = loop.time()
            refused = await cmd(other_r, other_w, {"action": "power_only", "params": {}})
            assert refused["code"] == "already_running"
            assert loop.time() - asked < 1.0, "power_only waited for the start's lock"

            assert await start == {"status": "error", "code": "already_running",
                                   "message": "a DUT is being powered (power-only mode); "
                                              "the unit is not open yet"}
            assert hold_log(tmp_path) == []
            assert (await cmd(cr, cw, {"action": "power_off"}))["stop"] == "powered_off"
            for w in (cw, other_w):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(("source", "logged"), [
    (REFUSING_HOLD, "hold refused a command: refused by the stand-in"),
    (FAILING_HOLD, "ended: error[device_lost]: the unit went away"),
], ids=["refused", "failed"])
def test_a_start_the_hold_refuses_or_fails_returns_it_to_powering(tmp_path, caplog, source, logged):
    """The start is answered once sent; its end, and why, is in the service's log (ADR 0014)."""
    async def scenario():
        service = make_service(tmp_path, source, "fake_hold.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            held = await cmd(cr, cw, {"action": "power_only", "params": {}})
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            status = await wait_status(cr, cw, lambda s: s["state"] == "powering")
            assert status["session_id"] == held["session_id"]
            # The run the start reply named is over, with no row: a consumer
            # waiting for its end by the rule of ADR 0018 is told so.
            assert status["last_run"] == {"session_id": started["session_id"], "rows": 0}
            assert any(logged in record.getMessage() for record in caplog.records)
            # The hold itself is untouched: power_off ends it.
            assert (await cmd(cr, cw, {"action": "power_off"}))["stop"] == "powered_off"
            cw.close()
        finally:
            await service.aclose()

    with caplog.at_level(logging.INFO, logger="service"):
        asyncio.run(scenario())


def test_a_start_that_cannot_reach_the_hold_is_refused(tmp_path):
    """The hold's input is closed: the send fails, and the hold still powers the DUT."""
    async def scenario():
        service = make_service(tmp_path, CLOSED_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            held = await cmd(cr, cw, {"action": "power_only", "params": {}})
            refused = await cmd(cr, cw, {"action": "start", "params": {}})
            assert refused == {"status": "error", "code": "already_running",
                               "message": "a DUT is being powered (power-only mode)"}
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"]) == ("powering", held["session_id"])
            assert (await cmd(cr, cw, {"action": "power_off"}))["stop"] == "powered_off"
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_shutdown_ends_the_acquisition_then_the_hold(tmp_path):
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        cr, cw = await asyncio.open_connection(*service.control_addr)
        await cmd(cr, cw, {"action": "power_only", "params": {}})
        pid = await read_pid(tmp_path / "process.pid")
        assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
        cw.close()
        await service.aclose()
        await assert_pid_gone(pid)
        assert [entry.get("cmd", entry) for entry in hold_log(tmp_path)] == [
            "start", "stop", {"hold": "ended"}]

    asyncio.run(scenario())


def test_shutdown_while_powering_powers_the_dut_off(tmp_path):
    """The service going away ends the power-only session as ``power_off`` does (unchanged by ADR 0020)."""
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        cr, cw = await asyncio.open_connection(*service.control_addr)
        await power_only_ready(cr, cw)
        pid = await read_pid(tmp_path / "process.pid")
        cw.close()
        await service.aclose()
        await assert_pid_gone(pid)
        assert (tmp_path / "ended_by.txt").read_text() == "SIGALRM"
        assert hold_commands(tmp_path) == [{"hold": "ended"}]
        assert not (tmp_path / "process.pid").exists()

    asyncio.run(scenario())


def test_a_hold_that_dies_leaves_the_node_idle(tmp_path):
    """Its acquisition ends with it; the PPK2 cuts DUT power when its port closes (ADR 0014)."""
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            await cmd(cr, cw, {"action": "power_only", "params": {}})
            pid = await read_pid(tmp_path / "process.pid")
            assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
            os.kill(pid, signal.SIGKILL)
            idle = await wait_status(cr, cw, lambda s: s["state"] == "idle")
            assert (idle["session_id"], idle["hold"]) == (None, None)
            assert not proc_alive(pid)
            # Both sessions ended with it: neither command finds anything to end.
            assert (await cmd(cr, cw, {"action": "stop"}))["code"] == "not_running"
            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "already_off"}
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_picoscope_acquisition_reaches_monitor_py_with_its_options(tmp_path):
    """``driver`` and the PicoScope's parameters arrive as monitor.py options (ADR 0013, S13)."""
    # The nominal acquisition, recording the argv it was started with.
    recording = "import json, sys\nopen('argv.json', 'w').write(json.dumps(sys.argv[1:]))\n"

    async def scenario():
        service = make_service(tmp_path, recording + FAKE_MONITOR)
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)

            started = await cmd(cr, cw, {"action": "start", "params": {
                "driver": "picoscope", "device": "13033/0024", "samples": 1000,
                "pps_ptp": False, "pico_shunt_ohm": 0.025, "pico_gain": 12}})
            assert started["status"] == "ok"
            assert started["argv"] == [
                "--driver", "picoscope", "--device", "13033/0024",
                "-m", "ampere_meter", "-s", "1000", "--no-pps-ptp",
                "--pico-range-mv", "1000", "--pico-shunt-ohm", "0.025", "--pico-gain", "12",
                "--output-addr", f"127.0.0.1:{service.ingest_port}",
            ]
            # The stream is the same whatever the driver.
            assert await asyncio.wait_for(reader.readline(), timeout=5) == b"1718450000.000000 ; 7.8000\n"
            assert json.loads((tmp_path / "argv.json").read_text()) == started["argv"]
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "running"
            assert (await cmd(cr, cw, {"action": "stop"}))["stop"] == "graceful"

            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(("action", "params", "message"), [
    ("power_only", {"driver": "picoscope"},
     "power_only needs a driver that switches DUT power; picoscope does not"),
    ("start", {"driver": "picoscope", "voltage": 3300, "pico_shunt_ohm": 0.025, "pico_gain": 12},
     "'voltage' does not apply to driver picoscope: it does not supply the DUT"),
    ("start", {"driver": "picoscope"},
     "'pico_shunt_ohm' and 'pico_gain' are required with driver picoscope: "
     "the sensor's transfer function has no default"),
    ("start", {"pico_range_mv": 1000}, "'pico_range_mv' applies to driver picoscope only"),
    ("start", {"driver": "ppk3"}, "'driver' must be one of ['ppk2', 'picoscope', 'adecwatts', 'mcp39f']"),
    # ADR 0024 A1: an MCP39F run's samples (its -s) is 1..50.
    ("start", {"driver": "mcp39f", "samples": 51}, "'samples' must be an integer between 1 and 50"),
    ("start", {"driver": "mcp39f", "samples": 0}, "'samples' must be an integer between 1 and 50"),
], ids=["power-only-picoscope", "picoscope-voltage", "picoscope-no-transfer", "ppk2-pico-range",
        "unknown-driver", "mcp39f-samples-51", "mcp39f-samples-0"])
def test_a_request_the_driver_cannot_honour_spawns_nothing(tmp_path, action, params, message):
    """Refused with ``invalid_params`` before monitor.py starts, so the node stays idle."""
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD if action == "power_only" else FAKE_MONITOR)
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            refused = await cmd(cr, cw, {"action": action, "params": params})
            assert refused == {"status": "error", "code": "invalid_params", "message": message}
            assert service._proc is None
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "idle"
            assert not (tmp_path / "process.pid").exists()
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


# ----- stop and power_off, decided when the service processes them (ADR 0020) -------
#
# `stop` ends only an acquisition, `power_off` only a power-only session with no
# acquisition inside it; each is decided against the service's state when it
# processes the command, not against what the client last saw in `status`.


def hold_commands(tmp_path) -> list:
    """The commands the hold stand-in read, by name, then its aborts and its end."""
    return [entry.get("cmd", entry) for entry in hold_log(tmp_path)]


async def power_only_ready(cr, cw) -> dict:
    """A power-only session whose hold stand-in has opened its unit; the ``power_only`` reply."""
    held = await cmd(cr, cw, {"action": "power_only", "params": {}})
    assert held["status"] == "ok", held
    await wait_status(cr, cw, lambda s: (s["hold"] or {}).get("device") == "FAKE0001")
    return held


class LineCounter:
    """A data consumer that counts the lines it receives, in the background."""

    def __init__(self, reader) -> None:
        self.lines = 0
        self._task = asyncio.create_task(self._count(reader))

    async def _count(self, reader) -> None:
        while await reader.readline():
            self.lines += 1

    async def until_quiet(self, quiet: float = 0.5, timeout: float = 10) -> int:
        """The lines received once none has come for ``quiet`` s."""
        deadline = asyncio.get_event_loop().time() + timeout
        seen = self.lines
        while True:
            await asyncio.sleep(quiet)
            if self.lines == seen:
                return seen
            seen = self.lines
            if asyncio.get_event_loop().time() > deadline:
                raise AssertionError(f"rows still arriving after {timeout} s")

    def close(self) -> None:
        self._task.cancel()


def test_a_stop_while_powering_ends_nothing(tmp_path):
    """No acquisition to end: ``not_running``, naming ``power_off``, however often it is sent.

    The session, its process and the DUT power stay as they were, and nothing
    reaches the hold: the next command it reads is the next ``start``.
    """
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            held = await power_only_ready(cr, cw)
            pid = await read_pid(tmp_path / "process.pid")

            for _ in range(2):
                refused = await cmd(cr, cw, {"action": "stop"})
                assert set(refused) == {"status", "code", "message"}
                assert (refused["status"], refused["code"]) == ("error", "not_running")
                assert "power_off" in refused["message"]
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"], status["hold"]["session_id"]) == (
                "powering", held["session_id"], held["session_id"])
            assert status["last_run"] is None
            assert proc_alive(pid)
            assert (tmp_path / "process.pid").read_text() == f"{pid}\nhold\n"
            assert not (tmp_path / "ended_by.txt").exists()  # never signalled

            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            await asyncio.wait_for(reader.readline(), timeout=5)
            assert hold_commands(tmp_path) == ["start"]
            assert (await cmd(cr, cw, {"action": "stop"}))["stop"] == "graceful"
            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "powered_off"}
            assert hold_commands(tmp_path) == ["start", "stop", {"hold": "ended"}]
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_stop_once_a_run_inside_the_session_has_ended_keeps_the_dut_powered(tmp_path):
    """The race ADR 0020 closes: a timed run ends by itself, and a ``stop`` sent for it
    afterwards is ``not_running``; the session goes on powering the DUT, ``last_run``
    as the run left it, and no ``stop`` reaches the hold."""
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            counter = LineCounter(reader)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            held = await power_only_ready(cr, cw)
            pid = await read_pid(tmp_path / "process.pid")
            started = await cmd(cr, cw, {"action": "start", "params": {"time": 1}})
            assert started["status"] == "ok"
            over = await wait_status(cr, cw, lambda s: s["state"] != "running", timeout=10)
            run = {"session_id": started["session_id"], "rows": await counter.until_quiet()}
            assert run["rows"] > 1
            assert (over["state"], over["last_run"]) == ("powering", run)

            stale = await cmd(cr, cw, {"action": "stop"})
            assert set(stale) == {"status", "code", "message"}
            assert (stale["status"], stale["code"]) == ("error", "not_running")
            assert "power_off" in stale["message"]
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"], status["hold"]["session_id"],
                    status["last_run"]) == ("powering", held["session_id"], held["session_id"], run)
            assert proc_alive(pid)
            assert not (tmp_path / "ended_by.txt").exists()

            # The next command the hold reads is the next start: no stop came before it.
            assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
            await wait_until(lambda: len(hold_log(tmp_path)) == 2, "the second start")
            assert hold_commands(tmp_path) == ["start", "start"]
            assert (await cmd(cr, cw, {"action": "stop"}))["stop"] == "graceful"
            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "powered_off"}
            counter.close()
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_power_off_during_a_run_inside_the_session_is_refused(tmp_path):
    """``already_running``, and nothing changes: the run goes on to its own end and
    full count, the session powering throughout; only then does ``power_off`` end it."""
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            held = await power_only_ready(cr, cw)
            pid = await read_pid(tmp_path / "process.pid")
            started = await cmd(cr, cw, {"action": "start", "params": {"time": 1}})
            assert started["status"] == "ok"
            await asyncio.wait_for(reader.readline(), timeout=5)
            counter = LineCounter(reader)

            refused = await cmd(cr, cw, {"action": "power_off"})
            assert (refused["status"], refused["code"]) == ("error", "already_running")
            assert "stop" not in refused
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"], status["hold"]["session_id"]) == (
                "running", started["session_id"], held["session_id"])
            assert proc_alive(pid)

            # The run ends at its time, not before: its rows go on arriving.
            over = await wait_status(cr, cw, lambda s: s["state"] != "running", timeout=10)
            rows = 1 + await counter.until_quiet()
            assert rows > 2
            assert (over["state"], over["session_id"]) == ("powering", held["session_id"])
            assert over["last_run"] == {"session_id": started["session_id"], "rows": rows}
            assert hold_commands(tmp_path) == ["start"]  # no stop was sent for it
            assert proc_alive(pid)
            assert not (tmp_path / "ended_by.txt").exists()

            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "powered_off"}
            assert hold_commands(tmp_path) == ["start", {"hold": "ended"}]
            counter.close()
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_power_off_during_a_standalone_run_is_refused(tmp_path):
    """``already_running``: the run goes on, its count whole; once it has ended,
    ``power_off`` acts on nothing (``already_off``) and leaves ``last_run`` alone."""
    async def scenario():
        service = make_service(tmp_path, SIGNAL_LOGGING_MONITOR)
        signals = tmp_path / "signals.txt"
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            for _ in range(5):
                await asyncio.wait_for(reader.readline(), timeout=5)

            refused = await cmd(cr, cw, {"action": "power_off"})
            assert (refused["status"], refused["code"]) == ("error", "already_running")
            assert service._proc.returncode is None
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"]) == ("running", started["session_id"])
            # Not signalled either: the test's own signal, sent after the refusal, is
            # the first the run takes, and only the stop ends it.
            os.kill(service._proc.pid, signal.SIGWINCH)
            await wait_until(lambda: signals.exists() and "SIGWINCH\n" in signals.read_text(),
                             "the run to take the test's signal")
            assert signals.read_text() == "SIGWINCH\n"

            assert await cmd(cr, cw, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                              "rows": 5}
            assert signals.read_text() == "SIGWINCH\nSIGALRM\n"
            run = {"session_id": started["session_id"], "rows": 5}
            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "already_off"}
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["hold"], status["last_run"]) == ("idle", None, run)
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_power_off_during_a_runs_stream_tail_is_refused(tmp_path):
    """The hold has reported the run's end, its stream has not ended: still a run
    (ADR 0018), so ``power_off`` is ``already_running`` and the run ends whole."""
    async def scenario():
        service = make_service(tmp_path, LATE_HOLD, "late_hold.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            held = await cmd(cr, cw, {"action": "power_only", "params": {}})
            started = await cmd(cr, cw, {"action": "start", "params": {"time": 1}})
            assert started["status"] == "ok"

            await wait_until(lambda: service._hold.acquisition is None, "the hold's ended event")
            assert not (tmp_path / "closed.txt").exists()
            refused = await cmd(cr, cw, {"action": "power_off"})
            assert (refused["status"], refused["code"]) == ("error", "already_running")

            (tmp_path / "release-stream").touch()
            status = await wait_status(cr, cw, lambda s: s["state"] != "running")
            assert (tmp_path / "closed.txt").exists()
            assert (status["state"], status["session_id"]) == ("powering", held["session_id"])
            assert status["last_run"]["session_id"] == started["session_id"]
            assert not (tmp_path / "ended_by.txt").exists()
            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "powered_off"}
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_power_off_during_a_standalone_runs_stream_tail_is_refused(tmp_path):
    """The run's process has exited, its stream has not ended: still ``running``
    (ADR 0018), so ``power_off`` is ``already_running``, not ``already_off``, and the
    run ends whole; only then is there nothing to power off."""
    async def scenario():
        service = make_service(tmp_path, HANDOFF_MONITOR, "handoff_monitor.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"

            await wait_until(lambda: service._proc.returncode is not None, "the run's process to exit")
            assert not (tmp_path / "closed.txt").exists()  # its stream is still open
            refused = await cmd(cr, cw, {"action": "power_off"})
            assert (refused["status"], refused["code"]) == ("error", "already_running")
            assert "stop" not in refused

            (tmp_path / "release-stream").touch()
            status = await wait_status(cr, cw, lambda s: s["state"] != "running")
            assert (tmp_path / "closed.txt").exists()
            run = {"session_id": started["session_id"], "rows": 50}
            assert (status["state"], status["hold"], status["last_run"]) == ("idle", None, run)
            expected = [f"1718450000.{i:06d} ; 7.8000\n".encode() for i in range(50)]
            assert [await asyncio.wait_for(reader.readline(), timeout=5)
                    for _ in range(50)] == expected
            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "already_off"}
            assert (await cmd(cr, cw, {"action": "status"}))["last_run"] == run
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_stop_repeated_during_the_first_gets_its_reply_and_the_run_one_stop(tmp_path):
    """A second ``stop`` of the run, from another client, joins the first: the same
    reply, and the hold receives one ``stop``. A ``power_off`` meanwhile is refused;
    a ``stop`` once the run is over is ``not_running`` and changes nothing.

    The stand-in's run goes on streaming after its stop until the test lets it end.
    """
    async def scenario():
        service = make_service(tmp_path, GATED_HOLD, "gated_hold.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            (c1r, c1w), (c2r, c2w), (c3r, c3w) = [
                await asyncio.open_connection(*service.control_addr) for _ in range(3)]
            held = await power_only_ready(c1r, c1w)
            started = await cmd(c1r, c1w, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            await asyncio.wait_for(reader.readline(), timeout=5)
            counter = LineCounter(reader)

            stops = taken_up(service, "_stop")
            first = asyncio.create_task(cmd(c1r, c1w, {"action": "stop"}))
            await wait_until(lambda: "stop" in hold_commands(tmp_path), "the stop to reach the hold")
            second = asyncio.create_task(cmd(c2r, c2w, {"action": "stop"}))
            # Taken up during the first stop's drain, which the stand-in keeps going.
            await wait_until(lambda: len(stops) == 2, "the service to take the second stop up")
            await asyncio.sleep(0.5)
            assert not first.done() and not second.done()
            refused = await cmd(c3r, c3w, {"action": "power_off"})
            assert (refused["status"], refused["code"]) == ("error", "already_running")
            assert not first.done()

            (tmp_path / "release-stop").touch()
            replies = await asyncio.gather(first, second)
            rows = 1 + await counter.until_quiet()
            assert replies == [{"status": "ok", "stop": "graceful", "rows": rows}] * 2
            assert hold_commands(tmp_path) == ["start", "stop"]
            run = {"session_id": started["session_id"], "rows": rows}
            status = await cmd(c1r, c1w, {"action": "status"})
            assert (status["state"], status["session_id"], status["last_run"]) == (
                "powering", held["session_id"], run)

            again = await cmd(c2r, c2w, {"action": "stop"})
            assert (again["status"], again["code"]) == ("error", "not_running")
            assert (await cmd(c1r, c1w, {"action": "status"}))["last_run"] == run
            assert await cmd(c3r, c3w, {"action": "power_off"}) == {"status": "ok",
                                                                    "stop": "powered_off"}
            assert hold_commands(tmp_path) == ["start", "stop", {"hold": "ended"}]
            counter.close()
            for w in (writer, c1w, c2w, c3w):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_stop_repeated_during_a_standalone_runs_drain_gets_the_same_reply(tmp_path):
    """The second ``stop`` joins the first: it waits for the first's drain and gets its
    reply, every row counted, and the run is stopped once, one SIGALRM (ADR 0020).

    The stand-in drains, streaming on, until the test lets it end.
    """
    async def scenario():
        service = make_service(tmp_path, GATED_DRAINING_MONITOR, "draining_monitor.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            (c1r, c1w), (c2r, c2w) = [
                await asyncio.open_connection(*service.control_addr) for _ in range(2)]
            started = await cmd(c1r, c1w, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            await asyncio.wait_for(reader.readline(), timeout=5)
            counter = LineCounter(reader)

            stops = taken_up(service, "_stop")
            first = asyncio.create_task(cmd(c1r, c1w, {"action": "stop"}))
            await wait_until(lambda: (tmp_path / "alarms.txt").exists(), "the stop's SIGALRM")
            assert not first.done()
            second = asyncio.create_task(cmd(c2r, c2w, {"action": "stop"}))
            await wait_until(lambda: len(stops) == 2, "the service to take the second stop up")
            await asyncio.sleep(0.5)
            assert not first.done() and not second.done()  # both wait for the drain
            assert (tmp_path / "alarms.txt").read_text() == "SIGALRM\n"

            (tmp_path / "release-stop").touch()
            replies = await asyncio.gather(first, second)
            sent = int((tmp_path / "sent.txt").read_text())
            assert replies == [{"status": "ok", "stop": "graceful", "rows": sent}] * 2
            assert 1 + await counter.until_quiet() == sent
            assert (tmp_path / "alarms.txt").read_text() == "SIGALRM\n"  # stopped once
            status = await cmd(c1r, c1w, {"action": "status"})
            assert (status["state"], status["last_run"]) == (
                "idle", {"session_id": started["session_id"], "rows": sent})
            counter.close()
            for w in (writer, c1w, c2w):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


# A session whose monitor.py ALONE is killed from outside (kill -9 on its PID, the
# OOM killer), through the real monitor.py and its real forked workers. They
# survive it, with the device, the run's stream and a hold's stdout in hand: the
# service has to end them, or it never learns that the session has ended.


@pytest.fixture
def no_core_dump():
    """A soft limit of 1 byte for the processes a test crashes: no core file, no crash handler."""
    soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
    resource.setrlimit(resource.RLIMIT_CORE, (0 if hard == 0 else 1, hard))
    yield
    resource.setrlimit(resource.RLIMIT_CORE, (soft, hard))


async def hold_ready(cr, cw) -> None:
    """Wait for the real hold to report its unit."""
    await wait_status(cr, cw, lambda s: (s["hold"] or {}).get("device") == "FAKE0002", timeout=10)


async def streaming_session(service, cr, cw, lines: LineCounter, kind: str) -> dict:
    """An acquisition of the real monitor.py, inside a ``hold`` or ``standalone``, once it streams.

    Returns the ``start`` reply, with the session's monitor.py as ``pid``.
    """
    if kind == "hold":
        assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"
        await hold_ready(cr, cw)
    before = lines.lines
    started = await cmd(cr, cw, {"action": "start", "params": {"samples": 100, "pps_ptp": False}})
    assert started["status"] == "ok", started
    await wait_until(lambda: lines.lines > before, "the run's first rows", timeout=15)
    pid = service._proc.pid
    # monitor.py leads the session's group; its collector and its reader are in it.
    alive = group_alive(pid)
    assert pid in alive and len(alive) == 3
    return {**started, "pid": pid}


async def assert_ended_with_its_workers(tmp_path, cr, cw, lines: LineCounter, run: dict,
                                        rows: int | None = None) -> None:
    """The service has ended the killed ``run`` for good: no process, idle, its rows counted."""
    await wait_until(lambda: group_alive(run["pid"]) == [], "the session's workers to be gone")
    idle = await wait_status(cr, cw, lambda s: s["state"] == "idle")
    assert (idle["session_id"], idle["hold"]) == (None, None)
    received = await lines.until_quiet()
    assert received > 0
    assert idle["last_run"] == {"session_id": run["session_id"], "rows": received}
    if rows is not None:
        assert rows == received
    await wait_until(lambda: not (tmp_path / "process.pid").exists(), "process.pid to be removed")
    # Nothing is left for a command to end, and asking changes nothing.
    assert (await cmd(cr, cw, {"action": "stop"}))["code"] == "not_running"
    assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok", "stop": "already_off"}
    assert await cmd(cr, cw, {"action": "status"}) == idle


def run_with_service(tmp_path, source, scenario) -> None:
    """Run ``scenario(service, lines, control)``: a line counter, and a maker of control clients.

    Bounded, and every process of the sessions is killed at the end.
    """
    async def bounded():
        async with guarded_service(tmp_path, source) as service:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            lines = LineCounter(reader)
            clients = [writer]

            async def control():
                cr, cw = await asyncio.open_connection(*service.control_addr)
                clients.append(cw)
                return cr, cw

            await scenario(service, lines, control)
            lines.close()
            for w in clients:
                w.close()

    asyncio.run(asyncio.wait_for(bounded(), timeout=90))


@pytest.mark.parametrize("kind, sig", [
    ("hold", signal.SIGKILL), ("hold", signal.SIGSEGV), ("hold", signal.SIGABRT),
    ("standalone", signal.SIGKILL),
], ids=["hold-SIGKILL", "hold-SIGSEGV", "hold-SIGABRT", "standalone-SIGKILL"])
def test_a_session_killed_from_outside_ends_with_its_workers(tmp_path, no_core_dump, kind, sig):
    """monitor.py alone dies: its workers follow, and the node is idle within seconds."""
    async def scenario(service, lines, control):
        cr, cw = await control()
        run = await streaming_session(service, cr, cw, lines, kind)
        os.kill(run["pid"], sig)
        await assert_ended_with_its_workers(tmp_path, cr, cw, lines, run)
        assert service._proc.returncode == -sig

    run_with_service(tmp_path, REAL_MONITOR_FAKE_UNIT, scenario)


killed_sessions = pytest.mark.parametrize("kind", ["hold", "standalone"])


@killed_sessions
def test_a_stop_right_after_the_kill_from_outside_is_answered(tmp_path, kind):
    """Sent before the service can have noticed the kill: ``terminated``, with the run's rows."""
    async def scenario(service, lines, control):
        cr, cw = await control()
        run = await streaming_session(service, cr, cw, lines, kind)
        os.kill(run["pid"], signal.SIGKILL)
        stopped = await cmd(cr, cw, {"action": "stop"})
        assert stopped == {"status": "ok", "stop": "terminated", "rows": stopped.get("rows")}
        await assert_ended_with_its_workers(tmp_path, cr, cw, lines, run, stopped["rows"])

    run_with_service(tmp_path, REAL_MONITOR_FAKE_UNIT, scenario)


@killed_sessions
def test_a_stop_pending_when_the_kill_from_outside_comes_is_answered(tmp_path, kind):
    """The kill cuts the drain of a ``stop``: ``terminated``, to a ``stop`` repeated after it too.

    The collector is slowed down first, so that rows are still queued when the
    reader has ended, and the drain would go on for seconds.
    """
    async def scenario(service, lines, control):
        cr, cw = await control()
        other = await control()
        run = await streaming_session(service, cr, cw, lines, kind)
        (tmp_path / "slow-decode").touch()
        # Some 0.1 s and nine more chunks queued for each of these rows.
        slowed = lines.lines
        await wait_until(lambda: lines.lines >= slowed + 8, "a backlog to build up", timeout=15)

        pending = asyncio.create_task(cmd(cr, cw, {"action": "stop"}))
        await wait_until(lambda: len(group_alive(run["pid"])) == 2, "the reader to stop")
        assert not pending.done()
        os.kill(run["pid"], signal.SIGKILL)
        repeated = await cmd(*other, {"action": "stop"})
        stopped = await pending
        assert stopped == {"status": "ok", "stop": "terminated", "rows": stopped.get("rows")}
        assert repeated == stopped
        await assert_ended_with_its_workers(tmp_path, cr, cw, lines, run, stopped["rows"])

    run_with_service(tmp_path, BACKLOGGED_MONITOR_FAKE_UNIT, scenario)


@killed_sessions
def test_sessions_run_normally_after_a_kill_from_outside(tmp_path, caplog, kind):
    """A hold and its run, then a standalone run, each to its clean end.

    The first is asked for from the kill on, until the service takes it: the
    earliest a client can have it. The killed session's end, once logged, has
    left the new one's process.pid alone.
    """
    caplog.set_level(logging.INFO, logger="service")
    pid_file = tmp_path / "process.pid"

    async def scenario(service, lines, control):
        cr, cw = await control()
        killed = await streaming_session(service, cr, cw, lines, kind)
        killed_session = service._session_id
        os.kill(killed["pid"], signal.SIGKILL)

        deadline = asyncio.get_event_loop().time() + 5
        while (held := await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] != "ok":
            assert held["code"] == "already_running"
            assert asyncio.get_event_loop().time() < deadline, "the node never came free"
            await asyncio.sleep(0.02)
        await hold_ready(cr, cw)
        assert service._proc.pid != killed["pid"]
        recorded = f"{service._proc.pid}\nhold\n"
        assert pid_file.read_text() == recorded
        await wait_until(lambda: f"session {killed_session} exited with code -9" in caplog.text,
                         "the killed session's end to be logged")
        assert pid_file.read_text() == recorded
        assert group_alive(killed["pid"]) == []

        async def run_and_stop(state_after: str) -> None:
            before = await lines.until_quiet()
            started = await cmd(cr, cw, {"action": "start",
                                         "params": {"samples": 100, "pps_ptp": False}})
            assert started["status"] == "ok", started
            await wait_until(lambda: lines.lines > before, "the run's first rows", timeout=15)
            assert pid_file.exists()
            stopped = await cmd(cr, cw, {"action": "stop"})
            assert stopped == {"status": "ok", "stop": "graceful", "rows": stopped.get("rows")}
            assert await lines.until_quiet() - before == stopped["rows"]
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["last_run"]) == (state_after, {
                "session_id": started["session_id"], "rows": stopped["rows"]})

        await run_and_stop("powering")
        assert pid_file.read_text() == recorded
        assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                              "stop": "powered_off"}
        await run_and_stop("idle")
        await wait_until(lambda: not pid_file.exists(), "process.pid to be removed")

    run_with_service(tmp_path, REAL_MONITOR_FAKE_UNIT, scenario)


def test_a_hold_killed_from_outside_while_powering_leaves_the_node_idle(tmp_path):
    """No acquisition inside it, so no worker to end and no run to report."""
    async def scenario(service, lines, control):
        cr, cw = await control()
        assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"
        await hold_ready(cr, cw)
        pid = service._proc.pid
        os.kill(pid, signal.SIGKILL)
        idle = await wait_status(cr, cw, lambda s: s["state"] == "idle")
        assert (idle["session_id"], idle["hold"], idle["last_run"]) == (None, None, None)
        assert group_alive(pid) == []
        await wait_until(lambda: not (tmp_path / "process.pid").exists(), "process.pid to be removed")
        assert (await cmd(cr, cw, {"action": "stop"}))["code"] == "not_running"
        assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                              "stop": "already_off"}

    run_with_service(tmp_path, REAL_MONITOR_FAKE_UNIT, scenario)


# LINGERING_MONITOR_TEMPLATE whose child keeps the session's stdout, as a forked worker does.
_TO_DEVNULL = "    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)\n"
assert LINGERING_MONITOR_TEMPLATE.count(_TO_DEVNULL) == 1
STDOUT_KEEPING_MONITOR = LINGERING_MONITOR_TEMPLATE.replace(_TO_DEVNULL, "").replace("@STATUS@", "0")


def test_the_kill_of_a_dead_holds_workers_spares_the_next_session(tmp_path, monkeypatch):
    """Killed while powering, a hold leaves the node free at once: before its group is killed.

    A process it left keeps its stdout, so the kill waits for the poll, made long
    enough here for the next hold to be up by then.
    """
    monkeypatch.setattr("service.stopping.STOP_POLL_INTERVAL_S", 2.0)

    async def scenario(service, lines, control):
        cr, cw = await control()

        async def hold() -> dict:
            held = await cmd(cr, cw, {"action": "power_only", "params": {}})
            assert held["status"] == "ok", held
            await wait_status(cr, cw, lambda s: s["hold"]["device"] == "FAKE0001")
            return held

        await hold()
        killed = service._proc
        left = await read_pid(tmp_path / "child.pid")
        os.kill(killed.pid, signal.SIGKILL)
        await wait_until(lambda: killed.returncode is not None, "the hold to be found dead")

        held = await hold()
        # Past the killed hold's poll, whenever it started.
        await asyncio.sleep(2.5)
        assert not proc_alive(left)
        status = await cmd(cr, cw, {"action": "status"})
        assert (status["state"], status["session_id"]) == ("powering", held["session_id"])
        (tmp_path / "release-child").touch()
        assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                              "stop": "powered_off"}

    run_with_service(tmp_path, STDOUT_KEEPING_MONITOR, scenario)


def test_a_run_killed_before_its_stream_opens_leaves_the_next_no_worker_and_no_row(tmp_path,
                                                                                   monkeypatch):
    """With no stream to wait for, the node is idle at once: its workers must be gone as soon.

    One left until the next poll, made far longer than the test here, would keep
    the device and, connecting late, mix its rows into the next run's.
    """
    monkeypatch.setattr("service.stopping.STOP_POLL_INTERVAL_S", 60.0)

    async def scenario(service, lines, control):
        consumer = RecordingConsumer()
        service._broker.add_consumer(consumer)
        cr, cw = await control()
        killed = await cmd(cr, cw, {"action": "start", "params": {}})
        assert killed["status"] == "ok", killed
        pid = await read_pid(tmp_path / "process.pid")
        worker = await read_pid(tmp_path / "worker.pid")
        assert proc_alive(worker)
        # The killed run's poll is under way; the next run's own, and its stop, are short.
        monkeypatch.setattr("service.stopping.STOP_POLL_INTERVAL_S", 0.05)
        os.kill(pid, signal.SIGKILL)
        idle = await wait_status(cr, cw, lambda s: s["state"] == "idle")
        assert idle["last_run"] == {"session_id": killed["session_id"], "rows": 0}

        (tmp_path / "connect-late").touch()
        started = await cmd(cr, cw, {"action": "start", "params": {}})
        assert started["status"] == "ok", started
        await wait_until(lambda: b"1718450000.000004 ; 7.8000\n" in consumer.data,
                         "the next run's rows")
        await lines.until_quiet()  # time for a late row to show
        assert consumer.data.decode().splitlines() == [
            f"1718450000.{i:06d} ; 7.8000" for i in range(5)]
        assert not proc_alive(worker), "the killed run's worker outlived it"
        assert await cmd(cr, cw, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                         "rows": 5}

    run_with_service(tmp_path, UNCONNECTED_WORKER_MONITOR, scenario)


def test_a_worker_deaf_to_sigterm_does_not_outlive_its_killed_session(tmp_path):
    """Stuck in a driver call, it would keep the device: only a SIGKILL ends it."""
    async def scenario(service, lines, control):
        cr, cw = await control()
        assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
        worker = await read_pid(tmp_path / "child.pid")
        pid = await read_pid(tmp_path / "process.pid")
        assert proc_alive(worker)
        os.kill(pid, signal.SIGKILL)
        await assert_pid_gone(worker)
        await wait_status(cr, cw, lambda s: s["state"] == "idle")

    run_with_service(tmp_path, DEAF_MONITOR, scenario)


def test_an_ended_holds_open_stdout_never_costs_the_next_run_its_process_pid(tmp_path, caplog):
    """A process the hold left keeps its stdout: the service logs the hold's end only later.

    By then the next run has its own process.pid. Without it, the run's stop would
    be a SIGTERM, which loses the measurements still queued.
    """
    caplog.set_level(logging.INFO, logger="service")
    pid_file = tmp_path / "process.pid"

    async def scenario(service, lines, control):
        cr, cw = await control()
        held = await cmd(cr, cw, {"action": "power_only", "params": {}})
        assert held["status"] == "ok"
        hold = await read_pid(pid_file)
        exited = f"session {held['session_id']} exited with code 0"
        os.kill(hold, signal.SIGALRM)  # it ends by itself
        await wait_status(cr, cw, lambda s: s["state"] == "idle")

        assert (await cmd(cr, cw, {"action": "start", "params": {}}))["status"] == "ok"
        await wait_until(lambda: lines.lines == 5, "the run's rows")
        recorded = f"{service._proc.pid}\nacquisition\n"
        assert pid_file.read_text() == recorded
        assert exited not in caplog.text

        (tmp_path / "release-child").touch()
        await wait_until(lambda: exited in caplog.text, "the hold's end to be logged")
        assert pid_file.exists(), "the hold's end removed the run's process.pid"
        assert pid_file.read_text() == recorded
        assert await cmd(cr, cw, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                         "rows": 5}
        await wait_until(lambda: not pid_file.exists(), "process.pid to be removed")

    run_with_service(tmp_path, STDOUT_KEEPING_MONITOR, scenario)


@pytest.mark.parametrize("status", [0, 3])
@pytest.mark.parametrize("start, end", [("start", "stop"), ("power_only", "power_off")],
                         ids=["standalone", "hold"])
def test_a_process_that_outlives_a_session_that_exited_is_left_alone(tmp_path, caplog, start, end,
                                                                     status):
    """monitor.py exited, whatever its status: nothing of its group is killed, nor waited for.

    The session's end is logged and its process.pid removed at once, while a
    process of its group is still at work; that process then finishes.
    """
    caplog.set_level(logging.INFO, logger="service")
    outcome = {"stop": "powered_off"} if start == "power_only" else {
        "stop": "terminated" if status else "graceful", "rows": 5}

    async def scenario(service, lines, control):
        cr, cw = await control()
        assert (await cmd(cr, cw, {"action": start, "params": {}}))["status"] == "ok"
        await read_pid(tmp_path / "process.pid")
        child = await read_pid(tmp_path / "child.pid")
        if start == "start":
            await wait_until(lambda: lines.lines == 5, "the run's rows")

        assert await cmd(cr, cw, {"action": end}) == {"status": "ok", **outcome}
        exited = f"session {service._session_id} exited with code {status}"
        await wait_until(lambda: exited in caplog.text and not (tmp_path / "process.pid").exists(),
                         "the session's end", timeout=1)
        assert (await cmd(cr, cw, {"action": "status"}))["state"] == "idle"
        # Time for a kill that comes late to show.
        await asyncio.sleep(1.0)
        assert proc_alive(child)
        (tmp_path / "release-child").touch()
        await assert_pid_gone(child)
        assert (tmp_path / "finished.txt").exists(), "it was killed"

    run_with_service(tmp_path, LINGERING_MONITOR_TEMPLATE.replace("@STATUS@", str(status)), scenario)


def _dispatching_service(tmp_path, hold_source: str) -> MonitoringService:
    """A service whose monitor.py runs ``hold_source`` with --hold, FAKE_MONITOR without."""
    (tmp_path / "fake_hold.py").write_text(hold_source)
    (tmp_path / "fake_monitor.py").write_text(FAKE_MONITOR)
    return make_service(tmp_path, DISPATCHING_MONITOR, "dispatching_monitor.py")


def test_a_start_during_a_power_off_runs_from_idle(tmp_path):
    """``power_off`` is carried out under the lock: a ``start`` that comes while the
    session powers off waits for it, then runs on its own, never inside that session."""
    async def scenario():
        service = _dispatching_service(tmp_path, SLOW_OFF_HOLD)
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            (c1r, c1w), (c2r, c2w) = [
                await asyncio.open_connection(*service.control_addr) for _ in range(2)]
            await power_only_ready(c1r, c1w)
            pid = await read_pid(tmp_path / "process.pid")

            off = asyncio.create_task(cmd(c1r, c1w, {"action": "power_off"}))
            await wait_until(lambda: (tmp_path / "ended_by.txt").exists(), "the session's end signal")
            assert proc_alive(pid)  # still powering off
            started = await cmd(c2r, c2w, {"action": "start", "params": {}})
            assert await off == {"status": "ok", "stop": "powered_off"}
            assert not proc_alive(pid)

            # From idle: a standalone acquisition's argv and process, no session around it.
            assert started["status"] == "ok"
            assert started["argv"][:2] == ["-m", "ampere_meter"]
            status = await cmd(c1r, c1w, {"action": "status"})
            assert (status["state"], status["session_id"], status["hold"]) == (
                "running", started["session_id"], None)
            assert hold_commands(tmp_path) == [{"hold": "ended"}]  # no start reached it
            assert await asyncio.wait_for(reader.readline(), timeout=5) == (
                b"1718450000.000000 ; 7.8000\n")
            assert await cmd(c1r, c1w, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                                "rows": 5}
            for w in (writer, c1w, c2w):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("first", ["power_off", "start"])
def test_a_power_off_and_a_start_sent_together_never_run_inside_a_session_powered_off(
        tmp_path, first):
    """Whichever the service takes first: the start inside the session and the
    ``power_off`` refused, or the session powered off and the start run from idle."""
    async def scenario():
        service = _dispatching_service(tmp_path, FAKE_HOLD)
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            (c1r, c1w), (c2r, c2w) = [
                await asyncio.open_connection(*service.control_addr) for _ in range(2)]
            held = await power_only_ready(c1r, c1w)
            pid = await read_pid(tmp_path / "process.pid")

            commands = {"power_off": (c1r, c1w, {"action": "power_off"}),
                        "start": (c2r, c2w, {"action": "start", "params": {}})}
            order = [first, *(name for name in commands if name != first)]
            tasks = {name: asyncio.create_task(cmd(*commands[name])) for name in order}
            off, started = await tasks["power_off"], await tasks["start"]
            assert started["status"] == "ok"
            status = await cmd(c1r, c1w, {"action": "status"})
            await asyncio.wait_for(reader.readline(), timeout=5)  # the run streams
            if off == {"status": "ok", "stop": "powered_off"}:
                assert not proc_alive(pid)
                assert started["argv"][:2] == ["-m", "ampere_meter"]
                assert (status["state"], status["session_id"], status["hold"]) == (
                    "running", started["session_id"], None)
                assert hold_commands(tmp_path) == [{"hold": "ended"}]
                assert (await cmd(c1r, c1w, {"action": "stop"}))["stop"] == "graceful"
            else:
                assert (off["status"], off["code"]) == ("error", "already_running")
                assert "-m" not in started["argv"]
                assert proc_alive(pid)
                assert (status["state"], status["session_id"], status["hold"]["session_id"]) == (
                    "running", started["session_id"], held["session_id"])
                assert (await cmd(c1r, c1w, {"action": "stop"}))["stop"] == "graceful"
                assert await cmd(c1r, c1w, {"action": "power_off"}) == {"status": "ok",
                                                                        "stop": "powered_off"}
            for w in (writer, c1w, c2w):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


class SpawnGate:
    """Holds the service's process spawns until :meth:`open`, as a slow fork would.

    A ``start`` or ``power_only`` then stays in the service's hands, under its
    lock, until the test lets it through; ``reached`` says it got that far.
    Create it inside the test's event loop.
    """

    def __init__(self, monkeypatch) -> None:
        self.reached = False
        self._opened = asyncio.Event()
        spawn = asyncio.create_subprocess_exec

        async def gated(*args, **kwargs):
            self.reached = True
            await self._opened.wait()
            return await spawn(*args, **kwargs)

        monkeypatch.setattr(server.asyncio, "create_subprocess_exec", gated)

    def open(self) -> None:
        self._opened.set()


def taken_up(service: MonitoringService, handler: str) -> list:
    """The commands the service has begun processing with ``handler``, recorded; it runs unchanged.

    Once one is recorded, the service has carried it out up to its first wait:
    the test's next poll runs after that.
    """
    calls = []
    original = getattr(service, handler)

    async def observed(*args):
        calls.append(args)
        return await original(*args)

    setattr(service, handler, observed)
    return calls


def test_a_stop_sent_while_a_start_is_processed_ends_the_run_it_starts(tmp_path, monkeypatch):
    """The service takes commands in turn, each decided under its lock (ADR 0020): a
    ``stop`` that comes while a standalone ``start`` is still spawning its run waits
    for it, then ends that run. Decided before the start was through, it would find
    no run, answer ``not_running`` and leave the run going.

    The run is still starting (no ``process.pid`` yet), so its stop says ``terminated``.
    """
    async def scenario():
        service = make_service(tmp_path, STARTING_MONITOR, "starting_monitor.py")
        gate = SpawnGate(monkeypatch)
        stops = taken_up(service, "_stop")
        await service.start_servers()
        try:
            (c1r, c1w), (c2r, c2w) = [
                await asyncio.open_connection(*service.control_addr) for _ in range(2)]
            start = asyncio.create_task(cmd(c1r, c1w, {"action": "start", "params": {}}))
            await wait_until(lambda: gate.reached, "the start to spawn its run")
            stop = asyncio.create_task(cmd(c2r, c2w, {"action": "stop"}))
            await wait_until(lambda: stops, "the service to take the stop up")
            assert not start.done() and not stop.done()

            gate.open()
            started = await start
            assert started["status"] == "ok"
            assert await stop == {"status": "ok", "stop": "terminated", "rows": 0}
            assert service._proc.returncode is not None  # the run's process has ended
            status = await cmd(c1r, c1w, {"action": "status"})
            assert (status["state"], status["session_id"], status["last_run"]) == (
                "idle", None, {"session_id": started["session_id"], "rows": 0})
            for w in (c1w, c2w):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_power_off_sent_while_a_power_only_is_processed_powers_that_session_off(
        tmp_path, monkeypatch):
    """A ``power_off`` that comes while a ``power_only`` is still spawning its session
    waits for it, then powers that session off (ADR 0020). Decided before the
    power_only was through, it would answer ``already_off`` and leave the DUT powered."""
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "fake_hold.py")
        gate = SpawnGate(monkeypatch)
        offs = taken_up(service, "_power_off")
        await service.start_servers()
        try:
            (c1r, c1w), (c2r, c2w) = [
                await asyncio.open_connection(*service.control_addr) for _ in range(2)]
            held = asyncio.create_task(cmd(c1r, c1w, {"action": "power_only", "params": {}}))
            await wait_until(lambda: gate.reached, "the power_only to spawn its session")
            off = asyncio.create_task(cmd(c2r, c2w, {"action": "power_off"}))
            await wait_until(lambda: offs, "the service to take the power_off up")
            assert not held.done() and not off.done()

            gate.open()
            assert (await held)["status"] == "ok"
            assert await off == {"status": "ok", "stop": "powered_off"}
            assert service._proc.returncode is not None  # the session's process has ended
            assert not (tmp_path / "process.pid").exists()
            status = await cmd(c1r, c1w, {"action": "status"})
            assert (status["state"], status["session_id"], status["hold"]) == ("idle", None, None)
            for w in (c1w, c2w):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


class FakeHoldProcess:
    """The process a :class:`HoldChannel` speaks to: its events fed by the test, its commands kept."""

    pid = 0
    returncode = None

    def __init__(self) -> None:
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.commands: list[dict] = []

    def write(self, data: bytes) -> None:
        self.commands.append(json.loads(data))

    async def drain(self) -> None:
        pass


_MARKERS = itertools.count(1)


async def hold_events(proc: FakeHoldProcess, channel: HoldChannel, *events: dict) -> None:
    """Feed the hold's ``events``; return once the channel has handled every one.

    A ``ready`` with a serial of its own follows them: handled, it says the
    events before it were, since the channel reads them in order.
    """
    marker = f"marker-{next(_MARKERS)}"
    for event in (*events, {"event": "ready", "serial": marker}):
        proc.stdout.feed_data((json.dumps(event) + "\n").encode())
    await wait_until(lambda: channel.serial == marker, "the hold's events to be handled")


SETTINGS = HoldSettings(driver="ppk2", device=None, mode="ampere_meter", voltage=3300)


def test_a_refused_start_ends_the_acquisition_it_was_to_run():
    """``rejected`` naming ``start``: that acquisition, not yet started, is over (ADR 0020)."""
    async def scenario():
        proc = FakeHoldProcess()
        channel = HoldChannel(proc, SETTINGS)
        acquisition = channel.begin("run-1")
        await hold_events(proc, channel, {"event": "rejected", "cmd": "start",
                                          "message": "the acquisition could not start: x"})
        assert acquisition.ended.is_set()
        assert (acquisition.error, acquisition.aborted, acquisition.lost) == (
            "the acquisition could not start: x", False, False)
        assert channel.acquisition is None
        proc.stdout.feed_eof()

    asyncio.run(scenario())


def test_a_refused_start_leaves_a_started_acquisition_running():
    """A second ``start`` refused while one runs: the running one goes on."""
    async def scenario():
        proc = FakeHoldProcess()
        channel = HoldChannel(proc, SETTINGS)
        acquisition = channel.begin("run-1")
        await hold_events(proc, channel, {"event": "started"},
                          {"event": "rejected", "cmd": "start",
                           "message": "an acquisition is already running"})
        assert (channel.acquisition, acquisition.started) == (acquisition, True)
        assert not acquisition.ended.is_set()
        proc.stdout.feed_eof()

    asyncio.run(scenario())


@pytest.mark.parametrize("rejected", [
    {"event": "rejected", "cmd": "stop", "message": "no acquisition is running"},
    {"event": "rejected", "cmd": "reset", "message": "unknown command 'reset'"},
    {"event": "rejected", "cmd": None, "message": "not a JSON command: Expecting value"},
    {"event": "rejected", "message": "unknown command None"},
], ids=["stale-stop", "unknown-command", "unreadable", "no-cmd"])
def test_a_refusal_of_another_command_never_ends_an_acquisition(rejected):
    """Only a refused ``start`` ends an acquisition (ADR 0020).

    The race it closes: a ``stop`` sent as a run ended by itself is refused by
    the hold, and its refusal read only after the next ``start`` was sent. That
    next acquisition, not yet started, must run on to its own end.
    """
    async def scenario():
        proc = FakeHoldProcess()
        channel = HoldChannel(proc, SETTINGS)
        first = channel.begin("run-1")
        await hold_events(proc, channel, {"event": "started"},
                          {"event": "ended", "aborted": False, "error": None})
        assert first.ended.is_set() and channel.acquisition is None

        second = channel.begin("run-2")
        await hold_events(proc, channel, rejected)
        assert channel.acquisition is second
        assert not second.ended.is_set()
        await hold_events(proc, channel, {"event": "started"})
        assert (second.started, second.ended.is_set()) == (True, False)
        await hold_events(proc, channel, {"event": "ended", "aborted": False, "error": None})
        assert second.ended.is_set()
        assert (second.error, second.aborted, second.lost) == (None, False, False)

        # A refusal with no acquisition at all changes nothing either.
        await hold_events(proc, channel, rejected)
        assert channel.acquisition is None
        proc.stdout.feed_eof()

    asyncio.run(scenario())


# ----- The Adecwatts MV2's configuration: the node's, never a client's (ADR 0021, 6) -----
#
# The service reads MONITORING_ADECWATTS_CONFIG at start-up and passes it as
# --driver-config; an adecwatts start is refused while it is unset or empty.

NODE_CONFIG = "/etc/monitoring/adecwatts.toml"
# docs/service-protocol.md, "The Adecwatts MV2": the example start.
ADECWATTS_START = {"driver": "adecwatts", "format": "rich", "channels": "m0.ch1,m1.ch1", "time": 60}
# The nominal acquisition, recording the argv it was started with.
RECORDING_MONITOR = ("import json, sys\nopen('argv.json', 'w').write(json.dumps(sys.argv[1:]))\n"
                     + FAKE_MONITOR)


def adecwatts_argv(ingest_port: int, config: str = NODE_CONFIG) -> list[str]:
    return ["--driver", "adecwatts", "-t", "60", "--format", "rich", "--driver-config", config,
            "--channels", "m0.ch1,m1.ch1", "--output-addr", f"127.0.0.1:{ingest_port}"]


def configured_service(tmp_path, config: str | None) -> MonitoringService:
    """A service on RECORDING_MONITOR whose node configuration for the MV2 is ``config``."""
    path = tmp_path / "fake_monitor.py"
    path.write_text(RECORDING_MONITOR)
    return MonitoringService(("127.0.0.1", 0), ("127.0.0.1", 0),
                             monitor_cmd=[sys.executable, str(path)], cwd=tmp_path,
                             driver_configs={"adecwatts": config})


@pytest.mark.parametrize("extra", [
    {}, {"adecwatts_config": "/tmp/client.toml"}, {"config": "/tmp/client.toml"},
    {"driver_config": "/tmp/client.toml"}, {"config_path": "/tmp/client.toml"},
], ids=["as-documented", "adecwatts_config-param", "config-param",
        "driver_config-param", "config_path-param"])
def test_an_adecwatts_start_carries_the_nodes_configuration(tmp_path, extra):
    async def scenario():
        service = configured_service(tmp_path, NODE_CONFIG)
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {**ADECWATTS_START, **extra}})
            # The client cannot change the path: a param naming one is not a thing.
            assert started["status"] == "ok", started
            assert started["argv"] == adecwatts_argv(service.ingest_port)
            await asyncio.wait_for(reader.readline(), timeout=5)
            assert json.loads((tmp_path / "argv.json").read_text()) == started["argv"]
            assert (await cmd(cr, cw, {"action": "stop"}))["stop"] == "graceful"
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_ppk2_start_on_a_configured_node_is_unchanged(tmp_path):
    async def scenario():
        service = configured_service(tmp_path, NODE_CONFIG)
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["argv"] == ["-m", "ampere_meter", "-v", "5000", "-s", "100000",
                                       "--output-addr", f"127.0.0.1:{service.ingest_port}"]
            # Stopped once its first row is out, so once its process.pid is written.
            await asyncio.wait_for(reader.readline(), timeout=5)
            assert json.loads((tmp_path / "argv.json").read_text()) == started["argv"]
            assert (await cmd(cr, cw, {"action": "stop"}))["stop"] == "graceful"
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("extra", [
    {}, {"adecwatts_config": NODE_CONFIG}, {"config": NODE_CONFIG},
    {"driver_config": NODE_CONFIG}, {"config_path": NODE_CONFIG},
], ids=["as-documented", "adecwatts_config-param", "config-param",
        "driver_config-param", "config_path-param"])
def test_an_adecwatts_start_on_an_unconfigured_node_changes_nothing(tmp_path, extra):
    """Refused ``invalid_params`` before anything spawns: idle, the last run kept."""
    async def scenario():
        service = make_service(tmp_path, RECORDING_MONITOR)  # adecwatts_config left out
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            # A run first, so that there is a last run to keep.
            first = await cmd(cr, cw, {"action": "start", "params": {}})
            await asyncio.wait_for(reader.readline(), timeout=5)
            assert (await cmd(cr, cw, {"action": "stop"}))["rows"] == 5
            before = await cmd(cr, cw, {"action": "status"})
            assert before["last_run"] == {"session_id": first["session_id"], "rows": 5}
            (tmp_path / "argv.json").unlink()
            last_process = service._proc

            refused = await cmd(cr, cw, {"action": "start", "params": {**ADECWATTS_START, **extra}})
            assert (refused["status"], refused["code"]) == ("error", "invalid_params")
            assert "MONITORING_ADECWATTS_CONFIG" in refused["message"]
            assert service._proc is last_process
            await asyncio.sleep(0.3)
            assert not (tmp_path / "argv.json").exists()
            assert await cmd(cr, cw, {"action": "status"}) == before
            assert not (tmp_path / "process.pid").exists()
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_an_adecwatts_start_refused_mid_run_leaves_the_run_alone(tmp_path):
    async def scenario():
        service = make_service(tmp_path, FAKE_MONITOR)
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            await asyncio.wait_for(reader.readline(), timeout=5)
            refused = await cmd(cr, cw, {"action": "start", "params": ADECWATTS_START})
            # docs/service-protocol.md: meanwhile a start gets already_running,
            # whatever its params (here also unconfigured for the MV2).
            assert (refused["status"], refused["code"]) == ("error", "already_running"), refused
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["session_id"]) == ("running", started["session_id"])
            assert await cmd(cr, cw, {"action": "stop"}) == {"status": "ok", "stop": "graceful",
                                                              "rows": 5}
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


REPO = Path(__file__).resolve().parent.parent
UNSET = object()


class ServiceProcess:
    """``python -m service.server`` in a child, its ``monitor.py`` RECORDING_MONITOR in ``directory``.

    Its endpoints are on ephemeral ports, read from its "Service ready" log
    line; its environment holds ``MONITORING_ADECWATTS_CONFIG`` only as given.
    """

    def __init__(self, directory: Path, config, *, extra_env: dict[str, str] | None = None,
                 launcher: str | None = None) -> None:
        (directory / "monitor.py").write_text(RECORDING_MONITOR)
        env = {**os.environ, "MONITORING_DIR": str(directory), "PYTHONPATH": str(REPO),
               "MONITORING_CONTROL_ADDR": "127.0.0.1:0", "MONITORING_DATA_ADDR": "127.0.0.1:0"}
        for key in ("MONITORING_ADECWATTS_CONFIG", "MONITORING_ALPHA_CONFIG",
                    "MONITORING_BETA_CONFIG", "MONITORING_BARE_CONFIG",
                    "MONITORING_GAMMA_CONFIG"):
            env.pop(key, None)
        env.update(extra_env or {})
        if config is not UNSET:
            env["MONITORING_ADECWATTS_CONFIG"] = config
        self.log = directory / "service.log"
        with open(self.log, "wb") as log:
            command = ([sys.executable, "-c", launcher] if launcher is not None else
                       [sys.executable, "-m", "service.server"])
            self.proc = subprocess.Popen(command, cwd=REPO, env=env,
                                         stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        deadline = time.monotonic() + 15
        while not (ready := re.search(r"Service ready: control=([\d.]+):(\d+) data=([\d.]+):(\d+) "
                                      r"ingest=127\.0\.0\.1:(\d+)", self.log.read_text())):
            assert self.proc.poll() is None, self.log.read_text()
            if time.monotonic() > deadline:
                self.close()
                raise AssertionError("the service never got ready")
            time.sleep(0.05)
        self.control = (ready[1], int(ready[2]))
        self.data = (ready[3], int(ready[4]))
        self.ingest_port = int(ready[5])

    def consumer(self) -> socket.socket:
        """A data-endpoint consumer, once the service counts it."""
        sock = socket.create_connection(self.data, timeout=10)
        deadline = time.monotonic() + 10
        while self.ask({"action": "status"})["consumers"] != 1:
            assert time.monotonic() < deadline, "the consumer was never counted"
            time.sleep(0.05)
        return sock

    def ask(self, message: dict) -> dict:
        with socket.create_connection(self.control, timeout=10) as sock:
            sock.sendall((json.dumps(message) + "\n").encode())
            with sock.makefile("rb") as replies:
                return json.loads(replies.readline())

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)


@pytest.mark.parametrize("config", [UNSET, ""], ids=["unset", "empty"])
def test_the_service_without_monitoring_adecwatts_config_refuses_adecwatts(tmp_path, config):
    service = ServiceProcess(tmp_path, config)
    try:
        refused = service.ask({"action": "start", "params": ADECWATTS_START})
        assert (refused["status"], refused["code"]) == ("error", "invalid_params")
        assert "MONITORING_ADECWATTS_CONFIG" in refused["message"]
        time.sleep(0.3)
        assert not (tmp_path / "argv.json").exists()
        assert service.ask({"action": "status"})["state"] == "idle"
    finally:
        service.close()


@pytest.mark.parametrize("config", [NODE_CONFIG, "/srv/node 2/mv2.toml"])
def test_the_service_passes_monitoring_adecwatts_config_on(tmp_path, config):
    service = ServiceProcess(tmp_path, config)
    try:
        with service.consumer() as consumer, consumer.makefile("rb") as rows:
            started = service.ask({"action": "start", "params": ADECWATTS_START})
            assert started["status"] == "ok", started
            assert started["argv"] == adecwatts_argv(service.ingest_port, config)
            # Its first row out: monitor.py got the argv and wrote process.pid.
            assert rows.readline() == b"1718450000.000000 ; 7.8000\n"
            assert json.loads((tmp_path / "argv.json").read_text()) == started["argv"]
            assert service.ask({"action": "stop"})["stop"] == "graceful"
    finally:
        service.close()



@pytest.fixture
def two_configured_drivers(monkeypatch):
    for name in ("alpha", "beta"):
        monkeypatch.setitem(registry.DRIVERS, name, registry.DriverEntry(
            adapter=f"tests.{name}_never_loaded", package=name, extra=None, pipeline="records"))
        monkeypatch.setitem(protocol.CAPABILITIES, name, DriverCapabilities(
            3, (), None, False, config_file=True, channel_selection=True))


def test_the_service_copies_each_drivers_configuration(tmp_path, two_configured_drivers):
    async def scenario():
        path = tmp_path / "fake_monitor.py"
        path.write_text(RECORDING_MONITOR)
        paths = {"alpha": "/srv/node alpha/first.toml", "beta": "/srv/node beta/second.toml"}
        service = MonitoringService(("127.0.0.1", 0), ("127.0.0.1", 0),
                                    monitor_cmd=[sys.executable, str(path)], cwd=tmp_path,
                                    driver_configs=paths)
        # Both mutation and deletion after construction must be invisible.
        paths["alpha"] = "/tmp/changed.toml"
        paths.pop("beta")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            for driver, config in (("alpha", "/srv/node alpha/first.toml"),
                                   ("beta", "/srv/node beta/second.toml")):
                started = await cmd(cr, cw, {"action": "start", "params": {
                    "driver": driver, "config_path": "/tmp/client.toml"}})
                assert started["status"] == "ok", started
                assert started["argv"] == ["--driver", driver, "--driver-config", config,
                                           "--output-addr", f"127.0.0.1:{service.ingest_port}"]
                assert await asyncio.wait_for(reader.readline(), timeout=5) == \
                    b"1718450000.000000 ; 7.8000\n"
                assert json.loads((tmp_path / "argv.json").read_text()) == started["argv"]
                assert (await cmd(cr, cw, {"action": "stop"}))["rows"] == 5
                # Drain this run before the next, including exactly its tail.
                for i in range(1, 5):
                    assert await asyncio.wait_for(reader.readline(), timeout=5) == \
                        f"1718450000.{i:06d} ; 7.8000\n".encode()
            writer.close()
            cw.close()
        finally:
            await service.aclose()
    asyncio.run(scenario())



CONFIGURABLE_SERVICE = r"""
import runpy
from drivers import registry
from drivers.base import DriverCapabilities
from service import protocol
for name in ("alpha", "beta", "bare", "gamma"):
    registry.DRIVERS[name] = registry.DriverEntry(
        adapter=f"tests.{name}_never_loaded", package=name, extra=None, pipeline="records")
    protocol.CAPABILITIES[name] = DriverCapabilities(
        3, (), None, False, config_file=name != "bare", channel_selection=name != "gamma")
runpy.run_module("service.server", run_name="__main__")
"""


def test_startup_reads_each_capable_drivers_own_environment_variable(tmp_path):
    service = ServiceProcess(tmp_path, UNSET, launcher=CONFIGURABLE_SERVICE, extra_env={
        "MONITORING_ALPHA_CONFIG": "/srv/alpha node/config.toml",
        "MONITORING_BETA_CONFIG": "/srv/beta/config.toml",
        "MONITORING_BARE_CONFIG": "/tmp/not-capable.toml",
        "MONITORING_GAMMA_CONFIG": "/srv/configuration only/gamma.toml",
    })
    try:
        with service.consumer() as consumer, consumer.makefile("rb") as rows:
            for driver, expected in (
                ("alpha", ["--driver", "alpha", "--driver-config", "/srv/alpha node/config.toml"]),
                ("beta", ["--driver", "beta", "--driver-config", "/srv/beta/config.toml"]),
                ("bare", ["--driver", "bare"]),
                ("gamma", ["--driver", "gamma", "--driver-config",
                           "/srv/configuration only/gamma.toml"]),
            ):
                started = service.ask({"action": "start", "params": {
                    "driver": driver, "driver_config": "/tmp/client.toml"}})
                assert started["status"] == "ok", started
                assert started["argv"] == [*expected, "--output-addr",
                                           f"127.0.0.1:{service.ingest_port}"]
                assert rows.readline() == b"1718450000.000000 ; 7.8000\n"
                assert json.loads((tmp_path / "argv.json").read_text()) == started["argv"]
                assert service.ask({"action": "stop"})["rows"] == 5
                assert [rows.readline() for _ in range(4)] == [
                    f"1718450000.{i:06d} ; 7.8000\n".encode() for i in range(1, 5)]
    finally:
        service.close()


@pytest.mark.parametrize("legacy_config", [UNSET, "/srv/legacy mv2.toml"],
                         ids=["no-legacy-mv2", "legacy-mv2-configured"])
@pytest.mark.parametrize("alpha_env", [{}, {"MONITORING_ALPHA_CONFIG": ""}],
                         ids=["unset", "empty"])
def test_unconfigured_startup_never_borrows_another_drivers_variable(tmp_path, alpha_env,
                                                                  legacy_config):
    service = ServiceProcess(tmp_path, legacy_config, launcher=CONFIGURABLE_SERVICE, extra_env={
        "MONITORING_BETA_CONFIG": "/srv/beta/config.toml", **alpha_env})
    try:
        before = service.ask({"action": "status"})
        refused = service.ask({"action": "start", "params": {
            "driver": "alpha", "config_path": "/tmp/client.toml"}})
        assert (refused["status"], refused["code"]) == ("error", "invalid_params")
        assert "MONITORING_ALPHA_CONFIG" in refused["message"]
        assert "MONITORING_BETA_CONFIG" not in refused["message"]
        assert "MONITORING_ADECWATTS_CONFIG" not in refused["message"]
        assert service.ask({"action": "status"}) == before
        assert not (tmp_path / "argv.json").exists()
        assert not (tmp_path / "process.pid").exists()
    finally:
        service.close()

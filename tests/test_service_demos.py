"""The service's demos beside ``client_example``: ``status_example``,
``power_only_example`` and ``hold_example`` (docs/service-protocol.md, ADR 0011,
0014 and 0018).

Each demo runs in a child Python against the real service and a stand-in
"monitor.py" (``demo_support.Node``): its stdout and stderr, its exit status,
every command it actually sent (a recorder sits on its control connection), and
the service's state it leaves. Its Ctrl-C is a real SIGINT.
"""

import asyncio
import os
import re
import signal
import time
from datetime import datetime, timezone

import pytest

from demo_support import (
    FAST,
    OLDER_THAN_ADR_0014,
    OLDER_THAN_ADR_0018,
    ROW,
    ControlProxy,
    Node,
    argv_shown,
    assert_ampere_meter_only,
    until,
)
from service import hold_example, power_only_example
from service.client_example import Control
from service.power_only_example import power_off_session, power_only_params, session_holds
from service.status_example import format_status
from service_support import (
    FAILING_HOLD,
    FAKE_HOLD,
    FAKE_MONITOR,
    LAGGING_MONITOR,
    REFUSING_HOLD,
    SECOND_ABORT_HOLD,
    STALLED_HOLD,
    STUBBORN_POWER_ONLY,
    read_pid,
)

BANNER = "# power-only session "
ENDED_BY_ITSELF = "# the power-only session ended by itself: the DUT is no longer powered"
# A power_off refused while another client's run is inside the session (ADR 0020).
RUN_INSIDE = ("# an acquisition is running inside the session; the DUT is still powered: "
              "stop it, then power off")
# On a node older than ADR 0020, a stop that ended a run inside instead of the session.
STOP_AGAIN = ("# that stop ended an acquisition inside the session; the DUT is still powered: "
              "stop again to power it off")


def utc(timestamp: float) -> str:
    """A ``started_at`` as the status demo prints it."""
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def call(addr: str, function, *args):
    """``function(Control(addr), *args)`` in a thread, bounded: the helpers block on their socket."""
    def work():
        with Control(addr) as control:
            return function(control, *args)
    return asyncio.wait_for(asyncio.to_thread(work), timeout=20)


def others(node: Node) -> list[str]:
    """The demo's commands but its ``status`` polls, in order."""
    return [e.action for e in node.proxy.sent() if e.action != "status"]


# ----- status_example ---------------------------------------------------------------

HOLD = {"session_id": "h1", "started_at": 1699999990.0, "device": "FC637F17",
        "mode": "ampere_meter", "voltage": 3300}
RUNNING = {"status": "ok", "state": "running", "session_id": "9f3a", "started_at": 1700000000.25,
           "consumers": 2, "data_lag_s": 3.4, "data_age_s": 0.2, "hold": HOLD,
           "last_run": {"session_id": "r0", "rows": 2600000}}
ABSENT = object()


@pytest.fixture
def far_timezone(monkeypatch):
    """A local time 14 h ahead of UTC: a start time printed as local time shows."""
    monkeypatch.setenv("TZ", "TEST-14")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_status_is_six_lines_in_order(far_timezone):
    assert format_status(RUNNING) == [
        "state: running",
        "session: 9f3a  started 2023-11-14 22:13:20 UTC",
        "consumers: 2",
        "data lag: 3.40 s, taken 0.20 s ago",
        "hold: h1  device FC637F17, ampere_meter, 3300 mV",
        "last run: r0  2600000 rows",
    ]


@pytest.mark.parametrize(("changes", "index", "line"), [
    ({"session_id": None, "started_at": None}, 1, "session: -"),
    ({"started_at": None}, 1, "session: 9f3a"),
    ({"data_lag_s": None, "data_age_s": None}, 3, "data lag: -"),
    ({"data_lag_s": 12.345678, "data_age_s": 0.004}, 3, "data lag: 12.35 s, taken 0.00 s ago"),
    ({"data_age_s": ABSENT}, 3, "data lag: 3.40 s"),
    ({"hold": None}, 4, "hold: -"),
    ({"hold": {**HOLD, "device": None}}, 4, "hold: h1  device -, ampere_meter, 3300 mV"),
    ({"hold": ABSENT}, 4, "hold: not reported (node older than ADR 0014)"),
    ({"last_run": None}, 5, "last run: -"),
    ({"last_run": {"session_id": "r1", "rows": 0}}, 5, "last run: r1  0 rows"),
    ({"last_run": ABSENT}, 5, "last run: not reported (node older than ADR 0018)"),
], ids=["no-session", "no-start-time", "no-lag", "lag-rounded", "lag-without-age", "no-hold",
        "hold-without-device", "hold-not-reported", "no-last-run", "last-run-of-0-rows",
        "last-run-not-reported"])
def test_each_line_says_what_its_field_holds(changes, index, line):
    status = {k: v for k, v in {**RUNNING, **changes}.items() if v is not ABSENT}
    lines = format_status(status)
    assert len(lines) == 6
    assert lines[index] == line


def status_demo(node: Node):
    return node.demo("status_example", "--control-addr", node.control)


async def count_lines(reader: asyncio.StreamReader, quiet: float = 0.5) -> int:
    """The lines that arrive until none has for ``quiet`` s."""
    count = 0
    while True:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=quiet)
        except asyncio.TimeoutError:
            return count
        assert line, "the data endpoint closed"
        count += 1


def test_status_during_a_run_prints_it_and_changes_nothing(tmp_path):
    """One ``status``, six lines on stdout; the run goes on, its count whole.

    LAGGING_MONITOR stamps its rows 4 s in the past, so the lag is reported.
    """
    async def scenario():
        async with Node(tmp_path, LAGGING_MONITOR) as node:
            data = await node.consumer()
            run = await node.cmd("start", {})
            for _ in range(3):
                await asyncio.wait_for(data.readline(), timeout=5)

            demo = await status_demo(node)
            assert await demo.finish() == 0
            (asked,) = node.proxy.sent()
            assert asked.command == {"action": "status"}
            seen = asked.reply
            assert seen["data_lag_s"] is not None and seen["data_age_s"] is not None
            assert demo.out == [
                "state: running",
                f"session: {run['session_id']}  started {utc(seen['started_at'])}",
                "consumers: 1",
                f"data lag: {seen['data_lag_s']:.2f} s, taken {seen['data_age_s']:.2f} s ago",
                "hold: -",
                "last run: -",
            ]
            status = await node.status()
            assert (status["state"], status["session_id"], status["last_run"]) == (
                "running", run["session_id"], None)
            stopped = await node.cmd("stop")
            received = 3 + await count_lines(data)
            assert stopped == {"status": "ok", "stop": "graceful", "rows": received}
            assert (await node.status())["last_run"] == {"session_id": run["session_id"],
                                                         "rows": received}

    asyncio.run(scenario())


def test_status_shows_the_power_only_session_and_its_runs(tmp_path):
    """Powering, a run inside the session, then the session with that run's count."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            hold = await node.power_only({"voltage": 3300})
            hold_line = f"hold: {hold}  device FAKE0001, ampere_meter, 3300 mV"

            demo = await status_demo(node)
            assert await demo.finish() == 0
            seen = node.proxy.sent()[-1].reply
            assert demo.out == [
                "state: powering", f"session: {hold}  started {utc(seen['started_at'])}",
                "consumers: 0", "data lag: -", hold_line, "last run: -"]

            run = (await node.cmd("start", {"time": 30}))["session_id"]
            await node.wait_status(lambda s: s["state"] == "running")
            demo = await status_demo(node)
            assert await demo.finish() == 0
            seen = node.proxy.sent()[-1].reply
            assert len(demo.out) == 6
            assert demo.out[:2] == ["state: running",
                                    f"session: {run}  started {utc(seen['started_at'])}"]
            assert demo.out[4:] == [hold_line, "last run: -"]

            stopped = await node.cmd("stop")
            assert stopped["stop"] == "graceful"
            demo = await status_demo(node)
            assert await demo.finish() == 0
            assert demo.out[0] == "state: powering"
            assert demo.out[4:] == [hold_line, f"last run: {run}  {stopped['rows']} rows"]
            assert [e.action for e in node.proxy.sent()] == ["status"] * 3

    asyncio.run(scenario())


def test_status_on_a_node_older_than_adr_0014(tmp_path):
    async def scenario():
        async with Node(tmp_path, FAKE_MONITOR, strip=OLDER_THAN_ADR_0014) as node:
            demo = await status_demo(node)
            assert await demo.finish() == 0
            assert demo.out == [
                "state: idle", "session: -", "consumers: 0", "data lag: -",
                "hold: not reported (node older than ADR 0014)",
                "last run: not reported (node older than ADR 0018)"]

    asyncio.run(scenario())


def test_a_status_error_is_reported_on_stderr(tmp_path):
    refused = {"status": "error", "code": "unknown_action", "message": "unknown action: 'status'"}

    async def scenario():
        async with Node(tmp_path, FAKE_MONITOR,
                        rewrite=lambda e, reply: refused if e.action == "status" else reply) as node:
            demo = await status_demo(node)
            assert await demo.finish() == 1
            assert demo.out == []
            failed = [line for line in demo.err if line.startswith("status failed: ")]
            assert len(failed) == 1 and "unknown_action" in failed[0]
            assert demo.err == [f"status failed: {refused}"]  # the whole reply, and only it
            assert [e.command for e in node.proxy.sent()] == [{"action": "status"}]

    asyncio.run(scenario())


# ----- power_only_example -----------------------------------------------------------

@pytest.mark.parametrize(("argv", "params"), [
    ([], {"mode": "ampere_meter"}),
    (["--voltage", "3300"], {"mode": "ampere_meter", "voltage": 3300}),
    (["--device", "FC637F17"], {"mode": "ampere_meter", "device": "FC637F17"}),
    (["--voltage", "1800", "--device", "FC637F17"],
     {"mode": "ampere_meter", "voltage": 1800, "device": "FC637F17"}),
], ids=["defaults", "voltage", "device", "both"])
def test_power_only_params_are_ampere_meter_and_what_is_given(argv, params):
    assert power_only_params(power_only_example.parse_args(argv)) == params


@pytest.mark.parametrize("demo", [power_only_example, hold_example], ids=["power_only", "hold"])
def test_no_mode_can_be_asked(demo):
    """Never source_meter: the demos have no option to ask for it."""
    with pytest.raises(SystemExit) as exited:
        demo.parse_args(["--mode", "source_meter"])
    assert exited.value.code == 2


def power_only_demo(node: Node, *argv: str, settings: dict | None = None):
    return node.demo("power_only_example", "--control-addr", node.control, *argv,
                     settings=settings)


@pytest.mark.parametrize("settings", [FAST, {}], ids=["quick-polls", "shipped-polls"])
def test_ctrl_c_powers_the_dut_off(tmp_path, settings):
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            demo = await power_only_demo(node, "--voltage", "3300", "--device", "FC637F17",
                                         settings=settings)
            banner = await demo.wait_err(BANNER)
            (asked,) = node.proxy.sent("power_only")
            assert asked.command["params"] == {"mode": "ampere_meter", "voltage": 3300,
                                               "device": "FC637F17"}
            session = asked.upstream["session_id"]
            assert asked.upstream["argv"] == ["--hold", "--device", "FC637F17", "-m",
                                              "ampere_meter", "-v", "3300"]
            assert argv_shown(banner, f"# power-only session {session} (argv: ",
                              "): DUT powered; Ctrl-C powers it off") == asked.upstream["argv"]
            # The hold is up: one powered off while still starting, before its
            # process.pid, is terminated and logs no end.
            await node.wait_status(lambda s: (s.get("hold") or {}).get("device") == "FAKE0001")
            # It waits, polling, while its session is live.
            await until(lambda: len(node.proxy.sent("status")) >= 2, "two polls")
            assert demo.running

            demo.interrupt()
            assert await demo.finish() == 0
            (off,) = node.proxy.sent("power_off")
            assert off.conn != asked.conn
            assert off.upstream == {"status": "ok", "stop": "powered_off"}
            assert ENDED_BY_ITSELF not in demo.err
            assert demo.err == [banner, "# power_off: powered_off"]  # the README's lines, no other
            assert demo.out == []
            assert others(node) == ["power_only", "power_off"]  # no stop
            assert (await node.status())["state"] == "idle"
            assert node.hold_log() == [{"hold": "ended"}]
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


def test_ctrl_c_on_a_node_older_than_adr_0020_ends_the_session_with_one_stop(tmp_path):
    """The node answers ``power_off`` with ``unknown_action``: one ``stop`` instead, exit 0."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py", older_than_adr_0020=True) as node:
            demo = await power_only_demo(node)
            banner = await demo.wait_err(BANNER)
            await until(lambda: len(node.proxy.sent("status")) >= 2, "two polls")
            demo.interrupt()
            assert await demo.finish() == 0
            (off,) = node.proxy.sent("power_off")
            assert off.upstream["code"] == "unknown_action"
            (stop,) = node.proxy.sent("stop")
            assert stop.conn == off.conn != node.proxy.conn_of("power_only")
            assert stop.upstream == {"status": "ok", "stop": "powered_off"}
            assert demo.err == [banner, "# stop: powered_off"]
            assert others(node) == ["power_only", "power_off", "stop"]
            assert (await node.status())["state"] == "idle"

    asyncio.run(scenario())


async def another_clients_run_inside(node: Node, demo) -> tuple[str, dict]:
    """While the demo waits, another client's run starts inside its session; the
    session's id and the start's reply, once a poll of the demo's has seen it run."""
    await demo.wait_err(BANNER)
    session = node.proxy.sent("power_only")[0].upstream["session_id"]
    await node.wait_status(lambda s: (s.get("hold") or {}).get("device") == "FAKE0001")
    run = await node.cmd("start", {})
    assert run["status"] == "ok"
    # The session stays live through the run: the demo keeps waiting.
    polls = len(node.proxy.sent("status"))
    await until(lambda: any((e.upstream or {}).get("state") == "running"
                            for e in node.proxy.sent("status")[polls:]),
                "a poll during the run")
    assert demo.running
    return session, run


def test_ctrl_c_during_another_clients_run_inside_leaves_the_run_and_the_dut_powered(tmp_path):
    """Its ``power_off`` is refused (``already_running``): it says to stop that run, then
    power off, exits 1 and sends nothing more; the run goes on (ADR 0020)."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            data = await node.consumer()
            demo = await power_only_demo(node)
            session, run = await another_clients_run_inside(node, demo)

            demo.interrupt()
            assert await demo.finish() == 1
            (off,) = node.proxy.sent("power_off")
            assert (off.upstream["status"], off.upstream["code"]) == ("error", "already_running")
            assert others(node) == ["power_only", "power_off"]  # no stop
            assert demo.err[0].startswith(BANNER)
            assert demo.err[1:] == ["# power_off: already_running", RUN_INSIDE]
            assert demo.out == []
            # The run, not stopped, goes on inside the powered session.
            status = await node.status()
            assert (status["state"], status["session_id"], status["hold"]["session_id"]) == (
                "running", run["session_id"], session)
            assert node.hold_log() == ["start"]
            stopped = await node.cmd("stop")
            assert stopped["stop"] == "graceful"
            assert stopped["rows"] == await count_lines(data)
            status = await node.status()
            assert (status["state"], status["session_id"], status["last_run"]) == (
                "powering", session, {"session_id": run["session_id"], "rows": stopped["rows"]})
            assert await node.cmd("power_off") == {"status": "ok", "stop": "powered_off"}
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


@pytest.mark.parametrize(("source", "token", "timeouts"), [
    (FAKE_HOLD, "graceful", {}),
    (STALLED_HOLD, "terminated", {"GRACEFUL_STOP_TIMEOUT_S": 0.5, "STOP_ESCALATION_TIMEOUT_S": 1.0}),
    (SECOND_ABORT_HOLD, "killed",
     {"GRACEFUL_STOP_TIMEOUT_S": 0.5, "STOP_ESCALATION_TIMEOUT_S": 1.0}),
], ids=["graceful", "terminated", "killed"])
def test_on_a_node_older_than_adr_0020_a_stop_that_ends_another_clients_run_says_stop_again(
        tmp_path, monkeypatch, source, token, timeouts):
    """There its one ``stop`` ends the run inside, not the session: exit 1, no second stop."""
    for name, value in timeouts.items():
        monkeypatch.setattr(f"service.stopping.{name}", value)

    async def scenario():
        async with Node(tmp_path, source, "fake_hold.py", older_than_adr_0020=True) as node:
            demo = await power_only_demo(node)
            session, run = await another_clients_run_inside(node, demo)

            demo.interrupt()
            assert await demo.finish() == 1
            (off,) = node.proxy.sent("power_off")
            assert off.upstream["code"] == "unknown_action"
            (stop,) = node.proxy.sent("stop")
            assert stop.upstream["stop"] == token
            assert others(node) == ["power_only", "power_off", "stop"]
            # The stop's token, then that the DUT is still powered and to stop
            # again (README), as advice, not done.
            assert demo.err[0].startswith(BANNER)
            assert demo.err[1:] == [f"# stop: {token}", STOP_AGAIN]
            status = await node.status()
            assert (status["state"], status["session_id"], status["hold"]["session_id"]) == (
                "powering", session, session)
            assert status["last_run"]["session_id"] == run["session_id"]
            assert await node.cmd("power_off") == {"status": "ok", "stop": "powered_off"}
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


def test_a_power_off_answered_already_off_exits_1(tmp_path):
    """The session ended while the demo waited for a reply; its Ctrl-C's power_off finds nothing.

    The Ctrl-C comes while a ``status`` reply is on its way on the demo's
    connection: the power_off goes on a connection of its own, and its reply,
    not that one, is what the demo reports. It changes nothing.
    """
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            demo = await power_only_demo(node)
            banner = await demo.wait_err(BANNER)
            main = node.proxy.conn_of("power_only")
            node.proxy.withhold = lambda e: e.action == "status" and e.conn == main
            await until(lambda: node.proxy.held is not None, "a status reply held back")
            assert await node.cmd("power_off") == {"status": "ok", "stop": "powered_off"}

            demo.interrupt()
            await until(lambda: node.proxy.sent("power_off"), "the demo's power_off")
            node.proxy.release()
            assert await demo.finish() == 1
            (off,) = node.proxy.sent("power_off")
            assert off.conn != main
            assert off.upstream == {"status": "ok", "stop": "already_off"}
            assert demo.err == [banner, "# power_off: already_off"]
            assert others(node) == ["power_only", "power_off"]
            status = await node.status()
            assert (status["state"], status["hold"], status["last_run"]) == ("idle", None, None)

    asyncio.run(scenario())


def test_a_forced_power_off_says_its_token_and_exits_1(tmp_path, monkeypatch):
    """The session did not end on its signal and was forced (``terminated``): the DUT is
    powered off all the same, by the service. Stderr: the banner, then ``# power_off:
    terminated`` (the demo's stderr per ADR 0020); not 0, which is for ``powered_off`` only.
    No "stop again" line: that one is for a node older than ADR 0020, whose ``stop``
    ended a run instead of the session."""
    monkeypatch.setattr("service.stopping.POWER_ONLY_STOP_TIMEOUT_S", 1.0)
    monkeypatch.setattr("service.stopping.STOP_ESCALATION_TIMEOUT_S", 1.0)

    async def scenario():
        async with Node(tmp_path, STUBBORN_POWER_ONLY, "stubborn_power_only.py") as node:
            demo = await power_only_demo(node)
            banner = await demo.wait_err(BANNER)
            await until(lambda: len(node.proxy.sent("status")) >= 2, "two polls")
            assert demo.running
            demo.interrupt()
            assert await demo.finish() == 1
            (off,) = node.proxy.sent("power_off")
            assert off.upstream == {"status": "ok", "stop": "terminated"}
            assert others(node) == ["power_only", "power_off"]
            assert (await node.status())["state"] == "idle"
            assert demo.err == [banner, "# power_off: terminated"]

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["hold-dies", "another-clients-power-off"])
def test_the_session_ending_by_itself_is_reported(tmp_path, ending):
    """No Ctrl-C: the demo sees its session gone, says so, exits 1 and sends nothing more."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            demo = await power_only_demo(node)
            await demo.wait_err(BANNER)
            if ending == "hold-dies":
                os.kill(await read_pid(tmp_path / "process.pid"), signal.SIGKILL)
            else:
                assert (await node.cmd("power_off"))["stop"] == "powered_off"
            assert await demo.finish() == 1
            assert ENDED_BY_ITSELF in demo.err
            assert others(node) == ["power_only"]
            assert (await node.status())["state"] == "idle"
            assert demo.err[1:] == [ENDED_BY_ITSELF]  # no "# power_off:" line: none was sent
            assert demo.out == []

    asyncio.run(scenario())


def test_another_clients_stop_leaves_the_session_powering(tmp_path):
    """A ``stop`` from another client while no run is inside ends nothing (``not_running``):
    the demo goes on waiting, the DUT powered, until its own Ctrl-C (ADR 0020)."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            demo = await power_only_demo(node)
            banner = await demo.wait_err(BANNER)
            session = node.proxy.sent("power_only")[0].upstream["session_id"]
            refused = await node.cmd("stop")
            assert (refused["status"], refused["code"]) == ("error", "not_running")
            polls = len(node.proxy.sent("status"))
            await until(lambda: len([e for e in node.proxy.sent("status")[polls:] if e.reply]) >= 2,
                        "two polls after the stop")
            assert demo.running
            assert all(e.reply["hold"]["session_id"] == session
                       for e in node.proxy.sent("status")[polls:] if e.reply)
            assert node.hold_log() == []

            demo.interrupt()
            assert await demo.finish() == 0
            assert demo.err == [banner, "# power_off: powered_off"]
            assert others(node) == ["power_only", "power_off"]

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["ctrl-c", "another-clients-power-off"])
def test_on_a_node_older_than_adr_0014_its_session_is_told_by_the_state(tmp_path, ending):
    """No ``hold`` in ``status``: the session is live while ``powering`` with its id."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py", strip=OLDER_THAN_ADR_0014) as node:
            demo = await power_only_demo(node)
            await demo.wait_err(BANNER)
            await until(lambda: len([e for e in node.proxy.sent("status") if e.reply]) >= 3,
                        "three polls")
            assert demo.running
            assert all("hold" not in e.reply for e in node.proxy.sent("status") if e.reply)
            if ending == "ctrl-c":
                demo.interrupt()
                assert await demo.finish() == 0
                assert demo.err[1:] == ["# power_off: powered_off"]
                assert others(node) == ["power_only", "power_off"]
            else:
                assert (await node.cmd("power_off"))["stop"] == "powered_off"
                assert await demo.finish() == 1
                assert ENDED_BY_ITSELF in demo.err
                assert others(node) == ["power_only"]

    asyncio.run(scenario())


async def check_power_only_refused(tmp_path, busy: str, launch) -> None:
    """``power_only`` refused: ``power_only failed``, exit 1, nothing else sent, nothing changed.

    busy: "run", another client's acquisition; "session", another client's
    power-only session; "bad-voltage", an idle node and a voltage out of range.
    """
    source, name = (FAKE_MONITOR, "fake_monitor.py") if busy == "run" else (FAKE_HOLD,
                                                                            "fake_hold.py")
    async with Node(tmp_path, source, name) as node:
        if busy == "run":
            data = await node.consumer()
            other = (await node.cmd("start", {}))["session_id"]
            for _ in range(5):
                await asyncio.wait_for(data.readline(), timeout=5)
        elif busy == "session":
            other = await node.power_only()
        demo = await launch(node, ["--voltage", "9999"] if busy == "bad-voltage" else [])
        assert await demo.finish() == 1

        code = "invalid_params" if busy == "bad-voltage" else "already_running"
        (asked,) = node.proxy.sent()  # no start, no stop
        assert asked.action == "power_only" and asked.upstream["code"] == code
        failed = [line for line in demo.err if line.startswith("power_only failed: ")]
        assert len(failed) == 1 and code in failed[0]
        assert demo.err == [f"power_only failed: {asked.reply}"]  # the whole reply, and only it
        assert demo.out == []
        assert_ampere_meter_only(node.proxy)
        status = await node.status()
        if busy == "run":
            assert (status["state"], status["session_id"], status["last_run"]) == (
                "running", other, None)
            assert await node.cmd("stop") == {"status": "ok", "stop": "graceful", "rows": 5}
            assert (await node.status())["last_run"] == {"session_id": other, "rows": 5}
        elif busy == "session":
            assert (status["state"], status["session_id"], status["hold"]["session_id"]) == (
                "powering", other, other)
            assert node.hold_log() == []  # neither a start nor a stop reached it
            assert await node.cmd("power_off") == {"status": "ok", "stop": "powered_off"}
        else:
            assert (status["state"], status["hold"], status["last_run"]) == ("idle", None, None)
            assert not (tmp_path / "process.pid").exists()  # nothing was spawned


BUSY = ["run", "session", "bad-voltage"]


@pytest.mark.parametrize("busy", BUSY)
def test_a_refused_power_only_leaves_the_service_alone(tmp_path, busy):
    asyncio.run(check_power_only_refused(
        tmp_path, busy, lambda node, argv: power_only_demo(node, *argv)))


@pytest.mark.parametrize("state", ["idle", "powering", "run-inside"])
def test_power_off_session_says_what_its_power_off_did(tmp_path, capsys, state):
    """0 only for ``powered_off``; one ``power_off``, whatever it found, and nothing more."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            if state != "idle":
                hold = await node.power_only()
            if state == "run-inside":
                run = await node.cmd("start", {})
                assert run["status"] == "ok"
                await node.wait_status(lambda s: s["state"] == "running")
            code = await call(node.control, power_off_session)
            err = capsys.readouterr().err.splitlines()
            assert [e.action for e in node.proxy.sent()] == ["power_off"]
            status = await node.status()
            if state == "idle":
                assert (code, err) == (1, ["# power_off: already_off"])
                assert (status["state"], status["last_run"]) == ("idle", None)
            elif state == "powering":
                assert (code, err) == (0, ["# power_off: powered_off"])
                assert (status["state"], status["hold"]) == ("idle", None)
            else:
                assert (code, err) == (1, ["# power_off: already_running", RUN_INSIDE])
                # Refused: the run goes on inside the session.
                assert (status["state"], status["session_id"], status["hold"]["session_id"]) == (
                    "running", run["session_id"], hold)
                assert node.hold_log() == ["start"]
                assert (await node.cmd("stop"))["stop"] == "graceful"
                assert await node.cmd("power_off") == {"status": "ok", "stop": "powered_off"}

    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["idle", "powering", "run-inside"])
def test_power_off_session_on_a_node_older_than_adr_0020(tmp_path, capsys, state):
    """``unknown_action``: exactly one ``stop`` follows, its token said; 0 only for ``powered_off``."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py", older_than_adr_0020=True) as node:
            if state != "idle":
                hold = await node.power_only()
            if state == "run-inside":
                assert (await node.cmd("start", {}))["status"] == "ok"
                await node.wait_status(lambda s: s["state"] == "running")
            code = await call(node.control, power_off_session)
            err = capsys.readouterr().err.splitlines()
            assert [e.action for e in node.proxy.sent()] == ["power_off", "stop"]
            assert node.proxy.sent("power_off")[0].upstream["code"] == "unknown_action"
            status = await node.status()
            if state == "idle":
                assert (code, err) == (1, ["# stop: not_running"])
                assert (status["state"], status["last_run"]) == ("idle", None)
            elif state == "powering":
                assert (code, err) == (0, ["# stop: powered_off"])
                assert (status["state"], status["hold"]) == ("idle", None)
            else:
                assert (code, err) == (1, ["# stop: graceful", STOP_AGAIN])
                assert (status["state"], status["session_id"]) == ("powering", hold)
                assert await node.cmd("power_off") == {"status": "ok", "stop": "powered_off"}

    asyncio.run(scenario())


def test_session_holds_follows_the_sessions_life(tmp_path):
    """Its id in ``hold``; on a node older than ADR 0014, ``powering`` with its id."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            old = ControlProxy(node.service.control_addr, OLDER_THAN_ADR_0014)
            old_addr = await old.start()
            try:
                hold = await node.power_only()
                for addr in (node.control, old_addr):
                    assert await call(addr, session_holds, hold)
                    assert not await call(addr, session_holds, "another-session")
                assert (await node.cmd("start", {}))["status"] == "ok"
                await node.wait_status(lambda s: s["state"] == "running")
                assert await call(node.control, session_holds, hold)  # a run inside: still live
                assert (await node.cmd("stop"))["stop"] == "graceful"
                assert await call(node.control, session_holds, hold)
                assert (await node.cmd("stop"))["code"] == "not_running"  # ends no session
                assert await call(node.control, session_holds, hold)
                assert (await node.cmd("power_off"))["stop"] == "powered_off"
                for addr in (node.control, old_addr):
                    assert not await call(addr, session_holds, hold)
                assert others(node) == []
            finally:
                await old.aclose()

    asyncio.run(scenario())


# ----- hold_example -----------------------------------------------------------------

def hold_demo(node: Node, *argv: str, settings: dict | None = None):
    return node.demo("hold_example", "--control-addr", node.control, "--data-addr", node.data,
                     *argv, settings=settings)


def counted(node: Node, run: str) -> int:
    """The service's count for ``run``, from the ``last_run`` the demo was sent."""
    counts = {e.upstream["last_run"]["session_id"]: e.upstream["last_run"]["rows"]
              for e in node.proxy.sent("status") if (e.upstream or {}).get("last_run")}
    return counts[run]


def test_hold_example_defaults():
    args = hold_example.parse_args([])
    assert (args.samples, args.time, args.no_pps_ptp) == ([1000, 10000], 10, False)
    assert hold_example.parse_args(["--samples", "5000"]).samples == [5000]


def test_each_rate_runs_inside_one_session(tmp_path):
    """One session, one timed run per rate, each read to its own count, then powered off."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py", link=True) as node:
            demo = await hold_demo(node, "--voltage", "3300", "--samples", "1000", "2000",
                                   "--time", "1", "--no-pps-ptp")
            assert await demo.finish() == 0

            (asked,) = node.proxy.sent("power_only")
            assert asked.command["params"] == {"mode": "ampere_meter", "voltage": 3300}
            session = asked.upstream["session_id"]
            assert argv_shown(demo.err_line(BANNER), f"# power-only session {session} (argv: ",
                              "): DUT powered") == asked.upstream["argv"]
            starts = node.proxy.sent("start")
            assert [s.command["params"] for s in starts] == [
                {"mode": "ampere_meter", "samples": 1000, "time": 1, "pps_ptp": False},
                {"mode": "ampere_meter", "samples": 2000, "time": 1, "pps_ptp": False}]
            total = 0
            for number, start in enumerate(starts, 1):
                run = start.upstream["session_id"]
                line = demo.err_line(f"# run {number}: session ")
                assert argv_shown(line, f"# run {number}: session {run} (argv: ",
                                  ")") == start.upstream["argv"]
                count = counted(node, run)
                assert count > 0
                assert f"# run {number}: {count} rows, all received" in demo.err
                total += count
            assert len(demo.out) == total
            assert all(re.fullmatch(ROW, line) for line in demo.out)

            (off,) = node.proxy.sent("power_off")
            assert off.conn != asked.conn
            assert off.upstream == {"status": "ok", "stop": "powered_off"}
            assert others(node) == ["power_only", "start", "start", "power_off"]  # no stop
            assert node.link.accepted == 2  # a fresh data connection per run
            # The README's six lines, in order: each run reported before the next starts.
            run1, run2 = (s.upstream["session_id"] for s in starts)
            assert len(demo.err) == 6
            assert demo.err[0].startswith(BANNER)
            assert demo.err[1].startswith(f"# run 1: session {run1} (argv: ")
            assert demo.err[2] == f"# run 1: {counted(node, run1)} rows, all received"
            assert demo.err[3].startswith(f"# run 2: session {run2} (argv: ")
            assert demo.err[4] == f"# run 2: {counted(node, run2)} rows, all received"
            assert demo.err[5] == "# power_off: powered_off"
            # Each run's data connection reached the service before its start, and
            # run 1's was closed by then: run 2 ended with one consumer, not two.
            assert node.unconnected_starts == []
            (run2_over, *_) = [e.upstream for e in node.proxy.sent("status")
                               if e.upstream["state"] != "running"
                               and (e.upstream["last_run"] or {}).get("session_id") == run2]
            assert run2_over["consumers"] == 1
            # Both starts reached the one session; none ran from idle.
            assert node.hold_log() == ["start", "start", {"hold": "ended"}]
            assert (await node.status())["state"] == "idle"
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


@pytest.mark.parametrize("source", [REFUSING_HOLD, FAILING_HOLD], ids=["refused", "failed"])
def test_a_run_with_no_row_is_reported_and_the_next_one_runs(tmp_path, source):
    """A run the session refuses, or that fails, counts 0 rows; the demo goes on (ADR 0018)."""
    async def scenario():
        async with Node(tmp_path, source, "fake_hold.py") as node:
            demo = await hold_demo(node, "--samples", "1000", "2000", "--time", "1")
            assert await demo.finish() == 0
            starts = node.proxy.sent("start")
            assert [s.upstream["status"] for s in starts] == ["ok", "ok"]
            for number in (1, 2):
                assert (f"# run {number}: 0 rows: the run sent none "
                        "(the service's log says why)") in demo.err
            assert demo.out == []
            assert [s.upstream["stop"] for s in node.proxy.sent("power_off")] == ["powered_off"]
            assert not node.proxy.sent("stop")
            assert demo.err[-1] == "# power_off: powered_off"
            assert node.hold_log() == ["start", "start", {"hold": "ended"}]
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


@pytest.mark.parametrize("busy", BUSY)
def test_a_refused_power_only_starts_nothing_and_stops_nothing(tmp_path, busy):
    asyncio.run(check_power_only_refused(
        tmp_path, busy, lambda node, argv: hold_demo(node, *argv)))


def test_a_refused_start_ends_the_runs_and_the_session(tmp_path):
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            demo = await hold_demo(node, "--samples", "1000", "0", "2000", "--time", "1")
            assert await demo.finish() == 1
            starts = node.proxy.sent("start")
            assert [s.command["params"]["samples"] for s in starts] == [1000, 0]  # no third
            assert starts[1].upstream["code"] == "invalid_params"
            refused = demo.err_line("# run 2: start failed: ")
            assert refused is not None and "invalid_params" in refused
            assert refused == f"# run 2: start failed: {starts[1].reply}"
            run1 = starts[0].upstream["session_id"]
            assert f"# run 1: {counted(node, run1)} rows, all received" in demo.err
            assert [s.upstream["stop"] for s in node.proxy.sent("power_off")] == ["powered_off"]
            assert not node.proxy.sent("stop")
            assert demo.err[-1] == "# power_off: powered_off"
            assert node.hold_log() == ["start", {"hold": "ended"}]
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


def test_an_incomplete_run_ends_the_runs_and_the_session(tmp_path):
    """Run 2's link stops after 5 rows: its own gap named, no run 3, the session stopped."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py", cut={2: 5}) as node:
            demo = await hold_demo(node, "--samples", "1000", "2000", "3000", "--time", "1",
                                   settings={**FAST, "service.client_example.TAIL_TIMEOUT_S": 1.0})
            assert await demo.finish() == 1
            starts = node.proxy.sent("start")
            assert len(starts) == 2
            run1, run2 = (s.upstream["session_id"] for s in starts)
            count1, count2 = counted(node, run1), counted(node, run2)
            assert count2 > 5
            assert f"# run 1: {count1} rows, all received" in demo.err
            assert f"# incomplete: {count2 - 5} of {count2} rows of run 2 never arrived" in demo.err
            assert len(demo.out) == count1 + 5
            assert [s.upstream["stop"] for s in node.proxy.sent("power_off")] == ["powered_off"]
            assert not node.proxy.sent("stop")
            assert demo.err[-1] == "# power_off: powered_off"
            assert node.hold_log() == ["start", "start", {"hold": "ended"}]

    asyncio.run(scenario())


def end_the_session_after_run_1(node: Node, ending: str, ended: list):
    """A proxy hook: once the demo is told run 1 is over, and before it reads that
    reply, the session ends: its hold dies, or another client's ``power_off`` ends it."""
    async def hook(exchange):
        starts = node.proxy.sent("start")
        if ended or exchange.action != "status" or not starts or not starts[0].upstream:
            return
        last = exchange.upstream.get("last_run") or {}
        if (exchange.upstream["state"] == "running"
                or last.get("session_id") != starts[0].upstream["session_id"]):
            return
        if ending == "hold-dies":
            os.kill(await read_pid(node.tmp_path / "process.pid"), signal.SIGKILL)
            ended.append(await node.wait_status(lambda s: s["state"] == "idle"))
        else:
            ended.append(await node.cmd("power_off"))
    return hook


@pytest.mark.parametrize("ending", ["hold-dies", "another-clients-power-off"])
def test_no_start_once_the_session_has_ended(tmp_path, ending):
    """The session ends after run 1: no start from idle, and the final power_off finds nothing."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            ended: list[dict] = []
            node.proxy.after = end_the_session_after_run_1(node, ending, ended)

            demo = await hold_demo(node, "--samples", "1000", "2000", "--time", "1")
            assert await demo.finish() == 1
            assert ended, "the session was never ended"
            starts = node.proxy.sent("start")
            assert len(starts) == 1
            run1 = starts[0].upstream["session_id"]
            count = counted(node, run1)
            assert f"# run 1: {count} rows, all received" in demo.err
            assert "# the power-only session has ended: no more runs" in demo.err
            (off,) = node.proxy.sent("power_off")
            assert off.upstream == {"status": "ok", "stop": "already_off"}
            assert not node.proxy.sent("stop")
            assert demo.err[-2:] == ["# the power-only session has ended: no more runs",
                                     "# power_off: already_off"]
            status = await node.status()
            assert (status["state"], status["hold"], status["last_run"]) == (
                "idle", None, {"session_id": run1, "rows": count})
            assert node.hold_log().count("start") == 1

    asyncio.run(scenario())


def test_a_session_gone_after_the_last_run_exits_1(tmp_path):
    """Every run read whole, but the demo's power_off did not power the DUT off: exit 1."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            ended: list[dict] = []
            node.proxy.after = end_the_session_after_run_1(node, "another-clients-power-off",
                                                           ended)
            demo = await hold_demo(node, "--samples", "1000", "--time", "1")
            assert await demo.finish() == 1
            assert ended == [{"status": "ok", "stop": "powered_off"}]
            run = node.proxy.sent("start")[0].upstream["session_id"]
            assert f"# run 1: {counted(node, run)} rows, all received" in demo.err
            assert demo.err[-1] == "# power_off: already_off"
            assert others(node) == ["power_only", "start", "power_off"]

    asyncio.run(scenario())


def test_ctrl_c_ends_the_run_then_the_session(tmp_path):
    """The run stopped (the DUT still powered), read to its count, no run 2, then powered off."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            between: list[dict] = []

            async def note_the_state(exchange):
                if exchange.action == "stop" and not between:
                    between.append(await node.status())
            node.proxy.after = note_the_state

            demo = await hold_demo(node)  # its defaults: 1000 then 10000 S/s, 10 s each
            await demo.wait_out(3)
            demo.interrupt()
            assert await demo.finish() == 0

            (asked,) = node.proxy.sent("power_only")
            session = asked.upstream["session_id"]
            (start,) = node.proxy.sent("start")
            assert start.command["params"] == {"mode": "ampere_meter", "samples": 1000,
                                               "time": 10, "pps_ptp": True}
            (run_stop,) = node.proxy.sent("stop")
            (session_off,) = node.proxy.sent("power_off")
            assert run_stop.upstream["stop"] == "graceful"
            assert (between[0]["state"], between[0]["session_id"]) == ("powering", session)
            assert session_off.upstream == {"status": "ok", "stop": "powered_off"}
            assert asked.conn not in (run_stop.conn, session_off.conn)
            assert others(node) == ["power_only", "start", "stop", "power_off"]
            count = run_stop.upstream["rows"]
            assert len(demo.out) == count
            assert f"# run 1: {count} rows, all received" in demo.err
            assert demo.err[-1] == "# power_off: powered_off"
            assert node.hold_log() == ["start", "stop", {"hold": "ended"}]
            assert (await node.status())["state"] == "idle"
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


def test_ctrl_c_while_a_runs_last_rows_are_on_their_way(tmp_path):
    """Ctrl-C once run 1 is over, its last rows still on a link slower than the run.

    README, ``hold_example``: "Ctrl-C during a run ends that run, reads it to
    its count, then ends the session"; exit 0 "once every run is complete", 1
    when "a run is incomplete". So no run 2, the session powered off, and
    either every row of run 1 read and reported (exit 0) or its gap named
    (exit 1): never an exit 0 with rows missing and unreported.
    """
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py", pace=(27, 0.3)) as node:
            told: list[int] = []

            async def note_the_end_of_run_1(exchange):
                starts = node.proxy.sent("start")
                if told or exchange.action != "status" or not starts or not starts[0].upstream:
                    return
                last = exchange.upstream.get("last_run") or {}
                if (exchange.upstream["state"] != "running"
                        and last.get("session_id") == starts[0].upstream["session_id"]):
                    told.append(last["rows"])
            node.proxy.after = note_the_end_of_run_1

            demo = await hold_demo(node, "--samples", "1000", "2000", "--time", "1")
            await until(lambda: told, "the demo told run 1 is over", timeout=15)
            await demo.wait_out(len(demo.out) + 1)  # reading run 1's last rows
            count = told[0]
            assert len(demo.out) < count - 3  # rows still on their way
            demo.interrupt()
            code = await demo.finish()

            assert len(node.proxy.sent("start")) == 1  # no run 2
            assert [s.upstream["stop"] for s in node.proxy.sent("power_off")] == ["powered_off"]
            assert not node.proxy.sent("stop")  # the run was over: nothing to stop
            assert demo.err[-1] == "# power_off: powered_off"
            assert code in (0, 1), demo.err
            if code == 0:
                assert len(demo.out) == count, demo.err
                assert f"# run 1: {count} rows, all received" in demo.err
            else:
                assert (f"# incomplete: {count - len(demo.out)} of {count} rows of run 1 "
                        "never arrived") in demo.err

    asyncio.run(scenario())


def test_hold_on_a_node_older_than_adr_0018(tmp_path):
    """No count from the node: each run's rows received, and that the node gives none.

    It stops reading at the first quiet moment once the run is over, not after
    the tail timeout, 600 s here (docs/service-protocol.md, "Knowing you have
    every row"; ``RunReader._read_until_quiet`` in service/client_example.py,
    which the hold demo reads with). With a count it reads on until every row
    has arrived (README, "Getting every row").
    """
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py", strip=OLDER_THAN_ADR_0018) as node:
            demo = await hold_demo(node, "--samples", "1000", "--time", "1",
                                   settings={**FAST, "service.client_example.TAIL_TIMEOUT_S": 600.0})
            assert await demo.finish(timeout=30) == 0
            assert len(demo.out) > 0
            assert (f"# run 1: {len(demo.out)} rows received; the node gives no count "
                    "(older than ADR 0018)") in demo.err
            assert demo.err[-1] == "# power_off: powered_off"
            # Every row of the run, by the count the node keeps (the demo was not sent it).
            run = node.proxy.sent("start")[0].upstream["session_id"]
            assert len(demo.out) == counted(node, run)
            assert all("last_run" not in e.reply for e in node.proxy.sent("status"))

    asyncio.run(scenario())


def test_hold_on_a_node_older_than_adr_0020(tmp_path):
    """Its final ``power_off`` answered ``unknown_action``: one ``stop`` ends the session."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py", older_than_adr_0020=True) as node:
            demo = await hold_demo(node, "--samples", "1000", "--time", "1")
            assert await demo.finish() == 0
            run = node.proxy.sent("start")[0].upstream["session_id"]
            assert demo.err[-2:] == [f"# run 1: {counted(node, run)} rows, all received",
                                     "# stop: powered_off"]
            assert others(node) == ["power_only", "start", "power_off", "stop"]
            assert node.proxy.sent("power_off")[0].upstream["code"] == "unknown_action"
            assert node.hold_log() == ["start", {"hold": "ended"}]
            assert (await node.status())["state"] == "idle"

    asyncio.run(scenario())

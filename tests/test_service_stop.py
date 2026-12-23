"""The stop policy: drain until it stops progressing, then escalate (service/stopping.py).

Stopping an acquisition must not throw away what it has already measured, and
must still not hang forever on one that has stopped delivering. These scenarios
pin both ends, plus the process-group escalation that keeps a worker holding the
PPK2 from being orphaned.
"""

import asyncio
import os
import signal

import pytest

from service import stopping
from service_support import (
    CRASHING_HOLD,
    DEAF_HOLD,
    DEAF_MONITOR,
    DRAINING_MONITOR,
    FAKE_HOLD,
    LEAKY_MONITOR,
    READER_GONE_TEMPLATE,
    SECOND_ABORT_HOLD,
    SIGTERM_CLEANUP_TEMPLATE,
    STALLED_HOLD,
    STALLED_MONITOR,
    STARTING_MONITOR,
    STUBBORN_POWER_ONLY,
    assert_pid_gone,
    cmd,
    guarded_service,
    hold_log,
    make_service,
    proc_alive,
    read_pid,
    stop_then,
    wait_consumers,
)


async def _until_quiet(count, quiet: float = 0.3, timeout: float = 10) -> None:
    """Wait until ``count()`` has not changed for ``quiet`` s; fail after ``timeout`` s."""
    deadline = asyncio.get_event_loop().time() + timeout
    seen = count()
    while True:
        await asyncio.sleep(quiet)
        if count() == seen:
            return
        seen = count()
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError(f"rows still arriving after {timeout} s")


def _the_stopped_run(result) -> dict:
    """``last_run`` as ADR 0018 has it once the stop has replied: the run it ended, its rows."""
    return {"session_id": result["session_id"], "rows": result["reply"]["rows"]}


def _run_stop_scenario(tmp_path, source, monkeypatch, release=lambda: None, **overrides):
    """Start a stand-in acquisition, stop it, and return what the stop did.

    ``release`` is called once the stop is under way.
    """
    for name, value in overrides.items():
        monkeypatch.setattr(f"service.stopping.{name}", value)

    result = {}

    async def scenario():
        service = make_service(tmp_path, source, "stop_monitor.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            result["session_id"] = started["session_id"]
            # Wait until the stream is actually flowing before stopping.
            await asyncio.wait_for(reader.readline(), timeout=5)

            received = {"n": 1}

            async def drain_consumer():
                while True:
                    line = await reader.readline()
                    if not line:
                        return
                    received["n"] += 1

            consumer = asyncio.create_task(drain_consumer())
            began = asyncio.get_event_loop().time()
            result["reply"] = await stop_then(service, cr, cw, release)
            result["elapsed"] = asyncio.get_event_loop().time() - began
            result["received"] = received["n"]
            result["last_run"] = (await cmd(cr, cw, {"action": "status"}))["last_run"]
            # Every row the consumer gets in the end, once nothing more arrives.
            await _until_quiet(lambda: received["n"])
            consumer.cancel()
            result["received_total"] = received["n"]
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())
    return result


def test_stop_waits_for_a_drain_longer_than_the_no_progress_budget(tmp_path, monkeypatch):
    """A run still flushing is not cut off, however long the flush takes.

    Regression for the silent truncation: the escalation used to fire on a fixed
    wall-clock budget, so a long run was SIGTERM'd mid-flush and the discarded
    tail was still reported as {"status": "ok"}.
    """
    result = _run_stop_scenario(
        tmp_path, DRAINING_MONITOR, monkeypatch,
        GRACEFUL_STOP_TIMEOUT_S=1.0,   # shorter than the stand-in's 2.5 s drain
    )
    # The drained measurements reached the consumer, and the reply counts them.
    sent = int((tmp_path / "sent.txt").read_text())
    assert result["reply"] == {"status": "ok", "stop": "graceful", "rows": sent}
    # It really did wait for the drain rather than returning early.
    assert result["elapsed"] > 2.0
    assert result["received"] == sent
    assert result["received_total"] == sent
    assert result["last_run"] == _the_stopped_run(result)


def test_stop_escalates_when_nothing_is_being_flushed(tmp_path, monkeypatch):
    """An acquisition that stops delivering is escalated, and says so."""
    result = _run_stop_scenario(
        tmp_path, STALLED_MONITOR, monkeypatch,
        GRACEFUL_STOP_TIMEOUT_S=1.0,
        STOP_ESCALATION_TIMEOUT_S=1.0,
    )
    # SIGTERM is not handled by the stand-in, so it dies there.
    assert result["reply"]["stop"] == "terminated"
    assert result["reply"]["status"] == "ok"
    assert result["elapsed"] < 5.0
    # Cut short, still counted: the one row it delivered, all the consumer gets.
    assert result["reply"]["rows"] == result["received_total"] == 1
    assert result["last_run"] == _the_stopped_run(result)


@pytest.mark.parametrize("end, outcome", [
    ("sys.exit(0)", "graceful"), ("os.kill(os.getpid(), signal.SIGKILL)", "terminated"),
], ids=["complete", "killed"])
def test_a_stop_once_the_reader_has_ended_lets_the_run_drain(tmp_path, monkeypatch, end, outcome):
    """A timed run past its -t: process.pid names a reader already gone, rows still flow.

    There is nothing left to signal, and the run ends by itself: ``graceful`` if
    it is complete. One that failed, here killed by a signal the service did not
    send (a negative exit status), is not: ``terminated``, its rows delivered and
    counted all the same.
    """
    result = _run_stop_scenario(
        tmp_path, READER_GONE_TEMPLATE.replace("@MODE@", "drain") + end + "\n",
        monkeypatch, release=(tmp_path / "release-stop").touch,
    )
    assert not (tmp_path / "sigterm.txt").exists()
    sent = int((tmp_path / "sent.txt").read_text())
    assert result["reply"] == {"status": "ok", "stop": outcome, "rows": sent}
    assert result["received_total"] == sent
    assert result["last_run"] == _the_stopped_run(result)


def test_a_run_whose_reader_has_ended_is_still_escalated_without_progress(tmp_path, monkeypatch):
    """The same run, delivering nothing more: terminated, once its no-progress budget is spent."""
    result = _run_stop_scenario(
        tmp_path, READER_GONE_TEMPLATE.replace("@MODE@", "stall"), monkeypatch,
        GRACEFUL_STOP_TIMEOUT_S=1.0,
        STOP_ESCALATION_TIMEOUT_S=1.0,
    )
    assert result["reply"] == {"status": "ok", "stop": "terminated", "rows": 1}
    assert 1.0 <= result["elapsed"] < 5.0  # not at once, as without a process.pid
    assert (tmp_path / "sigterm.txt").read_text() == "SIGTERM\n"
    assert result["received_total"] == 1
    assert result["last_run"] == _the_stopped_run(result)


def test_stop_gives_up_at_the_ceiling(tmp_path, monkeypatch):
    """A run that trickles forever still cannot hold `stop` open indefinitely."""
    result = _run_stop_scenario(
        tmp_path, DRAINING_MONITOR, monkeypatch,
        GRACEFUL_STOP_TIMEOUT_S=1.0,
        GRACEFUL_STOP_MAX_S=0.5,       # below the stand-in's 2.5 s drain
        STOP_ESCALATION_TIMEOUT_S=1.0,
    )
    assert result["reply"]["stop"] in {"terminated", "killed"}
    assert result["elapsed"] < 5.0
    # Cut short at the ceiling, its delivered rows still counted, none beyond them.
    assert result["reply"]["rows"] == result["received_total"]
    # More than the row read before the stop (the consumer's count starts at 1):
    # the stand-in delivered through the half second before the ceiling.
    assert result["received_total"] > 1
    assert result["last_run"] == _the_stopped_run(result)


def test_stop_reaps_worker_group_on_hard_kill(tmp_path, monkeypatch):
    """A worker child that outlives the graceful window is reaped via the process
    group, not orphaned. Regression for the full-rate stop leak: the previous
    main-PID-only escalation left multiprocessing workers (one holding the PPK2)
    running after `stop`, while `status` already reported idle."""
    # Shorten the graceful window so the test reaches the group escalation fast.
    monkeypatch.setattr("service.stopping.GRACEFUL_STOP_TIMEOUT_S", 1.0)

    async def scenario():
        service = make_service(tmp_path, LEAKY_MONITOR, "leaky_monitor.py")
        await service.start_servers()
        child_pid = None
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {"samples": 1000}})
            assert started["status"] == "ok"

            child_pid = await read_pid(tmp_path / "child.pid")
            assert proc_alive(child_pid)  # worker is up before we stop

            stopped = await cmd(cr, cw, {"action": "stop"})
            assert stopped["status"] == "ok"
            assert service._proc.returncode is not None
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "idle"

            # The worker must be gone: the group kill reaped it. The old
            # main-PID-only path would leave it orphaned and still running.
            await assert_pid_gone(child_pid)
            cw.close()
        finally:
            if child_pid is not None:
                try:
                    os.killpg(os.getpgid(child_pid), signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
            await service.aclose()

    asyncio.run(scenario())


def test_stop_kills_a_group_deaf_to_sigterm(tmp_path, monkeypatch):
    """The last step: SIGKILL to the whole group, its worker included, and the reply says so.

    A worker left running would keep the PPK2 while `status` reports idle.
    """
    monkeypatch.setattr("service.stopping.GRACEFUL_STOP_TIMEOUT_S", 1.0)
    monkeypatch.setattr("service.stopping.STOP_ESCALATION_TIMEOUT_S", 1.0)

    async def scenario():
        service = make_service(tmp_path, DEAF_MONITOR, "deaf_monitor.py")
        await service.start_servers()
        child_pid = None
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            child_pid = await read_pid(tmp_path / "child.pid")
            pid = await read_pid(tmp_path / "process.pid")

            assert await cmd(cr, cw, {"action": "stop"}) == {"status": "ok", "stop": "killed",
                                                              "rows": 5}
            status = await cmd(cr, cw, {"action": "status"})
            assert status["state"] == "idle"
            assert status["last_run"] == {"session_id": started["session_id"], "rows": 5}
            await assert_pid_gone(pid)
            await assert_pid_gone(child_pid)
            cw.close()
        finally:
            if child_pid is not None:
                try:
                    os.killpg(os.getpgid(child_pid), signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("start, mode, end, reply", [
    ("start", "starting", "stop", {"stop": "terminated", "rows": 1}),
    ("start", "deaf", "stop", {"stop": "terminated", "rows": 1}),
    ("power_only", "starting", "power_off", {"stop": "powered_off"}),
    ("power_only", "deaf", "power_off", {"stop": "terminated"}),
], ids=["run-without-pid", "run-deaf-to-the-stop", "hold-without-pid", "hold-deaf-to-the-stop"])
def test_a_worker_cleans_up_after_the_services_sigterm(tmp_path, monkeypatch, start, mode, end,
                                                       reply):
    """monitor.py dies at once of the service's SIGTERM; its worker still ends its own way.

    The timestamp sender releases its GPIO pin on that SIGTERM, which takes a
    moment. Only a session killed from outside has its workers killed: the
    service's own SIGTERM is no reason to SIGKILL them behind it.
    """
    if mode == "deaf":
        monkeypatch.setattr("service.stopping.GRACEFUL_STOP_TIMEOUT_S", 0.5)
        monkeypatch.setattr("service.stopping.POWER_ONLY_STOP_TIMEOUT_S", 0.5)

    async def scenario():
        async with guarded_service(tmp_path, SIGTERM_CLEANUP_TEMPLATE.replace("@MODE@", mode)) \
                as service:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            assert (await cmd(cr, cw, {"action": start, "params": {}}))["status"] == "ok"
            worker = await read_pid(tmp_path / "worker.pid")
            if start == "start":
                await asyncio.wait_for(reader.readline(), timeout=5)
            elif mode == "deaf":
                await read_pid(tmp_path / "process.pid")
            assert not (tmp_path / "cleaned.txt").exists()

            assert await cmd(cr, cw, {"action": end}) == {"status": "ok", **reply}
            assert service._proc.returncode == -signal.SIGTERM
            await assert_pid_gone(worker)
            assert (tmp_path / "cleaned.txt").exists(), "the worker was killed during its clean-up"
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "idle"
            for w in (writer, cw):
                w.close()

    asyncio.run(asyncio.wait_for(scenario(), timeout=60))


def test_a_stop_before_process_pid_reports_terminated(tmp_path):
    """A stop while the acquisition is still starting cuts it short, and says so.

    Without a PID to signal, the stop terminates the session's group at once:
    nothing is drained, so the reply is not "graceful" (ADR 0014 A4).
    """

    async def scenario():
        service = make_service(tmp_path, STARTING_MONITOR, "starting_monitor.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            pid = await read_pid(tmp_path / "started.pid")

            began = asyncio.get_event_loop().time()
            stopped = await cmd(cr, cw, {"action": "stop"})
            assert stopped == {"status": "ok", "stop": "terminated", "rows": 0}
            assert asyncio.get_event_loop().time() - began < 5.0
            # It ended with no row, and is the last run all the same.
            assert (await cmd(cr, cw, {"action": "status"}))["last_run"] == {
                "session_id": started["session_id"], "rows": 0}
            await assert_pid_gone(pid)
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_a_power_only_powered_off_before_process_pid_reports_powered_off(tmp_path):
    """Still opening its unit, it has no PID to signal either: its group is terminated.

    It has no measurements to lose, so the ``power_off`` reply stays
    "powered_off" (ADR 0014 A4, ADR 0020).
    """

    async def scenario():
        service = make_service(tmp_path, STARTING_MONITOR, "starting_monitor.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"
            pid = await read_pid(tmp_path / "started.pid")

            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "powered_off"}
            await assert_pid_gone(pid)
            assert (await cmd(cr, cw, {"action": "status"}))["state"] == "idle"
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_power_only_power_off_escalates_when_the_signal_is_ignored(tmp_path, monkeypatch):
    """A power-only session that will not exit is forced, and says so.

    Its ``power_off`` is bounded by its own budget: there is no stream to
    observe, so the acquisition drain heuristic would never see progress here.
    The forced outcomes are those of the former power-only ``stop`` (ADR 0020).
    """
    monkeypatch.setattr("service.stopping.POWER_ONLY_STOP_TIMEOUT_S", 1.0)
    monkeypatch.setattr("service.stopping.STOP_ESCALATION_TIMEOUT_S", 1.0)

    async def scenario():
        service = make_service(tmp_path, STUBBORN_POWER_ONLY, "stubborn_power_only.py")
        await service.start_servers()
        try:
            cr, cw = await asyncio.open_connection(*service.control_addr)
            assert (await cmd(cr, cw, {"action": "power_only", "params": {}}))["status"] == "ok"
            pid = await read_pid(tmp_path / "process.pid")

            began = asyncio.get_event_loop().time()
            stopped = await cmd(cr, cw, {"action": "power_off"})
            elapsed = asyncio.get_event_loop().time() - began

            assert stopped["status"] == "ok"
            assert stopped["stop"] in {"terminated", "killed"}
            # Bounded by POWER_ONLY_STOP_TIMEOUT_S, not by the acquisition drain.
            assert elapsed < 5.0
            # It ended no acquisition: no rows in the reply, no run in status (ADR 0018).
            assert "rows" not in stopped
            status = await cmd(cr, cw, {"action": "status"})
            assert (status["state"], status["hold"], status["last_run"]) == ("idle", None, None)
            await assert_pid_gone(pid)
            assert await cmd(cr, cw, {"action": "power_off"}) == {"status": "ok",
                                                                  "stop": "already_off"}
            cw.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("content", [
    "4242", "4242\n", "4242\nacquisition\n", "4242\npower_only\n", "4242\nhold\n",
], ids=["bare", "bare-newline", "acquisition", "power-only", "hold"])
def test_signal_reader_signals_the_pid_on_the_first_line(tmp_path, monkeypatch, content):
    """SIGALRM to the file's first line, a bare PID (an older monitor.py) or one
    followed by its process's kind (ADR 0020)."""
    sent = []
    monkeypatch.setattr(stopping.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    pid_file = tmp_path / "process.pid"
    pid_file.write_text(content)
    assert stopping.signal_reader(pid_file) is True
    assert sent == [(4242, signal.SIGALRM)]
    assert pid_file.read_text() == content  # the service removes it once the session is over


@pytest.mark.parametrize("content", [None, "", "\nhold\n", "hold\n4242\n", "42x\nhold\n"],
                         ids=["missing", "empty", "no-pid", "kind-first", "not-a-number"])
def test_signal_reader_signals_nothing_without_a_pid(tmp_path, monkeypatch, content):
    """No PID to read: False, nothing sent (the service then terminates the group)."""
    sent = []
    monkeypatch.setattr(stopping.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    pid_file = tmp_path / "process.pid"
    if content is not None:
        pid_file.write_text(content)
    assert stopping.signal_reader(pid_file) is False
    assert sent == []


@pytest.mark.parametrize("kind", ["acquisition", "power_only", "hold"])
def test_signal_reader_takes_a_process_gone_as_signalled(tmp_path, monkeypatch, kind):
    """It has ended already: nothing to signal, and no reason to terminate its group."""
    def gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(stopping.os, "kill", gone)
    pid_file = tmp_path / "process.pid"
    pid_file.write_text(f"4242\n{kind}\n")
    assert stopping.signal_reader(pid_file) is True


def test_stopping_an_idle_service_is_a_no_op(tmp_path):
    """aclose() on a service that never ran must not signal anything."""
    async def scenario():
        service = make_service(tmp_path, FAKE_HOLD, "unused.py")
        await service.start_servers()
        assert await service._stop_session() == "idle"
        await service.aclose()

    asyncio.run(scenario())


def _stop_inside_a_hold(tmp_path, source):
    """Start an acquisition inside a hold stand-in, stop it; return the reply, the state, the hold."""
    result = {}

    async def scenario():
        service = make_service(tmp_path, source, "stop_hold.py")
        await service.start_servers()
        try:
            reader, writer = await asyncio.open_connection(*service.data_addr)
            await wait_consumers(service, 1)
            cr, cw = await asyncio.open_connection(*service.control_addr)
            await cmd(cr, cw, {"action": "power_only", "params": {}})
            result["pid"] = await read_pid(tmp_path / "process.pid")
            started = await cmd(cr, cw, {"action": "start", "params": {}})
            assert started["status"] == "ok"
            result["session_id"] = started["session_id"]
            await asyncio.wait_for(reader.readline(), timeout=5)
            result["reply"] = await cmd(cr, cw, {"action": "stop"})
            status = await cmd(cr, cw, {"action": "status"})
            result["state"] = status["state"]
            result["last_run"] = status["last_run"]
            # Every row the reply counts reached the consumer (ADR 0018).
            result["received"] = 1
            while True:
                try:
                    await asyncio.wait_for(reader.readline(), timeout=0.3)
                except asyncio.TimeoutError:
                    break
                result["received"] += 1
            result["alive"] = proc_alive(result["pid"])
            for w in (writer, cw):
                w.close()
        finally:
            await service.aclose()

    asyncio.run(scenario())
    return result


def test_a_stuck_acquisition_inside_a_hold_is_aborted_and_the_hold_kept(tmp_path, monkeypatch):
    """Escalating must not cost the DUT its power: the hold aborts the run (ADR 0014)."""
    monkeypatch.setattr("service.stopping.GRACEFUL_STOP_TIMEOUT_S", 0.5)
    monkeypatch.setattr("service.stopping.STOP_ESCALATION_TIMEOUT_S", 1.0)
    result = _stop_inside_a_hold(tmp_path, STALLED_HOLD)
    assert result["reply"] == {"status": "ok", "stop": "terminated", "rows": result["received"]}
    assert result["last_run"] == _the_stopped_run(result)
    assert (result["state"], result["alive"]) == ("powering", True)
    assert {"abort": True} in hold_log(tmp_path)


def test_a_hold_deaf_to_the_abort_is_killed(tmp_path, monkeypatch):
    """Only then is the DUT's power lost: the hold's process group is killed."""
    monkeypatch.setattr("service.stopping.GRACEFUL_STOP_TIMEOUT_S", 0.5)
    monkeypatch.setattr("service.stopping.STOP_ESCALATION_TIMEOUT_S", 0.5)
    result = _stop_inside_a_hold(tmp_path, DEAF_HOLD)
    assert result["reply"] == {"status": "ok", "stop": "killed", "rows": result["received"]}
    assert result["last_run"] == _the_stopped_run(result)
    assert (result["state"], result["alive"]) == ("idle", False)


def test_a_run_deaf_to_the_first_abort_ends_on_the_second_and_the_hold_is_kept(tmp_path, monkeypatch):
    """monitor.py's second abort kills the run's workers: the DUT keeps its power (ADR 0014)."""
    monkeypatch.setattr("service.stopping.GRACEFUL_STOP_TIMEOUT_S", 0.5)
    monkeypatch.setattr("service.stopping.STOP_ESCALATION_TIMEOUT_S", 1.0)
    result = _stop_inside_a_hold(tmp_path, SECOND_ABORT_HOLD)
    assert result["reply"] == {"status": "ok", "stop": "killed", "rows": result["received"]}
    assert result["last_run"] == _the_stopped_run(result)
    assert (result["state"], result["alive"]) == ("powering", True)
    assert [entry.get("cmd", entry) for entry in hold_log(tmp_path)] == [
        "start", "stop", {"abort": "ignored"}, {"abort": True}, {"hold": "ended"}]


def test_a_hold_lost_during_the_stop_reports_terminated(tmp_path):
    """It died before reporting the run's end: the tail was not drained, and the node is idle."""
    result = _stop_inside_a_hold(tmp_path, CRASHING_HOLD)
    assert result["reply"] == {"status": "ok", "stop": "terminated", "rows": result["received"]}
    assert result["last_run"] == _the_stopped_run(result)
    assert (result["state"], result["alive"]) == ("idle", False)

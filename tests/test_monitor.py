"""Unit tests for command-line parsing and configuration in monitor.py.

These run without hardware: process_arguments accepts an injected argv and
returns a Config dataclass, so parsing, validation and the PPS/PTP fallback can
be checked directly.

The PPK2 open path (detection, open, calibration, stty) moved from monitor.py to
drivers/ppk2_adapter.py (ADR 0013 S3); it is tested in test_ppk2_adapter.py,
with the adapter's Driver and Device.
"""

import dataclasses
import fcntl
import io
import logging
import multiprocessing
import os
import re
import select
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
from contextlib import contextmanager, suppress
from multiprocessing.reduction import ForkingPickler
from pathlib import Path
from queue import Empty
from types import SimpleNamespace

import pytest

import monitor
from drivers import ppk2_adapter, registry
from drivers.base import DeviceInfo, DeviceSettings
from drivers.errors import DeviceInitError
from signal_support import terminal_signals


class RecordingDevice:
    """Stand-in for the drivers.base.Device main() opens; records the parent's calls."""

    def __init__(self, calls=None):
        self.calls = [] if calls is None else calls

    def power_on(self):
        self.calls.append("power_on")

    def power_off(self):
        self.calls.append("power_off")

    def start(self):
        self.calls.append("start")

    def stop(self):
        self.calls.append("stop")


class FakeProcess:
    """Stand-in for a worker process; records its start and joins under its target's name.

    The teardown finds it ended, through its sentinel (``workers_ended``) and
    its exit code, but a collector, which ends once the ``None`` is queued. One
    not ``alive`` ended before; one ``ending`` has just ended: its sentinel is
    ready, and ``is_alive()`` does not say so yet.
    """

    def __init__(self, calls, target, args=(), alive=True, ending=False):
        self.calls = calls
        self.name = target.__name__
        self.args = args
        self.pid = 4242
        self.alive = alive
        self.ending = ending
        self.sentinel = self  # what workers_ended's wait looks at
        self.exitcode = 0

    @property
    def ended(self):
        return (not self.alive or self.ending or not self.name.startswith("data_collector")
                or ("put", None) in self.calls)

    def start(self):
        self.calls.append(("start", self.name))

    def join(self, timeout=None):
        self.calls.append(("join", self.name))

    def terminate(self):
        self.calls.append(("terminate", self.name))

    def is_alive(self):
        return self.alive


class StartedWorker(FakeProcess):
    """A worker as the Process API shows it once started: no exit code until a SIGTERM ends it.

    It loses its first ``lost`` SIGTERMs, as a worker still being forked from a
    hold loses one (ADR 0014 A4); once ended, it ignores any other, as
    ``Popen.terminate`` does. A worker that ``exits`` does so by itself right
    after its start, with that code. One whose start failed was never started:
    terminating or joining it raises, as the Process API does. A wait without
    a timeout on a worker that never exits raises instead of hanging, and so
    does a release that keeps signalling or waiting.
    """

    MAX_CALLS = 50

    def __init__(self, calls, target, args=(), lost=0, exits=None, start_error=None):
        super().__init__(calls, target, args)
        self.lost = lost
        self.exits = exits
        self.start_error = start_error
        self.started = False
        self.exitcode = None
        self.terminates = 0
        self.waits = []

    def start(self):
        super().start()
        if self.start_error is not None:
            raise self.start_error
        self.started = True
        if self.exits is not None:
            self.exitcode = self.exits

    def terminate(self):
        super().terminate()
        assert self.started, f"{self.name} was never started"
        self.terminates += 1
        assert self.terminates <= self.MAX_CALLS, f"{self.name}: SIGTERM sent without end"
        if self.exitcode is None:
            if self.lost:
                self.lost -= 1
            else:
                self.exitcode = -signal.SIGTERM

    def join(self, timeout=None):
        super().join(timeout)
        assert self.started, f"{self.name} was never started"
        self.waits.append(timeout)
        assert len(self.waits) <= self.MAX_CALLS, f"{self.name}: waited on without end"
        assert timeout is not None or self.exitcode is not None, (
            f"join() on {self.name}, which never exits: it would wait forever")

    def is_alive(self):
        return self.started and self.exitcode is None


@pytest.fixture
def workers_ended(monkeypatch):
    """The teardown's wait on the workers' sentinels returns at once, with those that have ended."""
    def wait(sentinels, timeout=None):
        ready = [worker for worker in sentinels if worker.ended]
        assert ready or timeout is not None, "a wait on live workers alone would never end"
        return ready

    monkeypatch.setattr(monitor, "wait", wait)


class TestProcessArgumentsDefaults:
    def test_defaults(self, monkeypatch):
        # Force the PPS/PTP stack as available so the default is deterministic
        # regardless of whether gpiozero is installed on the test machine.
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        config = monitor.process_arguments([])
        # -v and -m stay unset: their defaults are the driver's (device_settings,
        # tested in test_runtime_selection.py).
        assert config == monitor.Config(
            time=None,
            file=None,
            voltage=None,
            samples=100000,
            mode=None,
            ppsptp=True,
            stop=False,
            power_off=False,
            output_addr=None,
            power_only=False,
            hold=False,
            driver="ppk2",
            device=None,
            list_drivers=False,
            check=False,
            pico_range_mv=None,
            pico_shunt_ohm=None,
            pico_gain=None,
        )

    def test_all_arguments_parsed(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        config = monitor.process_arguments(
            ["-t", "30", "-m", "ampere_meter", "-f", "out.csv", "-v", "3300", "-s", "50000"]
        )
        assert (config.time, config.mode, config.file, config.voltage, config.samples) == (
            30,
            "ampere_meter",
            "out.csv",
            3300,
            50000,
        )

    def test_pico_options_parsed(self):
        config = monitor.process_arguments(
            ["--pico-range-mv", "2000", "--pico-shunt-ohm", "0.025", "--pico-gain", "12"])
        assert (config.pico_range_mv, config.pico_shunt_ohm, config.pico_gain) == (2000, 0.025, 12.0)


class TestPpsPtpResolution:
    def test_pps_ptp_enabled_by_default(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        assert monitor.process_arguments([]).ppsptp is True

    def test_no_pps_ptp_flag_disables_ppsptp(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        config = monitor.process_arguments(["--no-pps-ptp"])
        assert config.ppsptp is False

    def test_ppsptp_forced_off_when_unavailable(self, monkeypatch):
        # Without the PPS/PTP stack, ppsptp must fall back to False even though
        # --no-pps-ptp was not passed.
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", False)
        config = monitor.process_arguments([])
        assert config.ppsptp is False

    def test_stop_flag(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        config = monitor.process_arguments(["--stop"])
        assert (config.stop, config.power_off) == (True, False)

    def test_power_off_flag(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        config = monitor.process_arguments(["--power-off"])
        assert (config.power_off, config.stop) == (True, False)

    @pytest.mark.parametrize("other", ["--stop", "-stop", "--list-drivers", "--check"])
    def test_power_off_is_one_action_among_the_others(self, other):
        # One action per invocation: argparse refuses two (exit status 2).
        with pytest.raises(SystemExit) as exc:
            monitor.process_arguments(["--power-off", other])
        assert exc.value.code == 2

    def test_power_off_comes_right_after_stop_in_config(self):
        names = [field.name for field in dataclasses.fields(monitor.Config)]
        assert names[names.index("stop") + 1] == "power_off"


class TestValidation:
    @pytest.mark.parametrize("samples", ["0", "100001", "-5"])
    def test_samples_out_of_range_exits(self, samples):
        with pytest.raises(SystemExit):
            monitor.process_arguments(["-s", samples])

    def test_invalid_mode_exits(self):
        with pytest.raises(SystemExit):
            monitor.process_arguments(["-m", "not_a_mode"])

    # The -v range is the driver's: checked against its capabilities in
    # test_runtime_selection.py.


class TestOutputAddr:
    def test_default_is_none(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        assert monitor.process_arguments([]).output_addr is None

    def test_parses_host_and_port(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        config = monitor.process_arguments(["--output-addr", "127.0.0.1:9001"])
        assert config.output_addr == ("127.0.0.1", 9001)

    def test_mutually_exclusive_with_file(self):
        with pytest.raises(SystemExit):
            monitor.process_arguments(["--output-addr", "127.0.0.1:9001", "-f", "out.csv"])

    @pytest.mark.parametrize("addr", ["9001", "host:", ":9001", "host:notaport"])
    def test_malformed_addr_exits(self, addr):
        with pytest.raises(SystemExit):
            monitor.process_arguments(["--output-addr", addr])


class TestPowerOnly:
    def test_flag_sets_power_only(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        assert monitor.process_arguments(["--power-only"]).power_only is True

    def test_short_flag(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        assert monitor.process_arguments(["-P"]).power_only is True

    @pytest.mark.parametrize(
        "extra",
        [["-f", "out.csv"], ["--output-addr", "127.0.0.1:9001"], ["-t", "10"]],
    )
    def test_rejects_acquisition_options(self, extra):
        # --power-only produces no output; combining it with acquisition options
        # must fail loudly instead of silently acquiring nothing.
        with pytest.raises(SystemExit):
            monitor.process_arguments(["--power-only", *extra])

    def test_hold_flag(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        config = monitor.process_arguments(["--hold"])
        assert (config.hold, config.power_only) == (True, False)

    @pytest.mark.parametrize(
        "extra",
        [["-f", "out.csv"], ["--output-addr", "127.0.0.1:9001"], ["-t", "10"], ["-P"]],
    )
    def test_hold_rejects_acquisition_options_and_power_only(self, extra):
        # Its acquisitions bring their own options, one command each (ADR 0014).
        with pytest.raises(SystemExit):
            monitor.process_arguments(["--hold", *extra])

    @pytest.mark.parametrize("mode", ["--power-only", "-P", "--hold"])
    def test_a_time_is_refused_naming_what_ends_the_mode(self, mode, caplog):
        # These modes end on Ctrl-C or --power-off, not on --stop (ADR 0020).
        shown = "--hold" if mode == "--hold" else "--power-only"
        with caplog.at_level(logging.ERROR, logger="Monitor"), pytest.raises(SystemExit) as exc:
            monitor.process_arguments([mode, "-t", "10"])
        assert exc.value.code == 1
        assert [(r.name, r.getMessage()) for r in caplog.records] == [
            ("Monitor", f"Error: {shown} runs until Ctrl-C or --power-off; "
                        "-t/--time cannot be used with it.")]

    def test_power_loop_runs_until_signal_and_cleans_up(self, monkeypatch, tmp_path, caplog):
        # The loop must wait (DUT stays powered) until a stop signal, then
        # power the DUT off and remove the PID file. The DUT-power switch alone
        # controls the current path: no measuring calls are expected.
        import os
        import threading

        pid_file = tmp_path / "process.pid"
        monkeypatch.setattr(monitor, "PID_FILE", str(pid_file))
        device = RecordingDevice()

        observed = {}

        def stop_it():
            # Sampled while the loop is still running: the PID file only exists
            # for the lifetime of the session, so "was it written" cannot be
            # answered after the fact -- and the cleanup assertion below passes
            # just as happily if it was never written at all.
            observed["exists"] = pid_file.exists()
            observed["pid"] = pid_file.read_text() if observed["exists"] else None
            os.kill(os.getpid(), signal.SIGALRM)

        saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)}
        timer = threading.Timer(0.2, stop_it)
        timer.start()
        try:
            with caplog.at_level(logging.INFO, logger="Monitor"):
                monitor.power_dut_until_stopped(device, "ppk2")
        finally:
            timer.cancel()
            for sig, handler in saved.items():
                signal.signal(sig, handler)

        # --power-off and the concurrent-acquisition guard both find the session
        # through this file; without it the DUT stays powered with no way back.
        # Its kind on the next line: --stop refuses it (ADR 0020).
        assert observed["exists"], "no PID file while the DUT was powered"
        assert observed["pid"] == f"{os.getpid()}\npower_only\n"
        assert device.calls == ["power_off"]
        assert not pid_file.exists()  # PID file cleaned up
        assert ("Monitor", "turning off ppk2...") in [(r.name, r.getMessage()) for r in caplog.records]


class TestLoggingFlags:
    """`-d` must win over `-V`, whatever order they are given in.

    Regression: the flags used to configure logging with one basicConfig call
    each. The second is a no-op once the root logger has a handler, so `-V -d`
    silently settled on INFO and every debug log of the run was lost.
    """

    @pytest.fixture
    def basic_config_calls(self, monkeypatch):
        """Record every logging.basicConfig call the parsing makes.

        Observed at the call rather than on the root logger: pytest keeps its own
        capture handler installed there, which is exactly the condition that made
        a second basicConfig a silent no-op in the first place.
        """
        calls = []
        monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: calls.append(kwargs))
        return calls

    @pytest.mark.parametrize("argv", [["-V", "-d"], ["-d", "-V"]])
    def test_debug_wins_over_verbose(self, monkeypatch, basic_config_calls, argv):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        monitor.process_arguments(argv)
        # Exactly one call, at DEBUG: a second one would be ignored, and if it
        # were the INFO one that landed first the debug logs would be lost.
        assert basic_config_calls == [{"level": logging.DEBUG}]

    def test_verbose_alone_selects_info(self, monkeypatch, basic_config_calls):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        monitor.process_arguments(["-V"])
        assert basic_config_calls == [{"level": logging.INFO}]

    def test_no_flag_leaves_logging_unconfigured(self, monkeypatch, basic_config_calls):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        monitor.process_arguments([])
        assert basic_config_calls == []


class TestConfigDataclass:
    def test_config_is_frozen(self, monkeypatch):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        config = monitor.process_arguments([])
        with pytest.raises(dataclasses.FrozenInstanceError):
            config.voltage = 1000


class TestWorkerStartMethod:
    """The workers receive the open PPK2, so they must inherit its file descriptor."""

    def test_context_forks(self):
        # Not the interpreter default: Python 3.14 made "forkserver" the POSIX
        # default, which pickles the device and leaves the child with a
        # descriptor owned by something else (OSError 25 on the first read).
        assert monitor.MP_CONTEXT.get_start_method() == "fork"


@pytest.fixture
def pid_file(monkeypatch, tmp_path):
    """process.pid where --stop and --power-off look for it."""
    path = tmp_path / "process.pid"
    monkeypatch.setattr(monitor, "PID_FILE", str(path))
    return path


@pytest.fixture
def signals_sent(monkeypatch):
    """The signals sent, recorded instead."""
    sent = []
    monkeypatch.setattr(monitor.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    return sent


@pytest.fixture
def process_gone(monkeypatch):
    def gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(monitor.os, "kill", gone)


def _exit_code(action, caplog) -> tuple[int, list[tuple[int, str]]]:
    """Run ``action`` (it exits); its exit status and what it logged, by level."""
    with caplog.at_level(logging.INFO, logger="Monitor"), pytest.raises(SystemExit) as exc:
        action()
    return exc.value.code, [(r.levelno, r.getMessage()) for r in caplog.records]


class TestStopProcess:
    """--stop ends only an acquisition (ADR 0020)."""

    def test_exits_when_no_pid_file(self, pid_file, signals_sent, caplog):
        code, _ = _exit_code(monitor.stop_process, caplog)
        assert (code, signals_sent) == (1, [])

    def test_signals_process_and_removes_pid_file(self, pid_file, signals_sent, caplog):
        pid_file.write_text("12345\nacquisition\n")

        code, logged = _exit_code(monitor.stop_process, caplog)

        assert code == 0
        assert signals_sent == [(12345, signal.SIGALRM)]
        assert not pid_file.exists()  # PID file cleaned up
        assert [level for level, _ in logged if level >= logging.ERROR] == []

    def test_handles_already_dead_process(self, pid_file, process_gone, caplog):
        pid_file.write_text("999999\nacquisition\n")

        code, logged = _exit_code(monitor.stop_process, caplog)

        assert code == 0
        assert not pid_file.exists()  # still cleaned up even if the process was gone
        assert [level for level, _ in logged if level >= logging.ERROR] == [logging.ERROR]

    @pytest.mark.parametrize("content", ["12345\npower_only\n", "12345\nhold\n", "12345\n", "12345"],
                             ids=["power-only", "hold", "bare-pid", "bare-pid-no-newline"])
    def test_refuses_a_process_that_may_hold_the_dut_power(self, pid_file, signals_sent, caplog,
                                                           content):
        # A --power-only or --hold process, or one whose kind is not recorded
        # (an older monitor.py's): it may hold the DUT power, which --stop must
        # never cut. Nothing is signalled, the file stays, --power-off is named.
        pid_file.write_text(content)

        code, logged = _exit_code(monitor.stop_process, caplog)

        assert code == 1
        assert signals_sent == []
        assert pid_file.read_text() == content
        errors = [message for level, message in logged if level >= logging.ERROR]
        assert len(errors) == 1 and "--power-off" in errors[0]


class TestPowerOffProcess:
    """--power-off ends only a process that holds the DUT power (ADR 0020)."""

    @pytest.mark.parametrize("content", ["12345\npower_only\n", "12345\nhold\n", "12345\n", "12345"],
                             ids=["power-only", "hold", "bare-pid", "bare-pid-no-newline"])
    def test_signals_it_and_removes_the_pid_file(self, pid_file, signals_sent, caplog, content):
        pid_file.write_text(content)

        code, logged = _exit_code(monitor.power_off_process, caplog)

        assert code == 0
        assert signals_sent == [(12345, signal.SIGALRM)]
        assert not pid_file.exists()
        assert [level for level, _ in logged if level >= logging.ERROR] == []

    def test_handles_a_process_already_gone(self, pid_file, process_gone, caplog):
        pid_file.write_text("999999\nhold\n")

        code, logged = _exit_code(monitor.power_off_process, caplog)

        assert code == 0
        assert not pid_file.exists()
        assert [level for level, _ in logged if level >= logging.ERROR] == [logging.ERROR]

    def test_refuses_an_acquisition(self, pid_file, signals_sent, caplog):
        pid_file.write_text("12345\nacquisition\n")

        code, logged = _exit_code(monitor.power_off_process, caplog)

        assert code == 1
        assert signals_sent == []
        assert pid_file.read_text() == "12345\nacquisition\n"
        errors = [message for level, message in logged if level >= logging.ERROR]
        assert len(errors) == 1 and "--stop" in errors[0]

    def test_nothing_to_power_off_is_no_error(self, pid_file, signals_sent, caplog):
        code, logged = _exit_code(monitor.power_off_process, caplog)
        assert (code, signals_sent) == (0, [])
        assert not pid_file.exists()
        assert [level for level, _ in logged if level >= logging.ERROR] == []

    def test_main_powers_off_without_opening_a_unit(self, pid_file, signals_sent, monkeypatch):
        def open_device(config):
            raise AssertionError("--power-off opened a unit")

        monkeypatch.setattr(monitor, "open_device", open_device)
        pid_file.write_text("12345\nhold\n")
        with pytest.raises(SystemExit) as exc:
            monitor.main(["--power-off"])
        assert exc.value.code == 0
        assert signals_sent == [(12345, signal.SIGALRM)]
        # With nothing left to power off, again: exit 0, still no unit opened.
        with pytest.raises(SystemExit) as exc:
            monitor.main(["--power-off"])
        assert exc.value.code == 0
        assert signals_sent == [(12345, signal.SIGALRM)]


@pytest.mark.parametrize("left", [None, "4242\nacquisition\n"], ids=["removed", "taken-over"])
@pytest.mark.parametrize("action, kind", [(monitor.stop_process, "acquisition"),
                                          (monitor.power_off_process, "hold")],
                         ids=["stop", "power-off"])
def test_a_process_that_removes_its_pid_file_first_fails_neither(monkeypatch, pid_file, caplog,
                                                                 action, kind, left):
    """The process signalled ends, and removes its file, before --stop or --power-off does;
    a file another process has written there since is not theirs to remove."""
    pid_file.write_text(f"12345\n{kind}\n")

    def ends_at_once(pid, sig):
        pid_file.unlink()
        if left is not None:
            pid_file.write_text(left)

    monkeypatch.setattr(monitor.os, "kill", ends_at_once)
    code, logged = _exit_code(action, caplog)

    assert code == 0
    assert [level for level, _ in logged if level >= logging.ERROR] == []
    assert (pid_file.read_text() if pid_file.exists() else None) == left


@pytest.mark.usefixtures("workers_ended")
class TestDriverRouting:
    """monitor.py reaches the hardware through drivers/ only (ADR 0013 S3).

    The PPK2 must receive the same commands in the same order as when
    monitor.py drove PPK2_API itself.
    """

    CONFIG = monitor.Config(time=10, file=None, voltage=3300, samples=100, mode="ampere_meter",
                            ppsptp=False, stop=False, power_off=False, output_addr=None,
                            power_only=False,
                            hold=False, driver="ppk2", device=None, list_drivers=False, check=False,
                            pico_range_mv=None, pico_shunt_ohm=None, pico_gain=None)

    def test_main_opens_the_default_driver_with_the_run_settings(self, monkeypatch, tmp_path):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        monkeypatch.setattr(monitor, "PID_FILE", str(tmp_path / "process.pid"))
        monkeypatch.setattr(sys, "argv", ["monitor.py", "--power-only", "-v", "3300"])
        calls = []
        device = RecordingDevice(calls)
        info = DeviceInfo(driver="ppk2", model="PPK2", serial="E6F6FC62", location="/dev/ttyACM0")

        class Driver:
            name = "ppk2"
            capabilities = ppk2_adapter.DRIVER.capabilities

            def detect(self):
                calls.append("detect")
                return [info]

            def open(self, unit, settings):
                calls.append(("open", unit, settings))
                return device

        def load_driver(name):
            calls.append(("load_driver", name))
            return Driver()

        monkeypatch.setattr(registry, "load_driver", load_driver)
        monkeypatch.setattr(monitor, "power_dut_until_stopped",
                            lambda d, driver: calls.append(("power_only", d, driver)))
        monitor.main()
        # DUT power comes after the mode and voltage are applied, as before.
        assert calls == [
            ("load_driver", "ppk2"),
            "detect",
            ("open", info, DeviceSettings(mode="ampere_meter", source_voltage_mv=3300)),
            "power_on",
            ("power_only", device, "ppk2"),
        ]

    def test_main_holds_with_the_serial_of_the_unit_it_opened(self, monkeypatch, tmp_path):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        monkeypatch.setattr(monitor, "PID_FILE", str(tmp_path / "process.pid"))
        calls = []
        device = RecordingDevice(calls)
        info = DeviceInfo(driver="ppk2", model="PPK2", serial="E6F6FC62", location="/dev/ttyACM0")
        monkeypatch.setattr(monitor, "open_device", lambda config: (info, device))
        monkeypatch.setattr(monitor, "hold_until_ended",
                            lambda config, d, serial: calls.append(("hold", d, serial, config.hold)))
        monitor.main(["--hold", "-v", "3300"])
        assert calls == ["power_on", ("hold", device, "E6F6FC62", True)]

    @pytest.mark.parametrize("options, pid_file", [
        ({}, []),
        ({"write_pid": True}, [("pid file", 4242, "acquisition")]),
    ], ids=["no-pid-file", "pid-file"])
    def test_the_device_starts_between_the_collector_and_the_reader(self, monkeypatch, options,
                                                                    pid_file):
        # The PID file, if asked for, names the reader once it runs.
        calls = []
        monkeypatch.setattr(monitor, "_write_pid_file",
                            lambda pid, kind: calls.append(("pid file", pid, kind)))
        device = RecordingDevice(calls)

        class Context:
            def Process(self, target, args=()):
                return FakeProcess(calls, target, args)

            Pipe = staticmethod(multiprocessing.Pipe)

        monkeypatch.setattr(monitor, "MP_CONTEXT", Context())
        workers = monitor.start_workers(self.CONFIG, device, q=None, **options)
        assert calls == [("start", "data_collector_noptp"), "start",
                         ("start", "read_until_stopped"), *pid_file]
        # Both workers take the Device itself (ADR 0013 S4).
        assert workers.collector.args[2] is device
        assert workers.reader.args[1] is device
        # The reader holds the sending end of the pipe its failure comes back through.
        assert workers.reader.args[4].writable and workers.reader.args[4].closed
        assert workers.reader_failure.readable

    @pytest.mark.parametrize("failing", ["device", "interrupt", "reader"])
    def test_a_failed_start_releases_what_it_started(self, monkeypatch, failing):
        # A worker left running would block the process's exit, since
        # multiprocessing joins its children then. Ctrl-C too, which is no
        # Exception.
        calls = []

        class Device(RecordingDevice):
            def start(self):
                super().start()
                if failing == "device":
                    raise OSError(5, "write failed")
                if failing == "interrupt":
                    raise KeyboardInterrupt

        class Process(FakeProcess):
            # Running once started, as a real worker is: no exit code until
            # the SIGTERM it is sent ends it.
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.exitcode = None

            def start(self):
                super().start()
                if failing == "reader" and self.name == "read_until_stopped":
                    raise OSError(11, "fork failed")

            def terminate(self):
                super().terminate()
                self.exitcode = -signal.SIGTERM

        class Context:
            def Process(self, target, args=()):
                return Process(calls, target, args)

            Pipe = staticmethod(multiprocessing.Pipe)

        def unix_time():
            pass

        monkeypatch.setattr(monitor, "MP_CONTEXT", Context())
        # Absent where gpiozero is (this machine may lack it).
        monkeypatch.setattr(monitor, "unix_time", unix_time, raising=False)
        config = dataclasses.replace(self.CONFIG, ppsptp=True)
        with pytest.raises(KeyboardInterrupt if failing == "interrupt" else OSError):
            monitor.start_workers(config, Device(calls), q=None)
        started = [("start", "unix_time"), ("start", "data_collector"), "start"]
        released = [("terminate", "unix_time"), ("join", "unix_time"),
                    ("terminate", "data_collector"), ("join", "data_collector")]
        if failing in ("device", "interrupt"):
            assert calls == [*started, *released]
        else:
            # Measuring had started: it is stopped too.
            assert calls == [*started, ("start", "read_until_stopped"), *released, "stop"]

    @staticmethod
    def _start_failing(monkeypatch, config, failing, error, workers, **options):
        """Run start_workers on StartedWorker processes, ``failing`` at its step with ``error``.

        ``failing`` is "device" (its start), a worker whose fork fails
        ("timestamps", "collector" or "reader"), "reader-started" (right after
        the reader's start, at the parent's next step) or "pid-file" (process.pid
        cannot be created, or, for an error other than a PermissionError, fails
        its writing once created). ``options`` maps a target's
        name to the StartedWorker options of its process; each process made is
        put in ``workers`` under that name. Returns the calls made on the
        device and the workers, in order, and the error start_workers raised.
        """
        calls = []
        forking = {"timestamps": "unix_time", "collector": "data_collector",
                   "reader": "read_until_stopped"}.get(failing)

        class Device(RecordingDevice):
            def start(self):
                super().start()
                if failing == "device":
                    raise error

        class Context:
            def Process(self, target, args=()):
                name = target.__name__
                start_error = error if name == forking else None
                workers[name] = StartedWorker(calls, target, args, start_error=start_error,
                                              **options.get(name, {}))
                return workers[name]

            Pipe = staticmethod(multiprocessing.Pipe)

        def unix_time():
            pass

        if failing == "reader-started":
            def pipe(duplex):
                receiving, sending = multiprocessing.Pipe(duplex)

                def close():
                    del sending.close  # the next one closes it
                    raise error

                sending.close = close
                return receiving, sending

            Context.Pipe = staticmethod(pipe)

        class FullFile(io.StringIO):
            def write(self, text):
                raise error

        def failing_open(path, *args, **kwargs):
            if isinstance(error, PermissionError):
                raise error
            Path(path).touch()
            return FullFile()

        if failing == "pid-file":
            monkeypatch.setattr(monitor, "open", failing_open, raising=False)
        monkeypatch.setattr(monitor, "MP_CONTEXT", Context())
        # Absent where gpiozero is (this machine may lack it).
        monkeypatch.setattr(monitor, "unix_time", unix_time, raising=False)
        with pytest.raises(BaseException) as caught:
            monitor.start_workers(config, Device(calls), None, write_pid=True)
        return calls, caught.value

    @pytest.mark.parametrize("failing,error", [
        ("collector", OSError(11, "fork failed")),
        ("device", OSError(5, "write failed")),
        ("reader-started", KeyboardInterrupt()),
        ("pid-file", PermissionError(13, "Permission denied")),
    ], ids=["collector", "device", "reader-started-interrupt", "pid-file-denied"])
    def test_a_failed_start_leaves_the_process_pid_of_another_run(self, monkeypatch, pid_file,
                                                                  failing, error):
        # Started since this one's startup check: without its process.pid,
        # --stop could not end it, nor the check refuse a third run.
        pid_file.write_text("4242\nacquisition\n")
        config = dataclasses.replace(self.CONFIG, ppsptp=True)
        _, raised = self._start_failing(monkeypatch, config, failing, error, {})
        assert raised is error
        assert pid_file.exists(), "the other run's process.pid was removed"
        assert pid_file.read_text() == "4242\nacquisition\n"

    @pytest.mark.parametrize("failing,error", [
        ("device", OSError(5, "write failed")),
        ("device", KeyboardInterrupt()),
        ("reader", OSError(11, "fork failed")),
        ("reader-started", KeyboardInterrupt()),
        ("pid-file", PermissionError(13, "Permission denied")),
        ("pid-file", OSError(28, "No space left on device")),
        ("pid-file", KeyboardInterrupt()),
    ], ids=["device", "interrupt", "reader", "reader-started-interrupt", "pid-file-denied",
            "pid-file-disk-full", "pid-file-interrupt"])
    def test_a_failed_start_ends_workers_that_lost_their_sigterm(self, monkeypatch, pid_file,
                                                                 failing, error):
        # Under --hold, a SIGTERM that reaches a worker still being forked is
        # lost (ADR 0014 A4), and a step can fail that soon after a fork (a
        # device that fails to start). One SIGTERM and an unbounded join left
        # the hold waiting forever: the release must end each worker however
        # many SIGTERMs it loses, then raise the step's own error, unchanged.
        workers = {}
        config = dataclasses.replace(self.CONFIG, ppsptp=True)
        # Ten lost: a release that gives up after a few tries leaves it running.
        lost = {"unix_time": 1, "data_collector": 10}
        if failing in ("reader-started", "pid-file"):
            lost["read_until_stopped"] = 2  # the reader runs too
        calls, raised = self._start_failing(
            monkeypatch, config, failing, error, workers,
            **{name: {"lost": count} for name, count in lost.items()})

        assert raised is error
        for name, count in lost.items():
            assert (workers[name].lost, workers[name].exitcode) == (0, -signal.SIGTERM), name
            # One SIGTERM, then one bounded wait, per try: a release that
            # spins on the exit code, or waits without bound, is no fix.
            assert workers[name].terminates == count + 1, name
            assert workers[name].waits == [monitor.HOLD_POLL_S] * (count + 1), name
        assert not pid_file.exists()
        device_calls = [call for call in calls if isinstance(call, str)]
        if failing != "device":
            # Measuring had started: it is stopped, once its workers have ended.
            assert device_calls == ["start", "stop"]
            assert calls[-1] == "stop"
        else:
            assert device_calls == ["start"]

    @pytest.mark.parametrize("failing,error", [("device", OSError(5, "write failed")),
                                               ("reader", OSError(11, "fork failed"))],
                             ids=["device", "reader"])
    @pytest.mark.parametrize("exited,running", [("unix_time", "data_collector"),
                                                ("data_collector", "unix_time")])
    def test_a_failed_start_is_not_held_up_by_a_worker_that_exited_by_itself(
            self, monkeypatch, exited, running, failing, error):
        # A worker can end on its own right after its fork (a collector whose
        # output fails): the release must still end the other, stop measuring
        # if it had started, and return, raising the step's error, unchanged.
        workers = {}
        config = dataclasses.replace(self.CONFIG, ppsptp=True)
        calls, raised = self._start_failing(monkeypatch, config, failing, error, workers,
                                            **{exited: {"exits": 1}})

        assert raised is error
        assert workers[exited].exitcode == 1
        assert workers[running].exitcode == -signal.SIGTERM
        assert workers[running].terminates == 1
        assert workers[running].waits == [monitor.HOLD_POLL_S]
        device_calls = [call for call in calls if isinstance(call, str)]
        if failing == "reader":
            # Measuring had started: it is stopped, once its workers have ended.
            assert device_calls == ["start", "stop"]
            assert calls[-1] == "stop"
        else:
            assert device_calls == ["start"]

    @pytest.mark.parametrize("failing,error", [
        ("timestamps", OSError(11, "fork failed")),
        ("collector", OSError(11, "fork failed")),
        ("collector", KeyboardInterrupt()),
    ], ids=["timestamps", "collector", "collector-interrupt"])
    def test_a_failed_fork_releases_only_the_workers_started_before_it(
            self, monkeypatch, failing, error):
        # A worker whose fork failed never started: the Process API refuses to
        # terminate or join it, so releasing it would replace the fork's error
        # with its own. The timestamp sender forked before the collector is
        # ended, though it loses its first SIGTERM; the device, never started,
        # is never stopped, and no reader is made.
        workers = {}
        config = dataclasses.replace(self.CONFIG, ppsptp=True)
        calls, raised = self._start_failing(monkeypatch, config, failing, error, workers,
                                            unix_time={"lost": 1})

        assert raised is error
        assert [call for call in calls if isinstance(call, str)] == []
        if failing == "timestamps":
            assert list(workers) == ["unix_time"]
            assert (workers["unix_time"].terminates, workers["unix_time"].waits) == (0, [])
        else:
            assert list(workers) == ["unix_time", "data_collector"]
            assert workers["unix_time"].exitcode == -signal.SIGTERM
            assert workers["unix_time"].terminates == 2
            assert workers["unix_time"].waits == [monitor.HOLD_POLL_S] * 2
            assert (workers["data_collector"].terminates, workers["data_collector"].waits) == (0, [])

    @pytest.mark.parametrize("state", [{"alive": False}, {"ending": True}],
                             ids=["ended", "just-ending"])
    def test_an_ended_collector_takes_no_sentinel(self, state):
        # Queued for nobody, the sentinel would start the queue's feeder thread
        # in this process and leave it blocked on a full pipe.
        calls = []
        workers = monitor.Workers(reader=FakeProcess(calls, monitor.reader),
                                  collector=FakeProcess(calls, monitor.data_collector_noptp,
                                                        **state),
                                  unix_time=None, reader_failure=None)

        class Queue:
            def put(self, item):
                calls.append(("put", item))

        monitor.stop_workers(self.CONFIG, RecordingDevice(calls), Queue(), workers, power_off=False)
        assert calls == ["stop", ("join", "reader"),
                         ("join", "data_collector_noptp")]

    def test_a_stop_before_the_readers_handler_is_set_still_queues_the_none(self):
        # Such a reader ends on the SIGALRM itself: a normal end, not a failure.
        calls = []
        workers = monitor.Workers(reader=FakeProcess(calls, monitor.reader),
                                  collector=FakeProcess(calls, monitor.data_collector_noptp),
                                  unix_time=None, reader_failure=None)
        workers.reader.exitcode = -signal.SIGALRM

        class Queue:
            def put(self, item):
                calls.append(("put", item))

        monitor.stop_workers(self.CONFIG, RecordingDevice(calls), Queue(), workers, power_off=False)
        assert calls == ["stop", ("join", "reader"),
                         ("put", None), ("join", "data_collector_noptp")]

    def test_a_failed_device_stop_still_drains_the_collector(self):
        calls = []

        class Device(RecordingDevice):
            def stop(self):
                super().stop()
                raise OSError(5, "write failed")

        workers = monitor.Workers(reader=FakeProcess(calls, monitor.reader),
                                  collector=FakeProcess(calls, monitor.data_collector_noptp),
                                  unix_time=None, reader_failure=None)

        class Queue:
            def put(self, item):
                calls.append(("put", item))

        with pytest.raises(OSError):
            monitor.stop_workers(self.CONFIG, Device(calls), Queue(), workers, power_off=False)
        assert calls == ["stop", ("join", "reader"),
                         ("put", None), ("join", "data_collector_noptp")]

    def test_teardown_powers_off_then_stops_before_draining_the_collector(self):
        calls = []
        device = RecordingDevice(calls)
        workers = monitor.Workers(reader=FakeProcess(calls, monitor.reader),
                                  collector=FakeProcess(calls, monitor.data_collector_noptp),
                                  unix_time=None, reader_failure=None)

        class Queue:
            def put(self, item):
                calls.append(("put", item))

        monitor.stop_workers(self.CONFIG, device, Queue(), workers)
        assert calls == ["power_off", "stop", ("join", "reader"),
                         ("put", None), ("join", "data_collector_noptp")]

    def test_teardown_inside_a_hold_leaves_the_dut_powered(self):
        calls = []
        device = RecordingDevice(calls)
        workers = monitor.Workers(reader=FakeProcess(calls, monitor.reader),
                                  collector=FakeProcess(calls, monitor.data_collector_noptp),
                                  unix_time=None, reader_failure=None)

        class Queue:
            def put(self, item):
                calls.append(("put", item))

        monitor.stop_workers(self.CONFIG, device, Queue(), workers, power_off=False)
        assert calls == ["stop", ("join", "reader"),
                         ("put", None), ("join", "data_collector_noptp")]

    def test_teardown_ends_the_timestamp_sender_before_the_device(self):
        # PPS/PTP mode: the sender is terminated and joined, then the device
        # powered off and stopped, then the collector drained, as without it.
        calls = []

        def unix_time():
            pass

        workers = monitor.Workers(reader=FakeProcess(calls, monitor.reader),
                                  collector=FakeProcess(calls, monitor.data_collector),
                                  unix_time=FakeProcess(calls, unix_time), reader_failure=None)

        class Queue:
            def put(self, item):
                calls.append(("put", item))

        config = dataclasses.replace(self.CONFIG, ppsptp=True)
        monitor.stop_workers(config, RecordingDevice(calls), Queue(), workers)
        assert calls == [("terminate", "unix_time"), ("join", "unix_time"), "power_off", "stop",
                         ("join", "reader"), ("put", None), ("join", "data_collector")]

    def test_importing_monitor_loads_neither_the_ppk2_driver_nor_pyserial(self):
        # A fresh interpreter, since this suite has loaded both already. The
        # whole import chain counts: until S4 the reader imported the driver.
        probe = ("import sys, monitor; "
                 "print(sorted({m.split('.')[0] for m in sys.modules} & {'ppk2', 'serial'}))")
        result = subprocess.run([sys.executable, "-c", probe], cwd=Path(monitor.__file__).parent,
                                capture_output=True, text=True, check=True)
        assert result.stdout.strip() == "[]"


@pytest.mark.usefixtures("workers_ended")
class TestDriverNeutralNames:
    """monitor.py names the run's driver, not the PPK2 (ADR 0013, addendum A8).

    The PPK2 adapter keeps its own ``PPK2 USB`` logger (TestDetectPpk2).
    """

    @pytest.mark.parametrize("driver", ["ppk2", "picoscope"])
    def test_a_run_logs_under_monitor_and_its_driver(self, monkeypatch, caplog, driver):
        class Context:
            def Process(self, target, args=()):
                return FakeProcess([], target, args)

            Pipe = staticmethod(multiprocessing.Pipe)

        class Queue:
            def put(self, item):
                pass

        monkeypatch.setattr(monitor, "MP_CONTEXT", Context())
        config = dataclasses.replace(TestDriverRouting.CONFIG, driver=driver)
        device = RecordingDevice()
        with caplog.at_level(logging.INFO, logger="Monitor"):
            workers = monitor.start_workers(config, device, Queue())
            monitor.stop_workers(config, device, Queue(), workers)
        workers.reader_failure.close()

        records = [(r.name, r.getMessage()) for r in caplog.records]
        assert {name for name, _ in records} == {"Monitor"}
        assert ("Monitor", f"turning off {driver}...") in records
        assert [message for _, message in records if "PPK2" in message] == []

    def test_the_description_and_stop_name_no_driver(self):
        # --driver lists the drivers; -m and -P name the PPK2, the only driver
        # with those capabilities.
        parser = monitor._build_parser()
        stop = next(action for action in parser._actions if "--stop" in action.option_strings)
        power_off = next(action for action in parser._actions
                         if "--power-off" in action.option_strings)
        assert "PPK2" not in parser.description
        assert "PPK2" not in stop.help
        assert "PPK2" not in power_off.help

    def test_the_voltage_help_states_its_range_and_default(self):
        # README, Options: -v "PPK2 only: source voltage in mV (800 - 5000,
        # default: 5000)": the numbers the help states, in that order (lowest,
        # highest, default), and the one driver that takes it.
        parser = monitor._build_parser()
        voltage = next(action for action in parser._actions
                       if "--voltage" in action.option_strings)
        # The numbers standing alone (not the 2 of "PPK2").
        numbers = re.findall(r"(?<![A-Za-z0-9])\d+(?!\d)", voltage.help)
        assert [int(number) for number in numbers] == [800, 5000, 5000]
        assert "PPK2" in voltage.help and "mV" in voltage.help


class FailingSession(RecordingDevice):
    """A device whose unit fails to stream, as a PicoScope's does in the reader process."""

    sample_rate_hz = 100_000

    @contextmanager
    def reader_session(self):
        raise DeviceInitError("ps2000aOpenUnit failed for unit S1", driver="picoscope",
                              model="PicoScope 2206B MSO", status="PICO_NOT_FOUND")
        yield


class TwoReads(RecordingDevice):
    """A device read twice, after which the reader signals itself to stop, as -t does.

    ``fail`` makes the second read raise it instead, as a PPK2 unplugged mid-run does.
    """

    sample_rate_hz = 100_000

    def __init__(self, calls=None, fail=None):
        super().__init__(calls)
        self.fail = fail
        self.reads = 0

    @contextmanager
    def reader_session(self):
        yield

    def read(self):
        self.reads += 1
        if self.reads == 2:
            if self.fail is not None:
                raise self.fail
            os.kill(os.getpid(), signal.SIGALRM)
        return self.reads

    def decode(self, chunk):
        return [1000.0] * 10, [0] * 10, [0] * 10


class TestReaderFailure:
    """A driver error in the reader process ends the run with that error (ADR 0013 S12).

    The PicoScope's unit is opened and streamed in the reader, so that is where it
    fails. The workers are real processes, forked as in a run.
    """

    @pytest.fixture
    def config(self, monkeypatch, tmp_path):
        monkeypatch.setattr(monitor, "PID_FILE", str(tmp_path / "process.pid"))
        return dataclasses.replace(TestDriverRouting.CONFIG, file=str(tmp_path / "out.csv"))

    @pytest.fixture(autouse=True)
    def close_queues(self, monkeypatch):
        """Close each run's queue after the test.

        Its feeder thread would otherwise outlive the run while a traceback holds
        the queue, and the next test would fork a multi-threaded process.
        """
        queues = []
        fork = monitor.MP_CONTEXT

        class Context:
            def __getattr__(self, name):
                return getattr(fork, name)

            def Queue(self):
                queues.append(fork.Queue())
                return queues[-1]

        monkeypatch.setattr(monitor, "MP_CONTEXT", Context())
        yield
        for queue in queues:
            queue.close()
            queue.join_thread()

    @pytest.fixture
    def restore_sigalrm(self):
        saved = signal.getsignal(signal.SIGALRM)
        yield
        signal.alarm(0)
        signal.signal(signal.SIGALRM, saved)

    @pytest.mark.parametrize("time", [10, None], ids=["timed", "until-stopped"])
    def test_the_run_is_torn_down_then_raises_it(self, config, tmp_path, time):
        calls = []

        with pytest.raises(DeviceInitError) as caught:
            monitor.run_acquisition(dataclasses.replace(config, time=time), FailingSession(calls))

        assert (caught.value.model, caught.value.status) == ("PicoScope 2206B MSO", "PICO_NOT_FOUND")
        assert calls == ["start", "power_off", "stop"]
        assert not (tmp_path / "process.pid").exists()

    def test_main_reports_it_and_exits_with_status_1(self, config, monkeypatch, capsys, caplog):
        info = DeviceInfo(driver="picoscope", model="PicoScope 2206B MSO", serial="S1",
                          location=None)
        monkeypatch.setattr(monitor, "open_device", lambda config: (info, FailingSession()))

        with pytest.raises(SystemExit) as exc:
            monitor.main(["--no-pps-ptp", "-t", "10", "-f", config.file])

        assert exc.value.code == 1
        assert capsys.readouterr().err.splitlines() == [
            "error[device_init_failed]: picoscope/PicoScope 2206B MSO: ps2000aOpenUnit failed "
            "for unit S1 (PICO_NOT_FOUND)"]
        # Reported alone: the reader's exit code 1 is not a second error.
        assert [m for m in caplog.messages if "reader failed" in m] == []

    def test_a_reader_that_ends_normally_raises_nothing(self, config, tmp_path):
        calls = []

        monitor.run_acquisition(config, TwoReads(calls))

        assert calls == ["start", "power_off", "stop"]
        assert not (tmp_path / "process.pid").exists()

    def test_any_other_error_ends_the_reader_as_before(self, restore_sigalrm):
        failure, failure_end = multiprocessing.Pipe(duplex=False)

        with pytest.raises(OSError, match="device gone"):
            monitor.read_until_stopped(None, TwoReads(fail=OSError("device gone")),
                                       multiprocessing.SimpleQueue(), True, failure_end)

        # Nothing was sent: the pipe just ends.
        failure_end.close()
        with pytest.raises(EOFError):
            failure.recv()


# A standalone run with a device that records the calls main() makes on it, one
# per line in CALLS. Its reader reads 64 KiB every 10 ms, more than the queue's
# pipe holds: once nobody consumes it, the reader could not even exit. A test's
# own hook may go between this setup and main().
STANDALONE_SETUP = '''\
import sys, time
from contextlib import contextmanager
sys.path.insert(0, sys.argv[2])
import monitor
from drivers.base import DeviceInfo

CALLS = sys.argv[1]


class Device:
    sample_rate_hz = 100_000

    def _note(self, call):
        with open(CALLS, "a") as f:
            f.write(call + "\\n")

    def power_on(self):
        self._note("power_on")

    def power_off(self):
        self._note("power_off")

    def start(self):
        self._note("start")

    def stop(self):
        self._note("stop")

    def close(self):
        self._note("close")

    @contextmanager
    def reader_session(self):
        yield

    def read(self):
        time.sleep(0.01)
        return b"x" * 65536

    def decode(self, chunk):
        return [1000.0] * 1000, [0] * 1000, [0] * 1000


INFO = DeviceInfo(driver="ppk2", model="PPK2", serial="SERIAL1", location=None)
monitor.open_device = lambda config: (INFO, Device())
'''
STANDALONE_RUN = STANDALONE_SETUP + "monitor.main(sys.argv[3:])\n"


def _closed_port() -> int:
    """A local TCP port nothing listens on: a connection to it is refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def standalone_run(tmp_path):
    """Start a standalone run's ``script`` in a child Python; kill what it leaves behind.

    ``stdout`` names the file in ``tmp_path`` that takes its output;
    ``preexec_fn`` sets the signal dispositions it starts with.
    """
    procs = []

    def start(*argv: str, script: str = STANDALONE_RUN, stdout: str = os.devnull,
              preexec_fn=None) -> subprocess.Popen:
        path = tmp_path / "run.py"
        path.write_text(script)
        # Its own session, as the service starts it: the workers it forks
        # join its process group, which the teardown kills.
        with (open(tmp_path / "stderr.txt", "wb") as stderr,
              open(tmp_path / stdout, "wb") as output):
            procs.append(subprocess.Popen(
                [sys.executable, str(path), str(tmp_path / "calls.txt"),
                 str(Path(monitor.__file__).parent), *argv],
                cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=output,
                stderr=stderr, start_new_session=True, preexec_fn=preexec_fn))
        return procs[-1]

    yield start
    for proc in procs:
        # Killed before it is reaped, while its PID keeps the group's ID
        # reserved; a run the test reaped had ended its workers.
        if proc.returncode is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    # Workers that a failing run, reaped by its test, left behind.
    for pid in _running(tmp_path):
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def _running(tmp_path) -> list[int]:
    """The live processes running the test's standalone run: the run and its workers."""
    script = str(tmp_path / "run.py").encode()
    pids = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                argv = (entry / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue  # ended meanwhile
            if script in argv:
                pids.append(int(entry.name))
    return pids


class TestOutputEnd:
    """A standalone run whose output fails ends on its collector's end (ADR 0014 A3).

    The run goes on in a child Python with a fake device, so its workers are
    real forked processes and a run that never ends cannot hang the test.
    """

    @pytest.mark.parametrize("duration", [["-t", "30"], []], ids=["timed", "until-stopped"])
    @pytest.mark.parametrize("output", ["file", "socket"])
    def test_the_run_ends_with_status_1(self, standalone_run, tmp_path, output, duration):
        # The collector cannot open its output and exits at once. The run ends
        # then, well before its -t: its reader has nobody to read for.
        if output == "file":
            target = ["-f", str(tmp_path / "missing" / "a.csv")]
        else:
            target = ["--output-addr", f"127.0.0.1:{_closed_port()}"]
        proc = standalone_run("--no-pps-ptp", *target, *duration)

        assert proc.wait(timeout=10) == 1
        assert ("the acquisition's output ended (collector exit code 1)"
                in (tmp_path / "stderr.txt").read_text())
        assert not (tmp_path / "process.pid").exists()
        assert _running(tmp_path) == []
        assert (tmp_path / "calls.txt").read_text().split() == [
            "power_on", "start", "power_off", "stop"]


# The collector has failed and ended before the run first waits on its workers:
# the run must still remove its process.pid.
OUTPUT_ENDED_FIRST = STANDALONE_SETUP + '''\
start_workers = monitor.start_workers


def collector_ended_first(config, device, q, write_pid=False):
    workers = start_workers(config, device, q, write_pid=write_pid)
    workers.collector.join()
    return workers


monitor.start_workers = collector_ended_first
monitor.main(sys.argv[3:])
'''


class TestOutputEndedFirst:
    """Without -t, a run whose collector failed removes its process.pid (ADR 0014 A3)."""

    def test_the_run_leaves_no_pid_file(self, standalone_run, tmp_path):
        proc = standalone_run("--no-pps-ptp", "-f", str(tmp_path / "missing" / "a.csv"),
                              script=OUTPUT_ENDED_FIRST)

        assert proc.wait(timeout=10) == 1
        assert ("the acquisition's output ended (collector exit code 1)"
                in (tmp_path / "stderr.txt").read_text())
        assert not (tmp_path / "process.pid").exists()


# The stop SIGALRM sent to the reader the moment start_workers returns: sooner
# than --stop or the service can send it.
STOP_AT_FORK = STANDALONE_SETUP + '''\
import os, signal
start_workers = monitor.start_workers


def stop_at_fork(config, device, q, write_pid=False):
    workers = start_workers(config, device, q, write_pid=write_pid)
    os.kill(workers.reader.pid, signal.SIGALRM)
    return workers


monitor.start_workers = stop_at_fork
monitor.main(sys.argv[3:])
'''


class TestStopRightAfterStart:
    """A stop that reaches the reader while it is being forked ends a standalone run (ADR 0014 A4).

    Until reader() installs its SIGALRM handler, the reader has the parent's
    disposition, the default one: the signal kills it, and the run tears down
    as after any stop. With a SIGALRM handler in the standalone parent, the
    signal would be lost, as inside a hold, and this run would never end.
    """

    def test_the_run_ends_as_after_any_stop(self, standalone_run, tmp_path):
        proc = standalone_run("--no-pps-ptp", "-f", str(tmp_path / "a.csv"), script=STOP_AT_FORK)

        assert proc.wait(timeout=10) == 0
        assert not (tmp_path / "process.pid").exists()  # no --stop removed it: the run did
        assert _running(tmp_path) == []
        assert (tmp_path / "calls.txt").read_text().split() == [
            "power_on", "start", "power_off", "stop"]


# The collector is stopped the moment its fork returns, so the reader's queue
# fills its pipe and the reader's exit blocks on its feeder thread. -t then
# elapses, and the collector is killed as the teardown stops the device, just
# before the teardown waits for the reader.
COLLECTOR_ENDS_IN_TEARDOWN = STANDALONE_SETUP + '''\
import os, signal
start_workers = monitor.start_workers
collector = []


def stopped_collector(config, device, q, write_pid=False):
    workers = start_workers(config, device, q, write_pid=write_pid)
    os.kill(workers.collector.pid, signal.SIGSTOP)
    collector.append(workers.collector.pid)
    return workers


def stop(self):
    self._note("stop")
    os.kill(collector[0], signal.SIGKILL)


monitor.start_workers = stopped_collector
Device.stop = stop
monitor.main(sys.argv[3:])
'''


class TestOutputEndInTeardown:
    """A run whose output ends after -t ends too (ADR 0014 A6).

    The teardown waits for a reader that can exit only once the collector
    reads; it ends the reader if the collector ends first, as A3's wait does.
    """

    def test_the_run_ends_with_status_1(self, standalone_run, tmp_path):
        proc = standalone_run("--no-pps-ptp", "-f", str(tmp_path / "a.csv"), "-t", "1",
                              script=COLLECTOR_ENDS_IN_TEARDOWN)

        assert proc.wait(timeout=10) == 1
        assert ("the acquisition's output ended (collector exit code -9)"
                in (tmp_path / "stderr.txt").read_text())
        assert not (tmp_path / "process.pid").exists()
        assert _running(tmp_path) == []
        assert (tmp_path / "calls.txt").read_text().split() == [
            "power_on", "start", "power_off", "stop"]


# A PPS/PTP run on the real collector, whose D0 never sees a PPS edge. The
# timestamp sender only waits (no GPIO here), and each read decodes to one
# second of samples, so the collector reaches its limit within a few reads.
NO_PPS_EDGE = STANDALONE_SETUP + '''\
import time

monitor.UNIX_TIME_AVAILABLE = True
monitor.unix_time = lambda: time.sleep(3600)
Device.decode = lambda self, chunk: ([1000.0] * 100_000, [0] * 100_000, [1] * 100_000)
monitor.main(sys.argv[3:])
'''


class TestNoPpsEdge:
    """A PPS/PTP run that sees no PPS edge ends with status 1, and says why (ADR 0017)."""

    @pytest.mark.parametrize("duration", [["-t", "30"], []], ids=["timed", "until-stopped"])
    def test_the_run_ends_with_status_1(self, standalone_run, tmp_path, duration):
        proc = standalone_run("-f", str(tmp_path / "a.csv"), *duration, script=NO_PPS_EDGE)

        assert proc.wait(timeout=10) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert ("the acquisition ended: no PPS edge on D0 for 10 s (collector exit code 2)"
                in stderr)
        # Once per second of samples, 100 050 to 900 050, then the end.
        assert stderr.count("no pps after") == 9
        assert (tmp_path / "a.csv").read_text() == ""
        assert not (tmp_path / "process.pid").exists()
        assert _running(tmp_path) == []
        assert (tmp_path / "calls.txt").read_text().split() == [
            "power_on", "start", "power_off", "stop"]


# A PPS/PTP run on the real collector whose PPS edges come but whose D1 never
# carries a Unix time: the timestamp sender only waits (no GPIO here), and each
# read decodes to one second of samples opened by a PPS pulse, D1 idle. Its
# labels never anchor, so the collector ends once 10 s of samples have passed
# (the eleventh read). Each decode, made in the collector, is noted in
# decodes.txt, beside calls.txt.
NO_UNIX_TIME = STANDALONE_SETUP + '''\
import os, time

monitor.UNIX_TIME_AVAILABLE = True
monitor.unix_time = lambda: time.sleep(3600)
PPS_SECOND = [0] * 10 + [1] * 4 + [0] * 99_986
DECODES = os.path.join(os.path.dirname(CALLS), "decodes.txt")


def decode(self, chunk):
    with open(DECODES, "a") as f:
        f.write("decode\\n")
    return [1000.0] * 100_000, list(PPS_SECOND), [1] * 100_000


Device.decode = decode
monitor.main(sys.argv[3:])
'''

NO_UNIX_TIME_ENDED = ("the acquisition ended: no on-time Unix time on D1 for 10 s "
                      "(collector exit code 3)")


class TestNoUnixTime:
    """A PPS/PTP run whose labels never anchor ends with status 1, and says why
    (ADR 0017 amendment 1)."""

    @pytest.mark.parametrize("duration", [["-t", "30"], []], ids=["timed", "until-stopped"])
    def test_the_run_ends_with_status_1(self, standalone_run, tmp_path, duration):
        proc = standalone_run("-f", str(tmp_path / "a.csv"), *duration, script=NO_UNIX_TIME)

        assert proc.wait(timeout=10) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert stderr.count(NO_UNIX_TIME_ENDED) == 1
        assert stderr.count(
            "no on-time Unix time on D1 for 10 s: ending the acquisition") == 1
        assert "no PPS edge" not in stderr
        # 1 100 000 samples, the first count past 1 000 000: not the tenth read
        # (exactly 10 s), not one tied to the requested rows per second.
        assert (tmp_path / "decodes.txt").read_text().split() == ["decode"] * 11
        assert (tmp_path / "a.csv").read_text() == ""
        assert not (tmp_path / "process.pid").exists()
        assert _running(tmp_path) == []
        assert (tmp_path / "calls.txt").read_text().split() == [
            "power_on", "start", "power_off", "stop"]


class TestOutputEndMessage:
    """How ``_output_end`` names a collector's end: by its cause for codes 2 and 3
    (ADR 0017 and its amendment 1), generically for any other failure; then a
    reader's, unless it ended normally or by a stop's SIGALRM (-14)."""

    @pytest.mark.parametrize(("code", "reader", "message"), [
        (0, 0, None),
        (0, -14, None),
        (0, 1, "the acquisition's reader failed (exit code 1)"),
        (0, -9, "the acquisition's reader failed (exit code -9)"),
        (0, -15, "the acquisition's reader failed (exit code -15)"),
        # A failed collector is the cause: the parent ended the reader (-15).
        (2, -15, "the acquisition ended: no PPS edge on D0 for 10 s (collector exit code 2)"),
        (3, -15, NO_UNIX_TIME_ENDED),
        (1, 1, "the acquisition's output ended (collector exit code 1)"),
        (4, 0, "the acquisition's output ended (collector exit code 4)"),
        (-9, -15, "the acquisition's output ended (collector exit code -9)"),
    ])
    def test_the_message_names_the_cause(self, code, reader, message):
        workers = SimpleNamespace(collector=SimpleNamespace(exitcode=code),
                                  reader=SimpleNamespace(exitcode=reader))
        assert monitor._output_end(workers) == message

    def test_each_message_names_its_own_limit(self, monkeypatch):
        # The two 10 s limits are distinct settings that happen to be equal:
        # set apart, each message names its own.
        monkeypatch.setattr(monitor, "NO_PPS_TIMEOUT_S", 20)
        monkeypatch.setattr(monitor, "NO_UNIX_TIME_TIMEOUT_S", 3)
        reader = SimpleNamespace(exitcode=-signal.SIGTERM)
        ends = [monitor._output_end(SimpleNamespace(collector=SimpleNamespace(exitcode=code),
                                                    reader=reader))
                for code in (2, 3)]
        assert ends == [
            "the acquisition ended: no PPS edge on D0 for 20 s (collector exit code 2)",
            "the acquisition ended: no on-time Unix time on D1 for 3 s (collector exit code 3)"]


# The device fails as the teardown stops it, as an unplugged PPK2 does.
TEARDOWN_FAILS = STANDALONE_SETUP + '''\
def stop(self):
    self._note("stop")
    raise OSError(5, "write failed")


Device.stop = stop
monitor.main(sys.argv[3:])
'''


class TestTeardownFailure:
    """A run whose teardown the device fails removes its process.pid (ADR 0014 A6)."""

    def test_the_next_run_is_not_refused(self, standalone_run, tmp_path):
        proc = standalone_run("--no-pps-ptp", "-f", str(tmp_path / "a.csv"), "-t", "1",
                              script=TEARDOWN_FAILS)

        assert proc.wait(timeout=10) == 1
        assert "OSError: [Errno 5] write failed" in (tmp_path / "stderr.txt").read_text()
        assert not (tmp_path / "process.pid").exists()
        assert _running(tmp_path) == []


# The reader's fifth read fails as FAIL says, once the first four have reached
# the collector: each decodes to one second of samples.
READER_CRASHES = STANDALONE_SETUP + '''\
import os, signal
from serial import SerialException


def read(self):
    self.reads = getattr(self, "reads", 0) + 1
    if self.reads == 5:
        time.sleep(0.5)
        FAIL
    return b"x"


Device.read = read
Device.decode = lambda self, chunk: ([1000.0] * 100_000, [0] * 100_000, [0] * 100_000)
monitor.main(sys.argv[3:])
'''


class TestReaderCrash:
    """A reader that ends without a driver error, but not normally, fails its run.

    An unplugged PPK2 raises a raw error in the reader process: the run used to
    end as a success, leaving its process.pid without -t.
    """

    @pytest.mark.parametrize("fail, code, duration", [
        ('raise OSError(5, "Input/output error")', 1, ["-t", "30"]),
        ('raise SerialException("device disconnected")', 1, []),
        ("os.kill(os.getpid(), signal.SIGKILL)", -9, ["-t", "30"]),
        ("os.kill(os.getpid(), signal.SIGKILL)", -9, []),
    ], ids=["oserror-timed", "serial-until-stopped", "killed-timed", "killed-until-stopped"])
    def test_the_run_ends_with_status_1(self, standalone_run, tmp_path, fail, code, duration):
        proc = standalone_run("--no-pps-ptp", "-s", "100", "-f", str(tmp_path / "a.csv"), *duration,
                              script=READER_CRASHES.replace("FAIL", fail))

        assert proc.wait(timeout=10) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert stderr.count(f"the acquisition's reader failed (exit code {code})") == 1
        assert not (tmp_path / "process.pid").exists()
        assert _running(tmp_path) == []
        assert (tmp_path / "calls.txt").read_text().split() == [
            "power_on", "start", "power_off", "stop"]
        # The 4 s read before, but the 0.5 s warm-up, at 100 rows/s.
        assert len((tmp_path / "a.csv").read_text().splitlines()) == 350


# The start fails, as FAIL sets it up, once the reader runs. /dev/full takes the
# open and refuses the writing (ENOSPC); its link is made once the device
# starts, after main() has looked for a process.pid. Left there, it would be read
# without end: the limit makes that an error before it takes the machine's memory.
START_FAILS = STANDALONE_SETUP + '''\
import os, resource

resource.setrlimit(resource.RLIMIT_AS, (1 << 30, resource.getrlimit(resource.RLIMIT_AS)[1]))


def denied(path, *args):
    raise PermissionError(13, "Permission denied", path)


def denied_by_anothers(path, mode="r"):
    # Another session's file, written since main() looked for one, refuses the writing.
    if "w" in mode:
        with open(path, "w") as f:
            f.write("4242\\nacquisition\\n")
        denied(path)
    return open(path, mode)


def over_quota(path, mode="r"):
    # The writing fails only as the file is closed.
    f = open(path, mode)
    if "w" in mode:
        close = f.close

        def failing_close():
            close()
            raise OSError(122, "Disk quota exceeded")

        f.close = failing_close
    return f


def read_only(path, *args):
    raise OSError(30, "Read-only file system", path)


def interrupted(*args):
    raise KeyboardInterrupt


def disk_full(self):
    self._note("start")
    os.symlink("/dev/full", monitor.PID_FILE)


def disk_full_at_power_on(self):
    self._note("power_on")
    os.symlink("/dev/full", monitor.PID_FILE)


def interrupted_pipe(duplex, pipe=monitor.MP_CONTEXT.Pipe):
    ends = pipe(duplex)

    def close():
        del ends[1].close  # the next one closes it
        raise KeyboardInterrupt

    ends[1].close = close
    return ends


FAIL
monitor.main(sys.argv[3:])
'''


class TestStartFailsOnceTheReaderRuns:
    """process.pid cannot be written, or Ctrl-C comes then: the start ends its workers.

    The reader too: left running, it blocked the run's exit and read forever.
    """

    @pytest.mark.parametrize("fail, status, error", [
        ("monitor.open = denied", 1,
         "PermissionError: [Errno 13] Permission denied: 'process.pid'"),
        # There, removing a file that does not exist fails too (EROFS, not ENOENT).
        ("monitor.open = os.remove = read_only", 1,
         "OSError: [Errno 30] Read-only file system: 'process.pid'"),
        ("Device.start = disk_full", 1, "OSError: [Errno 28] No space left on device"),
        ("monitor.open = over_quota", 1, "OSError: [Errno 122] Disk quota exceeded"),
        ("monitor.open = interrupted", -signal.SIGINT, "KeyboardInterrupt"),
        ("monitor.MP_CONTEXT.Pipe = interrupted_pipe", -signal.SIGINT, "KeyboardInterrupt"),
    ], ids=["denied", "read-only", "disk-full", "over-quota-at-close", "interrupt",
            "interrupt-after-the-readers-start"])
    def test_the_run_ends_with_the_error(self, standalone_run, tmp_path, fail, status, error):
        proc = standalone_run("--no-pps-ptp", "-f", str(tmp_path / "a.csv"),
                              script=START_FAILS.replace("FAIL", fail))

        assert proc.wait(timeout=10) == status
        assert (tmp_path / "stderr.txt").read_text().splitlines()[-1] == error
        assert not os.path.lexists(tmp_path / "process.pid")
        assert _running(tmp_path) == []
        calls = (tmp_path / "calls.txt").read_text().split()
        assert [call for call in calls if call in ("start", "stop")] == ["start", "stop"]

    @pytest.mark.parametrize("mode", ["--power-only", "--hold"])
    @pytest.mark.parametrize("fail, error, left", [
        ("Device.power_on = disk_full_at_power_on", "OSError: [Errno 28] No space left on device",
         None),
        ("monitor.open = denied", "PermissionError: [Errno 13] Permission denied: 'process.pid'",
         None),
        ("monitor.open = denied_by_anothers",
         "PermissionError: [Errno 13] Permission denied: 'process.pid'", "4242\nacquisition\n"),
    ], ids=["disk-full", "denied", "denied-by-anothers"])
    def test_a_process_holding_the_power_ends_with_the_error_too(self, standalone_run, tmp_path,
                                                                 mode, fail, error, left):
        # And powers the DUT off: nothing would be left to do it. The file of
        # another session, which it could not take, stays that session's.
        proc = standalone_run(mode, script=START_FAILS.replace("FAIL", fail))

        assert proc.wait(timeout=10) == 1
        assert (tmp_path / "stderr.txt").read_text().splitlines()[-1] == error
        pid_file = tmp_path / "process.pid"
        assert (pid_file.read_text() if os.path.lexists(pid_file) else None) == left
        calls = (tmp_path / "calls.txt").read_text().split()
        assert [call for call in calls if call != "close"] == ["power_on", "power_off"]


def monitor_cli(cwd: Path, *argv: str) -> subprocess.CompletedProcess:
    """``monitor.py`` run from another shell in ``cwd``, where a run writes its process.pid."""
    return subprocess.run([sys.executable, str(Path(monitor.__file__).parent / "monitor.py"), *argv],
                          cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=60)


def written_pid_file(path: Path, proc: subprocess.Popen, timeout: float = 10) -> str:
    """``path``'s content once written, while ``proc`` runs."""
    deadline = time.monotonic() + timeout
    while not (path.exists() and path.read_text()):
        assert proc.poll() is None, "the run ended before writing process.pid"
        assert time.monotonic() < deadline, "process.pid never written"
        time.sleep(0.02)
    time.sleep(0.1)  # a write in progress has ended
    return path.read_text()


def parent_of(pid: int) -> int:
    return int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[1])


class TestStopAndPowerOffFromTheCommandLine:
    """A standalone run's process.pid names its reader, then ``acquisition`` (ADR 0020):
    ``--power-off`` refuses it, ``--stop`` ends it."""

    def test_only_stop_ends_an_acquisition(self, standalone_run, tmp_path):
        proc = standalone_run("--no-pps-ptp", "-f", str(tmp_path / "a.csv"))
        pid_file = tmp_path / "process.pid"
        content = written_pid_file(pid_file, proc)
        reader = content.partition("\n")[0]
        assert content == f"{reader}\nacquisition\n"
        assert parent_of(int(reader)) == proc.pid  # the run's reader, not the run itself

        refused = monitor_cli(tmp_path, "--power-off")
        assert refused.returncode == 1
        assert "--stop" in refused.stderr
        assert pid_file.read_text() == content
        time.sleep(0.3)
        assert proc.poll() is None  # not signalled: the run goes on
        assert "power_off" not in (tmp_path / "calls.txt").read_text().split()

        stopped = monitor_cli(tmp_path, "--stop")
        assert stopped.returncode == 0
        assert proc.wait(timeout=10) == 0
        assert not pid_file.exists()
        assert _running(tmp_path) == []
        assert (tmp_path / "calls.txt").read_text().split() == [
            "power_on", "start", "power_off", "stop"]

        # Over: nothing left for either.
        assert monitor_cli(tmp_path, "--stop").returncode == 1
        assert monitor_cli(tmp_path, "--power-off").returncode == 0


# As it powers the DUT off, before its end, the process waits for --stop or
# --power-off to have removed its process.pid, then another process writes LEFT there.
FILE_TAKEN_OVER = STANDALONE_SETUP + '''\
import os


def crash(self):
    raise OSError(5, "Input/output error")


def power_off(self):
    self._note("power_off")
    deadline = time.monotonic() + 60
    while os.path.exists(monitor.PID_FILE):
        if time.monotonic() > deadline:
            raise TimeoutError("process.pid was not removed")
        time.sleep(0.01)
    with open(monitor.PID_FILE, "w") as f:
        f.write(LEFT)


Device.power_off = power_off
HOOK
monitor.main(sys.argv[3:])
'''


class TestAnothersPidFile:
    """--stop and --power-off remove process.pid at once: one written there while the
    process still winds down is another's, and its end leaves it alone."""

    ANOTHERS = "4242\nacquisition\n"
    RUN = ("--no-pps-ptp", "-f", "a.csv")

    @pytest.mark.parametrize("argv, hook, status, left", [
        ((*RUN, "-t", "60"), "", 0, ANOTHERS),
        (RUN, "", 0, ANOTHERS),
        (RUN, "Device.read = crash", 1, ANOTHERS),
        (("--power-only",), "", 0, ANOTHERS),
        (("--hold",), "", 0, ANOTHERS),
        # Created and not yet written by its process, or naming nobody.
        ((*RUN, "-t", "60"), "", 0, ""),
        (("--hold",), "", 0, "soon\n"),
    ], ids=["timed", "until-stopped", "reader-crash", "power-only", "hold", "timed-empty",
            "hold-no-number"])
    def test_the_end_leaves_it_alone(self, standalone_run, tmp_path, argv, hook, status, left):
        proc = standalone_run(*argv, script=FILE_TAKEN_OVER.replace("LEFT", repr(left))
                              .replace("HOOK", hook))
        written_pid_file(tmp_path / "process.pid", proc)
        # A crashed reader, or the hold's end of input, already ends its
        # process, which waits for this one to remove the file.
        ended = monitor_cli(tmp_path, "--stop" if argv[0] == "--no-pps-ptp" else "--power-off")

        assert ended.returncode == 0, ended.stderr
        assert proc.wait(timeout=30) == status
        assert (tmp_path / "process.pid").read_text() == left
        assert ("Traceback" in (tmp_path / "stderr.txt").read_text()) == (status == 1)
        assert _running(tmp_path) == []


# A standalone run whose rows tell which chunks were written: chunk N, noted in
# read.txt as it is read, decodes to one row of N mA at -s 100, except the
# first, which fills the 0.5 s warm-up the collector skips. The collector notes
# its PID at the first chunk, and the reader the end of its session, once it
# reads no more. ctrl_c() sends a real SIGINT to TO, the run's process group (as
# a terminal does) or its main process alone.
NUMBERED_SETUP = STANDALONE_SETUP + '''\
import os, signal
from drivers.errors import DeviceInitError

MAIN = os.getpid()
CHUNK_BYTES = 65536


def ctrl_c():
    with open("ctrl-c.txt", "a") as f:
        f.write("sent\\n")
    if "TO" == "group":
        os.killpg(MAIN, signal.SIGINT)
    else:
        os.kill(MAIN, signal.SIGINT)


@contextmanager
def reader_session(self):
    self.count = 0
    yield
    open("session-ended", "w").close()


def read(self):
    time.sleep(0.01)
    self.count += 1
    with open("read.txt", "a") as f:
        f.write(f"{self.count}\\n")
    return self.count.to_bytes(4, "big").ljust(CHUNK_BYTES)


def decode(self, chunk):
    number = int.from_bytes(chunk[:4], "big")
    if number == 1:
        with open("collector.pid", "w") as f:
            f.write(str(os.getpid()))
    length = 50_000 if number == 1 else 1000
    return [1000.0 * number] * length, [0] * length, [0] * length


Device.reader_session = reader_session
Device.read = read
Device.decode = decode
'''

# The collector stops itself at its fifth chunk, until a SIGCONT.
STALLED_COLLECTOR = '''\
def stalling_decode(self, chunk):
    if int.from_bytes(chunk[:4], "big") == 5:
        os.kill(os.getpid(), signal.SIGSTOP)
    return decode(self, chunk)


Device.decode = stalling_decode
'''

# A PPS/PTP run whose timestamp sender only waits (no GPIO here).
PPS_RUN = '''\
monitor.UNIX_TIME_AVAILABLE = True
monitor.unix_time = lambda: time.sleep(3600)
'''


def _numbered(hook: str = "", to: str = "group") -> str:
    """The script of a numbered run, ``hook`` put before its main()."""
    return NUMBERED_SETUP.replace("TO", to) + hook + "monitor.main(sys.argv[3:])\n"


def _ctrl_c(proc: subprocess.Popen, to: str) -> None:
    """A SIGINT to the run's whole process group, as a terminal's, or to its main process alone."""
    if to == "group":
        os.killpg(proc.pid, signal.SIGINT)
    else:
        os.kill(proc.pid, signal.SIGINT)


def _until(ready, proc: subprocess.Popen, what: str, timeout: float = 20) -> None:
    """Wait for ``ready()``, while ``proc`` runs."""
    deadline = time.monotonic() + timeout
    while not ready():
        assert proc.poll() is None, f"the run ended (status {proc.returncode}) before: {what}"
        assert time.monotonic() < deadline, f"never: {what}"
        time.sleep(0.01)


def _read_count(tmp_path) -> int:
    """How many chunks the reader has read."""
    path = tmp_path / "read.txt"
    return path.read_text().count("\n") if path.exists() else 0


def _assert_every_row_written(tmp_path, output: str = "a.csv") -> None:
    """Each chunk read is one row, in order, but the first (the warm-up)."""
    rows = [line.split(" ; ")[1].strip() for line in (tmp_path / output).read_text().splitlines()]
    assert rows == [f"{number}.0000" for number in range(2, _read_count(tmp_path) + 1)]


def _notices(tmp_path) -> int:
    """How many times the run said it is ending, its last rows being written."""
    lines = (tmp_path / "stderr.txt").read_text().splitlines()
    return sum("last rows" in line.lower() for line in lines)


def _assert_ended_cleanly(tmp_path, calls=("power_on", "start", "power_off", "stop")) -> None:
    """The run is torn down whole, by the calls --stop leads to, and shows no traceback."""
    stderr = (tmp_path / "stderr.txt").read_text()
    assert "Traceback" not in stderr
    assert "KeyboardInterrupt" not in stderr
    assert not (tmp_path / "process.pid").exists()
    assert _running(tmp_path) == []
    assert (tmp_path / "calls.txt").read_text().split() == list(calls)


def _process_state(pid: int) -> str:
    """The state letter /proc gives ``pid``: T once a SIGSTOP stopped it."""
    return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]


class TestCtrlC:
    """Ctrl-C on a foreground acquisition ends it as ``--stop`` does (ADR 0014 A8).

    The signals are real, sent to a run in a child Python that starts with a
    terminal's dispositions: a CI runner may ignore SIGINT (signal_support.py).
    """

    RUN = ("--no-pps-ptp", "-s", "100")
    TO = pytest.mark.parametrize("to", ["group", "main"])

    @pytest.fixture
    def numbered_run(self, standalone_run):
        def start(*argv, hook="", to="group", stdout=os.devnull, preexec_fn=terminal_signals):
            return standalone_run(*argv, script=_numbered(hook, to), stdout=stdout,
                                  preexec_fn=preexec_fn)

        return start

    @staticmethod
    def under_way(proc, tmp_path, reads=20) -> None:
        """Wait until process.pid is written and the reader has read ``reads`` chunks."""
        written_pid_file(tmp_path / "process.pid", proc)
        _until(lambda: _read_count(tmp_path) >= reads, proc, f"{reads} chunks read")

    @pytest.mark.parametrize("end", ["group", "main", "--stop"])
    @pytest.mark.parametrize("output, duration", [
        ("file", ()), ("file", ("-t", "120")), ("stdout", ()),
    ], ids=["file", "file-timed", "stdout"])
    def test_the_run_ends_as_with_stop(self, numbered_run, tmp_path, output, duration, end):
        proc = numbered_run(*self.RUN, *(["-f", "a.csv"] if output == "file" else []), *duration,
                            stdout="out.txt")
        self.under_way(proc, tmp_path)

        if end == "--stop":
            assert monitor_cli(tmp_path, "--stop").returncode == 0
        else:
            _ctrl_c(proc, end)

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        _assert_every_row_written(tmp_path, "a.csv" if output == "file" else "out.txt")
        # Said without -V, and by the main process alone.
        assert _notices(tmp_path) == (0 if end == "--stop" else 1)

    @TO
    def test_the_next_run_starts(self, numbered_run, tmp_path, to):
        proc = numbered_run(*self.RUN, "-f", "a.csv")
        self.under_way(proc, tmp_path)
        _ctrl_c(proc, to)
        assert proc.wait(timeout=20) == 0

        for name in ("read.txt", "calls.txt", "a.csv"):
            (tmp_path / name).unlink()
        assert numbered_run(*self.RUN, "-f", "a.csv", "-t", "1").wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        assert _read_count(tmp_path) > 1
        _assert_every_row_written(tmp_path)

    def test_a_pps_run_ends_too(self, numbered_run, tmp_path):
        # Its timestamp sender is in the group as well.
        proc = numbered_run("-f", "a.csv", hook=PPS_RUN)
        self.under_way(proc, tmp_path)
        _ctrl_c(proc, "group")

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        assert _notices(tmp_path) == 1

    @pytest.mark.parametrize("argv, hook, workers", [
        (RUN, "", 2), ((), PPS_RUN, 3),
    ], ids=["no-pps-ptp", "pps-ptp"])
    def test_the_workers_ignore_it(self, numbered_run, tmp_path, argv, hook, workers):
        # The main process is stopped as the signal comes: nothing but the
        # signal itself can reach the workers, which go on.
        proc = numbered_run(*argv, "-f", "a.csv", hook=hook)
        self.under_way(proc, tmp_path)
        _until((tmp_path / "collector.pid").exists, proc, "a chunk decoded")
        os.kill(proc.pid, signal.SIGSTOP)
        _until(lambda: _process_state(proc.pid) == "T", proc, "the main process stopped")
        before = sorted(_running(tmp_path))
        assert len(before) == 1 + workers

        _ctrl_c(proc, "group")
        reads = _read_count(tmp_path)
        _until(lambda: _read_count(tmp_path) >= reads + 20, proc, "20 more chunks read")
        assert sorted(_running(tmp_path)) == before

        os.kill(proc.pid, signal.SIGCONT)
        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        if not hook:
            _assert_every_row_written(tmp_path)

    @pytest.mark.parametrize("chunk_bytes", [65536, 16], ids=["reader-flushing", "collector-draining"])
    @pytest.mark.parametrize("first", ["ctrl-c", "-t", "--stop"])
    def test_more_of_them_during_the_drain_change_nothing(self, numbered_run, tmp_path, first,
                                                          chunk_bytes):
        # The collector is stopped with a backlog to write. Large chunks fill
        # the queue's pipe, and the reader cannot exit; with small ones it has,
        # and the teardown waits for the collector alone.
        proc = numbered_run(*self.RUN, "-f", "a.csv", *(("-t", "1") if first == "-t" else ()),
                            hook=STALLED_COLLECTOR + f"CHUNK_BYTES = {chunk_bytes}\n")
        collector = int(written_pid_file(tmp_path / "collector.pid", proc))
        _until(lambda: _process_state(collector) == "T", proc, "the collector stopped")
        if first != "-t":
            self.under_way(proc, tmp_path)
        if first == "ctrl-c":
            _ctrl_c(proc, "group")
        elif first == "--stop":
            assert monitor_cli(tmp_path, "--stop").returncode == 0
        _until((tmp_path / "session-ended").exists, proc, "the reader's last read")
        if chunk_bytes == 16:
            _until(lambda: "stop" in (tmp_path / "calls.txt").read_text().split(), proc,
                   "the device stopped")

        _ctrl_c(proc, "group")
        _until(lambda: _notices(tmp_path) >= 1, proc, "a notice")
        for to in ("main", "group") * 5:
            _ctrl_c(proc, to)
            time.sleep(0.02)  # one signal each: two pending ones would merge
        assert _process_state(collector) == "T"  # all of them came during the drain
        os.kill(collector, signal.SIGCONT)

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        assert _read_count(tmp_path) > 5
        _assert_every_row_written(tmp_path)
        assert _notices(tmp_path) == 1  # the first one's alone

    # Notes the process each SIGALRM of the main process goes to, one line each.
    NOTED_ALARMS = '''\
def noted_kill(pid, sig, kill=os.kill):
    if os.getpid() == MAIN and sig == signal.SIGALRM:
        with open("alarms.txt", "a") as f:
            f.write(f"{pid}\\n")
    kill(pid, sig)


os.kill = noted_kill
'''

    @pytest.mark.parametrize("reader", ["running", "reaped"])
    def test_only_a_reader_not_yet_reaped_is_signaled(self, numbered_run, tmp_path, reader):
        # Once it is, its PID may be another process's. The collector, stopped
        # with small chunks to write, keeps the teardown waiting meanwhile.
        proc = numbered_run(*self.RUN, "-f", "a.csv", *(("-t", "1") if reader == "reaped" else ()),
                            hook=STALLED_COLLECTOR + "CHUNK_BYTES = 16\n" + self.NOTED_ALARMS)
        pid = int(written_pid_file(tmp_path / "process.pid", proc).split()[0])
        collector = int(written_pid_file(tmp_path / "collector.pid", proc))
        _until(lambda: _process_state(collector) == "T", proc, "the collector stopped")
        if reader == "reaped":
            _until(lambda: not Path(f"/proc/{pid}").exists(), proc, "the reader reaped")
        _ctrl_c(proc, "group")
        _until(lambda: _notices(tmp_path) >= 1, proc, "a notice")
        _until(lambda: not Path(f"/proc/{pid}").exists(), proc, "the reader reaped")
        os.kill(collector, signal.SIGCONT)

        assert proc.wait(timeout=20) == 0
        alarms = tmp_path / "alarms.txt"
        assert (alarms.read_text().split() if alarms.exists() else []) == (
            [str(pid)] if reader == "running" else [])
        _assert_ended_cleanly(tmp_path)
        _assert_every_row_written(tmp_path)

    def test_one_during_a_log_write_ends_the_run(self, numbered_run, tmp_path):
        # It comes inside the write of the first line logged once the run is
        # under way: a notice that went through the same stream would fail.
        hook = '''\
import io


class Terminal(io.RawIOBase):
    def writable(self):
        return True

    def fileno(self):
        return 2

    def write(self, data):
        if (os.getpid() == MAIN and os.path.exists("process.pid")
                and signal.SIGINT not in signal.pthread_sigmask(signal.SIG_BLOCK, ())
                and not os.path.exists("ctrl-c.txt")):
            ctrl_c()
        return os.write(2, data)


sys.stderr = io.TextIOWrapper(io.BufferedWriter(Terminal()), line_buffering=True)
'''
        proc = numbered_run(*self.RUN, "-f", "a.csv", "-V", hook=hook)

        assert proc.wait(timeout=20) == 0
        assert (tmp_path / "ctrl-c.txt").exists()  # a line was logged
        _assert_ended_cleanly(tmp_path)
        assert "Logging error" not in (tmp_path / "stderr.txt").read_text()
        assert _notices(tmp_path) == 1
        _assert_every_row_written(tmp_path)

    def test_a_notice_nobody_can_read_changes_nothing(self, numbered_run, tmp_path):
        # As in `monitor.py ... 2>&1 | tee log`, whose tee the Ctrl-C ends too.
        hook = "end, stderr = os.pipe()\nos.close(end)\nos.dup2(stderr, 2)\n"
        proc = numbered_run(*self.RUN, "-f", "a.csv", hook=hook)
        self.under_way(proc, tmp_path)
        _ctrl_c(proc, "group")

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        _assert_every_row_written(tmp_path)

    def test_the_stop_does_not_wait_for_the_notice(self, numbered_run, tmp_path):
        # As in `monitor.py ... 2>&1 | less`: stderr is a full pipe that nobody
        # reads until the reader has ended.
        hook = '''\
stderr = os.open("stderr.fifo", os.O_WRONLY | os.O_NONBLOCK)
for size in (4096, 1):
    try:
        while True:
            os.write(stderr, b"\\n" * size)
    except BlockingIOError:
        pass
os.set_blocking(stderr, True)
os.dup2(stderr, 2)
'''
        os.mkfifo(tmp_path / "stderr.fifo")
        pipe = os.open(tmp_path / "stderr.fifo", os.O_RDONLY | os.O_NONBLOCK)
        try:
            proc = numbered_run(*self.RUN, "-f", "a.csv", hook=hook)
            self.under_way(proc, tmp_path)
            _ctrl_c(proc, "group")
            _until((tmp_path / "session-ended").exists, proc, "the reader's last read", timeout=10)

            # The pipe ends once the run and its workers have.
            deadline = time.monotonic() + 20
            stderr = b""
            while True:
                assert select.select([pipe], [], [], max(0, deadline - time.monotonic()))[0], (
                    "the run never ended")
                chunk = os.read(pipe, 65536)
                if not chunk:
                    break
                stderr += chunk
        finally:
            os.close(pipe)
        (tmp_path / "stderr.txt").write_bytes(stderr)

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        assert _notices(tmp_path) == 1
        _assert_every_row_written(tmp_path)

    def test_with_stderr_closed_the_notice_goes_nowhere_else(self, numbered_run, tmp_path):
        # As in `monitor.py ... 2>&-`: the next file opened, here one that
        # stands for the unit's serial port, takes descriptor 2.
        def closed_stderr():
            terminal_signals()
            os.close(2)

        hook = '''\
port = os.open("port", os.O_WRONLY | os.O_CREAT)
if sys.stderr is not None or port != 2:
    sys.exit(f"sys.stderr {sys.stderr}, port {port}")
'''
        proc = numbered_run(*self.RUN, "-f", "a.csv", hook=hook, preexec_fn=closed_stderr)
        self.under_way(proc, tmp_path)
        _ctrl_c(proc, "group")

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        _assert_every_row_written(tmp_path)
        assert (tmp_path / "port").read_bytes() == b""

    @pytest.mark.parametrize("when", ["device-start", "under-way"])
    def test_a_records_run_writes_its_last_lines(self, numbered_run, tmp_path, when):
        # Its device starts before both workers are forked, and holds back
        # lines (its summary) that the collector writes at the very end.
        hook = '''\
def lines(self, chunk):
    return [str(int.from_bytes(chunk[:4], "big"))]


Device.plain_lines = True
Device.lines = lines
Device.final_lines = lambda self: ["summary"]
''' + (self.AS_THE_DEVICE_STARTS if when == "device-start" else "")
        proc = numbered_run("--driver", "mcp39f", "-f", "a.csv", hook=hook)
        if when == "under-way":
            self.under_way(proc, tmp_path)
            _ctrl_c(proc, "group")

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        assert _notices(tmp_path) == 1
        assert (tmp_path / "a.csv").read_text().splitlines() == [
            *(str(number) for number in range(1, _read_count(tmp_path) + 1)), "summary"]

    @TO
    def test_one_during_each_device_call_of_the_teardown_changes_nothing(self, numbered_run,
                                                                         tmp_path, to):
        hook = '''\
def interrupted(name):
    def call(self):
        ctrl_c()
        self._note(name)
    return call


Device.power_off = interrupted("power_off")
Device.stop = interrupted("stop")
'''
        proc = numbered_run(*self.RUN, "-f", "a.csv", "-t", "1", hook=hook, to=to)

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        _assert_every_row_written(tmp_path)
        assert _notices(tmp_path) == 1  # the first one's alone

    @TO
    def test_repeated_until_the_process_is_gone(self, numbered_run, tmp_path, to):
        proc = numbered_run(*self.RUN, "-f", "a.csv")
        self.under_way(proc, tmp_path)
        deadline = time.monotonic() + 20
        # An ended process keeps its PID, and its group, until poll() reaps it.
        while proc.poll() is None:
            assert time.monotonic() < deadline, "the run never ended"
            _ctrl_c(proc, to)
            time.sleep(0.002)

        assert proc.returncode == 0
        _assert_ended_cleanly(tmp_path)
        _assert_every_row_written(tmp_path)

    # A late Ctrl-C, sent once main() has returned, at the interpreter's exit
    # handlers, or later still: as it clears the script's globals, when it has
    # already put the signals that had a Python handler back at SIG_DFL.
    AFTER_MAIN = '''\
main = monitor.main


def main_then_ctrl_c(argv):
    try:
        main(argv)
    finally:
        ctrl_c()
        time.sleep(0.1)


monitor.main = main_then_ctrl_c
'''
    AT_EXIT = "import atexit\natexit.register(ctrl_c)\n"
    AT_FINALIZATION = '''\
class Late:
    def __del__(self, pid=os.getpid(), getpid=os.getpid, kill=os.kill, sig=signal.SIGINT):
        if getpid() == pid:
            kill(pid, sig)


late = Late()
'''

    @pytest.mark.parametrize("hook", [AFTER_MAIN, AT_EXIT, AT_FINALIZATION],
                             ids=["after-main", "atexit", "finalization"])
    def test_a_later_one_has_no_effect_until_the_process_is_gone(self, numbered_run, tmp_path, hook):
        proc = numbered_run(*self.RUN, "-f", "a.csv", hook=hook)
        self.under_way(proc, tmp_path)
        _ctrl_c(proc, "group")

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        _assert_every_row_written(tmp_path)

    # A Ctrl-C sent by the run itself at a point of its start: in the delay
    # run_acquisition opens with, as the device starts (the collector runs, the
    # reader does not), right after the Nth worker's fork, by each worker as it
    # is born, or as process.pid is written.
    IN_THE_DELAY = '''\
from types import SimpleNamespace


def interrupted_sleep(seconds, sleep=time.sleep):
    monitor.time = time
    ctrl_c()
    sleep(seconds)


monitor.time = SimpleNamespace(**{**vars(time), "sleep": interrupted_sleep})
'''
    AS_THE_DEVICE_STARTS = '''\
def start(self):
    ctrl_c()
    self._note("start")


Device.start = start
'''
    AFTER_FORK = '''\
forks = []


class Process(monitor.MP_CONTEXT.Process):
    def start(self):
        super().start()
        forks.append(self.pid)
        if len(forks) == NTH:
            ctrl_c()


monitor.MP_CONTEXT.Process = Process
'''
    AT_EACH_BIRTH = "os.register_at_fork(after_in_child=ctrl_c)\n"
    AS_THE_PID_FILE_IS_WRITTEN = '''\
def interrupted_open(path, mode="r"):
    if "w" in mode:
        ctrl_c()
    return open(path, mode)


monitor.open = interrupted_open
'''

    @TO
    @pytest.mark.parametrize("argv, hook", [
        (RUN, IN_THE_DELAY),
        ((*RUN, "-t", "120"), IN_THE_DELAY),
        ((), PPS_RUN + AFTER_FORK.replace("NTH", "1")),
        (RUN, AFTER_FORK.replace("NTH", "1")),
        (RUN, AS_THE_DEVICE_STARTS),
        (RUN, AFTER_FORK.replace("NTH", "2")),
        (RUN, AT_EACH_BIRTH),
        (RUN, AS_THE_PID_FILE_IS_WRITTEN),
    ], ids=["delay", "delay-timed", "sender-forked", "collector-forked", "device-start",
            "reader-forked", "births", "pid-file"])
    def test_one_during_the_start_ends_the_run(self, numbered_run, tmp_path, argv, hook, to):
        proc = numbered_run(*argv, "-f", "a.csv", hook=hook, to=to)

        try:
            status = proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            status = "still running"
        assert (tmp_path / "ctrl-c.txt").exists()  # the hook ran
        assert status == 0
        _assert_ended_cleanly(tmp_path)
        # One is sent at each birth, and the second may come as the first is noticed.
        assert _notices(tmp_path) == 1 or (hook == self.AT_EACH_BIRTH and _notices(tmp_path) == 2)
        if argv:
            _assert_every_row_written(tmp_path)

    @TO
    def test_a_start_that_fails_reports_its_error(self, numbered_run, tmp_path, to):
        hook = '''\
def start(self):
    ctrl_c()
    raise OSError(5, "write failed")


Device.start = start
'''
        proc = numbered_run(*self.RUN, "-f", "a.csv", hook=hook, to=to)

        assert proc.wait(timeout=20) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert stderr.splitlines()[-1] == "OSError: [Errno 5] write failed"
        assert "KeyboardInterrupt" not in stderr
        assert not (tmp_path / "process.pid").exists()
        assert _running(tmp_path) == []

    @pytest.mark.parametrize("error, line", [
        ('OSError(5, "Input/output error")', "the acquisition's reader failed (exit code 1)"),
        ('DeviceInitError("unit lost", driver="ppk2", model="PPK2")',
         "error[device_init_failed]: ppk2/PPK2: unit lost"),
    ], ids=["reader-crash", "driver-error"])
    def test_a_reader_that_fails_as_it_stops_fails_the_run(self, numbered_run, tmp_path, error, line):
        hook = f'''\
@contextmanager
def failing_session(self):
    with reader_session(self):
        yield
    raise {error}


Device.reader_session = failing_session
'''
        proc = numbered_run(*self.RUN, "-f", "a.csv", hook=hook)
        self.under_way(proc, tmp_path)
        _ctrl_c(proc, "group")

        assert proc.wait(timeout=20) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert stderr.count(line) == 1
        assert "KeyboardInterrupt" not in stderr
        assert not (tmp_path / "process.pid").exists()
        assert _running(tmp_path) == []
        assert (tmp_path / "calls.txt").read_text().split() == [
            "power_on", "start", "power_off", "stop"]
        _assert_every_row_written(tmp_path)

    def test_a_collector_that_dies_in_the_drain_fails_the_run(self, numbered_run, tmp_path):
        # Small chunks: the reader has exited, and the teardown waits for the
        # collector alone.
        proc = numbered_run(*self.RUN, "-f", "a.csv", hook=STALLED_COLLECTOR + "CHUNK_BYTES = 16\n")
        self.under_way(proc, tmp_path)
        collector = int(written_pid_file(tmp_path / "collector.pid", proc))
        _until(lambda: _process_state(collector) == "T", proc, "the collector stopped")
        _ctrl_c(proc, "group")
        _until(lambda: "stop" in (tmp_path / "calls.txt").read_text().split(), proc,
               "the device stopped")
        os.kill(collector, signal.SIGKILL)

        assert proc.wait(timeout=20) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert stderr.count("the acquisition's output ended (collector exit code -9)") == 1
        _assert_ended_cleanly(tmp_path)

    @TO
    def test_ignored_at_launch_it_stays_ignored(self, numbered_run, tmp_path, to):
        # As a non-interactive shell starts a `cmd &` job.
        proc = numbered_run(*self.RUN, "-f", "a.csv",
                            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
        self.under_way(proc, tmp_path)
        before = sorted(_running(tmp_path))
        _ctrl_c(proc, to)
        reads = _read_count(tmp_path)
        _until(lambda: _read_count(tmp_path) >= reads + 20, proc, "20 more chunks read")
        assert sorted(_running(tmp_path)) == before
        assert _notices(tmp_path) == 0

        assert monitor_cli(tmp_path, "--stop").returncode == 0
        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path)
        _assert_every_row_written(tmp_path)

    # Notes what run_acquisition leaves its caller: its SIGINT handler, and
    # SIGINT not blocked.
    CALLER = '''\
run_acquisition = monitor.run_acquisition


def callers(signum, stack):
    pass


def from_a_caller(*args):
    signal.signal(signal.SIGINT, HANDLER)
    try:
        run_acquisition(*args)
    finally:
        with open("state.txt", "w") as f:
            f.write(f"handler kept: {signal.getsignal(signal.SIGINT) == HANDLER}, blocked: "
                    f"{signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, ())}")


monitor.run_acquisition = from_a_caller
'''
    READER_FAILS = '''\
def failing_read(self):
    raise DeviceInitError("unit lost", driver="ppk2", model="PPK2")


Device.read = failing_read
'''
    START_FAILS = '''\
def failing_start(self):
    raise OSError(5, "write failed")


Device.start = failing_start
'''

    @pytest.mark.parametrize("handler", ["signal.default_int_handler", "callers", "signal.SIG_IGN"],
                             ids=["default", "callers", "ignored"])
    @pytest.mark.parametrize("hook, status", [("", 0), (READER_FAILS, 1), (START_FAILS, 1)],
                             ids=["returns", "reader-fails", "start-fails"])
    def test_a_run_without_one_gives_the_callers_handler_back(self, numbered_run, tmp_path, hook,
                                                              status, handler):
        proc = numbered_run(*self.RUN, "-f", "a.csv", "-t", "1",
                            hook=hook + self.CALLER.replace("HANDLER", handler))

        assert proc.wait(timeout=20) == status
        assert (tmp_path / "state.txt").read_text() == "handler kept: True, blocked: False"

    @TO
    def test_power_only_still_ends_on_it(self, standalone_run, tmp_path, to):
        proc = standalone_run("--power-only", preexec_fn=terminal_signals)
        written_pid_file(tmp_path / "process.pid", proc)
        _ctrl_c(proc, to)

        assert proc.wait(timeout=20) == 0
        _assert_ended_cleanly(tmp_path, calls=("power_on", "power_off"))

    def test_a_sigterm_still_kills_the_run(self, numbered_run, tmp_path):
        # To the group, as the service's fallback sends it: no teardown.
        proc = numbered_run(*self.RUN, "-f", "a.csv")
        self.under_way(proc, tmp_path)
        os.killpg(proc.pid, signal.SIGTERM)

        assert proc.wait(timeout=20) == -signal.SIGTERM
        deadline = time.monotonic() + 20
        while _running(tmp_path):
            assert time.monotonic() < deadline, "a worker outlived the SIGTERM"
            time.sleep(0.01)
        assert (tmp_path / "calls.txt").read_text().split() == ["power_on", "start"]


# The descriptor the collector reads the queue's pipe on, for _pipe_bytes().
NOTED_PIPE = '''\
start_workers = monitor.start_workers


def noted_pipe(config, device, q, write_pid=False):
    with open("pipe.fd", "w") as f:
        f.write(str(q._reader.fileno()))
    return start_workers(config, device, q, write_pid=write_pid)


monitor.start_workers = noted_pipe
'''

# The run's second and last read leaves one chunk of 65000 bytes in the pipe of
# a collector stopped at its first: the reader can exit, but nothing fits behind
# that chunk, a None no more than another. The read ends the reader as a --stop
# that comes during it does. A SIGCONT takes the collector to its FATE.
LAST_CHUNK_FILLS_THE_PIPE = '''\
def last_read(self):
    chunk = read(self)
    if self.count == 1:
        return chunk[:16]
    while not os.path.exists("stalled"):
        time.sleep(0.01)
    os.kill(os.getpid(), signal.SIGALRM)
    return chunk[:65000]


def stalling_decode(self, chunk):
    rows = decode(self, chunk)
    if int.from_bytes(chunk[:4], "big") == 1:
        open("stalled", "w").close()
        os.kill(os.getpid(), signal.SIGSTOP)
        FATE
    return rows


Device.read = last_read
Device.decode = stalling_decode
'''

# The first chunk decodes to half a row more than the warm-up: each row is then
# half a chunk and half the next, and half of the last chunk is left for the
# partial row of a normal end.
HALF_A_ROW_LATE = '''\
whole_rows_decode = decode


def decode(self, chunk):
    columns = whole_rows_decode(self, chunk)
    if int.from_bytes(chunk[:4], "big") == 1:
        return [column + column[:500] for column in columns]
    return columns
'''


def _pipe_bytes(tmp_path, collector: int) -> int:
    """How many bytes the queue's pipe holds, which its ``collector`` has not read."""
    path = f"/proc/{collector}/fd/{(tmp_path / 'pipe.fd').read_text()}"
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        return int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)), sys.byteorder)
    finally:
        os.close(fd)


def _until_the_pipe_is_full(proc, tmp_path, collector: int) -> None:
    """Wait until the pipe of a stopped ``collector`` takes no more of what its reader reads."""
    _until(lambda: _process_state(collector) == "T", proc, "the collector stopped")
    held = None
    while held != (now := _pipe_bytes(tmp_path, collector)) or not held:
        held, reads = now, _read_count(tmp_path)
        _until(lambda: _read_count(tmp_path) >= reads + 10, proc, "10 more chunks read")


def _chunks_in_the_pipe(tmp_path, collector: int, chunk_bytes: int) -> tuple[int, int]:
    """How many chunks the pipe holds whole, each behind the 4 bytes of its length, and the bytes
    of one cut after them."""
    message = len(ForkingPickler.dumps((bytes(chunk_bytes), time.time()))) + 4
    return divmod(_pipe_bytes(tmp_path, collector), message)


def _until_stopped_device(proc, tmp_path) -> None:
    """Wait until the run's teardown has stopped the device."""
    _until(lambda: "stop" in (tmp_path / "calls.txt").read_text().split(), proc,
           "the device stopped")


def _until_gone(proc, pid: int) -> None:
    """Wait until the run has reaped its worker ``pid``."""
    _until(lambda: not Path(f"/proc/{pid}").exists(), proc, f"worker {pid} reaped")


class TestRunQueue:
    @pytest.mark.parametrize("wait", [{"block": False}, {"timeout": 0.01}],
                             ids=["no-block", "timeout"])
    def test_a_get_that_does_not_wait_for_an_item_says_it_is_empty(self, wait):
        q = monitor.RunQueue(ctx=monitor.MP_CONTEXT)
        # Another writer, which ends after 2 s: a get that waits returns None then.
        writer = os.dup(q._writer.fileno())
        end = threading.Timer(2, os.close, (writer,))
        end.start()
        with pytest.raises(Empty):
            q.get(**wait)
        end.cancel()
        end.join()
        os.close(writer)


class TestCollectorDies:
    """A run ends though its collector dies with the ``None`` waiting behind a full pipe.

    Queued for nobody, it would keep the queue's feeder thread, and so the
    process's exit, waiting for ever.
    """

    RUN = ("--no-pps-ptp", "-s", "100", "-f", "a.csv")

    def stalled_in_the_drain(self, standalone_run, tmp_path, fate="pass"):
        """A run whose teardown waits for its stopped collector, no ``None`` fitting in the pipe.

        Returns it and the collector's PID.
        """
        proc = standalone_run(*self.RUN, script=_numbered(
            LAST_CHUNK_FILLS_THE_PIPE.replace("FATE", fate)))
        reader = int(written_pid_file(tmp_path / "process.pid", proc).split()[0])
        collector = int(written_pid_file(tmp_path / "collector.pid", proc))
        _until_stopped_device(proc, tmp_path)
        _until_gone(proc, reader)
        time.sleep(0.2)  # the None is queued right after
        assert _process_state(collector) == "T"
        return proc, collector

    @pytest.mark.parametrize("fate, sig, code", [
        ("pass", signal.SIGKILL, -9), ("os._exit(4)", signal.SIGCONT, 4),
    ], ids=["killed", "exits"])
    def test_with_the_none_waiting_for_room(self, standalone_run, tmp_path, fate, sig, code):
        proc, collector = self.stalled_in_the_drain(standalone_run, tmp_path, fate)
        os.kill(collector, sig)

        assert proc.wait(timeout=10) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert stderr.count(f"the acquisition's output ended (collector exit code {code})") == 1
        _assert_ended_cleanly(tmp_path)

    def test_one_that_goes_on_still_gets_the_none(self, standalone_run, tmp_path):
        # Late, once there is room for it: the collector then ends by itself.
        proc, collector = self.stalled_in_the_drain(standalone_run, tmp_path)
        os.kill(collector, signal.SIGCONT)

        assert proc.wait(timeout=10) == 0
        _assert_ended_cleanly(tmp_path)
        assert _read_count(tmp_path) == 2
        _assert_every_row_written(tmp_path)


class TestKilledReader:
    """A reader killed from outside, by the out-of-memory killer say, ends its run.

    With the pipe full it dies holding the queue's lock: no ``None`` can reach
    the collector, which writes every chunk the pipe holds whole and then ends
    as at any end of run, however long it takes. (With room in the pipe:
    TestReaderCrash.)
    """

    RUN = ("--no-pps-ptp", "-s", "100", "-f", "a.csv")

    def killed(self, standalone_run, tmp_path, *argv, hook="", sig=signal.SIGKILL,
               chunk_bytes=65536, cut=True) -> int:
        """Kill the reader of a run whose pipe is full; the last chunk the pipe holds whole.

        ``cut``: whether a part of another follows it there.

        The collector, stopped over its fifth chunk, is waited for; it goes on
        and the run ends, at once, with the reader's failure as its error.
        """
        proc = standalone_run(*argv, script=_numbered(
            NOTED_PIPE + hook + STALLED_COLLECTOR + f"CHUNK_BYTES = {chunk_bytes}\n"))
        reader = int(written_pid_file(tmp_path / "process.pid", proc).split()[0])
        collector = int(written_pid_file(tmp_path / "collector.pid", proc))
        if "-t" in argv:
            _until((tmp_path / "session-ended").exists, proc, "the reader's last read")
        else:
            _until_the_pipe_is_full(proc, tmp_path, collector)
        os.kill(reader, sig)
        _until_stopped_device(proc, tmp_path)
        _until_gone(proc, reader)
        whole, rest = _chunks_in_the_pipe(tmp_path, collector, chunk_bytes)
        assert (rest > 0) == cut
        time.sleep(0.5)
        assert proc.poll() is None
        assert _process_state(collector) == "T"
        os.kill(collector, signal.SIGCONT)

        assert proc.wait(timeout=5) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert stderr.count(f"the acquisition's reader failed (exit code {-sig})") == 1
        assert "output ended" not in stderr
        _assert_ended_cleanly(tmp_path)
        return 5 + whole

    # 10000 bytes: the pipe holds some chunks whole, then a part of one (none
    # with 8000, two pages each). 4000: a write under PIPE_BUF is never cut.
    @pytest.mark.parametrize("chunk_bytes, cut, sig", [
        (10_000, True, signal.SIGKILL), (4000, False, signal.SIGTERM),
    ], ids=["killed-in-a-chunk", "terminated-between-chunks"])
    def test_every_whole_chunk_is_written(self, standalone_run, tmp_path, chunk_bytes, cut, sig):
        last = self.killed(standalone_run, tmp_path, *self.RUN, hook=HALF_A_ROW_LATE, sig=sig,
                           chunk_bytes=chunk_bytes, cut=cut)

        assert last > 6
        rows = [line.split(" ; ")[1].strip()
                for line in (tmp_path / "a.csv").read_text().splitlines()]
        assert rows == [*(f"{number}.5000" for number in range(1, last)), f"{last}.0000"]

    def test_in_its_last_flush(self, standalone_run, tmp_path):
        # -t has elapsed: the reader reads no more, but cannot exit.
        assert self.killed(standalone_run, tmp_path, *self.RUN, "-t", "1") == 5
        rows = [line.split(" ; ")[1].strip()
                for line in (tmp_path / "a.csv").read_text().splitlines()]
        assert rows == ["2.0000", "3.0000", "4.0000", "5.0000"]

    def test_a_pps_run_ends_too(self, standalone_run, tmp_path):
        # Its timestamp sender was forked with the queue open as well.
        self.killed(standalone_run, tmp_path, "-f", "a.csv", hook=PPS_RUN)

    def test_a_records_run_writes_its_last_lines(self, standalone_run, tmp_path):
        hook = '''\
def lines(self, chunk):
    self.decode(chunk)  # stops at the fifth
    return [str(int.from_bytes(chunk[:4], "big"))]


Device.plain_lines = True
Device.lines = lines
Device.final_lines = lambda self: ["summary"]
'''
        last = self.killed(standalone_run, tmp_path, "--driver", "mcp39f", "-f", "a.csv", hook=hook,
                           chunk_bytes=10_000)
        assert (tmp_path / "a.csv").read_text().splitlines() == [
            *(str(number) for number in range(1, last + 1)), "summary"]

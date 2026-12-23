"""The --hold session of monitor.py: the DUT stays powered across acquisitions (ADR 0014).

Each test runs the real :func:`monitor.hold_until_ended` in a child Python with
a fake device, so its acquisitions fork real workers and its signals are real,
and the test talks to it as the service does: JSON commands on its stdin, JSON
events on its stdout. The pytest process itself forks nothing.
"""

import json
import logging
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import monitor

REPO = Path(monitor.__file__).parent

# The hold with a device that records the calls the hold makes on it, one per
# line in CALLS. Its reader reads forever ("endless"), or, at its fifth read,
# sends the hold SIGTERM, which ends it ("term"), or creates READING, for the
# test to abort the run (Hold.abort): "abort". A "stubborn" reader does too,
# notes the abort's SIGTERM, survives it, and asks for a second abort. The
# device's first start ("start-fails") or first stop ("stop-fails") raises, as
# a unit lost on its serial port would. It does in "lost-term" too, and the
# collector that start had forked loses the first SIGTERM it is sent, as one
# that reaches a worker still being forked from the hold is lost (ADR 0014 A4),
# and notes it ("lost"). In "exited", that first start raises only once the
# collector has exited by itself. A "bulk" reader reads 64 KiB at a time,
# more than the queue's pipe holds; a "stuck" one does too, for a collector
# whose decoding never returns, and creates READING at its fifth. A "dying" one
# does as "stuck" does, but its collector exits with code 4, a generic failure
# (2 and 3 are named ends, ADR 0017 and its amendment 1), once the reader has
# stopped reading (STOPPED). A "no-pps" run is a PPS/PTP one on the real
# collector, whose D0 never sees an edge: its sender only waits, and each read
# decodes to one second of samples. A "no-unix-time" one does too, but each
# second opens with a PPS pulse on D0 and D1 stays idle: its labels never
# anchor; each of its decodes is noted in DECODES. The first run's reader fails
# at its fifth read: with a raw error ("crash"), with a driver error
# ("driver-error"), or killed ("killed"), its last read delivered. The first
# run's collector stops itself (SIGSTOP) at its first chunk in the "stalled"
# modes, its PID in COLLECTOR; the reader, its PID in READER, notes each read in
# READS. It reads as a "bulk" one in "stalled". In "stalled-last", its second
# read is its last, as if a stop came during it, and leaves 65000 bytes in the
# pipe: the reader can exit, but no None fits behind. "stalled-late" does as
# "stalled-last" does, but the device's stop kills the collector, and is_alive()
# says True once more of a worker that has ended, as it can for an instant once
# its sentinel is ready. In "slow-feeder", the hold's queue feeder threads take
# half a second more to end.
HOLD = '''\
import os, signal, sys, time
from contextlib import contextmanager
sys.path.insert(0, sys.argv[3])
import monitor
from drivers.errors import DeviceInitError

CALLS, MODE = sys.argv[1], sys.argv[2]
READING = os.path.join(os.path.dirname(CALLS), "reading")
STOPPED = os.path.join(os.path.dirname(CALLS), "stopped")
DECODES = os.path.join(os.path.dirname(CALLS), "decodes")
COLLECTOR = os.path.join(os.path.dirname(CALLS), "collector")
READER = os.path.join(os.path.dirname(CALLS), "reader")
READS = os.path.join(os.path.dirname(CALLS), "reads")


class Device:
    sample_rate_hz = 100_000

    def __init__(self):
        self.reads = 0
        self.starts = 0
        self.stops = 0

    def _note(self, call):
        with open(CALLS, "a") as f:
            f.write(call + "\\n")

    def power_on(self):
        self._note("power_on")

    def power_off(self):
        self._note("power_off")

    def start(self):
        self._note("start")
        self.starts += 1
        if MODE == "exited" and self.starts == 1:
            # The collector, the hold's only child, has exited, left unreaped.
            os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOWAIT)
        if MODE in ("start-fails", "lost-term", "exited") and self.starts == 1:
            raise OSError(5, "write failed")

    def stop(self):
        self._note("stop")
        self.stops += 1
        if MODE == "stop-fails" and self.stops == 1:
            raise OSError(5, "write failed")
        if MODE == "stalled-late" and self.stops == 1:
            with open(COLLECTOR) as f:
                collector = int(f.read())
            os.kill(collector, signal.SIGKILL)
            os.waitid(os.P_PID, collector, os.WEXITED | os.WNOWAIT)

    def close(self):
        self._note("close")

    @contextmanager
    def reader_session(self):
        yield
        if MODE == "dying":
            open(STOPPED, "w").close()

    def _stalled_read(self):
        if self.reads == 1:
            with open(READER, "w") as f:
                f.write(str(os.getpid()))
        with open(READS, "a") as f:
            f.write("read\\n")
        time.sleep(0.01)
        if MODE == "stalled":
            return b"x" * 65536
        if self.reads == 1:
            return b"x"
        while not (os.path.exists(COLLECTOR) and os.path.getsize(COLLECTOR)):
            time.sleep(0.01)
        os.kill(os.getpid(), signal.SIGALRM)
        return b"x" * 65000

    def read(self):
        self.reads += 1
        if MODE.startswith("stalled") and self.starts == 1:
            return self._stalled_read()
        if self.reads == 5 and MODE == "stubborn":
            signal.signal(signal.SIGTERM, self._on_abort)
        if self.reads == 5 and MODE == "term":
            os.kill(os.getppid(), signal.SIGTERM)
        if self.reads == 5 and MODE in ("abort", "stubborn", "stuck", "dying"):
            open(READING, "w").close()
        if self.reads == 5 and self.starts == 1:
            if MODE == "crash":
                raise OSError(5, "Input/output error")
            if MODE == "driver-error":
                raise DeviceInitError("unit lost", driver="ppk2", model="PPK2")
            if MODE == "killed":
                time.sleep(0.5)
                os.kill(os.getpid(), signal.SIGKILL)
        time.sleep(0.01)
        return b"x" * 65536 if MODE in ("bulk", "stuck", "dying") else b"chunk"

    def _on_abort(self, signum, stack):
        # Asked from here, the second abort cannot merge with the first.
        self._note("sigterm")
        os.kill(os.getppid(), signal.SIGUSR2)

    def decode(self, chunk):
        # The first run's collector is forked before the device's first start.
        if MODE.startswith("stalled") and self.starts == 0 and not os.path.exists(COLLECTOR):
            with open(COLLECTOR, "w") as f:
                f.write(str(os.getpid()))
            os.kill(os.getpid(), signal.SIGSTOP)
        if MODE == "stuck":
            time.sleep(3600)
        if MODE == "dying":
            while not os.path.exists(STOPPED):
                time.sleep(0.01)
            os._exit(4)
        if MODE == "no-pps":
            return [1000.0] * 100_000, [0] * 100_000, [1] * 100_000
        if MODE == "no-unix-time":
            with open(DECODES, "a") as f:
                f.write("decode\\n")
            return [1000.0] * 100_000, [0] * 10 + [1] * 4 + [0] * 99_986, [1] * 100_000
        # 1000 samples per 10 ms read: the 100 kS/s of a real unit, so a run
        # outlasts the collector's warm-up.
        return [1000.0] * 1000, [0] * 1000, [0] * 1000


if MODE in ("no-pps", "no-unix-time"):
    monitor.UNIX_TIME_AVAILABLE = True
    monitor.unix_time = lambda: time.sleep(3600)
if MODE == "stalled-late":
    Process = monitor.MP_CONTEXT.Process
    is_alive = Process.is_alive
    said = set()

    def late_is_alive(self):
        if is_alive(self):
            return True
        late = self.pid not in said
        said.add(self.pid)
        return late

    Process.is_alive = late_is_alive
if MODE == "slow-feeder":
    from multiprocessing.queues import Queue
    feed, hold_pid = Queue._feed, os.getpid()

    def slow_feed(*args):
        feed(*args)
        if os.getpid() == hold_pid:
            time.sleep(0.5)

    Queue._feed = staticmethod(slow_feed)
if MODE == "lost-term":
    # Only the hold's first fork, the collector of the start that fails.
    # SIGTERM stays blocked across that fork, so the child is born with it
    # blocked and takes the first one before its own code runs: lost, however
    # soon or late it is sent and however many CPUs there are. Later SIGTERMs
    # meet the handler it inherited from the hold, as any worker's do.
    forks = []

    def block_term():
        if not forks:
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})

    def unblock_term_in_hold():
        if not forks:
            forks.append(os.getpid())
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})

    def lose_first_term():
        if not forks:
            if signal.sigtimedwait({signal.SIGTERM}, 10) is not None:
                with open(CALLS, "a") as f:
                    f.write("lost\\n")
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})

    os.register_at_fork(before=block_term, after_in_parent=unblock_term_in_hold,
                        after_in_child=lose_first_term)
monitor.hold_until_ended(monitor.process_arguments(["--hold"]), Device(), "SERIAL1")
'''

ENDED = {"event": "ended", "aborted": False, "error": None}
ABORTED = {"event": "ended", "aborted": True, "error": None}


def run_argv(out: Path, *extra: str) -> list[str]:
    """An acquisition's options as the service sends them, writing to ``out``."""
    return [*extra, "--no-pps-ptp", "-s", "1000", "-f", str(out)]


def running(tmp_path: Path) -> list[int]:
    """The live processes running this test's hold script: the hold and its workers.

    A worker is forked, so it shows the hold's command line; an ended one, a
    zombie until it is reaped, shows none.
    """
    script = str(tmp_path / "hold.py").encode()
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


def children(pid: int) -> list[int]:
    """The processes whose parent is ``pid``, running or ended and not yet reaped (zombies)."""
    pids = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue  # ended meanwhile
            # After the command name, which may hold spaces: state, then parent PID.
            if int(stat.rpartition(")")[2].split()[1]) == pid:
                pids.append(int(entry.name))
    return pids


def process_state(pid: int) -> str:
    """The state letter /proc gives ``pid``: T once a SIGSTOP stopped it."""
    return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]


def sigterm_pending(pid: int) -> bool:
    """Whether a SIGTERM sent to ``pid`` waits for it to go on."""
    status = Path(f"/proc/{pid}/status").read_text()
    pending = int(status.partition("ShdPnd:")[2].split()[0], 16)
    return bool(pending & 1 << (signal.SIGTERM - 1))


class Hold:
    """A running hold, driven through its stdin and stdout."""

    def __init__(self, tmp_path: Path, mode: str):
        script = tmp_path / "hold.py"
        script.write_text(HOLD)
        self.dir = tmp_path
        self.calls_file = tmp_path / "calls.txt"
        self.stderr = open(tmp_path / "stderr.txt", "wb")
        # Unbuffered: select() on the pipe then sees every event that arrived.
        # Its own session, as the service starts it: it leads a process group,
        # which the workers it forks join, and close() kills them all.
        self.proc = subprocess.Popen(
            [sys.executable, str(script), str(self.calls_file), mode, str(REPO)],
            cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr,
            bufsize=0, start_new_session=True)

    def send(self, command: dict | bytes) -> None:
        line = command if isinstance(command, bytes) else json.dumps(command).encode()
        self.proc.stdin.write(line + b"\n")

    def event(self, timeout: float = 10.0) -> dict:
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        assert ready, "no event from the hold"
        line = self.proc.stdout.readline()
        assert line, "the hold's output ended"
        return json.loads(line)

    def wait_reading(self, timeout: float = 10.0) -> None:
        """Wait for the run's reader to create READING."""
        reading = self.dir / "reading"
        deadline = time.monotonic() + timeout
        while not reading.exists():
            assert time.monotonic() < deadline, "the reader never read"
            time.sleep(0.01)
        reading.unlink()

    def abort(self, timeout: float = 10.0) -> None:
        """Abort the run once its reader reads, as the service does: after ``started``.

        Not from the reader: its signal could reach the hold before the hold
        has recorded the run it is starting, and find no run to abort.
        """
        self.wait_reading(timeout)
        os.kill(self.proc.pid, signal.SIGUSR2)

    def until(self, ready, what: str, timeout: float = 10.0) -> None:
        """Wait for ``ready()``."""
        deadline = time.monotonic() + timeout
        while not ready():
            assert time.monotonic() < deadline, f"never: {what}"
            time.sleep(0.01)

    def stalled_run(self, more_reads: int = 0) -> tuple[int, int]:
        """Start a "stalled" mode's first run; the PIDs of its reader and its stopped collector.

        ``more_reads`` are waited for then: ten fill the pipe with a part of
        the first.
        """
        self.send({"cmd": "start", "argv": run_argv(self.dir / "a.csv")})
        assert self.event() == {"event": "started"}
        pid_file = self.dir / "collector"
        self.until(lambda: pid_file.exists() and pid_file.read_text(), "a chunk decoded")
        collector = int(pid_file.read_text())
        self.until(lambda: process_state(collector) == "T", "the collector stopped")
        reads = self.dir / "reads"
        wanted = reads.read_text().count("\n") + more_reads
        self.until(lambda: reads.read_text().count("\n") >= wanted, f"{wanted} reads")
        return int((self.dir / "reader").read_text()), collector

    def goes_on(self) -> None:
        """The DUT is still powered, the next run works, and the hold ends with status 0."""
        assert self.calls() == ["start", "stop"]
        assert self.pid_file() == self.own_pid_file
        self.send({"cmd": "start", "argv": run_argv(self.dir / "b.csv", "-t", "1")})
        assert self.event() == {"event": "started"}
        assert self.event() == ENDED
        assert " ; " in (self.dir / "b.csv").read_text()
        self.proc.stdin.close()
        assert self.proc.wait(timeout=10) == 0
        assert self.calls() == ["start", "stop", "start", "stop", "power_off", "close"]

    def log(self) -> str:
        return (self.dir / "stderr.txt").read_text()

    def calls(self) -> list[str]:
        return self.calls_file.read_text().split() if self.calls_file.exists() else []

    def pid_file(self) -> str | None:
        path = self.dir / "process.pid"
        return path.read_text() if path.exists() else None

    @property
    def own_pid_file(self) -> str:
        """The hold's process.pid: its PID, then its kind (ADR 0020)."""
        return f"{self.proc.pid}\nhold\n"

    def close(self) -> None:
        # The whole group: a run a failing test left going would otherwise
        # outlive the hold, and an endless reader read forever. Killed before
        # the hold is reaped, while its PID keeps the group's ID reserved, as
        # the service's stop does; a hold the test reaped had ended its runs.
        if self.proc.returncode is None:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()
        for stream in (self.proc.stdin, self.proc.stdout, self.stderr):
            stream.close()


@pytest.fixture
def hold(tmp_path):
    holds = []

    def start(mode: str = "endless") -> Hold:
        holds.append(Hold(tmp_path, mode))
        assert holds[-1].event() == {"event": "ready", "serial": "SERIAL1"}
        return holds[-1]

    yield start
    for running in holds:
        running.close()


def test_acquisitions_start_and_stop_while_the_dut_stays_powered(hold, tmp_path):
    h = hold()
    # The hold owns the unit: --power-off and the startup check find it here,
    # and its kind makes --stop refuse it (ADR 0020).
    assert h.pid_file() == h.own_pid_file

    # A timed run ends on its own.
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    # Another, at another rate, until stopped.
    h.send({"cmd": "start", "argv": ["--no-pps-ptp", "-s", "100", "-f", str(tmp_path / "b.csv")]})
    assert h.event() == {"event": "started"}
    h.send({"cmd": "stop"})
    assert h.event() == ENDED
    assert h.pid_file() == h.own_pid_file
    # Measuring started and stopped twice; the DUT was never powered off.
    assert h.calls() == ["start", "stop", "start", "stop"]

    h.proc.stdin.close()  # end of input ends the hold
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "start", "stop", "power_off", "close"]
    assert h.pid_file() is None
    assert " ; " in (tmp_path / "a.csv").read_text()
    # At its own rate, not the hold's: -s 1000 puts its rows 1 ms apart.
    rows = (tmp_path / "a.csv").read_text().splitlines()
    first, second = (float(row.split(" ; ")[0]) for row in rows[:2])
    assert round(second - first, 4) == 0.001


@pytest.mark.parametrize(("command", "message"), [
    ({"cmd": "start", "argv": ["-m", "source_meter", "--no-pps-ptp", "-f", "x.csv"]},
     "-m cannot be given to an acquisition inside a hold"),
    ({"cmd": "start", "argv": ["--device", "S2", "-v", "3300", "--no-pps-ptp", "-f", "x.csv"]},
     "--device, -v cannot be given to an acquisition inside a hold"),
    ({"cmd": "start", "argv": ["--no-pps-ptp"]},
     "an acquisition inside a hold writes to --output-addr or -f: stdout carries the hold's events"),
    ({"cmd": "start", "argv": ["--bogus"]}, "invalid acquisition options: --bogus"),
    ({"cmd": "start", "argv": "-s 1000"}, "'argv' must be a list of strings"),
    ({"cmd": "start", "argv": ["-s", 1000]}, "'argv' must be a list of strings"),
    ({"cmd": "start", "argv": ["--power-off", "--no-pps-ptp", "-f", "x.csv"]},
     "--power-off cannot be given to an acquisition inside a hold"),
    ({"cmd": "stop"}, "no acquisition is running"),
    ({"cmd": "reset"}, "unknown command 'reset'"),
    ({"argv": ["-s", "1000"]}, "unknown command None"),
    # A records driver's options (ADR 0021): never a run's inside a hold.
    ({"cmd": "start", "argv": ["--format", "rich", "--no-pps-ptp", "-f", "x.csv"]},
     "--format cannot be given to an acquisition inside a hold"),
    ({"cmd": "start", "argv": ["--format", "legacy", "--no-pps-ptp", "-f", "x.csv"]},
     "--format cannot be given to an acquisition inside a hold"),
    ({"cmd": "start", "argv": ["--driver-config", "a.toml", "--no-pps-ptp", "-f", "x.csv"]},
     "--driver-config cannot be given to an acquisition inside a hold"),
    ({"cmd": "start", "argv": ["--channels", "m1.ch1", "--no-pps-ptp", "-f", "x.csv"]},
     "--channels cannot be given to an acquisition inside a hold"),
], ids=["mode", "device-voltage", "stdout", "bad-option", "argv-type", "argv-item", "power-off",
        "stop-idle", "unknown", "no-cmd", "format-rich", "format-legacy", "adecwatts-config",
        "adecwatts-channels"])
def test_a_refused_command_leaves_the_hold_as_it_was(hold, tmp_path, command, message):
    # The refusal names the command refused (ADR 0020), so the service never
    # takes a stop's refusal for that of a start sent after it.
    h = hold()
    h.send(command)
    assert h.event() == {"event": "rejected", "cmd": command.get("cmd"), "message": message}
    assert h.calls() == []
    assert not (tmp_path / "x.csv").exists()

    # Still holding, and still able to acquire.
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "power_off", "close"]


@pytest.mark.parametrize(("argv", "message"), [
    (["--stop", "-f", "x.csv"], "--stop cannot be given to an acquisition inside a hold"),
    (["--power-off", "-f", "x.csv"], "--power-off cannot be given to an acquisition inside a hold"),
    (["--check", "-f", "x.csv"], "--check cannot be given to an acquisition inside a hold"),
    (["--list-drivers", "-f", "x.csv"], "--list-drivers cannot be given to an acquisition inside a hold"),
    (["--driver", "picoscope", "-f", "x.csv"], "--driver cannot be given to an acquisition inside a hold"),
    (["--pico-range-mv", "1000", "-f", "x.csv"],
     "--pico-range-mv cannot be given to an acquisition inside a hold"),
    (["--pico-shunt-ohm", "1", "-f", "x.csv"],
     "--pico-shunt-ohm cannot be given to an acquisition inside a hold"),
    (["--pico-gain", "12", "-f", "x.csv"], "--pico-gain cannot be given to an acquisition inside a hold"),
    # Without -f, which the parser refuses with either mode before the hold looks.
    (["-P"], "-P cannot be given to an acquisition inside a hold"),
    (["--hold"], "--hold cannot be given to an acquisition inside a hold"),
    # A records driver's options (ADR 0021), whichever --format.
    (["--format", "legacy", "-f", "x.csv"], "--format cannot be given to an acquisition inside a hold"),
    (["--format", "rich", "-f", "x.csv"], "--format cannot be given to an acquisition inside a hold"),
    (["--driver-config", "a.toml", "-f", "x.csv"],
     "--driver-config cannot be given to an acquisition inside a hold"),
    (["--channels", "m1.ch1", "-f", "x.csv"],
     "--channels cannot be given to an acquisition inside a hold"),
    # Given empty, they are still given.
    (["--driver-config", "", "-f", "x.csv"],
     "--driver-config cannot be given to an acquisition inside a hold"),
    (["--channels", "", "-f", "x.csv"],
     "--channels cannot be given to an acquisition inside a hold"),
], ids=["stop", "power-off", "check", "list-drivers", "driver", "pico-range", "pico-shunt",
        "pico-gain", "power-only", "hold", "format-legacy", "format-rich", "adecwatts-config",
        "adecwatts-channels", "adecwatts-config-empty", "adecwatts-channels-empty"])
def test_a_run_cannot_take_what_the_hold_owns(argv, message):
    # The hold's driver and unit, and the actions that are not an acquisition.
    hold = monitor.process_arguments(["--hold", "--no-pps-ptp"])
    with pytest.raises(monitor.HoldCommandError) as exc:
        monitor._hold_run_config(hold, [*argv, "--no-pps-ptp"])
    assert str(exc.value) == message


def test_a_run_given_every_records_option_is_refused_naming_each():
    hold = monitor.process_arguments(["--hold", "--no-pps-ptp"])
    with pytest.raises(monitor.HoldCommandError) as exc:
        monitor._hold_run_config(hold, ["--format", "rich", "--driver-config", "a.toml",
                                        "--channels", "m1.ch1", "--no-pps-ptp", "-f", "x.csv"])
    options, separator, rest = str(exc.value).partition(" cannot be given")
    assert (separator, rest) == (" cannot be given", " to an acquisition inside a hold")
    assert sorted(options.split(", ")) == ["--channels", "--driver-config", "--format"]


@pytest.mark.parametrize(("samples", "expected"), [([], 100_000), (["-s", "1000"], 1000),
                                                   (["-s", "100"], 100)],
                         ids=["omitted", "1000", "100"])
def test_a_runs_samples_resolve_as_on_the_command_line(samples, expected):
    # The hold's driver is the PPK2, a samples driver: an omitted -s is
    # DEFAULT_SAMPLES (ADR 0021, 3).
    hold = monitor.process_arguments(["--hold", "--no-pps-ptp"])
    assert monitor._hold_run_config(hold, [*samples, "--no-pps-ptp", "-f", "x.csv"]).samples == expected


@pytest.mark.parametrize(("hold_options", "refusal"), [
    ([], None),
    (["-m", "ampere_meter"], None),
    (["-m", "source_meter"], "acquisitions inside a hold need ampere_meter; this hold is in source_meter"),
], ids=["default", "ampere", "source"])
def test_only_an_ampere_meter_hold_runs_acquisitions(hold_options, refusal):
    # As the service enforces it: a source-meter hold is undecided (ADR 0014).
    hold = monitor.process_arguments(["--hold", *hold_options, "--no-pps-ptp"])
    argv = ["--no-pps-ptp", "-f", "x.csv"]
    if refusal is None:
        assert monitor._hold_run_config(hold, argv).file == "x.csv"
    else:
        with pytest.raises(monitor.HoldCommandError) as exc:
            monitor._hold_run_config(hold, argv)
        assert str(exc.value) == refusal


def test_a_command_that_is_not_json_is_refused(hold):
    # Not readable as a command: the refusal names none (``cmd`` null, ADR 0020).
    h = hold()
    h.send(b"start")
    assert h.event() == {"event": "rejected", "cmd": None,
                         "message": "not a JSON command: Expecting value: line 1 column 1 (char 0)"}
    # JSON, but not a command object.
    h.send(b"[1]")
    assert h.event() == {"event": "rejected", "cmd": None, "message": "unknown command None"}
    h.send(b'{"cmd": "stop"')  # a stop, cut short: not JSON either
    assert h.event()["cmd"] is None
    h.send({"cmd": "start", "argv": ["-s", "1000"]})
    assert h.event() == {"event": "rejected", "cmd": "start",  # stdout is the hold's
                         "message": "an acquisition inside a hold writes to --output-addr or -f: "
                                    "stdout carries the hold's events"}
    assert h.calls() == []


def test_each_run_logs_at_its_own_level(hold, tmp_path):
    # -d is the run's: the hold returns to its own level once the run ends.
    h = hold()
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv", "-t", "1", "-d")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    debug_run = h.log()
    assert "DEBUG:Reader:Reader process finished." in debug_run

    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    assert h.log() == debug_run


@pytest.mark.parametrize(("mode", "events"), [
    ("endless", [{"event": "started"}, ENDED]),
    ("start-fails", [{"event": "rejected", "cmd": "start",
                      "message": "the acquisition could not start: [Errno 5] write failed"}]),
], ids=["ended", "refused"])
def test_the_hold_returns_to_its_own_level_after_a_run(hold, tmp_path, mode, events):
    # The run's -d ends with it, whether it ran or could not start: what the
    # hold logs next, its INFO teardown included, is at its own level again.
    h = hold(mode)
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv", "-t", "1", "-d")})
    assert [h.event() for _ in events] == events
    after_run = h.log()
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.log() == after_run


@pytest.mark.parametrize("option", ["-h", "--help"])
def test_a_help_option_is_refused_without_writing_to_the_events(hold, tmp_path, option):
    h = hold()
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv", option)})
    # The next line on stdout is the refusal, not argparse's help.
    assert h.event() == {"event": "rejected", "cmd": "start",
                         "message": "invalid acquisition options: "
                                    + " ".join(run_argv(tmp_path / "a.csv", option))}


def test_parsing_a_run_leaves_the_logging_as_it_was():
    root = logging.getLogger()
    level, handlers = root.level, list(root.handlers)
    hold = monitor.process_arguments(["--hold", "--no-pps-ptp"])
    run = monitor._hold_run_config(hold, ["-d", "-V", "--no-pps-ptp", "-f", "x.csv"])
    assert (run.debug, run.verbose) == (True, True)
    assert (root.level, root.handlers) == (level, handlers)


def test_commands_are_carried_out_whatever_the_reads(hold):
    # Two whole commands and the start of a third in one write, which a single
    # read takes whole (a pipe write under PIPE_BUF is atomic): each whole one is
    # carried out in order, and the third waits for the rest of its line.
    h = hold()
    h.proc.stdin.write(b'{"cmd": "stop"}\n{"cmd": "reset"}\n{"cmd": "st')
    assert h.event() == {"event": "rejected", "cmd": "stop", "message": "no acquisition is running"}
    assert h.event() == {"event": "rejected", "cmd": "reset", "message": "unknown command 'reset'"}
    h.proc.stdin.write(b'op"}\n')
    assert h.event() == {"event": "rejected", "cmd": "stop", "message": "no acquisition is running"}


def test_a_second_start_is_refused_while_one_runs(hold, tmp_path):
    h = hold()
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv")})
    assert h.event() == {"event": "rejected", "cmd": "start",
                         "message": "an acquisition is already running"}
    h.send({"cmd": "stop"})
    assert h.event() == ENDED


def test_a_stop_refused_after_its_run_ended_changes_nothing_for_the_next_run(hold, tmp_path):
    # The race of ADR 0020 on the hold's side: a run ends by itself, a stop
    # meant for it comes after, then the next start. The stop's refusal names
    # the stop; the next run starts and ends as any other.
    h = hold()
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    h.send({"cmd": "stop"})
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv")})
    assert h.event() == {"event": "rejected", "cmd": "stop", "message": "no acquisition is running"}
    assert h.event() == {"event": "started"}
    h.send({"cmd": "stop"})
    assert h.event() == ENDED
    assert h.calls() == ["start", "stop", "start", "stop"]  # the DUT never powered off
    assert h.pid_file() == h.own_pid_file


def test_an_abort_ends_the_run_and_keeps_the_hold(hold, tmp_path):
    # The run is aborted (SIGUSR2 to the hold) while its reader reads: the
    # reader then dies of the SIGTERM the hold sends its workers, as does the
    # collector, which only the workers' own default dispositions make possible.
    h = hold("abort")
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    h.abort()
    assert h.event() == ABORTED
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv")})
    assert h.event() == {"event": "started"}
    h.abort()
    assert h.event() == ABORTED
    assert h.calls() == ["start", "stop", "start", "stop"]
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "start", "stop", "power_off", "close"]


def test_a_second_abort_kills_a_run_deaf_to_the_first(hold, tmp_path):
    # The first abort is a SIGTERM, which this reader survives; the second, a
    # SIGKILL, ends the run, and the hold goes on.
    h = hold("stubborn")
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    h.abort()
    assert h.event() == ABORTED
    assert h.calls() == ["start", "sigterm", "stop"]
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "sigterm", "stop", "power_off", "close"]


def test_an_abort_signals_the_workers_through_the_process_api(monkeypatch):
    # Its returncode guard skips a worker the teardown has already reaped,
    # whose PID another process may have taken by then; a raw os.kill would not.
    sent = []

    class Worker:
        def __init__(self, name):
            self.name = name

        def terminate(self):
            sent.append(("terminate", self.name))

        def kill(self):
            sent.append(("kill", self.name))

    def kill(pid, sig):
        raise AssertionError("os.kill bypasses the reaped-worker guard")

    monkeypatch.setattr(monitor.os, "kill", kill)
    run = monitor.HoldRun(config=None, queue=None,
                          workers=monitor.Workers(reader=Worker("reader"),
                                                  collector=Worker("collector"),
                                                  unix_time=Worker("unix_time"),
                                                  reader_failure=None))
    monitor._abort_run(run)
    monitor._abort_run(run)
    names = ["reader", "collector", "unix_time"]
    assert sent == [("terminate", name) for name in names] + [("kill", name) for name in names]
    assert run.aborts == 2


def test_an_abort_with_no_run_changes_nothing(hold):
    # The service can abort a run that has just ended.
    h = hold()
    os.kill(h.proc.pid, signal.SIGUSR2)
    h.send({"cmd": "stop"})  # answered once the hold has taken the signal
    assert h.event() == {"event": "rejected", "cmd": "stop", "message": "no acquisition is running"}
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["power_off", "close"]


def test_a_start_the_device_fails_is_refused_and_the_hold_goes_on(hold, tmp_path):
    # The collector was already forked when the device failed: it is released,
    # or the hold could never exit (multiprocessing joins its children at exit).
    h = hold("start-fails")
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "rejected", "cmd": "start",
                         "message": "the acquisition could not start: [Errno 5] write failed"}
    assert h.calls() == ["start"]
    assert h.pid_file() == h.own_pid_file

    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "start", "stop", "power_off", "close"]


def test_a_start_the_device_fails_ends_a_collector_that_lost_its_sigterm(hold, tmp_path):
    # The device failed right after the collector's fork, so the release's
    # SIGTERM reached a collector still being forked: lost. A single SIGTERM
    # and an unbounded join then left the hold waiting forever, the command
    # never answered (CI, CPU-limited k8s runner). It must be repeated.
    h = hold("lost-term")
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "rejected", "cmd": "start",
                         "message": "the acquisition could not start: [Errno 5] write failed"}
    # The collector did lose a SIGTERM, and is gone; measuring never started,
    # so the device was not stopped.
    assert h.calls() == ["start", "lost"]
    # Ended and reaped: not even a zombie left.
    assert children(h.proc.pid) == []
    assert h.pid_file() == h.own_pid_file

    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "lost", "start", "stop", "power_off", "close"]


def test_a_start_the_device_fails_after_its_collector_exited_is_refused(hold, tmp_path):
    # Its output missing, the collector exited by itself before the device
    # failed: the release meets a worker already ended, which must not hold
    # it up nor change the error the start is refused with.
    h = hold("exited")
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "missing" / "a.csv")})
    assert h.event() == {"event": "rejected", "cmd": "start",
                         "message": "the acquisition could not start: [Errno 5] write failed"}
    assert h.calls() == ["start"]
    assert children(h.proc.pid) == []
    assert h.pid_file() == h.own_pid_file

    # The hold goes on; its next run's workers are its children until it ends.
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv")})
    assert h.event() == {"event": "started"}
    assert len(children(h.proc.pid)) == 2  # its collector and its reader
    h.send({"cmd": "stop"})
    assert h.event() == ENDED
    assert children(h.proc.pid) == []
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "start", "stop", "power_off", "close"]


def test_children_lists_a_child_that_ended_and_is_not_yet_reaped():
    # What "not even a zombie left" rests on: an ended child stays listed
    # until its parent reaps it.
    child = subprocess.Popen([sys.executable, "-c", ""])
    try:
        stat = Path(f"/proc/{child.pid}/stat")
        deadline = time.monotonic() + 10
        while stat.read_text().rpartition(")")[2].split()[0] != "Z":
            assert time.monotonic() < deadline, "the child never ended"
            time.sleep(0.01)
        assert child.pid in children(os.getpid())
    finally:
        child.kill()
        child.wait(timeout=10)
    assert child.pid not in children(os.getpid())


def test_a_teardown_the_device_fails_ends_the_run_and_the_hold_goes_on(hold, tmp_path):
    h = hold("stop-fails")
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == {"event": "ended", "aborted": False,
                         "error": "the acquisition's teardown failed: [Errno 5] write failed"}
    # The collector was still released: what it had measured is written out.
    assert " ; " in (tmp_path / "a.csv").read_text()
    assert h.pid_file() == h.own_pid_file

    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "start", "stop", "power_off", "close"]


@pytest.mark.parametrize("mode", ["endless", "bulk"])
def test_a_run_whose_output_fails_ends_and_leaves_the_hold_its_pid_file(hold, tmp_path, mode):
    # Its collector exits at once, leaving process.pid the hold's: the hold
    # still owns the unit, and --stop must still find it. The run ends on the collector's
    # end: its reader has nobody to read for, and a "bulk" one, whose queue's
    # pipe is full, would never even exit.
    h = hold(mode)
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "missing" / "a.csv")})
    assert h.event() == {"event": "started"}
    assert h.event() == {"event": "ended", "aborted": False,
                         "error": "the acquisition's output ended (collector exit code 1)"}
    assert h.pid_file() == h.own_pid_file

    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0


@pytest.mark.parametrize(("mode", "error"), [
    ("crash", "the acquisition's reader failed (exit code 1)"),
    ("killed", "the acquisition's reader failed (exit code -9)"),
    ("driver-error", "error[device_init_failed]: ppk2/PPK2: unit lost"),
])
def test_a_run_whose_reader_fails_ends_with_its_error_and_the_hold_goes_on(hold, tmp_path, mode,
                                                                           error):
    # Not an abort, though a killed reader ends as an aborted one does.
    h = hold(mode)
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    assert h.event() == {"event": "ended", "aborted": False, "error": error}
    assert h.pid_file() == h.own_pid_file

    h.send({"cmd": "start", "argv": run_argv(tmp_path / "b.csv", "-t", "1")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "start", "stop", "power_off", "close"]


def test_a_run_without_a_pps_edge_ends_and_keeps_the_dut_powered(hold, tmp_path):
    # Its collector ends it on a D0 without a PPS edge (ADR 0017): `ended`
    # names the cause, and the hold goes on, the DUT powered, until it ends.
    h = hold("no-pps")
    h.send({"cmd": "start", "argv": ["-s", "1000", "-f", str(tmp_path / "a.csv")]})
    assert h.event() == {"event": "started"}
    assert h.event() == {"event": "ended", "aborted": False,
                         "error": "the acquisition ended: no PPS edge on D0 for 10 s "
                                  "(collector exit code 2)"}
    assert h.pid_file() == h.own_pid_file
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "power_off", "close"]


def test_a_run_whose_labels_never_anchor_ends_and_keeps_the_dut_powered(hold, tmp_path):
    # Its collector ends it once 10 s of samples have passed without an on-time
    # Unix time (ADR 0017 amendment 1): `ended` names the cause, nothing is
    # written, and the hold goes on, the DUT powered, until it ends.
    h = hold("no-unix-time")
    h.send({"cmd": "start", "argv": ["-s", "1000", "-f", str(tmp_path / "a.csv")]})
    assert h.event() == {"event": "started"}
    assert h.event() == {"event": "ended", "aborted": False,
                         "error": "the acquisition ended: no on-time Unix time on D1 for 10 s "
                                  "(collector exit code 3)"}
    # The eleventh second of samples (1 100 000) is the first past 1 000 000:
    # the limit is the PPK2's 10 s, not tied to -s 1000.
    assert (tmp_path / "decodes").read_text().split() == ["decode"] * 11
    assert (tmp_path / "a.csv").read_text() == ""
    assert h.pid_file() == h.own_pid_file
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "power_off", "close"]
    assert h.log().count(
        "no on-time Unix time on D1 for 10 s: ending the acquisition") == 1


def test_a_run_whose_output_ends_during_its_stop_ends(hold, tmp_path):
    # The collector stalls, so the queue's pipe is full when `stop` reaches the
    # reader, whose exit then waits for the collector to read; the collector
    # exits instead, with a generic failure's code. The stop must not wait for
    # that reader forever.
    h = hold("dying")
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    h.wait_reading()
    h.send({"cmd": "stop"})
    assert h.event() == {"event": "ended", "aborted": False,
                         "error": "the acquisition's output ended (collector exit code 4)"}
    assert h.pid_file() == h.own_pid_file
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "power_off", "close"]


COLLECTOR_KILLED = {"event": "ended", "aborted": False,
                    "error": "the acquisition's output ended (collector exit code -9)"}
READER_KILLED = {"event": "ended", "aborted": False,
                 "error": "the acquisition's reader failed (exit code -9)"}


def test_a_run_whose_collector_is_just_ending_ends(hold):
    # Killed with the pipe full, its reader ended, the collector is still said
    # to be alive as the teardown reaches it: a None queued for it would never
    # leave, nor the thread that writes it, in the hold that later runs fork from.
    h = hold("stalled-late")
    h.send({"cmd": "start", "argv": run_argv(h.dir / "a.csv")})
    assert h.event() == {"event": "started"}
    assert h.event() == COLLECTOR_KILLED
    assert len(os.listdir(f"/proc/{h.proc.pid}/task")) == 1
    h.goes_on()


def test_a_run_that_ends_normally_leaves_the_hold_single_threaded(hold):
    # The thread that sent the None is waited for, however long it takes to end.
    h = hold("slow-feeder")
    h.send({"cmd": "start", "argv": run_argv(h.dir / "a.csv")})
    assert h.event() == {"event": "started"}
    h.send({"cmd": "stop"})
    assert h.event() == ENDED
    assert len(os.listdir(f"/proc/{h.proc.pid}/task")) == 1


def test_a_run_whose_collector_dies_with_the_none_waiting_for_room_ends(hold):
    # The reader has exited, the device has stopped, and the None waits behind
    # a full pipe for the stopped collector, which is then killed.
    h = hold("stalled-last")
    reader, collector = h.stalled_run()
    h.until(lambda: "stop" in h.calls(), "the device stopped")
    h.until(lambda: not Path(f"/proc/{reader}").exists(), "the reader reaped")
    time.sleep(0.2)  # the None is queued right after
    assert process_state(collector) == "T"
    os.kill(collector, signal.SIGKILL)
    assert h.event() == COLLECTOR_KILLED
    h.goes_on()


def test_a_run_whose_reader_is_killed_with_the_pipe_full_ends(hold):
    # The reader dies holding the queue's lock, a part of a chunk in the pipe:
    # no None can follow it, and no thread may be left trying, in the hold.
    h = hold("stalled")
    reader, collector = h.stalled_run(10)
    os.kill(reader, signal.SIGKILL)
    h.until(lambda: "stop" in h.calls(), "the device stopped")
    time.sleep(0.5)
    assert process_state(collector) == "T"  # waited for
    os.kill(collector, signal.SIGCONT)
    assert h.event(5) == READER_KILLED
    assert len(os.listdir(f"/proc/{h.proc.pid}/task")) == 1
    h.goes_on()


def test_an_abort_ends_the_wait_for_a_killed_readers_collector(hold):
    h = hold("stalled")
    reader, collector = h.stalled_run(10)
    os.kill(reader, signal.SIGKILL)
    h.until(lambda: "stop" in h.calls(), "the device stopped")
    os.kill(h.proc.pid, signal.SIGUSR2)
    # Stopped, the collector takes the abort's SIGTERM only as it goes on.
    h.until(lambda: sigterm_pending(collector), "the abort's SIGTERM")
    os.kill(collector, signal.SIGCONT)
    assert h.event() == ABORTED
    h.goes_on()


def test_an_abort_leaves_the_hold_single_threaded(hold, tmp_path):
    # The collector is stuck and the queue's pipe full when the run is aborted:
    # a sentinel queued for the dead collector would leave the queue's feeder
    # thread blocked in the hold, which every later acquisition forks from.
    h = hold("stuck")
    for name in ("a.csv", "b.csv"):
        h.send({"cmd": "start", "argv": run_argv(tmp_path / name)})
        assert h.event() == {"event": "started"}
        h.abort()
        assert h.event() == ABORTED
        assert len(os.listdir(f"/proc/{h.proc.pid}/task")) == 1
    h.proc.stdin.close()
    assert h.proc.wait(timeout=10) == 0


def test_sigterm_during_a_run_stops_it_then_ends_the_hold(hold, tmp_path):
    h = hold("term")
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    assert h.event() == ENDED  # stopped as by `stop`, not aborted
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "power_off", "close"]
    assert h.pid_file() is None


def test_end_of_input_during_a_run_stops_it_then_ends_the_hold(hold, tmp_path):
    h = hold()
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    h.proc.stdin.close()
    assert h.event() == ENDED
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "power_off", "close"]


@pytest.mark.parametrize("sig", [signal.SIGALRM, signal.SIGTERM, signal.SIGINT],
                         ids=["power-off", "term", "int"])
def test_the_stop_signal_ends_an_idle_hold(hold, sig):
    # SIGALRM is what monitor.py --power-off (and the service's power_off)
    # sends to the PID in process.pid; SIGTERM and SIGINT end the hold too.
    h = hold()
    os.kill(h.proc.pid, sig)
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["power_off", "close"]
    assert h.pid_file() is None


@pytest.mark.parametrize("to", ["group", "main"])
def test_ctrl_c_during_a_run_ends_the_hold(hold, tmp_path, to):
    # A terminal's Ctrl-C reaches the run's workers too, which end in their own
    # way: the run's error is not looked at then.
    h = hold("abort")
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    h.wait_reading()
    if to == "group":
        os.killpg(h.proc.pid, signal.SIGINT)
        assert h.event()["event"] == "ended"
    else:
        os.kill(h.proc.pid, signal.SIGINT)
        assert h.event() == ENDED
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == ["start", "stop", "power_off", "close"]
    assert h.pid_file() is None
    assert running(tmp_path) == []


def monitor_cli(cwd: Path, *argv: str) -> subprocess.CompletedProcess:
    """``monitor.py`` run from another shell in ``cwd``, where the hold wrote its process.pid."""
    return subprocess.run([sys.executable, str(REPO / "monitor.py"), *argv], cwd=cwd,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


def test_stop_from_the_command_line_refuses_a_hold(hold, tmp_path):
    # --stop ends only an acquisition (ADR 0020): a hold holds the DUT power,
    # so it is not signalled, idle or with a run inside, and its file stays.
    h = hold()
    refused = monitor_cli(tmp_path, "--stop")
    assert refused.returncode == 1
    assert "--power-off" in refused.stderr
    assert h.pid_file() == h.own_pid_file

    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    refused = monitor_cli(tmp_path, "--stop")
    assert refused.returncode == 1
    assert "--power-off" in refused.stderr
    assert h.pid_file() == h.own_pid_file
    # Still holding, its run still going: the next event is the end its own stop asks.
    h.send({"cmd": "stop"})
    assert h.event() == ENDED
    h.send({"cmd": "stop"})
    assert h.event() == {"event": "rejected", "cmd": "stop", "message": "no acquisition is running"}
    assert h.calls() == ["start", "stop"]
    assert h.proc.poll() is None


@pytest.mark.parametrize("running", [False, True], ids=["idle", "run-inside"])
def test_power_off_from_the_command_line_ends_the_hold(hold, tmp_path, running):
    # A run inside is stopped first, as by `stop`, then the DUT powered off.
    h = hold()
    if running:
        h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
        assert h.event() == {"event": "started"}
    off = monitor_cli(tmp_path, "--power-off")
    assert off.returncode == 0
    if running:
        assert h.event() == ENDED
    assert h.proc.wait(timeout=10) == 0
    assert h.calls() == (["start", "stop", "power_off", "close"] if running
                         else ["power_off", "close"])
    assert h.pid_file() is None
    # Nothing holds the DUT power any more: nothing to do, no error.
    assert monitor_cli(tmp_path, "--power-off").returncode == 0


def test_closing_a_hold_mid_run_ends_its_workers(hold, tmp_path):
    # What the fixture does after a test that failed mid-run: the workers
    # forked from the hold must not outlive it, and this reader reads forever.
    h = hold()
    h.send({"cmd": "start", "argv": run_argv(tmp_path / "a.csv")})
    assert h.event() == {"event": "started"}
    assert len(running(tmp_path)) == 3  # the hold, its collector and its reader
    h.close()
    # Killed, the workers are reaped by whoever adopted them, soon after.
    deadline = time.monotonic() + 10
    while running(tmp_path) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert running(tmp_path) == []


def test_the_stop_signal_is_repeated_until_the_reader_exits(monkeypatch):
    # A SIGALRM that reaches the reader while it is still being forked is
    # lost (the child clears its pending signals): a stop right after a start
    # left the run, and the hold's teardown, waiting forever.
    class Reader:
        pid = 4242

        def __init__(self):
            self.joins = []

        @property
        def exitcode(self):
            return 0 if len(self.joins) == 3 else None

        def join(self, timeout=None):
            self.joins.append(timeout)

    class Collector:
        exitcode = None

    sent = []
    monkeypatch.setattr(monitor.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    reader = Reader()
    run = monitor.HoldRun(config=None, queue=None,
                          workers=monitor.Workers(reader=reader, collector=Collector(),
                                                  unix_time=None, reader_failure=None))
    monitor._stop_run(run)
    assert sent == [(4242, signal.SIGALRM)] * 3
    # Each wait is bounded: an unbounded one would hang on a lost signal.
    assert reader.joins == [monitor.HOLD_POLL_S] * 3


def test_the_output_end_terminates_the_reader_until_it_exits():
    # A collector whose output fails at once ends while the reader is still
    # being forked: a single SIGTERM could be lost, and the run never end.
    class Worker:
        def __init__(self, exits_after=None):
            self.exits_after = exits_after
            self.terminates = 0
            self.joins = []

        @property
        def exitcode(self):
            return 0 if self.terminates == self.exits_after else None

        def terminate(self):
            self.terminates += 1

        def join(self, timeout=None):
            self.joins.append(timeout)

    reader, unix_time = Worker(exits_after=3), Worker()
    monitor._end_reading(monitor.Workers(reader=reader, collector=None, unix_time=unix_time,
                                         reader_failure=None))
    assert reader.terminates == 3
    assert reader.joins == [monitor.HOLD_POLL_S] * 3
    assert unix_time.terminates == 1

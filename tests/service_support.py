"""Stand-ins and helpers shared by the service tests.

Every scenario runs the real :class:`~service.server.MonitoringService` against a
fake ``monitor.py``: a small script that honours the contract the service relies
on -- connect to ``--output-addr``, record a PID in ``process.pid``, tear down on
SIGALRM -- and nothing else. Each stand-in below breaks exactly one part of that
contract, which is what makes the corresponding failure mode reachable without
hardware. The acquisition stand-ins record a bare PID, as a monitor.py older
than ADR 0020 did; the hold stand-in and ``FAKE_MONITOR_WITH_KIND`` record the
PID then the process's kind, one per line, as monitor.py now does.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from service.server import MonitoringService

# Streams five lines, records its PID, stops on SIGALRM: the nominal acquisition.
FAKE_MONITOR = '''\
import os, signal, socket, sys, time

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

running = {"v": True}
signal.signal(signal.SIGALRM, lambda *a: running.__setitem__("v", False))
signal.signal(signal.SIGTERM, lambda *a: running.__setitem__("v", False))

s = socket.create_connection((host, int(port)))
for i in range(5):
    s.sendall(("1718450000.%06d ; 7.8000\\n" % i).encode())
while running["v"]:
    time.sleep(0.05)
s.close()
'''

# The same, recording its kind after its PID, as monitor.py does (ADR 0020).
FAKE_MONITOR_WITH_KIND = FAKE_MONITOR.replace(
    'f.write(str(os.getpid()))', 'f.write("%d\\nacquisition\\n" % os.getpid())')
assert FAKE_MONITOR_WITH_KIND != FAKE_MONITOR

# The same, but it refuses to start while a process.pid is there, as monitor.py does.
GUARDED_MONITOR = FAKE_MONITOR_WITH_KIND.replace(
    'addr = None\n', 'if os.path.exists("process.pid"):\n    sys.exit(1)\n\naddr = None\n')
assert GUARDED_MONITOR != FAKE_MONITOR_WITH_KIND

# The nominal acquisition, appending the name of each signal it takes to
# signals.txt. SIGWINCH does nothing else: a test's probe. Python runs the
# handlers of pending signals in number order, SIGALRM and SIGTERM before
# SIGWINCH, so once the probe is logged, any stop sent before it is too.
SIGNAL_LOGGING_MONITOR = FAKE_MONITOR.replace(
    'signal.signal(signal.SIGALRM, lambda *a: running.__setitem__("v", False))\n'
    'signal.signal(signal.SIGTERM, lambda *a: running.__setitem__("v", False))\n',
    'def on_signal(signum, frame):\n'
    '    with open("signals.txt", "a") as f:\n'
    '        f.write(signal.Signals(signum).name + "\\n")\n'
    '    if signum != signal.SIGWINCH:\n'
    '        running["v"] = False\n'
    '\n'
    '\n'
    'for sig in (signal.SIGALRM, signal.SIGTERM, signal.SIGWINCH):\n'
    '    signal.signal(sig, on_signal)\n')
assert SIGNAL_LOGGING_MONITOR != FAKE_MONITOR

# Reproduces the full-rate stop leak: a worker child in the same process group
# outlives the graceful window (both ignore the SIGALRM graceful stop), so only a
# group-wide escalation reaps the worker. Mirrors monitor.py's multiprocessing
# workers, one of which holds the PPK2.
LEAKY_MONITOR = '''\
import os, signal, socket, sys, time

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

# Worker child in the same process group; it ignores SIGALRM (the graceful stop),
# so the main-PID-only path would orphan it.
pid = os.fork()
if pid == 0:
    signal.signal(signal.SIGALRM, signal.SIG_IGN)
    while True:
        time.sleep(0.05)
    os._exit(0)

with open("child.pid", "w") as f:
    f.write(str(pid))
with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

# Ignore the graceful SIGALRM so the service must escalate to the process group.
signal.signal(signal.SIGALRM, signal.SIG_IGN)

s = socket.create_connection((host, int(port)))
for i in range(5):
    s.sendall(("1718450000.%06d ; 7.8000\\n" % i).encode())
while True:
    time.sleep(0.05)
'''

# Streams lines stamped a fixed number of seconds in the past, so the delivery lag
# the service reports is a known value. Mirrors a collector running behind real
# time: the payload timeline trails the node clock.
LAGGING_MONITOR = '''\
import os, signal, socket, sys, time

LAG = 4.0

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

running = {"v": True}
signal.signal(signal.SIGALRM, lambda *a: running.__setitem__("v", False))
signal.signal(signal.SIGTERM, lambda *a: running.__setitem__("v", False))

s = socket.create_connection((host, int(port)))
while running["v"]:
    stamp = time.time() - LAG
    s.sendall(("%.6f ; 7.8000\\n" % stamp).encode())
    time.sleep(0.05)
s.close()
'''

# Models the real teardown: after the stop signal it keeps streaming for a while
# (the collector draining its queue backlog) and only then exits. DRAIN_S is
# deliberately longer than the no-progress budget the tests set, so a fixed
# wall-clock budget would cut it off mid-flush.
DRAINING_MONITOR = '''\
import os, signal, socket, sys, time

DRAIN_S = 2.5
TICK = 0.1

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

stopping = {"v": False}
signal.signal(signal.SIGALRM, lambda *a: stopping.__setitem__("v", True))

s = socket.create_connection((host, int(port)))
sent = 0

def emit():
    global sent
    s.sendall(("%.6f ; 7.8000\\n" % time.time()).encode())
    sent += 1

while not stopping["v"]:
    emit()
    time.sleep(TICK)

# The drain: keep flushing measurements that were already acquired.
deadline = time.time() + DRAIN_S
while time.time() < deadline:
    emit()
    time.sleep(TICK)

with open("sent.txt", "w") as f:
    f.write(str(sent))
s.close()
'''

# The same, but its drain lasts until the test creates release-stop (at most
# 30 s), and it appends each SIGALRM it takes, a stop's signal, to alarms.txt.
GATED_DRAINING_MONITOR = DRAINING_MONITOR.replace(
    'signal.signal(signal.SIGALRM, lambda *a: stopping.__setitem__("v", True))',
    'def on_alarm(*a):\n'
    '    with open("alarms.txt", "a") as f:\n'
    '        f.write("SIGALRM\\n")\n'
    '    stopping["v"] = True\n'
    '\n'
    '\n'
    'signal.signal(signal.SIGALRM, on_alarm)',
).replace(
    'deadline = time.time() + DRAIN_S\nwhile time.time() < deadline:',
    'deadline = time.time() + 30\nwhile not os.path.exists("release-stop") and time.time() < deadline:',
)
assert GATED_DRAINING_MONITOR.count("alarms.txt") == 1
assert GATED_DRAINING_MONITOR.count("release-stop") == 1

# A run whose stream outlives its process: the process hands its ingest socket
# to a child and exits; once the test creates release-stream (at most 30 s), the
# child writes the run's rows, records that it is closing the stream, and closes
# it. Models the service seeing the run's process end before it has read the
# run's stream (ADR 0018).
HANDOFF_MONITOR = '''\
import os, socket, sys, time

ROWS = 50

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

s = socket.create_connection((host, int(port)))
# Let the service take the connection in before this process ends.
time.sleep(0.2)
if os.fork() == 0:
    deadline = time.time() + 30
    while not os.path.exists("release-stream") and time.time() < deadline:
        time.sleep(0.02)
    for i in range(ROWS):
        s.sendall(("1718450000.%06d ; 7.8000\\n" % i).encode())
    open("closed.txt", "w").close()
    s.close()
os._exit(0)
'''

# A short run that ends by itself: after a moment for the consumers to connect,
# it streams ROWS rows at once and exits, as a timed run does.
BURST_MONITOR = '''\
import os, socket, sys, time

ROWS = 2000

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

s = socket.create_connection((host, int(port)))
time.sleep(0.3)
s.sendall("".join("1718450000.%06d ; 7.8000\\n" % i for i in range(ROWS)).encode())
s.close()
'''

# Streams ROWS rows, each cut in two writes at a point that moves along the
# line, then a last line cut short, without its newline: ROWS complete lines in
# all. MODE "self" exits once it has written them, as a timed run; "stop" waits
# for the stop signal (SIGALRM) first, as an acquisition's reader.
SPLIT_MONITOR_TEMPLATE = '''\
import os, signal, socket, sys, time

MODE = "@MODE@"
ROWS = 40

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

stopping = {"v": False}
signal.signal(signal.SIGALRM, lambda *a: stopping.__setitem__("v", True))

s = socket.create_connection((host, int(port)))
s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
time.sleep(0.2)
for i in range(ROWS):
    line = ("1718450000.%06d ; 7.8000\\n" % i).encode()
    cut = 1 + i % (len(line) - 1)
    s.sendall(line[:cut])
    time.sleep(0.005)
    s.sendall(line[cut:])
s.sendall(b"1718450000.%06d ; 7.80" % ROWS)
while MODE == "stop" and not stopping["v"]:
    time.sleep(0.05)
s.close()
'''

# A run whose stream outlives it, then goes silent: the process hands its ingest
# socket to a child and exits; the child writes ROWS rows, then keeps the socket
# open without writing, as a process outside the service holding it would. The
# child's PID is in child.pid, for the test to end it. Once the test creates
# write-late, the child writes one row more and records it in late.txt: a stream
# the service has closed must not carry it to a consumer.
STRAY_MONITOR = '''\
import os, socket, sys, time

ROWS = 7

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

s = socket.create_connection((host, int(port)))
# Let the service take the connection in before this process ends.
time.sleep(0.2)
pid = os.fork()
if pid == 0:
    for i in range(ROWS):
        s.sendall(("%.6f ; 7.8000\\n" % time.time()).encode())
    deadline = time.time() + 60
    while not os.path.exists("write-late") and time.time() < deadline:
        time.sleep(0.05)
    try:
        s.sendall(("%.6f ; 7.8000\\n" % time.time()).encode())
    except OSError:
        pass  # the service has closed its end and said so already
    open("late.txt", "w").close()
    time.sleep(60)
    os._exit(0)
with open("child.pid", "w") as f:
    f.write(str(pid))
os._exit(0)
'''

# A timed run past its -t: its reader, the process process.pid names, has ended
# and been reaped, and the collector drains what is queued. MODE "drain" streams
# rows until the test creates release-stop (at most 30 s), records how many in
# sent.txt and exits; "stall" sends one row, then nothing more, and never exits.
# A SIGTERM is recorded in sigterm.txt, and ends it.
READER_GONE_TEMPLATE = '''\
import os, signal, socket, sys, time

MODE = "@MODE@"

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)


def on_term(*a):
    with open("sigterm.txt", "a") as f:
        f.write("SIGTERM\\n")
    os._exit(1)


signal.signal(signal.SIGTERM, on_term)

reader = os.fork()
if reader == 0:
    os._exit(0)
os.waitpid(reader, 0)
with open("process.pid", "w") as f:
    f.write("%d\\nacquisition\\n" % reader)

s = socket.create_connection((host, int(port)))
sent = 0
deadline = time.time() + 30
while sent == 0 or (MODE == "drain" and not os.path.exists("release-stop")
                    and time.time() < deadline):
    s.sendall(("%.6f ; 7.8000\\n" % time.time()).encode())
    sent += 1
    time.sleep(0.02)
while MODE == "stall":
    time.sleep(0.05)
with open("sent.txt", "w") as f:
    f.write(str(sent))
s.close()
'''

# Goes silent on the stop signal and never exits: nothing is being flushed, so
# waiting longer would achieve nothing and the service must escalate.
STALLED_MONITOR = '''\
import os, signal, socket, sys, time

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

signal.signal(signal.SIGALRM, lambda *a: None)   # acknowledged, but never exits

s = socket.create_connection((host, int(port)))
s.sendall(("%.6f ; 7.8000\\n" % time.time()).encode())
while True:
    time.sleep(0.05)
'''

# Deaf to the stop and to its escalation, as a teardown stuck in a driver call:
# the main process and its worker child ignore SIGALRM and SIGTERM, so only the
# group-wide SIGKILL ends them. Otherwise as LEAKY_MONITOR.
DEAF_MONITOR = '''\
import os, signal, socket, sys, time

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

# Before the fork, so the worker inherits both.
for sig in (signal.SIGALRM, signal.SIGTERM):
    signal.signal(sig, signal.SIG_IGN)

pid = os.fork()
if pid == 0:
    while True:
        time.sleep(0.05)

with open("child.pid", "w") as f:
    f.write(str(pid))
with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

s = socket.create_connection((host, int(port)))
for i in range(5):
    s.sendall(("1718450000.%06d ; 7.8000\\n" % i).encode())
while True:
    time.sleep(0.05)
'''

# Still starting up, as monitor.py opening its unit: no process.pid yet, so a
# stop has no PID to signal. It records its own PID elsewhere, so a test knows
# it is up, and keeps SIGTERM's default disposition, as monitor.py does.
STARTING_MONITOR = '''\
import os, time

with open("started.pid", "w") as f:
    f.write(str(os.getpid()))
time.sleep(30)
'''

# Stand-in for monitor.py --hold (ADR 0014): the power-only session. It reports
# ready, records its PID and its kind in process.pid as monitor.py does
# (ADR 0020), and runs acquisitions on the JSON commands of its stdin: a start
# connects to the --output-addr it is given and streams until a stop (or its
# -t), then drains for DRAIN_S and reports ended. A stop with no acquisition is
# refused, as the real hold refuses it (``rejected`` naming the command). SIGUSR2
# aborts the acquisition, SIGALRM (power_off) or SIGTERM ends the hold, which
# writes the signal's name to ended_by.txt. Every command, abort and end is
# logged to hold.log. MODE "stall" goes silent on a stop and never ends the run
# unless aborted; "deaf" also ignores the aborts; "never" never reports ready,
# as a hold still opening its unit. "refuse" refuses every start, "fail" reports
# each run ended with a driver error at once, and "closed" closes its input
# before it reports ready, so no command reaches it. "crash" dies on a stop,
# before any ended. "second" goes silent on a stop like "stall" and ignores the
# first abort, as monitor.py's workers deaf to its SIGTERM, ending the run on
# the second. "gated" goes on streaming after a stop, as a long drain, until the
# test creates release-stop. "late" reports each run ended before its stream has:
# the last row, and the stream's end (closed.txt written first), come once the
# test creates release-stream (at most 30 s). "slow-off" takes SLOW_OFF_S to exit
# once its end signal has come (ended_by.txt written first), as a hold powering
# off a unit. A run that drains to its end leaves its last line cut short.
FAKE_HOLD_TEMPLATE = '''\
import json, os, select, signal, socket, sys, threading, time

MODE = "@MODE@"
DRAIN_S = 0.3
SLOW_OFF_S = 1.0

assert "--hold" in sys.argv, "hold stand-in started without --hold"
assert "--output-addr" not in sys.argv, "the hold itself must not be asked to stream"

with open("process.pid", "w") as f:
    f.write("%d\\nhold\\n" % os.getpid())

state = {"end": False, "abort": False, "aborts": 0, "by": None}


def end_on(signum, frame):
    state["end"] = True
    state["by"] = signal.Signals(signum).name


signal.signal(signal.SIGALRM, end_on)
signal.signal(signal.SIGTERM, end_on)
signal.signal(signal.SIGUSR2, signal.SIG_IGN if MODE == "deaf"
              else lambda *a: state.__setitem__("abort", True))


def emit(event, **fields):
    sys.stdout.write(json.dumps({"event": event, **fields}) + "\\n")
    sys.stdout.flush()


def log(entry):
    with open("hold.log", "a") as f:
        f.write(json.dumps(entry) + "\\n")


def close_late(sock):
    deadline = time.time() + 30
    while not os.path.exists("release-stream") and time.time() < deadline:
        time.sleep(0.02)
    sock.sendall(("%.6f ; 7.8000\\n" % time.time()).encode())
    open("closed.txt", "w").close()
    sock.close()


if MODE == "closed":
    os.close(0)
if MODE != "never":
    emit("ready", serial="FAKE0001")
if MODE == "closed":
    while not state["end"]:
        time.sleep(0.05)
run = None
pending = b""
while not state["end"]:
    readable, _, _ = select.select([0], [], [], 0.05)
    if readable:
        chunk = os.read(0, 4096)
        if not chunk:
            break
        *lines, pending = (pending + chunk).split(b"\\n")
        for line in lines:
            command = json.loads(line)
            log(command)
            if command["cmd"] == "start" and MODE == "refuse":
                emit("rejected", cmd="start", message="refused by the stand-in")
            elif command["cmd"] == "start" and MODE == "fail":
                emit("started")
                emit("ended", aborted=False, error="error[device_lost]: the unit went away")
            elif command["cmd"] == "start":
                argv = command["argv"]
                host, port = argv[argv.index("--output-addr") + 1].rsplit(":", 1)
                limit = float(argv[argv.index("-t") + 1]) if "-t" in argv else None
                run = {"sock": socket.create_connection((host, int(port))), "drain_until": None,
                       "deadline": None if limit is None else time.time() + limit}
                emit("started")
            elif command["cmd"] == "stop" and run is None:
                emit("rejected", cmd="stop", message="no acquisition is running")
            elif command["cmd"] == "stop" and MODE == "crash":
                os._exit(1)
            elif command["cmd"] == "stop":
                run["drain_until"] = time.time() + DRAIN_S
    if run is None:
        continue
    now = time.time()
    if state["abort"]:
        state["abort"] = False
        state["aborts"] += 1
        if MODE == "second" and state["aborts"] == 1:
            log({"abort": "ignored"})
            continue
        log({"abort": True})
        run["sock"].close()
        run = None
        emit("ended", aborted=True, error=None)
        continue
    if run["deadline"] is not None and now >= run["deadline"] and run["drain_until"] is None:
        run["drain_until"] = now
    if run["drain_until"] is not None:
        if MODE in ("stall", "deaf", "second"):
            continue
        if MODE == "gated" and not os.path.exists("release-stop"):
            pass  # still draining: it streams on
        elif now >= run["drain_until"]:
            if MODE == "late":
                # Reports the end before the run's stream has ended (ADR 0018).
                emit("ended", aborted=False, error=None)
                threading.Thread(target=close_late, args=(run["sock"],)).start()
            else:
                run["sock"].sendall(b"1718450000.0")
                run["sock"].close()
                emit("ended", aborted=False, error=None)
            run = None
            continue
    run["sock"].sendall(("%.6f ; 7.8000\\n" % now).encode())

if state["by"] is not None:
    with open("ended_by.txt", "w") as f:
        f.write(state["by"])
    if MODE == "slow-off":
        time.sleep(SLOW_OFF_S)
log({"hold": "ended"})
'''

FAKE_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "normal")
STALLED_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "stall")
DEAF_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "deaf")
NEVER_READY_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "never")
REFUSING_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "refuse")
FAILING_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "fail")
CLOSED_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "closed")
CRASHING_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "crash")
SECOND_ABORT_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "second")
LATE_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "late")
GATED_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "gated")
SLOW_OFF_HOLD = FAKE_HOLD_TEMPLATE.replace("@MODE@", "slow-off")

# What monitor.py is to the service: an acquisition, or with --hold a power-only
# session. Runs fake_hold.py or fake_monitor.py, both in its directory.
DISPATCHING_MONITOR = '''\
import os, runpy, sys

here = os.path.dirname(os.path.abspath(__file__))
runpy.run_path(os.path.join(here, "fake_hold.py" if "--hold" in sys.argv else "fake_monitor.py"),
               run_name="__main__")
'''

# Same, but deaf to the graceful stop: forces the group escalation.
STUBBORN_POWER_ONLY = '''\
import os, signal, time

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

signal.signal(signal.SIGALRM, signal.SIG_IGN)
while True:
    time.sleep(0.05)
'''


# The real monitor.py with a fake unit in place of the PPK2: what the service
# spawns end to end, hardware aside. The unit records the calls monitor.py makes
# on it in unit.log and delivers 100 kS/s of 1 mA.
REAL_MONITOR_FAKE_UNIT = '''\
import sys, time
from contextlib import contextmanager
sys.path.insert(0, "@REPO@")
import monitor
from drivers.base import DeviceInfo


class Unit:
    sample_rate_hz = 100_000

    def _note(self, call):
        with open("unit.log", "a") as f:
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
        return b"chunk"

    def decode(self, chunk):
        return [1000.0] * 1000, [0] * 1000, [0] * 1000


monitor.open_device = lambda config: (
    DeviceInfo(driver="ppk2", model="PPK2", serial="FAKE0002", location=None), Unit())
monitor.main(sys.argv[1:])
'''.replace("@REPO@", str(Path(__file__).resolve().parent.parent))

# The same, whose collector takes 0.1 s a chunk once the test creates
# slow-decode: the reader reads one every 10 ms, so the queue grows by nine
# chunks in that time, and the drain of a stop lasts.
BACKLOGGED_MONITOR_FAKE_UNIT = REAL_MONITOR_FAKE_UNIT.replace(
    'import sys, time\n', 'import os, sys, time\n').replace(
    '    def decode(self, chunk):\n',
    '    def decode(self, chunk):\n'
    '        if os.path.exists("slow-decode"):\n'
    '            time.sleep(0.1)\n')
assert BACKLOGGED_MONITOR_FAKE_UNIT.count("slow-decode") == 1
assert BACKLOGGED_MONITOR_FAKE_UNIT.startswith("import os,")

# A session, a hold with --hold, that ends on its stop signal with exit status
# @STATUS@ and leaves a child of its group at work, its PID in child.pid. The
# child holds none of the session's streams; once the test creates release-child
# (at most 30 s) it writes finished.txt and exits.
LINGERING_MONITOR_TEMPLATE = '''\
import json, os, signal, socket, sys, time

ended = []
signal.signal(signal.SIGALRM, lambda *a: ended.append(True))

pid = os.fork()
if pid == 0:
    os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    deadline = time.time() + 30
    while not os.path.exists("release-child") and time.time() < deadline:
        time.sleep(0.02)
    open("finished.txt", "w").close()
    os._exit(0)
with open("child.pid", "w") as f:
    f.write(str(pid))

kind = "hold" if "--hold" in sys.argv else "acquisition"
with open("process.pid", "w") as f:
    f.write("%d\\n%s\\n" % (os.getpid(), kind))
if kind == "hold":
    print(json.dumps({"event": "ready", "serial": "FAKE0001"}), flush=True)
else:
    host, port = sys.argv[sys.argv.index("--output-addr") + 1].rsplit(":", 1)
    s = socket.create_connection((host, int(port)))
    for i in range(5):
        s.sendall(("1718450000.%06d ; 7.8000\\n" % i).encode())
while not ended:
    time.sleep(0.02)
os._exit(@STATUS@)
'''

# An acquisition whose worker is forked and not yet connected, as monitor.py's
# collector at its start: the worker, its PID in worker.pid, connects only once
# the test creates connect-late (at most 30 s), then delivers three rows of
# 1718440000 and keeps its stream open. The next acquisition finds worker.pid
# and is a plain one: five rows of 1718450000, exit status 0 on its stop signal.
UNCONNECTED_WORKER_MONITOR = '''\
import os, signal, socket, sys, time

ended = []
signal.signal(signal.SIGALRM, lambda *a: ended.append(True))
host, port = sys.argv[sys.argv.index("--output-addr") + 1].rsplit(":", 1)


def deliver(second, rows):
    s = socket.create_connection((host, int(port)))
    for i in range(rows):
        s.sendall(("%d.%06d ; 7.8000\\n" % (second, i)).encode())
    return s


first = not os.path.exists("worker.pid")
if first:
    pid = os.fork()
    if pid == 0:
        deadline = time.time() + 30
        while not os.path.exists("connect-late") and time.time() < deadline:
            time.sleep(0.02)
        stream = deliver(1718440000, 3)
        while True:
            time.sleep(0.05)
    with open("worker.pid", "w") as f:
        f.write(str(pid))
with open("process.pid", "w") as f:
    f.write("%d\\nacquisition\\n" % os.getpid())
if not first:
    stream = deliver(1718450000, 5)
while not ended:
    time.sleep(0.02)
'''

# A session, a hold with --hold, that only the service's SIGTERM to its group
# ends: it has no process.pid (MODE "starting") or ignores the stop signal
# ("deaf"), and dies at once of the SIGTERM. Its worker handles the SIGTERM as
# the timestamp sender does, which releases its GPIO pin: it takes CLEANUP_S,
# then writes cleaned.txt. The worker's PID is in worker.pid once its handler is
# set. A hold's worker keeps the hold's stdout, as a forked worker does.
SIGTERM_CLEANUP_TEMPLATE = '''\
import json, os, signal, socket, sys, time

MODE = "@MODE@"
CLEANUP_S = 0.8


def clean_up(*a):
    time.sleep(CLEANUP_S)
    open("cleaned.txt", "w").close()
    os._exit(0)


signal.signal(signal.SIGALRM, signal.SIG_IGN)
if os.fork() == 0:
    signal.signal(signal.SIGTERM, clean_up)
    with open("worker.pid", "w") as f:
        f.write(str(os.getpid()))
    while True:
        time.sleep(0.05)

if MODE == "deaf":
    with open("process.pid", "w") as f:
        f.write(str(os.getpid()))
if "--hold" in sys.argv:
    print(json.dumps({"event": "ready", "serial": "FAKE0001"}), flush=True)
else:
    host, port = sys.argv[sys.argv.index("--output-addr") + 1].rsplit(":", 1)
    s = socket.create_connection((host, int(port)))
    s.sendall(("%.6f ; 7.8000\\n" % time.time()).encode())
while True:
    time.sleep(0.05)
'''


def hold_log(tmp_path: Path) -> list[dict]:
    """What a hold stand-in did: its commands, aborts and end, in order."""
    path = tmp_path / "hold.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def make_service(tmp_path: Path, source: str, name: str = "fake_monitor.py") -> MonitoringService:
    """A service whose "monitor.py" is the given stand-in script."""
    path = tmp_path / name
    path.write_text(source)
    return MonitoringService(
        ("127.0.0.1", 0), ("127.0.0.1", 0),
        monitor_cmd=[sys.executable, str(path)], cwd=tmp_path,
    )


def proc_alive(pid: int) -> bool:
    """True if pid is a live process. A zombie counts as gone: it has already
    released its fds (so the PPK2 would be freed) and awaits reaping by init."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            state = f.read().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False  # gone before the open, or between it and the read (ESRCH)
    return state != "Z"


def group_alive(pgid: int) -> list[int]:
    """The live processes of process group ``pgid``: a session's monitor.py and its workers."""
    alive = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            state, _, group = (entry / "stat").read_text().rsplit(")", 1)[1].split()[:3]
        except (FileNotFoundError, ProcessLookupError):
            continue  # it ended meanwhile
        if int(group) == pgid and state != "Z":
            alive.append(int(entry.name))
    return alive


def kill_processes_in(directory: Path) -> None:
    """SIGKILL every process whose working directory is ``directory``: a test's leftovers.

    A service's sessions run in the test's own directory, workers included, so
    this finds them whatever became of the process that forked them.
    """
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if os.readlink(entry / "cwd") == str(directory.resolve()):
                os.kill(int(entry.name), signal.SIGKILL)
        except OSError:
            continue  # it ended meanwhile, or belongs to another user


@asynccontextmanager
async def guarded_service(tmp_path: Path, source: str) -> AsyncIterator[MonitoringService]:
    """A service running ``source`` as its monitor.py; none of its processes outlives the block."""
    service = make_service(tmp_path, source, "guarded_monitor.py")
    await service.start_servers()
    try:
        yield service
    finally:
        # First: with a worker left behind, the service's own shutdown could hang.
        kill_processes_in(tmp_path)
        await asyncio.wait_for(service.aclose(), timeout=15)


async def read_pid(path: Path, timeout: float = 5) -> int:
    """The PID ``path`` records, once written: its first line (``process.pid`` has its kind next)."""
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        try:
            text = path.read_text().partition("\n")[0].strip()
            if text:
                return int(text)
        except FileNotFoundError:
            pass
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError(f"{path} was never written")
        await asyncio.sleep(0.02)


async def assert_pid_gone(pid: int, timeout: float = 5) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while proc_alive(pid):
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError(f"worker {pid} still running after stop (leaked)")
        await asyncio.sleep(0.05)


async def cmd(reader, writer, message: dict) -> dict:
    """Send one control command and return the decoded reply."""
    writer.write((json.dumps(message) + "\n").encode())
    await writer.drain()
    line = await asyncio.wait_for(reader.readline(), timeout=5)
    return json.loads(line)


async def stop_then(service: MonitoringService, reader, writer,
                    release: Callable[[], None], when: Callable[[], bool] = lambda: True) -> dict:
    """Send ``stop``, call ``release`` once the run's stop is under way, and return the reply.

    ``when`` is a further condition on the release, reached during the stop.
    """
    stop = asyncio.create_task(cmd(reader, writer, {"action": "stop"}))
    deadline = asyncio.get_event_loop().time() + 5
    while (service._run.stopping is None or not when()) and not stop.done():
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError("the stop never came to its release")
        await asyncio.sleep(0.02)
    release()
    return await stop


async def wait_consumers(service: MonitoringService, n: int, timeout: float = 5) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while service._broker.consumer_count < n:
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError(
                f"only {service._broker.consumer_count} consumers registered"
            )
        await asyncio.sleep(0.02)


def service_stop_worst_case_s() -> float:
    """The service's longest shutdown on SIGTERM, from service/stopping.py's constants now.

    An acquisition inside a power-only session (a hold): the drain (its
    no-progress timeout, plus up to one poll), two aborts of one escalation
    timeout each, then the hold's own stop plus one more escalation timeout.
    Every shipped stop deadline (compose, the systemd unit, install-docker.sh)
    must be at least this. Read at call time: a raised constant shows.
    """
    from service import stopping

    return (stopping.GRACEFUL_STOP_TIMEOUT_S + stopping.STOP_POLL_INTERVAL_S
            + 2 * stopping.STOP_ESCALATION_TIMEOUT_S
            + stopping.POWER_ONLY_STOP_TIMEOUT_S + stopping.STOP_ESCALATION_TIMEOUT_S)

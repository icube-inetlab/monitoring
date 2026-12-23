"""Non-invasive checks for docker/entrypoint.sh and services/ptp4l-compat.sh.

The entrypoint is sourced, and its functions called with the PPS/PTP commands
stubbed; its main runs the same way (sourced, never executed: phc2sys and the
real paths of /opt/monitoring are never reached), testptp, pmc, the
supervisor and python each a stub that logs its call; ptp4l-compat.sh runs
against stub ptp4l scripts that behave as linuxptp 3.1.1 and 4.x do (ADR 0016).
"""

import os
import re
import shlex
import shutil
import signal
import subprocess
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

from shellcheck_support import shellcheck_at_error_level

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO_ROOT / "docker" / "entrypoint.sh"
PTP4L_COMPAT = REPO_ROOT / "services" / "ptp4l-compat.sh"
PTP4L_UNIT = REPO_ROOT / "services" / "ptp4l-client.service"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")

# The options both the unit and the entrypoint give ptp4l, after its interface.
PTP4L_OPTIONS = "-m --summary_interval 3 -s --tx_timestamp_timeout 10 --step_threshold=1"


@pytest.mark.parametrize("path", [ENTRYPOINT, PTP4L_COMPAT])
def test_the_scripts_are_executable_and_parse(path):
    assert os.access(path, os.X_OK), f"{path.name} is not executable"
    result = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_entrypoint_sh_shellcheck_clean_at_error_level():
    # Without shellcheck: fails in CI (ADR 0019, amendment 1, item 4), skips elsewhere.
    result = shellcheck_at_error_level(ENTRYPOINT)
    assert result.returncode == 0, result.stdout + result.stderr


def start_ptp_stack(tmp_path, stack=None, device=True):
    """Source the entrypoint and run start_ptp_stack with its PPS/PTP steps stubbed.

    Each stub prints what it stands for; the backgrounded ones are waited for.
    ``device`` makes PTP_DEVICE exist. Returns the completed process and the
    stubbed steps, sorted (the background ones print in any order).
    """
    ptp_device = tmp_path / "ptp0"
    if device:
        ptp_device.touch()
    script = "\n".join([
        f"source {shlex.quote(str(ENTRYPOINT))}",
        'arm_pps() { echo "+ arm_pps"; }',
        'rearm_pps_when_synchronized() { echo "+ rearm_pps_when_synchronized"; }',
        'supervise() { echo "+ supervise $*"; }',
        "start_ptp_stack",
        "wait",
    ])
    env = {"PATH": os.environ["PATH"], "PTP_DEVICE": str(ptp_device)}
    if stack is not None:
        env["MONITORING_PTP_STACK"] = stack
    result = subprocess.run(["bash", "-c", script], env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, check=False, timeout=60)
    steps = sorted(line[2:] for line in result.stdout.splitlines() if line.startswith("+ "))
    return result, steps


class TestPtpStack:
    """MONITORING_PTP_STACK: the entrypoint runs the whole PPS/PTP stack, or none of it."""

    @pytest.mark.parametrize("stack", [None, "container"], ids=["default", "container"])
    def test_the_container_stack_runs_all_of_it(self, tmp_path, stack):
        result, steps = start_ptp_stack(tmp_path, stack)
        assert result.returncode == 0, result.stderr
        assert steps == sorted([
            "arm_pps",
            f"supervise ptp4l /opt/monitoring/services/ptp4l-compat.sh -i eth0 {PTP4L_OPTIONS}",
            "supervise phc2sys /usr/sbin/phc2sys -s eth0 -c CLOCK_REALTIME -O 0 --step_threshold=1 -m",
            "rearm_pps_when_synchronized",
        ])

    def test_without_the_ptp_device_no_pps_is_armed(self, tmp_path):
        result, steps = start_ptp_stack(tmp_path, device=False)
        assert result.returncode == 0, result.stderr
        assert [step.split()[1] for step in steps] == ["phc2sys", "ptp4l"]

    def test_the_host_stack_runs_none_of_it(self, tmp_path):
        result, steps = start_ptp_stack(tmp_path, "host")
        assert (result.returncode, steps) == (0, [])
        assert "PPS/PTP stack on the host" in result.stdout

    def test_an_unknown_stack_stops_the_container(self, tmp_path):
        result, steps = start_ptp_stack(tmp_path, "both")
        assert (result.returncode, steps) == (1, [])
        assert "MONITORING_PTP_STACK=both" in result.stdout
        # The message names the values it takes (ADR 0019 s6), ptp-container
        # among them (ADR 0022), each as a word of its own: "container" is
        # also a part of "ptp-container".
        message = next(line for line in result.stdout.splitlines()
                       if "MONITORING_PTP_STACK=both" in line)
        assert all(stack in message for stack in ("container", "host", "none"))
        words = set(re.findall(r"[A-Za-z_-]+", message.split("MONITORING_PTP_STACK=both", 1)[1]))
        assert {"container", "ptp-container", "host", "none"} <= words, message

    @pytest.mark.parametrize("stack", ["ptp-container", "PTP-container", "ptp", "ptp_container"])
    def test_a_near_miss_of_the_new_value_stops_the_container_too(self, tmp_path, stack):
        # Only the exact value is the PTP container's (ADR 0022 s2).
        result, steps = start_ptp_stack(tmp_path, stack)
        if stack == "ptp-container":
            assert (result.returncode, steps) == (0, []), result.stderr
        else:
            assert (result.returncode, steps) == (1, [])
            assert f"MONITORING_PTP_STACK={stack}" in result.stdout

    def test_the_ptp_container_stack_runs_none_of_it(self, tmp_path):
        # ADR 0022 s2: the monitoring container beside a PTP container runs
        # none of the stack, as with host and none, and says where it runs.
        result, steps = start_ptp_stack(tmp_path, "ptp-container")
        assert (result.returncode, steps) == (0, []), result.stderr
        said = [line for line in result.stdout.splitlines()
                if re.search(r"ptp container", line, re.IGNORECASE)]
        assert said, result.stdout
        assert all(line.startswith("[entrypoint] ") for line in said), said

    def test_no_stack_runs_none_of_it_and_returns(self, tmp_path):
        # A host without PPS/PTP (ADR 0019 s6): nothing armed, nothing
        # supervised, and the entrypoint goes on to the service.
        (tmp_path / "ptp0").touch()
        script = "\n".join([
            f"source {shlex.quote(str(ENTRYPOINT))}",
            'arm_pps() { echo "+ arm_pps"; }',
            'rearm_pps_when_synchronized() { echo "+ rearm_pps_when_synchronized"; }',
            'supervise() { echo "+ supervise $*"; }',
            "start_ptp_stack",
            'echo "+ returned"',
            "wait",
        ])
        result = subprocess.run(["bash", "-c", script],
                                env={"PATH": os.environ["PATH"], "PTP_DEVICE": str(tmp_path / "ptp0"),
                                     "MONITORING_PTP_STACK": "none"},
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                check=False, timeout=30)
        assert result.returncode == 0, result.stderr
        assert [line for line in result.stdout.splitlines() if line.startswith("+ ")] == [
            "+ returned"]


DEADLINE = 20.0
PTP4L_LINE = (f"supervise ptp4l /opt/monitoring/services/ptp4l-compat.sh -i {{iface}} "
              f"{PTP4L_OPTIONS}")
PHC2SYS_LINE = ("supervise phc2sys /usr/sbin/phc2sys -s {iface} -c CLOCK_REALTIME -O 0 "
                "--step_threshold=1 -m")
PMC_LINE = "pmc -u -b 0 GET PORT_DATA_SET"

# testptp: logs its call to the file ``log``, then answers its n-th call with
# the n-th word of $TESTPTP_PLAN, "ok" past the last one. "ok", "refused" and
# "failed" print and exit as the real program does: a request the kernel
# refuses is a perror and exit status 0. The other words are answers the
# entrypoint must class by the same rule.
TESTPTP = """#!/bin/sh
log=LOG
echo "testptp $*" >> "$log"
case "$3" in
    -L0,2) okay="set pin function okay"
           refusal="PTP_PIN_SETFUNC: Invalid argument" ;;
    -p) okay="periodic output request okay"
        refusal="PTP_PEROUT_REQUEST: Operation not supported" ;;
    *) echo "usage: testptp [options]" >&2; exit 255 ;;
esac
n=$(grep -c '^testptp ' "$log")
set -- $TESTPTP_PLAN
while [ "$n" -gt 1 ] && [ "$#" -gt 0 ]; do shift; n=$((n - 1)); done
case "${1:-ok}" in
    ok) echo "$okay" ;;
    refused) echo "$refusal" >&2 ;;
    refused-in-lines) printf '%s\\n' "first line" "$refusal" "last line" >&2 ;;
    refused-otherwise) echo "request not granted" >&2 ;;
    refused-with-okay) echo "$okay"; echo "$refusal" >&2 ;;
    failed) echo "opening /dev/ptp0: No such device" >&2; exit 255 ;;
    failed-silently) exit 255 ;;
    failed-with-okay) echo "$okay"; exit 1 ;;
    silent) ;;
    reworded) echo "request accepted" ;;
    in-lines) printf '%s\\n' "first line" "$okay" "last line" ;;
    *) echo "stub: unknown answer $1" >&2; exit 99 ;;
esac
"""


def stub_testptp(log: Path) -> str:
    """The text of the testptp stub that logs its calls to ``log``."""
    return TESTPTP.replace("LOG", shlex.quote(str(log)), 1)


def arm_lines(device: Path) -> list[str]:
    """The two testptp calls that arm the PPS on ``device`` (pps-enable's)."""
    return [f"testptp -d {device} -L0,2", f"testptp -d {device} -p 1000000000"]


def stack_lines(device: Path | None, iface: str = "eth0") -> Counter:
    """Every call the whole stack makes: armed, supervised, re-armed once pmc says SLAVE."""
    lines = [PTP4L_LINE.format(iface=iface), PHC2SYS_LINE.format(iface=iface)]
    if device is not None:
        lines += [*arm_lines(device), PMC_LINE, *arm_lines(device)]
    return Counter(lines)


@dataclass
class MainRun:
    """The entrypoint's main running, sourced, every PPS/PTP command and python stubbed.

    Each stub appends its call to ``log``: ``testptp <args>``, ``pmc <args>``
    (which answers SLAVE), ``supervise <name> <command...>`` (the supervisor,
    which runs nothing and blocks until ``gate`` exists, as a supervised
    process that keeps running) and ``python <args>`` (the service or the
    self-test, which exits at once).
    """

    proc: subprocess.Popen
    log: Path
    gate: Path
    out: Path

    def lines(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def wait_for(self, expected: Counter) -> list[str]:
        """Wait until the calls ``expected`` all happened (at most DEADLINE); the log."""
        deadline = time.monotonic() + DEADLINE
        while not Counter(self.lines()) >= expected:
            if time.monotonic() > deadline:
                pytest.fail(f"expected {expected}, logged {self.lines()}; "
                            f"output: {self.output()}")
            time.sleep(0.02)
        return self.lines()

    def still_running_after(self, seconds: float) -> bool:
        """Whether main is still running ``seconds`` later (it can only end sooner)."""
        try:
            self.proc.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            return True
        return False

    def finished(self) -> int:
        """main's exit status, once it ended (at most DEADLINE)."""
        try:
            return self.proc.wait(timeout=DEADLINE)
        except subprocess.TimeoutExpired:
            pytest.fail(f"main did not end within {DEADLINE} s; logged {self.lines()}")

    def output(self) -> str:
        return self.out.read_text() if self.out.exists() else ""

    def wait_for_warnings(self, expected: list[str]) -> None:
        """Wait until testptp's warnings are ``expected``, in order (at most DEADLINE)."""
        deadline = time.monotonic() + DEADLINE
        while pps_warnings(self.output()) != expected:
            if time.monotonic() > deadline:
                pytest.fail(f"expected {expected}; output: {self.output()}")
            time.sleep(0.02)


@contextmanager
def main_run(tmp_path, env: dict[str, str], device: bool = True):
    """Run the entrypoint's main sourced, as :class:`MainRun` describes; always cleaned up.

    ``env`` gives MONITORING_ROLE, MONITORING_PTP_STACK, PTP_IFACE, SELFTEST...,
    and TESTPTP_PLAN, the answers of testptp (all accepted without it);
    PTP_DEVICE is a file under ``tmp_path`` (existing when ``device``).
    """
    log, gate, out = tmp_path / "calls.log", tmp_path / "gate", tmp_path / "out.txt"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    q = shlex.quote
    for name, body in {
        "testptp": stub_testptp(log),
        "pmc": f'#!/bin/sh\necho "pmc $*" >> {q(str(log))}\n'
               'printf "\\tportState              SLAVE\\n"\n',
        "python": f'#!/bin/sh\necho "python $*" >> {q(str(log))}\n',
    }.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    ptp_device = tmp_path / "ptp0"
    if device:
        ptp_device.touch()
    install_dir = tmp_path / "opt-monitoring"
    install_dir.mkdir()
    script = "\n".join([
        f"source {q(str(ENTRYPOINT))}",
        # Bounded: a supervisor left blocked gives up after 60 s.
        f'supervise() {{ echo "supervise $*" >> {q(str(log))}; local i=0; '
        f'while [ ! -e {q(str(gate))} ] && [ "$i" -lt 1200 ]; do sleep 0.05; i=$((i + 1)); done; }}',
        f"TESTPTP={q(str(bin_dir / 'testptp'))}",
        f"PYTHON={q(str(bin_dir / 'python'))}",
        f"INSTALL_DIR={q(str(install_dir))}",
        "main",
    ])
    environment = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                   "PTP_DEVICE": str(ptp_device), "SELFTEST_PTP_WAIT": "0", **env}
    with open(out, "wb") as output:
        proc = subprocess.Popen(["bash", "-c", script], env=environment,
                                stdin=subprocess.DEVNULL, stdout=output,
                                stderr=subprocess.STDOUT, start_new_session=True)
    try:
        yield MainRun(proc, log, gate, out)
    finally:
        gate.touch()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


# MONITORING_PTP_STACK as the PTP container may get it: not read in role ptp.
ANY_STACK = [None, "container", "host", "none", "ptp-container", "bogus"]


class TestRole:
    """MONITORING_ROLE (ADR 0022 s2): service, the default, or ptp, the PTP container's.

    Role ptp runs the stack exactly as MONITORING_PTP_STACK=container does
    (the PPS armed when PTP_DEVICE exists, ptp4l through ptp4l-compat.sh and
    phc2sys supervised with the same options, the PPS re-armed once SLAVE),
    whatever MONITORING_PTP_STACK says, and never the service nor the
    self-test: it keeps running, waiting on its supervisors. Another role
    stops the container before anything starts.
    """

    @pytest.mark.parametrize("stack", ANY_STACK, ids=[str(s) for s in ANY_STACK])
    def test_role_ptp_runs_the_whole_stack_and_no_service(self, tmp_path, stack):
        env = {"MONITORING_ROLE": "ptp"}
        if stack is not None:
            env["MONITORING_PTP_STACK"] = stack
        device = tmp_path / "ptp0"
        with main_run(tmp_path, env) as run:
            run.wait_for(stack_lines(device))
            # Waiting on its supervisors: still running, the service never
            # started (python exits at once: main would have ended).
            assert run.still_running_after(1.0), (run.lines(), run.output())
            run.gate.touch()
            # The supervisors gone, main may end or keep waiting; either way
            # it never goes on to the service.
            run.still_running_after(2.0)
            lines = run.lines()
        # Armed before anything runs in the background, re-armed once pmc
        # said SLAVE.
        assert lines[:2] == arm_lines(device), lines
        assert Counter(lines) == stack_lines(device), lines
        rearmed = [i for i, line in enumerate(lines) if line == arm_lines(device)[0]][1]
        assert lines.index(PMC_LINE) < rearmed < lines.index(arm_lines(device)[1], rearmed), lines
        assert not [line for line in lines if line.startswith("python")], lines

    def test_role_ptp_follows_ptp_iface(self, tmp_path):
        device = tmp_path / "ptp0"
        with main_run(tmp_path, {"MONITORING_ROLE": "ptp", "PTP_IFACE": "eth1"}) as run:
            run.wait_for(stack_lines(device, "eth1"))
            assert run.still_running_after(1.0)
            lines = run.lines()
        assert Counter(lines) == stack_lines(device, "eth1"), lines

    def test_role_ptp_without_the_ptp_device_arms_nothing(self, tmp_path):
        with main_run(tmp_path, {"MONITORING_ROLE": "ptp"}, device=False) as run:
            run.wait_for(stack_lines(None))
            assert run.still_running_after(1.0)
            lines = run.lines()
        assert Counter(lines) == stack_lines(None), lines

    def test_role_ptp_never_runs_the_self_test(self, tmp_path):
        # SELFTEST set, as an image test would: the PTP container still runs
        # the stack only.
        device = tmp_path / "ptp0"
        with main_run(tmp_path, {"MONITORING_ROLE": "ptp", "SELFTEST": "--run-rpi4"}) as run:
            run.wait_for(stack_lines(device))
            assert run.still_running_after(1.0)
            run.gate.touch()
            run.still_running_after(2.0)
            lines = run.lines()
        assert Counter(lines) == stack_lines(device), lines

    @pytest.mark.parametrize(("env", "python"), [
        ({}, "python -m service.server"),
        ({"MONITORING_ROLE": "service"}, "python -m service.server"),
        ({"MONITORING_PTP_STACK": "container"}, "python -m service.server"),
        ({"MONITORING_ROLE": "service", "SELFTEST": "--run-ppk2 --run-rpi4"},
         "python -m pytest --run-ppk2 --run-rpi4"),
    ], ids=["unset", "service", "unset-container", "service-selftest"])
    def test_role_service_runs_the_stack_then_the_service(self, tmp_path, env, python):
        # The control of the role ptp tests: the same stubs see the service
        # (or the self-test) start, and main end with it.
        device = tmp_path / "ptp0"
        with main_run(tmp_path, env) as run:
            assert run.finished() == 0, run.output()
            lines = run.wait_for(stack_lines(device) + Counter([python]))
        assert Counter(lines) == stack_lines(device) + Counter([python]), lines

    @pytest.mark.parametrize("role", [None, "service"], ids=["unset", "service"])
    def test_role_service_beside_the_ptp_container_runs_only_the_service(self, tmp_path, role):
        # MONITORING_PTP_STACK=ptp-container: none of testptp, ptp4l, phc2sys
        # and pmc, then the service.
        env = {"MONITORING_PTP_STACK": "ptp-container"}
        if role is not None:
            env["MONITORING_ROLE"] = role
        with main_run(tmp_path, env) as run:
            assert run.finished() == 0, run.output()
            run.wait_for(Counter(["python -m service.server"]))
            # A window for anything started in the background to show (it
            # can only make a wrong entrypoint pass, never a right one fail).
            time.sleep(0.5)
            lines = run.lines()
            output = run.output()
        assert lines == ["python -m service.server"], lines
        assert re.search(r"ptp container", output, re.IGNORECASE), output

    @pytest.mark.parametrize("role", ["bogus", "ptp-container", "Service", "PTP", "ptp "])
    def test_another_role_stops_the_container_before_anything_starts(self, tmp_path, role):
        with main_run(tmp_path, {"MONITORING_ROLE": role,
                                 "MONITORING_PTP_STACK": "container"}) as run:
            assert run.finished() == 1, run.output()
            time.sleep(0.5)   # as above: a window for a stray background call
            lines = run.lines()
            output = run.output()
        assert lines == [], lines
        # A line naming the value: as a word of its own ("PTP" in "PPS/PTP"
        # is not it).
        named = re.compile(rf"(^|[\s='\"(]){re.escape(role)}($|[\s'\")])")
        assert [line for line in output.splitlines() if named.search(line)], output


# What the entrypoint logs, and testptp prints, for each of the four requests
# of a start: the pin and the output armed, then both re-armed.
WARNING = ["[entrypoint] warning: testptp -L0,2 failed",
           "[entrypoint] warning: testptp -p failed"] * 2
OKAY = ["set pin function okay", "periodic output request okay"] * 2
REFUSAL = ["PTP_PIN_SETFUNC: Invalid argument",
           "PTP_PEROUT_REQUEST: Operation not supported"] * 2
NTH = pytest.mark.parametrize("nth", [1, 2, 3, 4], ids=[
    "first-pin", "first-output", "second-pin", "second-output"])


def pps_warnings(output: str) -> list[str]:
    """The lines of ``output`` that warn of testptp."""
    return [line for line in output.splitlines() if "warning: testptp" in line]


def plan(nth: int, answer: str) -> dict[str, str]:
    """TESTPTP_PLAN whose n-th call alone gets ``answer``."""
    return {"TESTPTP_PLAN": " ".join(["ok"] * (nth - 1) + [answer])}


def arm_twice(tmp_path, env: dict[str, str]):
    """Source the entrypoint, then arm the PPS and re-arm it, in the foreground.

    PPS_REARM_TIMEOUT=0: it re-arms without asking pmc. Returns the completed
    process, its two streams apart, and testptp's calls. "+ went on" is printed
    after each arming that returned.
    """
    log, stub = tmp_path / "calls.log", tmp_path / "testptp"
    stub.write_text(stub_testptp(log))
    stub.chmod(0o755)
    script = "\n".join([
        f"source {shlex.quote(str(ENTRYPOINT))}",
        f"TESTPTP={shlex.quote(str(stub))}",
        "arm_pps",
        'echo "+ went on"',
        "rearm_pps_when_synchronized",
        'echo "+ went on"',
    ])
    result = subprocess.run(["bash", "-c", script],
                            env={"PATH": os.environ["PATH"], "PTP_DEVICE": "/dev/ptpX",
                                 "PPS_REARM_TIMEOUT": "0", **env},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            check=False, timeout=60)
    return result, log.read_text().splitlines()


def okays(result) -> list[str]:
    """The lines of testptp's accepted requests on stdout, in order."""
    return [line for line in result.stdout.splitlines() if line in OKAY]


def assert_all_requested(result, calls) -> None:
    """Both armings made their two requests and returned."""
    assert calls == arm_lines(Path("/dev/ptpX")) * 2
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines().count("+ went on") == 2


class TestRefusedPps:
    """testptp exits 0 when the kernel refuses its request, with a message on stderr.

    The entrypoint warns then as when testptp exits non-zero, and goes on.
    What testptp prints stays in the container's log, stdout and stderr both.
    """

    @NTH
    def test_a_refusal_is_warned_of_and_the_arming_goes_on(self, tmp_path, nth):
        result, calls = arm_twice(tmp_path, plan(nth, "refused"))
        assert_all_requested(result, calls)
        assert pps_warnings(result.stdout + result.stderr) == [WARNING[nth - 1]]
        assert REFUSAL[nth - 1] in result.stdout + result.stderr
        assert okays(result) == OKAY[:nth - 1] + OKAY[nth:]

    def test_each_refusal_is_warned_of(self, tmp_path):
        result, calls = arm_twice(tmp_path, {"TESTPTP_PLAN": " ".join(["refused"] * 4)})
        assert_all_requested(result, calls)
        assert pps_warnings(result.stdout) == WARNING
        assert okays(result) == []

    @NTH
    def test_every_line_of_the_message_is_shown(self, tmp_path, nth):
        result, calls = arm_twice(tmp_path, plan(nth, "refused-in-lines"))
        assert_all_requested(result, calls)
        assert pps_warnings(result.stdout + result.stderr) == [WARNING[nth - 1]]
        for line in ["first line", REFUSAL[nth - 1], "last line"]:
            assert line in result.stdout + result.stderr

    @NTH
    def test_a_message_of_another_wording_is_a_refusal(self, tmp_path, nth):
        result, calls = arm_twice(tmp_path, plan(nth, "refused-otherwise"))
        assert_all_requested(result, calls)
        assert pps_warnings(result.stdout + result.stderr) == [WARNING[nth - 1]]
        assert "request not granted" in result.stdout + result.stderr

    @NTH
    def test_a_message_is_a_refusal_whatever_stdout_says(self, tmp_path, nth):
        result, calls = arm_twice(tmp_path, plan(nth, "refused-with-okay"))
        assert_all_requested(result, calls)
        assert pps_warnings(result.stdout + result.stderr) == [WARNING[nth - 1]]
        assert REFUSAL[nth - 1] in result.stdout + result.stderr
        assert okays(result) == OKAY

    @NTH
    @pytest.mark.parametrize(("answer", "message", "okay"), [
        ("failed", "opening /dev/ptp0: No such device", False),
        ("failed-silently", "", False),
        ("failed-with-okay", "", True),
    ], ids=["message", "silent", "okay-on-stdout"])
    def test_a_non_zero_exit_is_warned_of(self, tmp_path, nth, answer, message, okay):
        result, calls = arm_twice(tmp_path, plan(nth, answer))
        assert_all_requested(result, calls)
        assert pps_warnings(result.stdout + result.stderr) == [WARNING[nth - 1]]
        assert message in result.stdout + result.stderr
        assert okays(result) == (OKAY if okay else OKAY[:nth - 1] + OKAY[nth:])

    @pytest.mark.parametrize(("answer", "shown"), [
        ("ok", []),
        ("silent", []),
        ("reworded", ["request accepted"]),
        ("in-lines", ["first line", "last line"]),
    ], ids=["ok", "silent", "reworded", "in-lines"])
    def test_an_accepted_request_is_not_warned_of(self, tmp_path, answer, shown):
        # Exit 0 and nothing on stderr is a success, whatever stdout says.
        result, calls = arm_twice(tmp_path, {"TESTPTP_PLAN": " ".join([answer] * 4)})
        assert_all_requested(result, calls)
        assert result.stderr == ""
        assert pps_warnings(result.stdout) == []
        assert okays(result) == (OKAY if answer in ("ok", "in-lines") else [])
        lines = result.stdout.splitlines()
        assert [line for line in lines if line in shown] == shown * 4

    @pytest.mark.parametrize(("answers", "refused"), [
        ("refused", [1]), ("ok refused", [2]), ("ok ok refused", [3]),
        ("ok ok ok refused", [4]), ("refused refused refused refused", [1, 2, 3, 4]),
    ], ids=["first-pin", "first-output", "second-pin", "second-output", "all"])
    def test_the_stack_and_the_service_start_after_a_refusal(self, tmp_path, answers, refused):
        device = tmp_path / "ptp0"
        expected = stack_lines(device) + Counter(["python -m service.server"])
        with main_run(tmp_path, {"TESTPTP_PLAN": answers}) as run:
            assert run.finished() == 0, run.output()
            lines = run.wait_for(expected)
            run.wait_for_warnings([WARNING[nth - 1] for nth in refused])
            output = run.output()
        assert Counter(lines) == expected, lines
        for nth in refused:
            assert REFUSAL[nth - 1] in output

    def test_the_ptp_container_keeps_running_after_refusals(self, tmp_path):
        device = tmp_path / "ptp0"
        with main_run(tmp_path, {"MONITORING_ROLE": "ptp",
                                 "TESTPTP_PLAN": " ".join(["refused"] * 4)}) as run:
            run.wait_for(stack_lines(device))
            run.wait_for_warnings(WARNING)
            assert run.still_running_after(1.0), (run.lines(), run.output())
            lines = run.lines()
        assert Counter(lines) == stack_lines(device), lines


# pmc: logs its call to $CALLS, then answers its n-th query with the n-th word
# of $STATES (the last one repeated), "-" standing for no answer (ptp4l not
# running yet), as pmc prints them.
PMC = """#!/bin/sh
echo "pmc $*" >> "$CALLS"
n=$(grep -c '^pmc ' "$CALLS")
set -- $STATES
while [ "$n" -gt 1 ] && [ "$#" -gt 1 ]; do shift; n=$((n - 1)); done
echo "sending: GET PORT_DATA_SET"
[ "$1" = "-" ] && exit 0
printf '\\t2ccf67.fffe.0a1b2c-1 seq 0 RESPONSE MANAGEMENT PORT_DATA_SET\\n'
printf '\\t\\tportIdentity            2ccf67.fffe.0a1b2c-1\\n'
printf '\\t\\tportState               %s\\n' "$1"
printf '\\t\\tlogMinDelayReqInterval  0\\n'
"""


def arm_then_rearm(tmp_path, states: str, env: dict[str, str] | None = None):
    """Source the entrypoint, arm the PPS, then re-arm it once SLAVE, in the foreground.

    testptp, pmc and sleep are stubs that log each call, pmc answering
    ``states``; PTP_DEVICE is unset unless ``env`` gives it. Returns the
    completed process and the calls.
    """
    calls, bin_dir = tmp_path / "calls.log", tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in [("testptp", stub_testptp(calls)), ("pmc", PMC),
                       ("sleep", '#!/bin/sh\necho "sleep $*" >> "$CALLS"\n')]:
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    script = "\n".join([
        f"source {shlex.quote(str(ENTRYPOINT))}",
        f"TESTPTP={shlex.quote(str(bin_dir / 'testptp'))}",
        "arm_pps",
        "rearm_pps_when_synchronized",
    ])
    result = subprocess.run(["bash", "-c", script],
                            env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                                 "CALLS": str(calls), "STATES": states, **(env or {})},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            check=False, timeout=30)
    return result, calls.read_text().splitlines()


class TestRearm:
    """The PPS is re-armed once ptp4l is SLAVE, or after the timeout, as pps-enable.sh does."""

    ARM = arm_lines(Path("/dev/ptp0"))   # the default device

    def test_it_rearms_once_ptp4l_is_slave(self, tmp_path):
        result, calls = arm_then_rearm(tmp_path, "- UNCALIBRATED SLAVE")
        assert result.returncode == 0, result.stderr
        assert calls == [*self.ARM, PMC_LINE, "sleep 2", PMC_LINE, "sleep 2", PMC_LINE, *self.ARM]

    @pytest.mark.parametrize("state", ["-", "LISTENING", "UNCALIBRATED", "FAULTY", "PRE_MASTER"])
    def test_without_slave_it_rearms_after_the_timeout(self, tmp_path, state):
        result, calls = arm_then_rearm(tmp_path, state,
                                       {"PPS_REARM_TIMEOUT": "6", "PPS_REARM_INTERVAL": "3"})
        assert result.returncode == 0, result.stderr
        assert calls == [*self.ARM, *[PMC_LINE, "sleep 3"] * 2, *self.ARM]
        assert "did not reach SLAVE within 6s" in result.stdout

    def test_the_default_bound_is_sixty_seconds_every_two(self, tmp_path):
        result, calls = arm_then_rearm(tmp_path, "LISTENING")
        assert result.returncode == 0, result.stderr
        assert calls == [*self.ARM, *[PMC_LINE, "sleep 2"] * 30, *self.ARM]


# Stand-ins for ptp4l: each prints the options it runs with. 3.1.1 refuses
# --ptp_minor_version as an unrecognized option; 4.x parses it, then -v prints
# the version and exits 0 (both observed on Debian 12 and 13).
PTP4L_3 = """#!/bin/sh
for arg in "$@"; do
    case "$arg" in --ptp_minor_version*) echo "unrecognized option '$arg'" >&2; exit 255 ;; esac
done
echo "ran: $*"
"""
PTP4L_4 = """#!/bin/sh
case " $* " in *" -v "*) echo 4.2; exit 0 ;; esac
echo "ran: $*"
"""


class TestPtp4lCompat:
    """ptp4l-compat.sh adds --ptp_minor_version=0 only where ptp4l accepts it (linuxptp 4.x)."""

    @pytest.mark.parametrize(("stub", "ran"), [
        (PTP4L_4, "ran: --ptp_minor_version=0 -i eth0 -s"),
        (PTP4L_3, "ran: -i eth0 -s"),
    ], ids=["linuxptp-4", "linuxptp-3"])
    def test_the_option_follows_the_version(self, tmp_path, stub, ran):
        ptp4l = tmp_path / "ptp4l"
        ptp4l.write_text(stub)
        ptp4l.chmod(0o755)
        result = subprocess.run([str(PTP4L_COMPAT), "-i", "eth0", "-s"],
                                env={"PATH": os.environ["PATH"], "PTP4L": str(ptp4l)},
                                capture_output=True, text=True, check=False)
        assert (result.returncode, result.stdout.strip()) == (0, ran)

    def test_the_unit_runs_ptp4l_through_it_as_the_entrypoint_does(self):
        exec_start = [line for line in PTP4L_UNIT.read_text().splitlines()
                      if line.startswith("ExecStart=")]
        assert exec_start == [
            f"ExecStart=/opt/monitoring/services/ptp4l-compat.sh -i eth0 {PTP4L_OPTIONS}"]

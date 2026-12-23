"""Non-invasive checks for services/pps-enable.sh and the unit that runs it.

The script runs against stub ``testptp``, ``pmc`` and ``sleep`` that log each
call, ``pmc`` answering a given ptp4l port state per query: it arms the PPS,
then again once ptp4l is SLAVE, as docker/entrypoint.sh does.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from shellcheck_support import shellcheck_at_error_level

REPO_ROOT = Path(__file__).resolve().parent.parent
PPS_ENABLE = REPO_ROOT / "services" / "pps-enable.sh"
PPS_ENABLE_UNIT = REPO_ROOT / "services" / "pps-enable.service"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="sh not available")

DEVICE = "/dev/ptpX"
ARM = [f"testptp -d {DEVICE} -L0,2", f"testptp -d {DEVICE} -p 1000000000"]
QUERY = "pmc -u -b 0 GET PORT_DATA_SET"

# Each stub logs its call to $CALLS. testptp fails when TESTPTP_FAIL is set;
# otherwise it answers its n-th call with the n-th word of $TESTPTP_PLAN, "ok"
# past the last one. "ok", "refused" and "failed" print and exit as the real
# program does: a request the kernel refuses is a perror and exit status 0.
# The other words are answers the script must class by the same rule.
# pmc answers its n-th query with the n-th word of $STATES (the last one
# repeated), "-" standing for no answer (ptp4l not running yet), as pmc prints
# them.
TESTPTP = """#!/bin/sh
echo "testptp $*" >> "$CALLS"
[ -z "$TESTPTP_FAIL" ] || exit 1
case "$3" in
    -L0,2) okay="set pin function okay"
           refusal="PTP_PIN_SETFUNC: Invalid argument" ;;
    -p) okay="periodic output request okay"
        refusal="PTP_PEROUT_REQUEST: Operation not supported" ;;
    *) echo "usage: testptp [options]" >&2; exit 255 ;;
esac
n=$(grep -c '^testptp ' "$CALLS")
set -- $TESTPTP_PLAN
while [ "$n" -gt 1 ] && [ "$#" -gt 0 ]; do shift; n=$((n - 1)); done
case "${1:-ok}" in
    ok) echo "$okay" ;;
    refused) echo "$refusal" >&2 ;;
    refused-in-lines) printf '%s\\n' "first line" "$refusal" "last line" >&2 ;;
    refused-otherwise) echo "request not granted" >&2 ;;
    refused-with-okay) echo "$okay"; echo "$refusal" >&2 ;;
    failed) echo "opening /dev/ptpX: No such device" >&2; exit 255 ;;
    failed-silently) exit 255 ;;
    failed-with-okay) echo "$okay"; exit 1 ;;
    silent) ;;
    reworded) echo "request accepted" ;;
    in-lines) printf '%s\\n' "first line" "$okay" "last line" ;;
    *) echo "stub: unknown answer $1" >&2; exit 99 ;;
esac
"""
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
SLEEP = """#!/bin/sh
echo "sleep $*" >> "$CALLS"
"""


def run(tmp_path, states, env=None, shell=()):
    """Run the script with the stubs; return the completed process and the calls.

    ``shell`` is the command of the shell that runs it, its ``#!/bin/sh`` by default.
    A variable that is None in ``env`` is left unset.
    """
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, text in [("testptp", TESTPTP), ("pmc", PMC), ("sleep", SLEEP)]:
        stub = stubs / name
        stub.write_text(text)
        stub.chmod(0o755)
    calls = tmp_path / "calls"
    calls.touch()
    full_env = {
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "CALLS": str(calls),
        "STATES": states,
        "TESTPTP": str(stubs / "testptp"),
        "PMC": str(stubs / "pmc"),
        "PTP_DEVICE": DEVICE,
        **(env or {}),
    }
    full_env = {name: value for name, value in full_env.items() if value is not None}
    result = subprocess.run([*shell, str(PPS_ENABLE)], env=full_env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, check=False, timeout=60)
    return result, calls.read_text().splitlines()


def test_the_script_is_executable_and_parses():
    assert os.access(PPS_ENABLE, os.X_OK), f"{PPS_ENABLE.name} is not executable"
    result = subprocess.run(["sh", "-n", str(PPS_ENABLE)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_pps_enable_sh_shellcheck_clean_at_error_level():
    # Without shellcheck: fails in CI (ADR 0019, amendment 1, item 4), skips elsewhere.
    result = shellcheck_at_error_level(PPS_ENABLE)
    assert result.returncode == 0, result.stdout + result.stderr


class TestRearm:
    """The PPS is armed at once, then again once ptp4l is SLAVE, or after the timeout."""

    def test_it_rearms_once_ptp4l_is_slave(self, tmp_path):
        result, calls = run(tmp_path, "- UNCALIBRATED SLAVE")
        assert result.returncode == 0, result.stderr
        assert calls == [*ARM, QUERY, "sleep 2", QUERY, "sleep 2", QUERY, *ARM]
        assert "SLAVE" in result.stdout

    def test_an_already_slave_ptp4l_is_not_waited_for(self, tmp_path):
        result, calls = run(tmp_path, "SLAVE")
        assert result.returncode == 0, result.stderr
        assert calls == [*ARM, QUERY, *ARM]

    @pytest.mark.parametrize("state", ["-", "LISTENING", "UNCALIBRATED", "FAULTY", "PRE_MASTER"])
    def test_without_slave_it_rearms_after_the_timeout(self, tmp_path, state):
        result, calls = run(tmp_path, state,
                            {"PPS_REARM_TIMEOUT": "6", "PPS_REARM_INTERVAL": "2"})
        assert result.returncode == 0, result.stderr
        assert calls == [*ARM, *[QUERY, "sleep 2"] * 3, *ARM]
        assert "did not reach SLAVE within 6s" in result.stdout + result.stderr

    def test_the_default_bound_is_sixty_seconds_every_two(self, tmp_path):
        result, calls = run(tmp_path, "LISTENING")
        assert result.returncode == 0, result.stderr
        assert calls == [*ARM, *[QUERY, "sleep 2"] * 30, *ARM]

    def test_the_default_device_is_ptp0(self, tmp_path):
        # The unit sets no PTP_DEVICE: its PPS is the default device's.
        result, calls = run(tmp_path, "SLAVE", {"PTP_DEVICE": None})
        assert result.returncode == 0, result.stderr
        arm = ["testptp -d /dev/ptp0 -L0,2", "testptp -d /dev/ptp0 -p 1000000000"]
        assert calls == [*arm, QUERY, *arm]

    def test_a_failed_arm_fails_without_waiting(self, tmp_path):
        result, calls = run(tmp_path, "SLAVE", {"TESTPTP_FAIL": "1"})
        assert result.returncode != 0
        assert calls == ARM[:1]


# The shells the script runs under: its own /bin/sh, then each POSIX shell
# there is (/bin/sh is dash on Debian, bash elsewhere).
SHELLS = [
    pytest.param((), id="sh"),
    *[pytest.param(command, id=command[0], marks=pytest.mark.skipif(
        shutil.which(command[0]) is None, reason=f"{command[0]} not available"))
      for command in [("dash",), ("bash", "--posix"), ("busybox", "sh")]],
]
# Every call of a run that finds ptp4l SLAVE at once, then of one that never
# does (PPS_REARM_TIMEOUT=6), and where each run's n-th testptp call is.
SLAVE_CALLS = [*ARM, QUERY, *ARM]
TIMEOUT_CALLS = [*ARM, *[QUERY, "sleep 2"] * 3, *ARM]
OKAY = ["set pin function okay", "periodic output request okay"] * 2
REFUSAL = ["PTP_PIN_SETFUNC: Invalid argument",
           "PTP_PEROUT_REQUEST: Operation not supported"] * 2
NTH = pytest.mark.parametrize("nth", [1, 2, 3, 4], ids=[
    "first-pin", "first-output", "second-pin", "second-output"])


def plan(nth, answer):
    """TESTPTP_PLAN whose n-th call alone gets ``answer``."""
    return {"TESTPTP_PLAN": " ".join(["ok"] * (nth - 1) + [answer])}


def up_to_testptp(calls, nth):
    """``calls`` up to and including the n-th call of testptp."""
    at = [i for i, call in enumerate(calls) if call.startswith("testptp ")]
    return calls[:at[nth - 1] + 1]


def okays(result):
    """The lines of testptp's accepted requests on the script's stdout, in order."""
    return [line for line in result.stdout.splitlines() if line in OKAY]


class TestRefusedRequest:
    """testptp exits 0 when the kernel refuses its request, with a message on stderr.

    The script fails then, at once, as when testptp exits non-zero: the unit
    reads failed, not active without a PPS.
    """

    @NTH
    @pytest.mark.parametrize("shell", SHELLS)
    def test_a_refusal_fails_at_once(self, tmp_path, shell, nth):
        result, calls = run(tmp_path, "SLAVE", plan(nth, "refused"), shell)
        assert calls == up_to_testptp(SLAVE_CALLS, nth)
        assert result.returncode != 0
        assert REFUSAL[nth - 1] in result.stderr
        assert okays(result) == OKAY[:nth - 1]

    @pytest.mark.parametrize("nth", [3, 4], ids=["pin", "output"])
    def test_a_refusal_after_the_slave_timeout_fails_at_once(self, tmp_path, nth):
        result, calls = run(tmp_path, "LISTENING",
                            {"PPS_REARM_TIMEOUT": "6", **plan(nth, "refused")})
        assert calls == up_to_testptp(TIMEOUT_CALLS, nth)
        assert result.returncode != 0
        assert REFUSAL[nth - 1] in result.stderr

    @NTH
    def test_every_line_of_the_message_is_shown(self, tmp_path, nth):
        result, calls = run(tmp_path, "SLAVE", plan(nth, "refused-in-lines"))
        assert calls == up_to_testptp(SLAVE_CALLS, nth)
        assert result.returncode != 0
        for line in ["first line", REFUSAL[nth - 1], "last line"]:
            assert line in result.stderr

    @NTH
    def test_a_message_of_another_wording_is_a_refusal(self, tmp_path, nth):
        result, calls = run(tmp_path, "SLAVE", plan(nth, "refused-otherwise"))
        assert calls == up_to_testptp(SLAVE_CALLS, nth)
        assert result.returncode != 0
        assert "request not granted" in result.stderr

    @NTH
    def test_a_message_is_a_refusal_whatever_stdout_says(self, tmp_path, nth):
        result, calls = run(tmp_path, "SLAVE", plan(nth, "refused-with-okay"))
        assert calls == up_to_testptp(SLAVE_CALLS, nth)
        assert result.returncode != 0
        assert REFUSAL[nth - 1] in result.stderr
        assert okays(result) == OKAY[:nth]


class TestFailedTestptp:
    """A non-zero exit of testptp fails the script at once, with or without a message."""

    @NTH
    @pytest.mark.parametrize(("answer", "stderr", "okay"), [
        ("failed", "opening /dev/ptpX: No such device", 0),
        ("failed-silently", "", 0),
        ("failed-with-okay", "", 1),
    ], ids=["message", "silent", "okay-on-stdout"])
    def test_a_non_zero_exit_fails_at_once(self, tmp_path, nth, answer, stderr, okay):
        result, calls = run(tmp_path, "SLAVE", plan(nth, answer))
        assert calls == up_to_testptp(SLAVE_CALLS, nth)
        assert result.returncode != 0
        assert stderr in result.stderr
        assert okays(result) == OKAY[:nth - 1 + okay]


class TestAcceptedRequest:
    """Exit 0 and nothing on stderr is a success, whatever stdout says.

    The host builds testptp from a kernel source that is not pinned: another
    wording must not fail a working PPS.
    """

    @pytest.mark.parametrize("shell", SHELLS)
    @pytest.mark.parametrize(("answer", "shown"), [
        ("ok", []),
        ("silent", []),
        ("reworded", ["request accepted"]),
        ("in-lines", ["first line", "last line"]),
    ], ids=["ok", "silent", "reworded", "in-lines"])
    def test_it_goes_on_and_shows_stdout(self, tmp_path, shell, answer, shown):
        result, calls = run(tmp_path, "SLAVE", {"TESTPTP_PLAN": " ".join([answer] * 4)}, shell)
        assert (result.returncode, result.stderr) == (0, "")
        assert calls == SLAVE_CALLS
        assert okays(result) == (OKAY if answer in ("ok", "in-lines") else [])
        lines = result.stdout.splitlines()
        assert [line for line in lines if line in shown] == shown * 4


class TestUnit:
    """pps-enable.service runs the script, ordered after ptp4l-client.service."""

    @pytest.fixture
    def lines(self):
        return PPS_ENABLE_UNIT.read_text().splitlines()

    def test_it_runs_the_script(self, lines):
        exec_start = [line for line in lines if line.startswith("ExecStart=")]
        assert exec_start == ["ExecStart=/opt/monitoring/services/pps-enable.sh"]

    def test_it_starts_after_ptp4l(self, lines):
        after = [unit for line in lines if line.startswith("After=")
                 for unit in line.removeprefix("After=").split()]
        assert "ptp4l-client.service" in after

    def test_it_stays_a_oneshot_that_remains_active(self, lines):
        assert {"Type=oneshot", "RemainAfterExit=yes"} <= set(lines)

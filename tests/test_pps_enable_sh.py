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

REPO_ROOT = Path(__file__).resolve().parent.parent
PPS_ENABLE = REPO_ROOT / "services" / "pps-enable.sh"
PPS_ENABLE_UNIT = REPO_ROOT / "services" / "pps-enable.service"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="sh not available")

DEVICE = "/dev/ptpX"
ARM = [f"testptp -d {DEVICE} -L0,2", f"testptp -d {DEVICE} -p 1000000000"]
QUERY = "pmc -u -b 0 GET PORT_DATA_SET"

# Each stub logs its call to $CALLS. testptp fails when TESTPTP_FAIL is set.
# pmc answers its n-th query with the n-th word of $STATES (the last one
# repeated), "-" standing for no answer (ptp4l not running yet), as pmc prints
# them.
TESTPTP = """#!/bin/sh
echo "testptp $*" >> "$CALLS"
[ -z "$TESTPTP_FAIL" ]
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


def run(tmp_path, states, env=None):
    """Run the script with the stubs; return the completed process and the calls."""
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
    result = subprocess.run([str(PPS_ENABLE)], env=full_env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, check=False)
    return result, calls.read_text().splitlines()


def test_the_script_is_executable_and_parses():
    assert os.access(PPS_ENABLE, os.X_OK), f"{PPS_ENABLE.name} is not executable"
    result = subprocess.run(["sh", "-n", str(PPS_ENABLE)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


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

    def test_a_failed_arm_fails_without_waiting(self, tmp_path):
        result, calls = run(tmp_path, "SLAVE", {"TESTPTP_FAIL": "1"})
        assert result.returncode != 0
        assert calls == ARM[:1]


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

"""Application Docker image tests (opt-in: ``--run-docker``, marker ``docker``).

These validate the *deployed* image (docker/Dockerfile, the service), not just
install.sh. They run **only on the dedicated bench**: Raspberry Pi 4 + PPK2 + a DUT
in source mode + Docker. Two complementary checks:

* ``test_docker_service_end_to_end``: run the container as the service and drive it
  from the host over the TCP control/data sockets (a real acquisition), then check
  a graceful ``docker stop``.
* ``test_docker_in_container_suite``: run the project's own ``--run-ppk2 --run-rpi4``
  suite *inside* the container (the image's self-test entrypoint).

The host PPS/PTP services are stopped for the duration (the container provides
them) and restored afterwards. See tests/README.md for the prerequisites.
"""

import json
import shutil
import socket
import subprocess
import time
from collections import Counter
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
IMAGE = "monitoring-service-test"
CONTAINER = "monitoring-docker-test"
# Host systemd services that conflict with the container's own PPS/PTP stack.
HOST_SERVICES = ["pps-enable.service", "ptp4l-client.service", "phc2sys-client.service"]
CONTROL_ADDR = ("127.0.0.1", 9000)
DATA_ADDR = ("127.0.0.1", 9001)


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


@pytest.fixture(scope="session")
def bench():
    """Skip unless we are on the Docker bench; return the docker command prefix."""
    if shutil.which("docker") is None:
        pytest.skip("docker is not available")
    if not Path("/dev/ptp0").exists():
        pytest.skip("/dev/ptp0 not present (not the PPS/PTP bench)")
    # Docker may need sudo (user not in the docker group on the bench).
    prefix = ["docker"]
    if _run(["docker", "info"]).returncode != 0:
        if _run(["sudo", "-n", "docker", "info"]).returncode != 0:
            pytest.skip("cannot talk to the docker daemon (with or without sudo)")
        prefix = ["sudo", "docker"]
    try:
        from ppk2 import PPK2_API
        if not PPK2_API.list_devices():
            pytest.skip("no PPK2 connected")
    except Exception as e:  # noqa: BLE001 - any import/enumeration failure -> skip
        pytest.skip(f"PPK2 driver unavailable: {e}")
    return prefix


def _sudo_systemctl(*args):
    return _run(["sudo", "systemctl", *args])


@pytest.fixture(scope="session")
def host_services_stopped(bench):
    """Stop the conflicting host PPS/PTP services, restoring the exact prior set."""
    active = [s for s in HOST_SERVICES
              if _run(["systemctl", "is-active", s]).stdout.strip() == "active"]
    if active:
        _sudo_systemctl("stop", *active)
    try:
        yield
    finally:
        if active:
            _sudo_systemctl("start", *active)


@pytest.fixture(scope="session")
def docker_image(bench):
    """Build the application image with dev deps (pytest) for the self-test."""
    result = _run(
        [*bench, "build", "-f", "docker/Dockerfile", "-t", IMAGE,
         "--build-arg", "INSTALL_DEV=1", "."],
        cwd=REPO_ROOT, timeout=2400,
    )
    assert result.returncode == 0, "image build failed:\n" + result.stdout[-3000:] + result.stderr[-3000:]
    return IMAGE


def _wait_for_log(bench, container, needle, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        logs = _run([*bench, "logs", container]).stdout + _run([*bench, "logs", container]).stderr
        if needle in logs:
            return
        time.sleep(1)
    raise AssertionError(f"{needle!r} not seen in container logs within {timeout}s")


def _collect_acquisition(params, overall_timeout):
    """Start an acquisition over the control socket and collect the streamed lines."""
    ctrl = socket.create_connection(CONTROL_ADDR, timeout=10)
    cf = ctrl.makefile("r")
    data = socket.create_connection(DATA_ADDR, timeout=10)
    data.settimeout(1.0)

    def cmd(message):
        ctrl.sendall((json.dumps(message) + "\n").encode())
        return json.loads(cf.readline())

    started = cmd({"action": "start", "params": params})
    assert started.get("status") == "ok", started

    lines, buffer = [], b""
    deadline = time.time() + overall_timeout
    last_poll = time.time()
    try:
        while time.time() < deadline:
            try:
                chunk = data.recv(65536)
            except socket.timeout:
                chunk = b""
            if chunk:
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    lines.append(line.decode(errors="replace"))
                continue
            if time.time() - last_poll >= 1.0:
                last_poll = time.time()
                try:
                    if cmd({"action": "status"}).get("state") != "running":
                        break
                except OSError:
                    break
    finally:
        data.close()
        ctrl.close()
    return lines


@pytest.mark.docker
def test_docker_service_end_to_end(bench, docker_image, host_services_stopped):
    """Run the image as the service and drive a real acquisition from the host."""
    _run([*bench, "rm", "-f", CONTAINER])
    run = _run([*bench, "run", "-d", "--name", CONTAINER, "--network", "host",
                "--privileged", "-e", "PTP_IFACE=eth0", docker_image])
    assert run.returncode == 0, run.stderr
    try:
        _wait_for_log(bench, CONTAINER, "Service ready", timeout=40)
        _wait_for_log(bench, CONTAINER, "to SLAVE", timeout=40)  # PTP locked
        time.sleep(3)

        lines = _collect_acquisition(
            {"time": 6, "mode": "source_meter", "voltage": 3300, "samples": 100, "pps_ptp": True},
            overall_timeout=40,
        )
        ts = [float(line.split(";")[0]) for line in lines if line.strip()]
        now = time.time()
        assert ts, "no measurement lines streamed"
        assert all(now - 90 < t <= now + 5 for t in ts), "timestamps not near current time"
        assert ts == sorted(ts), "timestamps not monotonically increasing"
        assert len(set(ts)) == len(ts), "duplicate timestamps"
        seconds = sorted({int(t) for t in ts})
        assert len(seconds) >= 3, f"expected >= 3 whole seconds, got {len(seconds)}"
        assert seconds == list(range(seconds[0], seconds[-1] + 1)), f"non-contiguous seconds: {seconds}"
        median_rps = sorted(Counter(int(t) for t in ts).values())[len(seconds) // 2]
        assert median_rps == 100, f"rows/sec={median_rps}, expected 100"

        # Power-only round trip on the real device: it must claim the PPK2,
        # report a state distinct from an acquisition, and release it again.
        # Ampere-meter (the default) sources no voltage, so it is safe whatever
        # the DUT wiring.
        ctrl = socket.create_connection(CONTROL_ADDR, timeout=10)
        cf = ctrl.makefile("r")

        def cmd(message):
            ctrl.sendall((json.dumps(message) + "\n").encode())
            return json.loads(cf.readline())

        try:
            assert cmd({"action": "power_only", "params": {}}).get("status") == "ok"
            status = cmd({"action": "status"})
            assert status["state"] == "powering", status
            assert status["data_lag_s"] is None, status
            assert cmd({"action": "start", "params": {}}).get("code") == "already_running"
            # stop ends only an acquisition; power_off ends the session (ADR 0020).
            assert cmd({"action": "stop"}).get("code") == "not_running"
            assert cmd({"action": "power_off"}) == {"status": "ok", "stop": "powered_off"}
            assert cmd({"action": "status"})["state"] == "idle"
        finally:
            ctrl.close()

        # Graceful shutdown: docker stop must exit 0 (DUT powered off cleanly).
        stop = _run([*bench, "stop", "-t", "20", CONTAINER])
        assert stop.returncode == 0, stop.stderr
        code = _run([*bench, "inspect", "-f", "{{.State.ExitCode}}", CONTAINER]).stdout.strip()
        assert code == "0", f"container exit code {code} (not a graceful stop)"
    finally:
        _run([*bench, "rm", "-f", CONTAINER])


@pytest.mark.docker
def test_docker_in_container_suite(bench, docker_image, host_services_stopped):
    """Run the project's --run-ppk2/--run-rpi4 suite inside the container."""
    name = CONTAINER + "-selftest"
    _run([*bench, "rm", "-f", name])
    try:
        result = _run(
            [*bench, "run", "--rm", "--name", name, "--network", "host", "--privileged",
             "-e", "PTP_IFACE=eth0", "-e", "SELFTEST=--run-ppk2 --run-rpi4", docker_image],
            timeout=900,
        )
        assert result.returncode == 0, (
            "in-container test suite failed:\n" + result.stdout[-4000:] + result.stderr[-2000:]
        )
    finally:
        _run([*bench, "rm", "-f", name])

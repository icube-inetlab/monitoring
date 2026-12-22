"""Non-invasive checks for install-docker.sh.

These never run the installer (no clone, no Docker daemon, no root): they parse
it with ``bash -n``, or source it and call its functions with every command that
would change the system replaced by a stub script on PATH; docker's is
``docker_stub_support``'s, which answers ``ps`` and ``inspect`` from a fake
container table. The Adecwatts compose overrides and the PTP container's file
are read as text, and merged by ``docker compose config`` (which changes
nothing) where the Docker CLI is installed.
"""

import functools
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from archive_download_support import (
    CURL_RAN_TO_STDOUT,
    FAILURE,
    FAILURE_IDS,
    FAILURES,
    NO_RESPONSE,
    NOT_2XX,
    SCRIPTED_URL,
    SUCCESSES,
    TRANSIENT,
    assert_announced_before_curl,
    assert_bounded_download,
    closed_port,
    curl_calls,
    expected_error,
    installer_lines,
    serve,
    write_curl_stub,
)
from ci_support import skip_unless_ci
from device_tree_support import fake_device_tree
from docker_stub_support import container, container_id, read_table, table_line, write_docker_stub
from drivers.registry import DRIVERS
from service_support import service_stop_worst_case_s

INSTALL_DOCKER_SH = Path(__file__).resolve().parent.parent / "install-docker.sh"
DOCKER_DIR = INSTALL_DOCKER_SH.parent / "docker"
REPO_URL = "https://github.com/icube-inetlab/monitoring.git"
STUBBED = ("git", "docker", "systemctl", "curl", "apt-get", "apt")
# Every stub, mktemp included, appends its command line here (in tmp_path): a
# call whose output a command substitution swallows still shows.
CALLS_LOG = "stub-calls.log"
# The fake container table docker's stub answers ps and inspect from (in
# tmp_path): "name state" lines.
CONTAINERS = "containers"
# The clone's docker/ files call() provides, each a stand-in naming its source.
SOURCE_DOCKER_FILES = ("Dockerfile", "docker-compose.yml", "docker-compose.deploy.yml",
                       "docker-compose.adecwatts.yml", "docker-compose.adecwatts-privileged.yml",
                       "docker-compose.mcp39f.yml", "docker-compose.mcp39f-privileged.yml",
                       "docker-compose.ptp.yml")
# The PTP container's compose file (ADR 0022 s3), deployed under its own name.
PTP_FILE = "docker-compose.ptp.yml"
# Seconds every stop the installer causes gives the service before SIGKILL (the
# maintainer's value, above the service's own worst-case shutdown): its `docker
# stop` and its `up -d` (which recreates a container an older install made).
STOP_S = 35
# The arguments of every `up -d` the installer runs (ADR 0022 s4: the orphans removed).
UP = f"up -d --remove-orphans -t {STOP_S}"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def stand_in(name: str) -> str:
    """The content call() gives the clone's docker/``name``: which file a copy is shows."""
    return f"# stand-in for docker/{name}\n"


def stub_calls(tmp_path) -> list[str]:
    """Every stubbed command call() logged, in order."""
    log = tmp_path / CALLS_LOG
    return log.read_text().splitlines() if log.exists() else []


def _compose_table(pairs, project: str = "monitoring") -> list[dict]:
    """(name, state) pairs as the service containers Compose made for ``project``
    (labels project, service, oneoff=False): a ``-ptp`` one its ptp service, any
    other its monitoring service. (C12: a container without them holds its name
    outside the project.)"""
    return [container(name, state, project=project,
                      service="ptp" if name.endswith("-ptp") else "monitoring")
            for name, state in pairs]


def _stop_by_id(name: str, drivers: str = "ppk2") -> str:
    """The trace of the installer's stop of the container ``name`` (C12: by its full ID)."""
    return f"docker stop -t {STOP_S} {container_id(name)} [DRIVERS={drivers}]"


def test_install_docker_sh_is_executable():
    # The README documents running it as `./install-docker.sh`.
    assert os.access(INSTALL_DOCKER_SH, os.X_OK), "install-docker.sh is not executable"


def test_install_docker_sh_syntax_is_valid():
    result = subprocess.run(["bash", "-n", str(INSTALL_DOCKER_SH)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def call(tmp_path, statements, env=None, active=(), enabled=(), stdin=subprocess.DEVNULL,
         containers=(), prefix=()):
    """Source install-docker.sh with stubs, then run ``statements``.

    Each stub is a script on PATH that prints ``+ <command>``; the docker stub
    adds ``[DRIVERS=...]``, the value its environment holds, which is what
    docker compose interpolates into the build. ``systemctl is-active`` and
    ``is-enabled`` answer instead, for the units in ``active`` and ``enabled``;
    docker's queries (``ps``, ``inspect``) too, from ``containers``, the
    host's containers as (name, state) pairs (no labels, no environment) or
    ``docker_stub_support.container`` rows (none by default; ``docker stop``
    leaves its container ``exited``). ``mktemp`` hands out ``src``, a
    stand-in for the clone, whose docker/ files hold ``stand_in(name)``. Every
    stub also logs its call (``stub_calls``). Only PATH and ``env`` reach the
    script; its standard input is ``stdin``, ``/dev/null`` by default. bash runs
    under the command ``prefix`` (none by default; ``device_tree_support``'s
    bwrap). Returns the completed process, the stubbed commands in order, and
    ``src``.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = shlex.quote(str(tmp_path / CALLS_LOG))
    for name in STUBBED:
        (bin_dir / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {calls}\necho "+ {name} $*"\n')
    (tmp_path / CONTAINERS).write_text("".join(table_line(row) + "\n" for row in containers))
    write_docker_stub(bin_dir, tmp_path, calls=tmp_path / CALLS_LOG,
                      containers=tmp_path / CONTAINERS, other="print")
    (bin_dir / "systemctl").write_text("\n".join([
        "#!/bin/sh",
        f'echo "systemctl $*" >> {calls}',
        'case "$1" in',
        f'    is-active) case " {" ".join(active)} " in *" $2 "*) echo active ;; *) echo inactive ;; esac ;;',
        f'    is-enabled) case " {" ".join(enabled)} " in *" $2 "*) echo enabled ;; *) echo disabled ;; esac ;;',
        '    *) echo "+ systemctl $*" ;;',
        "esac",
        "",
    ]))
    src = tmp_path / "src"
    (src / "docker").mkdir(parents=True)
    for name in SOURCE_DOCKER_FILES:
        (src / "docker" / name).write_text(stand_in(name))
    (bin_dir / "mktemp").write_text(
        f'#!/bin/sh\necho "mktemp $*" >> {calls}\necho {shlex.quote(str(src))}\n')
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    script = "\n".join([
        f"source {shlex.quote(str(INSTALL_DOCKER_SH))}",
        "require_root() { :; }",
        statements,
    ])
    path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    # Without a terminal the prompts take their defaults, even when pytest runs
    # in one. Bounded: a prompt the test did not answer on its terminal fails
    # the test instead of hanging the suite.
    result = subprocess.run([*prefix, "bash", "-c", script], env={"PATH": path, **(env or {})},
                            stdin=stdin, capture_output=True, text=True, check=False,
                            timeout=60)
    commands = [line[2:].strip() for line in result.stdout.splitlines() if line.startswith("+ ")]
    return result, commands, src


class TestDrivers:
    """DRIVERS selects the submodules fetched and the drivers the image is built with.

    The default, ppk2, fetches and builds what the script did before the image
    could carry the PicoScope (ADR 0013, addendum A13).
    """

    def test_its_driver_map_is_the_registry(self, tmp_path):
        # DRIVER_SUBMODULE restates drivers/registry.py in bash, as install.sh's does.
        result, _, _ = call(tmp_path, 'for d in "${!DRIVER_SUBMODULE[@]}"; do echo "$d=${DRIVER_SUBMODULE[$d]}"; done')
        assert result.returncode == 0, result.stderr
        assert dict(line.split("=") for line in result.stdout.split()) == {
            name: entry.package for name, entry in DRIVERS.items()}

    @pytest.mark.parametrize(("env", "submodules"), [
        ({}, "ppk2"), ({"DRIVERS": "ppk2"}, "ppk2"), ({"DRIVERS": "picoscope"}, "picoscope_mso"),
        ({"DRIVERS": "ppk2,picoscope"}, "ppk2 picoscope_mso"),
        ({"DRIVERS": "adecwatts"}, "adecwatts"),
        ({"DRIVERS": "ppk2,picoscope,adecwatts"}, "ppk2 picoscope_mso adecwatts"),
        ({"DRIVERS": "mcp39f", "PTP_ONLY": "1"}, "mcp39f"),
        ({"DRIVERS": "mcp39f,ppk2", "PTP_ONLY": "1"}, "mcp39f ppk2"),
    ], ids=["default", "ppk2", "picoscope", "both", "adecwatts", "all-three", "mcp39f", "mcp39f-mixed"])
    def test_the_clone_fetches_the_selected_driver_submodules_only(self, tmp_path, env, submodules):
        result, commands, src = call(tmp_path, "resolve_drivers; fetch_source", env)
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"git clone {REPO_URL} {src}",
            f"git -C {src} submodule update --init --recursive -- {submodules}",
        ]

    @pytest.mark.parametrize(("env", "drivers"), [
        ({}, "ppk2"), ({"DRIVERS": "ppk2,picoscope"}, "ppk2,picoscope"),
    ], ids=["default", "both"])
    def test_the_build_receives_the_selected_drivers(self, tmp_path, env, drivers):
        deploy_dir = tmp_path / "deploy"
        result, commands, src = call(tmp_path, "main",
                                     {**env, "MONITORING_DOCKER_DIR": str(deploy_dir)})
        assert result.returncode == 0, result.stderr
        compose = f"docker compose -p monitoring -f {deploy_dir}/docker-compose.yml"
        assert commands == [
            f"git clone {REPO_URL} {src}",
            f"git -C {src} submodule update --init --recursive -- "
            f"{' '.join(DRIVERS[d].package for d in drivers.split(','))}",
            f"docker compose -f {src}/docker/docker-compose.yml build [DRIVERS={drivers}]",
            f"{compose} {UP} [DRIVERS={drivers}]",
            f"{compose} ps [DRIVERS={drivers}]",
        ]

    @pytest.mark.parametrize(("drivers", "unknown"), [
        ("ppk3", "ppk3"), ("PPK2", "PPK2"), ("picoscope_mso", "picoscope_mso"),
        ("ppk2,PicoScope", "PicoScope"), (",", ""),
    ])
    def test_an_unknown_driver_is_refused_before_any_change(self, tmp_path, drivers, unknown):
        result, commands, _ = call(tmp_path, "main", {"DRIVERS": drivers})
        assert (result.returncode, commands) == (1, [])
        refusal = f"[ERROR] Unknown driver '{unknown}' in DRIVERS={drivers} (known: "
        assert result.stderr.startswith(refusal) and result.stderr.endswith(").\n")
        # bash lists an associative array's keys in no set order.
        known = result.stderr[len(refusal):-len(").\n")]
        assert sorted(known.split()) == ["adecwatts", "mcp39f", "picoscope", "ppk2"]


class TestMcp39fDeployment:
    """MCP39F deployment is no longer deferred: a selection naming mcp39f outside
    --ptp-only needs its settings (TestMcp39f), refused before any change and the
    root check without them; a PTP-only install stays available."""

    @pytest.fixture(autouse=True)
    def copied_installer(self, tmp_path, monkeypatch):
        copied = tmp_path / "install-docker.sh"
        shutil.copyfile(INSTALL_DOCKER_SH, copied)
        monkeypatch.setitem(globals(), "INSTALL_DOCKER_SH", copied)

    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f", "mcp39f,adecwatts"])
    @pytest.mark.parametrize("root", [False, True])
    def test_refused_before_any_side_effect_or_root_check(self, tmp_path, mv2, drivers, root):
        # Without MCP39F_CONFIG, for it (the MV2's settings given with
        # adecwatts, whose checks come first), never as a deferred driver.
        deployment = tmp_path / "deployment"
        deployment.mkdir()
        earlier = deployment / ".env"
        earlier.write_text("unchanged=yes\n")
        statement = "main" if root else "require_root() { exit 17; }; main"
        env = {"DRIVERS": drivers, "MONITORING_DOCKER_DIR": str(deployment)}
        if "adecwatts" in drivers:
            env.update(ADECWATTS_CONFIG=str(mv2.toml), ADECWATTS_PORT=str(mv2.port))
        result, commands, _ = call(tmp_path, statement, env)
        assert (result.returncode, commands) == (1, [])
        assert _errors(result.stderr) == [MCP39F_NEEDS_CONFIG.format(drivers)]
        assert "not supported" not in result.stderr and "deferred" not in result.stderr
        assert earlier.read_text() == "unchanged=yes\n"
        assert sorted(path.name for path in deployment.iterdir()) == [".env"]
        log = tmp_path / CALLS_LOG
        assert not log.exists() or log.read_text() == ""

    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f"])
    @pytest.mark.parametrize("how", ["flag", "environment"])
    def test_a_known_mcp39f_selection_does_not_block_ptp_only(self, tmp_path, drivers, how):
        deployment = tmp_path / "deployment"
        env = {"DRIVERS": drivers, "MONITORING_DOCKER_DIR": str(deployment)}
        if how == "environment":
            env["PTP_ONLY"] = "1"
        result, commands, _ = call(tmp_path, "main --ptp-only" if how == "flag" else "main", env)
        assert result.returncode == 0, result.stderr
        ups = [command for command in commands if " up -d " in command]
        assert len(ups) == 1
        assert str(deployment / "docker-compose.ptp.yml") in ups[0]
        assert str(deployment / "docker-compose.yml") not in ups[0]
        assert "not supported" not in result.stderr
        assert "MONITORING_MCP39F_CONFIG" not in (deployment / ".env").read_text()


HOST_UNITS = ["pps-enable.service", "ptp4l-client.service", "phc2sys-client.service"]
# The places of the PPS/PTP stack install-docker.sh takes (ADR 0016, 0019, 0022).
STACKS = {"container", "ptp-container", "host", "none"}


def _known_stacks(stderr: str, bad: str = "both") -> set[str]:
    """The values the [ERROR] line refusing the stack ``bad`` lists after its name.

    Its words but "known", "expected", "or", "and": exactly the stacks taken,
    whichever way they are listed.
    """
    line = next(line for line in stderr.splitlines()
                if line.startswith("[ERROR]") and f"'{bad}'" in line)
    words = set(re.findall(r"[A-Za-z][A-Za-z_-]*", line.split(f"'{bad}'", 1)[1]))
    return words - {"known", "expected", "or", "and"}


def _asked_stacks(stderr: str) -> list[str] | None:
    """The stacks the terminal's question lists in its ``[a/b/...]``; None if not asked."""
    found = re.findall(r"\[([a-z-]+(?:/[a-z-]+)+)\]", stderr)
    return found[-1].split("/") if found else None


def _deploy(tmp_path, src, deploy_dir, project="monitoring", build_from=None, retire=None,
            stop=None, files=("docker-compose.yml",), drivers="ppk2"):
    """The commands of a default deployment from ``build_from`` (the clone ``src``).

    ``retire``, then ``stop`` (a ``docker stop``), between the build and ``up
    -d``; ``files``: the deployment's compose files, in order. Every ``up -d``
    removes the orphans (ADR 0022 s4): a service no longer in the files, the
    PTP container's after a move away from it.
    """
    compose = f"docker compose -p {project} " + " ".join(
        f"-f {deploy_dir}/{name}" for name in files)
    build = f"docker compose -f {build_from or src}/docker/docker-compose.yml build [DRIVERS={drivers}]"
    clone = [] if build_from else [
        f"git clone {REPO_URL} {src}",
        f"git -C {src} submodule update --init --recursive -- "
        f"{' '.join(DRIVERS[d].package for d in drivers.split(','))}"]
    return [*clone, build, *([retire] if retire else []), *([stop] if stop else []),
            f"{compose} {UP} [DRIVERS={drivers}]",
            f"{compose} ps [DRIVERS={drivers}]"]


def _env_file(deploy_dir) -> dict[str, str]:
    lines = (deploy_dir / ".env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines if not line.startswith("#"))


class TestPtpStack:
    """--ptp (PTP_STACK) puts the whole PPS/PTP stack in the container or on the host (ADR 0016).

    container is the default, the stack the container always ran; host
    requires the three host units active, and the container runs none of the
    stack. Never a mix: the container stack retires the host's units.
    """

    def _main(self, tmp_path, *args, env=None, **kwargs):
        deploy_dir = tmp_path / "deploy"
        result, commands, src = call(tmp_path, f"main {' '.join(args)}",
                                     {"MONITORING_DOCKER_DIR": str(deploy_dir), **(env or {})},
                                     **kwargs)
        return result, commands, src, deploy_dir

    def test_the_container_stack_is_the_default(self, tmp_path):
        result, commands, src, deploy_dir = self._main(tmp_path)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir)
        assert _env_file(deploy_dir) == {
            "COMPOSE_PROJECT_NAME": "monitoring", "MONITORING_IMAGE_NAME": "monitoring-service",
            "MONITORING_CONTAINER": "monitoring-service", "MONITORING_PTP_STACK": "container"}

    @pytest.mark.parametrize("args", [["--ptp", "host"], ["--ptp=host"]])
    def test_the_host_stack_runs_on_the_active_host_units(self, tmp_path, args):
        result, commands, src, deploy_dir = self._main(tmp_path, *args, active=HOST_UNITS)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir)
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "host"

    def test_the_host_stack_is_refused_before_any_change_without_its_units(self, tmp_path):
        result, commands, _, deploy_dir = self._main(tmp_path, "--ptp", "host",
                                                     active=HOST_UNITS[:2])
        assert (result.returncode, commands) == (1, [])
        assert "not active: phc2sys-client.service" in result.stderr
        assert "install.sh --ptp host" in result.stderr
        assert not deploy_dir.exists()

    def test_the_container_stack_beside_host_units_is_refused_without_a_terminal(self, tmp_path):
        result, commands, _, _ = self._main(tmp_path, enabled=["pps-enable.service"])
        assert (result.returncode, commands) == (1, [])
        assert "STOP_HOST_PTP=1" in result.stderr

    def test_the_container_stack_retires_the_host_units_before_it_starts(self, tmp_path):
        result, commands, src, deploy_dir = self._main(
            tmp_path, env={"STOP_HOST_PTP": "1"}, active=HOST_UNITS[1:], enabled=HOST_UNITS[:1])
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, retire=(
            "systemctl disable --now " + " ".join(HOST_UNITS)))

    @pytest.mark.parametrize("args", [["--ptp", "both"], ["--ptp"], ["--bogus"]],
                             ids=["unknown-stack", "missing-value", "unknown-option"])
    def test_a_bad_option_is_refused_before_any_change(self, tmp_path, args):
        result, commands, _, _ = self._main(tmp_path, *args)
        assert (result.returncode, commands) == (1, [])

    def test_a_terminal_is_asked(self, tmp_path):
        leader, follower = os.openpty()
        try:
            os.write(leader, b"host\n")
            result, _, _, deploy_dir = self._main(tmp_path, active=HOST_UNITS, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        assert result.returncode == 0, result.stderr
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "host"

    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp", "none"], {}), (["--ptp=none"], {}), ([], {"PTP_STACK": "none"}),
    ], ids=["option", "option-equals", "environment"])
    def test_no_stack_deploys_beside_the_host_units_untouched(self, tmp_path, args, env):
        # A host without PPS/PTP (ADR 0019 s6): nothing to mix, so no refusal
        # without a terminal, and no unit retired.
        result, commands, src, deploy_dir = self._main(tmp_path, *args, env=env,
                                                       active=HOST_UNITS, enabled=HOST_UNITS)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir)
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "none"

    @pytest.mark.parametrize(("stack", "queried"), [("none", False), ("container", True)])
    def test_no_stack_queries_no_unit(self, tmp_path, stack, queried):
        calls = tmp_path / "systemctl.calls"
        result, _, _ = call(tmp_path, f'systemctl() {{ echo "$*" >> {calls}; }}; '
                                      f"PTP_STACK={stack}; check_ptp_stack; "
                                      'echo "retire=${#RETIRE_HOST_PTP[@]}"')
        assert result.returncode == 0, result.stderr
        assert "retire=0" in result.stdout.splitlines()
        # The container stack's check does query, so the stub would show it.
        assert calls.exists() == queried

    def test_an_unknown_stack_is_refused_naming_the_known_ones(self, tmp_path):
        # The four, ptp-container among them (ADR 0022 s4).
        result, commands, _, deploy_dir = self._main(tmp_path, "--ptp", "both")
        assert (result.returncode, commands) == (1, [])
        assert _known_stacks(result.stderr) == STACKS
        assert not deploy_dir.exists()

    def test_a_terminal_can_answer_none(self, tmp_path):
        leader, follower = os.openpty()
        try:
            os.write(leader, b"none\n")
            result, commands, src, deploy_dir = self._main(tmp_path, active=HOST_UNITS,
                                                           enabled=HOST_UNITS, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir)
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "none"


@pytest.mark.parametrize("macos", [False, True], ids=["linux", "macos"])
def test_the_root_check(tmp_path, macos):
    # The guard itself, which every other test replaces: this process's own user,
    # and none asked for on macOS (Docker Desktop).
    result, _, _ = call(tmp_path, f"source {shlex.quote(str(INSTALL_DOCKER_SH))}; "
                        f"is_macos() {{ return {0 if macos else 1}; }}; require_root; echo reached")
    expected = ((0, "reached\n", "") if macos or os.geteuid() == 0 else
                (1, "", "[ERROR] This script must be run as root (sudo) on Linux.\n"))
    assert (result.returncode, result.stdout, result.stderr) == expected


class TestNames:
    """The image, container and compose project can be named: a test beside a deployment (ADR 0016)."""

    def test_the_names_and_endpoints_reach_compose_and_its_env_file(self, tmp_path):
        deploy_dir = tmp_path / "deploy"
        env = {"MONITORING_DOCKER_DIR": str(deploy_dir), "MONITORING_PROJECT": "mon-test",
               "MONITORING_IMAGE_NAME": "mon-test-image", "MONITORING_CONTAINER": "mon-test",
               "MONITORING_CONTROL_ADDR": "127.0.0.1:9100",
               "MONITORING_DATA_ADDR": "127.0.0.1:9101"}
        result, commands, src = call(tmp_path, "main", env)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, project="mon-test")
        assert _env_file(deploy_dir) == {
            "COMPOSE_PROJECT_NAME": "mon-test", "MONITORING_IMAGE_NAME": "mon-test-image",
            "MONITORING_CONTAINER": "mon-test", "MONITORING_PTP_STACK": "container",
            "MONITORING_CONTROL_ADDR": "127.0.0.1:9100", "MONITORING_DATA_ADDR": "127.0.0.1:9101"}

    @pytest.mark.parametrize("args", ["", "--ptp-only"], ids=["service", "ptp-only"])
    @pytest.mark.parametrize("name", ["Mon-test", "mon.test", "mon test", "-mon", "_mon",
                                      f"mon-{chr(0xE9)}"])
    def test_a_project_name_compose_refuses_is_refused_before_any_change(self, tmp_path, name,
                                                                         args):
        # Compose refuses it only once the image is built and the host's units
        # retired; here before the root check (whose stand-in exits 17). In a
        # locale where [a-z] takes an accented letter.
        deploy_dir = tmp_path / "deploy"
        result, commands, _ = call(tmp_path, f"{NOT_ROOT}main {args}",
                                   {"MONITORING_DOCKER_DIR": str(deploy_dir),
                                    "MONITORING_PROJECT": name, "STOP_HOST_PTP": "1",
                                    "LC_ALL": "fr_FR.UTF-8"},
                                   active=HOST_UNITS, enabled=HOST_UNITS)
        assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
        assert _errors(result.stderr) == [
            f"[ERROR] Not a Compose project name: MONITORING_PROJECT={name} (lowercase letters, "
            "digits, '_' and '-', starting with a letter or a digit)."]
        assert stub_calls(tmp_path) == []
        assert not deploy_dir.exists()

    @pytest.mark.parametrize("name", ["0", "a_b-", "monitoring2"])
    def test_a_project_name_compose_takes_reaches_the_root_check(self, tmp_path, name):
        result, commands, _ = call(tmp_path, f"{NOT_ROOT}main", {"MONITORING_PROJECT": name})
        assert (result.returncode, commands) == (17, []), result.stderr
        assert _errors(result.stderr) == []

    @pytest.mark.parametrize(("args", "names"), [
        ("", ["docker-compose.yml"]),
        ("--ptp ptp-container", ["docker-compose.yml", "docker-compose.adecwatts-privileged.yml",
                                 PTP_FILE]),
        ("--ptp-only", [PTP_FILE]),
    ], ids=["default", "every-file", "ptp-only"])
    def test_the_last_lines_are_commands_for_this_deployment(self, tmp_path, mv2, args, names):
        # Pasted into a shell, from any directory: the project, each file, and a
        # directory needing quotes. logs, for a deployment without the service's
        # container too.
        deploy_dir = tmp_path / "the lab's files"
        env = {"MONITORING_DOCKER_DIR": str(deploy_dir), "MONITORING_PROJECT": "mon-test",
               "MONITORING_CONTAINER": "mon-test"}
        if len(names) == 3:
            env.update(DRIVERS="ppk2,adecwatts", ADECWATTS_CONFIG=str(mv2.toml),
                       ADECWATTS_PORT=str(mv2.port))
        result, _, _ = call(tmp_path, f"main {args}", env)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        (at,) = [i for i, line in enumerate(lines) if "Useful commands:" in line]
        compose = ["docker", "compose", "-p", "mon-test",
                   *[word for name in names for word in ("-f", f"{deploy_dir}/{name}")]]
        assert [shlex.split(line) for line in lines[at + 1:]] == [
            ["[INFO]", *compose, "logs", "-f"], ["[INFO]", *compose, "down"],
            ["[INFO]", "Installation", "complete."]]

    @pytest.mark.parametrize("compose", ["docker-compose.yml", "docker-compose.deploy.yml"])
    def test_the_compose_files_take_the_names_with_the_earlier_defaults(self, compose):
        text = (INSTALL_DOCKER_SH.parent / "docker" / compose).read_text()
        assert "image: ${MONITORING_IMAGE_NAME:-monitoring-service}" in text
        assert "container_name: ${MONITORING_CONTAINER:-monitoring-service}" in text
        assert "MONITORING_PTP_STACK=${MONITORING_PTP_STACK:-container}" in text


CM4 = "Raspberry Pi Compute Module 4 Rev 1.1"
CM5 = "Raspberry Pi Compute Module 5 Rev 1.0"
PI4B = "Raspberry Pi 4 Model B Rev 1.4"
PI5 = "Raspberry Pi 5 Model B Rev 1.0"


def _logical_lines(path: Path) -> list[str]:
    """``path``'s lines, those continued with a backslash joined."""
    joined, current = [], ""
    for line in path.read_text().splitlines():
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        joined.append(current + line)
        current = ""
    return joined


class TestGpioExtra:
    """The image's GPIO extra follows the board, as install.sh's does (ADR 0019 s6)."""

    def _resolve(self, tmp_path, model, env):
        return call(tmp_path, f"board_model() {{ printf %s {shlex.quote(model)}; }}; "
                              "resolve_gpio_extra; "
                              """sh -c 'echo "GPIO=${MONITORING_GPIO_EXTRA-unset}"'""", env)[0]

    @pytest.mark.parametrize(("model", "env", "expected"), [
        (CM4, {}, "cm4"), (CM5, {}, "cm5"), (PI4B, {}, ""), (PI5, {}, ""), ("", {}, ""),
        (CM4, {"GPIO_EXTRA": ""}, ""), ("", {"GPIO_EXTRA": "cm4"}, "cm4"),
        (PI4B, {"GPIO_EXTRA": "cm5"}, "cm5"), (CM5, {"GPIO_EXTRA": "cm4"}, "cm4"),
    ], ids=["cm4", "cm5", "pi4b", "pi5", "no-model", "cm4-given-empty", "given-cm4",
            "pi4b-given-cm5", "cm5-given-cm4"])
    def test_the_extra_is_exported_from_the_board_unless_given(self, tmp_path, model, env,
                                                               expected):
        # Exported: the sh child, as docker compose, sees it.
        result = self._resolve(tmp_path, model, env)
        assert result.returncode == 0, result.stderr
        assert [line for line in result.stdout.splitlines() if line.startswith("GPIO=")] == [
            f"GPIO={expected}"]

    @pytest.mark.parametrize("value", ["cm3", "CM4", "pi4", "cm4 ", "none"])
    def test_another_extra_is_refused(self, tmp_path, value):
        result = self._resolve(tmp_path, CM4, {"GPIO_EXTRA": value})
        assert result.returncode == 1
        assert "GPIO=" not in result.stdout

    def test_another_extra_is_refused_before_any_change(self, tmp_path):
        result, commands, _ = call(tmp_path, "main", {"GPIO_EXTRA": "cm3",
                                                      "MONITORING_DOCKER_DIR": str(tmp_path / "d")})
        assert (result.returncode, commands) == (1, [])

    @pytest.mark.parametrize(("model", "expected"), [(CM4, "cm4"), (CM5, "cm5"), (PI4B, "")],
                             ids=["cm4", "cm5", "pi4b"])
    def test_the_build_receives_it(self, tmp_path, model, expected):
        probe = tmp_path / "probe-bin"
        probe.mkdir()
        # Its queries find no container, as on a fresh host: the ps of C12's
        # container names, of C13's projects and of C14's running containers.
        # With none running, C14's container inspect is never reached (its
        # cases are stubbed all the same).
        (probe / "docker").write_text(
            '#!/bin/sh\ncase "$1 $2" in ps*|inspect*|"container inspect"|"container ls") exit 0 ;; '
            'esac\necho "+ docker $* [GPIO=${MONITORING_GPIO_EXTRA-unset}]"\n')
        (probe / "docker").chmod(0o755)
        result, commands, src = call(tmp_path, f"PATH={probe}:$PATH; "
                                               f"board_model() {{ printf %s {shlex.quote(model)}; }}; main",
                                     {"MONITORING_DOCKER_DIR": str(tmp_path / "deploy")})
        assert result.returncode == 0, result.stderr
        assert [c for c in commands if c.endswith(f"build [GPIO={expected}]")] == [
            f"docker compose -f {src}/docker/docker-compose.yml build [GPIO={expected}]"]

    def test_the_dockerfile_builds_the_extra_given_cm4_by_default(self):
        lines = _logical_lines(INSTALL_DOCKER_SH.parent / "docker" / "Dockerfile")
        arg = lines.index("ARG GPIO_EXTRA=cm4")
        run = [i for i, line in enumerate(lines)
               if line.startswith("RUN ") and "/opt/monitoring/install.sh" in line]
        assert len(run) == 1
        # Declared in the stage that runs install.sh: an ARG before its FROM
        # would reach the RUN empty, an image without the extra.
        stage = max(i for i, line in enumerate(lines[:run[0]]) if line.startswith("FROM "))
        assert stage < arg < run[0]
        assert 'FORCE_EXTRA="${GPIO_EXTRA}"' in lines[run[0]].split()
        assert "FORCE_EXTRA=cm4" not in lines[run[0]]


# The board's model file; CI's container and the x86_64 dev PC have none.
DEVICE_TREE_MODEL = Path("/proc/device-tree/model")


def require_no_device_tree() -> None:
    """Skip (fail in CI) when this host has a device tree: the cases need its absence."""
    if DEVICE_TREE_MODEL.exists():
        skip_unless_ci(f"{DEVICE_TREE_MODEL} exists on this host")


def _kernel_model(model: str) -> bytes:
    """A device-tree model file as the kernel writes it: the model, then a NUL."""
    return model.encode() + b"\0"


# (test-hardener) Other models of the same classes, and a compute module of
# neither (tests/test_setup_sh.py's board classes): "Compute Module 4" or "5"
# anywhere in the model decides, whatever the revision or variant.
CM4_REV_1_0 = "Raspberry Pi Compute Module 4 Rev 1.0"
CM5_LITE = "Raspberry Pi Compute Module 5 Lite Rev 1.0"
CM3_PLUS = "Raspberry Pi Compute Module 3 Plus Rev 1.0"


class TestDeviceTreeModel:
    """With /proc/device-tree/model present, install-docker.sh's own board_model reads
    it, its NUL dropped, and the GPIO extra follows it (C17: the read unchanged). The
    file is faked for the child alone (``device_tree_support``, bwrap)."""

    @pytest.mark.parametrize("model", [CM4, CM5, PI4B])
    def test_its_board_model_prints_the_model_without_its_nul(self, tmp_path, model):
        result = subprocess.run(
            [*fake_device_tree(tmp_path, _kernel_model(model)), "bash", "-c",
             f"source {shlex.quote(str(INSTALL_DOCKER_SH))}; board_model; "
             'echo "|status=$?"'],
            env={"PATH": os.environ["PATH"]}, stdin=subprocess.DEVNULL, capture_output=True,
            check=False, timeout=60)
        assert (result.returncode, result.stdout, result.stderr) == (
            0, model.encode() + b"|status=0\n", b"")

    @pytest.mark.parametrize(("model", "env", "expected"), [
        (CM4, {}, "cm4"), (CM5, {}, "cm5"), (PI4B, {}, ""), (PI5, {}, ""),
        (CM4_REV_1_0, {}, "cm4"), (CM5_LITE, {}, "cm5"), (CM3_PLUS, {}, ""), ("", {}, ""),
        (CM4, {"GPIO_EXTRA": ""}, ""), (CM5, {"GPIO_EXTRA": "cm4"}, "cm4"),
        (PI4B, {"GPIO_EXTRA": "cm5"}, "cm5"),
    ], ids=["cm4", "cm5", "pi4b", "pi5", "cm4-rev-1.0", "cm5-lite", "cm3-plus", "empty-model",
            "cm4-given-empty", "cm5-given-cm4", "pi4b-given-cm5"])
    def test_the_extra_follows_the_model_unless_given(self, tmp_path, model, env, expected):
        result, _, _ = call(tmp_path, "resolve_gpio_extra; "
                                      """sh -c 'echo "GPIO=${MONITORING_GPIO_EXTRA-unset}"'""",
                            env, prefix=fake_device_tree(tmp_path, _kernel_model(model)))
        assert result.returncode == 0, result.stderr
        assert result.stderr == "", result.stderr
        assert result.stdout.splitlines() == [f"[INFO] GPIO extra: {expected or 'none'}",
                                              f"GPIO={expected}"]

    @pytest.mark.parametrize(("model", "expected"), [(CM4, "cm4"), (CM5, "cm5"), (PI4B, "")],
                             ids=["cm4", "cm5", "pi4b"])
    def test_an_install_builds_the_extra_of_the_model(self, tmp_path, model, expected):
        prefix = fake_device_tree(tmp_path, _kernel_model(model))
        probe = tmp_path / "probe-bin"
        probe.mkdir()
        (probe / "docker").write_text(
            '#!/bin/sh\ncase "$1 $2" in ps*|inspect*|"container inspect"|"container ls") exit 0 ;; '
            'esac\necho "+ docker $* [GPIO=${MONITORING_GPIO_EXTRA-unset}]"\n')
        (probe / "docker").chmod(0o755)
        result, commands, src = call(tmp_path, f"PATH={probe}:$PATH; main",
                                     {"MONITORING_DOCKER_DIR": str(tmp_path / "deploy")},
                                     prefix=prefix)
        assert result.returncode == 0, result.stderr
        assert f"[INFO] GPIO extra: {expected or 'none'}" in result.stdout.splitlines()
        assert [c for c in commands if " build " in f"{c} "] == [
            f"docker compose -f {src}/docker/docker-compose.yml build [GPIO={expected}]"]


class TestNoDeviceTree:
    """On a host without /proc/device-tree/model, install-docker.sh's own board_model is
    silent (C17): nothing on stdout or stderr, status 0; the GPIO extra none unless given.

    The input redirection used to fail before its ``2>/dev/null`` applied:
    ``install-docker.sh: line 387: /proc/device-tree/model: No such file or
    directory`` in the install log. Every other test stubs board_model.
    """

    def test_its_board_model_is_silent(self):
        require_no_device_tree()
        result = subprocess.run(
            ["bash", "-c", f"source {shlex.quote(str(INSTALL_DOCKER_SH))}; board_model; "
                           'echo "status=$?"'],
            env={"PATH": os.environ["PATH"]}, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, check=False, timeout=60)
        assert (result.returncode, result.stdout, result.stderr) == (0, "status=0\n", "")

    @pytest.mark.parametrize(("env", "expected"), [
        ({}, ""), ({"GPIO_EXTRA": "cm4"}, "cm4"), ({"GPIO_EXTRA": "cm5"}, "cm5"),
        ({"GPIO_EXTRA": ""}, ""),
    ], ids=["unset", "given-cm4", "given-cm5", "given-empty"])
    def test_the_extra_is_none_unless_given(self, tmp_path, env, expected):
        require_no_device_tree()
        result, _, _ = call(tmp_path, "resolve_gpio_extra; "
                                      """sh -c 'echo "GPIO=${MONITORING_GPIO_EXTRA-unset}"'""", env)
        assert result.returncode == 0, result.stderr
        assert result.stderr == "", result.stderr
        assert result.stdout.splitlines() == [f"[INFO] GPIO extra: {expected or 'none'}",
                                              f"GPIO={expected}"]

    def test_an_install_says_nothing_of_it(self, tmp_path):
        # A whole run reaching the model read: no device-tree message
        # anywhere, the image built without a GPIO extra.
        require_no_device_tree()
        probe = tmp_path / "probe-bin"
        probe.mkdir()
        (probe / "docker").write_text(
            '#!/bin/sh\ncase "$1 $2" in ps*|inspect*|"container inspect"|"container ls") exit 0 ;; '
            'esac\necho "+ docker $* [GPIO=${MONITORING_GPIO_EXTRA-unset}]"\n')
        (probe / "docker").chmod(0o755)
        result, commands, src = call(tmp_path, f"PATH={probe}:$PATH; main",
                                     {"MONITORING_DOCKER_DIR": str(tmp_path / "deploy")})
        assert result.returncode == 0, result.stderr
        assert "device-tree" not in result.stdout + result.stderr, result.stderr
        assert "[INFO] GPIO extra: none" in result.stdout.splitlines()
        assert [c for c in commands if c.endswith("build [GPIO=]")] == [
            f"docker compose -f {src}/docker/docker-compose.yml build [GPIO=]"]

    def test_compose_passes_it_cm4_when_unset_empty_when_empty(self):
        # ${VAR-default}: the default only when unset, so an empty value (no
        # GPIO extra) reaches the build; ${VAR:-default} would make it cm4.
        text = (INSTALL_DOCKER_SH.parent / "docker" / "docker-compose.yml").read_text()
        assert _yaml_block(text, "build", "args").count(
            "GPIO_EXTRA: ${MONITORING_GPIO_EXTRA-cm4}") == 1
        assert "${MONITORING_GPIO_EXTRA:-" not in text


def _yaml_block(text: str, *keys: str) -> list[str]:
    """The stripped lines under the nested mapping keys ``keys`` (by indentation)."""
    lines = text.splitlines()
    for key in keys:
        start = next(i for i, line in enumerate(lines) if line.strip() == f"{key}:")
        indent = len(lines[start]) - len(lines[start].lstrip())
        block = []
        for line in lines[start + 1:]:
            if line.strip() and not line.lstrip().startswith("#") and (
                    len(line) - len(line.lstrip()) <= indent):
                break
            block.append(line)
        lines = block
    return [line.strip() for line in lines]


class TestRepoUrl:
    """REPO_URL in the environment is the repository cloned (docker/README.md).

    Unset or set but empty, the GitHub HTTPS URL (TestDrivers, TestPtpStack);
    with an archive, refused (TestArchive).
    """

    def test_the_default_url_is_the_github_https_one(self, tmp_path):
        # The forge moved to GitHub (public repository: HTTPS, no credentials).
        assert REPO_URL == "https://github.com/icube-inetlab/monitoring.git"
        # The script's own default, not only this module's constant.
        result, _, _ = call(tmp_path, 'printf "%s\\n" "${REPO_URL}"')
        assert result.returncode == 0, result.stderr
        assert result.stdout == "https://github.com/icube-inetlab/monitoring.git\n"

    @pytest.mark.parametrize("env", [
        {}, {"REPO_URL": ""}, {"REPO_URL": "file://{tmp}/mirror/monitoring.git"}],
        ids=["default-url", "empty-url", "given-url"])
    def test_the_ref_is_checked_out_before_the_drivers_submodules(self, tmp_path, env):
        # REPO_REF is checked out after cloning (docker/README.md); the drivers'
        # submodules are those that ref pins, so they come after it.
        env = {key: value.format(tmp=tmp_path) for key, value in env.items()}
        url = env.get("REPO_URL") or "https://github.com/icube-inetlab/monitoring.git"
        result, commands, src = call(tmp_path, "resolve_drivers; fetch_source",
                                     {**env, "REPO_REF": "v1.2", "DRIVERS": "ppk2,picoscope"})
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"git clone {url} {src}",
            f"git -C {src} checkout v1.2",
            f"git -C {src} submodule update --init --recursive -- ppk2 picoscope_mso",
        ]

    @pytest.mark.parametrize("given", [
        "", "https://github.com/icube-inetlab/monitoring.git",
        "https://forge.example.org/icube-inetlab/monitoring.git", "https://example.org/m.git"],
        ids=["set-but-empty", "github", "other-forge", "other-host"])
    def test_an_archive_never_clones_whatever_the_url(self, tmp_path, given):
        # --archive replaces the clone (ADR 0016): no git call at all, even
        # one whose output a command substitution would swallow.
        archive = _archive(tmp_path)
        result, _, _ = call(tmp_path, f"main --archive {archive}",
                            {"REPO_URL": given, "MONITORING_DOCKER_DIR": str(tmp_path / "deploy")})
        assert [c for c in stub_calls(tmp_path) if c.split()[0] == "git"] == [], result.stderr

    @pytest.mark.parametrize("given", ["https://github.com/icube-inetlab/monitoring.git", ""],
                             ids=["the-default", "set-but-empty"])
    def test_an_explicit_url_is_refused_with_an_archive_even_the_default_one(self, tmp_path, given):
        # Refused when set, whatever its value, empty included (docker/README.md:
        # ARCHIVE is "refused with REPO_URL or REPO_REF"; set counts as given).
        archive = _archive(tmp_path)
        result, commands, _ = call(tmp_path, f"main --archive {archive}", {"REPO_URL": given})
        assert (result.returncode, commands) == (1, [])
        assert "cannot be given with an archive" in result.stderr

    @pytest.mark.parametrize("env", [{}, {"REPO_URL": ""}], ids=["unset", "set-but-empty"])
    def test_without_a_url_the_github_one_is_cloned(self, tmp_path, env):
        deploy_dir = tmp_path / "deploy"
        result, commands, src = call(tmp_path, "main",
                                     {**env, "MONITORING_DOCKER_DIR": str(deploy_dir)})
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"git clone https://github.com/icube-inetlab/monitoring.git {src}",
            f"git -C {src} submodule update --init --recursive -- ppk2",
            *_deploy(tmp_path, src, deploy_dir)[2:]]

    @pytest.mark.parametrize("given", [
        # As the ADR 0013 bench runs did: a local mirror, over the default host.
        "file://{tmp}/mirror/monitoring.git",
        "{tmp}/mirror/monitoring.git",
        # Another host, as given.
        "https://example.org/monitoring.git",
    ], ids=["file-url", "path", "other-host"])
    def test_the_environment_selects_the_repository_cloned(self, tmp_path, given):
        mirror = given.format(tmp=tmp_path)
        deploy_dir = tmp_path / "deploy"
        result, commands, src = call(tmp_path, "main",
                                     {"REPO_URL": mirror, "MONITORING_DOCKER_DIR": str(deploy_dir)})
        assert result.returncode == 0, result.stderr
        assert commands == [f"git clone {mirror} {src}", *_deploy(tmp_path, src, deploy_dir)[1:]]

    def test_the_drivers_submodules_come_from_the_given_clone(self, tmp_path):
        # Their relative .gitmodules URLs resolve against the clone given.
        mirror = f"file://{tmp_path}/mirror/monitoring.git"
        result, commands, src = call(tmp_path, "resolve_drivers; fetch_source",
                                     {"REPO_URL": mirror, "DRIVERS": "ppk2,mcp39f"})
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"git clone {mirror} {src}",
            f"git -C {src} submodule update --init --recursive -- ppk2 mcp39f",
        ]


def _archive(tmp_path, *, docker=True, drivers=("ppk2",)) -> Path:
    """A .tar.gz holding monitoring/ with monitor.py, docker/ and ``drivers``' submodules."""
    import tarfile
    root = tmp_path / "packed" / "monitoring"
    (root / "docker").mkdir(parents=True)
    (root / "monitor.py").write_text("# monitor\n")
    if docker:
        for name in ("Dockerfile", "docker-compose.yml", "docker-compose.deploy.yml"):
            (root / "docker" / name).touch()
    for driver in drivers:
        (root / DRIVERS[driver].package).mkdir()
        (root / DRIVERS[driver].package / "driver.py").write_text("# driver\n")
    archive = tmp_path / "m.tar.gz"
    with tarfile.open(archive, "w:gz") as packed:
        packed.add(root, "monitoring")
    return archive


class TestArchive:
    """--archive (ARCHIVE) builds from an archive instead of a clone (ADR 0016)."""

    def test_the_image_is_built_from_the_unpacked_archive(self, tmp_path):
        archive = _archive(tmp_path)
        deploy_dir = tmp_path / "deploy"
        result, commands, src = call(tmp_path, f"main --archive {archive}",
                                     {"MONITORING_DOCKER_DIR": str(deploy_dir)})
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir,
                                   build_from=src / "tree" / "monitoring")

    @pytest.mark.parametrize(("env", "message"), [
        ({"REPO_REF": "main"}, "cannot be given with an archive"),
        ({"REPO_URL": "https://example.org/m.git"}, "cannot be given with an archive"),
        ({"DRIVERS": "picoscope"}, "lacks the picoscope_mso driver"),
    ], ids=["repo-ref", "repo-url", "missing-driver"])
    def test_a_conflicting_or_incomplete_archive_is_refused(self, tmp_path, env, message):
        archive = _archive(tmp_path)
        result, commands, _ = call(tmp_path, f"main --archive {archive}", env)
        assert (result.returncode, commands) == (1, [])
        assert message in result.stderr

    def test_an_archive_without_the_docker_support_is_refused(self, tmp_path):
        archive = _archive(tmp_path, docker=False)
        result, commands, _ = call(tmp_path, f"ARCHIVE={archive}; resolve_drivers; fetch_source")
        assert (result.returncode, commands) == (1, [])
        assert "does not contain the Docker support" in result.stderr

    @pytest.mark.parametrize(("command", "archive", "use"), [
        ("git", "", "git clone "), ("unzip", "m.zip", "unzip -q ")], ids=["git", "unzip"])
    def test_a_missing_command_is_installed_before_its_use(self, tmp_path, command, archive, use):
        def fetch(case: str, missing: str, update: int = 0):
            """fetch_source, the commands ``missing`` absent and any other there,
            ``apt-get update`` exiting ``update``."""
            (tmp_path / case).mkdir()
            result, commands, _ = call(tmp_path / case, "\n".join([
                f'command() {{ case " {missing} " in *" $2 "*) return 1 ;; esac; }}',
                f'apt-get() {{ echo "+ apt-get $*"; [ "$1" != update ] || return {update}; }}',
                f'{command}() {{ echo "+ {command} $*"; }}',
                "resolve_drivers; fetch_source"]), {"ARCHIVE": archive and f"{tmp_path}/{archive}"})
            return result, commands
        if archive:
            (tmp_path / archive).touch()
        _, commands = fetch("there", "")
        assert commands[0].startswith(use) and "apt-get" not in " ".join(commands), commands
        _, commands = fetch("missing", command)
        assert commands[:2] == ["apt-get update", f"apt-get install -y {command}"]
        assert commands[2].startswith(use) and "apt-get" not in " ".join(commands[2:]), commands
        # Its list not refreshed (no network): apt's failure ends the install.
        result, commands = fetch("no-network", command, update=100)
        assert (result.returncode, commands) == (100, ["apt-get update"])
        result, commands = fetch("no-apt", f"{command} apt-get")
        assert (result.returncode, commands) == (1, [])
        assert _errors(result.stderr) == [
            f"[ERROR] Unable to install {command}: apt-get is not available."]


ARCHIVE_HOW = {"option": lambda url: ["--archive", url],
               "option-equals": lambda url: [f"--archive={url}"],
               "variable": lambda url: []}


@dataclass
class DownloadRun:
    """install-docker.sh's main with an archive URL: what it did."""

    result: subprocess.CompletedProcess
    commands: list[str]          # the stubs' ``+ <command>`` lines
    curl: list[list[str]]        # each curl call's argv
    calls: list[str]             # every stubbed call (stub_calls), curl's included, in order
    src: Path                    # the temporary directory mktemp handed out
    deploy_dir: Path
    before: dict[str, bytes] | None  # the deployment directory before (None: none)

    def after_curl(self) -> list[str]:
        """The stubbed calls after the (first) download."""
        index = next(i for i, line in enumerate(self.calls) if line.startswith("curl "))
        return self.calls[index + 1:]


class TestArchiveDownload:
    """An http(s) ARCHIVE is downloaded bounded and checked (commit C1), as install.sh's
    (test_install_sh.py's TestArchiveDownload): the same curl policy, reasons and line
    (through err), the body into the installer's temporary directory. On a failure,
    exit 1 and nothing after it: no build, no deployment directory or .env written or
    changed, no docker/git/apt/systemctl call after the download.
    """

    def _run(self, tmp_path: Path, url: str, *, how: str = "option", earlier: bool = False,
             **curl) -> DownloadRun:
        log = tmp_path / "curl.log"
        write_curl_stub(tmp_path / "curl-bin", log, calls_log=tmp_path / CALLS_LOG, **curl)
        deploy_dir = tmp_path / "deploy"
        before = _env_deployment(deploy_dir, ["OTHER_SETTING=1"]) if earlier else None
        result, commands, src = call(
            tmp_path, f"{CURL_RAN_TO_STDOUT}; "
                      f"PATH={shlex.quote(str(tmp_path / 'curl-bin'))}:$PATH; "
                      f"main {shlex.join(ARCHIVE_HOW[how](url))}",
            {"MONITORING_DOCKER_DIR": str(deploy_dir),
             **({"ARCHIVE": url} if how == "variable" else {})})
        return DownloadRun(result, commands, curl_calls(log), stub_calls(tmp_path), src,
                           deploy_dir, before)

    def _policy(self, run: DownloadRun, url: str) -> None:
        """One curl call with the bounded policy, its body into mktemp's directory,
        announced on stdout (through log) before it ran."""
        assert len(run.curl) == 1, run.curl
        assert_announced_before_curl(run.result.stdout, url)
        output = assert_bounded_download(run.curl[0], url)
        assert output.is_relative_to(run.src), (output, run.src)

    @staticmethod
    def _deployed(tmp_path, run: DownloadRun) -> None:
        assert run.result.returncode == 0, run.result.stdout + run.result.stderr
        assert run.commands == _deploy(tmp_path, run.src, run.deploy_dir,
                                       build_from=run.src / "tree" / "monitoring")
        assert (run.deploy_dir / ".env").is_file()

    @staticmethod
    def _failed(run: DownloadRun, error: str) -> None:
        """Exit 1, ``error`` the installer's only stderr line (curl's own aside), one
        download, nothing after it, the deployment directory as it was (or none)."""
        assert run.result.returncode == 1, run.result.stdout + run.result.stderr
        assert installer_lines(run.result.stderr) == [error], run.result.stderr
        assert len(run.curl) == 1, run.curl
        assert run.after_curl() == [], run.calls
        assert run.commands == [], run.commands
        # Before it only the checks' queries (``docker compose version``, ...).
        assert not [line for line in run.calls
                    if line.split()[0] in ("git", "apt-get", "apt")
                    or line.startswith(("docker compose -", "docker build", "docker stop",
                                        "docker run", "systemctl stop", "systemctl disable"))
                    ], run.calls
        if run.before is None:
            assert not run.deploy_dir.exists()
        else:
            assert _tree(run.deploy_dir) == run.before

    @pytest.mark.parametrize("how", list(ARCHIVE_HOW))
    @pytest.mark.parametrize("status", SUCCESSES)
    def test_a_final_2xx_with_curl_exit_0_deploys(self, tmp_path, status, how):
        run = self._run(tmp_path, SCRIPTED_URL, how=how, http=status, body=_archive(tmp_path))
        self._policy(run, SCRIPTED_URL)
        self._deployed(tmp_path, run)

    def test_the_url_is_given_whole_and_last(self, tmp_path):
        url = "https://127.0.0.1:9/m.tar.gz?token=a&x=1"
        run = self._run(tmp_path, url, http="200", body=_archive(tmp_path))
        self._policy(run, url)
        self._deployed(tmp_path, run)

    def test_a_local_path_never_calls_curl(self, tmp_path):
        run = self._run(tmp_path, str(_archive(tmp_path)), rc=22, http="503")
        assert run.curl == []
        assert not [line for line in run.calls if line.startswith("curl ")], run.calls
        assert "Downloading" not in run.result.stdout, run.result.stdout
        self._deployed(tmp_path, run)

    @pytest.mark.parametrize("earlier", [False, True], ids=["no-deployment", "a-deployment"])
    @pytest.mark.parametrize(("rc", "status", "body", "reason", "shown"),
                             [case[1:] for case in FAILURES], ids=FAILURE_IDS)
    def test_a_failed_download_stops_before_any_change(self, tmp_path, rc, status, body, reason,
                                                       shown, earlier):
        run = self._run(tmp_path, SCRIPTED_URL, rc=rc, http=status, earlier=earlier,
                        body=_archive(tmp_path) if body else None)
        self._policy(run, SCRIPTED_URL)
        self._failed(run, expected_error(reason, SCRIPTED_URL, shown, rc))

    @pytest.mark.parametrize("how", list(ARCHIVE_HOW))
    @pytest.mark.parametrize(("rc", "status", "reason"), [
        (22, "200", FAILURE), (0, "503", TRANSIENT), (0, "404", NOT_2XX)],
        ids=["exit-22-2xx", "exit-0-503", "exit-0-404"])
    def test_however_the_url_is_given(self, tmp_path, how, rc, status, reason):
        run = self._run(tmp_path, SCRIPTED_URL, how=how, rc=rc, http=status,
                        body=_archive(tmp_path))
        self._policy(run, SCRIPTED_URL)
        self._failed(run, expected_error(reason, SCRIPTED_URL, status, rc))

    def test_real_curl_follows_redirects_to_a_final_2xx(self, tmp_path):
        body = _archive(tmp_path).read_bytes()
        with serve([(301, {"Location": "/moved/m.tar.gz"}, b"moved"),
                    (302, {"Location": "/final/m.tar.gz"}, b"found"),
                    (200, {}, body)]) as (base, requests):
            run = self._run(tmp_path, f"{base}/m.tar.gz", real=True)
        assert requests == ["/m.tar.gz", "/moved/m.tar.gz", "/final/m.tar.gz"]
        self._policy(run, f"{base}/m.tar.gz")
        self._deployed(tmp_path, run)

    @pytest.mark.parametrize(("responses", "requested", "rc", "shown", "reason"), [
        ([(304, {}, b"")], 1, 0, "304", NOT_2XX),
        ([(302, {}, b"no location")], 1, 0, "302", NOT_2XX),
        ([(301, {"Location": "/gone/m.tar.gz"}, b""), (404, {}, b"not here")], 2, 22, "404",
         FAILURE),
        ([(403, {}, b"forbidden")], 1, 22, "403", FAILURE),
    ], ids=["304", "302-without-location", "redirect-to-404", "403"])
    def test_real_curl_final_status_decides(self, tmp_path, responses, requested, rc, shown,
                                            reason):
        with serve(responses) as (base, requests):
            run = self._run(tmp_path, f"{base}/m.tar.gz", real=True, earlier=True)
        assert len(requests) == requested, requests
        self._policy(run, f"{base}/m.tar.gz")
        self._failed(run, expected_error(reason, f"{base}/m.tar.gz", shown, rc))

    def test_real_curl_exhausting_its_retries_is_transient(self, tmp_path):
        with serve([(503, {"Retry-After": "0"}, b"busy")]) as (base, requests):
            run = self._run(tmp_path, f"{base}/m.tar.gz", real=True)
        assert requests == ["/m.tar.gz"] * 4
        url = f"{base}/m.tar.gz"
        # The exit curl gives when it gives up: 22, or 0 on curl 8.14.
        line = installer_lines(run.result.stderr)
        assert line in ([expected_error(TRANSIENT, url, "503", 22)],
                        [expected_error(TRANSIENT, url, "503", 0)]), run.result.stderr
        self._policy(run, url)
        self._failed(run, line[0])

    def test_real_curl_without_a_peer_has_no_http_response(self, tmp_path):
        with closed_port() as port:
            url = f"http://127.0.0.1:{port}/m.tar.gz"
            run = self._run(tmp_path, url, real=True)
        self._policy(run, url)
        self._failed(run, expected_error(FAILURE, url, NO_RESPONSE, 7))

    def test_real_curl_never_follows_a_redirect_out_of_http(self, tmp_path):
        # --proto-redir =http,https: a redirect to another scheme (FTP, whose
        # 226 would read as a 2xx; file://, here the archive itself) is
        # refused by curl (exit 1, the 302 its last response), never fetched.
        archive = _archive(tmp_path)
        with serve([(302, {"Location": archive.as_uri()}, b"elsewhere")]) as (base, requests):
            run = self._run(tmp_path, f"{base}/m.tar.gz", real=True, earlier=True)
        assert requests == ["/m.tar.gz"]
        self._policy(run, f"{base}/m.tar.gz")
        self._failed(run, expected_error(FAILURE, f"{base}/m.tar.gz", "302", 1))


# ------------------------------------------------------ the Adecwatts MV2 ----

# The two overrides (ADR 0021 s7, docker/README.md "An Adecwatts MV2 host").
MV2_ALONE = "docker-compose.adecwatts.yml"
MV2_BESIDE = "docker-compose.adecwatts-privileged.yml"
ENV_COMMENT = "# Written by install-docker.sh; docker compose reads it from this directory."


@dataclass
class Mv2:
    """The host's Adecwatts TOML and the MV2's port, as a test host has them."""

    toml: Path
    content: bytes
    port: Path

    def env(self, drivers: str) -> dict[str, str]:
        return {"DRIVERS": drivers, "ADECWATTS_CONFIG": str(self.toml),
                "ADECWATTS_PORT": str(self.port)}


@pytest.fixture
def mv2(tmp_path) -> Mv2:
    """A readable TOML, and a /dev/serial/by-id-like link to /dev/null, a character device."""
    assert stat.S_ISCHR(os.stat("/dev/null").st_mode)
    toml = tmp_path / "host" / "bench.toml"
    toml.parent.mkdir()
    content = b'# the bench\'s MV2\n[device]\nport = "/dev/serial/by-id/usb-mv2"\n'
    toml.write_bytes(content)
    port = tmp_path / "serial" / "by-id" / "usb-Silicon_Labs_CP2102_USB_to_UART_Bridge-if00-port0"
    port.parent.mkdir(parents=True)
    port.symlink_to("/dev/null")
    return Mv2(toml, content, port)


def _probe_docker(tmp_path, deploy_dir) -> str:
    """Statements putting first on PATH a docker stub that behaves as call()'s (its
    container table included), and also copies the deployment directory as the
    first ``up`` finds it into ``at-up``, and logs
    ``<args>|<ADECWATTS_PORT>|<MCP39F_PORT>`` per run (``docker-env.log``)."""
    probe = tmp_path / "probe-bin"
    probe.mkdir()
    write_docker_stub(probe, probe, calls=tmp_path / CALLS_LOG, containers=tmp_path / CONTAINERS,
                      other="print", env_log=tmp_path / "docker-env.log",
                      snapshot=[deploy_dir, tmp_path / "at-up"])
    return f"PATH={shlex.quote(str(probe))}:$PATH; "


def _tree(directory: Path) -> dict[str, bytes]:
    """``directory``'s entries and their contents; a symbolic link shows as one."""
    return {entry.name: b"<symlink>" if entry.is_symlink() else entry.read_bytes()
            for entry in sorted(directory.iterdir())}


def _changes(tmp_path) -> list[str]:
    """The stubbed calls but systemctl's read-only queries: any docker, git, curl or
    apt call, a unit change, a temporary directory."""
    return [command for command in stub_calls(tmp_path)
            if command.split()[:2] not in (["systemctl", "is-active"], ["systemctl", "is-enabled"])]


def _down_hints(stdout: str) -> list[list[str]]:
    """The words of each printed line that ends with ``down`` (the hint)."""
    return [line.split() for line in stdout.splitlines() if line.rstrip().endswith(" down")]


def _ports_seen(tmp_path, variable: str = "ADECWATTS_PORT") -> dict[str, str]:
    """The ``variable`` (ADECWATTS_PORT or MCP39F_PORT) each deployment compose run
    (``-p ...``) saw, by its last word; ``unset`` when not in its environment."""
    log = tmp_path / "docker-env.log"
    seen = {}
    for line in log.read_text().splitlines() if log.exists() else []:
        args, adecwatts, mcp39f = line.rsplit("|", 2)
        if args.startswith("compose -p "):
            words = args.split()
            seen["up" if "up" in words else words[-1]] = {
                "ADECWATTS_PORT": adecwatts, "MCP39F_PORT": mcp39f}[variable]
    return seen


class TestAdecwatts:
    """DRIVERS with adecwatts: its TOML and port, and its compose override (ADR 0021 s7).

    docker/README.md, "An Adecwatts MV2 host", and the script's header:
    ADECWATTS_CONFIG and ADECWATTS_PORT are required with adecwatts and refused
    without it, both before any change. The MV2 alone deploys
    docker-compose.adecwatts.yml (unprivileged: the PPS/PTP stack none by
    default, host accepted, container refused); beside another driver
    docker-compose.adecwatts-privileged.yml, the stack chosen as before. The
    override and the TOML (as adecwatts.toml) are copied beside the manifest
    before ``up -d``, named in the .env (COMPOSE_FILE, ADECWATTS_PORT) and in
    every compose command.
    """

    def _main(self, tmp_path, *args, env=None, **kwargs):
        deploy_dir = tmp_path / "deploy"
        result, commands, src = call(
            tmp_path, _probe_docker(tmp_path, deploy_dir) + f"main {shlex.join(args)}",
            {"MONITORING_DOCKER_DIR": str(deploy_dir), **(env or {})}, **kwargs)
        return result, commands, src, deploy_dir

    def _refused_before_any_change(self, tmp_path, result, commands, deploy_dir):
        assert (result.returncode, commands) == (1, []), result.stderr
        assert _changes(tmp_path) == []
        assert not deploy_dir.exists()
        assert not (tmp_path / "at-up").exists()

    def _assert_deployed(self, tmp_path, result, commands, deploy_dir, mv2, override, stack,
                         drivers, ptp=False):
        # ``ptp``: the PTP container's file too, after the override (ADR 0022 s4).
        assert result.returncode == 0, result.stderr
        names = ["docker-compose.yml", override, *([PTP_FILE] if ptp else [])]
        files = [word for name in names for word in ("-f", f"{deploy_dir}/{name}")]
        compose = f"docker compose -p monitoring {' '.join(files)}"
        assert [command for command in commands if command.startswith("docker compose -p")] == [
            f"{compose} {UP} [DRIVERS={drivers}]",
            f"{compose} ps [DRIVERS={drivers}]"]
        assert commands[-2:] == [f"{compose} {UP} [DRIVERS={drivers}]",
                                 f"{compose} ps [DRIVERS={drivers}]"]
        env_lines = (deploy_dir / ".env").read_text().splitlines()
        assert env_lines[0] == ENV_COMMENT
        assert sorted(env_lines[1:]) == sorted([
            "COMPOSE_PROJECT_NAME=monitoring", "MONITORING_IMAGE_NAME=monitoring-service",
            "MONITORING_CONTAINER=monitoring-service", f"MONITORING_PTP_STACK={stack}",
            f"COMPOSE_FILE={':'.join(names)}", f"ADECWATTS_PORT={mv2.port}"])
        tree = _tree(deploy_dir)
        # The manifest as docker-compose.yml, the override under its own name,
        # the TOML's content (a copy, not a link) as adecwatts.toml.
        assert tree == {
            ".env": (deploy_dir / ".env").read_bytes(),
            "adecwatts.toml": mv2.content,
            "docker-compose.yml": stand_in("docker-compose.deploy.yml").encode(),
            override: stand_in(override).encode(),
            **({PTP_FILE: stand_in(PTP_FILE).encode()} if ptp else {})}
        # All of it in place when `up -d` ran.
        assert _tree(tmp_path / "at-up") == tree
        # Exported: compose interpolates it into the override.
        assert _ports_seen(tmp_path) == {"up": str(mv2.port), "ps": str(mv2.port)}
        assert _down_hints(result.stdout) == [
            ["[INFO]", "docker", "compose", "-p", "monitoring", *files, "down"]]

    # ---- without adecwatts

    @pytest.mark.parametrize("given", ["config", "port", "both"])
    @pytest.mark.parametrize("drivers", [None, "ppk2", "picoscope", "ppk2,picoscope"],
                             ids=["default", "ppk2", "picoscope", "ppk2-picoscope"])
    def test_its_settings_without_the_driver_are_refused_before_any_change(self, tmp_path, mv2,
                                                                           drivers, given):
        # Valid settings: refused for the driver they lack, not for themselves.
        env = {} if drivers is None else {"DRIVERS": drivers}
        if given in ("config", "both"):
            env["ADECWATTS_CONFIG"] = str(mv2.toml)
        if given in ("port", "both"):
            env["ADECWATTS_PORT"] = str(mv2.port)
        result, commands, _, deploy_dir = self._main(tmp_path, env=env)
        self._refused_before_any_change(tmp_path, result, commands, deploy_dir)
        assert "apply with the adecwatts driver only" in result.stderr

    @pytest.mark.parametrize(("drivers", "submodules"), [
        (None, "ppk2"), ("ppk2,picoscope", "ppk2 picoscope_mso"),
    ], ids=["default", "ppk2-picoscope"])
    def test_without_it_the_deployment_is_the_earlier_one(self, tmp_path, drivers, submodules):
        result, commands, src, deploy_dir = self._main(
            tmp_path, env={} if drivers is None else {"DRIVERS": drivers})
        assert result.returncode == 0, result.stderr
        built = drivers or "ppk2"
        compose = f"docker compose -p monitoring -f {deploy_dir}/docker-compose.yml"
        assert commands == [
            f"git clone {REPO_URL} {src}",
            f"git -C {src} submodule update --init --recursive -- {submodules}",
            f"docker compose -f {src}/docker/docker-compose.yml build [DRIVERS={built}]",
            f"{compose} {UP} [DRIVERS={built}]",
            f"{compose} ps [DRIVERS={built}]"]
        assert (deploy_dir / ".env").read_text() == "\n".join([
            ENV_COMMENT, "COMPOSE_PROJECT_NAME=monitoring",
            "MONITORING_IMAGE_NAME=monitoring-service", "MONITORING_CONTAINER=monitoring-service",
            "MONITORING_PTP_STACK=container", ""])
        tree = _tree(deploy_dir)
        assert tree == {".env": (deploy_dir / ".env").read_bytes(),
                        "docker-compose.yml": stand_in("docker-compose.deploy.yml").encode()}
        assert _tree(tmp_path / "at-up") == tree
        assert _down_hints(result.stdout) == [
            ["[INFO]", "docker", "compose", "-p", "monitoring", "-f",
             f"{deploy_dir}/docker-compose.yml", "down"]]

    @pytest.mark.parametrize("empty", [("ADECWATTS_CONFIG",), ("ADECWATTS_PORT",),
                                       ("ADECWATTS_CONFIG", "ADECWATTS_PORT")],
                             ids=["config", "port", "both"])
    @pytest.mark.parametrize("drivers", [None, "ppk2"], ids=["default", "ppk2"])
    def test_without_it_a_setting_set_but_empty_counts_as_unset(self, tmp_path, drivers, empty):
        # Set but empty is unset (as setup.sh, which never passes an empty one):
        # not refused, and the earlier deployment, no Adecwatts line in its .env.
        env = {name: "" for name in empty}
        if drivers is not None:
            env["DRIVERS"] = drivers
        result, commands, src, deploy_dir = self._main(tmp_path, env=env)
        assert result.returncode == 0, result.stderr
        assert "adecwatts" not in result.stderr.lower()
        assert commands == _deploy(tmp_path, src, deploy_dir)
        assert (deploy_dir / ".env").read_text() == "\n".join([
            ENV_COMMENT, "COMPOSE_PROJECT_NAME=monitoring",
            "MONITORING_IMAGE_NAME=monitoring-service", "MONITORING_CONTAINER=monitoring-service",
            "MONITORING_PTP_STACK=container", ""])
        assert _tree(deploy_dir) == {
            ".env": (deploy_dir / ".env").read_bytes(),
            "docker-compose.yml": stand_in("docker-compose.deploy.yml").encode()}

    def test_the_call_log_sees_calls_whose_output_is_swallowed(self, tmp_path):
        # The positive control of the "before any change" checks: a deployment
        # shows docker's --version and compose's version calls, which the
        # command list misses (command substitution, /dev/null).
        result, commands, _, _ = self._main(tmp_path)
        assert result.returncode == 0, result.stderr
        changes = _changes(tmp_path)
        assert "docker --version" in changes and "docker compose version" in changes
        assert "docker --version" not in commands and "docker compose version" not in commands

    # ---- with adecwatts: its settings

    @pytest.mark.parametrize("config", [
        "unset", "empty", "directory", "directory-with-a-space", "missing",
        pytest.param("unreadable", marks=pytest.mark.skipif(
            os.geteuid() == 0, reason="root reads a file whatever its mode")),
    ])
    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts"])
    def test_a_config_that_is_not_a_readable_file_is_refused_before_any_change(
            self, tmp_path, mv2, drivers, config):
        env = mv2.env(drivers)
        if config == "unset":
            del env["ADECWATTS_CONFIG"]
        elif config == "empty":
            env["ADECWATTS_CONFIG"] = ""
        elif config == "directory":
            env["ADECWATTS_CONFIG"] = str(mv2.toml.parent)
        elif config == "directory-with-a-space":
            # One word, as setup.sh passes it: a test word-split would pass it.
            (tmp_path / "my benches").mkdir()
            env["ADECWATTS_CONFIG"] = str(tmp_path / "my benches")
        elif config == "missing":
            env["ADECWATTS_CONFIG"] = str(mv2.toml.parent / "missing.toml")
        else:
            mv2.toml.chmod(0)
        result, commands, _, deploy_dir = self._main(tmp_path, env=env)
        self._refused_before_any_change(tmp_path, result, commands, deploy_dir)
        assert "ADECWATTS_CONFIG" in result.stderr
        # The port is fine: the refusal names the setting at fault only.
        assert "ADECWATTS_PORT" not in result.stderr

    @pytest.mark.parametrize("port", [
        "unset", "empty", "missing", "regular-file", "directory", "link-to-a-file",
        "dangling-link"])
    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts"])
    def test_a_port_that_is_not_a_character_device_is_refused_before_any_change(
            self, tmp_path, mv2, drivers, port):
        env = mv2.env(drivers)
        regular = tmp_path / "ttyUSB-file"
        regular.write_text("not a device\n")
        by_id = mv2.port.parent
        values = {"empty": "", "missing": str(by_id / "usb-unplugged-if00-port0"),
                  "regular-file": str(regular), "directory": str(by_id)}
        if port == "link-to-a-file":
            (by_id / "usb-file-link").symlink_to(regular)
            values[port] = str(by_id / "usb-file-link")
        elif port == "dangling-link":
            (by_id / "usb-gone").symlink_to(tmp_path / "ttyUSB-gone")
            values[port] = str(by_id / "usb-gone")
        if port == "unset":
            del env["ADECWATTS_PORT"]
        else:
            env["ADECWATTS_PORT"] = values[port]
        result, commands, _, deploy_dir = self._main(tmp_path, env=env)
        self._refused_before_any_change(tmp_path, result, commands, deploy_dir)
        assert "ADECWATTS_PORT" in result.stderr
        assert "ADECWATTS_CONFIG" not in result.stderr

    def test_neither_given_is_refused_before_any_change(self, tmp_path):
        result, commands, _, deploy_dir = self._main(tmp_path, env={"DRIVERS": "adecwatts"})
        self._refused_before_any_change(tmp_path, result, commands, deploy_dir)
        assert "ADECWATTS_" in result.stderr

    @pytest.mark.parametrize("device", ["character-device", "link-to-it"])
    def test_the_port_is_a_character_device_or_a_link_to_one(self, tmp_path, mv2, device):
        # Kept as given in the .env, a /dev/serial/by-id link included, not
        # resolved: the container maps it at the same path, as the TOML names it.
        if device == "character-device":
            mv2.port = Path("/dev/null")
        result, _, _, deploy_dir = self._main(tmp_path, env=mv2.env("adecwatts"))
        assert result.returncode == 0, result.stderr
        assert _env_file(deploy_dir)["ADECWATTS_PORT"] == str(mv2.port)

    # ---- the MV2 alone

    @pytest.mark.parametrize("drivers", ["adecwatts", "adecwatts,adecwatts"])
    def test_the_mv2_alone_deploys_the_unprivileged_override(self, tmp_path, mv2, drivers):
        result, commands, src, deploy_dir = self._main(tmp_path, env=mv2.env(drivers))
        self._assert_deployed(tmp_path, result, commands, deploy_dir, mv2, MV2_ALONE, "none",
                              drivers)
        if drivers == "adecwatts":
            assert commands[:3] == [
                f"git clone {REPO_URL} {src}",
                f"git -C {src} submodule update --init --recursive -- adecwatts",
                f"docker compose -f {src}/docker/docker-compose.yml build [DRIVERS=adecwatts]"]
            assert len(commands) == 5

    @pytest.mark.parametrize(("args", "env", "stack"), [
        ([], {}, "none"), ([], {"PTP_STACK": ""}, "none"), (["--ptp", "none"], {}, "none"),
        ([], {"PTP_STACK": "none"}, "none"), (["--ptp", "host"], {}, "host"),
        (["--ptp=host"], {}, "host"), ([], {"PTP_STACK": "host"}, "host"),
    ], ids=["unset", "empty", "option-none", "env-none", "option-host", "option-equals-host",
            "env-host"])
    def test_the_mv2_alone_runs_no_stack_by_default_or_the_hosts(self, tmp_path, mv2, args, env,
                                                                  stack):
        # The host's three units active and enabled, no terminal: none and host
        # deploy beside them, neither refused nor retired.
        result, commands, _, deploy_dir = self._main(
            tmp_path, *args, env={**mv2.env("adecwatts"), **env},
            active=HOST_UNITS, enabled=HOST_UNITS)
        assert result.returncode == 0, result.stderr
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == stack
        assert not [command for command in commands if command.startswith("systemctl")]

    @pytest.mark.parametrize("args", [["--ptp", "host"], ["--ptp=host"]])
    @pytest.mark.parametrize("active", [[], HOST_UNITS[:2]], ids=["none-active", "two-active"])
    def test_the_mv2_alone_keeps_the_host_stack_s_check(self, tmp_path, mv2, active, args):
        # host is accepted as it always was: on the host's three units active
        # only (ADR 0016), refused before any change otherwise.
        result, commands, _, deploy_dir = self._main(tmp_path, *args, env=mv2.env("adecwatts"),
                                                     active=active)
        self._refused_before_any_change(tmp_path, result, commands, deploy_dir)
        assert "not active: " in result.stderr
        assert "install.sh --ptp host" in result.stderr

    def test_a_toml_path_with_a_space_is_copied(self, tmp_path, mv2):
        # setup.sh passes such a path as one word (test_setup_sh.MV2_SETTINGS).
        spaced = tmp_path / "my bench" / "mv2 bench.toml"
        spaced.parent.mkdir()
        shutil.copy(mv2.toml, spaced)
        mv2.toml = spaced
        result, commands, _, deploy_dir = self._main(tmp_path, env=mv2.env("adecwatts"))
        self._assert_deployed(tmp_path, result, commands, deploy_dir, mv2, MV2_ALONE, "none",
                              "adecwatts")

    def test_the_mv2_alone_asks_no_stack_on_a_terminal(self, tmp_path, mv2):
        # An answer waits on the terminal: asked, it would give host.
        leader, follower = os.openpty()
        try:
            os.write(leader, b"host\n")
            result, _, _, deploy_dir = self._main(tmp_path, env=mv2.env("adecwatts"),
                                                  active=HOST_UNITS, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        assert result.returncode == 0, result.stderr
        assert "[container/host/none]" not in result.stderr
        assert _asked_stacks(result.stderr) is None, result.stderr
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "none"

    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp", "container"], {}), (["--ptp=container"], {}), ([], {"PTP_STACK": "container"}),
    ], ids=["option", "option-equals", "environment"])
    @pytest.mark.parametrize("drivers", ["adecwatts", "adecwatts,adecwatts"])
    def test_the_mv2_alone_refuses_the_container_stack_before_any_change(self, tmp_path, mv2,
                                                                         drivers, args, env):
        result, commands, _, deploy_dir = self._main(tmp_path, *args,
                                                     env={**mv2.env(drivers), **env})
        self._refused_before_any_change(tmp_path, result, commands, deploy_dir)
        assert "[ERROR]" in result.stderr

    # ---- beside another driver

    @pytest.mark.parametrize(("drivers", "submodules"), [
        ("ppk2,adecwatts", "ppk2 adecwatts"), ("adecwatts,picoscope", "adecwatts picoscope_mso"),
        ("ppk2,picoscope,adecwatts", "ppk2 picoscope_mso adecwatts"),
    ], ids=["ppk2", "picoscope-after", "all-three"])
    def test_beside_another_driver_the_privileged_override_and_the_container_stack(
            self, tmp_path, mv2, drivers, submodules):
        result, commands, src, deploy_dir = self._main(tmp_path, env=mv2.env(drivers))
        self._assert_deployed(tmp_path, result, commands, deploy_dir, mv2, MV2_BESIDE,
                              "container", drivers)
        assert commands[:3] == [
            f"git clone {REPO_URL} {src}",
            f"git -C {src} submodule update --init --recursive -- {submodules}",
            f"docker compose -f {src}/docker/docker-compose.yml build [DRIVERS={drivers}]"]
        assert len(commands) == 5

    @pytest.mark.parametrize(("args", "env", "stack"), [
        (["--ptp", "container"], {}, "container"), ([], {"PTP_STACK": "container"}, "container"),
        (["--ptp", "none"], {}, "none"),
    ], ids=["option-container", "env-container", "option-none"])
    def test_beside_another_driver_the_stack_is_chosen_as_before(self, tmp_path, mv2, args, env,
                                                                 stack):
        result, _, _, deploy_dir = self._main(tmp_path, *args,
                                              env={**mv2.env("ppk2,adecwatts"), **env})
        assert result.returncode == 0, result.stderr
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == stack
        assert _env_file(deploy_dir)["COMPOSE_FILE"] == f"docker-compose.yml:{MV2_BESIDE}"

    def test_beside_another_driver_a_terminal_is_asked(self, tmp_path, mv2):
        leader, follower = os.openpty()
        try:
            os.write(leader, b"host\n")
            result, _, _, deploy_dir = self._main(tmp_path, env=mv2.env("ppk2,adecwatts"),
                                                  active=HOST_UNITS, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        assert result.returncode == 0, result.stderr
        # The question lists the four places, ptp-container among them (ADR
        # 0022 s4; before, "[container/host/none]").
        assert set(_asked_stacks(result.stderr)) == STACKS, result.stderr
        assert len(_asked_stacks(result.stderr)) == 4
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "host"

    def test_beside_another_driver_the_container_stack_beside_host_units_is_refused(
            self, tmp_path, mv2):
        # As before: no terminal, the host's units in use, no STOP_HOST_PTP.
        result, commands, _, deploy_dir = self._main(tmp_path, env=mv2.env("ppk2,adecwatts"),
                                                     enabled=["pps-enable.service"])
        self._refused_before_any_change(tmp_path, result, commands, deploy_dir)
        assert "STOP_HOST_PTP=1" in result.stderr


# ------------------------------------------------- the PTP container ----

class TestDockerStub:
    """docker_stub_support's docker answers as the real CLI does (Docker 29.7).

    The control of the stop-before-up checks: a name filter is a search, so
    only an anchored one tells the monitoring container from the PTP one.
    """

    def _docker(self, tmp_path, *args, containers=()):
        result, _, _ = call(tmp_path, f"docker {shlex.join(args)}", containers=containers)
        return result

    TABLE = [("monitoring-service", "running"), ("monitoring-service-ptp", "running"),
             ("old", "exited")]

    @pytest.mark.parametrize(("args", "out"), [
        (["ps", "--format", "{{.Names}}"], ["monitoring-service", "monitoring-service-ptp"]),
        (["ps", "-a", "--format", "{{.Names}} {{.State}}"],
         ["monitoring-service running", "monitoring-service-ptp running", "old exited"]),
        (["ps", "--filter", "name=monitoring-service", "--format", "{{.Names}}"],
         ["monitoring-service", "monitoring-service-ptp"]),
        (["ps", "--filter", "name=^monitoring-service$", "--format", "{{.Names}}"],
         ["monitoring-service"]),
        (["ps", "--filter", "name=^/monitoring-service$", "--format", "{{.Names}}"],
         ["monitoring-service"]),
        (["ps", "--filter", "status=exited", "--format", "{{.Names}}"], ["old"]),
        (["container", "ls", "-a", "--filter", "name=old", "--filter", "status=running",
          "--format", "{{.Names}}"], []),
        (["inspect", "-f", "{{.State.Running}}", "monitoring-service"], ["true"]),
        (["container", "inspect", "--format", "{{.State.Status}}", "old"], ["exited"]),
    ], ids=["running", "all", "name-searched", "name-anchored", "name-with-slash",
            "status-lists-stopped", "filters-anded", "inspect-running", "inspect-status"])
    def test_queries(self, tmp_path, args, out):
        result = self._docker(tmp_path, *args, containers=self.TABLE)
        assert (result.returncode, result.stdout.splitlines()) == (0, out), result.stderr
        assert stub_calls(tmp_path) == [f"docker {' '.join(args)}"]

    def test_a_missing_container_and_an_unknown_flag_fail(self, tmp_path):
        missing = self._docker(tmp_path, "inspect", "-f", "{{.State.Running}}", "gone")
        assert (missing.returncode, missing.stdout) == (1, "\n")
        assert "no such object: gone" in missing.stderr
        second = tmp_path / "second"
        second.mkdir()
        assert self._docker(second, "ps", "--bogus").returncode == 125

    def test_a_change_is_traced_and_stop_leaves_the_container_exited(self, tmp_path):
        result, commands, _ = call(tmp_path, "docker stop monitoring-service; "
                                             "docker ps -a --format '{{.Names}} {{.State}}'",
                                   {"DRIVERS": "ppk2"}, containers=self.TABLE[:1])
        assert result.returncode == 0, result.stderr
        assert commands == ["docker stop monitoring-service [DRIVERS=ppk2]"]
        assert "monitoring-service exited" in result.stdout.splitlines()

    @pytest.mark.parametrize("option", [["-t", "35"], ["--timeout", "35"], ["-s", "35"],
                                        ["--time", "35"], ["--signal", "35"],
                                        ["-t", "35", "-s", "35"]],
                             ids=["t", "timeout", "signal", "time", "signal-long", "both"])
    def test_a_stop_option_s_value_names_no_container(self, tmp_path, option):
        # `docker stop -t 35 NAME`: 35 is the timeout, not a container (one
        # named 35 keeps running).
        table = [("monitoring-service", "running"), ("35", "running")]
        result, commands, _ = call(
            tmp_path, f"docker stop {shlex.join(option)} monitoring-service; "
                      "docker ps -a --format '{{.Names}} {{.State}}'",
            {"DRIVERS": "ppk2"}, containers=table)
        assert result.returncode == 0, result.stderr
        assert commands == [f"docker stop {' '.join(option)} monitoring-service [DRIVERS=ppk2]"]
        assert [line for line in result.stdout.splitlines() if not line.startswith("+ ")] == [
            "monitoring-service exited", "35 running"]

    @pytest.mark.parametrize("option", [["-s", "35"], ["--signal", "35"]],
                             ids=["signal", "signal-long"])
    def test_a_kill_option_s_value_names_no_container(self, tmp_path, option):
        table = [("monitoring-service", "running"), ("35", "running")]
        result, _, _ = call(
            tmp_path, f"docker kill {shlex.join(option)} monitoring-service; "
                      "docker ps -a --format '{{.Names}} {{.State}}'",
            {"DRIVERS": "ppk2"}, containers=table)
        assert result.returncode == 0, result.stderr
        assert [line for line in result.stdout.splitlines() if not line.startswith("+ ")] == [
            "monitoring-service exited", "35 running"]

    def test_the_environment_record_tells_set_empty_and_unset_apart(self, tmp_path):
        # The control of the export checks (TestPtpStackExported): each call's
        # environment, a variable set (a blank kept), set but empty, or absent.
        bin_dir = tmp_path / "record-bin"
        bin_dir.mkdir()
        record = tmp_path / "environment.jsonl"
        write_docker_stub(bin_dir, bin_dir, other="print",
                          env_record=[record, ["A_SET", "B_EMPTY", "C_ABSENT"]])
        for args in (["compose", "up", "-d"], ["ps", "-q"]):
            result = subprocess.run([str(bin_dir / "docker"), *args],
                                    env={"PATH": os.environ["PATH"], "A_SET": "x y ",
                                         "B_EMPTY": ""},
                                    capture_output=True, text=True, check=False, timeout=60)
            assert result.returncode == 0, result.stderr
        assert [json.loads(line) for line in record.read_text().splitlines()] == [
            {"args": ["compose", "up", "-d"],
             "env": {"A_SET": "x y ", "B_EMPTY": "", "C_ABSENT": None}},
            {"args": ["ps", "-q"], "env": {"A_SET": "x y ", "B_EMPTY": "", "C_ABSENT": None}}]

    @pytest.mark.parametrize(("change", "after"), [
        # One word: the value is inside it, the next word a container.
        ("stop -t35 35", ["monitoring-service running", "35 exited"]),
        ("stop --timeout=35 35", ["monitoring-service running", "35 exited"]),
        ("stop -t=35 monitoring-service", ["monitoring-service exited", "35 running"]),
        # rm's -f takes no value: the next word is a container.
        ("rm -f 35 monitoring-service", []),
        ("rm --force 35", ["monitoring-service running"]),
        # A stop with a value only stops the containers it names.
        ("stop -t 35 -- monitoring-service", ["monitoring-service exited", "35 running"]),
    ], ids=["t-attached", "timeout-equals", "t-equals", "rm-f", "rm-force", "double-dash"])
    def test_only_a_valued_option_takes_the_next_word(self, tmp_path, change, after):
        table = [("monitoring-service", "running"), ("35", "running")]
        result, _, _ = call(
            tmp_path, f"docker {change}; docker ps -a --format '{{{{.Names}}}} {{{{.State}}}}'",
            {"DRIVERS": "ppk2"}, containers=table)
        assert result.returncode == 0, result.stderr
        assert [line for line in result.stdout.splitlines() if not line.startswith("+ ")] == after

    # (Phase 4) Containers with an ID, labels and an environment.

    LABELED = [
        container("mon", project="p", service="monitoring", env=["MONITORING_PTP_STACK=container"]),
        container("mon-ptp", "paused", project="p", service="ptp", env=["MONITORING_ROLE=ptp"]),
        container("run", "restarting", project="p", service="monitoring", oneoff="True"),
        container("q", "exited", project="q", service="monitoring"),
        container("bare", "created"),
    ]

    @pytest.mark.parametrize(("args", "out"), [
        # Without -a: running, restarting and paused ones.
        (["ps", "--format", "{{.Names}}"], ["mon", "mon-ptp", "run"]),
        (["ps", "-a", "-q"], [container_id(n)[:12] for n in ("mon", "mon-ptp", "run", "q", "bare")]),
        (["ps", "-q", "--no-trunc", "--filter", "name=^mon$"], [container_id("mon")]),
        (["ps", "-a", "--filter", "label=com.docker.compose.project=p", "--format", "{{.Names}}"],
         ["mon", "mon-ptp", "run"]),
        # Several label filters ANDed; a key alone is presence.
        (["ps", "-a", "--filter", "label=com.docker.compose.project=p",
          "--filter", "label=com.docker.compose.service=monitoring", "--format", "{{.Names}}"],
         ["mon", "run"]),
        (["ps", "-a", "--filter", "label=com.docker.compose.project", "--format", "{{.Names}}"],
         ["mon", "mon-ptp", "run", "q"]),
        # A value is exact: p is not a prefix match.
        (["ps", "-a", "--filter", "label=com.docker.compose.project=", "--format", "{{.Names}}"],
         []),
        # Several status filters ORed, ANDed with a label one.
        (["ps", "--filter", "status=paused", "--filter", "status=exited",
          "--filter", "label=com.docker.compose.service", "--format", "{{.Names}}"],
         ["mon-ptp", "q"]),
        (["ps", "-a", "--format", '{{.Label "com.docker.compose.project"}}|'
          '{{.Label "com.docker.compose.oneoff"}}'],
         ["p|False", "p|False", "p|True", "q|False", "|"]),
        # (C12 rule 2's format) json of a label: JSON-quoted, a missing one "".
        (["ps", "-a", "--format", '{{json (.Label "com.docker.compose.project")}}|'
          '{{json (.Label "com.docker.compose.oneoff")}}'],
         ['"p"|"False"', '"p"|"False"', '"p"|"True"', '"q"|"False"', '""|""']),
        (["container", "inspect", "--format",
          '{{.State.Status}}|{{.Name}}|{{json (index .Config.Labels "com.docker.compose.project")}}'
          '|{{range .Config.Env}}{{if eq . "MONITORING_ROLE=ptp"}}r{{end}}{{end}}',
          "bare", container_id("mon-ptp"), container_id("mon")[:12], "/q"],
         ['created|/bare|""|', 'paused|/mon-ptp|"p"|r', 'running|/mon|"p"|', 'exited|/q|"q"|']),
        (["inspect", "-f", "{{.State.Running}} {{.State.Paused}} {{.State.Restarting}}", "mon-ptp",
          "run", "q"], ["true true false", "true false true", "false false false"]),
        (["inspect", "-f", '{{if eq (index .Config.Labels "com.docker.compose.service") "ptp"}}'
          'yes{{else}}no{{end}}', "mon", "mon-ptp", "bare"], ["no", "yes", "no"]),
    ], ids=["up-states", "all-short-ids", "full-id", "label-value", "labels-anded",
            "label-presence", "label-empty-value", "statuses-ored", "ps-label-function", "ps-json-label",
            "inspect-template", "inspect-states", "inspect-if-else"])
    def test_labeled_queries(self, tmp_path, args, out):
        result = self._docker(tmp_path, *args, containers=self.LABELED)
        assert (result.returncode, result.stdout.splitlines()) == (0, out), result.stderr

    @pytest.mark.parametrize("args", [
        ["inspect", "-f", "{{.Nope}}", "mon"],
        ["inspect", "-f", '{{eq .State.Running "true"}}', "mon"],
        ["inspect", "-f", "{{if .Name}}", "mon"],
        ["inspect", "-f", "{{.Name | printf}}", "mon"],
        ["ps", "--filter", "status=up"],
        ["ps", "--filter", "health=healthy"],
    ], ids=["missing-field", "eq-across-types", "unclosed-if", "pipe-unsupported",
            "unknown-status", "unknown-filter"])
    def test_a_bad_template_or_filter_fails(self, tmp_path, args):
        result = self._docker(tmp_path, *args, containers=self.LABELED)
        assert result.returncode == 1, result.stdout
        assert result.stderr

    def test_a_partly_missing_inspect_prints_the_others_and_fails(self, tmp_path):
        result = self._docker(tmp_path, "container", "inspect", "-f", "{{.Name}}", "mon", "gone",
                              "q", containers=self.LABELED)
        assert (result.returncode, result.stdout.splitlines()) == (1, ["/mon", "/q"])
        assert "No such container: gone" in result.stderr

    def test_stop_by_id_and_a_missing_one_fails(self, tmp_path):
        result, _, _ = call(
            tmp_path, f"docker stop -t 35 {container_id('mon')} && echo status=$?; "
            "docker stop gone || echo status=$?; docker stop /mon-ptp; "
            "docker ps -a --format '{{.Names}} {{.State}}'", containers=self.LABELED)
        assert result.returncode == 0, result.stderr
        lines = [line for line in result.stdout.splitlines() if not line.startswith("+ ")]
        assert lines == ["status=0", "status=1", "mon exited", "mon-ptp exited", "run restarting",
                         "q exited", "bare created"]
        assert "No such container: gone" in result.stderr

    def test_a_replacement_and_a_failing_query_as_configured(self, tmp_path):
        bin_dir = tmp_path / "replace-bin"
        bin_dir.mkdir()
        table = tmp_path / "replace-table"
        table.write_text(table_line(self.LABELED[0]) + "\n")
        newer = container("mon", project="p", service="monitoring", generation=1)
        write_docker_stub(bin_dir, bin_dir, containers=table, other="print",
                          replace_at=[[r"^stop ", 1, [table_line(newer)]],
                                      [r"^ps -a", 2, []]],
                          fail_matching=[r"^ps .*name=\^x\$"])
        docker = str(bin_dir / "docker")

        def run(*args):
            return subprocess.run([docker, *args], env={"PATH": os.environ["PATH"]},
                                  capture_output=True, text=True, check=False, timeout=60)

        assert run("ps", "-q", "--no-trunc").stdout.split() == [container_id("mon")]
        assert run("ps", "-q", "--filter", "name=^x$").returncode == 1
        assert run("ps", "-q", "--filter", "name=^y$").returncode == 0
        # Replaced before the stop acts: the old ID names no container now.
        assert run("stop", container_id("mon")).returncode == 1
        assert run("ps", "-q", "--no-trunc").stdout.split() == [container_id("mon", 1)]
        assert container_id("mon", 1) != container_id("mon")
        # The second `ps -a` (not the first) finds the table emptied.
        assert run("ps", "-a", "-q").stdout.split() == [container_id("mon", 1)[:12]]
        assert run("ps", "-a", "-q").stdout.split() == []


def _old_deployment(deploy_dir: Path, stack: str | None, container: str = "monitoring-service",
                    project: str = "monitoring", extra: tuple[str, ...] = ()) -> dict[str, bytes]:
    """A deployment directory an earlier run left: its manifest and the .env it wrote,
    recording ``stack`` (no MONITORING_PTP_STACK line when None); its tree."""
    deploy_dir.mkdir(parents=True)
    (deploy_dir / "docker-compose.yml").write_text("# the earlier manifest\n")
    lines = [ENV_COMMENT, f"COMPOSE_PROJECT_NAME={project}",
             "MONITORING_IMAGE_NAME=monitoring-service", f"MONITORING_CONTAINER={container}",
             *([f"MONITORING_PTP_STACK={stack}"] if stack is not None else []), *extra]
    (deploy_dir / ".env").write_text("\n".join(lines) + "\n")
    return _tree(deploy_dir)


class TestPtpContainer:
    """--ptp ptp-container: the stack in a container of its own, beside the service's (ADR 0022 s4).

    Taken as an option, PTP_STACK or the terminal's answer; the host's units in
    use retired under container's rule (consent on a terminal, STOP_HOST_PTP=1
    without one, refused otherwise before any change); accepted with the MV2
    alone. Deployed: docker-compose.ptp.yml beside the manifest, after the
    Adecwatts override if any, in that order in ``up -d`` and the .env's
    COMPOSE_FILE; every ``up -d`` removes the orphans. A deployment in place
    whose .env (read before it is rewritten) records the container's stack has
    that container stopped, when it runs, after the build and the units'
    retirement and before ``up -d``: two stacks never run at once.
    """

    def _main(self, tmp_path, *args, env=None, root=True, **kwargs):
        """main on tmp_path/deploy. (C12) ``containers`` given as (name, state)
        pairs are the service containers Compose made for the project
        monitoring (``_compose_table``); ``container`` rows as they are."""
        deploy_dir = tmp_path / "deploy"
        if "containers" in kwargs:
            kwargs["containers"] = [_compose_table([row])[0] if isinstance(row, tuple) else row
                                    for row in kwargs["containers"]]
        refuse = ('require_root() { echo "[ERROR] This script must be run as root (sudo) on Linux." >&2; '
                  "exit 1; }; ")
        result, commands, src = call(
            tmp_path, _probe_docker(tmp_path, deploy_dir) + ("" if root else refuse)
            + f"main {shlex.join(args)}",
            {"MONITORING_DOCKER_DIR": str(deploy_dir), **(env or {})}, **kwargs)
        return result, commands, src, deploy_dir

    @staticmethod
    def _refused(tmp_path, result, commands, deploy_dir, before=None):
        """Refused before any change: no docker or systemctl call (but the units'
        queries), the deployment directory as it was (absent when ``before`` is None)."""
        assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
        assert _changes(tmp_path) == []
        if before is None:
            assert not deploy_dir.exists()
        else:
            assert _tree(deploy_dir) == before
        assert not (tmp_path / "at-up").exists()

    @staticmethod
    def _env_lines(deploy_dir) -> list[str]:
        lines = (deploy_dir / ".env").read_text().splitlines()
        assert lines[0] == ENV_COMMENT
        return sorted(lines[1:])

    DEFAULT_ENV = ["COMPOSE_PROJECT_NAME=monitoring", "MONITORING_IMAGE_NAME=monitoring-service",
                   "MONITORING_CONTAINER=monitoring-service"]

    # ---- chosen

    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp", "ptp-container"], {}), (["--ptp=ptp-container"], {}),
        ([], {"PTP_STACK": "ptp-container"}),
        # The option over the variable, as for the other stacks.
        (["--ptp", "ptp-container"], {"PTP_STACK": "container"}),
    ], ids=["option", "option-equals", "environment", "option-over-environment"])
    def test_it_deploys_the_ptp_file_beside_the_manifest(self, tmp_path, args, env):
        result, commands, src, deploy_dir = self._main(tmp_path, *args, env=env)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, files=("docker-compose.yml", PTP_FILE))
        assert self._env_lines(deploy_dir) == sorted([
            *self.DEFAULT_ENV, "MONITORING_PTP_STACK=ptp-container",
            f"COMPOSE_FILE=docker-compose.yml:{PTP_FILE}"])
        tree = _tree(deploy_dir)
        assert tree == {".env": (deploy_dir / ".env").read_bytes(),
                        "docker-compose.yml": stand_in("docker-compose.deploy.yml").encode(),
                        PTP_FILE: stand_in(PTP_FILE).encode()}
        assert _tree(tmp_path / "at-up") == tree
        assert _down_hints(result.stdout) == [
            ["[INFO]", "docker", "compose", "-p", "monitoring", "-f",
             f"{deploy_dir}/docker-compose.yml", "-f", f"{deploy_dir}/{PTP_FILE}", "down"]]

    def test_the_names_reach_it(self, tmp_path):
        # The PTP container is named after MONITORING_CONTAINER by its file.
        env = {"PTP_STACK": "ptp-container", "MONITORING_PROJECT": "mon-test",
               "MONITORING_IMAGE_NAME": "mon-image", "MONITORING_CONTAINER": "mon-test"}
        result, commands, src, deploy_dir = self._main(tmp_path, env=env)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, project="mon-test",
                                   files=("docker-compose.yml", PTP_FILE))
        assert self._env_lines(deploy_dir) == sorted([
            "COMPOSE_PROJECT_NAME=mon-test", "MONITORING_IMAGE_NAME=mon-image",
            "MONITORING_CONTAINER=mon-test", "MONITORING_PTP_STACK=ptp-container",
            f"COMPOSE_FILE=docker-compose.yml:{PTP_FILE}"])

    def test_a_terminal_lists_it_and_can_answer_it(self, tmp_path):
        leader, follower = os.openpty()
        try:
            os.write(leader, b"ptp-container\n")
            result, commands, src, deploy_dir = self._main(tmp_path, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        assert result.returncode == 0, result.stderr
        assert sorted(_asked_stacks(result.stderr)) == sorted(STACKS)
        assert commands == _deploy(tmp_path, src, deploy_dir, files=("docker-compose.yml", PTP_FILE))
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "ptp-container"

    @pytest.mark.parametrize(("args", "env"), [
        ([], {"PTP_STACK": ""}), (["--ptp="], {}), (["--ptp", ""], {}),
    ], ids=["variable-empty", "option-equals-empty", "option-empty"])
    def test_set_but_empty_is_the_default_container(self, tmp_path, args, env):
        result, commands, src, deploy_dir = self._main(tmp_path, *args, env=env)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir)
        assert self._env_lines(deploy_dir) == sorted([*self.DEFAULT_ENV,
                                                      "MONITORING_PTP_STACK=container"])

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("given", ["option", "environment"])
    @pytest.mark.parametrize("value", ["ptp", "PTP-container", "ptp_container", "ptp-containers",
                                       "ptp-container ", "container-ptp"])
    def test_a_near_miss_is_refused_before_any_change(self, tmp_path, value, given, root):
        args = ["--ptp", value] if given == "option" else []
        env = {"PTP_STACK": value} if given == "environment" else {}
        result, commands, _, deploy_dir = self._main(tmp_path, *args, env=env, root=root)
        self._refused(tmp_path, result, commands, deploy_dir)
        if root:
            assert _known_stacks(result.stderr, value) == STACKS, result.stderr

    # ---- the host's units, as container's rule

    @pytest.mark.parametrize(("active", "enabled", "in_use"), [
        ([], ["pps-enable.service"], ["pps-enable.service"]),
        (HOST_UNITS[1:], [], HOST_UNITS[1:]),
        (HOST_UNITS, HOST_UNITS, HOST_UNITS),
    ], ids=["one-enabled", "two-active", "all"])
    @pytest.mark.parametrize("stop", [None, "0", ""], ids=["unset", "zero", "empty"])
    def test_units_in_use_are_refused_without_a_terminal_or_consent(self, tmp_path, active,
                                                                    enabled, in_use, stop):
        env = {} if stop is None else {"STOP_HOST_PTP": stop}
        result, commands, _, deploy_dir = self._main(tmp_path, "--ptp", "ptp-container", env=env,
                                                     active=active, enabled=enabled)
        self._refused(tmp_path, result, commands, deploy_dir)
        assert "STOP_HOST_PTP=1" in result.stderr

    @pytest.mark.parametrize(("active", "enabled", "in_use"), [
        ([], ["pps-enable.service"], ["pps-enable.service"]),
        (HOST_UNITS[1:], HOST_UNITS[:1], HOST_UNITS),
    ], ids=["one-enabled", "all-three"])
    def test_stop_host_ptp_retires_them_after_the_build_before_up(self, tmp_path, active,
                                                                  enabled, in_use):
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env={"STOP_HOST_PTP": "1"},
            active=active, enabled=enabled)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir,
                                   retire="systemctl disable --now " + " ".join(in_use),
                                   files=("docker-compose.yml", PTP_FILE))

    @pytest.mark.parametrize(("answer", "retired"), [(b"y\n", True), (b"\n", True),
                                                      (b"n\n", False)],
                             ids=["yes", "default-yes", "no"])
    def test_a_terminal_is_asked_the_consent(self, tmp_path, answer, retired):
        leader, follower = os.openpty()
        try:
            os.write(leader, answer)
            result, commands, src, deploy_dir = self._main(
                tmp_path, "--ptp", "ptp-container", enabled=["ptp4l-client.service"],
                stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        if retired:
            assert result.returncode == 0, result.stderr
            assert commands == _deploy(tmp_path, src, deploy_dir,
                                       retire="systemctl disable --now ptp4l-client.service",
                                       files=("docker-compose.yml", PTP_FILE))
        else:
            self._refused(tmp_path, result, commands, deploy_dir)

    def test_no_unit_in_use_none_retired(self, tmp_path):
        result, commands, _, _ = self._main(tmp_path, "--ptp", "ptp-container")
        assert result.returncode == 0, result.stderr
        assert not [command for command in _changes(tmp_path) if command.startswith("systemctl")]

    # ---- the Adecwatts MV2

    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp", "ptp-container"], {}), ([], {"PTP_STACK": "ptp-container"}),
    ], ids=["option", "environment"])
    @pytest.mark.parametrize(("drivers", "override"), [
        ("adecwatts", MV2_ALONE), ("adecwatts,adecwatts", MV2_ALONE),
        ("ppk2,adecwatts", MV2_BESIDE), ("adecwatts,picoscope", MV2_BESIDE),
    ], ids=["alone", "alone-twice", "beside-ppk2", "before-picoscope"])
    def test_with_the_mv2_the_ptp_file_comes_after_its_override(self, tmp_path, mv2, drivers,
                                                                override, args, env):
        # The MV2 alone is the point of it: its unprivileged container cannot
        # run the stack, the PTP container can.
        result, commands, _, deploy_dir = self._main(tmp_path, *args,
                                                     env={**mv2.env(drivers), **env})
        TestAdecwatts()._assert_deployed(tmp_path, result, commands, deploy_dir, mv2, override,
                                         "ptp-container", drivers, ptp=True)

    def test_with_the_mv2_alone_units_in_use_are_refused_without_consent(self, tmp_path, mv2):
        result, commands, _, deploy_dir = self._main(tmp_path, "--ptp", "ptp-container",
                                                     env=mv2.env("adecwatts"),
                                                     enabled=["pps-enable.service"])
        self._refused(tmp_path, result, commands, deploy_dir)
        assert "STOP_HOST_PTP=1" in result.stderr

    # ---- COMPOSE_FILE and up -d, in every combination

    @pytest.mark.parametrize(("drivers", "stack", "names"), [
        ("ppk2", "container", None),
        ("ppk2", "host", None),
        ("ppk2", "none", None),
        ("ppk2", "ptp-container", ["docker-compose.yml", PTP_FILE]),
        ("adecwatts", "none", ["docker-compose.yml", MV2_ALONE]),
        ("adecwatts", "host", ["docker-compose.yml", MV2_ALONE]),
        ("adecwatts", "ptp-container", ["docker-compose.yml", MV2_ALONE, PTP_FILE]),
        ("ppk2,adecwatts", "container", ["docker-compose.yml", MV2_BESIDE]),
        ("ppk2,adecwatts", "none", ["docker-compose.yml", MV2_BESIDE]),
        ("ppk2,adecwatts", "ptp-container", ["docker-compose.yml", MV2_BESIDE, PTP_FILE]),
        ("ppk2,picoscope", "ptp-container", ["docker-compose.yml", PTP_FILE]),
    ], ids=["container", "host", "none", "ptp", "mv2-alone-none", "mv2-alone-host",
            "mv2-alone-ptp", "mv2-beside-container", "mv2-beside-none", "mv2-beside-ptp",
            "picoscope-ptp"])
    def test_the_compose_files_in_order(self, tmp_path, mv2, drivers, stack, names):
        # COMPOSE_FILE whenever more than the manifest is used, the files of
        # up -d (with --remove-orphans), ps and the down hint the same, in
        # that order; none of the files not used.
        env = {"DRIVERS": drivers, **(mv2.env(drivers) if "adecwatts" in drivers else {})}
        result, commands, _, deploy_dir = self._main(
            tmp_path, "--ptp", stack, env=env,
            **({"active": HOST_UNITS} if stack == "host" else {}))
        assert result.returncode == 0, result.stderr
        settings = _env_file(deploy_dir)
        assert settings.get("COMPOSE_FILE") == (":".join(names) if names else None)
        used = names or ["docker-compose.yml"]
        files = " ".join(f"-f {deploy_dir}/{name}" for name in used)
        compose = f"docker compose -p monitoring {files}"
        assert [command for command in commands if command.startswith("docker compose -p")] == [
            f"{compose} {UP} [DRIVERS={drivers}]",
            f"{compose} ps [DRIVERS={drivers}]"]
        assert _down_hints(result.stdout) == [
            ["[INFO]", *compose.split(), "down"]]
        assert sorted(name for name in _tree(deploy_dir) if name.startswith("docker-compose")) == (
            sorted(used))
        assert settings["MONITORING_PTP_STACK"] == stack

    # ---- moving the stack: never two at once

    # (C12) By the full ID of the monitoring service container of the project.
    STOP = _stop_by_id("monitoring-service")

    @pytest.mark.parametrize("extra", [(), ("MONITORING_CONTROL_ADDR=0.0.0.0:9000",)],
                             ids=["names-only", "with-endpoints"])
    def test_the_container_running_the_stack_is_stopped_before_up(self, tmp_path, extra):
        # Compose may start the new ptp service before it recreates
        # monitoring (ADR 0022 s4). The .env read before it is rewritten.
        _old_deployment(tmp_path / "deploy", "container", extra=extra)
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container",
            containers=_compose_table([("monitoring-service", "running")]))
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, stop=self.STOP,
                                   files=("docker-compose.yml", PTP_FILE))
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "ptp-container"

    def test_the_order_is_build_retire_stop_up(self, tmp_path):
        _old_deployment(tmp_path / "deploy", "container")
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env={"STOP_HOST_PTP": "1"},
            enabled=["pps-enable.service"], containers=_compose_table([("monitoring-service", "running")]))
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir,
                                   retire="systemctl disable --now pps-enable.service",
                                   stop=self.STOP, files=("docker-compose.yml", PTP_FILE))

    def test_a_pulled_image_then_the_stop(self, tmp_path):
        # MONITORING_IMAGE: pulled and tagged in place of the build, then the stop.
        _old_deployment(tmp_path / "deploy", "container")
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env={"MONITORING_IMAGE": "registry.test/mon:1"},
            containers=_compose_table([("monitoring-service", "running")]))
        assert result.returncode == 0, result.stderr
        deployed = _deploy(tmp_path, src, deploy_dir, stop=self.STOP,
                           files=("docker-compose.yml", PTP_FILE))
        assert commands == [*deployed[:2], "docker pull registry.test/mon:1 [DRIVERS=ppk2]",
                            "docker tag registry.test/mon:1 monitoring-service [DRIVERS=ppk2]",
                            *deployed[3:]]

    def test_with_the_mv2_beside_another_driver_too(self, tmp_path, mv2):
        _old_deployment(tmp_path / "deploy", "container", extra=(
            f"COMPOSE_FILE=docker-compose.yml:{MV2_BESIDE}", f"ADECWATTS_PORT={mv2.port}"))
        result, commands, _, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env=mv2.env("ppk2,adecwatts"),
            containers=_compose_table([("monitoring-service", "running")]))
        assert result.returncode == 0, result.stderr
        stops = [command for command in commands if command.startswith("docker stop")]
        assert stops == [_stop_by_id("monitoring-service", "ppk2,adecwatts")]
        assert commands.index(stops[0]) == len(commands) - 3

    def test_the_deployment_s_own_container_by_its_name(self, tmp_path):
        # A test deployment beside the default one: its container only.
        _old_deployment(tmp_path / "deploy", "container", container="mon-test", project="mon-test")
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container",
            env={"MONITORING_CONTAINER": "mon-test", "MONITORING_PROJECT": "mon-test"},
            containers=[*_compose_table([("monitoring-service", "running")]),
                        *_compose_table([("mon-test", "running")], project="mon-test")])
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, project="mon-test",
                                   stop=_stop_by_id("mon-test"),
                                   files=("docker-compose.yml", PTP_FILE))

    @pytest.mark.parametrize(("old", "containers"), [
        # The deployment in place records another stack, or none.
        ("host", [("monitoring-service", "running")]),
        ("none", [("monitoring-service", "running")]),
        ("ptp-container", [("monitoring-service", "running"),
                           ("monitoring-service-ptp", "running")]),
        # (A .env without the line records container, the manifest's
        # default, since ADR 0019 amendment 4: TestOldStack.)
        ("no-env", [("monitoring-service", "running")]),
        ("no-deployment", [("monitoring-service", "running")]),
        # It records the container's stack, but that container does not run.
        ("container", [("monitoring-service", "exited")]),
        ("container", [("monitoring-service", "created")]),
        ("container", []),
        # ... while others whose names hold its own do.
        ("container", [("monitoring-service", "exited"), ("monitoring-service-ptp", "running")]),
        ("container", [("monitoring-service-old", "running"), ("old-monitoring-service", "running")]),
    ], ids=["host", "none", "ptp-container", "no-env", "no-deployment",
            "exited", "created", "absent", "only-the-ptp-one-runs", "lookalikes-run"])
    def test_nothing_is_stopped_otherwise(self, tmp_path, old, containers):
        deploy_dir = tmp_path / "deploy"
        if old == "no-env":
            deploy_dir.mkdir()
            (deploy_dir / "docker-compose.yml").write_text("# the earlier manifest\n")
        elif old != "no-deployment":
            _old_deployment(deploy_dir, old)
        result, commands, src, _ = self._main(tmp_path, "--ptp", "ptp-container",
                                              containers=_compose_table(containers))
        if old in ("no-env", "no-deployment"):
            # (C13) The project is new to the directory and has a container
            # elsewhere: refused before any change, nothing stopped.
            assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
            assert _errors(result.stderr) == [PROJECT_IN_USE.format(project="monitoring")]
            assert _table(tmp_path) == containers
            return
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, files=("docker-compose.yml", PTP_FILE))

    @pytest.mark.parametrize("stack", ["container", "host", "none"])
    def test_another_stack_chosen_stops_nothing(self, tmp_path, stack):
        # host, container and none deploy as before (ADR 0022 s1): the
        # recreate replaces the container's stack, the host's needs none.
        _old_deployment(tmp_path / "deploy", "container")
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", stack, containers=_compose_table([("monitoring-service", "running")]),
            **({"active": HOST_UNITS} if stack == "host" else {}))
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir)

    def test_a_refusal_with_a_deployment_in_place_stops_nothing(self, tmp_path):
        before = _old_deployment(tmp_path / "deploy", "container")
        result, commands, _, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", enabled=["pps-enable.service"],
            containers=_compose_table([("monitoring-service", "running")]))
        self._refused(tmp_path, result, commands, deploy_dir, before)

    @pytest.mark.parametrize(("lines", "stopped"), [
        # Two lines of its own (a .env edited by hand): docker compose reads
        # the last (checked on Compose v5.5).
        (("MONITORING_PTP_STACK=host", "MONITORING_PTP_STACK=container"), True),
        (("MONITORING_PTP_STACK=container", "MONITORING_PTP_STACK=host"), False),
        # A comment, an empty line or another variable whose name holds it
        # records nothing (docker compose reads none of them).
        (("MONITORING_PTP_STACK=container", "", "#MONITORING_PTP_STACK=host",
          "# MONITORING_PTP_STACK=none"), True),
        (("MONITORING_PTP_STACK=host", "#MONITORING_PTP_STACK=container",
          "OLD_MONITORING_PTP_STACK=container", "MONITORING_PTP_STACK_OLD=container"), False),
        # No line of its own: container, the manifest's default (amendment 4).
        (("#MONITORING_PTP_STACK=host", "", "X_MONITORING_PTP_STACK=host"), True),
    ], ids=["host-then-container", "container-then-host", "container-then-comments",
            "host-then-lookalikes", "lookalikes-only"])
    def test_the_env_s_last_own_line_records_the_stack(self, tmp_path, lines, stopped):
        _old_deployment(tmp_path / "deploy", None, extra=lines)
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", containers=_compose_table([("monitoring-service", "running")]))
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, stop=self.STOP if stopped else None,
                                   files=("docker-compose.yml", PTP_FILE))
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "ptp-container"

    # ---- --ptp-only: the PTP container alone, for a bare-metal host

    @staticmethod
    def _ptp_only(src, deploy_dir, project="monitoring", retire=None, stop=None, drivers="ppk2"):
        # ``drivers``: DRIVERS as given, the image built with them and their
        # submodules fetched, in that order.
        compose = f"docker compose -p {project} -f {deploy_dir}/{PTP_FILE}"
        submodules = " ".join(DRIVERS[driver].package for driver in drivers.split(","))
        return [f"git clone {REPO_URL} {src}",
                f"git -C {src} submodule update --init --recursive -- {submodules}",
                f"docker compose -f {src}/docker/docker-compose.yml build [DRIVERS={drivers}]",
                *([retire] if retire else []), *([stop] if stop else []),
                f"{compose} {UP} [DRIVERS={drivers}]",
                f"{compose} ps [DRIVERS={drivers}]"]

    PTP_ONLY_ENV = {"COMPOSE_PROJECT_NAME": "monitoring",
                    "MONITORING_IMAGE_NAME": "monitoring-service",
                    "MONITORING_CONTAINER": "monitoring-service",
                    "MONITORING_PTP_STACK": "ptp-container", "COMPOSE_FILE": PTP_FILE}

    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp-only"], {}), ([], {"PTP_ONLY": "1"}),
        (["--ptp-only", "--ptp", "ptp-container"], {}), (["--ptp=ptp-container", "--ptp-only"], {}),
        ([], {"PTP_ONLY": "1", "PTP_STACK": "ptp-container"}),
        (["--ptp-only"], {"PTP_STACK": ""}),
        (["--ptp-only"], {"ADECWATTS_CONFIG": "", "ADECWATTS_PORT": ""}),
    ], ids=["option", "environment", "with-ptp-option", "with-ptp-equals-first",
            "with-ptp-variable", "ptp-variable-empty", "adecwatts-set-but-empty"])
    def test_ptp_only_deploys_the_ptp_container_alone(self, tmp_path, args, env):
        result, commands, src, deploy_dir = self._main(tmp_path, *args, env=env)
        assert result.returncode == 0, result.stderr
        assert commands == self._ptp_only(src, deploy_dir)
        # No manifest: no monitoring container.
        tree = _tree(deploy_dir)
        assert tree == {".env": (deploy_dir / ".env").read_bytes(),
                        PTP_FILE: stand_in(PTP_FILE).encode()}
        assert _tree(tmp_path / "at-up") == tree
        assert _env_file(deploy_dir) == self.PTP_ONLY_ENV
        # Its header first, as every deployment's .env, then the settings only.
        assert self._env_lines(deploy_dir) == sorted(
            f"{name}={value}" for name, value in self.PTP_ONLY_ENV.items())
        assert _down_hints(result.stdout) == [
            ["[INFO]", "docker", "compose", "-p", "monitoring", "-f", f"{deploy_dir}/{PTP_FILE}",
             "down"]]

    def test_ptp_only_takes_the_names(self, tmp_path):
        env = {"MONITORING_PROJECT": "mon-ptp", "MONITORING_IMAGE_NAME": "mon-image",
               "MONITORING_CONTAINER": "mon-node"}
        result, commands, src, deploy_dir = self._main(tmp_path, "--ptp-only", env=env)
        assert result.returncode == 0, result.stderr
        assert commands == self._ptp_only(src, deploy_dir, project="mon-ptp")
        assert _env_file(deploy_dir) == {
            **self.PTP_ONLY_ENV, "COMPOSE_PROJECT_NAME": "mon-ptp",
            "MONITORING_IMAGE_NAME": "mon-image", "MONITORING_CONTAINER": "mon-node"}

    def test_ptp_only_pulls_a_given_image(self, tmp_path):
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp-only", env={"MONITORING_IMAGE": "registry.test/mon:1"})
        assert result.returncode == 0, result.stderr
        expected = self._ptp_only(src, deploy_dir)
        assert commands == [*expected[:2], "docker pull registry.test/mon:1 [DRIVERS=ppk2]",
                            "docker tag registry.test/mon:1 monitoring-service [DRIVERS=ppk2]",
                            *expected[3:]]

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp-only", "--ptp", "container"], {}), (["--ptp-only", "--ptp=host"], {}),
        (["--ptp", "none", "--ptp-only"], {}), (["--ptp-only"], {"PTP_STACK": "container"}),
        ([], {"PTP_ONLY": "1", "PTP_STACK": "host"}), ([], {"PTP_ONLY": "1", "PTP_STACK": "none"}),
        (["--ptp-only", "--ptp", "bogus"], {}),
    ], ids=["container", "host", "none-before", "variable-container", "both-variables-host",
            "both-variables-none", "unknown"])
    def test_ptp_only_refuses_another_place_before_any_change(self, tmp_path, args, env, root):
        # The host's three units active: host's own check would pass; with
        # STOP_HOST_PTP=1, so would ptp-container's (the value given is not
        # overridden by it either).
        result, commands, _, deploy_dir = self._main(tmp_path, *args,
                                                     env={"STOP_HOST_PTP": "1", **env},
                                                     root=root, active=HOST_UNITS)
        self._refused(tmp_path, result, commands, deploy_dir)
        assert "[ERROR]" in result.stderr

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("settings", ["both-adecwatts", "both-beside", "config", "port"])
    def test_ptp_only_refuses_the_mv2_s_settings_before_any_change(self, tmp_path, mv2,
                                                                  settings, root):
        # Valid ones: they need the monitoring container.
        env = {"both-adecwatts": mv2.env("adecwatts"), "both-beside": mv2.env("ppk2,adecwatts"),
               "config": {"ADECWATTS_CONFIG": str(mv2.toml)},
               "port": {"ADECWATTS_PORT": str(mv2.port)}}[settings]
        result, commands, _, deploy_dir = self._main(tmp_path, "--ptp-only", env=env, root=root)
        self._refused(tmp_path, result, commands, deploy_dir)
        assert "[ERROR]" in result.stderr

    def test_ptp_only_refuses_units_in_use_without_consent(self, tmp_path):
        result, commands, _, deploy_dir = self._main(tmp_path, "--ptp-only",
                                                     enabled=["phc2sys-client.service"])
        self._refused(tmp_path, result, commands, deploy_dir)
        assert "STOP_HOST_PTP=1" in result.stderr

    def test_ptp_only_retires_units_in_use_after_the_build(self, tmp_path):
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp-only", env={"STOP_HOST_PTP": "1"}, active=HOST_UNITS)
        assert result.returncode == 0, result.stderr
        assert commands == self._ptp_only(
            src, deploy_dir, retire="systemctl disable --now " + " ".join(HOST_UNITS))

    @pytest.mark.parametrize(("old", "units", "stopped"), [
        ("container", {}, True),
        ("container", {"enabled": ["pps-enable.service"]}, True),
        ("host", {}, False),
        ("ptp-container", {}, False),
    ], ids=["container", "container-units-retired", "host", "ptp-container"])
    def test_ptp_only_over_the_container_s_stack_stops_it_before_up(self, tmp_path, old, units,
                                                                   stopped):
        # --ptp-only implies ptp-container (ADR 0022 s4), and so its rule: the
        # deployment in place running the stack in its container (its .env
        # says container) has it stopped after the build and the units'
        # retirement, before up -d, which removes it as an orphan.
        _old_deployment(tmp_path / "deploy", old)
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp-only", env={"STOP_HOST_PTP": "1"} if units else {},
            containers=_compose_table([("monitoring-service", "running"),
                                       ("monitoring-service-ptp", "running")]),
            **units)
        assert result.returncode == 0, result.stderr
        assert commands == self._ptp_only(
            src, deploy_dir, retire="systemctl disable --now pps-enable.service" if units else None,
            stop=self.STOP if stopped else None)
        assert _env_file(deploy_dir) == self.PTP_ONLY_ENV

    @pytest.mark.parametrize(("units", "answer", "retire"), [
        ({}, b"container\n", None),
        ({"enabled": ["pps-enable.service"]}, b"y\n", "systemctl disable --now pps-enable.service"),
    ], ids=["no-units-a-stack-answer-waiting", "units-consent"])
    def test_ptp_only_asks_no_stack_on_a_terminal(self, tmp_path, units, answer, retire):
        # An answer waits on the terminal: asked for a stack, it would give
        # container. Only the units' consent is a question here.
        leader, follower = os.openpty()
        try:
            os.write(leader, answer)
            result, commands, src, deploy_dir = self._main(tmp_path, "--ptp-only", stdin=follower,
                                                           **units)
        finally:
            os.close(leader)
            os.close(follower)
        assert result.returncode == 0, result.stderr
        assert _asked_stacks(result.stderr) is None, result.stderr
        assert commands == self._ptp_only(src, deploy_dir, retire=retire)
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "ptp-container"

    @pytest.mark.parametrize("value", ["", "0"])
    def test_ptp_only_off_is_the_usual_deployment(self, tmp_path, value):
        result, commands, src, deploy_dir = self._main(tmp_path, env={"PTP_ONLY": value})
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir)
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "container"

    def test_usage_and_header_document_it(self, tmp_path):
        # The usage: ptp-container among --ptp's values, --ptp-only an option
        # of its own (a line of its own, as --archive and --ptp).
        result, _, _ = call(tmp_path, "main --help")
        assert result.returncode == 0, result.stderr
        assert "ptp-container" in result.stdout, result.stdout
        assert re.search(r"^\s+--ptp-only\b", result.stdout, re.MULTILINE), result.stdout
        # The header: both, and PTP_ONLY an entry of its environment
        # overrides, as PTP_STACK's.
        lines = INSTALL_DOCKER_SH.read_text().splitlines()
        header = lines[1:next(i for i, line in enumerate(lines[1:], 1)
                              if line and not line.startswith("#") and line != "set -euo pipefail")]
        for word in ("--ptp-only", "ptp-container"):
            assert word in "\n".join(header), word
        assert [line for line in header if line.startswith("#   PTP_ONLY")], header
        stack = next(line for line in header if line.startswith("#   PTP_STACK"))
        assert "ptp-container" in stack, stack

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize(("args", "drivers", "services"), [
        (["--ptp", "ptp-container"], None, ["monitoring", "ptp"]),
        (["--ptp", "ptp-container"], "adecwatts", ["monitoring", "ptp"]),
        (["--ptp-only"], None, ["ptp"]),
    ], ids=["beside-the-manifest", "beside-the-mv2-alone", "ptp-only"])
    def test_a_bare_compose_run_in_a_ptp_deployment_uses_its_files(self, tmp_path, mv2, args,
                                                                   drivers, services):
        # As TestAdecwattsOverrides' bare run, with the PTP container's file
        # (ADR 0022 s3, s4): the .env's COMPOSE_FILE names every file, the PTP
        # container's included; the stand-ins swapped for the shipped files.
        deploy_dir = tmp_path / "deploy"
        env = {"MONITORING_DOCKER_DIR": str(deploy_dir),
               **(mv2.env(drivers) if drivers else {})}
        result, _, _ = call(tmp_path, f"main {shlex.join(args)}", env)
        assert result.returncode == 0, result.stderr
        for name in [PTP_FILE, *([MV2_ALONE] if drivers else [])]:
            assert (deploy_dir / name).read_text() == stand_in(name)
            shutil.copy(DOCKER_DIR / name, deploy_dir / name)
        if "monitoring" in services:
            shutil.copy(DOCKER_DIR / "docker-compose.deploy.yml", deploy_dir / "docker-compose.yml")
        merged = _compose_config(deploy_dir)
        assert merged.returncode == 0, merged.stderr
        rendered = json.loads(merged.stdout)
        assert rendered["name"] == "monitoring"
        assert sorted(rendered["services"]) == services
        assert rendered["services"]["ptp"]["container_name"] == "monitoring-service-ptp"
        assert rendered["services"]["ptp"]["environment"] == {
            "PTP_IFACE": "eth0", "MONITORING_ROLE": "ptp"}
        if "monitoring" in services:
            monitoring = rendered["services"]["monitoring"]
            assert monitoring["environment"]["MONITORING_PTP_STACK"] == "ptp-container"
            assert bool(monitoring.get("privileged", False)) == (drivers is None)


# The verbs that stop, kill or remove a container, docker's or compose's.
CONTAINER_ENDING_VERBS = {"stop", "kill", "rm", "down", "restart", "pause"}
OLD_STACKS = ["ptp-container", "container", "host"]


def _earlier_deployment(deploy_dir: Path, old: str, name: str = "monitoring-service",
                        project: str = "monitoring", extra: tuple[str, ...] = (),
                        files: tuple[str, ...] = ()) -> list[dict]:
    """A deployment an earlier run left with the stack ``old``, its container
    ``name`` and ``project``: its manifest, ``files`` (each holding a line
    naming it) and .env (``extra`` lines after its own); ptp-container's also
    docker-compose.ptp.yml, in its COMPOSE_FILE. The containers it left
    running, Compose's service containers of ``project`` (C12): its own (the
    stack in its environment), and the PTP container (``<name>-ptp``) for
    ptp-container."""
    ptp = old == "ptp-container"
    names = ("docker-compose.yml", *files, *((PTP_FILE,) if ptp else ()))
    compose_file = ((f"COMPOSE_FILE={':'.join(names)}",) if len(names) > 1 else ())
    _old_deployment(deploy_dir, old, container=name, project=project,
                    extra=(*compose_file, *extra))
    for file in names[1:]:
        (deploy_dir / file).write_text(f"# the earlier {file}\n")
    return [container(name, project=project, service="monitoring",
                      env=[f"MONITORING_PTP_STACK={old}"]),
            *([container(f"{name}-ptp", project=project, service="ptp",
                         env=["PTP_IFACE=eth0", "MONITORING_ROLE=ptp"])] if ptp else [])]


class TestNoStackOverADeployment:
    """--ptp none over a deployment in place (docker/README.md, stack ``none``).

    The container runs none of the three; install-docker.sh neither checks nor
    retires the host's units (no ``systemctl`` call at all, even with the
    three active and enabled and STOP_HOST_PTP=1) and stops no container
    itself (no ``docker stop``/``kill``/``rm``, no compose ``down``/``stop``):
    its one ``docker compose up -d --remove-orphans -t 35`` on the same
    project and the deployment's ``docker-compose.yml`` (and the selected
    records override), never the PTP manifest, recreates the monitoring
    container and removes the former PTP container. The .env records
    ``MONITORING_PTP_STACK=none``, with no COMPOSE_FILE for the manifest
    alone. From a ptp-container deployment (its docker-compose.ptp.yml in
    the directory, its two containers running), a container one and a host
    one. Whether the old docker-compose.ptp.yml stays is not pinned (open).
    """

    def _main(self, tmp_path, *args, env=None, **kwargs):
        return TestPtpContainer()._main(tmp_path, *args, env=env, **kwargs)

    @staticmethod
    def _systemctl(tmp_path) -> list[str]:
        return [command for command in stub_calls(tmp_path) if command.split()[0] == "systemctl"]

    @staticmethod
    def _container_endings(tmp_path) -> list[str]:
        """docker calls (compose's included) that stop, kill or remove a container."""
        return [command for command in stub_calls(tmp_path)
                if command.split()[0] == "docker"
                and CONTAINER_ENDING_VERBS & set(command.split()[1:])]

    @staticmethod
    def _ups(tmp_path) -> list[str]:
        """Every docker call holding an ``up`` word, from the stubs' argv log: one
        whose output is redirected, or for another project, counts too."""
        return [command for command in stub_calls(tmp_path)
                if command.split()[0] == "docker" and "up" in command.split()]

    @pytest.mark.parametrize("stop", [None, "1"], ids=["stop-unset", "stop-host-ptp"])
    @pytest.mark.parametrize("old", OLD_STACKS)
    def test_no_unit_is_queried_or_retired(self, tmp_path, old, stop):
        deploy_dir = tmp_path / "deploy"
        containers = _earlier_deployment(deploy_dir, old)
        result, _, _, _ = self._main(
            tmp_path, "--ptp", "none", env={} if stop is None else {"STOP_HOST_PTP": stop},
            active=HOST_UNITS, enabled=HOST_UNITS, containers=containers)
        assert result.returncode == 0, result.stderr
        assert self._systemctl(tmp_path) == []
        assert self._ups(tmp_path) == [
            f"docker compose -p monitoring -f {deploy_dir}/docker-compose.yml {UP}"]

    def test_the_container_stack_on_the_same_host_does_query_them(self, tmp_path):
        # The control: the stub logs systemctl's queries and the retirement.
        containers = _earlier_deployment(tmp_path / "deploy", "ptp-container")
        result, _, _, _ = self._main(tmp_path, "--ptp", "container", env={"STOP_HOST_PTP": "1"},
                                     active=HOST_UNITS, enabled=HOST_UNITS, containers=containers)
        assert result.returncode == 0, result.stderr
        calls = self._systemctl(tmp_path)
        assert {f"systemctl is-active {unit}" for unit in HOST_UNITS} <= set(calls), calls
        assert calls[-1] == "systemctl disable --now " + " ".join(HOST_UNITS)

    @pytest.mark.parametrize("stop", [None, "1"], ids=["stop-unset", "stop-host-ptp"])
    @pytest.mark.parametrize("old", OLD_STACKS)
    def test_no_container_is_stopped_or_removed(self, tmp_path, old, stop):
        deploy_dir = tmp_path / "deploy"
        containers = _earlier_deployment(deploy_dir, old)
        result, _, _, _ = self._main(
            tmp_path, "--ptp", "none", env={} if stop is None else {"STOP_HOST_PTP": stop},
            active=HOST_UNITS, enabled=HOST_UNITS, containers=containers)
        assert result.returncode == 0, result.stderr
        # From the argv log, not the stub's table after up: up --remove-orphans
        # removes the former PTP container, which the stub does not act out.
        assert self._container_endings(tmp_path) == []
        assert self._ups(tmp_path) == [
            f"docker compose -p monitoring -f {deploy_dir}/docker-compose.yml {UP}"]

    @pytest.mark.parametrize("old", OLD_STACKS)
    def test_one_up_on_the_manifest_alone_removing_the_orphans(self, tmp_path, old):
        deploy_dir = tmp_path / "deploy"
        containers = _earlier_deployment(deploy_dir, old)
        result, commands, src, _ = self._main(tmp_path, "--ptp", "none", containers=containers)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir)
        assert self._ups(tmp_path) == [
            f"docker compose -p monitoring -f {deploy_dir}/docker-compose.yml {UP}"]
        assert not [command for command in stub_calls(tmp_path)
                    if f"{deploy_dir}/{PTP_FILE}" in command.split()]
        assert _down_hints(result.stdout) == [
            ["[INFO]", "docker", "compose", "-p", "monitoring", "-f",
             f"{deploy_dir}/docker-compose.yml", "down"]]

    @pytest.mark.parametrize("old", OLD_STACKS)
    def test_the_env_records_none_without_compose_file(self, tmp_path, old):
        deploy_dir = tmp_path / "deploy"
        containers = _earlier_deployment(deploy_dir, old)
        result, _, _, _ = self._main(tmp_path, "--ptp", "none", containers=containers)
        assert result.returncode == 0, result.stderr
        lines = (deploy_dir / ".env").read_text().splitlines()
        assert lines[0] == ENV_COMMENT
        assert sorted(lines[1:]) == sorted([*TestPtpContainer.DEFAULT_ENV,
                                            "MONITORING_PTP_STACK=none"])
        # Written before up -d: Compose read that one.
        assert _tree(tmp_path / "at-up")[".env"] == (deploy_dir / ".env").read_bytes()

    def test_the_deployment_s_own_project_and_names(self, tmp_path):
        # A test deployment beside the default one, both running theirs.
        deploy_dir = tmp_path / "deploy"
        containers = [*_earlier_deployment(deploy_dir, "ptp-container", name="mon-test",
                                           project="mon-test"),
                      *_compose_table([("monitoring-service", "running"),
                                       ("monitoring-service-ptp", "running")])]
        result, commands, src, _ = self._main(
            tmp_path, "--ptp", "none", env={"MONITORING_PROJECT": "mon-test",
                                            "MONITORING_CONTAINER": "mon-test",
                                            "STOP_HOST_PTP": "1"},
            active=HOST_UNITS, enabled=HOST_UNITS, containers=containers)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, project="mon-test")
        assert self._systemctl(tmp_path) == []
        assert self._container_endings(tmp_path) == []
        assert self._ups(tmp_path) == [
            f"docker compose -p mon-test -f {deploy_dir}/docker-compose.yml {UP}"]
        assert _env_file(deploy_dir) == {
            "COMPOSE_PROJECT_NAME": "mon-test", "MONITORING_IMAGE_NAME": "monitoring-service",
            "MONITORING_CONTAINER": "mon-test", "MONITORING_PTP_STACK": "none"}

    # The MV2 alone's earlier stacks (container is refused with it).
    @pytest.mark.parametrize("old", ["ptp-container", "host"])
    def test_with_the_mv2_alone_its_override_but_not_the_ptp_file(self, tmp_path, mv2, old):
        # The selected records override stays in up -d and COMPOSE_FILE; the
        # PTP manifest the earlier COMPOSE_FILE named does not.
        deploy_dir = tmp_path / "deploy"
        containers = _earlier_deployment(deploy_dir, old, files=(MV2_ALONE,),
                                         extra=(f"ADECWATTS_PORT={mv2.port}",))
        env = {**mv2.env("adecwatts"), "STOP_HOST_PTP": "1"}
        result, commands, _, _ = self._main(tmp_path, "--ptp", "none", env=env,
                                            active=HOST_UNITS, enabled=HOST_UNITS,
                                            containers=containers)
        assert result.returncode == 0, result.stderr
        compose = (f"docker compose -p monitoring -f {deploy_dir}/docker-compose.yml "
                   f"-f {deploy_dir}/{MV2_ALONE}")
        assert [command for command in commands if command.startswith("docker compose -p")] == [
            f"{compose} {UP} [DRIVERS=adecwatts]", f"{compose} ps [DRIVERS=adecwatts]"]
        assert self._ups(tmp_path) == [f"{compose} {UP}"]
        assert self._systemctl(tmp_path) == []
        assert self._container_endings(tmp_path) == []
        lines = (deploy_dir / ".env").read_text().splitlines()
        assert lines[0] == ENV_COMMENT
        assert sorted(lines[1:]) == sorted([
            *TestPtpContainer.DEFAULT_ENV, "MONITORING_PTP_STACK=none",
            f"COMPOSE_FILE=docker-compose.yml:{MV2_ALONE}", f"ADECWATTS_PORT={mv2.port}"])


# A root check that cannot pass: a refusal made after it exits 17, not 1.
NOT_ROOT = "require_root() { exit 17; }; "
# The MV2's refusals, today's texts (ADR 0023 keeps every MV2 installer behavior).
MV2_NEEDS_CONFIG = ("[ERROR] DRIVERS={} needs ADECWATTS_CONFIG, the host's Adecwatts TOML: "
                    "a readable file (see adecwatts/examples).")
MV2_NEEDS_PORT = ("[ERROR] DRIVERS={} needs ADECWATTS_PORT, the MV2's serial port as the TOML "
                  "names it (/dev/serial/by-id/...), present on this host.")
MV2_WITHOUT_IT = ("[ERROR] ADECWATTS_CONFIG and ADECWATTS_PORT apply with the adecwatts driver "
                  "only (DRIVERS={}).")
PTP_ONLY_MV2 = ("[ERROR] --ptp-only deploys no monitoring container: ADECWATTS_CONFIG and "
                "ADECWATTS_PORT do not apply.")


def _errors(stderr: str) -> list[str]:
    """The ``[ERROR]`` lines of ``stderr``, in order."""
    return [line for line in stderr.splitlines() if line.startswith("[ERROR]")]


@pytest.fixture
def installer_copy(tmp_path, monkeypatch) -> Path:
    """install-docker.sh copied beside the test's stubs (in tmp_path): call() sources the copy."""
    copied = tmp_path / "install-docker.sh"
    shutil.copyfile(INSTALL_DOCKER_SH, copied)
    monkeypatch.setitem(globals(), "INSTALL_DOCKER_SH", copied)
    return copied


@pytest.mark.usefixtures("installer_copy")
class TestPtpOnlyRecordsSettings:
    """--ptp-only needs no records driver's settings (maintainer).

    --ptp-only deploys no monitoring container (ADR 0022 s4). With adecwatts in
    DRIVERS, alone or beside the PPK2, and ADECWATTS_CONFIG and ADECWATTS_PORT
    unset or set but empty, it deploys the PTP container as any --ptp-only run
    does: the image built with the drivers given, docker-compose.ptp.yml alone,
    no Adecwatts file, no ADECWATTS_PORT line. A non-empty one is still refused
    before any change, as root and not. Without --ptp-only (ptp-container
    included) the MV2 still needs both.
    """

    # --ptp-only as an option or a variable.
    HOW = {"flag": (["--ptp-only"], {}), "environment": ([], {"PTP_ONLY": "1"})}

    def _main(self, tmp_path, *args, env=None, root=True, **kwargs):
        """main with docker's probe (``at-up``, its environment log); ``root``
        False: a root check that exits 17."""
        deploy_dir = tmp_path / "deploy"
        result, commands, src = call(
            tmp_path, _probe_docker(tmp_path, deploy_dir) + ("" if root else NOT_ROOT)
            + f"main {shlex.join(args)}",
            {"MONITORING_DOCKER_DIR": str(deploy_dir), **(env or {})}, **kwargs)
        return result, commands, src, deploy_dir

    @staticmethod
    def _assert_ptp_only(tmp_path, result, commands, src, deploy_dir, drivers):
        """The PTP-only deployment (TestPtpContainer's), DRIVERS ``drivers``."""
        assert result.returncode == 0, result.stderr
        assert _errors(result.stderr) == [], result.stderr
        assert "needs ADECWATTS_" not in result.stdout + result.stderr
        assert commands == TestPtpContainer._ptp_only(src, deploy_dir, drivers=drivers)
        tree = _tree(deploy_dir)
        assert tree == {".env": (deploy_dir / ".env").read_bytes(),
                        PTP_FILE: stand_in(PTP_FILE).encode()}
        assert _tree(tmp_path / "at-up") == tree
        # Its header, then exactly the PTP-only settings: no ADECWATTS_PORT.
        assert _env_file(deploy_dir) == TestPtpContainer.PTP_ONLY_ENV
        assert TestPtpContainer._env_lines(deploy_dir) == sorted(
            f"{name}={value}" for name, value in TestPtpContainer.PTP_ONLY_ENV.items())
        assert _down_hints(result.stdout) == [
            ["[INFO]", "docker", "compose", "-p", "monitoring", "-f", f"{deploy_dir}/{PTP_FILE}",
             "down"]]

    @pytest.mark.parametrize("settings", ["unset", "config-empty", "port-empty", "both-empty"])
    @pytest.mark.parametrize("how", ["flag", "environment"])
    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "adecwatts,ppk2"])
    def test_accepted_without_the_mv2_s_settings(self, tmp_path, drivers, how, settings):
        args, env = self.HOW[how]
        env = {**env, "DRIVERS": drivers}
        if settings in ("config-empty", "both-empty"):
            env["ADECWATTS_CONFIG"] = ""
        if settings in ("port-empty", "both-empty"):
            env["ADECWATTS_PORT"] = ""
        result, commands, src, deploy_dir = self._main(tmp_path, *args, env=env)
        self._assert_ptp_only(tmp_path, result, commands, src, deploy_dir, drivers)

    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp-only", "--ptp", "ptp-container"], {}), (["--ptp-only"], {"PTP_STACK": ""}),
        ([], {"PTP_ONLY": "1", "PTP_STACK": "ptp-container"}),
    ], ids=["with-ptp-option", "ptp-variable-empty", "with-ptp-variable"])
    def test_accepted_with_its_stack_named_or_empty(self, tmp_path, args, env):
        # The MV2 alone would default to none; --ptp-only's stack stays
        # ptp-container (the .env's MONITORING_PTP_STACK).
        result, commands, src, deploy_dir = self._main(tmp_path, *args,
                                                       env={**env, "DRIVERS": "adecwatts"})
        self._assert_ptp_only(tmp_path, result, commands, src, deploy_dir, "adecwatts")

    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "adecwatts,ppk2"])
    def test_no_stack_is_asked_on_a_terminal(self, tmp_path, drivers):
        # An answer waits on the terminal: asked for a stack (beside the PPK2,
        # as a usual deployment would be), it would give container.
        leader, follower = os.openpty()
        try:
            os.write(leader, b"container\n")
            result, commands, src, deploy_dir = self._main(
                tmp_path, "--ptp-only", env={"DRIVERS": drivers}, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        assert _asked_stacks(result.stderr) is None, result.stderr
        self._assert_ptp_only(tmp_path, result, commands, src, deploy_dir, drivers)

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("other", ["other-unset", "other-empty"])
    @pytest.mark.parametrize("given", ["config", "port"])
    @pytest.mark.parametrize("how", ["flag", "environment"])
    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts", "adecwatts,ppk2"])
    def test_a_non_empty_setting_alone_is_still_refused_before_any_change(
            self, tmp_path, mv2, drivers, how, given, other, root):
        # Valid values, refused because no monitoring container would use
        # them. As root over a deployment in place running the container's
        # stack (left as it was, its container not stopped), as non-root on a
        # new host (no directory made).
        args, env = self.HOW[how]
        settings = {"config": ("ADECWATTS_CONFIG", str(mv2.toml)),
                    "port": ("ADECWATTS_PORT", str(mv2.port))}
        name, value = settings[given]
        env = {**env, "DRIVERS": drivers, name: value}
        if other == "other-empty":
            env[settings["port" if given == "config" else "config"][0]] = ""
        deploy_dir = tmp_path / "deploy"
        before = _old_deployment(deploy_dir, "container") if root else None
        result, commands, _, _ = self._main(tmp_path, *args, env=env, root=root,
                                            containers=_compose_table([("monitoring-service", "running")]))
        TestPtpContainer._refused(tmp_path, result, commands, deploy_dir, before)
        assert _errors(result.stderr) == [PTP_ONLY_MV2]

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("missing", ["both", "port"])
    @pytest.mark.parametrize(("args", "env"), [
        ([], {}), ([], {"PTP_ONLY": ""}), ([], {"PTP_ONLY": "0"}), ([], {"PTP_ONLY": "true"}),
        (["--ptp", "ptp-container"], {}), ([], {"PTP_STACK": "ptp-container"}),
    ], ids=["unset", "ptp-only-empty", "ptp-only-zero", "ptp-only-true", "ptp-container-option",
            "ptp-container-variable"])
    @pytest.mark.parametrize("drivers", ["adecwatts", "ppk2,adecwatts"])
    def test_without_ptp_only_the_mv2_still_needs_its_settings(self, tmp_path, mv2, drivers,
                                                               args, env, missing, root):
        # The PTP container beside the monitoring container is not
        # --ptp-only: the MV2's container needs its TOML, then its port. Nor
        # is PTP_ONLY other than 1 ("set to 1", the header): the usual
        # deployment, as for "" and 0, never a monitoring container without
        # the MV2's settings.
        env = {**env, "DRIVERS": drivers}
        if missing == "port":
            env["ADECWATTS_CONFIG"] = str(mv2.toml)
        result, commands, _, deploy_dir = self._main(tmp_path, *args, env=env, root=root)
        TestPtpContainer._refused(tmp_path, result, commands, deploy_dir)
        expected = MV2_NEEDS_CONFIG if missing == "both" else MV2_NEEDS_PORT
        assert _errors(result.stderr) == [expected.format(drivers)]


# ------------------------------------------------------ the MCP39F511N ----

# Its two overrides, as the MV2's: records drivers only, beside a samples driver.
MCP39F_ALONE = "docker-compose.mcp39f.yml"
MCP39F_BESIDE = "docker-compose.mcp39f-privileged.yml"
# Its refusals ({} is DRIVERS), and the unprivileged container's ({} names the
# records drivers: "adecwatts driver" is today's MV2 text).
MCP39F_WITHOUT_IT = ("[ERROR] MCP39F_CONFIG and MCP39F_PORT apply with the mcp39f driver only "
                     "(DRIVERS={}).")
MCP39F_NEEDS_CONFIG = ("[ERROR] DRIVERS={} needs MCP39F_CONFIG, the host's MCP39F TOML: "
                       "a readable file (see mcp39f/examples).")
MCP39F_NEEDS_PORT = ("[ERROR] DRIVERS={} needs MCP39F_PORT, the meter's serial port as the TOML "
                     "names it (/dev/serial/by-id/...), present on this host.")
PTP_ONLY_MCP39F = ("[ERROR] --ptp-only deploys no monitoring container: MCP39F_CONFIG and "
                   "MCP39F_PORT do not apply.")
UNPRIVILEGED_STACK = ("[ERROR] With the {} alone the container runs unprivileged and cannot run "
                      "the PPS/PTP stack: choose host, ptp-container or none.")
BOTH_RECORDS_DRIVERS = "adecwatts and mcp39f drivers"


@dataclass
class Meter:
    """The host's MCP39F TOML and the meter's port, as a test host has them."""

    toml: Path
    content: bytes
    port: Path

    def env(self, drivers: str) -> dict[str, str]:
        return {"DRIVERS": drivers, "MCP39F_CONFIG": str(self.toml),
                "MCP39F_PORT": str(self.port)}


@pytest.fixture
def meter(tmp_path) -> Meter:
    """A readable TOML (not the MV2's), and a by-id-like link to /dev/null, a
    character device; apart from ``mv2``'s files, so that a test can take both."""
    assert stat.S_ISCHR(os.stat("/dev/null").st_mode)
    toml = tmp_path / "meter-host" / "mcp39f.toml"
    toml.parent.mkdir()
    content = b'# the bench\'s MCP39F511N\n[device]\nport = "/dev/serial/by-id/usb-mcp2221"\n'
    toml.write_bytes(content)
    port = (tmp_path / "meter-serial" / "by-id"
            / "usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00")
    port.parent.mkdir(parents=True)
    port.symlink_to("/dev/null")
    return Meter(toml, content, port)


def _records_env(drivers: str, mv2: Mv2, meter: Meter) -> dict[str, str]:
    """DRIVERS and the (valid) settings of each records driver it names."""
    names = drivers.split(",")
    return {"DRIVERS": drivers,
            **({"ADECWATTS_CONFIG": str(mv2.toml), "ADECWATTS_PORT": str(mv2.port)}
               if "adecwatts" in names else {}),
            **({"MCP39F_CONFIG": str(meter.toml), "MCP39F_PORT": str(meter.port)}
               if "mcp39f" in names else {})}


@pytest.mark.usefixtures("installer_copy")
class TestMcp39f:
    """DRIVERS with mcp39f: its TOML and port, and its compose override, as the MV2's.

    MCP39F_CONFIG (a readable file, deployed as mcp39f.toml) and MCP39F_PORT (a
    character device, kept as given) are required with mcp39f, refused without
    it (set but empty: unset), refused by --ptp-only, which needs none; every
    refusal before the root check and any change. Records drivers only
    (adecwatts, mcp39f) deploy the unprivileged overrides (the stack none by
    default and never asked, container refused); beside a samples driver, the
    privileged ones. COMPOSE_FILE: the manifest, the MV2's override, the
    MCP39F's, the PTP container's; MCP39F_PORT the .env's last line.
    """

    def _main(self, tmp_path, *args, env=None, root=True, deploy_dir=None, **kwargs):
        """main with docker's probe (``at-up``, its environment log); ``root``
        False: a root check that exits 17."""
        deploy_dir = deploy_dir or tmp_path / "deploy"
        result, commands, src = call(
            tmp_path, _probe_docker(tmp_path, deploy_dir) + ("" if root else NOT_ROOT)
            + f"main {shlex.join(args)}",
            {"MONITORING_DOCKER_DIR": str(deploy_dir), **(env or {})}, **kwargs)
        return result, commands, src, deploy_dir

    def _refused_main(self, tmp_path, *args, env, root):
        """main refused before any change: as root over a deployment in place
        running the container's stack (left as it was, its container not
        stopped), as non-root (a root check exiting 17) on a new host."""
        deploy_dir = tmp_path / "deploy"
        before = _old_deployment(deploy_dir, "container") if root else None
        result, commands, _, _ = self._main(tmp_path, *args, env=env, root=root,
                                            containers=_compose_table([("monitoring-service", "running")]))
        TestPtpContainer._refused(tmp_path, result, commands, deploy_dir, before)
        return result

    @staticmethod
    def _assert_deployed(tmp_path, result, commands, src, deploy_dir, meter, override, stack,
                         drivers, mv2=None, mv2_override=None, ptp=False):
        """Deployed with the MCP39F's ``override`` (after ``mv2_override`` with
        ``mv2``; the PTP container's file last with ``ptp``), nothing else run."""
        assert result.returncode == 0, result.stderr
        assert _errors(result.stderr) == [], result.stderr
        names = ["docker-compose.yml", *([mv2_override] if mv2 else []), override,
                 *([PTP_FILE] if ptp else [])]
        files = [word for name in names for word in ("-f", f"{deploy_dir}/{name}")]
        compose = f"docker compose -p monitoring {' '.join(files)}"
        # Cloned with the drivers' submodules, built with DRIVERS as given,
        # started: nothing else (no unit retired, no container stopped).
        assert commands[0] == f"git clone {REPO_URL} {src}"
        fetch, _, fetched = commands[1].partition(" -- ")
        assert fetch == f"git -C {src} submodule update --init --recursive"
        wanted = [DRIVERS[driver].package for driver in drivers.split(",")]
        if len(set(wanted)) == len(wanted):
            assert fetched.split() == wanted
        else:
            assert set(fetched.split()) == set(wanted)
        assert commands[2:] == [
            f"docker compose -f {src}/docker/docker-compose.yml build [DRIVERS={drivers}]",
            f"{compose} {UP} [DRIVERS={drivers}]",
            f"{compose} ps [DRIVERS={drivers}]"]
        lines = (deploy_dir / ".env").read_text().splitlines()
        assert lines[0] == ENV_COMMENT
        # MCP39F_PORT as given, last (after ADECWATTS_PORT with the MV2).
        assert lines[-1] == f"MCP39F_PORT={meter.port}"
        assert sorted(lines[1:]) == sorted([
            "COMPOSE_PROJECT_NAME=monitoring", "MONITORING_IMAGE_NAME=monitoring-service",
            "MONITORING_CONTAINER=monitoring-service", f"MONITORING_PTP_STACK={stack}",
            f"COMPOSE_FILE={':'.join(names)}",
            *([f"ADECWATTS_PORT={mv2.port}"] if mv2 else []), f"MCP39F_PORT={meter.port}"])
        tree = _tree(deploy_dir)
        # The overrides under their own names, each TOML's content (a copy).
        assert tree == {
            ".env": (deploy_dir / ".env").read_bytes(),
            "docker-compose.yml": stand_in("docker-compose.deploy.yml").encode(),
            override: stand_in(override).encode(), "mcp39f.toml": meter.content,
            **({mv2_override: stand_in(mv2_override).encode(), "adecwatts.toml": mv2.content}
               if mv2 else {}),
            **({PTP_FILE: stand_in(PTP_FILE).encode()} if ptp else {})}
        assert _tree(tmp_path / "at-up") == tree
        # In compose's environment as given: it interpolates the override.
        assert _ports_seen(tmp_path, "MCP39F_PORT") == {"up": str(meter.port),
                                                        "ps": str(meter.port)}
        if mv2:
            assert _ports_seen(tmp_path) == {"up": str(mv2.port), "ps": str(mv2.port)}
        assert _down_hints(result.stdout) == [["[INFO]", *compose.split(), "down"]]

    # ---- without mcp39f

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("given", ["config", "port", "both"])
    @pytest.mark.parametrize("drivers", [None, "", "ppk2", "picoscope", "ppk2,picoscope",
                                         "adecwatts", "ppk2,adecwatts"],
                             ids=["default", "empty", "ppk2", "picoscope", "ppk2-picoscope",
                                  "mv2", "mv2-beside"])
    def test_its_settings_without_the_driver_are_refused_before_any_change(
            self, tmp_path, mv2, meter, drivers, given, root):
        # Valid settings, refused for the driver they lack (the MV2's own
        # settings given with it, the default and empty DRIVERS the PPK2's).
        env = {} if drivers is None else _records_env(drivers, mv2, meter)
        if given in ("config", "both"):
            env["MCP39F_CONFIG"] = str(meter.toml)
        if given in ("port", "both"):
            env["MCP39F_PORT"] = str(meter.port)
        result = self._refused_main(tmp_path, env=env, root=root)
        assert _errors(result.stderr) == [MCP39F_WITHOUT_IT.format(drivers or "ppk2")]

    @pytest.mark.parametrize("empty", ["config", "port", "both"])
    @pytest.mark.parametrize("drivers", [None, "ppk2", "adecwatts", "ppk2,adecwatts"],
                             ids=["default", "ppk2", "mv2", "mv2-beside"])
    def test_without_it_a_setting_set_but_empty_counts_as_unset(self, tmp_path, mv2, meter,
                                                                drivers, empty):
        # No effect at all: the deployment without them, the MV2's included.
        env = {} if drivers is None else _records_env(drivers, mv2, meter)
        env.update({name: "" for name in {"config": ["MCP39F_CONFIG"], "port": ["MCP39F_PORT"],
                                          "both": ["MCP39F_CONFIG", "MCP39F_PORT"]}[empty]})
        result, commands, src, deploy_dir = self._main(tmp_path, env=env)
        assert result.returncode == 0, result.stderr
        assert "mcp39f" not in result.stderr.lower()
        if drivers in (None, "ppk2"):
            assert commands == _deploy(tmp_path, src, deploy_dir)
            assert (deploy_dir / ".env").read_text() == "\n".join([
                ENV_COMMENT, "COMPOSE_PROJECT_NAME=monitoring",
                "MONITORING_IMAGE_NAME=monitoring-service",
                "MONITORING_CONTAINER=monitoring-service", "MONITORING_PTP_STACK=container", ""])
            assert _tree(deploy_dir) == {
                ".env": (deploy_dir / ".env").read_bytes(),
                "docker-compose.yml": stand_in("docker-compose.deploy.yml").encode()}
            assert _down_hints(result.stdout) == [
                ["[INFO]", "docker", "compose", "-p", "monitoring", "-f",
                 f"{deploy_dir}/docker-compose.yml", "down"]]
        else:
            alone = drivers == "adecwatts"
            TestAdecwatts()._assert_deployed(
                tmp_path, result, commands, deploy_dir, mv2, MV2_ALONE if alone else MV2_BESIDE,
                "none" if alone else "container", drivers)

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("given", ["config", "port", "both"])
    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f"])
    def test_the_mv2_s_settings_without_its_driver_are_refused_beside_it(
            self, tmp_path, mv2, meter, drivers, given, root):
        # The MCP39F configured, the MV2's settings stray: the MV2's refusal.
        env = meter.env(drivers)
        if given in ("config", "both"):
            env["ADECWATTS_CONFIG"] = str(mv2.toml)
        if given in ("port", "both"):
            env["ADECWATTS_PORT"] = str(mv2.port)
        result = self._refused_main(tmp_path, env=env, root=root)
        assert _errors(result.stderr) == [MV2_WITHOUT_IT.format(drivers)]

    @pytest.mark.parametrize("empty", ["config", "port", "both"])
    @pytest.mark.parametrize(("drivers", "override", "stack"), [
        ("mcp39f", MCP39F_ALONE, "none"), ("ppk2,mcp39f", MCP39F_BESIDE, "container"),
    ], ids=["alone", "beside-ppk2"])
    def test_the_mv2_s_settings_set_but_empty_count_as_unset(self, tmp_path, meter, drivers,
                                                             override, stack, empty):
        env = meter.env(drivers)
        env.update({name: "" for name in {"config": ["ADECWATTS_CONFIG"],
                                          "port": ["ADECWATTS_PORT"],
                                          "both": ["ADECWATTS_CONFIG", "ADECWATTS_PORT"]}[empty]})
        result, commands, src, deploy_dir = self._main(tmp_path, env=env)
        self._assert_deployed(tmp_path, result, commands, src, deploy_dir, meter, override, stack,
                              drivers)
        assert "adecwatts" not in result.stderr.lower()

    # ---- with mcp39f: its settings

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("config", [
        "unset", "empty", "directory", "directory-with-a-space", "missing",
        pytest.param("unreadable", marks=pytest.mark.skipif(
            os.geteuid() == 0, reason="root reads a file whatever its mode")),
    ])
    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f", "adecwatts,mcp39f"])
    def test_a_config_that_is_not_a_readable_file_is_refused_before_any_change(
            self, tmp_path, mv2, meter, drivers, config, root):
        # The port is fine (and the MV2's settings with it): the refusal names
        # the MCP39F's TOML only.
        env = _records_env(drivers, mv2, meter)
        if config == "unset":
            del env["MCP39F_CONFIG"]
        elif config == "empty":
            env["MCP39F_CONFIG"] = ""
        elif config == "directory":
            env["MCP39F_CONFIG"] = str(meter.toml.parent)
        elif config == "directory-with-a-space":
            # One word: a test word-split would pass it.
            (tmp_path / "my meters").mkdir()
            env["MCP39F_CONFIG"] = str(tmp_path / "my meters")
        elif config == "missing":
            env["MCP39F_CONFIG"] = str(meter.toml.parent / "missing.toml")
        else:
            meter.toml.chmod(0)
        result = self._refused_main(tmp_path, env=env, root=root)
        assert _errors(result.stderr) == [MCP39F_NEEDS_CONFIG.format(drivers)]

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("port", ["unset", "empty", "missing", "regular-file", "directory",
                                      "link-to-a-file", "dangling-link"])
    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f", "adecwatts,mcp39f"])
    def test_a_port_that_is_not_a_character_device_is_refused_before_any_change(
            self, tmp_path, mv2, meter, drivers, port, root):
        env = _records_env(drivers, mv2, meter)
        regular = tmp_path / "ttyACM-file"
        regular.write_text("not a device\n")
        by_id = meter.port.parent
        values = {"empty": "", "missing": str(by_id / "usb-unplugged-if00"),
                  "regular-file": str(regular), "directory": str(by_id)}
        if port == "link-to-a-file":
            (by_id / "usb-file-link").symlink_to(regular)
            values[port] = str(by_id / "usb-file-link")
        elif port == "dangling-link":
            (by_id / "usb-gone").symlink_to(tmp_path / "ttyACM-gone")
            values[port] = str(by_id / "usb-gone")
        if port == "unset":
            del env["MCP39F_PORT"]
        else:
            env["MCP39F_PORT"] = values[port]
        result = self._refused_main(tmp_path, env=env, root=root)
        assert _errors(result.stderr) == [MCP39F_NEEDS_PORT.format(drivers)]

    @pytest.mark.parametrize("given", ["unset", "empty", "both-wrong"])
    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f", "mcp39f,ppk2"])
    def test_its_config_is_checked_before_its_port(self, tmp_path, meter, drivers, given):
        env = {"DRIVERS": drivers}
        if given == "empty":
            env.update(MCP39F_CONFIG="", MCP39F_PORT="")
        elif given == "both-wrong":
            regular = tmp_path / "ttyACM-file"
            regular.write_text("not a device\n")
            env.update(MCP39F_CONFIG=str(meter.toml.parent), MCP39F_PORT=str(regular))
        result = self._refused_main(tmp_path, env=env, root=False)
        assert _errors(result.stderr) == [MCP39F_NEEDS_CONFIG.format(drivers)]

    @pytest.mark.parametrize("mv2_missing", ["config", "port"])
    @pytest.mark.parametrize("drivers", ["adecwatts,mcp39f", "mcp39f,adecwatts",
                                         "mcp39f,ppk2,adecwatts"])
    def test_with_the_mv2_its_checks_come_first(self, tmp_path, mv2, drivers, mv2_missing):
        # The MCP39F's settings missing too, whatever DRIVERS' order.
        env = {"DRIVERS": drivers}
        if mv2_missing == "port":
            env["ADECWATTS_CONFIG"] = str(mv2.toml)
        result = self._refused_main(tmp_path, env=env, root=False)
        expected = MV2_NEEDS_CONFIG if mv2_missing == "config" else MV2_NEEDS_PORT
        assert _errors(result.stderr) == [expected.format(drivers)]

    @pytest.mark.parametrize(("drivers", "given", "expected"), [
        # The MV2's settings without its driver, the MCP39F's missing (or its
        # port): the MV2's refusal.
        ("mcp39f", ("ADECWATTS_CONFIG",), MV2_WITHOUT_IT),
        ("ppk2,mcp39f", ("ADECWATTS_PORT",), MV2_WITHOUT_IT),
        ("mcp39f", ("ADECWATTS_CONFIG", "MCP39F_CONFIG"), MV2_WITHOUT_IT),
        # The MCP39F's settings without its driver, the MV2's missing (or its
        # port): the MV2's refusal too.
        ("adecwatts", ("MCP39F_CONFIG",), MV2_NEEDS_CONFIG),
        ("ppk2,adecwatts", ("MCP39F_PORT",), MV2_NEEDS_CONFIG),
        ("adecwatts", ("ADECWATTS_CONFIG", "MCP39F_PORT"), MV2_NEEDS_PORT),
    ], ids=["mv2-stray-meter-missing", "mv2-stray-beside-meter-missing",
            "mv2-stray-meter-port-missing", "meter-stray-mv2-missing",
            "meter-stray-beside-mv2-missing", "meter-stray-mv2-port-missing"])
    def test_with_the_mv2_its_checks_come_first_stray_settings_included(
            self, tmp_path, mv2, meter, drivers, given, expected):
        # A setting given without its driver is one of that driver's checks:
        # the MV2's, refused or required, come before the MCP39F's.
        values = {"ADECWATTS_CONFIG": str(mv2.toml), "ADECWATTS_PORT": str(mv2.port),
                  "MCP39F_CONFIG": str(meter.toml), "MCP39F_PORT": str(meter.port)}
        env = {"DRIVERS": drivers, **{name: values[name] for name in given}}
        result = self._refused_main(tmp_path, env=env, root=False)
        assert _errors(result.stderr) == [expected.format(drivers)]

    @pytest.mark.parametrize("device", ["character-device", "link-to-it", "relative-link",
                                        "through-a-linked-directory"])
    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f"])
    def test_the_port_is_a_character_device_or_a_link_to_one_kept_as_given(
            self, tmp_path, meter, drivers, device):
        # Never resolved: the container maps it at the same path, as the TOML
        # names it (a by-id link, relative as udev makes it, or reached
        # through a linked directory).
        if device == "character-device":
            meter.port = Path("/dev/null")
        elif device == "relative-link":
            dev = tmp_path / "dev"
            (dev / "serial" / "by-id").mkdir(parents=True)
            (dev / "ttyACM0").symlink_to("/dev/null")
            meter.port = dev / "serial" / "by-id" / meter.port.name
            meter.port.symlink_to("../../ttyACM0")
        elif device == "through-a-linked-directory":
            (tmp_path / "serial-alias").symlink_to(meter.port.parent.parent)
            meter.port = tmp_path / "serial-alias" / "by-id" / meter.port.name
        result, _, _, deploy_dir = self._main(tmp_path, env=meter.env(drivers))
        assert result.returncode == 0, result.stderr
        assert (deploy_dir / ".env").read_text().splitlines()[-1] == f"MCP39F_PORT={meter.port}"
        assert _ports_seen(tmp_path, "MCP39F_PORT") == {"up": str(meter.port),
                                                        "ps": str(meter.port)}

    def test_a_toml_path_with_a_space_is_copied(self, tmp_path, meter):
        spaced = tmp_path / "my meter" / "mcp39f bench.toml"
        spaced.parent.mkdir()
        shutil.copy(meter.toml, spaced)
        meter.toml = spaced
        result, commands, src, deploy_dir = self._main(tmp_path, env=meter.env("mcp39f"))
        self._assert_deployed(tmp_path, result, commands, src, deploy_dir, meter, MCP39F_ALONE,
                              "none", "mcp39f")

    @pytest.mark.parametrize("link", ["absolute", "relative"])
    @pytest.mark.parametrize(("drivers", "override", "mv2_override", "stack"), [
        ("mcp39f", MCP39F_ALONE, None, "none"),
        ("adecwatts,mcp39f", MCP39F_ALONE, MV2_ALONE, "none"),
        ("ppk2,adecwatts,mcp39f", MCP39F_BESIDE, MV2_BESIDE, "container"),
    ], ids=["alone", "records", "beside"])
    def test_a_toml_given_through_a_link_is_deployed_as_a_copy(
            self, tmp_path, mv2, meter, drivers, override, mv2_override, stack, link):
        # A readable file reached through a link (a host keeping
        # /etc/monitoring/<name>.toml pointing at its bench's TOML): each
        # <driver>.toml beside the manifest holds the TOML's content, a file
        # of its own (a copy of the link would follow its target, or dangle
        # there once relative), as for a TOML given directly.
        links = tmp_path / "etc-monitoring"
        links.mkdir()
        for holder in (meter, mv2):
            link_path = links / holder.toml.name
            link_path.symlink_to(holder.toml if link == "absolute"
                                 else os.path.relpath(holder.toml, links))
            assert link_path.is_symlink() and link_path.read_bytes() == holder.content
            holder.toml = link_path
        result, commands, src, deploy_dir = self._main(tmp_path,
                                                       env=_records_env(drivers, mv2, meter))
        self._assert_deployed(tmp_path, result, commands, src, deploy_dir, meter, override, stack,
                              drivers, mv2=mv2 if mv2_override else None,
                              mv2_override=mv2_override)

    # ---- --ptp-only: none of its settings

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("given", ["config", "port", "config-port-empty",
                                       "port-config-empty"])
    @pytest.mark.parametrize("how", ["flag", "environment"])
    @pytest.mark.parametrize("drivers", [None, "mcp39f", "ppk2,mcp39f", "adecwatts,mcp39f"],
                             ids=["default", "mcp39f", "ppk2-mcp39f", "adecwatts-mcp39f"])
    def test_ptp_only_refuses_a_non_empty_setting_before_any_change(
            self, tmp_path, meter, drivers, how, given, root):
        args, env = TestPtpOnlyRecordsSettings.HOW[how]
        env = {**env, **({} if drivers is None else {"DRIVERS": drivers})}
        if given.startswith("config"):
            env["MCP39F_CONFIG"] = str(meter.toml)
        else:
            env["MCP39F_PORT"] = str(meter.port)
        if given == "config-port-empty":
            env["MCP39F_PORT"] = ""
        elif given == "port-config-empty":
            env["MCP39F_CONFIG"] = ""
        result = self._refused_main(tmp_path, *args, env=env, root=root)
        assert _errors(result.stderr) == [PTP_ONLY_MCP39F]

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("given", [
        ("ADECWATTS_CONFIG", "MCP39F_CONFIG"), ("ADECWATTS_PORT", "MCP39F_CONFIG"),
        ("ADECWATTS_CONFIG", "MCP39F_PORT"),
        ("ADECWATTS_CONFIG", "ADECWATTS_PORT", "MCP39F_CONFIG", "MCP39F_PORT"),
    ], ids=["configs", "mv2-port-meter-config", "mv2-config-meter-port", "all-four"])
    @pytest.mark.parametrize("how", ["flag", "environment"])
    @pytest.mark.parametrize("drivers", [None, "adecwatts,mcp39f", "mcp39f,adecwatts"],
                             ids=["default", "mv2-first", "mcp39f-first"])
    def test_ptp_only_refuses_the_mv2_s_settings_first(self, tmp_path, mv2, meter, drivers, how,
                                                       given, root):
        # Both drivers' settings given (valid ones): the MV2's checks come
        # before the MCP39F's, whatever DRIVERS' order, so its refusal alone.
        args, env = TestPtpOnlyRecordsSettings.HOW[how]
        env = {**env, **({} if drivers is None else {"DRIVERS": drivers})}
        values = {"ADECWATTS_CONFIG": str(mv2.toml), "ADECWATTS_PORT": str(mv2.port),
                  "MCP39F_CONFIG": str(meter.toml), "MCP39F_PORT": str(meter.port)}
        env.update({name: values[name] for name in given})
        result = self._refused_main(tmp_path, *args, env=env, root=root)
        assert _errors(result.stderr) == [PTP_ONLY_MV2]

    @pytest.mark.parametrize("settings", ["unset", "config-empty", "port-empty", "all-empty"])
    @pytest.mark.parametrize("how", ["flag", "environment"])
    @pytest.mark.parametrize("drivers", [None, "mcp39f", "ppk2,mcp39f", "mcp39f,ppk2",
                                         "adecwatts,mcp39f", "mcp39f,adecwatts"],
                             ids=["default", "mcp39f", "ppk2-mcp39f", "mcp39f-ppk2",
                                  "adecwatts-mcp39f", "mcp39f-adecwatts"])
    def test_ptp_only_needs_none_of_its_settings(self, tmp_path, drivers, how, settings):
        # all-empty: the MV2's two settings set but empty as well.
        args, env = TestPtpOnlyRecordsSettings.HOW[how]
        env = {**env, **({} if drivers is None else {"DRIVERS": drivers})}
        if settings in ("config-empty", "all-empty"):
            env["MCP39F_CONFIG"] = ""
        if settings in ("port-empty", "all-empty"):
            env["MCP39F_PORT"] = ""
        if settings == "all-empty":
            env.update(ADECWATTS_CONFIG="", ADECWATTS_PORT="")
        result, commands, src, deploy_dir = self._main(tmp_path, *args, env=env)
        TestPtpOnlyRecordsSettings._assert_ptp_only(tmp_path, result, commands, src, deploy_dir,
                                                    drivers or "ppk2")
        assert "MCP39F" not in (deploy_dir / ".env").read_text()

    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f", "ppk2,mcp39f"])
    def test_ptp_only_over_the_container_s_stack_stops_it_before_up(self, tmp_path, drivers):
        # --ptp-only implies ptp-container, and so its rule (ADR 0022 s4).
        _old_deployment(tmp_path / "deploy", "container")
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp-only", env={"DRIVERS": drivers},
            containers=_compose_table([("monitoring-service", "running")]))
        assert result.returncode == 0, result.stderr
        assert commands == TestPtpContainer._ptp_only(
            src, deploy_dir, stop=_stop_by_id("monitoring-service", drivers),
            drivers=drivers)
        assert _env_file(deploy_dir) == TestPtpContainer.PTP_ONLY_ENV

    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f"])
    def test_ptp_only_refuses_units_in_use_without_consent(self, tmp_path, drivers):
        result, commands, _, deploy_dir = self._main(tmp_path, "--ptp-only",
                                                     env={"DRIVERS": drivers},
                                                     enabled=["phc2sys-client.service"])
        TestPtpContainer._refused(tmp_path, result, commands, deploy_dir)
        assert "STOP_HOST_PTP=1" in result.stderr

    # ---- records drivers only

    @pytest.mark.parametrize(("drivers", "mv2_override"), [
        ("mcp39f", None), ("mcp39f,mcp39f", None), ("adecwatts,mcp39f", MV2_ALONE),
        ("mcp39f,adecwatts", MV2_ALONE)], ids=["mcp39f", "twice", "mv2-first", "mv2-after"])
    def test_records_drivers_only_deploy_the_unprivileged_overrides(self, tmp_path, mv2, meter,
                                                                    drivers, mv2_override):
        result, commands, src, deploy_dir = self._main(tmp_path,
                                                       env=_records_env(drivers, mv2, meter))
        self._assert_deployed(tmp_path, result, commands, src, deploy_dir, meter, MCP39F_ALONE,
                              "none", drivers, mv2=mv2 if mv2_override else None,
                              mv2_override=mv2_override)

    @pytest.mark.parametrize(("args", "env", "stack"), [
        ([], {}, "none"), ([], {"PTP_STACK": ""}, "none"), (["--ptp", "none"], {}, "none"),
        ([], {"PTP_STACK": "none"}, "none"), (["--ptp", "host"], {}, "host"),
        (["--ptp=host"], {}, "host"), ([], {"PTP_STACK": "host"}, "host"),
    ], ids=["unset", "empty", "option-none", "env-none", "option-host", "option-equals-host",
            "env-host"])
    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f", "mcp39f,adecwatts"])
    def test_records_drivers_only_run_no_stack_by_default_or_the_hosts(
            self, tmp_path, mv2, meter, drivers, args, env, stack):
        # The host's three units active and enabled, no terminal: none and
        # host deploy beside them, neither refused nor retired.
        result, commands, src, deploy_dir = self._main(
            tmp_path, *args, env={**_records_env(drivers, mv2, meter), **env},
            active=HOST_UNITS, enabled=HOST_UNITS)
        self._assert_deployed(tmp_path, result, commands, src, deploy_dir, meter, MCP39F_ALONE,
                              stack, drivers, mv2=mv2 if "adecwatts" in drivers else None,
                              mv2_override=MV2_ALONE)

    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp", "ptp-container"], {}), ([], {"PTP_STACK": "ptp-container"}),
    ], ids=["option", "environment"])
    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f", "mcp39f,adecwatts"])
    def test_records_drivers_only_accept_the_ptp_container(self, tmp_path, mv2, meter, drivers,
                                                           args, env):
        result, commands, src, deploy_dir = self._main(
            tmp_path, *args, env={**_records_env(drivers, mv2, meter), **env})
        self._assert_deployed(tmp_path, result, commands, src, deploy_dir, meter, MCP39F_ALONE,
                              "ptp-container", drivers,
                              mv2=mv2 if "adecwatts" in drivers else None,
                              mv2_override=MV2_ALONE, ptp=True)

    def test_the_mcp39f_alone_with_the_ptp_container_refuses_units_in_use_without_consent(
            self, tmp_path, meter):
        result, commands, _, deploy_dir = self._main(tmp_path, "--ptp", "ptp-container",
                                                     env=meter.env("mcp39f"),
                                                     enabled=["pps-enable.service"])
        TestPtpContainer._refused(tmp_path, result, commands, deploy_dir)
        assert "STOP_HOST_PTP=1" in result.stderr

    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f", "mcp39f,adecwatts"])
    def test_records_drivers_only_ask_no_stack_on_a_terminal(self, tmp_path, mv2, meter, drivers):
        # An answer waits on the terminal: asked, it would give host.
        leader, follower = os.openpty()
        try:
            os.write(leader, b"host\n")
            result, _, _, deploy_dir = self._main(tmp_path, env=_records_env(drivers, mv2, meter),
                                                  active=HOST_UNITS, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        assert result.returncode == 0, result.stderr
        assert _asked_stacks(result.stderr) is None, result.stderr
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "none"

    @pytest.mark.parametrize("args", [["--ptp", "host"], ["--ptp=host"]])
    @pytest.mark.parametrize("active", [[], HOST_UNITS[:2]], ids=["none-active", "two-active"])
    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f", "mcp39f,adecwatts"])
    def test_records_drivers_only_keep_the_host_stack_s_check(self, tmp_path, mv2, meter,
                                                              drivers, active, args):
        result, commands, _, deploy_dir = self._main(
            tmp_path, *args, env=_records_env(drivers, mv2, meter), active=active)
        TestPtpContainer._refused(tmp_path, result, commands, deploy_dir)
        assert "not active: " in result.stderr
        assert "install.sh --ptp host" in result.stderr

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp", "container"], {}), (["--ptp=container"], {}), ([], {"PTP_STACK": "container"}),
    ], ids=["option", "option-equals", "environment"])
    @pytest.mark.parametrize(("drivers", "label"), [
        ("mcp39f", "mcp39f driver"), ("mcp39f,mcp39f", "mcp39f driver"),
        ("adecwatts,mcp39f", BOTH_RECORDS_DRIVERS), ("mcp39f,adecwatts", BOTH_RECORDS_DRIVERS),
        ("mcp39f,adecwatts,mcp39f", BOTH_RECORDS_DRIVERS),
        # The MV2 alone, today's text byte for byte.
        ("adecwatts", "adecwatts driver"), ("adecwatts,adecwatts", "adecwatts driver"),
    ], ids=["mcp39f", "mcp39f-twice", "mv2-first", "mv2-after", "mv2-between", "mv2",
            "mv2-twice"])
    def test_records_drivers_only_refuse_the_container_stack_before_any_change(
            self, tmp_path, mv2, meter, drivers, label, args, env, root):
        result = self._refused_main(tmp_path, *args, env={**_records_env(drivers, mv2, meter),
                                                          **env}, root=root)
        assert _errors(result.stderr) == [UNPRIVILEGED_STACK.format(label)]

    @pytest.mark.parametrize("stack", ["container", "host"])
    @pytest.mark.parametrize(("drivers", "missing", "expected"), [
        ("mcp39f", "MCP39F_CONFIG", MCP39F_NEEDS_CONFIG),
        ("mcp39f", "MCP39F_PORT", MCP39F_NEEDS_PORT),
        ("adecwatts,mcp39f", "MCP39F_CONFIG", MCP39F_NEEDS_CONFIG),
        ("mcp39f,adecwatts", "ADECWATTS_PORT", MV2_NEEDS_PORT),
    ], ids=["mcp39f-config", "mcp39f-port", "both-mcp39f-config", "both-mv2-port"])
    def test_their_settings_are_checked_before_the_stack(self, tmp_path, mv2, meter, drivers,
                                                         missing, expected, stack):
        # container (refused for them) and host (its units inactive): the
        # missing setting is what refuses.
        env = _records_env(drivers, mv2, meter)
        del env[missing]
        result = self._refused_main(tmp_path, "--ptp", stack, env=env, root=False)
        assert _errors(result.stderr) == [expected.format(drivers)]

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize(("drivers", "stray", "expected"), [
        ("adecwatts", "MCP39F_CONFIG", MCP39F_WITHOUT_IT),
        ("adecwatts", "MCP39F_PORT", MCP39F_WITHOUT_IT),
        ("mcp39f", "ADECWATTS_CONFIG", MV2_WITHOUT_IT),
        ("mcp39f", "ADECWATTS_PORT", MV2_WITHOUT_IT),
    ], ids=["mv2-meter-config", "mv2-meter-port", "meter-mv2-config", "meter-mv2-port"])
    def test_a_stray_setting_is_refused_before_the_stack(self, tmp_path, mv2, meter, drivers,
                                                         stray, expected, root):
        # A records driver alone, configured, with container (refused for it)
        # and the other driver's setting given: a settings check, so refused
        # first, not the unprivileged container's refusal.
        values = {"ADECWATTS_CONFIG": str(mv2.toml), "ADECWATTS_PORT": str(mv2.port),
                  "MCP39F_CONFIG": str(meter.toml), "MCP39F_PORT": str(meter.port)}
        env = {**_records_env(drivers, mv2, meter), stray: values[stray]}
        result = self._refused_main(tmp_path, "--ptp", "container", env=env, root=root)
        assert _errors(result.stderr) == [expected.format(drivers)]

    # ---- beside a samples driver

    @pytest.mark.parametrize(("drivers", "mv2_override"), [
        ("ppk2,mcp39f", None), ("mcp39f,ppk2", None), ("picoscope,mcp39f", None),
        ("ppk2,adecwatts,mcp39f", MV2_BESIDE), ("mcp39f,adecwatts,ppk2", MV2_BESIDE),
    ], ids=["ppk2", "ppk2-after", "picoscope", "all-three", "all-three-reversed"])
    def test_beside_a_samples_driver_the_privileged_overrides_and_the_container_stack(
            self, tmp_path, mv2, meter, drivers, mv2_override):
        result, commands, src, deploy_dir = self._main(tmp_path,
                                                       env=_records_env(drivers, mv2, meter))
        self._assert_deployed(tmp_path, result, commands, src, deploy_dir, meter, MCP39F_BESIDE,
                              "container", drivers, mv2=mv2 if mv2_override else None,
                              mv2_override=mv2_override)

    @pytest.mark.parametrize(("args", "env", "stack"), [
        (["--ptp", "container"], {}, "container"), ([], {"PTP_STACK": "container"}, "container"),
        (["--ptp", "none"], {}, "none"), (["--ptp", "ptp-container"], {}, "ptp-container"),
    ], ids=["option-container", "env-container", "option-none", "option-ptp-container"])
    @pytest.mark.parametrize("drivers", ["ppk2,mcp39f", "ppk2,adecwatts,mcp39f"])
    def test_beside_a_samples_driver_the_stack_is_chosen_as_before(self, tmp_path, mv2, meter,
                                                                   drivers, args, env, stack):
        result, commands, src, deploy_dir = self._main(
            tmp_path, *args, env={**_records_env(drivers, mv2, meter), **env})
        self._assert_deployed(tmp_path, result, commands, src, deploy_dir, meter, MCP39F_BESIDE,
                              stack, drivers, mv2=mv2 if "adecwatts" in drivers else None,
                              mv2_override=MV2_BESIDE, ptp=stack == "ptp-container")

    @pytest.mark.parametrize("drivers", ["ppk2,mcp39f", "picoscope,mcp39f",
                                         "ppk2,adecwatts,mcp39f"])
    def test_beside_a_samples_driver_a_terminal_is_asked(self, tmp_path, mv2, meter, drivers):
        leader, follower = os.openpty()
        try:
            os.write(leader, b"host\n")
            result, _, _, deploy_dir = self._main(tmp_path, env=_records_env(drivers, mv2, meter),
                                                  active=HOST_UNITS, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        assert result.returncode == 0, result.stderr
        assert sorted(_asked_stacks(result.stderr) or []) == sorted(STACKS), result.stderr
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "host"

    def test_beside_a_samples_driver_units_in_use_are_refused_without_consent(self, tmp_path,
                                                                            meter):
        # The container's stack, as before: no terminal, no STOP_HOST_PTP.
        result, commands, _, deploy_dir = self._main(tmp_path, env=meter.env("ppk2,mcp39f"),
                                                     enabled=["pps-enable.service"])
        TestPtpContainer._refused(tmp_path, result, commands, deploy_dir)
        assert "STOP_HOST_PTP=1" in result.stderr

    # ---- the compose files, the .env, moving the stack

    @pytest.mark.parametrize(("drivers", "stack", "names"), [
        ("mcp39f", "none", [MCP39F_ALONE]),
        ("mcp39f", "host", [MCP39F_ALONE]),
        ("mcp39f", "ptp-container", [MCP39F_ALONE, PTP_FILE]),
        ("adecwatts,mcp39f", "none", [MV2_ALONE, MCP39F_ALONE]),
        ("mcp39f,adecwatts", "host", [MV2_ALONE, MCP39F_ALONE]),
        ("mcp39f,adecwatts", "ptp-container", [MV2_ALONE, MCP39F_ALONE, PTP_FILE]),
        ("ppk2,mcp39f", "container", [MCP39F_BESIDE]),
        ("mcp39f,ppk2", "none", [MCP39F_BESIDE]),
        ("ppk2,mcp39f", "ptp-container", [MCP39F_BESIDE, PTP_FILE]),
        ("ppk2,adecwatts,mcp39f", "container", [MV2_BESIDE, MCP39F_BESIDE]),
        ("mcp39f,picoscope,adecwatts", "ptp-container", [MV2_BESIDE, MCP39F_BESIDE, PTP_FILE]),
    ], ids=["alone-none", "alone-host", "alone-ptp", "records-none", "records-reversed-host",
            "records-reversed-ptp", "beside-container", "beside-reversed-none", "beside-ptp",
            "three-container", "three-reversed-ptp"])
    def test_the_compose_files_in_order(self, tmp_path, mv2, meter, drivers, stack, names):
        # The MV2's override before the MCP39F's whatever DRIVERS' order, the
        # PTP container's last: in COMPOSE_FILE, up -d, ps and the down hint.
        result, commands, _, deploy_dir = self._main(
            tmp_path, "--ptp", stack, env=_records_env(drivers, mv2, meter),
            **({"active": HOST_UNITS} if stack == "host" else {}))
        assert result.returncode == 0, result.stderr
        used = ["docker-compose.yml", *names]
        settings = _env_file(deploy_dir)
        assert settings["COMPOSE_FILE"] == ":".join(used)
        assert settings["MONITORING_PTP_STACK"] == stack
        compose = "docker compose -p monitoring " + " ".join(
            f"-f {deploy_dir}/{name}" for name in used)
        assert [command for command in commands if command.startswith("docker compose -p")] == [
            f"{compose} {UP} [DRIVERS={drivers}]",
            f"{compose} ps [DRIVERS={drivers}]"]
        assert _down_hints(result.stdout) == [["[INFO]", *compose.split(), "down"]]
        assert sorted(name for name in _tree(deploy_dir) if name.startswith("docker-compose")) == (
            sorted(used))
        assert (deploy_dir / ".env").read_text().splitlines()[-1] == f"MCP39F_PORT={meter.port}"

    def test_moving_to_the_ptp_container_stops_the_container_s_stack_before_up(self, tmp_path,
                                                                               meter):
        # Beside the PPK2 the container may run the stack: moved to the PTP
        # container, it stops first (ADR 0022 s4).
        _old_deployment(tmp_path / "deploy", "container", extra=(
            f"COMPOSE_FILE=docker-compose.yml:{MCP39F_BESIDE}", f"MCP39F_PORT={meter.port}"))
        result, commands, _, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env=meter.env("ppk2,mcp39f"),
            containers=_compose_table([("monitoring-service", "running")]))
        assert result.returncode == 0, result.stderr
        stops = [command for command in commands if command.startswith("docker stop")]
        assert stops == [_stop_by_id("monitoring-service", "ppk2,mcp39f")]
        assert commands.index(stops[0]) == len(commands) - 3

    @pytest.mark.parametrize("second", ["mcp39f", "mv2"])
    def test_a_second_deployment_leaves_the_first_alone(self, tmp_path, mv2, meter, second):
        # Two deployments on one host (maintainer): the MV2's deployment
        # and the MCP39F's, each under its own directory, project, image,
        # container and endpoints; either installed beside the other.
        names = {
            "mv2": {"dir": tmp_path / "mv2-deploy", "name": "monitoring-service",
                    "project": "monitoring", "control": "127.0.0.1:9000",
                    "data": "127.0.0.1:9001", "env": mv2.env("adecwatts"),
                    "override": MV2_ALONE, "toml": ("adecwatts.toml", mv2.content),
                    "port": ("ADECWATTS_PORT", mv2.port)},
            "mcp39f": {"dir": tmp_path / "mcp39f-deploy", "name": "monitoring-mcp39f",
                       "project": "monitoring-mcp39f", "control": "127.0.0.1:9100",
                       "data": "127.0.0.1:9101", "env": meter.env("mcp39f"),
                       "override": MCP39F_ALONE, "toml": ("mcp39f.toml", meter.content),
                       "port": ("MCP39F_PORT", meter.port)}}
        new, old = names[second], names["mv2" if second == "mcp39f" else "mcp39f"]
        old["dir"].mkdir()
        (old["dir"] / "docker-compose.yml").write_text("# the earlier manifest\n")
        (old["dir"] / old["override"]).write_text("# the earlier override\n")
        (old["dir"] / old["toml"][0]).write_bytes(old["toml"][1])
        (old["dir"] / ".env").write_text("\n".join([
            ENV_COMMENT, f"COMPOSE_PROJECT_NAME={old['project']}",
            f"MONITORING_IMAGE_NAME={old['name']}", f"MONITORING_CONTAINER={old['name']}",
            "MONITORING_PTP_STACK=none", f"MONITORING_CONTROL_ADDR={old['control']}",
            f"MONITORING_DATA_ADDR={old['data']}",
            f"COMPOSE_FILE=docker-compose.yml:{old['override']}",
            f"{old['port'][0]}={old['port'][1]}", ""]))
        before = _tree(old["dir"])
        env = {**new["env"], "MONITORING_PROJECT": new["project"],
               "MONITORING_IMAGE_NAME": new["name"], "MONITORING_CONTAINER": new["name"],
               "MONITORING_CONTROL_ADDR": new["control"], "MONITORING_DATA_ADDR": new["data"]}
        result, commands, _, deploy_dir = self._main(
            tmp_path, "--ptp", "none", env=env, deploy_dir=new["dir"],
            containers=[(old["name"], "running")])
        assert result.returncode == 0, result.stderr
        assert _tree(old["dir"]) == before
        # Its container still runs: never stopped nor removed.
        assert f"{old['name']} running" in (tmp_path / CONTAINERS).read_text().splitlines()
        docker = [call_ for call_ in stub_calls(tmp_path) if call_.startswith("docker ")]
        assert [call_ for call_ in docker if " up -d " in call_]
        for call_ in docker:
            words = call_.split()
            assert old["project"] not in words and str(old["dir"]) not in call_, call_
            assert not [word for word in words if old["name"] in word], call_
            if "-p" in words:
                assert words[words.index("-p") + 1] == new["project"], call_
        lines = (new["dir"] / ".env").read_text().splitlines()
        assert lines[0] == ENV_COMMENT
        if second == "mcp39f":
            assert lines[-1] == f"MCP39F_PORT={meter.port}"
        assert sorted(lines[1:]) == sorted([
            f"COMPOSE_PROJECT_NAME={new['project']}", f"MONITORING_IMAGE_NAME={new['name']}",
            f"MONITORING_CONTAINER={new['name']}", "MONITORING_PTP_STACK=none",
            f"MONITORING_CONTROL_ADDR={new['control']}", f"MONITORING_DATA_ADDR={new['data']}",
            f"COMPOSE_FILE=docker-compose.yml:{new['override']}",
            f"{new['port'][0]}={new['port'][1]}"])
        assert sorted(_tree(new["dir"])) == sorted(
            [".env", "docker-compose.yml", new["override"], new["toml"][0]])

    def test_the_header_documents_it(self):
        lines = INSTALL_DOCKER_SH.read_text().splitlines()
        header = lines[1:next(i for i, line in enumerate(lines[1:], 1)
                              if line and not line.startswith("#") and line != "set -euo pipefail")]
        # An entry runs from its "#   NAME" line to the next one.
        starts = [i for i, line in enumerate(header) if re.match(r"#   \S", line)]

        def entry(name: str) -> str:
            """The entry's text; empty when the header has none."""
            start = next((i for i in starts if re.match(rf"#   {name}\b", header[i])), None)
            if start is None:
                return ""
            end = next((i for i in starts if i > start), len(header))
            return " ".join(line.lstrip("#").strip() for line in header[start:end])

        assert re.search(r"(?<![\w-])mcp39f(?![\w-])", entry("DRIVERS")), entry("DRIVERS")
        for name in ("MCP39F_CONFIG", "MCP39F_PORT"):
            assert entry(name), name
        # No sentence about mcp39f says this installer defers it or does not
        # support it (today's "mcp39f is deferred: use a bare-metal CLI install").
        text = " ".join(line.lstrip("#").strip() for line in header)
        for sentence in re.split(r"(?<=[.:;])\s+", text):
            if "mcp39f" in sentence.lower():
                assert not re.search(r"defer|unsupported|not supported|bare-metal CLI",
                                     sentence, re.IGNORECASE), sentence


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    assert not value.startswith(("'", '"')), value
    return value


def _compose(path: Path, *, inline_comments: bool = False) -> dict:
    """A compose file's block mappings and sequences of scalars, comments dropped.

    PyYAML is not a dependency: enough YAML to read the overrides and the PTP
    container's file, refusing what it does not read (tabs, flow collections,
    anchors, block scalars, a list item at its key's indentation, and inline
    comments: with ``inline_comments``, only those on a line holding a quote).
    """
    root: dict = {}
    stack: list[tuple[int, dict | list]] = [(-1, root)]
    lines = [line for line in path.read_text().splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    for number, line in enumerate(lines):
        content = line.strip()
        if inline_comments and '"' not in content and "'" not in content:
            content = content.split(" #", 1)[0].rstrip()
        indent = len(line) - len(line.lstrip(" "))
        assert "\t" not in line and " #" not in content, line
        assert not content.startswith(("{", "[", "&", "*", "|", ">", "? ")), line
        while stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        if content.startswith("- "):
            assert isinstance(parent, list), line
            parent.append(_unquote(content[2:].strip()))
            continue
        assert isinstance(parent, dict), line
        key, sep, value = content.partition(":")
        assert sep and key and key not in parent, line
        value = value.strip()
        assert not value.startswith(("{", "[", "&", "*", "|", ">")), line
        if value:
            parent[key] = _unquote(value)
            continue
        following = lines[number + 1].strip() if number + 1 < len(lines) else ""
        child: dict | list = [] if following.startswith("- ") else {}
        parent[key] = child
        stack.append((indent, child))
    return root


@pytest.fixture(scope="module")
def compose_cli() -> None:
    """``docker compose`` to merge the files (``config`` changes nothing, needs no daemon)."""
    if shutil.which("docker") is None:
        pytest.skip("docker not installed")
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True,
                           check=False, timeout=60)
    if probe.returncode != 0:
        pytest.skip("docker compose not available")


def _compose_config(cwd: Path, *files: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """``docker compose [-f FILE...] config`` as JSON in ``cwd``; only PATH, HOME and ``env``."""
    return subprocess.run(
        ["docker", "compose", *[word for name in files for word in ("-f", name)],
         "config", "--format", "json"],
        cwd=cwd, env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/"),
                      **(env or {})},
        capture_output=True, text=True, check=False, timeout=60)


def _service(result: subprocess.CompletedProcess) -> dict:
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]["monitoring"]


def _beside_the_manifest(tmp_path, override: str) -> Path:
    """A deployment directory as install-docker.sh fills it, from the shipped files."""
    shutil.copy(DOCKER_DIR / "docker-compose.deploy.yml", tmp_path / "docker-compose.yml")
    shutil.copy(DOCKER_DIR / override, tmp_path / override)
    (tmp_path / "adecwatts.toml").write_text("# the host's TOML\n")
    return tmp_path


PORT = "/dev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0"
TOML_MOUNT = "./adecwatts.toml:/etc/monitoring/adecwatts.toml:ro"
TOML_ENV = "MONITORING_ADECWATTS_CONFIG=/etc/monitoring/adecwatts.toml"


class TestAdecwattsOverrides:
    """The two overrides, read, then merged over the deployment manifest (ADR 0021 s7)."""

    def test_the_mv2_alone_is_unprivileged_with_its_port_its_toml_and_nothing_else(self):
        compose = _compose(DOCKER_DIR / MV2_ALONE)
        assert list(compose) == ["services"]
        assert list(compose["services"]) == ["monitoring"]
        service = compose["services"]["monitoring"]
        assert sorted(service) == ["devices", "environment", "privileged", "volumes"]
        assert service["privileged"] == "false"
        # One mapping, the port at the same path; unset or empty, compose refuses (:?).
        assert len(service["devices"]) == 1
        assert re.fullmatch(r"\$\{ADECWATTS_PORT:\?[^}]*\}:\$\{ADECWATTS_PORT(:\?[^}]*)?\}",
                            service["devices"][0]), service["devices"]
        assert service["volumes"] == [TOML_MOUNT]
        assert service["environment"] == [TOML_ENV]

    def test_beside_another_driver_it_stays_privileged_and_mounts_dev_serial(self):
        compose = _compose(DOCKER_DIR / MV2_BESIDE)
        assert list(compose) == ["services"]
        assert list(compose["services"]) == ["monitoring"]
        service = compose["services"]["monitoring"]
        # No privileged (the manifest's true stays), no devices.
        assert sorted(service) == ["environment", "volumes"]
        assert sorted(service["volumes"]) == sorted(["/dev/serial:/dev/serial:ro", TOML_MOUNT])
        assert service["environment"] == [TOML_ENV]

    def test_the_reader_refuses_what_it_does_not_read(self, tmp_path):
        # The reader's positive control: a list item at its key's indentation
        # (valid YAML it would misread) and an inline comment are refused.
        for text in ("services:\n  monitoring:\n    devices:\n    - /dev/x:/dev/x\n",
                     "services:\n  monitoring:\n    privileged: true  # no\n"):
            path = tmp_path / "x.yml"
            path.write_text(text)
            with pytest.raises(AssertionError):
                _compose(path)
        path.write_text("services:\n  monitoring:\n    devices:\n      - \"/dev/x:/dev/x\"\n")
        assert _compose(path) == {"services": {"monitoring": {"devices": ["/dev/x:/dev/x"]}}}

    @pytest.mark.usefixtures("compose_cli")
    def test_merged_the_mv2_alone_maps_its_port_at_the_same_path_unprivileged(self, tmp_path):
        directory = _beside_the_manifest(tmp_path, MV2_ALONE)
        service = _service(_compose_config(directory, "docker-compose.yml", MV2_ALONE,
                                           env={"ADECWATTS_PORT": PORT}))
        assert not service.get("privileged", False)
        assert [(device["source"], device["target"]) for device in service["devices"]] == [
            (PORT, PORT)]
        toml = [volume for volume in service["volumes"]
                if volume["target"] == "/etc/monitoring/adecwatts.toml"]
        assert [(volume["type"], volume["source"], volume.get("read_only")) for volume in toml] == [
            ("bind", str(directory / "adecwatts.toml"), True)]
        assert "/dev/serial" not in [volume["target"] for volume in service["volumes"]]
        assert service["environment"]["MONITORING_ADECWATTS_CONFIG"] == (
            "/etc/monitoring/adecwatts.toml")
        assert service["network_mode"] == "host"

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("port", [None, ""], ids=["unset", "empty"])
    def test_merged_the_mv2_alone_refuses_a_missing_port(self, tmp_path, port):
        directory = _beside_the_manifest(tmp_path, MV2_ALONE)
        result = _compose_config(directory, "docker-compose.yml", MV2_ALONE,
                                 env={} if port is None else {"ADECWATTS_PORT": port})
        assert result.returncode != 0
        assert "ADECWATTS_PORT" in result.stderr

    @pytest.mark.usefixtures("compose_cli")
    def test_merged_beside_another_driver_it_is_privileged_with_dev_serial(self, tmp_path):
        directory = _beside_the_manifest(tmp_path, MV2_BESIDE)
        service = _service(_compose_config(directory, "docker-compose.yml", MV2_BESIDE))
        assert service["privileged"] is True
        assert not service.get("devices")
        mounts = {volume["target"]: (volume["type"], volume["source"], volume.get("read_only"))
                  for volume in service["volumes"]}
        assert mounts["/dev/serial"] == ("bind", "/dev/serial", True)
        assert mounts["/etc/monitoring/adecwatts.toml"] == (
            "bind", str(directory / "adecwatts.toml"), True)
        assert service["environment"]["MONITORING_ADECWATTS_CONFIG"] == (
            "/etc/monitoring/adecwatts.toml")

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize(("drivers", "override", "stack"), [
        ("adecwatts", MV2_ALONE, "none"), ("ppk2,adecwatts", MV2_BESIDE, "container"),
    ], ids=["alone", "beside"])
    def test_a_bare_compose_run_in_the_deployment_uses_both_files(self, tmp_path, mv2, drivers,
                                                                  override, stack):
        # install-docker.sh's .env, read by `docker compose` run in that
        # directory without -f nor ADECWATTS_PORT in its environment: both
        # files, the port and the stack from it. The stand-ins the stubbed run
        # deployed (checked by TestAdecwatts) are swapped for the shipped files.
        deploy_dir = tmp_path / "deploy"
        result, _, _ = call(tmp_path, "main", {**mv2.env(drivers),
                                               "MONITORING_DOCKER_DIR": str(deploy_dir)})
        assert result.returncode == 0, result.stderr
        assert (deploy_dir / override).read_text() == stand_in(override)
        shutil.copy(DOCKER_DIR / "docker-compose.deploy.yml", deploy_dir / "docker-compose.yml")
        shutil.copy(DOCKER_DIR / override, deploy_dir / override)
        merged = _compose_config(deploy_dir)
        assert merged.returncode == 0, merged.stderr
        assert json.loads(merged.stdout)["name"] == "monitoring"
        service = _service(merged)
        assert service["environment"]["MONITORING_PTP_STACK"] == stack
        assert service["environment"]["MONITORING_ADECWATTS_CONFIG"] == (
            "/etc/monitoring/adecwatts.toml")
        if override == MV2_ALONE:
            assert not service.get("privileged", False)
            assert [(device["source"], device["target"]) for device in service["devices"]] == [
                (str(mv2.port), str(mv2.port))]
        else:
            assert service["privileged"] is True
            assert "/dev/serial" in [volume["target"] for volume in service["volumes"]]


# The PTP container's service (ADR 0022 s3), as its file gives it.
PTP_ENVIRONMENT = {"PTP_IFACE": "eth0", "MONITORING_ROLE": "ptp"}
PTP_KEYS = {"image", "container_name", "network_mode", "restart", "cap_add", "devices",
            "environment", "logging"}
# What would widen its privileges, never in its service once rendered.
PTP_NEVER = ("privileged", "depends_on", "volumes", "pid", "ipc", "security_opt", "userns_mode",
             "device_cgroup_rules", "group_add", "cap_drop", "user", "ports")


def _environment(value) -> dict[str, str]:
    """A service's environment, a list of NAME=value or a mapping, as a mapping."""
    if isinstance(value, dict):
        return dict(value)
    pairs = [item.split("=", 1) for item in value]
    assert all(len(pair) == 2 for pair in pairs), value
    assert len({name for name, _ in pairs}) == len(pairs), value
    return dict(pairs)


class TestPtpCompose:
    """docker/docker-compose.ptp.yml: the service ptp, alone or beside the others (ADR 0022 s3).

    The monitoring image in role ptp, container ``${MONITORING_CONTAINER}-ptp``,
    the host network, no Compose init (the image's tini is PID 1), no entrypoint
    of its own, restart unless-stopped, not privileged: SYS_TIME and
    NET_ADMIN only, the device /dev/ptp0 only; PTP_IFACE=eth0 and
    MONITORING_ROLE=ptp. It names no other service and depends on none, so it
    stands alone (--ptp-only); beside the manifest and an Adecwatts override,
    the monitoring service keeps its own settings.
    """

    def test_the_file_defines_the_ptp_service_alone(self):
        compose = _compose(DOCKER_DIR / PTP_FILE, inline_comments=True)
        assert list(compose) == ["services"]
        assert list(compose["services"]) == ["ptp"]
        service = compose["services"]["ptp"]
        # Not privileged: absent, or false.
        assert service.pop("privileged", "false") == "false"
        # No init, not even false: the image's tini is PID 1 (absent means absent).
        assert "init" not in service
        assert set(service) == PTP_KEYS
        assert service["image"] == "${MONITORING_IMAGE_NAME:-monitoring-service}"
        assert service["container_name"] == "${MONITORING_CONTAINER:-monitoring-service}-ptp"
        assert (service["network_mode"], service["restart"]) == ("host", "unless-stopped")
        assert sorted(service["cap_add"]) == ["NET_ADMIN", "SYS_TIME"]
        assert service["devices"] == ["/dev/ptp0:/dev/ptp0"]
        assert _environment(service["environment"]) == PTP_ENVIRONMENT
        assert service["logging"] == {"driver": "local"}

    @staticmethod
    def _assert_ptp(service: dict, image: str = "monitoring-service",
                    container: str = "monitoring-service-ptp") -> None:
        assert (service["image"], service["container_name"]) == (image, container)
        assert (service["network_mode"], service["restart"]) == ("host", "unless-stopped")
        # No Compose init (rendered as a key when set, even false), the image's
        # entrypoint (tini first) kept: compose renders an unset one as null.
        assert "init" not in service
        assert service.get("entrypoint") is None
        assert sorted(service["cap_add"]) == ["NET_ADMIN", "SYS_TIME"]
        assert [(device["source"], device["target"]) for device in service["devices"]] == [
            ("/dev/ptp0", "/dev/ptp0")]
        assert service["environment"] == PTP_ENVIRONMENT
        assert not [key for key in PTP_NEVER if service.get(key)], service

    @staticmethod
    def _directory(tmp_path, *names: str) -> Path:
        """A deployment directory holding the shipped files ``names`` (the manifest as
        docker-compose.yml)."""
        for name in names:
            target = "docker-compose.yml" if name == "docker-compose.deploy.yml" else name
            shutil.copy(DOCKER_DIR / name, tmp_path / target)
        (tmp_path / "adecwatts.toml").write_text("# the host's TOML\n")
        return tmp_path

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize(("env", "image", "container"), [
        ({}, "monitoring-service", "monitoring-service-ptp"),
        ({"MONITORING_IMAGE_NAME": "mon-image", "MONITORING_CONTAINER": "mon-test"},
         "mon-image", "mon-test-ptp"),
    ], ids=["defaults", "names"])
    def test_rendered_alone(self, tmp_path, env, image, container):
        directory = self._directory(tmp_path, PTP_FILE)
        result = _compose_config(directory, PTP_FILE, env=env)
        assert result.returncode == 0, result.stderr
        # No variable it does not set: compose would warn.
        assert result.stderr == ""
        rendered = json.loads(result.stdout)
        assert list(rendered["services"]) == ["ptp"]
        self._assert_ptp(rendered["services"]["ptp"], image, container)

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("stack", [None, "ptp-container"], ids=["unset", "ptp-container"])
    def test_rendered_beside_the_manifest(self, tmp_path, stack):
        directory = self._directory(tmp_path, "docker-compose.deploy.yml", PTP_FILE)
        result = _compose_config(directory, "docker-compose.yml", PTP_FILE,
                                 env={} if stack is None else {"MONITORING_PTP_STACK": stack})
        assert result.returncode == 0, result.stderr
        services = json.loads(result.stdout)["services"]
        assert sorted(services) == ["monitoring", "ptp"]
        self._assert_ptp(services["ptp"])
        monitoring = services["monitoring"]
        # Its own settings: privileged, its name, its stack; not role ptp.
        assert monitoring["privileged"] is True
        assert monitoring["container_name"] == "monitoring-service"
        assert monitoring["environment"]["MONITORING_PTP_STACK"] == (stack or "container")
        assert "MONITORING_ROLE" not in monitoring["environment"]
        assert "depends_on" not in monitoring

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("override", [MV2_ALONE, MV2_BESIDE])
    def test_rendered_beside_the_manifest_and_an_adecwatts_override(self, tmp_path, override):
        directory = self._directory(tmp_path, "docker-compose.deploy.yml", override, PTP_FILE)
        result = _compose_config(directory, "docker-compose.yml", override, PTP_FILE,
                                 env={"ADECWATTS_PORT": PORT,
                                      "MONITORING_PTP_STACK": "ptp-container"})
        assert result.returncode == 0, result.stderr
        services = json.loads(result.stdout)["services"]
        assert sorted(services) == ["monitoring", "ptp"]
        # The PTP container gets neither the MV2's port nor its mounts.
        self._assert_ptp(services["ptp"])
        monitoring = services["monitoring"]
        if override == MV2_ALONE:
            assert not monitoring.get("privileged", False)
            assert [(device["source"], device["target"]) for device in monitoring["devices"]] == [
                (PORT, PORT)]
        else:
            assert monitoring["privileged"] is True
            assert "/dev/serial" in [volume["target"] for volume in monitoring["volumes"]]
        assert monitoring["environment"]["MONITORING_ADECWATTS_CONFIG"] == (
            "/etc/monitoring/adecwatts.toml")
        assert monitoring["environment"]["MONITORING_PTP_STACK"] == "ptp-container"


METER_PORT = "/dev/serial/by-id/usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00"
METER_MOUNT = "./mcp39f.toml:/etc/monitoring/mcp39f.toml:ro"
METER_ENV = "MONITORING_MCP39F_CONFIG=/etc/monitoring/mcp39f.toml"
# The unprivileged override's device, an unset or empty port refused by compose.
METER_DEVICE = "${MCP39F_PORT:?set MCP39F_PORT to the MCP39F's serial port}:${MCP39F_PORT}"
METER_REFUSAL = "set MCP39F_PORT to the MCP39F's serial port"


class TestMcp39fOverrides:
    """The MCP39F's two overrides, read, then merged over the manifest (as the MV2's).

    Records drivers only: not privileged, the meter's port at the same path,
    its TOML read-only, MONITORING_MCP39F_CONFIG; beside a samples driver:
    /dev/serial read-only instead of the device. With the MV2's matching
    override, each keeps its own port, TOML and variable; the PTP container
    gets none of them.
    """

    def test_records_drivers_only_unprivileged_with_its_port_its_toml_and_nothing_else(self):
        assert _compose(DOCKER_DIR / MCP39F_ALONE) == {"services": {"monitoring": {
            "privileged": "false", "devices": [METER_DEVICE], "volumes": [METER_MOUNT],
            "environment": [METER_ENV]}}}

    def test_beside_a_samples_driver_it_stays_privileged_and_mounts_dev_serial(self):
        # No privileged (the manifest's true stays), no devices.
        assert _compose(DOCKER_DIR / MCP39F_BESIDE) == {"services": {"monitoring": {
            "volumes": ["/dev/serial:/dev/serial:ro", METER_MOUNT],
            "environment": [METER_ENV]}}}

    @staticmethod
    def _render(tmp_path, *names: str, env: dict | None = None) -> dict:
        """The services of the manifest (as docker-compose.yml) and the shipped
        files ``names`` merged by ``docker compose config``, both TOMLs beside
        them; a positive render: no warning."""
        shutil.copy(DOCKER_DIR / "docker-compose.deploy.yml", tmp_path / "docker-compose.yml")
        for name in names:
            shutil.copy(DOCKER_DIR / name, tmp_path / name)
        (tmp_path / "adecwatts.toml").write_text("# the host's MV2 TOML\n")
        (tmp_path / "mcp39f.toml").write_text("# the host's MCP39F TOML\n")
        result = _compose_config(tmp_path, "docker-compose.yml", *names, env=env)
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        services = json.loads(result.stdout)["services"]
        assert sorted(services) == ["monitoring", *(["ptp"] if PTP_FILE in names else [])]
        if PTP_FILE in names:
            TestPtpCompose._assert_ptp(services["ptp"])
        return services

    @staticmethod
    def _tomls(service: dict) -> dict[str, tuple]:
        """The service's mounts under /etc/monitoring: target -> (type, source, read_only)."""
        return {volume["target"]: (volume["type"], volume["source"], volume.get("read_only"))
                for volume in service["volumes"] if volume["target"].startswith("/etc/monitoring")}

    PTP = {"MONITORING_PTP_STACK": "ptp-container"}

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("ptp", [False, True], ids=["alone", "beside-the-ptp-container"])
    def test_merged_records_drivers_only_map_the_meter_s_port_unprivileged(self, tmp_path, ptp):
        services = self._render(tmp_path, MCP39F_ALONE, *([PTP_FILE] if ptp else []),
                                env={"MCP39F_PORT": METER_PORT, **(self.PTP if ptp else {})})
        service = services["monitoring"]
        assert not service.get("privileged", False)
        assert [(device["source"], device["target"]) for device in service["devices"]] == [
            (METER_PORT, METER_PORT)]
        assert self._tomls(service) == {
            "/etc/monitoring/mcp39f.toml": ("bind", str(tmp_path / "mcp39f.toml"), True)}
        assert "/dev/serial" not in [volume["target"] for volume in service["volumes"]]
        assert service["environment"]["MONITORING_MCP39F_CONFIG"] == "/etc/monitoring/mcp39f.toml"
        assert "MONITORING_ADECWATTS_CONFIG" not in service["environment"]
        assert service["network_mode"] == "host"

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("ptp", [False, True], ids=["alone", "beside-the-ptp-container"])
    def test_merged_both_records_drivers_map_both_ports_unprivileged(self, tmp_path, ptp):
        services = self._render(tmp_path, MV2_ALONE, MCP39F_ALONE, *([PTP_FILE] if ptp else []),
                                env={"ADECWATTS_PORT": PORT, "MCP39F_PORT": METER_PORT,
                                     **(self.PTP if ptp else {})})
        service = services["monitoring"]
        assert not service.get("privileged", False)
        assert sorted((device["source"], device["target"]) for device in service["devices"]) == (
            sorted([(PORT, PORT), (METER_PORT, METER_PORT)]))
        assert self._tomls(service) == {
            "/etc/monitoring/adecwatts.toml": ("bind", str(tmp_path / "adecwatts.toml"), True),
            "/etc/monitoring/mcp39f.toml": ("bind", str(tmp_path / "mcp39f.toml"), True)}
        assert "/dev/serial" not in [volume["target"] for volume in service["volumes"]]
        assert service["environment"]["MONITORING_ADECWATTS_CONFIG"] == (
            "/etc/monitoring/adecwatts.toml")
        assert service["environment"]["MONITORING_MCP39F_CONFIG"] == "/etc/monitoring/mcp39f.toml"

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("ptp", [False, True], ids=["alone", "beside-the-ptp-container"])
    def test_merged_beside_a_samples_driver_it_is_privileged_with_dev_serial(self, tmp_path, ptp):
        services = self._render(tmp_path, MCP39F_BESIDE, *([PTP_FILE] if ptp else []),
                                env=self.PTP if ptp else {})
        service = services["monitoring"]
        assert service["privileged"] is True
        assert not service.get("devices")
        serial = [volume for volume in service["volumes"] if volume["target"] == "/dev/serial"]
        assert [(volume["type"], volume["source"], volume.get("read_only"))
                for volume in serial] == [("bind", "/dev/serial", True)]
        assert self._tomls(service) == {
            "/etc/monitoring/mcp39f.toml": ("bind", str(tmp_path / "mcp39f.toml"), True)}
        assert service["environment"]["MONITORING_MCP39F_CONFIG"] == "/etc/monitoring/mcp39f.toml"
        assert "MONITORING_ADECWATTS_CONFIG" not in service["environment"]

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("ptp", [False, True], ids=["alone", "beside-the-ptp-container"])
    def test_merged_with_the_mv2_s_privileged_override_dev_serial_is_mounted_once(self, tmp_path,
                                                                                  ptp):
        services = self._render(tmp_path, MV2_BESIDE, MCP39F_BESIDE, *([PTP_FILE] if ptp else []),
                                env=self.PTP if ptp else {})
        service = services["monitoring"]
        assert service["privileged"] is True
        assert not service.get("devices")
        serial = [volume for volume in service["volumes"] if volume["target"] == "/dev/serial"]
        assert [(volume["type"], volume["source"], volume.get("read_only"))
                for volume in serial] == [("bind", "/dev/serial", True)]
        assert self._tomls(service) == {
            "/etc/monitoring/adecwatts.toml": ("bind", str(tmp_path / "adecwatts.toml"), True),
            "/etc/monitoring/mcp39f.toml": ("bind", str(tmp_path / "mcp39f.toml"), True)}
        assert service["environment"]["MONITORING_ADECWATTS_CONFIG"] == (
            "/etc/monitoring/adecwatts.toml")
        assert service["environment"]["MONITORING_MCP39F_CONFIG"] == "/etc/monitoring/mcp39f.toml"

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("port", [None, ""], ids=["unset", "empty"])
    @pytest.mark.parametrize("with_mv2", [False, True], ids=["alone", "with-the-mv2"])
    def test_merged_a_missing_meter_port_is_refused_naming_it(self, tmp_path, port, with_mv2):
        names = [*([MV2_ALONE] if with_mv2 else []), MCP39F_ALONE]
        shutil.copy(DOCKER_DIR / "docker-compose.deploy.yml", tmp_path / "docker-compose.yml")
        for name in names:
            shutil.copy(DOCKER_DIR / name, tmp_path / name)
        (tmp_path / "adecwatts.toml").write_text("# the host's MV2 TOML\n")
        (tmp_path / "mcp39f.toml").write_text("# the host's MCP39F TOML\n")
        env = {**({"ADECWATTS_PORT": PORT} if with_mv2 else {}),
               **({} if port is None else {"MCP39F_PORT": port})}
        result = _compose_config(tmp_path, "docker-compose.yml", *names, env=env)
        assert result.returncode != 0
        assert METER_REFUSAL in result.stderr
        assert "ADECWATTS_PORT" not in result.stderr

    @pytest.mark.usefixtures("compose_cli", "installer_copy")
    @pytest.mark.parametrize(("drivers", "args", "names", "stack"), [
        ("mcp39f", [], [MCP39F_ALONE], "none"),
        ("adecwatts,mcp39f", [], [MV2_ALONE, MCP39F_ALONE], "none"),
        ("mcp39f", ["--ptp", "ptp-container"], [MCP39F_ALONE, PTP_FILE], "ptp-container"),
        ("ppk2,mcp39f", [], [MCP39F_BESIDE], "container"),
        ("ppk2,adecwatts,mcp39f", ["--ptp", "ptp-container"],
         [MV2_BESIDE, MCP39F_BESIDE, PTP_FILE], "ptp-container"),
    ], ids=["alone", "records", "alone-ptp", "beside", "three-ptp"])
    def test_a_bare_compose_run_in_the_deployment_uses_its_files(self, tmp_path, mv2, meter,
                                                                 drivers, args, names, stack):
        # install-docker.sh's .env, read by `docker compose` run in that
        # directory without -f nor a port in its environment: every file, the
        # ports and the stack from it. The stand-ins the stubbed run deployed
        # are swapped for the shipped files.
        deploy_dir = tmp_path / "deploy"
        result, _, _ = call(tmp_path, f"main {shlex.join(args)}",
                            {**_records_env(drivers, mv2, meter),
                             "MONITORING_DOCKER_DIR": str(deploy_dir)})
        assert result.returncode == 0, result.stderr
        for name in names:
            assert (deploy_dir / name).read_text() == stand_in(name)
            shutil.copy(DOCKER_DIR / name, deploy_dir / name)
        shutil.copy(DOCKER_DIR / "docker-compose.deploy.yml", deploy_dir / "docker-compose.yml")
        merged = _compose_config(deploy_dir)
        assert merged.returncode == 0, merged.stderr
        assert merged.stderr == ""
        rendered = json.loads(merged.stdout)
        assert rendered["name"] == "monitoring"
        assert sorted(rendered["services"]) == ["monitoring", *(["ptp"] if PTP_FILE in names
                                                                else [])]
        service = rendered["services"]["monitoring"]
        assert service["environment"]["MONITORING_PTP_STACK"] == stack
        assert service["environment"]["MONITORING_MCP39F_CONFIG"] == "/etc/monitoring/mcp39f.toml"
        assert ("MONITORING_ADECWATTS_CONFIG" in service["environment"]) == ("adecwatts" in drivers)
        if MCP39F_ALONE in names:
            assert not service.get("privileged", False)
            ports = [str(meter.port), *([str(mv2.port)] if "adecwatts" in drivers else [])]
            assert sorted((device["source"], device["target"]) for device in service["devices"]) == (
                sorted((port, port) for port in ports))
        else:
            assert service["privileged"] is True
            assert "/dev/serial" in [volume["target"] for volume in service["volumes"]]


# The compose files whose monitoring service sets the stop deadline itself.
DEADLINE_FILES = ("docker-compose.yml", "docker-compose.deploy.yml")
DRIVER_OVERRIDES = (MV2_ALONE, MV2_BESIDE, MCP39F_ALONE, MCP39F_BESIDE)
# Go duration units (compose's stop_grace_period), in seconds.
GO_UNITS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0}


def _go_seconds(duration: str) -> float:
    """A Go duration (``35s``, ``1m5s``, ``1.5s``) in seconds; anything else fails."""
    parts = re.findall(r"(\d+(?:\.\d+)?)(ns|us|ms|h|m|s)", duration)
    assert parts and "".join(n + u for n, u in parts) == duration, duration
    return sum(float(n) * GO_UNITS[u] for n, u in parts)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _service_keys(path: Path, service: str = "monitoring") -> dict[str, list[str]]:
    """The keys directly under ``services.<service>`` in a compose file and their
    inline values (comments dropped, quotes removed), each key's every occurrence."""
    lines = [line for line in path.read_text().splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    top = lines.index("services:")
    start = next(i for i, line in enumerate(lines[top + 1:], top + 1)
                 if line.strip() == f"{service}:" and _indent(line) > 0)
    keys: dict[str, list[str]] = {}
    child = None
    for line in lines[start + 1:]:
        if _indent(line) <= _indent(lines[start]):
            break
        child = _indent(line) if child is None else child
        if _indent(line) == child:
            key, _, value = line.strip().partition(":")
            keys.setdefault(key, []).append(_unquote(value.split(" #", 1)[0].strip()))
    return keys


# The stop timeout options of `docker stop` and `docker compose up`, as their
# --help lists them (docker stop also takes the deprecated --time).
TIMEOUT_OPTIONS = {"stop": ("-t", "--timeout", "--time"), "up": ("-t", "--timeout")}


def _timeouts(command: str, verb: str) -> list[tuple[int, int]]:
    """``(position, seconds)`` of each stop timeout option ``verb`` takes in a
    traced command, in every spelling the CLI parses (``-t 35``, ``-t35``,
    ``-t=35``, ``--timeout 35``, ``--timeout=35``); a value that is not whole
    seconds in plain decimal (``35s``; ``035``, which the CLI reads as octal)
    raises ValueError."""
    words = shlex.split(command.rsplit(" [DRIVERS=", 1)[0])
    found = []
    for i, word in enumerate(words):
        for option in TIMEOUT_OPTIONS[verb]:
            if word == option:
                value = words[i + 1] if i + 1 < len(words) else ""
            elif word.startswith(option + "="):
                value = word[len(option) + 1:]
            elif option == "-t" and word.startswith("-t"):
                value = word[2:]
            else:
                continue
            if not re.fullmatch(r"0|[1-9]\d*", value):
                raise ValueError(f"not whole seconds: {word} {value!r}")
            found.append((i, int(value)))
            break
    return found


class TestStopDeadline:
    """Every shipped stop deadline covers the service's worst-case shutdown (35 s).

    On SIGTERM the service stops its session itself; at worst an acquisition
    inside a power-only session: the drain, two aborts, then the hold's own
    stop (``service_support.service_stop_worst_case_s``, from
    service/stopping.py's constants at test time). Docker's 10 s default cut it
    short, so the compose files give the monitoring service 35 s (the driver
    overrides inherit it) and install-docker.sh's stops (the ``docker stop`` of
    the ADR 0022 move, every ``up -d``) give it the same.
    """

    @pytest.mark.parametrize(("constant", "coefficient"), [
        ("GRACEFUL_STOP_TIMEOUT_S", 1), ("STOP_POLL_INTERVAL_S", 1),
        ("STOP_ESCALATION_TIMEOUT_S", 3), ("POWER_ONLY_STOP_TIMEOUT_S", 1),
        ("GRACEFUL_STOP_MAX_S", 0)])
    def test_the_worst_case_follows_service_stopping(self, monkeypatch, constant, coefficient):
        # The drain plus one poll, three escalation timeouts (two aborts, then
        # one after the hold's stop) and the hold's stop; not the drain's ceiling.
        from service import stopping

        before = service_stop_worst_case_s()
        monkeypatch.setattr(stopping, constant, getattr(stopping, constant) + 1.0)
        assert service_stop_worst_case_s() == pytest.approx(before + coefficient)

    @pytest.mark.parametrize("name", DEADLINE_FILES)
    def test_the_compose_files_give_the_service_35_s(self, name):
        keys = _service_keys(DOCKER_DIR / name)
        assert keys["stop_grace_period"] == [f"{STOP_S}s"]
        assert _go_seconds(keys["stop_grace_period"][0]) >= service_stop_worst_case_s()
        # SIGTERM first (Docker's default), which the service handles.
        assert keys.get("stop_signal", ["SIGTERM"]) == ["SIGTERM"]

    @pytest.mark.parametrize("name", [*DRIVER_OVERRIDES, PTP_FILE])
    def test_the_overrides_leave_it_to_the_manifest(self, name):
        # Inherited, never set or overridden (the PTP container's file is no
        # driver override and sets none either: it defines its own service only).
        lines = [line for line in (DOCKER_DIR / name).read_text().splitlines()
                 if not line.lstrip().startswith("#")]
        assert not [line for line in lines if "stop_grace_period" in line or "stop_signal" in line]

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("names", [
        (), (MV2_ALONE,), (MV2_BESIDE,), (MCP39F_ALONE,), (MCP39F_BESIDE,),
        (MV2_ALONE, MCP39F_ALONE), (MV2_BESIDE, MCP39F_BESIDE), (PTP_FILE,),
        (MV2_ALONE, MCP39F_ALONE, PTP_FILE), (MV2_BESIDE, MCP39F_BESIDE, PTP_FILE)],
        ids=["manifest", "mv2", "mv2-beside", "mcp39f", "mcp39f-beside", "records",
             "records-beside", "ptp", "records-ptp", "records-beside-ptp"])
    def test_merged_every_deployment_keeps_it(self, tmp_path, names):
        services = TestMcp39fOverrides._render(
            tmp_path, *names, env={"ADECWATTS_PORT": PORT, "MCP39F_PORT": METER_PORT,
                                   "MONITORING_PTP_STACK": "ptp-container"})
        monitoring = services["monitoring"]
        assert monitoring["stop_grace_period"] == f"{STOP_S}s"
        assert _go_seconds(monitoring["stop_grace_period"]) >= service_stop_worst_case_s()
        assert monitoring.get("stop_signal", "SIGTERM") == "SIGTERM"

    @pytest.mark.usefixtures("compose_cli")
    def test_rendered_the_source_manifest_keeps_it(self):
        result = _compose_config(DOCKER_DIR, "docker-compose.yml")
        assert _service(result)["stop_grace_period"] == f"{STOP_S}s"

    @pytest.mark.parametrize(("args", "old", "stops"), [
        ([], None, 0),
        (["--ptp", "ptp-container"], "container", 1),
        (["--ptp-only"], "container", 1),
        (["--ptp", "ptp-container"], "host", 0),
    ], ids=["fresh", "move-to-ptp-container", "ptp-only-over-container", "no-move"])
    def test_the_installer_s_stops_give_it_35_s(self, tmp_path, args, old, stops):
        deploy_dir = tmp_path / "deploy"
        if old is not None:
            _old_deployment(deploy_dir, old)
        # (C13) A fresh deployment on a host without the project's containers.
        result, commands, _ = call(tmp_path, f"main {shlex.join(args)}",
                                   {"MONITORING_DOCKER_DIR": str(deploy_dir)},
                                   containers=_compose_table([("monitoring-service", "running")])
                                   if old is not None else ())
        assert result.returncode == 0, result.stderr
        ups = [c for c in commands if c.startswith("docker compose -p ") and " up " in c]
        docker_stops = [c for c in commands if c.startswith("docker stop ")]
        assert (len(ups), len(docker_stops)) == (1, stops), commands
        worst = service_stop_worst_case_s()
        for command in ups + docker_stops:
            words = shlex.split(command.rsplit(" [DRIVERS=", 1)[0])
            name = "up" if command in ups else "stop"
            verb = words.index(name)
            ((position, seconds),) = _timeouts(command, name)
            # The command's own option, not compose's or docker's global one.
            assert position > verb, command
            assert seconds == STOP_S and seconds >= worst, command

    @pytest.mark.parametrize("value", ["5", "60", "", "35s"])
    @pytest.mark.parametrize("args", [["--ptp", "ptp-container"], ["--ptp-only"]],
                             ids=["move-to-ptp-container", "ptp-only-over-container"])
    def test_the_environment_sets_no_other_deadline(self, tmp_path, args, value):
        # 35 s is the installer's own value, no setting: STOP_TIMEOUT_S in the
        # environment (any value, empty) changes neither the stop nor the up.
        deploy_dir = tmp_path / "deploy"
        _old_deployment(deploy_dir, "container")
        result, commands, _ = call(tmp_path, f"main {shlex.join(args)}",
                                   {"MONITORING_DOCKER_DIR": str(deploy_dir),
                                    "STOP_TIMEOUT_S": value},
                                   containers=_compose_table([("monitoring-service", "running")]))
        assert result.returncode == 0, result.stderr
        assert [c for c in commands if c.startswith("docker stop ")] == [
            _stop_by_id("monitoring-service")]
        ups = [c for c in commands if c.startswith("docker compose -p ") and " up " in c]
        assert len(ups) == 1 and f" {UP} [DRIVERS=ppk2]" in ups[0], ups

    @pytest.mark.parametrize(("command", "verb", "found"), [
        ("docker stop -t 35 c [DRIVERS=x]", "stop", [(2, 35)]),
        ("docker stop --timeout 35 c", "stop", [(2, 35)]),
        ("docker stop --time 35 c", "stop", [(2, 35)]),
        ("docker stop --timeout=35 c", "stop", [(2, 35)]),
        ("docker stop -t35 c", "stop", [(2, 35)]),
        ("docker stop -t=35 c", "stop", [(2, 35)]),
        ("docker stop c -t 35", "stop", [(3, 35)]),
        ("docker stop -t 35000 c", "stop", [(2, 35000)]),
        ("docker stop c", "stop", []),
        ("docker compose -p m -f a up -d --remove-orphans -t 35", "up", [(9, 35)]),
        ("docker compose -p m -f a up -t 35 -d --remove-orphans", "up", [(7, 35)]),
        ("docker compose -p m -f a up -d --timeout=35", "up", [(8, 35)]),
        # Not up's: no --time, and --wait-timeout is another option.
        ("docker compose -p m up -d --time 35", "up", []),
        ("docker compose -p m up -d --wait-timeout 35", "up", []),
        ("docker compose -p m up -d -t 35 -t 10", "up", [(6, 35), (8, 10)]),
    ])
    def test_the_timeout_reader(self, command, verb, found):
        assert _timeouts(command, verb) == found

    @pytest.mark.parametrize("command", [
        "docker stop -t 35s c", "docker stop --timeout=35.0 c", "docker stop -t 035 c",
        "docker stop -t -35 c", "docker stop -t c", "docker stop c -t",
        "docker compose up -d -t=", "docker compose up -d --timeout 0x23"])
    def test_the_timeout_reader_refuses_what_is_not_whole_seconds(self, command):
        verb = "up" if " up " in command else "stop"
        with pytest.raises(ValueError, match="not whole seconds"):
            _timeouts(command, verb)


# Every compose file shipped under docker/ and the services each defines.
COMPOSE_SERVICES = {
    "docker-compose.yml": ["monitoring"], "docker-compose.deploy.yml": ["monitoring"],
    PTP_FILE: ["ptp"], MV2_ALONE: ["monitoring"], MV2_BESIDE: ["monitoring"],
    MCP39F_ALONE: ["monitoring"], MCP39F_BESIDE: ["monitoring"]}
# The image's entrypoint: tini first, then the role dispatcher.
IMAGE_ENTRYPOINT = ["/usr/bin/tini", "--", "/opt/monitoring/docker/entrypoint.sh"]
# Every deployment install-docker.sh combines (the manifest as docker-compose.yml).
DEPLOYMENTS = [
    (), (MV2_ALONE,), (MV2_BESIDE,), (MCP39F_ALONE,), (MCP39F_BESIDE,),
    (MV2_ALONE, MCP39F_ALONE), (MV2_BESIDE, MCP39F_BESIDE), (PTP_FILE,),
    (MCP39F_ALONE, PTP_FILE), (MCP39F_BESIDE, PTP_FILE), (MV2_ALONE, PTP_FILE),
    (MV2_BESIDE, PTP_FILE),
    (MV2_ALONE, MCP39F_ALONE, PTP_FILE), (MV2_BESIDE, MCP39F_BESIDE, PTP_FILE)]
DEPLOYMENT_IDS = ["manifest", "mv2", "mv2-beside", "mcp39f", "mcp39f-beside", "records",
                  "records-beside", "ptp", "mcp39f-ptp", "mcp39f-beside-ptp", "mv2-ptp",
                  "mv2-beside-ptp",
                  "records-ptp", "records-beside-ptp"]


def _compose_services(path: Path) -> list[str]:
    """The service names directly under ``services:`` in a compose file."""
    lines = [line for line in path.read_text().splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    top = lines.index("services:")
    names, child = [], None
    for line in lines[top + 1:]:
        if _indent(line) == 0:
            break
        child = _indent(line) if child is None else child
        if _indent(line) == child:
            key, sep, value = line.strip().partition(":")
            assert sep and not value.strip(), line
            names.append(key.strip())
    return names


def _service_settings(path: Path, key: str) -> dict[str, list[str]]:
    """Each service of a compose file setting ``key`` directly, with its values."""
    found = {}
    for name in _compose_services(path):
        values = [value for setting, values in _service_keys(path, name).items()
                  if setting.strip() == key for value in values]
        if values:
            found[name] = values
    return found


# Both manifests' monitoring service, each key with its inline value (a block
# value as ""), the source manifest adding its build: as before the change, less
# `init: true`, nothing else moved.
MANIFEST_SETTINGS = {
    "image": ["${MONITORING_IMAGE_NAME:-monitoring-service}"],
    "container_name": ["${MONITORING_CONTAINER:-monitoring-service}"],
    "network_mode": ["host"], "stop_grace_period": ["35s"], "privileged": ["true"],
    "volumes": [""], "environment": [""], "restart": ["unless-stopped"], "logging": [""]}
# A plain block mapping key, as the line readers above take one.
PLAIN_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")


def _outside_the_readers(path: Path) -> list[str]:
    """The lines of a compose file in YAML the line readers above do not read and
    Compose does: a tab, a document marker or directive, a key not plain (quoted,
    a merge key ``<<``, a complex ``?`` key), a line that is neither a key nor a
    list item, a value or item that is an anchor, alias, tag, flow collection or
    block scalar. ``init`` set through one of them escapes ``_service_settings``."""
    outside = []
    for line in path.read_text().splitlines():
        if line.lstrip().startswith("#"):
            continue
        stripped = line.split(" #", 1)[0].strip()
        if not stripped:
            continue
        if "\t" in line or stripped.startswith(("---", "...", "%")):
            outside.append(line)
            continue
        if stripped == "-" or stripped.startswith("- "):
            value = stripped[1:].strip()
        else:
            key, sep, value = stripped.partition(":")
            if not sep or not PLAIN_KEY.fullmatch(key.rstrip()):
                outside.append(line)
                continue
            value = value.strip()
        if value.startswith(("&", "*", "!", "{", "[", "|", ">", "?")):
            outside.append(line)
    return outside


def _dockerfile_keyword(line: str) -> str:
    """A Dockerfile logical line's instruction, upper case ("" for a blank or a
    comment): Docker reads a keyword in any case, after leading blanks."""
    stripped = line.strip()
    return "" if not stripped or stripped.startswith("#") else stripped.split(None, 1)[0].upper()


class TestImageInit:
    """The image's tini is PID 1 in every role; Compose starts no init beside it.

    docker/Dockerfile's ENTRYPOINT runs /usr/bin/tini, then docker/entrypoint.sh.
    ``init: true`` in a compose file put Compose's docker-init in front of it,
    and tini warned it was not PID 1: no compose file under docker/ sets
    ``init`` on any service (not true, not false: absent) nor an entrypoint
    replacing the image's, alone or merged with the overrides install-docker.sh
    combines.
    """

    def test_the_dockerfile_starts_tini_first(self):
        lines = _logical_lines(DOCKER_DIR / "Dockerfile")
        # Docker reads `entrypoint [...]`, `  ENTRYPOINT [...]` and `from x` too.
        keywords = [_dockerfile_keyword(line) for line in lines]
        stages = [i for i, keyword in enumerate(keywords) if keyword == "FROM"]
        entrypoints = [i for i, keyword in enumerate(keywords) if keyword == "ENTRYPOINT"]
        assert stages, lines
        # One, in the image's (last) stage, in exec form: tini is PID 1, no shell.
        assert len(entrypoints) == 1, entrypoints
        assert entrypoints[0] > stages[-1]
        assert json.loads(lines[entrypoints[0]].removeprefix("ENTRYPOINT")) == IMAGE_ENTRYPOINT
        # tini comes from the stage's packages; the dispatcher from the copied checkout.
        installs = [line for line in lines[stages[-1]:entrypoints[0]]
                    if line.startswith("RUN ") and "apt-get install" in line]
        assert [line for line in installs if "tini" in line.split()], installs
        assert "COPY . /opt/monitoring" in lines[stages[-1]:entrypoints[0]]
        assert (DOCKER_DIR / "entrypoint.sh").is_file()

    @pytest.mark.parametrize(("line", "keyword"), [
        ('ENTRYPOINT ["/usr/bin/tini"]', "ENTRYPOINT"), ('entrypoint ["sh"]', "ENTRYPOINT"),
        ('  Entrypoint\t["sh"]', "ENTRYPOINT"), ("from debian AS final", "FROM"),
        ("RUN apt-get install tini", "RUN"), ("# ENTRYPOINT [\"sh\"]", ""),
        ("  # FROM x", ""), ("", ""), ("   ", "")])
    def test_the_keyword_reader(self, line, keyword):
        assert _dockerfile_keyword(line) == keyword

    def test_every_compose_file_is_checked(self):
        assert sorted(path.name for path in DOCKER_DIR.glob("*.yml")) == sorted(COMPOSE_SERVICES)
        assert sorted(path.name for path in DOCKER_DIR.glob("*.yaml")) == []

    @pytest.mark.parametrize("name", sorted(COMPOSE_SERVICES))
    def test_no_compose_file_sets_init_or_an_entrypoint(self, name):
        path = DOCKER_DIR / name
        assert _compose_services(path) == COMPOSE_SERVICES[name]
        assert _service_settings(path, "init") == {}
        assert _service_settings(path, "entrypoint") == {}

    @pytest.mark.parametrize("name", sorted(COMPOSE_SERVICES))
    def test_every_compose_file_is_yaml_the_reader_reads(self, name):
        # Without the Docker CLI (the CI pytest job's container has none, so
        # every rendered check below skips) the line reader is the only check:
        # a quoted key, a merge key, an anchor or a flow mapping would carry
        # init past it, and Compose reads them all.
        assert _outside_the_readers(DOCKER_DIR / name) == []

    @pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.deploy.yml"])
    def test_the_manifests_keep_every_other_setting(self, name):
        # Every key of the monitoring service once, each inline value as before.
        build = {"build": [""]} if name == "docker-compose.yml" else {}
        assert _service_keys(DOCKER_DIR / name) == {**build, **MANIFEST_SETTINGS}

    @pytest.mark.parametrize("name", sorted(COMPOSE_SERVICES))
    def test_the_base_files_bound_the_logs(self, name):
        # json-file, Docker's default driver, never rotates: a service left
        # running would fill the disk. local does. The PTP container's own file is
        # TestPtpCompose's; an override sets no logging, so it cannot undo it.
        lines = [line.split(" #", 1)[0].rstrip()
                 for line in (DOCKER_DIR / name).read_text().splitlines()]
        at = [i for i, line in enumerate(lines) if line.strip().startswith("logging:")]
        base = name in ("docker-compose.yml", "docker-compose.deploy.yml", PTP_FILE)
        assert [lines[i:i + 2] for i in at] == (
            [["    logging:", "      driver: local"]] if base else [])

    @pytest.mark.parametrize("line", [
        '    "init": true', "    'init': true", "    <<: *base", "    <<: {init: true}",
        "    <<: [*base]", "    init: !!bool true", "    x-base: &base", "    labels: {a: b}",
        '    entrypoint: ["/bin/sh"]', "    command: >", "    ? init", "\tinit: true",
        "    init", "---"])
    def test_the_reader_s_yaml_refuses_what_it_does_not_read(self, tmp_path, line):
        # Each spelling Compose reads (a merge key, quoted key, anchor, flow
        # collection...) beside lines the reader reads: only it is outside.
        path = tmp_path / "docker-compose.yml"
        path.write_text("services:\n  monitoring:\n    image: x  # a comment\n"
                        f"{line}\n    init : true\n    environment:\n      - A=\"b\" # c\n"
                        "    # <<: *base\n")
        assert _outside_the_readers(path) == [line]

    def test_the_reader_finds_init_in_any_value(self, tmp_path):
        # Negative cases: false is a setting too; nested or listed text is not one.
        path = tmp_path / "docker-compose.yml"
        path.write_text(
            "services:\n"
            "  on:\n    image: x\n    init: true\n"
            "  off:\n    image: x\n    init: false   # absent means absent\n"
            "  quoted:\n    image: x\n    init: \"false\"\n"
            "  spaced:\n    image: x\n    init : true\n"
            "  # nothing:\n"
            "  none:\n    image: x\n    environment:\n      - init=true\n"
            "    labels:\n      init: x\n"
            "    # init: true\n"
            "volumes:\n  init:\n")
        assert _compose_services(path) == ["on", "off", "quoted", "spaced", "none"]
        assert _service_settings(path, "init") == {
            "on": ["true"], "off": ["false"], "quoted": ["false"], "spaced": ["true"]}

    @pytest.mark.usefixtures("compose_cli")
    def test_rendered_the_source_manifest_sets_none(self):
        service = _service(_compose_config(DOCKER_DIR, "docker-compose.yml"))
        assert "init" not in service
        assert service.get("entrypoint") is None
        # The rest as before.
        assert (service["network_mode"], service["restart"]) == ("host", "unless-stopped")
        assert service["stop_grace_period"] == f"{STOP_S}s"

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("names", DEPLOYMENTS, ids=DEPLOYMENT_IDS)
    def test_merged_no_deployment_sets_one(self, tmp_path, names):
        services = TestMcp39fOverrides._render(
            tmp_path, *names, env={"ADECWATTS_PORT": PORT, "MCP39F_PORT": METER_PORT,
                                   "MONITORING_PTP_STACK": "ptp-container"})
        assert sorted(services) == ["monitoring", *(["ptp"] if PTP_FILE in names else [])]
        for service in services.values():
            assert "init" not in service, service
            assert service.get("entrypoint") is None, service
            assert (service["network_mode"], service["restart"]) == ("host", "unless-stopped")
            assert service["logging"] == {"driver": "local"}, service
        assert services["monitoring"]["stop_grace_period"] == f"{STOP_S}s"

    @pytest.mark.usefixtures("compose_cli")
    @pytest.mark.parametrize("value", ["false", "true"])
    def test_merged_an_init_set_shows(self, tmp_path, value):
        # The merged check's control: an override setting init, even false,
        # renders the key, so the check above would see it.
        shutil.copy(DOCKER_DIR / "docker-compose.deploy.yml", tmp_path / "docker-compose.yml")
        (tmp_path / "docker-compose.init.yml").write_text(
            f"services:\n  monitoring:\n    init: {value}\n")
        service = _service(_compose_config(tmp_path, "docker-compose.yml",
                                           "docker-compose.init.yml"))
        assert service["init"] is (value == "true")


# ------------------------------- ADR 0019 amendment 4: the old stack, the export ----

def _env_deployment(deploy_dir: Path, lines) -> dict[str, bytes]:
    """A deployment directory an earlier run left (or a hand-edited one): its manifest,
    and a .env of its header, the project, then ``lines`` as they are (UTF-8, a CR
    kept); ``lines`` starting with a BOM come first, the file's start; its tree."""
    deploy_dir.mkdir(parents=True)
    (deploy_dir / "docker-compose.yml").write_text("# the earlier manifest\n")
    own = [ENV_COMMENT, "COMPOSE_PROJECT_NAME=monitoring"]
    ordered = ([*lines, *own] if lines and lines[0].startswith(BOM) else [*own, *lines])
    (deploy_dir / ".env").write_bytes(("\n".join(ordered) + "\n").encode())
    return _tree(deploy_dir)


BOM = chr(0xFEFF)
EM_SPACE = chr(0x2003)
# The reasons install-docker.sh refuses a .env Compose refuses (amendment 5).
UNTERMINATED = "an unterminated quoted value, which Compose refuses"
INVALID_NAME = "an invalid name, which Compose refuses"


@dataclass(frozen=True)
class Refused:
    """A .env refused before any change (amendment 5): its line, the reason."""
    line: int
    reason: str


def _table(tmp_path) -> list[tuple[str, str]]:
    """docker's stub's container table now: (name, state) pairs, in order."""
    return [(row["name"], row["state"]) for row in read_table(tmp_path / CONTAINERS)]


class TestOldStack:
    """The deployment in place's stack and container, read as Compose reads its .env (amendment 4).

    Before its .env is rewritten, install-docker.sh reads MONITORING_PTP_STACK
    (the old stack) and MONITORING_CONTAINER (the old container; missing or
    empty: monitoring-service) as Compose does: a line ``NAME = value``
    (blanks around ``=``), after optional leading blanks and ``export`` plus
    blanks, its value's leading and trailing spaces and tabs dropped; the
    last assignment wins, even empty; comments and look-alike names assign
    nothing. Amendment 5 (TestEnvGrammar, TestDeployedEnvRead) reads it as
    Compose v5.8.1 does: a tab-# stays in the value, the white space ending
    it is dropped, a file Compose refuses (an unterminated quote, a BOM in a
    later name) is refused before any change. Moving to ptp-container from
    an old container stack, the OLD container, when running, is stopped
    (``docker stop -t 35 <old>``) before ``compose up``, also when MONITORING_CONTAINER now names another one;
    nothing is stopped for another old stack, another new stack, or an old
    container not running. docker's name filters are regular expressions:
    decoys (``<old>-ptp``, the default name, the new name) run beside it.
    """

    PTP = ("docker-compose.yml", PTP_FILE)

    def _main(self, tmp_path, *args, env=None, **kwargs):
        return TestPtpContainer()._main(tmp_path, *args, env=env, **kwargs)

    @staticmethod
    def _stop(name: str, drivers: str = "ppk2") -> str:
        # (C12) By the full ID of the project's monitoring service container.
        return _stop_by_id(name, drivers)

    # ---- the old stack, MONITORING_CONTAINER absent (the default name)

    STACK_LINES = [
        (["MONITORING_PTP_STACK = container"], True),
        (["MONITORING_PTP_STACK\t=\tcontainer"], True),
        (["MONITORING_PTP_STACK =\t container"], True),
        (["  MONITORING_PTP_STACK=container"], True),
        (["\tMONITORING_PTP_STACK=container"], True),
        (["export MONITORING_PTP_STACK=container"], True),
        (["  export   MONITORING_PTP_STACK \t= container"], True),
        (["MONITORING_PTP_STACK=container \t"], True),
        (["MONITORING_PTP_STACK= \tcontainer"], True),
        # Two assignments of its own: the last one, whatever its form.
        (["MONITORING_PTP_STACK=container", "MONITORING_PTP_STACK = host"], False),
        (["MONITORING_PTP_STACK = host", "export MONITORING_PTP_STACK=container"], True),
        (["export MONITORING_PTP_STACK=container", "  MONITORING_PTP_STACK=none"], False),
        # The last one empty, blanks only or empty quotes: container, the
        # manifest's default (and so after another stack too).
        (["MONITORING_PTP_STACK=container", "MONITORING_PTP_STACK="], True),
        (["MONITORING_PTP_STACK=container", "MONITORING_PTP_STACK = \t"], True),
        (["MONITORING_PTP_STACK=host", "MONITORING_PTP_STACK="], True),
        (["MONITORING_PTP_STACK=none", 'MONITORING_PTP_STACK=""'], True),
        # No line of its own: container.
        (["XMONITORING_PTP_STACK=host", "#MONITORING_PTP_STACK=host"], True),
        # ':' as the separator, as Compose reads it.
        (["MONITORING_PTP_STACK: container"], True),
        (["MONITORING_PTP_STACK : container"], True),
        (["export MONITORING_PTP_STACK:\tcontainer"], True),
        (["MONITORING_PTP_STACK=container", "MONITORING_PTP_STACK: host"], False),
        # A BOM at the file's start is no part of the first name.
        ([BOM + "MONITORING_PTP_STACK=host"], False),
        ([BOM + "export MONITORING_PTP_STACK: none"], False),
        # As Compose applies the value: a final CR dropped, then one pair of
        # enclosing quotes removed, or else a blank-led comment dropped.
        (["MONITORING_PTP_STACK=container\r"], True),
        (["MONITORING_PTP_STACK=host\r"], False),
        (['MONITORING_PTP_STACK="container"'], True),
        (["MONITORING_PTP_STACK='container'"], True),
        (['MONITORING_PTP_STACK="container"\r'], True),
        (['MONITORING_PTP_STACK="host"'], False),
        # (amendment 5) An unterminated quoted value: Compose refuses the file.
        (['MONITORING_PTP_STACK="container'], Refused(3, UNTERMINATED)),
        (["MONITORING_PTP_STACK=container # moved later"], True),
        # (amendment 5) The comment starts at " #" only: a tab-# stays in the value.
        (["MONITORING_PTP_STACK=container\t#note"], False),
        (["MONITORING_PTP_STACK=host # not container"], False),
        (["MONITORING_PTP_STACK=container#note"], False),
        # (amendment 5) The white space ending a value, an em space included,
        # is dropped.
        (["MONITORING_PTP_STACK=container" + EM_SPACE], True),
        # Comments after a real line assign nothing.
        (["MONITORING_PTP_STACK=container", "#MONITORING_PTP_STACK=host",
          "  # MONITORING_PTP_STACK=none", "# export MONITORING_PTP_STACK=host"], True),
        (["MONITORING_PTP_STACK=host", "#MONITORING_PTP_STACK=container",
          "  #MONITORING_PTP_STACK = container"], False),
        # Look-alike names after a real line assign nothing.
        (["MONITORING_PTP_STACK=host", "XMONITORING_PTP_STACK=container",
          "MONITORING_PTP_STACK_X=container", "XMONITORING_PTP_STACK = container",
          "MONITORING_PTP_STACKX = container", "exportMONITORING_PTP_STACK=container",
          "export XMONITORING_PTP_STACK=container"], False),
        (["MONITORING_PTP_STACK=container", "XMONITORING_PTP_STACK=host",
          "MONITORING_PTP_STACK_X=none", "export MONITORING_PTP_STACK_X = host"], True),
        # Another value.
        (["MONITORING_PTP_STACK = containers"], False),
        (["MONITORING_PTP_STACK=ptp-container"], False),
        # (test-hardener) Quotes of two kinds are no pair: (amendment 5) the
        # value is unterminated, the file refused.
        (["MONITORING_PTP_STACK=\"container'"], Refused(3, UNTERMINATED)),
        (["MONITORING_PTP_STACK='container\""], Refused(3, UNTERMINATED)),
        # The comment starts at the first blank-led '#'.
        (["MONITORING_PTP_STACK=container # a # b"], True),
        # A quoted value keeps a blank-led '#' (quotes removed, no comment).
        (['MONITORING_PTP_STACK="container # pinned"'], False),
        (["MONITORING_PTP_STACK='container #x'"], False),
        # A backslash is a character (raw): no escape, no line continuation.
        (["MONITORING_PTP_STACK=contai\\ner"], False),
        (["MONITORING_PTP_STACK=container\\"], False),
        # A BOM starts the file only: on a later line it is part of the name,
        # (amendment 5) which Compose refuses.
        (["MONITORING_PTP_STACK=container", BOM + "MONITORING_PTP_STACK=host"],
         Refused(4, INVALID_NAME)),
        # (test-hardener) A quoted value ends at its closing quote, whatever
        # follows dropped (a comment or text); (amendment 5) a lone quote is
        # unterminated, the file refused.
        (['MONITORING_PTP_STACK="container" # note'], True),
        (["MONITORING_PTP_STACK='container' #x"], True),
        (['MONITORING_PTP_STACK="container"tail'], True),
        (['MONITORING_PTP_STACK="contai"ner'], False),
        (['MONITORING_PTP_STACK="host" container'], False),
        (['MONITORING_PTP_STACK="'], Refused(3, UNTERMINATED)),
        (['MONITORING_PTP_STACK="container" # was "host"'], True),
        # A final CR and the blanks before it dropped first.
        (['MONITORING_PTP_STACK="container" \r'], True),
        (["MONITORING_PTP_STACK=container \t\r"], True),
        (["MONITORING_PTP_STACK='container'\t\r"], True),
    ]
    STACK_IDS = ["spaces", "tabs", "mixed-blanks", "indented", "tab-indented", "export",
                 "indented-export-blanks", "trailing-blanks", "leading-value-blanks",
                 "container-then-spaced-host", "spaced-host-then-export-container",
                 "export-container-then-indented-none", "container-then-empty",
                 "container-then-blanks", "host-then-empty", "none-then-empty-quotes",
                 "no-own-line", "colon", "spaced-colon", "export-colon-tab",
                 "container-then-colon-host", "bom-host", "bom-export-colon-none", "cr",
                 "host-cr", "double-quoted", "single-quoted", "double-quoted-cr",
                 "double-quoted-host", "unbalanced-quote", "comment", "tab-comment",
                 "host-comment-naming-container", "hash-inside",
                 "em-space-end",
                 "container-then-comments", "host-then-comments",
                 "host-then-lookalikes", "container-then-lookalikes", "containers",
                 "ptp-container", "double-then-single-quote", "single-then-double-quote",
                 "two-comments", "double-quoted-hash", "single-quoted-hash", "backslash-inside",
                 "backslash-end", "bom-on-a-later-line", "double-quoted-then-comment",
                 "single-quoted-then-comment", "double-quoted-then-text",
                 "quoted-prefix-then-text", "quoted-host-then-container", "lone-quote",
                 "double-quoted-then-quoted-comment",
                 "double-quoted-blank-cr", "blanks-cr", "single-quoted-tab-cr"]

    # Every locale: TestEnvGrammar's (the reader), TestDeployedEnvRead's (the install).
    @pytest.mark.parametrize(("lines", "stopped"), STACK_LINES, ids=STACK_IDS)
    def test_the_old_stack_is_read_as_compose_reads_it(self, tmp_path, lines, stopped):
        before = _env_deployment(tmp_path / "deploy", lines)
        table = [("monitoring-service", "running"), ("monitoring-service-ptp", "running")]
        result, commands, src, deploy_dir = self._main(tmp_path, "--ptp", "ptp-container",
                                                       containers=table)
        if isinstance(stopped, Refused):
            # (amendment 5) A file Compose refuses: refused before any change,
            # nothing called, the deployment and its containers as they were.
            assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
            assert stub_calls(tmp_path) == []
            assert _errors(result.stderr) == [
                f"[ERROR] {deploy_dir}/.env, line {stopped.line}: {stopped.reason}: "
                "fix or remove it."]
            assert _tree(deploy_dir) == before
            assert _table(tmp_path) == table
            return
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP,
                                   stop=self._stop("monitoring-service") if stopped else None)
        assert _table(tmp_path) == [("monitoring-service", "exited" if stopped else "running"),
                                    ("monitoring-service-ptp", "running")]
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == "ptp-container"

    # ---- the old container's name

    CONTAINER_LINES = [
        (["MONITORING_CONTAINER=mon-a", "MONITORING_CONTAINER=mon-b"], "mon-b"),
        (["MONITORING_CONTAINER=mon-b", "MONITORING_CONTAINER = mon-a"], "mon-a"),
        (["MONITORING_CONTAINER=mon-a", "#MONITORING_CONTAINER=mon-b",
          "  # MONITORING_CONTAINER=mon-b"], "mon-a"),
        (["MONITORING_CONTAINER = mon-a"], "mon-a"),
        (["MONITORING_CONTAINER\t=\tmon-a"], "mon-a"),
        (["  export   MONITORING_CONTAINER=mon-a \t"], "mon-a"),
        (["MONITORING_CONTAINER=\t mon-a"], "mon-a"),
        (["MONITORING_CONTAINER=mon-a", "XMONITORING_CONTAINER=mon-b",
          "MONITORING_CONTAINER_X=mon-b", "MONITORING_CONTAINERX = mon-b",
          "exportMONITORING_CONTAINER=mon-b", "export XMONITORING_CONTAINER=mon-b"], "mon-a"),
        # Missing or empty: the default name.
        ([], "monitoring-service"),
        (["MONITORING_CONTAINER="], "monitoring-service"),
        (["MONITORING_CONTAINER=mon-a", "MONITORING_CONTAINER = "], "monitoring-service"),
        (["MONITORING_CONTAINER=mon-a", "MONITORING_CONTAINER=\t "], "monitoring-service"),
        (["#MONITORING_CONTAINER=mon-a", "XMONITORING_CONTAINER=mon-b"], "monitoring-service"),
        # As Compose applies it (amendment 4 additions).
        (["MONITORING_CONTAINER='old.ctl'"], "old.ctl"),
        (['MONITORING_CONTAINER="mon-a"\r'], "mon-a"),
        (["MONITORING_CONTAINER=mon-a\r"], "mon-a"),
        (["MONITORING_CONTAINER=mon-a # renamed later"], "mon-a"),
        (["MONITORING_CONTAINER: mon-a"], "mon-a"),
        (["MONITORING_CONTAINER=mon-b", "export MONITORING_CONTAINER : mon-a"], "mon-a"),
        ([BOM + "MONITORING_CONTAINER=mon-a", "MONITORING_PTP_STACK=container"], "mon-a"),
        (['MONITORING_CONTAINER=""'], "monitoring-service"),
        (["MONITORING_CONTAINER=mon-a", "MONITORING_CONTAINER=''"], "monitoring-service"),
        # (test-hardener) A quoted name ends at its closing quote; a final CR
        # and the blanks before it dropped first.
        (['MONITORING_CONTAINER="mon-a" # renamed later'], "mon-a"),
        (["MONITORING_CONTAINER='old.ctl' #x"], "old.ctl"),
        (['MONITORING_CONTAINER="mon-a"b'], "mon-a"),
        (["MONITORING_CONTAINER='mon-a' # was 'mon-b'"], "mon-a"),
        (["MONITORING_CONTAINER=mon-a \r"], "mon-a"),
        (["MONITORING_CONTAINER='mon-a' \t\r"], "mon-a"),
    ]
    CONTAINER_IDS = ["two-last-wins", "spaced-last-wins", "comments-after", "spaces", "tabs",
                     "indented-export-trailing-blanks", "leading-value-blanks", "lookalikes-after",
                     "missing", "empty", "last-empty", "last-blanks", "comment-and-lookalike-only",
                     "single-quoted-dotted", "double-quoted-cr", "cr", "comment", "colon",
                     "export-spaced-colon-last", "bom", "empty-quotes", "last-empty-quotes",
                     "double-quoted-then-comment", "single-quoted-dotted-then-comment",
                     "double-quoted-then-text", "single-quoted-then-quoted-comment", "blank-cr",
                     "single-quoted-blanks-cr"]

    @pytest.mark.parametrize(("lines", "old"), CONTAINER_LINES, ids=CONTAINER_IDS)
    def test_the_old_container_is_read_as_compose_reads_it(self, tmp_path, lines, old):
        # Every candidate runs: only the old .env's own name is stopped.
        # (A BOM case carries its own stack line: the BOM starts the file.)
        _env_deployment(tmp_path / "deploy", lines if lines and lines[0].startswith(BOM)
                        else ["MONITORING_PTP_STACK=container", *lines])
        names = ["monitoring-service", "mon-a", "mon-b", "mon-a-ptp", "monitoring-service-ptp",
                 "mon-new", "old.ctl", "oldXctl"]
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container",
            env={"MONITORING_CONTAINER": "mon-new"}, containers=[(name, "running") for name in names])
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP,
                                   stop=self._stop(old))
        assert _table(tmp_path) == [(name, "exited" if name == old else "running")
                                    for name in names]
        assert _env_file(deploy_dir)["MONITORING_CONTAINER"] == "mon-new"

    # ---- a renamed deployment

    HOW = {"option": (["--ptp", "ptp-container"], {}),
           "variable": ([], {"PTP_STACK": "ptp-container"}),
           "ptp-only": (["--ptp-only"], {})}

    @pytest.mark.parametrize("old", ["mon-old", "mon.old"])
    @pytest.mark.parametrize("new", [None, "mon-new"], ids=["new-default", "new-renamed"])
    @pytest.mark.parametrize("how", list(HOW))
    def test_a_renamed_deployment_stops_its_old_container_before_up(self, tmp_path, old, new,
                                                                    how):
        # The old .env's container runs the stack: stopped before up, whatever
        # the new name; the decoys (its -ptp twin, the default and the new
        # names, a name its dot would match) keep running.
        _env_deployment(tmp_path / "deploy", [f"MONITORING_CONTAINER={old}",
                                              "MONITORING_PTP_STACK=container"])
        names = [old, f"{old}-ptp", "monitoring-service", "mon-new", "monXold"]
        args, env = self.HOW[how]
        result, commands, src, deploy_dir = self._main(
            tmp_path, *args, env={**env, **({} if new is None else {"MONITORING_CONTAINER": new})},
            containers=[(name, "running") for name in names])
        assert result.returncode == 0, result.stderr
        if how == "ptp-only":
            assert commands == TestPtpContainer._ptp_only(src, deploy_dir, stop=self._stop(old))
        else:
            assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP,
                                       stop=self._stop(old))
        assert _table(tmp_path) == [(name, "exited" if name == old else "running")
                                    for name in names]

    @pytest.mark.parametrize(("old", "table"), [
        ("mon-old", [("mon-old", "exited"), ("mon-old-ptp", "running"),
                     ("monitoring-service", "running"), ("mon-new", "running")]),
        ("mon-old", [("mon-old", "created"), ("x-mon-old", "running"),
                     ("monitoring-service", "running"), ("mon-new", "running")]),
        ("mon-old", [("mon-old-ptp", "running"), ("old-mon-old", "running"),
                     ("monitoring-service", "running"), ("mon-new", "running")]),
        # Its dot is no wildcard: monXold is another container.
        ("mon.old", [("mon.old", "exited"), ("monXold", "running"),
                     ("monitoring-service", "running"), ("mon-new", "running")]),
    ], ids=["exited", "created", "absent", "dot-exited-lookalike-running"])
    @pytest.mark.parametrize("how", list(HOW))
    def test_an_old_container_not_running_is_not_stopped(self, tmp_path, old, table, how):
        _env_deployment(tmp_path / "deploy", [f"MONITORING_CONTAINER={old}",
                                              "MONITORING_PTP_STACK=container"])
        args, env = self.HOW[how]
        result, commands, src, deploy_dir = self._main(
            tmp_path, *args, env={**env, "MONITORING_CONTAINER": "mon-new"}, containers=table)
        assert result.returncode == 0, result.stderr
        assert not [c for c in stub_calls(tmp_path) if c.startswith("docker stop")]
        if how == "ptp-only":
            assert commands == TestPtpContainer._ptp_only(src, deploy_dir)
        else:
            assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP)
        assert _table(tmp_path) == table

    @pytest.mark.parametrize("old_stack", ["MONITORING_PTP_STACK=host", "MONITORING_PTP_STACK=none",
                                           "MONITORING_PTP_STACK=ptp-container",
                                           "MONITORING_PTP_STACK=", None],
                             ids=["host", "none", "ptp-container", "empty", "no-line"])
    @pytest.mark.parametrize("how", list(HOW))
    def test_only_an_old_container_stack_stops_after_a_rename(self, tmp_path, old_stack, how):
        # Missing or empty, the stack is the manifest's default, container
        # (amendment 4 additions): the old container stops; another one, none.
        _env_deployment(tmp_path / "deploy", ["MONITORING_CONTAINER=mon-old",
                                              *([old_stack] if old_stack else [])])
        names = ["mon-old", "monitoring-service", "mon-new"]
        args, env = self.HOW[how]
        result, commands, src, deploy_dir = self._main(
            tmp_path, *args, env={**env, "MONITORING_CONTAINER": "mon-new"},
            containers=[(name, "running") for name in names])
        assert result.returncode == 0, result.stderr
        stopped = old_stack in ("MONITORING_PTP_STACK=", None)
        stop = self._stop("mon-old") if stopped else None
        if how == "ptp-only":
            assert commands == TestPtpContainer._ptp_only(src, deploy_dir, stop=stop)
        else:
            assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP, stop=stop)
        assert _table(tmp_path) == [(name, "exited" if stopped and name == "mon-old"
                                     else "running") for name in names]

    @pytest.mark.parametrize("stack", ["container", "host", "none"])
    def test_another_new_stack_stops_nothing_after_a_rename(self, tmp_path, stack):
        _env_deployment(tmp_path / "deploy", ["MONITORING_CONTAINER=mon-old",
                                              "MONITORING_PTP_STACK=container"])
        names = ["mon-old", "monitoring-service", "mon-new"]
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", stack, env={"MONITORING_CONTAINER": "mon-new"},
            containers=[(name, "running") for name in names],
            **({"active": HOST_UNITS} if stack == "host" else {}))
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir)
        assert _table(tmp_path) == [(name, "running") for name in names]

    @pytest.mark.parametrize("old", ["monitoring-service", "mon-old"])
    @pytest.mark.parametrize("how", list(HOW))
    def test_a_restarting_old_container_is_stopped_too(self, tmp_path, old, how):
        # Running or restarting (one probe, both status filters); its -ptp
        # twin restarting and the new name running are left alone.
        _env_deployment(tmp_path / "deploy", ["MONITORING_PTP_STACK=container",
                                              f"MONITORING_CONTAINER={old}"])
        table = [(old, "restarting"), (f"{old}-ptp", "restarting"), ("mon-new", "running")]
        args, env = self.HOW[how]
        result, commands, src, deploy_dir = self._main(
            tmp_path, *args, env={**env, "MONITORING_CONTAINER": "mon-new"}, containers=table)
        assert result.returncode == 0, result.stderr
        if how == "ptp-only":
            assert commands == TestPtpContainer._ptp_only(src, deploy_dir, stop=self._stop(old))
        else:
            assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP,
                                       stop=self._stop(old))
        # (C12) One probe of the old name, both status filters (its labels:
        # TestOwnOldContainer).
        probes = [c.split() for c in stub_calls(tmp_path)
                  if c.startswith("docker ps") and f"name=^{old}$" in c.split()]
        assert len(probes) == 1, stub_calls(tmp_path)
        assert {"status=running", "status=restarting"} <= set(probes[0]), probes
        assert _table(tmp_path) == [(old, "exited"), *table[1:]]

    @pytest.mark.parametrize("state", ["exited", "created", "paused", "dead"])
    def test_an_old_container_in_another_state_is_not_stopped(self, tmp_path, state):
        _env_deployment(tmp_path / "deploy", ["MONITORING_PTP_STACK=container",
                                              "MONITORING_CONTAINER=mon-old"])
        table = [("mon-old", state), ("mon-old-ptp", "restarting"), ("monitoring-service",
                                                                     "running")]
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env={"MONITORING_CONTAINER": "mon-new"},
            containers=table)
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP)
        assert _table(tmp_path) == table

    @pytest.mark.parametrize(("old", "lookalike"), [
        ("[m]on-old", "mon-old"), ("mon+old", "monnold"), ("x|mon-old", "mon-old"),
    ], ids=["bracket-class", "plus", "alternation"])
    def test_an_old_name_docker_cannot_hold_stops_nothing(self, tmp_path, old, lookalike):
        # (test-hardener) No container can bear it, so none runs under it:
        # nothing stopped and the run goes on, even when a running container
        # matches it read as a regular expression (docker's name filter).
        _env_deployment(tmp_path / "deploy", ["MONITORING_PTP_STACK=container",
                                              f"MONITORING_CONTAINER={old}"])
        table = [(lookalike, "running"), ("monitoring-service", "running")]
        result, commands, src, deploy_dir = self._main(tmp_path, "--ptp", "ptp-container",
                                                       containers=table)
        assert result.returncode == 0, result.stderr
        assert not [c for c in stub_calls(tmp_path) if c.startswith("docker stop")]
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP)
        assert _table(tmp_path) == table

    # ---- the probe and the stop before any file is written

    def _order_main(self, tmp_path, *args, env=None, fail=(), containers=()):
        """main with a docker stub copying the deployment directory when the
        first ``docker ps`` (``at-ps``), ``docker stop`` (``at-stop``) and ``up``
        (``at-up``) run, and failing the verbs ``fail``."""
        deploy_dir = tmp_path / "deploy"
        probe = tmp_path / "order-bin"
        probe.mkdir()
        write_docker_stub(probe, probe, calls=tmp_path / CALLS_LOG,
                          containers=tmp_path / CONTAINERS, other="print",
                          snapshot=[deploy_dir, tmp_path / "at-up"],
                          snapshot_at=[["ps", deploy_dir, tmp_path / "at-ps"],
                                       ["stop", deploy_dir, tmp_path / "at-stop"]],
                          # (C12) "ps": the old container's probe (the
                          # service label filter), not the earlier name checks.
                          fail_commands=[verb for verb in fail if verb != "ps"],
                          fail_matching=([r"^ps .*label=com\.docker\.compose\.service=monitoring"]
                                         if "ps" in fail else []))
        result, commands, src = call(
            tmp_path, f"PATH={shlex.quote(str(probe))}:$PATH; main {shlex.join(args)}",
            {"MONITORING_DOCKER_DIR": str(deploy_dir), **(env or {})},
            containers=[_compose_table([row])[0] if isinstance(row, tuple) else row
                        for row in containers])
        return result, commands, src, deploy_dir

    ORDER_RUNS = {
        "ppk2": ({}, "ppk2"),
        "ppk2-renamed": ({"MONITORING_CONTAINER": "mon-new"}, "ppk2"),
        "mv2-beside": (None, "ppk2,adecwatts"),
    }

    @pytest.mark.parametrize("run", list(ORDER_RUNS))
    @pytest.mark.parametrize("state", ["running", "exited"])
    def test_the_probe_and_the_stop_see_the_old_deployment_untouched(self, tmp_path, mv2, run,
                                                                     state):
        env, drivers = self.ORDER_RUNS[run]
        env = mv2.env(drivers) if env is None else env
        before = _old_deployment(tmp_path / "deploy", "container")
        result, _, _, deploy_dir = self._order_main(
            tmp_path, "--ptp", "ptp-container", env=env,
            containers=[("monitoring-service", state)])
        assert result.returncode == 0, result.stderr
        assert _tree(tmp_path / "at-ps") == before
        if state == "running":
            assert _tree(tmp_path / "at-stop") == before
        else:
            assert not (tmp_path / "at-stop").exists()
        # The control: the new files were written by up.
        assert _tree(tmp_path / "at-up") == _tree(deploy_dir) != before

    @pytest.mark.parametrize("fail", ["ps", "stop"])
    @pytest.mark.parametrize("run", list(ORDER_RUNS))
    def test_a_failing_probe_or_stop_ends_the_run_before_any_file(self, tmp_path, mv2, run,
                                                                  fail):
        env, drivers = self.ORDER_RUNS[run]
        env = mv2.env(drivers) if env is None else env
        before = _old_deployment(tmp_path / "deploy", "container")
        result, commands, _, deploy_dir = self._order_main(
            tmp_path, "--ptp", "ptp-container", env=env, fail=[fail],
            containers=_compose_table([("monitoring-service", "running")]))
        assert result.returncode != 0, result.stdout + result.stderr
        # The failing call was made (the control), then nothing: no up, the
        # deployment directory byte for byte, no new file, the container on.
        verbs = [c.split()[1] for c in stub_calls(tmp_path) if c.startswith("docker ")]
        assert fail in verbs
        assert not [c for c in commands if " up " in f" {c} "], commands
        assert _tree(deploy_dir) == before
        assert not (tmp_path / "at-up").exists()
        assert _table(tmp_path) == [("monitoring-service", "running")]

    def test_the_stop_comes_after_the_retirement_and_before_up_after_a_rename(self, tmp_path):
        _env_deployment(tmp_path / "deploy", ["MONITORING_CONTAINER=mon-old",
                                              "MONITORING_PTP_STACK=container"])
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container",
            env={"STOP_HOST_PTP": "1", "MONITORING_CONTAINER": "mon-new"},
            enabled=["pps-enable.service"],
            containers=[("mon-old", "running"), ("mon-new", "running")])
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP,
                                   retire="systemctl disable --now pps-enable.service",
                                   stop=self._stop("mon-old"))


class TestPtpStackExported:
    """MONITORING_PTP_STACK reaches Compose as the stack validated, never as inherited (amendment 4).

    install-docker.sh exports it with the stack it validated before the build
    and ``compose up``: an inherited MONITORING_PTP_STACK (set, or set but
    empty) never reaches Compose, which interpolates it into the files.
    """

    def _main(self, tmp_path, *args, env=None, **kwargs):
        """main with a docker stub recording MONITORING_PTP_STACK in each call's
        environment; returns the process, the commands, the deployment directory,
        and the compose calls that build, start or list, with what they saw."""
        deploy_dir = tmp_path / "deploy"
        record = tmp_path / "compose-environment.jsonl"
        probe = tmp_path / "record-bin"
        probe.mkdir()
        write_docker_stub(probe, probe, calls=tmp_path / CALLS_LOG,
                          containers=tmp_path / CONTAINERS, other="print",
                          env_record=[record, ["MONITORING_PTP_STACK"]])
        result, commands, _ = call(
            tmp_path, f"PATH={shlex.quote(str(probe))}:$PATH; main {shlex.join(args)}",
            {"MONITORING_DOCKER_DIR": str(deploy_dir), **(env or {})}, **kwargs)
        seen = [json.loads(line) for line in record.read_text().splitlines()] \
            if record.exists() else []
        compose = [(entry["args"], entry["env"]["MONITORING_PTP_STACK"]) for entry in seen
                   if entry["args"][:1] == ["compose"]
                   and {"build", "up", "ps"} & set(entry["args"])]
        return result, commands, deploy_dir, compose

    CASES = [
        (["--ptp", "none"], {}, "container", "none", {}),
        (["--ptp", "host"], {}, "container", "host", {"active": HOST_UNITS}),
        (["--ptp", "ptp-container"], {}, "container", "ptp-container", {}),
        (["--ptp", "container"], {}, "ptp-container", "container", {}),
        ([], {}, "none", "container", {}),
        ([], {"PTP_STACK": "none"}, "container", "none", {}),
        (["--ptp-only"], {}, "container", "ptp-container", {}),
    ]
    CASE_IDS = ["none", "host", "ptp-container", "container", "default", "variable-none",
                "ptp-only"]

    @pytest.mark.parametrize("inherited", ["set", "empty", "unset"])
    @pytest.mark.parametrize(("args", "env", "value", "stack", "kwargs"), CASES, ids=CASE_IDS)
    def test_compose_sees_the_stack_validated(self, tmp_path, args, env, value, stack, kwargs,
                                              inherited):
        env = dict(env)
        if inherited != "unset":
            env["MONITORING_PTP_STACK"] = value if inherited == "set" else ""
        result, _, deploy_dir, compose = self._main(tmp_path, *args, env=env, **kwargs)
        assert result.returncode == 0, result.stderr
        # The build, up and ps all ran (the control), each seeing the stack.
        verbs = [next(verb for verb in ("build", "up", "ps") if verb in words)
                 for words, _ in compose]
        assert verbs == ["build", "up", "ps"], compose
        assert [seen for _, seen in compose] == [stack] * 3, compose
        # up and ps word by word: each file its own -f and path.
        names = ([PTP_FILE] if args == ["--ptp-only"] else
                 ["docker-compose.yml", *([PTP_FILE] if stack == "ptp-container" else [])])
        files = [word for name in names for word in ("-f", f"{deploy_dir}/{name}")]
        assert [words for words, _ in compose][1:] == [
            ["compose", "-p", "monitoring", *files, *UP.split()],
            ["compose", "-p", "monitoring", *files, "ps"]]
        assert _env_file(deploy_dir)["MONITORING_PTP_STACK"] == stack

    @pytest.mark.parametrize("inherited", ["container", ""], ids=["container", "empty"])
    def test_with_the_mv2_alone_compose_sees_none(self, tmp_path, mv2, inherited):
        result, _, _, compose = self._main(
            tmp_path, env={**mv2.env("adecwatts"), "MONITORING_PTP_STACK": inherited})
        assert result.returncode == 0, result.stderr
        assert [seen for _, seen in compose] == ["none"] * 3, compose


# ------------------------------ ADR 0019 amendment 4: a TOML the deployment writes ----

RECORDS_CONFIG = {"adecwatts": "ADECWATTS_CONFIG", "mcp39f": "MCP39F_CONFIG"}
# A records driver's TOML that is a file the deployment writes ({var}, {value}
# as given, {dir} the deployment directory as given, {file} the file's name),
# and a <driver>.toml in place that is not a regular file.
SELF_COPY = ("[ERROR] {var}={value} is {dir}/{file}, which the deployment writes: give the "
             "original TOML or a copy elsewhere.")
NOT_REGULAR = "[ERROR] {dir}/{driver}.toml exists and is not a regular file: remove it first."
# (the driver whose TOML is at fault, DRIVERS): each records driver alone,
# beside the PPK2 (the privileged overrides), and both selected.
SELECTIONS = [("adecwatts", "adecwatts"), ("mcp39f", "mcp39f"), ("adecwatts", "ppk2,adecwatts"),
              ("mcp39f", "ppk2,mcp39f"), ("adecwatts", "adecwatts,mcp39f"),
              ("mcp39f", "adecwatts,mcp39f")]
SELECTION_IDS = ["mv2-alone", "mcp39f-alone", "mv2-beside", "mcp39f-beside", "both-mv2",
                 "both-mcp39f"]


def _written(drivers: str) -> list[str]:
    """The files the deployment writes in its directory, ``drivers`` selected: the
    manifest, the .env, the PTP container's file (whatever the stack), each selected
    records driver's override in the form deployed and its TOML copy."""
    names = drivers.split(",")
    records = [driver for driver in ("adecwatts", "mcp39f") if driver in names]
    suffix = "-privileged" if set(names) - set(records) else ""
    return ["docker-compose.yml", ".env", PTP_FILE,
            *[f"docker-compose.{driver}{suffix}.yml" for driver in records],
            *[f"{driver}.toml" for driver in records]]


# How the TOML given is a written file: the same path, a hard link of it, a
# link to it, the written file a link to the TOML (not for a <driver>.toml: that
# is the not-a-regular-file refusal), the same path through a deployment
# directory given with '..' over a parent that does not exist yet, or given as
# a link to the directory.
SELF_COPY_FORMS = ["same-path", "hard-link", "link-to-it", "deployed-as-a-link",
                   "dot-dot-over-a-missing-parent", "linked-deploy-dir",
                   "linked-deploy-dir-dot-dot-over-a-missing-child", "hard-link-via-dot-dot",
                   "deployed-as-a-link-via-dot-dot"]
# Each written file in the first two forms; every form of one file, the .env, for
# either driver, both selected.
SELF_COPY_CASES = [
    pytest.param(driver, drivers, name, form, id=f"{selection}-{name}-{form}")
    for (driver, drivers), selection in zip(SELECTIONS, SELECTION_IDS)
    for name in _written(drivers)
    for form in (SELF_COPY_FORMS if name == ".env" and drivers == "adecwatts,mcp39f"
                 else SELF_COPY_FORMS[:2])]


def _not_written(driver: str, drivers: str) -> list[str]:
    """(test-hardener) Names of the deployment directory this run does not write,
    ``drivers`` selected: ``driver``'s override in the form not deployed, and each
    records driver not selected's overrides (both forms) and TOML copy."""
    names = drivers.split(",")
    privileged = bool(set(names) - {"adecwatts", "mcp39f"})
    other = [f"docker-compose.{driver}{'' if privileged else '-privileged'}.yml"]
    for unselected in ("adecwatts", "mcp39f"):
        if unselected not in names:
            other += [f"{unselected}.toml", f"docker-compose.{unselected}.yml",
                      f"docker-compose.{unselected}-privileged.yml"]
    return other


NOT_WRITTEN_CASES = [(driver, drivers, name) for driver, drivers in SELECTIONS
                     for name in _not_written(driver, drivers)]
NOT_WRITTEN_IDS = [f"{selection}-{name}" for (driver, drivers), selection
                   in zip(SELECTIONS, SELECTION_IDS) for name in _not_written(driver, drivers)]


@pytest.mark.usefixtures("installer_copy")
class TestRecordsTomlSelfCopy:
    """A records driver's TOML that is a file the deployment writes is refused (amendment 4).

    ADECWATTS_CONFIG or MCP39F_CONFIG naming the same file as one the
    deployment writes in its directory (docker-compose.yml, .env, each
    selected records driver's override as deployed, its <driver>.toml, and
    docker-compose.ptp.yml whatever the stack), by inode (a hard link) or by
    path once ``.``/``..`` and symlinks are resolved (the directory may not
    exist yet), would be overwritten before or while it is copied: refused.
    So is a <driver>.toml in place that is not a regular file (a directory, a
    symlink, a fifo). Both before the root check and any change, after every
    selected driver's own checks (those keep their order and win).
    """

    def _run(self, tmp_path, env, docker_dir, *, root=True, args=()):
        """main, MONITORING_DOCKER_DIR ``docker_dir`` (as given), docker's probe
        watching tmp_path/deploy; ``root`` False: a root check exiting 17. The
        deployment's container runs."""
        result, commands, src = call(
            tmp_path, _probe_docker(tmp_path, tmp_path / "deploy") + ("" if root else NOT_ROOT)
            + f"main {shlex.join(args)}", {**env, "MONITORING_DOCKER_DIR": docker_dir},
            containers=_compose_table([("monitoring-service", "running")]))
        return result, commands, src

    @staticmethod
    def _holder(driver: str, mv2: Mv2, meter: Meter):
        return {"adecwatts": mv2, "mcp39f": meter}[driver]

    @staticmethod
    def _snapshot(directory: Path) -> dict[str, bytes | str]:
        """``directory``'s entries: a regular file's content, else its kind (a
        link, a directory, a fifo), never opened."""
        kinds = {}
        for entry in sorted(directory.iterdir()):
            mode = os.lstat(entry).st_mode
            kinds[entry.name] = (entry.read_bytes() if stat.S_ISREG(mode) else
                                 "link" if stat.S_ISLNK(mode) else
                                 "directory" if stat.S_ISDIR(mode) else
                                 "fifo" if stat.S_ISFIFO(mode) else "other")
        return kinds

    def _refused(self, tmp_path, result, commands, before, error, mv2, meter):
        """Refused with ``error`` alone, before any change: no docker or unit call
        (but the units' queries), the deployment in place as it was (its container
        not stopped), the TOMLs unchanged, no directory made."""
        assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
        assert _changes(tmp_path) == []
        assert self._snapshot(tmp_path / "deploy") == before
        assert not (tmp_path / "at-up").exists()
        assert _errors(result.stderr) == [error], result.stderr
        assert _table(tmp_path) == [("monitoring-service", "running")]
        assert mv2.toml.read_bytes() == mv2.content and meter.toml.read_bytes() == meter.content
        assert not (tmp_path / "new").exists()

    @pytest.mark.parametrize(("driver", "drivers", "name", "form"), SELF_COPY_CASES)
    def test_a_toml_the_deployment_writes_is_refused(self, tmp_path, mv2, meter, driver,
                                                     drivers, name, form):
        deploy = tmp_path / "deploy"
        _old_deployment(deploy, "container")
        holder = self._holder(driver, mv2, meter)
        target = deploy / name
        env = _records_env(drivers, mv2, meter)
        docker_dir = str(deploy)
        if form.endswith("-via-dot-dot"):
            # The directory reached as it will be: <a>/missing/../deploy.
            docker_dir = f"{tmp_path}/new/../deploy"
        if form.startswith("hard-link"):
            target.unlink(missing_ok=True)
            os.link(holder.toml, target)
            value = str(holder.toml)
        elif form.startswith("deployed-as-a-link"):
            target.unlink(missing_ok=True)
            target.symlink_to(holder.toml)
            value = str(holder.toml)
        else:
            # A readable file there (the manifest and the .env in place are).
            if not target.exists():
                target.write_bytes(holder.content)
            value = str(target)
            if form == "link-to-it":
                links = tmp_path / "etc-monitoring"
                links.mkdir()
                (links / f"{driver}.toml").symlink_to(target)
                value = str(links / f"{driver}.toml")
            elif form == "dot-dot-over-a-missing-parent":
                docker_dir = f"{tmp_path}/new/../deploy"
            elif form == "linked-deploy-dir":
                (tmp_path / "deploy-link").symlink_to(deploy)
                docker_dir = str(tmp_path / "deploy-link")
            elif form == "linked-deploy-dir-dot-dot-over-a-missing-child":
                # A link to the directory, then '..' over a child not made
                # yet: mkdir -p ends in the link's target, as resolving
                # the link first does (never read lexically, which would
                # give the link's own directory).
                (tmp_path / "deploy-link").symlink_to(deploy)
                docker_dir = f"{tmp_path}/deploy-link/new/.."
        env[RECORDS_CONFIG[driver]] = value
        before = self._snapshot(deploy)
        # The root check would exit 17: refused before it.
        result, commands, _ = self._run(tmp_path, env, docker_dir, root=False)
        # (C10) The message names the deployment directory physically resolved.
        self._refused(tmp_path, result, commands, before,
                      SELF_COPY.format(var=RECORDS_CONFIG[driver], value=value,
                                       dir=os.path.realpath(deploy), file=name), mv2, meter)

    @pytest.mark.parametrize("given", ["direct", "via-dot-dot"])
    @pytest.mark.parametrize("kind", ["directory", "link-to-a-file", "dangling-link", "fifo"])
    @pytest.mark.parametrize(("driver", "drivers"), SELECTIONS, ids=SELECTION_IDS)
    def test_a_driver_toml_in_place_that_is_no_regular_file_is_refused(self, tmp_path, mv2, meter,
                                                                       driver, drivers, kind,
                                                                       given):
        # via-dot-dot: the directory given as <a>/missing/../deploy, reached
        # as it will be; (C10) the message names it physically resolved.
        deploy = tmp_path / "deploy"
        _old_deployment(deploy, "container")
        place = deploy / f"{driver}.toml"
        if kind == "directory":
            place.mkdir()
        elif kind == "link-to-a-file":
            other = tmp_path / "another.toml"
            other.write_text("# another TOML\n")
            place.symlink_to(other)
        elif kind == "dangling-link":
            place.symlink_to(tmp_path / "gone.toml")
        else:
            os.mkfifo(place)
        before = self._snapshot(deploy)
        assert before[place.name] == {"directory": "directory", "fifo": "fifo"}.get(kind, "link")
        docker_dir = str(deploy) if given == "direct" else f"{tmp_path}/new/../deploy"
        result, commands, _ = self._run(tmp_path, _records_env(drivers, mv2, meter), docker_dir,
                                        root=False)
        self._refused(tmp_path, result, commands, before,
                      NOT_REGULAR.format(dir=os.path.realpath(deploy), driver=driver), mv2, meter)

    @pytest.mark.parametrize(("drivers", "fault", "broken", "expected"), [
        # The faulty TOML's own driver's port missing: its refusal.
        ("adecwatts", "adecwatts", ("ADECWATTS_PORT", None), MV2_NEEDS_PORT),
        ("mcp39f", "mcp39f", ("MCP39F_PORT", None), MCP39F_NEEDS_PORT),
        # The other selected driver's settings missing: its refusal, the
        # self-copy check coming after every selected driver's own.
        ("adecwatts,mcp39f", "adecwatts", ("MCP39F_CONFIG", None), MCP39F_NEEDS_CONFIG),
        ("adecwatts,mcp39f", "adecwatts", ("MCP39F_PORT", None), MCP39F_NEEDS_PORT),
        ("adecwatts,mcp39f", "mcp39f", ("ADECWATTS_PORT", None), MV2_NEEDS_PORT),
        ("ppk2,adecwatts,mcp39f", "adecwatts", ("MCP39F_CONFIG", None), MCP39F_NEEDS_CONFIG),
        # A stray setting of a driver not selected.
        ("adecwatts", "adecwatts", ("MCP39F_CONFIG", "meter"), MCP39F_WITHOUT_IT),
        ("ppk2,mcp39f", "mcp39f", ("ADECWATTS_PORT", "mv2"), MV2_WITHOUT_IT),
    ], ids=["own-port", "mcp39f-own-port", "mcp39f-config-after-mv2", "mcp39f-port-after-mv2",
            "mv2-port-before-mcp39f", "beside-mcp39f-config", "stray-mcp39f", "stray-mv2"])
    @pytest.mark.parametrize("how", ["self-copy", "not-a-regular-file"])
    def test_the_drivers_own_checks_come_first(self, tmp_path, mv2, meter, drivers, fault, broken,
                                               expected, how):
        deploy = tmp_path / "deploy"
        _old_deployment(deploy, "container")
        env = _records_env(drivers, mv2, meter)
        if how == "self-copy":
            env[RECORDS_CONFIG[fault]] = str(deploy / ".env")
        else:
            (deploy / f"{fault}.toml").mkdir()
        name, value = broken
        if value is None:
            env.pop(name, None)
        else:
            env[name] = {"meter": str(meter.toml), "mv2": str(mv2.port)}[value]
        before = self._snapshot(deploy)
        result, commands, _ = self._run(tmp_path, env, str(deploy), root=False)
        self._refused(tmp_path, result, commands, before, expected.format(drivers), mv2, meter)

    @pytest.mark.parametrize("where", ["elsewhere", "other-name-in-the-deploy-dir",
                                       "same-name-elsewhere", "hard-linked-elsewhere",
                                       "linked-from-the-deploy-dir"])
    @pytest.mark.parametrize(("driver", "drivers"), SELECTIONS, ids=SELECTION_IDS)
    def test_a_toml_elsewhere_is_deployed(self, tmp_path, mv2, meter, driver, drivers, where):
        # The controls: a redeployment over earlier TOML copies (regular files),
        # the TOML anywhere the deployment does not write.
        deploy = tmp_path / "deploy"
        _old_deployment(deploy, "container")
        records = [d for d in ("adecwatts", "mcp39f") if d in drivers.split(",")]
        for record in records:
            (deploy / f"{record}.toml").write_text("# the earlier copy\n")
        holder = self._holder(driver, mv2, meter)
        env = _records_env(drivers, mv2, meter)
        if where == "other-name-in-the-deploy-dir":
            (deploy / "bench.toml").write_bytes(holder.content)
            env[RECORDS_CONFIG[driver]] = str(deploy / "bench.toml")
        elif where == "same-name-elsewhere":
            other = tmp_path / "other"
            other.mkdir()
            (other / f"{driver}.toml").write_bytes(holder.content)
            env[RECORDS_CONFIG[driver]] = str(other / f"{driver}.toml")
        elif where == "hard-linked-elsewhere":
            os.link(holder.toml, tmp_path / "hard-linked.toml")
        elif where == "linked-from-the-deploy-dir":
            # A link in the deployment directory under a name it does not write.
            (deploy / "current.toml").symlink_to(holder.toml)
            env[RECORDS_CONFIG[driver]] = str(deploy / "current.toml")
        result, commands, _ = self._run(tmp_path, env, str(deploy))
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == [], result.stderr
        assert [c for c in commands if " up -d " in c], commands
        for record in records:
            copy = deploy / f"{record}.toml"
            assert not copy.is_symlink()
            assert copy.read_bytes() == self._holder(record, mv2, meter).content
        assert holder.toml.read_bytes() == holder.content

    @pytest.mark.parametrize(("driver", "drivers", "name"), NOT_WRITTEN_CASES,
                             ids=NOT_WRITTEN_IDS)
    def test_a_toml_under_a_name_this_run_does_not_write_is_deployed(self, tmp_path, mv2, meter,
                                                                     driver, drivers, name):
        # (test-hardener) Only the selected drivers' overrides, in the form
        # deployed, and their TOML copies are written: a TOML in the
        # deployment directory under the other form's name, or under a name of
        # a records driver not selected, is no self-copy. Deployed, left as is.
        deploy = tmp_path / "deploy"
        _old_deployment(deploy, "container")
        holder = self._holder(driver, mv2, meter)
        (deploy / name).write_bytes(holder.content)
        env = {**_records_env(drivers, mv2, meter), RECORDS_CONFIG[driver]: str(deploy / name)}
        result, commands, _ = self._run(tmp_path, env, str(deploy))
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == [], result.stderr
        assert [c for c in commands if " up -d " in c], commands
        assert (deploy / f"{driver}.toml").read_bytes() == holder.content
        assert (deploy / name).read_bytes() == holder.content
        assert not (deploy / name).is_symlink()

    @pytest.mark.parametrize(("driver", "drivers"), SELECTIONS, ids=SELECTION_IDS)
    def test_a_relative_toml_named_like_an_option_is_deployed(self, tmp_path, mv2, meter, driver,
                                                             drivers):
        # A readable TOML named -lab.toml, given relative from its directory:
        # copied as a file (cp --), not read as an option.
        conf = tmp_path / "conf"
        conf.mkdir()
        holder = self._holder(driver, mv2, meter)
        (conf / "-lab.toml").write_bytes(holder.content)
        deploy = tmp_path / "deploy"
        env = {**_records_env(drivers, mv2, meter), RECORDS_CONFIG[driver]: "-lab.toml",
               "MONITORING_DOCKER_DIR": str(deploy)}
        result, commands, _ = call(
            tmp_path, _probe_docker(tmp_path, deploy) + f"cd {shlex.quote(str(conf))}; main", env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == [], result.stderr
        assert [c for c in commands if " up -d " in c], commands
        for record in [d for d in ("adecwatts", "mcp39f") if d in drivers.split(",")]:
            assert (deploy / f"{record}.toml").read_bytes() == self._holder(record, mv2,
                                                                          meter).content
        assert _tree(tmp_path / "at-up")[f"{driver}.toml"] == holder.content


# ------------- ADR 0019 amendment 5 (C8): the .env read as Compose v5.8.1 reads it ----
#
# Every expectation of the grammar tables below (GRAMMAR, REFUSED) was read from
# `docker compose config` (Compose v5.8.1) on the dev PC. The divergences the
# spec keeps open are left unpinned: escapes inside quotes (compose_value does
# not decode them), a NUL in a value (read as U+0001), a non-ASCII non-letter in
# a name (accepted).

LOCALES = ("C", "C.UTF-8", "fr_FR.UTF-8")
NBSP = chr(0xA0)
NEL = chr(0x85)
IDEOGRAPHIC_SPACE = chr(0x3000)
E_ACUTE = chr(0xE9)
# Compose's blanks: inside and around a name, after its separator; with the
# other Unicode white space, they open a statement and end an unquoted value.
BLANKS = {"space": " ", "tab": "\t", "vt": "\v", "ff": "\f", "cr": "\r", "nel": NEL,
          "nbsp": NBSP}
OTHER_SPACES = {"ogham": chr(0x1680), "en-quad": chr(0x2000), "em-space": EM_SPACE,
                "hair-space": chr(0x200A), "line-separator": chr(0x2028),
                "paragraph-separator": chr(0x2029), "narrow-nbsp": chr(0x202F),
                "math-space": chr(0x205F), "ideographic-space": IDEOGRAPHIC_SPACE}
WHITE_SPACE = {**BLANKS, **OTHER_SPACES}
# The values install-docker.sh reads from the deployment in place's .env.
READ_KEYS = ("MONITORING_PTP_STACK", "MONITORING_CONTAINER", "COMPOSE_PROJECT_NAME")


def _dollar(key: str) -> str:
    """The reason a '$' in an installer key's value refuses the file."""
    return f"{key} holds a '$', which Compose replaces"


def _locale_key(name: str) -> str:
    """A locale name as ``locale -a`` lists it, whatever the spelling: ``c.utf8``."""
    return name.lower().replace("-", "")


@functools.cache
def _installed_locales() -> frozenset[str]:
    """The locales ``locale -a`` lists (``_locale_key``'s form), read when a case
    first needs them; none when it cannot run."""
    try:
        listed = subprocess.run(["locale", "-a"], capture_output=True, text=True,
                                timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(_locale_key(name) for name in listed.split())


def _require_locale(name: str) -> None:
    """C always runs; a UTF-8 locale ``locale -a`` does not list fails the case in
    CI and skips it elsewhere (``ci_support``'s rule)."""
    if name != "C" and _locale_key(name) not in _installed_locales():
        skip_unless_ci(f"no {name} locale")


# The installer's own reading of a .env ($1), then of each key ($2...): its
# refusal (env_scan's ENV_REFUSAL), each raw value (ENV_VALUES) and the value
# Compose applies (compose_value, through COMPOSE_VALUE), NUL-separated.
READ_ENV = r'''
text="$(env_file_text "$1")"
shift
env_scan "${text}"
printf '%s\0' "${ENV_REFUSAL}"
for key in "$@"; do
    raw="${ENV_VALUES[${key}]:-}"
    compose_value "${raw}"
    printf '%s\0%s\0' "${raw}" "${COMPOSE_VALUE}"
done
'''


@dataclass
class EnvReading:
    """What install-docker.sh reads from a .env: the refusal (``<line>: <reason>``,
    empty when accepted), and per key the raw value and the value applied."""
    refusal: str
    raw: dict[str, str]
    applied: dict[str, str]


def _read_env(tmp_path, text: str, keys=(), locale: str = "C") -> EnvReading:
    """``text`` (UTF-8) as install-docker.sh, sourced, reads it under ``locale``."""
    path = tmp_path / "read.env"
    path.write_bytes(text.encode())
    result = subprocess.run(
        ["bash", "-c", f"source {shlex.quote(str(INSTALL_DOCKER_SH))}\n{READ_ENV}", "bash",
         str(path), *keys],
        env={"PATH": os.environ["PATH"], "LC_ALL": locale, "LANG": locale},
        stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    parts = result.stdout.decode("utf-8", "surrogateescape").split("\0")
    assert len(parts) == 2 + 2 * len(keys) and parts[-1] == "", parts
    return EnvReading(parts[0], dict(zip(keys, parts[1:-1:2])),
                      dict(zip(keys, parts[2:-1:2])))


# (id, text, {key: the value Compose applies, None when the file assigns none}).
GRAMMAR = [
    # A quoted value spans lines; what it holds assigns nothing.
    ("double-quoted-lines", 'A=1\nN="first\nA=2\nlast"\n', {"A": "1", "N": "first\nA=2\nlast"}),
    ("single-quoted-lines", "A=1\nN='x\nA=2\ny'\n", {"A": "1", "N": "x\nA=2\ny"}),
    ("escaped-double-quote-does-not-close", 'A="a\\"b"\nB=2\n', {"B": "2"}),
    ("escaped-single-quote-does-not-close", "A='a\\'b'\nB=2\n", {"B": "2"}),
    ("escaped-backslash-then-closing-quote", 'A="x\\\\"\nB=2\n', {"B": "2"}),
    ("backslash-ending-a-line", 'A="x\\\ny"\nB=2\n', {"A": "x\\\ny", "B": "2"}),
    ("blank-lines-and-comments-inside", 'A="x\n\n# c\ny"\nB=2\n',
     {"A": "x\n\n# c\ny", "B": "2"}),
    ("tracked-keys-inside",
     "MONITORING_CONTAINER=mon-a\nNOTE='\nMONITORING_CONTAINER=mon-b\n"
     "MONITORING_PTP_STACK=host\nCOMPOSE_PROJECT_NAME=other\n"
     "MONITORING_CONTROL_ADDR=0.0.0.0:9100\n'\n",
     {"MONITORING_CONTAINER": "mon-a", "MONITORING_PTP_STACK": None,
      "COMPOSE_PROJECT_NAME": None, "MONITORING_CONTROL_ADDR": None}),
    ("real-assignment-after", 'N="x\nA=2"\nA=3\n', {"A": "3", "N": "x\nA=2"}),
    ("real-empty-assignment-after", 'N="x\nA=2"\nA=\n', {"A": "", "N": "x\nA=2"}),
    # After the closing quote, the rest of its line is a further statement.
    ("statement-after-a-closing-quote", 'A="x" B=2\n', {"A": "x", "B": "2"}),
    ("statement-glued-to-a-closing-quote", 'A="x"B=2\n', {"A": "x", "B": "2"}),
    ("comment-after-a-closing-quote", "A='x' #c B=3\n", {"A": "x", "B": None}),
    ("bare-name-after-a-closing-quote", 'A="x" junk\n', {"A": "x", "junk": None}),
    ("statement-after-a-spanning-quote", 'N="x\ny" A=2\n', {"N": "x\ny", "A": "2"}),
    # (test-hardener) A statement after a closing quote opens as one at a
    # line's start: after any white space, '#' a comment, export allowed.
    ("ideographic-space-after-a-closing-quote", f'A="x"{IDEOGRAPHIC_SPACE}B=2\n',
     {"A": "x", "B": "2"}),
    ("comment-glued-to-a-closing-quote", 'A="x"#c B=2\n', {"A": "x", "B": None}),
    ("export-after-a-closing-quote", 'A="x" export B=2\n', {"A": "x", "B": "2"}),
    ("export-glued-to-a-closing-quote", 'A="x"export B=2\n', {"A": "x", "B": "2"}),
    ("no-final-newline", "A=1\nB=2", {"A": "1", "B": "2"}),
    ("quoted-without-final-newline", 'A="x"', {"A": "x"}),
    ("quote-inside-an-unquoted-value", 'N=a"b\nA=1\n', {"N": 'a"b', "A": "1"}),
    ("quotes-ending-an-unquoted-value", 'A=x"y"\n', {"A": 'x"y"'}),
    ("quotes-in-a-comment-line", "# it's \"here\nA=1\n", {"A": "1"}),
    ("quoted-after-blanks", "A=  'x'\n", {"A": "x"}),
    ("quoted-final-newline", 'A="x\n"\n', {"A": "x\n"}),
    ("single-quoted-final-newlines", "A='x\n\n'\n", {"A": "x\n\n"}),
    ("single-quoted-hash", "A='x #y'\n", {"A": "x #y"}),
    ("single-quoted-dollar", "MONITORING_PTP_STACK='$x'\n", {"MONITORING_PTP_STACK": "$x"}),
    ("empty-quotes", 'A=""\nB=\'\'\n', {"A": "", "B": ""}),
    # The comment cut: an ASCII space then '#'.
    ("comment-cut", "A=1 #c\nB=x\t#c\nC=1#c\nD=a  #c # d\n",
     {"A": "1", "B": "x\t#c", "C": "1#c", "D": "a"}),
    ("comment-after-the-separator", "A= #c\n", {"A": "#c"}),
    ("vt-then-comment", "A=x\v #c\nB=y\v#c\n", {"A": "x", "B": "y\v#c"}),
    ("white-space-inside-a-value", "A=a b\tc\n", {"A": "a b\tc"}),
    ("cr-then-vt-ending-a-value", "A=v\r\v\n", {"A": "v"}),
    # Names Compose accepts.
    ("tab-inside-a-name", "A\tB=1\nC=3\n", {"C": "3"}),
    ("brackets-dot-dash-digit", "[x]=1\nA.B=2\nA-B=3\n1A=4\nA=5\n", {"A": "5"}),
    ("non-ascii-letter", f"{E_ACUTE}=1\nA=2\n", {"A": "2"}),
    ("non-latin-letters", f"{chr(0x4E2D)}{chr(0x3B1)}B=1\nA=2\n", {"A": "2"}),
    ("bare-name", "C\nA=1\n", {"A": "1", "C": None}),
    ("bare-name-after-an-assignment", "A=1\nA\nB=2\n", {"A": "1", "B": "2"}),
    ("colon-and-spaces", "A: 1\nB :2\nC = 3\n", {"A": "1", "B": "2", "C": "3"}),
    ("bom-at-the-start", f"{BOM}A=bom\n", {"A": "bom"}),
    # export: followed by a space, tab, FF or CR (then any blanks).
    ("export-space", "export A=1\n", {"A": "1"}),
    ("export-tab", "export\tA=1\n", {"A": "1"}),
    ("export-ff", "export\fA=1\n", {"A": "1"}),
    ("export-cr", "export\rA=1\n", {"A": "1"}),
    ("export-then-blanks", f"export \t{NBSP}\v A=1\n", {"A": "1"}),
    ("export-vt-is-a-name", "export\vA=1\n", {"A": None}),
    ("export-nbsp-is-a-name", f"export{NBSP}A=1\n", {"A": None}),
    ("export-nel-is-a-name", f"export{NEL}A=1\n", {"A": None}),
    ("export-glued-is-a-name", "exportA=1\n", {"A": None}),
    # (test-hardener) export then a VT, NEL or NBSP and nothing
    # else: the bare name ``export``, accepted, as Compose does.
    ("export-vt-alone", "export\v\nA=1\n", {"A": "1", "export": None}),
    ("export-nel-alone", f"export{NEL}\nA=1\n", {"A": "1", "export": None}),
    ("export-nbsp-alone", f"export{NBSP}\nA=1\n", {"A": "1", "export": None}),
    ("export-nbsp-then-a-space-alone", f"export{NBSP} \nA=1\n", {"A": "1", "export": None}),
    ("export-vt-then-a-tab-alone", "export\v\t\nA=1\n", {"A": "1", "export": None}),
    # A NUL in a value: the file accepted, the other keys read (the value
    # itself kept open).
    ("nul-in-a-value", "A=1\0B\nB=2\n", {"B": "2"}),
    ("crlf", "A=1\r\nB=\"x\"\r\nC='y'\r\nD=z #c\r\n", {"A": "1", "B": "x", "C": "y", "D": "z"}),
    ("quoted-then-blank-and-cr", 'A="x" \r\nB=2\n', {"A": "x", "B": "2"}),
    # Last assignment wins, even empty.
    ("last-wins", "A=1\nA=2\n", {"A": "2"}),
    ("last-wins-even-empty", "A=1\nA=\nB=1\nB=\"\"\nC=1\nC=''\n", {"A": "", "B": "", "C": ""}),
    ("blank-lines", "\n\n \t\nA=1\n\n", {"A": "1"}),
    *[(f"{name}-opens-a-line", f"{space}A=1\n{space}{space}B=2\n", {"A": "1", "B": "2"})
      for name, space in WHITE_SPACE.items()],
    *[(f"{name}-ends-a-value", f"A=1{space}\nB=x y{space}{space}\n", {"A": "1", "B": "x y"})
      for name, space in WHITE_SPACE.items()],
    *[(f"{name}-inside-a-value", f"A=a{space}b\n", {"A": f"a{space}b"})
      for name, space in WHITE_SPACE.items()],
    *[(f"{name}-around-the-separator", f"A{space}={space}1\n", {"A": "1"})
      for name, space in BLANKS.items()],
    *[(f"{name}-inside-a-name", f"X{space}Y=1\nA=2\n", {"A": "2"})
      for name, space in BLANKS.items() if name != "space"],
    *[(f"{name}-opening-a-value", f"A={space}1\n", {"A": f"{space}1"})
      for name, space in OTHER_SPACES.items()],
]

# (id, text, the refusal: "<line>: <reason>") for files Compose refuses.
REFUSED = [
    ("unterminated-double", 'A=1\nB="x\nC=2\n', f"2: {UNTERMINATED}"),
    ("unterminated-single", "B='x\nC=2\n", f"1: {UNTERMINATED}"),
    ("unterminated-without-final-newline", 'A=1\nB="x', f"2: {UNTERMINATED}"),
    ("unterminated-mid-file", "A=1\nB='x\nC=2\nD=\"y\"\nE=3\n", f"2: {UNTERMINATED}"),
    ("escaped-quote-does-not-close", "A='a\\'b\nB=2\n", f"1: {UNTERMINATED}"),
    ("escaped-double-quote-at-the-end", 'A="x\\"\n', f"1: {UNTERMINATED}"),
    ("mixed-quotes", "A=\"x'\n", f"1: {UNTERMINATED}"),
    ("lone-quote", 'A="\n', f"1: {UNTERMINATED}"),
    ("dollar-in-a-name", "A=1\n$A=1\n", f"2: {INVALID_NAME}"),
    ("backslash-in-a-name", "A\\B=1\n", f"1: {INVALID_NAME}"),
    ("space-in-a-name", "A B=1\n", f"1: {INVALID_NAME}"),
    ("slash-in-a-name", "A/B=1\n", f"1: {INVALID_NAME}"),
    ("hash-in-a-name", "A#B=1\n", f"1: {INVALID_NAME}"),
    ("quote-in-a-name", 'A"B=1\n', f"1: {INVALID_NAME}"),
    ("nul-in-a-name", "A\0B=1\n", f"1: {INVALID_NAME}"),
    ("em-space-inside-a-name", f"A{EM_SPACE}B=1\n", f"1: {INVALID_NAME}"),
    ("em-space-before-the-separator", f"A{EM_SPACE}=1\n", f"1: {INVALID_NAME}"),
    ("ideographic-space-inside-a-name", f"A{IDEOGRAPHIC_SPACE}B=1\n", f"1: {INVALID_NAME}"),
    ("bom-on-a-later-line", f"A=1\n{BOM}B=2\n", f"2: {INVALID_NAME}"),
    ("empty-name", "A=1\n=1\n", f"2: {INVALID_NAME}"),
    ("export-empty-name", "export =1\n", f"1: {INVALID_NAME}"),
    ("export-then-nothing", "export \nA=1\n", f"1: {INVALID_NAME}"),
    # (A bare export as the file's last bytes, no newline after it: Compose
    # accepts it, the reader refuses it; kept open, unpinned.)
    ("export-then-a-newline", "export\nA=1\n", f"1: {INVALID_NAME}"),
    ("export-then-crlf", "A=1\nexport\r\nB=2\n", f"2: {INVALID_NAME}"),
    ("indented-export-then-a-newline", " export\nA=1\n", f"1: {INVALID_NAME}"),
    ("bare-name-with-a-space", "hello world\nA=1\n", f"1: {INVALID_NAME}"),
    ("bare-words-after-a-closing-quote", 'A="x" junk words\n', f"1: {INVALID_NAME}"),
    ("invalid-name-after-a-spanning-quote", 'N="x\ny" bad name=1\n', f"2: {INVALID_NAME}"),
    # (test-hardener) An unterminated value opening after a spanning quote:
    # the line where it opens, not the line where its statement's line began.
    ("unterminated-after-a-spanning-quote", 'N="x\ny" B="z\nA=1\n', f"2: {UNTERMINATED}"),
    # (test-hardener) export's blanks are Compose's blanks only: an em space
    # after them is part of the name; NBSP alone is no export separator, so
    # the space after it is a space in the name.
    ("export-then-an-em-space", f"export {EM_SPACE}A=1\n", f"1: {INVALID_NAME}"),
    ("export-nbsp-then-a-space", f"export{NBSP} A=1\n", f"1: {INVALID_NAME}"),
    ("export-after-a-closing-quote-then-a-space-in-a-name", 'A="x" export B C=1\n',
     f"1: {INVALID_NAME}"),
    # The first statement Compose refuses.
    ("invalid-name-before-an-unterminated-quote", 'A B=1\nC="x\n', f"1: {INVALID_NAME}"),
    ("unterminated-quote-holding-an-invalid-name", 'C="x\nA B=1\n', f"1: {UNTERMINATED}"),
    ("invalid-name-after-a-quote-holding-one", 'A=1\nC="x\nA B=1\n"\nD E=1\n',
     f"5: {INVALID_NAME}"),
]

# (id, text, the refusal or "") for a '$' install-docker.sh could not tell the
# value of: Compose accepts these files and replaces it.
DOLLARS = [
    *[case for key in READ_KEYS for case in [
        (f"{key}-unquoted", f"A=1\n{key}=a$b\n", f"2: {_dollar(key)}"),
        (f"{key}-braces", f"{key}=${{X:-y}}\n", f"1: {_dollar(key)}"),
        (f"{key}-double-quoted", f'A=1\n{key}="$x"\n', f"2: {_dollar(key)}"),
        (f"{key}-double-quoted-spanning", f'{key}="a\n$b"\nA=1\n', f"1: {_dollar(key)}"),
        (f"{key}-export-and-blanks", f"export {key} = $x\n", f"1: {_dollar(key)}"),
        (f"{key}-single-quoted", f"{key}='$x'\n", ""),
        (f"{key}-superseded", f"{key}=$x\n{key}=ok\n", ""),
        (f"{key}-last", f"{key}=ok\nA=1\n{key}=$x\n", f"3: {_dollar(key)}"),
        (f"{key}-last-of-two", f"{key}=$a\nA=1\n{key}=$b\n", f"3: {_dollar(key)}"),
        (f"{key}-lookalikes", f"{key}_X=$x\nX{key}=$x\n", ""),
        (f"{key}-inside-another-quoted-value", f"NOTE='\n{key}=$x\n'\n", ""),
        # (test-hardener) The assignment's own line: after a spanning quote,
        # the quote's closing line.
        (f"{key}-after-a-spanning-quote", f'A=1\nN="x\ny" {key}=$c\n', f"3: {_dollar(key)}"),
    ]],
    ("another-key", 'MONITORING_CONTROL_ADDR=$x\nNOTE="${X}"\nMONITORING_IMAGE_NAME=$i\n', ""),
    ("smallest-line-project", "A=1\nCOMPOSE_PROJECT_NAME=p$x\nMONITORING_CONTAINER=$c\n"
     "MONITORING_PTP_STACK=$s\n", f"2: {_dollar('COMPOSE_PROJECT_NAME')}"),
    ("smallest-line-stack", "MONITORING_CONTAINER=ok\nMONITORING_PTP_STACK=$s\n"
     "COMPOSE_PROJECT_NAME=p$x\nMONITORING_CONTAINER=$c\n", f"2: {_dollar('MONITORING_PTP_STACK')}"),
    ("smallest-line-container", "MONITORING_CONTAINER=$c\nCOMPOSE_PROJECT_NAME=p$x\n",
     f"1: {_dollar('MONITORING_CONTAINER')}"),
    # A tie on one line (a statement after a closing quote): the first of the
    # keys in their order (stack, container, project) is named, whichever comes
    # first on the line.
    *[(f"one-line-{first}-{second}", f'A=1\n{first}="$x" {second}="$y"\n', f"2: {_dollar(named)}")
      for first, second, named in [
          ("MONITORING_PTP_STACK", "MONITORING_CONTAINER", "MONITORING_PTP_STACK"),
          ("MONITORING_CONTAINER", "MONITORING_PTP_STACK", "MONITORING_PTP_STACK"),
          ("MONITORING_PTP_STACK", "COMPOSE_PROJECT_NAME", "MONITORING_PTP_STACK"),
          ("COMPOSE_PROJECT_NAME", "MONITORING_PTP_STACK", "MONITORING_PTP_STACK"),
          ("MONITORING_CONTAINER", "COMPOSE_PROJECT_NAME", "MONITORING_CONTAINER"),
          ("COMPOSE_PROJECT_NAME", "MONITORING_CONTAINER", "MONITORING_CONTAINER"),
      ]],
    ("one-line-all-three", 'COMPOSE_PROJECT_NAME="p$x" MONITORING_CONTAINER="$c" '
     'MONITORING_PTP_STACK="$s"\n', f"1: {_dollar('MONITORING_PTP_STACK')}"),
    # Only the line's second key holds one: that one, not the line's first.
    ("one-line-second-only", 'MONITORING_PTP_STACK="ok" MONITORING_CONTAINER="$c"\n',
     f"1: {_dollar('MONITORING_CONTAINER')}"),
    ("syntax-first", "MONITORING_PTP_STACK=$x\nA B=1\n", f"2: {INVALID_NAME}"),
    ("unterminated-first", 'MONITORING_CONTAINER=$x\nA="y\n', f"2: {UNTERMINATED}"),
]

# (id, text, key, the raw value ENV_VALUES holds).
RAW = [
    ("double-quoted-then-comment", 'A="x" #c\n', "A", '"x"'),
    ("escaped-double-quote", 'A="a\\"b"\n', "A", '"a\\"b"'),
    ("escaped-single-quote", "A='a\\'b'\n", "A", "'a\\'b'"),
    ("escaped-backslash", 'A="x\\\\"\n', "A", '"x\\\\"'),
    ("spanning", 'A="x\n y\n"\n', "A", '"x\n y\n"'),
    ("glued-statement", "A='x'B=2\n", "A", "'x'"),
    ("cr-kept", "A=v\r\n", "A", "v\r"),
    ("cr-kept-vt-dropped", "A=v\r\v\n", "A", "v\r"),
    ("comment-kept", "A=v #c \n", "A", "v #c"),
    ("tab-comment-kept", "A=v\t#c\n", "A", "v\t#c"),
    ("em-space-dropped", f"A=v{EM_SPACE}\n", "A", "v"),
    ("blanks-dropped", f"{IDEOGRAPHIC_SPACE}A {NBSP}= \tv\t \v{IDEOGRAPHIC_SPACE}\n", "A", "v"),
    ("last-empty", "A=1\nA=\n", "A", ""),
    ("none", "B=1\n", "A", ""),
]


def _ids(table) -> list[str]:
    return [case[0] for case in table]


class TestEnvGrammar:
    """install-docker.sh's .env reader (env_scan on env_file_text's text, and
    compose_value), which the wizard uses too, against Compose v5.8.1's dotenv
    grammar, byte-wise in every locale (ADR 0019 amendment 5, C8 rules 1-5)."""

    @pytest.mark.parametrize("locale", LOCALES)
    @pytest.mark.parametrize(("case", "text", "expected"), GRAMMAR, ids=_ids(GRAMMAR))
    def test_an_accepted_file_reads_as_compose_applies_it(self, tmp_path, case, text, expected,
                                                         locale):
        _require_locale(locale)
        reading = _read_env(tmp_path, text, tuple(expected), locale)
        assert reading.refusal == ""
        # Unset or empty: the same to the installer (the manifest's default).
        assert reading.applied == {key: value or "" for key, value in expected.items()}
        assert [key for key, value in expected.items()
                if value is None and reading.raw[key] != ""] == []

    @pytest.mark.parametrize("locale", LOCALES)
    @pytest.mark.parametrize(("case", "text", "refusal"), REFUSED + DOLLARS,
                             ids=_ids(REFUSED + DOLLARS))
    def test_the_refusal_is_the_first_statement_compose_refuses(self, tmp_path, case, text,
                                                               refusal, locale):
        _require_locale(locale)
        assert _read_env(tmp_path, text, (), locale).refusal == refusal

    @pytest.mark.parametrize("locale", LOCALES)
    @pytest.mark.parametrize(("case", "text", "key", "raw"), RAW, ids=_ids(RAW))
    def test_the_raw_value_keeps_quotes_a_cr_and_a_comment(self, tmp_path, case, text, key, raw,
                                                           locale):
        _require_locale(locale)
        assert _read_env(tmp_path, text, (key,), locale).raw == {key: raw}

    COMPOSE_VALUES = [
        # A quoted value: the text between its quotes, a final newline kept.
        ('"x\n"', "x\n"), ("'x\n\n'", "x\n\n"), ('"a\nb"', "a\nb"), ('"x"', "x"), ("''", ""),
        ("'x #y'", "x #y"), ('"x\t "', "x\t "), ("' x\r'", " x\r"),
        # Another: cut at its first " #", its ending white space dropped, a CR
        # included; white space inside kept.
        ("v #c", "v"), ("v #c # d", "v"), ("v  #c", "v"), ("v\t #c", "v"), ("v\t#c", "v\t#c"),
        ("v#c", "v#c"), ("#c", "#c"), ("v\r", "v"), ("v \r", "v"), ("v #c\r", "v"),
        (f"v{EM_SPACE}\r", "v"), (f"v\r{IDEOGRAPHIC_SPACE}", "v"), (f"v{NBSP}", "v"),
        (f"v{NEL} #c", "v"), ("v\v\f", "v"), ("a b\tc", "a b\tc"), ("", ""),
    ]

    @pytest.mark.parametrize("locale", LOCALES)
    @pytest.mark.parametrize(("raw", "value"), COMPOSE_VALUES)
    def test_compose_value_returns_through_compose_value(self, tmp_path, raw, value, locale):
        _require_locale(locale)
        script = (f"source {shlex.quote(str(INSTALL_DOCKER_SH))}\n"
                  'COMPOSE_VALUE=stale; compose_value "$1"; printf "\\0%s" "${COMPOSE_VALUE}"')
        result = subprocess.run(["bash", "-c", script, "bash", raw],
                                env={"PATH": os.environ["PATH"], "LC_ALL": locale,
                                     "LANG": locale},
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                                check=False)
        assert result.returncode == 0, result.stderr
        printed, returned = result.stdout.decode("utf-8", "surrogateescape").split("\0")
        assert (printed, returned) == ("", value)


def _env_in_place(deploy_dir: Path, text: str) -> dict[str, bytes]:
    """A deployment directory with its manifest and a .env of ``text`` (UTF-8, as
    written, line 1 its first line); its tree."""
    deploy_dir.mkdir(parents=True)
    (deploy_dir / "docker-compose.yml").write_text("# the earlier manifest\n")
    (deploy_dir / ".env").write_bytes(text.encode())
    return _tree(deploy_dir)


class TestDeployedEnvRead:
    """The deployment in place's .env, read once before any change (C8 rule 5):
    refused before any docker, systemctl, git or temporary-directory call, its
    directory byte for byte, exit 1, the exact [ERROR] line; accepted, only the
    genuine old container stopped by a move to ptp-container."""

    PTP = ("docker-compose.yml", PTP_FILE)
    TABLE = [("monitoring-service", "running"), ("mon-a", "running"), ("mon-b", "running")]
    # How a run would otherwise act: a move to ptp-container stopping the old
    # container and retiring the units in use, --ptp-only, the host stack.
    HOW = {
        "default": ([], {}, {}),
        "ptp-container": (["--ptp", "ptp-container"], {"STOP_HOST_PTP": "1"},
                          {"active": HOST_UNITS, "enabled": HOST_UNITS}),
        "ptp-only": (["--ptp-only"], {"STOP_HOST_PTP": "1"},
                     {"active": HOST_UNITS, "enabled": HOST_UNITS}),
        "host": (["--ptp", "host"], {}, {"active": HOST_UNITS}),
    }
    REFUSALS = [
        ("unterminated", 'COMPOSE_PROJECT_NAME=monitoring\nMONITORING_PTP_STACK=container\n'
         "NOTE='it\\'s\nMONITORING_CONTAINER=mon-a\n", f"3: {UNTERMINATED}"),
        ("invalid-name", "MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-a\n"
         "MONITORING CONTAINER=mon-b\n", f"3: {INVALID_NAME}"),
        ("bom-on-a-later-line", f"MONITORING_PTP_STACK=container\n{BOM}MONITORING_CONTAINER=mon-a\n",
         f"2: {INVALID_NAME}"),
        ("nul-in-a-name", "MONITORING_PTP_STACK=container\nMON\0=1\n", f"2: {INVALID_NAME}"),
        ("em-space-in-a-name", f"MONITORING_PTP_STACK=container\nMONITORING_CONTAINER{EM_SPACE}=a\n",
         f"2: {INVALID_NAME}"),
        ("dollar-stack", "MONITORING_PTP_STACK=${STACK:-container}\n",
         f"1: {_dollar('MONITORING_PTP_STACK')}"),
        ("dollar-container", 'MONITORING_PTP_STACK=container\nMONITORING_CONTAINER="mon-$X"\n',
         f"2: {_dollar('MONITORING_CONTAINER')}"),
        ("dollar-project", "MONITORING_PTP_STACK=container\nCOMPOSE_PROJECT_NAME=$P\n",
         f"2: {_dollar('COMPOSE_PROJECT_NAME')}"),
    ]

    def _main(self, tmp_path, *args, env=None, **kwargs):
        return TestPtpContainer()._main(tmp_path, *args, env=env, **kwargs)

    @staticmethod
    def _stop(name: str) -> str:
        # (C12) By the full ID of the project's monitoring service container.
        return _stop_by_id(name)

    def _assert_refused(self, tmp_path, result, commands, deploy_dir, before, line):
        assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
        # Not even a unit's query or a temporary directory: right after the root check.
        assert stub_calls(tmp_path) == []
        assert _errors(result.stderr) == [line]
        assert "Starting Docker-only installation" not in result.stdout
        assert _tree(deploy_dir) == before
        assert not (tmp_path / "at-up").exists()
        assert _table(tmp_path) == self.TABLE

    @pytest.mark.parametrize("how", list(HOW))
    @pytest.mark.parametrize(("case", "text", "refusal"), REFUSALS, ids=_ids(REFUSALS))
    def test_a_refused_file_is_refused_before_any_change(self, tmp_path, case, text, refusal,
                                                         how):
        before = _env_in_place(tmp_path / "deploy", text)
        args, env, units = self.HOW[how]
        result, commands, _, deploy_dir = self._main(tmp_path, *args, env=env,
                                                     containers=self.TABLE, **units)
        line, reason = refusal.split(": ", 1)
        self._assert_refused(tmp_path, result, commands, deploy_dir, before,
                             f"[ERROR] {deploy_dir}/.env, line {line}: {reason}: fix or remove it.")

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
    @pytest.mark.parametrize("how", list(HOW))
    def test_an_unreadable_file_is_refused_before_any_change(self, tmp_path, how):
        deploy_dir = tmp_path / "deploy"
        before = _env_in_place(deploy_dir, "MONITORING_PTP_STACK=container\n")
        (deploy_dir / ".env").chmod(0)
        args, env, units = self.HOW[how]
        try:
            result, commands, _, _ = self._main(tmp_path, *args, env=env,
                                                containers=self.TABLE, **units)
        finally:
            (deploy_dir / ".env").chmod(0o644)
        self._assert_refused(tmp_path, result, commands, deploy_dir, before,
                             f"[ERROR] Cannot read {deploy_dir}/.env.")

    # (test-hardener) The read comes right AFTER the root check (C8 rule 5):
    # the refusals made before the root check, and the root check itself, win
    # over a refused .env; the .env's line never shows.

    @pytest.mark.parametrize(("case", "text", "refusal"), REFUSALS, ids=_ids(REFUSALS))
    def test_the_root_check_comes_before_the_read(self, tmp_path, case, text, refusal):
        deploy_dir = tmp_path / "deploy"
        before = _env_in_place(deploy_dir, text)
        result, commands, _ = call(
            tmp_path, _probe_docker(tmp_path, deploy_dir) + NOT_ROOT + "main --ptp ptp-container",
            {"MONITORING_DOCKER_DIR": str(deploy_dir)}, containers=_compose_table(self.TABLE))
        assert (result.returncode, commands) == (17, []), result.stdout + result.stderr
        assert _errors(result.stderr) == []
        assert stub_calls(tmp_path) == []
        assert _tree(deploy_dir) == before
        assert _table(tmp_path) == self.TABLE

    @pytest.mark.parametrize("root", [True, False], ids=["root", "not-root"])
    def test_a_refusal_before_the_root_check_comes_before_the_read(self, tmp_path, root):
        deploy_dir = tmp_path / "deploy"
        before = _env_in_place(deploy_dir, "MONITORING_PTP_STACK=container\nA B=1\n")
        result, commands, _ = call(
            tmp_path, _probe_docker(tmp_path, deploy_dir) + ("" if root else NOT_ROOT) + "main",
            {"MONITORING_DOCKER_DIR": str(deploy_dir), "DRIVERS": "ppk3"}, containers=self.TABLE)
        assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
        errors = _errors(result.stderr)
        assert len(errors) == 1, errors
        assert errors[0].startswith("[ERROR] Unknown driver 'ppk3' in DRIVERS=ppk3 (known: "), errors
        assert stub_calls(tmp_path) == []
        assert _tree(deploy_dir) == before

    @pytest.mark.parametrize("text", [None, "MONITORING_PTP_STACK=host\nMONITORING_CONTAINER=mon-b\n"],
                             ids=["no-env", "host-stack"])
    def test_the_callers_environment_is_not_the_early_read(self, tmp_path, text):
        # (test-hardener) Only the .env's own reading decides: OLD_* names the
        # caller exports (as a stale run's would be) record nothing.
        if text is not None:
            _env_in_place(tmp_path / "deploy", text)
        env = {"OLD_ENV": "1", "OLD_STACK": "container", "OLD_CONTAINER": "mon-a"}
        result, commands, src, deploy_dir = self._main(tmp_path, "--ptp", "ptp-container", env=env,
                                                       containers=self.TABLE)
        if text is None:
            # (C13 rule 2) No .env: the project monitoring is new to the
            # directory and has containers elsewhere: refused before any change.
            assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
            assert _errors(result.stderr) == [PROJECT_IN_USE.format(project="monitoring")]
            assert _table(tmp_path) == self.TABLE
            return
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP, stop=None)
        assert _table(tmp_path) == self.TABLE

    @pytest.mark.parametrize(("text", "stopped"), [
        # A '$' Compose would not replace, or in a value the installer does not read.
        ("MONITORING_PTP_STACK='$x'\n", None),
        ("MONITORING_PTP_STACK=container\nMONITORING_CONTAINER='mon$a'\n", None),
        # (C12) Its project is p$x: mon-a, of the project monitoring, is not
        # its container and is not stopped.
        ("COMPOSE_PROJECT_NAME='p$x'\nMONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-a\n",
         None),
        ('MONITORING_PTP_STACK=container\nNOTE=$HOME\nOTHER="${X:-y}"\n', "monitoring-service"),
        ("MONITORING_PTP_STACK=$x\nMONITORING_PTP_STACK=container\n", "monitoring-service"),
        ("MONITORING_CONTAINER=$x\nMONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-b\n",
         "mon-b"),
    ], ids=["single-quoted-stack", "single-quoted-container", "single-quoted-project",
            "other-keys", "superseded-stack", "superseded-container"])
    def test_an_accepted_dollar_deploys(self, tmp_path, text, stopped):
        _env_in_place(tmp_path / "deploy", text)
        result, commands, src, deploy_dir = self._main(tmp_path, "--ptp", "ptp-container",
                                                       containers=self.TABLE)
        if "COMPOSE_PROJECT_NAME='p$x'" in text:
            # (C13 rule 2) The .env records the project p$x: monitoring is new
            # to the directory and has containers: refused before any change.
            assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
            assert _errors(result.stderr) == [PROJECT_IN_USE.format(project="monitoring")]
            assert _table(tmp_path) == self.TABLE
            return
        assert result.returncode == 0, result.stderr
        assert _errors(result.stderr) == []
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP,
                                   stop=self._stop(stopped) if stopped else None)
        assert _table(tmp_path) == [(name, "exited" if name == stopped else state)
                                    for name, state in self.TABLE]

    GENUINE = [
        ("quoted-note-holding-a-container",
         "MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-a\nNOTE='\n"
         "MONITORING_CONTAINER=mon-b\n'\n", "mon-a"),
        ("quoted-note-holding-a-stack",
         'MONITORING_PTP_STACK=host\nNOTE="\nMONITORING_PTP_STACK=container\n"\n', None),
        ("real-assignment-after-a-quoted-note",
         'NOTE="x\nMONITORING_PTP_STACK=host"\nMONITORING_PTP_STACK=container\n'
         "MONITORING_CONTAINER=mon-b\n", "mon-b"),
        ("statement-after-a-closing-quote",
         'MONITORING_PTP_STACK=container\nMONITORING_CONTAINER="mon-a" MONITORING_CONTAINER=mon-b\n',
         "mon-b"),
        ("comment-after-a-closing-quote",
         "MONITORING_PTP_STACK=container\nMONITORING_CONTAINER='mon-a' #c MONITORING_CONTAINER=mon-b\n",
         "mon-a"),
        ("statement-glued-after-a-quoted-stack",
         'MONITORING_PTP_STACK="container"MONITORING_CONTAINER=mon-a\n', "mon-a"),
        ("ideographic-space-and-em-space",
         f"MONITORING_PTP_STACK=container\n{IDEOGRAPHIC_SPACE}MONITORING_CONTAINER=mon-b{EM_SPACE}\n",
         "mon-b"),
        ("nbsp-and-nel-ending",
         f"MONITORING_PTP_STACK=container{NBSP}\nMONITORING_CONTAINER=mon-a{NEL}\n", "mon-a"),
        ("vt-opening-blanks-around", "\vMONITORING_PTP_STACK \f= container\n",
         "monitoring-service"),
        ("tab-comment-kept", "MONITORING_PTP_STACK=container\t#c\n", None),
        ("comment-cut", "MONITORING_PTP_STACK=container #c\nMONITORING_CONTAINER=mon-a  # b\n",
         "mon-a"),
        ("crlf", "MONITORING_PTP_STACK=container\r\nMONITORING_CONTAINER=mon-a\r\n", "mon-a"),
        ("export-nbsp-is-another-name",
         f"MONITORING_PTP_STACK=container\nexport{NBSP}MONITORING_PTP_STACK=host\n"
         "MONITORING_CONTAINER=mon-a\n", "mon-a"),
        ("export-ff", "MONITORING_PTP_STACK=container\nexport\fMONITORING_PTP_STACK=host\n", None),
        ("quoted-container-with-a-final-newline",
         'MONITORING_PTP_STACK=container\nMONITORING_CONTAINER="mon-a\n"\n', None),
        ("quotes-in-a-comment-line",
         "MONITORING_PTP_STACK='container'\n# it's \"quoted\nMONITORING_CONTAINER=mon-a\n", "mon-a"),
        ("no-final-newline", "MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-b", "mon-b"),
        ("bare-name-after", "MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-a\n"
         "MONITORING_CONTAINER\n", "mon-a"),
        ("stack-is-a-hash", "MONITORING_CONTAINER=mon-a\nMONITORING_PTP_STACK= #c\n", None),
    ]

    @pytest.mark.parametrize("locale", LOCALES)
    @pytest.mark.parametrize(("case", "text", "stopped"), GENUINE, ids=_ids(GENUINE))
    def test_only_the_genuine_old_container_is_stopped(self, tmp_path, case, text, stopped,
                                                       locale):
        _require_locale(locale)
        before = _env_in_place(tmp_path / "deploy", text)
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env={"LC_ALL": locale, "LANG": locale},
            containers=self.TABLE)
        assert result.returncode == 0, result.stderr
        assert _errors(result.stderr) == []
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP,
                                   stop=self._stop(stopped) if stopped else None)
        assert _table(tmp_path) == [(name, "exited" if name == stopped else state)
                                    for name, state in self.TABLE]
        assert _tree(deploy_dir) != before

    # ---- the single early read

    SWAPS = [
        # (read first, written after the read, what a run stops for each)
        ("MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-a\n",
         "MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-b\n", "mon-a", "mon-b"),
        ("MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-a\n",
         "MONITORING_PTP_STACK=host\nMONITORING_CONTAINER=mon-a\n", "mon-a", None),
        ("MONITORING_PTP_STACK=host\n", "MONITORING_PTP_STACK=container\n", None,
         "monitoring-service"),
        ("MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-a\n",
         "MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-b\nA B=1\n", "mon-a", "refused"),
    ]

    @pytest.mark.parametrize("swapped", [True, False], ids=["swapped-after-the-read", "control"])
    @pytest.mark.parametrize(("first", "later", "stopped_first", "stopped_later"), SWAPS,
                             ids=["container-renamed", "stack-changed", "stack-set",
                                  "made-refused"])
    def test_a_change_after_the_early_read_changes_nothing(self, tmp_path, first, later,
                                                           stopped_first, stopped_later, swapped):
        # swapped: the .env is rewritten right after check_deployed_env reads it;
        # the run still acts on what it read. The control: a run reading the
        # later text from the start acts on it.
        deploy_dir = tmp_path / "deploy"
        _env_in_place(deploy_dir, first if swapped else later)
        replacement = tmp_path / "later.env"
        replacement.write_bytes(later.encode())
        seen = tmp_path / "seen.env"
        wrap = (f'eval "early_$(declare -f check_deployed_env)"; '
                f"check_deployed_env() {{ early_check_deployed_env; "
                f'cp -- {shlex.quote(str(replacement))} "${{DEPLOY_DIR}}/.env"; '
                f'cp -- "${{DEPLOY_DIR}}/.env" {shlex.quote(str(seen))}; }}; ')
        result, commands, src = call(
            tmp_path, _probe_docker(tmp_path, deploy_dir) + (wrap if swapped else "")
            + "main --ptp ptp-container",
            {"MONITORING_DOCKER_DIR": str(deploy_dir)}, containers=_compose_table(self.TABLE))
        stopped = stopped_first if swapped else stopped_later
        if stopped == "refused":
            assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
            assert _errors(result.stderr) == [
                f"[ERROR] {deploy_dir}/.env, line 3: {INVALID_NAME}: fix or remove it."]
            return
        assert result.returncode == 0, result.stderr
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP,
                                   stop=self._stop(stopped) if stopped else None)
        assert _table(tmp_path) == [(name, "exited" if name == stopped else state)
                                    for name, state in self.TABLE]
        # The control of the swap: the later text was in place once the early
        # read returned, before anything else ran.
        assert seen.exists() == swapped
        if swapped:
            assert seen.read_bytes() == later.encode()

    @pytest.mark.parametrize(("first", "stopped"), [
        ("MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-a\n", "mon-a"),
        ("MONITORING_CONTAINER=mon-b\n", "mon-b"),
        ("MONITORING_PTP_STACK=host\nMONITORING_CONTAINER=mon-a\n", None),
        (None, None),
    ], ids=["container-stack", "default-stack", "host-stack", "control-no-env"])
    def test_a_deletion_after_the_early_read_changes_nothing(self, tmp_path, first, stopped):
        # The .env removed right after check_deployed_env reads it: deploy's
        # decisions are those of that read (the stack and container decoded
        # there). The control: no .env at all stops nothing.
        deploy_dir = tmp_path / "deploy"
        if first is None:
            deploy_dir.mkdir()
        else:
            _env_in_place(deploy_dir, first)
        gone = tmp_path / "gone"
        wrap = (f'eval "early_$(declare -f check_deployed_env)"; '
                f"check_deployed_env() {{ early_check_deployed_env; "
                f'rm -f -- "${{DEPLOY_DIR}}/.env"; '
                f'[ -e "${{DEPLOY_DIR}}/.env" ] || : > {shlex.quote(str(gone))}; }}; ')
        result, commands, src = call(
            tmp_path, _probe_docker(tmp_path, deploy_dir) + wrap + "main --ptp ptp-container",
            {"MONITORING_DOCKER_DIR": str(deploy_dir)}, containers=_compose_table(self.TABLE))
        if first is None:
            # (C13 rule 2) No .env: monitoring is new to the directory and has
            # containers: refused before any change.
            assert (result.returncode, commands) == (1, []), result.stdout + result.stderr
            assert _errors(result.stderr) == [PROJECT_IN_USE.format(project="monitoring")]
            assert _table(tmp_path) == self.TABLE
            return
        assert result.returncode == 0, result.stderr
        assert gone.exists()
        assert commands == _deploy(tmp_path, src, deploy_dir, files=self.PTP,
                                   stop=self._stop(stopped) if stopped else None)
        assert _table(tmp_path) == [(name, "exited" if name == stopped else state)
                                    for name, state in self.TABLE]

    # ---- shell options a caller passes in (SHELLOPTS, BASHOPTS)

    INHERITED = {"SHELLOPTS": "allexport", "BASHOPTS": "nocasematch:xpg_echo"}
    OPTION_STATES = ('for o in allexport; do [[ -o $o ]] && echo "$o=on" || echo "$o=off"; done; '
                     'for o in nocasematch xpg_echo; do shopt -q $o && echo "$o=on" '
                     '|| echo "$o=off"; done')

    def test_inherited_shell_options_are_turned_off(self, tmp_path):
        # The control: the same environment turns them on in a bare bash.
        control = subprocess.run(["bash", "-c", self.OPTION_STATES],
                                 env={"PATH": os.environ["PATH"], **self.INHERITED},
                                 capture_output=True, text=True, timeout=60, check=False)
        assert control.stdout.split() == ["allexport=on", "nocasematch=on", "xpg_echo=on"]
        result, _, _ = call(tmp_path, self.OPTION_STATES, self.INHERITED)
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["allexport=off", "nocasematch=off", "xpg_echo=off"]

    def test_inherited_shell_options_change_nothing_a_run_does(self, tmp_path):
        # nocasematch would read EXPORT as export (MONITORING_CONTAINER=mon-a),
        # xpg_echo would turn the deployment directory's "\t" into a tab in the
        # log, allexport would export the installer's own variables to docker.
        text = ("MONITORING_PTP_STACK=container\nMONITORING_CONTAINER=mon-b\n"
                "EXPORT\fMONITORING_CONTAINER=mon-a\n")
        # (test-hardener) The installer's own globals, those assigned in its
        # first lines included: allexport turned off before any of them.
        record_names = ["OLD_ENV", "OLD_STACK", "OLD_CONTAINER", "ENV_REFUSAL", "PTP_STACK",
                        "REPO_URL_GIVEN", "REPO_URL", "PTP_ONLY", "STOP_HOST_PTP", "DEPLOY_DIR",
                        "PROJECT_NAME", "DEFAULT_CONTAINER_NAME"]
        runs = {}
        for name, inherited in (("plain", {}), ("inherited", self.INHERITED)):
            base = tmp_path / name
            base.mkdir()
            deploy_dir = base / "dep\\tloy"
            _env_in_place(deploy_dir, text)
            probe = base / "probe-bin"
            probe.mkdir()
            write_docker_stub(probe, probe, calls=base / CALLS_LOG, containers=base / CONTAINERS,
                              other="print", env_record=[base / "env.jsonl", record_names])
            result, commands, src = call(
                base, f"PATH={shlex.quote(str(probe))}:$PATH; main --ptp ptp-container",
                {"MONITORING_DOCKER_DIR": str(deploy_dir), **inherited},
                containers=_compose_table(self.TABLE))
            assert result.returncode == 0, result.stderr
            records = [json.loads(line) for line in (base / "env.jsonl").read_text().splitlines()]
            runs[name] = (result.stdout.replace(str(base), "<base>"),
                          [c.replace(str(base), "<base>") for c in commands],
                          [r["env"] for r in records], _table(base),
                          (deploy_dir / ".env").read_bytes())
            # The decisions: mon-b (EXPORT<FF>MONITORING_CONTAINER is another
            # name), the deployment directory's name as given.
            assert commands == _deploy(base, src, deploy_dir, files=self.PTP,
                                       stop=self._stop("mon-b"))
            assert f"into {deploy_dir}" in result.stdout
            assert all(r["env"] == {n: None for n in record_names} for r in records), records
        assert runs["inherited"] == runs["plain"]

    # ---- linear time (C8 rule 8): generous bounds, no flakiness

    @pytest.mark.parametrize(("case", "text"), [
        ("blank-value", "A=" + " " * 20000 + "x" + " " * 20000 + "\nB=2\n"),
        ("quoted-lines", "A='" + "line\n" * 2000 + "'\nB=2\n"),
        ("assignments", "".join(f"K{i}=v{i}\n" for i in range(500)) + "B=2\n"),
    ], ids=["blank-value", "quoted-lines", "assignments"])
    def test_the_reader_stays_fast(self, tmp_path, case, text):
        start = time.monotonic()
        reading = _read_env(tmp_path, text, ("B",))
        elapsed = time.monotonic() - start
        assert (reading.refusal, reading.applied) == ("", {"B": "2"})
        # One scan: a quadratic one of these texts takes tens of seconds.
        assert elapsed < 10, f"{case}: {elapsed:.1f} s"

    # (test-hardener) C8 rule 8's other shapes, the value itself read
    # and applied (compose_value included): the same bound.
    @pytest.mark.parametrize(("case", "text", "value"), [
        ("long-unquoted", "A=" + "x" * 240000 + " #c\nB=2\n", "x" * 240000),
        ("leading-blanks", "A=" + " " * 20000 + "x\nB=2\n", "x"),
        ("quoted-long-lines", "A='" + ("y" * 511 + "\n") * 1000 + "'\nB=2\n",
         ("y" * 511 + "\n") * 1000),
    ], ids=["long-unquoted", "leading-blanks", "quoted-long-lines"])
    def test_the_reader_stays_fast_on_long_values(self, tmp_path, case, text, value):
        start = time.monotonic()
        reading = _read_env(tmp_path, text, ("A", "B"))
        elapsed = time.monotonic() - start
        assert reading.refusal == ""
        assert reading.applied == {"A": value, "B": "2"}
        assert elapsed < 10, f"{case}: {elapsed:.1f} s"


# ------------ ADR 0019 amendment 5 (C10, E5): one physical deployment directory ----

REALPATH = shutil.which("realpath")


def _realpath_without_m(bin_dir: Path) -> str:
    """Statements putting first on PATH a realpath that refuses -m, as macOS's
    does (``illegal option -- m``, exit 1), and runs the real one otherwise; each
    call logged in ``bin_dir/realpath.log``."""
    bin_dir.mkdir()
    log = shlex.quote(str(bin_dir / "realpath.log"))
    (bin_dir / "realpath").write_text(
        "#!/bin/sh\n"
        f'echo "realpath $*" >> {log}\n'
        'for arg in "$@"; do\n'
        '    case "$arg" in\n'
        '        --) break ;;\n'
        '        -m|--canonicalize-missing|-[a-z]*m*)\n'
        '            echo "realpath: illegal option -- m" >&2\n'
        '            echo "usage: realpath [-q] [path ...]" >&2\n'
        '            exit 1 ;;\n'
        '    esac\n'
        "done\n"
        f'exec {shlex.quote(REALPATH)} "$@"\n')
    (bin_dir / "realpath").chmod(0o755)
    return f"PATH={shlex.quote(str(bin_dir))}:$PATH; "


def _stack_container(name: str, state: str = "running", project: str = "monitoring") -> dict:
    """The monitoring service container an earlier run's Compose made, its stack
    the container's."""
    return container(name, state, project=project, service="monitoring",
                     env=["MONITORING_PTP_STACK=container"])


@dataclass
class Layout:
    """A MONITORING_DOCKER_DIR as given (``given``), the directory it physically is
    (``physical``, absent or holding an earlier deployment), the working directory
    of the run (``cwd``, a path as the shell is given it, maybe through a link),
    the other directories that must stay byte for byte (``kept``: their trees),
    those that must never be made (``absent``), the old container the physical
    .env names (``stopped``, None when there is no .env there) and the run's
    extra environment."""

    given: str
    physical: Path
    cwd: str | None = None
    kept: dict = None
    absent: tuple = ()
    stopped: str | None = None
    env: dict = None


# Every case's containers: the physical .env's (mon-phys) and the lexical one's
# (mon-lex), both running the container's stack.
LAYOUT_TABLE = [_stack_container("mon-phys"), _stack_container("mon-lex")]
LAYOUTS = ["link-dot-dot", "link-missing-suffix", "missing-dot-dot-existing", "directory-link",
           "relative", "relative-through-a-linked-cwd-missing", "relative-cdpath", "space",
           "trailing-newline"]
# The absolute values no directory answers yet (`[ -d ]` false): without
# realpath -m, taken as given.
GIVEN_WITHOUT_M = ("link-missing-suffix", "missing-dot-dot-existing")


def _layout_table(layout: Layout) -> list:
    """The containers of a run: LAYOUT_TABLE beside an earlier deployment; none
    for a fresh directory (C13: a project new to the directory with containers
    elsewhere is refused)."""
    return LAYOUT_TABLE if layout.stopped else []


def _files(directory: Path) -> dict[str, bytes]:
    """``directory``'s regular files (not links) and their contents."""
    return {entry.name: entry.read_bytes() for entry in sorted(directory.iterdir())
            if entry.is_file() and not entry.is_symlink()}


def _layout(tmp_path: Path, case: str) -> Layout:
    lexical, physical = tmp_path / "lex", tmp_path / "phys"
    if case in ("link-dot-dot", "space"):
        # <lex>/<link> -> <phys>/sub: <link>/.. is <phys>, read physically,
        # <lex> lexically; both hold a deployment.
        _old_deployment(lexical, "container", container="mon-lex")
        _old_deployment(physical, "container", container="mon-phys")
        (physical / "sub").mkdir()
        link = lexical / ("my link" if case == "space" else "link")
        link.symlink_to(physical / "sub")
        return Layout(f"{link}/..", physical, kept={lexical: _tree(lexical)}, stopped="mon-phys")
    if case == "link-missing-suffix":
        lexical.mkdir()
        physical.mkdir()
        (lexical / "link").symlink_to(physical)
        return Layout(f"{lexical}/link/new", physical / "new")
    if case == "missing-dot-dot-existing":
        lexical.mkdir()
        _old_deployment(lexical / "existing", "container", container="mon-phys")
        return Layout(f"{lexical}/missing/../existing", lexical / "existing",
                      absent=(lexical / "missing",), stopped="mon-phys")
    if case == "directory-link":
        lexical.mkdir()
        _old_deployment(physical, "container", container="mon-phys")
        (lexical / "link").symlink_to(physical)
        return Layout(f"{lexical}/link", physical, stopped="mon-phys")
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "work-link").symlink_to(work)
    cwd = str(tmp_path / "work-link")
    if case == "relative":
        _old_deployment(work / "rel" / "dep", "container", container="mon-phys")
        return Layout("rel/dep", work / "rel" / "dep", cwd=cwd, stopped="mon-phys")
    if case == "relative-through-a-linked-cwd-missing":
        return Layout("rel/new", work / "rel" / "new", cwd=cwd)
    if case == "relative-cdpath":
        # CDPATH names a directory holding another "dep": never that one.
        other = tmp_path / "other"
        _old_deployment(other / "dep", "container", container="mon-lex")
        _old_deployment(work / "dep", "container", container="mon-phys")
        return Layout("dep", work / "dep", cwd=cwd, kept={other / "dep": _tree(other / "dep")},
                      stopped="mon-phys", env={"CDPATH": str(other)})
    assert case == "trailing-newline"
    # <lex>/dep\n is the directory; <lex>/dep, without the newline, another.
    lexical.mkdir()
    _old_deployment(lexical / "dep", "container", container="mon-lex")
    _old_deployment(lexical / "dep\n", "container", container="mon-phys")
    return Layout(f"{lexical}/dep\n", lexical / "dep\n",
                  kept={lexical / "dep": _tree(lexical / "dep")}, stopped="mon-phys")


class TestPhysicalDeployDir:
    """MONITORING_DOCKER_DIR is resolved once, physically, before any check (C10, E5).

    Links resolved before ``..`` (as ``realpath -m``), a relative value made
    absolute from the working directory (physically): that one path is where
    the old .env is read, every file written, every Compose ``-f`` and every
    message points. Without ``realpath -m`` (macOS): an existing directory
    resolved by ``cd -P``/``pwd -P`` (CDPATH ignored), a missing one taken as
    given, a relative one made absolute from ``pwd -P`` (no ``//`` from
    ``/``). A final newline of the value is kept.
    """

    PTP = ("docker-compose.yml", PTP_FILE)

    @staticmethod
    def _stop(name: str) -> str:
        # (C12) By the full ID of the project's monitoring service container.
        return _stop_by_id(name)

    def _main(self, tmp_path, layout: Layout, fallback: bool):
        prelude = _probe_docker(tmp_path, layout.physical)
        if fallback:
            prelude += _realpath_without_m(tmp_path / "no-m-bin")
        if layout.cwd is not None:
            prelude += f"cd {shlex.quote(layout.cwd)}; "
        return call(tmp_path, prelude + "main --ptp ptp-container",
                    {"MONITORING_DOCKER_DIR": layout.given, **(layout.env or {})},
                    containers=_layout_table(layout))

    # Without realpath -m, a missing absolute directory is taken as given (the
    # next test), '..' over a missing one included.
    @pytest.mark.parametrize(("case", "fallback"), [
        (case, fallback) for case in LAYOUTS for fallback in (False, True)
        if not (fallback and case in GIVEN_WITHOUT_M)],
        ids=[f"{case}-{'no-realpath-m' if fallback else 'realpath-m'}" for case in LAYOUTS
             for fallback in (False, True) if not (fallback and case in GIVEN_WITHOUT_M)])
    def test_every_read_write_and_compose_file_is_the_physical_directory(self, tmp_path, case,
                                                                          fallback):
        layout = _layout(tmp_path, case)
        result, commands, src = self._main(tmp_path, layout, fallback)
        assert result.returncode == 0, result.stdout + result.stderr
        physical = layout.physical
        if fallback:
            # The control: realpath -m was tried, and refused.
            assert (tmp_path / "no-m-bin" / "realpath.log").read_text().startswith("realpath -m ")
        if case != "trailing-newline":
            # (A newline in the path splits the trace lines: the tree shows it.)
            assert commands == _deploy(tmp_path, src, physical, files=self.PTP,
                                       stop=self._stop(layout.stopped) if layout.stopped else None)
            assert f"[INFO] Installing the deployment compose file into {physical}..." in (
                result.stdout.splitlines())
            assert _down_hints(result.stdout) == [
                ["[INFO]", "docker", "compose", "-p", "monitoring", "-f",
                 f"{physical}/docker-compose.yml", "-f", f"{physical}/{PTP_FILE}", "down"]]
        tree = _files(physical)
        assert tree["docker-compose.yml"] == stand_in("docker-compose.deploy.yml").encode()
        assert tree[PTP_FILE] == stand_in(PTP_FILE).encode()
        assert _env_file(physical)["MONITORING_PTP_STACK"] == "ptp-container"
        assert _files(tmp_path / "at-up") == tree
        for directory, before in (layout.kept or {}).items():
            assert _tree(directory) == before, directory
        for directory in layout.absent:
            assert not os.path.lexists(directory), directory
        # The old .env read is the physical one's: its container stopped, the
        # lexical one's left running.
        assert _table(tmp_path) == ([
            ("mon-phys", "exited" if layout.stopped == "mon-phys" else "running"),
            ("mon-lex", "running")] if layout.stopped else [])

    def test_without_realpath_m_a_missing_directory_is_taken_as_given(self, tmp_path):
        layout = _layout(tmp_path, "link-missing-suffix")
        result, commands, src = self._main(tmp_path, layout, True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert commands == _deploy(tmp_path, src, layout.given, files=self.PTP)
        assert _tree(layout.physical)["docker-compose.yml"] == (
            stand_in("docker-compose.deploy.yml").encode())

    # ---- the resolution itself (sourced: nothing written)

    @staticmethod
    def _resolved(tmp_path, given: str, cwd: str, fallback: bool, env=None) -> str:
        prelude = _realpath_without_m(tmp_path / "no-m-bin") if fallback else ""
        result, _, _ = call(
            tmp_path, prelude + f"cd {shlex.quote(cwd)}; DEPLOY_DIR={shlex.quote(given)}; "
            "resolve_deploy_dir; printf '<%s>' \"$DEPLOY_DIR\"", env)
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("<") and result.stdout.endswith(">"), result.stdout
        return result.stdout[1:-1]

    @pytest.mark.parametrize("fallback", [False, True], ids=["realpath-m", "no-realpath-m"])
    def test_a_missing_relative_value_from_the_root_has_one_slash(self, tmp_path, fallback):
        name = f"monitoring-test-absent-{os.getpid()}-{tmp_path.name}"
        assert not os.path.lexists(f"/{name}")
        assert self._resolved(tmp_path, name, "/", fallback) == f"/{name}"

    @pytest.mark.parametrize("exists", [True, False], ids=["existing", "missing"])
    @pytest.mark.parametrize("fallback", [False, True], ids=["realpath-m", "no-realpath-m"])
    def test_an_option_like_relative_value_is_a_directory(self, tmp_path, fallback, exists):
        work = tmp_path / "work"
        (work / "--help" if exists else work).mkdir(parents=True)
        (tmp_path / "work-link").symlink_to(work)
        assert self._resolved(tmp_path, "--help", str(tmp_path / "work-link"),
                              fallback) == f"{work}/--help"

    @pytest.mark.parametrize("fallback", [False, True], ids=["realpath-m", "no-realpath-m"])
    def test_cdpath_is_ignored(self, tmp_path, fallback):
        work, other = tmp_path / "work", tmp_path / "other"
        (work / "dep").mkdir(parents=True)
        (other / "dep").mkdir(parents=True)
        assert self._resolved(tmp_path, "dep", str(work), fallback,
                              {"CDPATH": str(other)}) == f"{work}/dep"

    @pytest.mark.parametrize("exists", [True, False], ids=["existing", "missing"])
    @pytest.mark.parametrize("fallback", [False, True], ids=["realpath-m", "no-realpath-m"])
    def test_a_final_newline_is_kept(self, tmp_path, fallback, exists):
        (tmp_path / "dep").mkdir()
        if exists:
            (tmp_path / "dep\n").mkdir()
        assert self._resolved(tmp_path, "dep\n", str(tmp_path), fallback) == f"{tmp_path}/dep\n"

    def test_the_records_toml_check_uses_the_same_path(self, tmp_path, mv2):
        # (C10) The TOML self-copy check compares with the one resolved path:
        # a TOML in <lex>/dep, beside the deployment <lex>/dep\n, is no file
        # the deployment writes (a second resolution dropping the newline
        # would read it as one).
        lexical = tmp_path / "lex"
        (lexical / "dep").mkdir(parents=True)
        decoy = lexical / "dep" / "docker-compose.yml"
        decoy.write_bytes(mv2.content)
        deploy = lexical / "dep\n"
        result, _, _ = call(tmp_path, _probe_docker(tmp_path, deploy) + "main",
                            {**mv2.env("adecwatts"), "ADECWATTS_CONFIG": str(decoy),
                             "MONITORING_DOCKER_DIR": str(deploy)})
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == []
        assert (deploy / "adecwatts.toml").read_bytes() == mv2.content
        assert decoy.read_bytes() == mv2.content


# ---------- ADR 0019 amendment 5 (C11, E4): non-regular deployment files refused ----

# The read-only calls a run may make before a refusal: the units' state, docker's
# version and queries. Anything else is a change.
READ_ONLY_CALLS = (["systemctl", "is-active"], ["systemctl", "is-enabled"], ["docker", "--version"],
                   ["docker", "compose", "version"], ["docker", "ps"], ["docker", "inspect"],
                   ["docker", "container", "inspect"], ["docker", "container", "ls"],
                   ["docker", "info"])


def _acted(tmp_path) -> list[str]:
    """The stubbed calls that are no read-only query: a build, a pull, a clone, a
    temporary directory, a unit change, a stop, an ``up``..."""
    return [command for command in stub_calls(tmp_path)
            if not any(command.split()[:len(prefix)] == prefix for prefix in READ_ONLY_CALLS)]


def _kinds(directory: Path) -> dict[str, bytes | str]:
    """``directory``'s entries: a regular file's content, else its kind, never opened."""
    kinds = {}
    for entry in sorted(directory.iterdir()):
        mode = os.lstat(entry).st_mode
        kinds[entry.name] = (entry.read_bytes() if stat.S_ISREG(mode) else
                             "link" if stat.S_ISLNK(mode) else
                             "directory" if stat.S_ISDIR(mode) else
                             "fifo" if stat.S_ISFIFO(mode) else
                             "socket" if stat.S_ISSOCK(mode) else "other")
    return kinds


def _make_entry(place: Path, kind: str, tmp_path: Path) -> None:
    """A ``kind`` of entry at ``place``: no regular file there."""
    if kind == "directory":
        place.mkdir()
    elif kind == "fifo":
        os.mkfifo(place)
    elif kind == "socket":
        # Bound from its directory: a socket path is limited to 108 bytes.
        here = os.getcwd()
        server = socket.socket(socket.AF_UNIX)
        try:
            os.chdir(place.parent)
            server.bind(place.name)
        finally:
            os.chdir(here)
            server.close()
    elif kind == "link-to-a-file":
        target = tmp_path / f"target-of-{place.name}"
        target.write_text("# a regular file elsewhere\n")
        place.symlink_to(target)
    else:
        assert kind == "dangling-link"
        place.symlink_to(tmp_path / f"gone-{place.name}")


ENTRY_KINDS = ["directory", "fifo", "socket", "link-to-a-file", "dangling-link"]
# (args, DRIVERS or None, the files the run writes, some it does not)
OUTPUT_RUNS = {
    "container": ([], None, ["docker-compose.yml", ".env"],
                  [PTP_FILE, MV2_ALONE, MV2_BESIDE, "adecwatts.toml", MCP39F_ALONE]),
    "ptp-container": (["--ptp", "ptp-container"], None, ["docker-compose.yml", ".env", PTP_FILE],
                      [MV2_ALONE, "mcp39f.toml"]),
    "ptp-only": (["--ptp-only"], None, [".env", PTP_FILE],
                 ["docker-compose.yml", MV2_BESIDE, "adecwatts.toml"]),
    "mv2-alone": ([], "adecwatts", ["docker-compose.yml", ".env", MV2_ALONE, "adecwatts.toml"],
                  [MV2_BESIDE, PTP_FILE, "mcp39f.toml", MCP39F_ALONE]),
    "mv2-beside": ([], "ppk2,adecwatts",
                   ["docker-compose.yml", ".env", MV2_BESIDE, "adecwatts.toml"],
                   [MV2_ALONE, PTP_FILE]),
    "mcp39f-alone": ([], "mcp39f", ["docker-compose.yml", ".env", MCP39F_ALONE, "mcp39f.toml"],
                     [MCP39F_BESIDE, MV2_ALONE, "adecwatts.toml"]),
    "mcp39f-beside-ptp": (["--ptp", "ptp-container"], "ppk2,mcp39f",
                          ["docker-compose.yml", ".env", MCP39F_BESIDE, "mcp39f.toml", PTP_FILE],
                          [MCP39F_ALONE]),
    "both-alone": ([], "adecwatts,mcp39f",
                   ["docker-compose.yml", ".env", MV2_ALONE, "adecwatts.toml", MCP39F_ALONE,
                    "mcp39f.toml"], [MV2_BESIDE, MCP39F_BESIDE, PTP_FILE]),
}
OUTPUT_CASES = [(run, name, kind) for run, (_, _, written, _) in OUTPUT_RUNS.items()
                for name in written for kind in ENTRY_KINDS]
UNUSED_CASES = [(run, name, kind) for run, (_, _, _, unused) in OUTPUT_RUNS.items()
                for name in unused for kind in ("directory", "dangling-link")]


class TestNonRegularOutputs:
    """Every file a run writes in the deployment directory is absent or a regular file (C11, E4).

    The .env, the manifest (not with --ptp-only), each selected records
    driver's override (as deployed) and TOML copy, the PTP container's file
    with ptp-container: a directory, a FIFO, a socket or a link (to a file or
    dangling) there is refused before any change, ``[ERROR] <dir>/<name> exists
    and is not a regular file: remove it first.``, exit 1; the files this run
    does not write are not checked.
    """

    def _setup(self, tmp_path, name: str, kind: str):
        """A deployment in place (manifest, .env of the container's stack), its
        container running; ``name`` replaced by a ``kind``."""
        deploy = tmp_path / "deploy"
        deploy.mkdir()
        for regular, text in (("docker-compose.yml", "# the earlier manifest\n"),
                              (".env", f"{ENV_COMMENT}\nCOMPOSE_PROJECT_NAME=monitoring\n"
                                       "MONITORING_PTP_STACK=container\n")):
            if regular != name:
                (deploy / regular).write_text(text)
        _make_entry(deploy / name, kind, tmp_path)
        return deploy

    def _run(self, tmp_path, run: str, mv2, meter):
        args, drivers, _, _ = OUTPUT_RUNS[run]
        env = {"MONITORING_DOCKER_DIR": str(tmp_path / "deploy"),
               **(_records_env(drivers, mv2, meter) if drivers else {})}
        return call(tmp_path, _probe_docker(tmp_path, tmp_path / "deploy")
                    + f"main {shlex.join(args)}", env,
                    containers=[_stack_container("monitoring-service")])

    @pytest.mark.parametrize(("run", "name", "kind"), OUTPUT_CASES,
                             ids=[f"{r}-{n}-{k}" for r, n, k in OUTPUT_CASES])
    def test_a_file_the_run_writes_that_is_no_regular_file_is_refused(self, tmp_path, mv2, meter,
                                                                       run, name, kind):
        deploy = self._setup(tmp_path, name, kind)
        before = _kinds(deploy)
        result, commands, _ = self._run(tmp_path, run, mv2, meter)
        assert result.returncode == 1, result.stdout + result.stderr
        assert _errors(result.stderr) == [
            f"[ERROR] {deploy}/{name} exists and is not a regular file: remove it first."]
        assert _acted(tmp_path) == [] and commands == [], stub_calls(tmp_path)
        assert _kinds(deploy) == before
        assert not (tmp_path / "at-up").exists()
        assert _table(tmp_path) == [("monitoring-service", "running")]
        assert mv2.toml.read_bytes() == mv2.content and meter.toml.read_bytes() == meter.content

    @pytest.mark.parametrize(("run", "name", "kind"), UNUSED_CASES,
                             ids=[f"{r}-{n}-{k}" for r, n, k in UNUSED_CASES])
    def test_a_name_the_run_does_not_write_is_left_alone(self, tmp_path, mv2, meter, run, name,
                                                         kind):
        deploy = self._setup(tmp_path, name, kind)
        result, commands, _ = self._run(tmp_path, run, mv2, meter)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == []
        assert [c for c in commands if f" {UP} " in f" {c} "], commands
        assert _kinds(deploy)[name] == {"directory": "directory"}.get(kind, "link")
        written = OUTPUT_RUNS[run][2]
        assert {n: k for n, k in _kinds(deploy).items() if n in written} == {
            n: _kinds(tmp_path / "at-up")[n] for n in written}
        assert all(isinstance(_kinds(deploy)[n], bytes) for n in written)

    @pytest.mark.parametrize("name", ["docker-compose.yml", ".env"])
    def test_the_refusal_names_the_physical_directory(self, tmp_path, name):
        # (C10, C11) MONITORING_DOCKER_DIR given as <lex>/link/.. (the link to
        # <phys>/sub): the line names <phys>, where the run would write, not
        # the value as given nor <lex>.
        lexical, physical = tmp_path / "lex", tmp_path / "phys"
        (physical / "sub").mkdir(parents=True)
        lexical.mkdir()
        (lexical / "link").symlink_to(physical / "sub")
        (physical / name).mkdir()
        before = _kinds(physical)
        result, commands, _ = call(tmp_path, _probe_docker(tmp_path, physical) + "main",
                                   {"MONITORING_DOCKER_DIR": f"{lexical}/link/.."})
        assert result.returncode == 1, result.stdout + result.stderr
        assert _errors(result.stderr) == [
            f"[ERROR] {physical}/{name} exists and is not a regular file: remove it first."]
        assert _acted(tmp_path) == [] and commands == [], stub_calls(tmp_path)
        assert _kinds(physical) == before
        assert _kinds(lexical) == {"link": "link"}


# ------- ADR 0019 amendment 5 (C12, E3): only the deployment's own old container ----

NAME_TAKEN = ("[ERROR] The container name {name} is taken by a container that is not a service "
              "container of the Compose project {project}: remove or rename it first.")


def _stop_id(name: str, generation: int = 0, drivers: str = "ppk2") -> str:
    """The trace of the stop of the container ``name`` (``generation``) by its full ID."""
    return f"docker stop -t {STOP_S} {container_id(name, generation)} [DRIVERS={drivers}]"


def _own(name: str, state: str = "running", project: str = "monitoring",
         service: str = "monitoring", **kwargs) -> dict:
    """A service container Compose made for ``project`` (no environment)."""
    return container(name, state, project=project, service=service, **kwargs)


def _taken_cases(needs: dict, foreign: dict) -> list[tuple[str, str, str, str]]:
    """(how, needed name, holder kind, holder state) for every needed name of every run."""
    return [(how, name, kind, state) for how, (_, _, names) in needs.items()
            for name in names for kind in foreign for state in ("running", "exited", "created")]


class TestOwnOldContainer:
    """Moving to ptp-container stops only the old deployment's own container, by its ID (C12).

    Rule 1: a running or restarting container with the old .env's exact name
    AND the labels project = the old .env's project (as Compose applies it,
    monitoring when none), service = monitoring, oneoff = False; ``docker stop
    -t 35`` gets the full ID the query returned. Rule 2: a container (any
    state) holding a name this deployment needs (its container's, and
    ``<container>-ptp`` with ptp-container) that is not a service container of
    the project deployed is refused before any change, in one query per name; a
    name docker cannot hold is not queried; one leading ``/`` dropped.
    """

    PTP = ("docker-compose.yml", PTP_FILE)
    HOW = {"ptp-container": ["--ptp", "ptp-container"], "ptp-only": ["--ptp-only"]}

    def _main(self, tmp_path, *args, env=None, **kwargs):
        return TestPtpContainer()._main(tmp_path, *args, env=env, **kwargs)

    def _expected(self, how, src, deploy_dir, stop=None, project="monitoring"):
        if how == "ptp-only":
            return TestPtpContainer._ptp_only(src, deploy_dir, project=project, stop=stop)
        return _deploy(None, src, deploy_dir, project=project, files=self.PTP, stop=stop)

    # ---- rule 1

    @pytest.mark.parametrize("state", ["running", "restarting"])
    @pytest.mark.parametrize("how", list(HOW))
    def test_the_old_container_is_stopped_by_its_full_id(self, tmp_path, how, state):
        _old_deployment(tmp_path / "deploy", "container", container="mon-old")
        table = [_own("mon-old", state), _own("mon-new", "exited")]
        result, commands, src, deploy_dir = self._main(
            tmp_path, *self.HOW[how], env={"MONITORING_CONTAINER": "mon-new"}, containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert commands == self._expected(how, src, deploy_dir, stop=_stop_id("mon-old"))
        assert _table(tmp_path) == [("mon-old", "exited"), ("mon-new", "exited")]

    HOLDERS = {
        "other-project": _own("mon-old", project="other"),
        "service-ptp": _own("mon-old", service="ptp"),
        "no-labels": container("mon-old"),
        "one-off": _own("mon-old", oneoff="True"),
        "no-one-off-label": container("mon-old", labels={
            "com.docker.compose.project": "monitoring", "com.docker.compose.service": "monitoring"}),
        "project-label-only": container("mon-old", labels={"com.docker.compose.project": "monitoring"}),
        "paused": _own("mon-old", "paused"),
        "exited": _own("mon-old", "exited"),
        "created": _own("mon-old", "created"),
    }

    @pytest.mark.parametrize("holder", list(HOLDERS))
    @pytest.mark.parametrize("how", list(HOW))
    def test_any_other_holder_of_the_old_name_stays_as_it_is(self, tmp_path, how, holder):
        _old_deployment(tmp_path / "deploy", "container", container="mon-old")
        table = [self.HOLDERS[holder]]
        result, commands, src, deploy_dir = self._main(
            tmp_path, *self.HOW[how], env={"MONITORING_CONTAINER": "mon-new"}, containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert commands == self._expected(how, src, deploy_dir)
        assert not [c for c in stub_calls(tmp_path) if c.split()[:2] == ["docker", "stop"]]
        assert read_table(tmp_path / CONTAINERS) == table

    PROJECT_LINES = [
        ("COMPOSE_PROJECT_NAME='mon-test'", "mon-test"),
        ('COMPOSE_PROJECT_NAME="mon-test"', "mon-test"),
        ("COMPOSE_PROJECT_NAME=mon-test # renamed later", "mon-test"),
        ("COMPOSE_PROJECT_NAME=mon-test\r", "mon-test"),
        ("COMPOSE_PROJECT_NAME = mon-test \t", "mon-test"),
        ("COMPOSE_PROJECT_NAME=other\nCOMPOSE_PROJECT_NAME=mon-test", "mon-test"),
        ("COMPOSE_PROJECT_NAME=mon-test\n#COMPOSE_PROJECT_NAME=other\nXCOMPOSE_PROJECT_NAME=other",
         "mon-test"),
        ("COMPOSE_PROJECT_NAME=", "monitoring"),
        ("COMPOSE_PROJECT_NAME=other\nCOMPOSE_PROJECT_NAME=''", "monitoring"),
        ("#COMPOSE_PROJECT_NAME=other", "monitoring"),
    ]

    @pytest.mark.parametrize(("line", "project"), PROJECT_LINES,
                             ids=["single-quoted", "double-quoted", "comment", "cr", "blanks",
                                  "last-wins", "comment-and-lookalike-after", "empty",
                                  "last-empty-quotes", "none"])
    def test_the_old_project_is_read_as_compose_applies_it(self, tmp_path, line, project):
        # The holder of the old name in that project is stopped; one of the
        # project a raw reading would give is not (a decoy of the same name
        # cannot coexist: the decoy runs the run before, as its own case).
        _env_in_place(tmp_path / "deploy", f"MONITORING_PTP_STACK=container\n"
                                           f"MONITORING_CONTAINER=mon-old\n{line}\n")
        env = {"MONITORING_CONTAINER": "mon-new", "MONITORING_PROJECT": project}
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env=env, containers=[_own("mon-old", project=project)])
        assert result.returncode == 0, result.stdout + result.stderr
        assert commands == self._expected("ptp-container", src, deploy_dir, project=project,
                                          stop=_stop_id("mon-old"))
        assert _table(tmp_path) == [("mon-old", "exited")]

    def test_a_holder_replaced_between_the_query_and_the_stop_survives(self, tmp_path):
        # Rule 1 and rule 3: the stop names the ID the query returned; the
        # container made under the name meanwhile is another one, left
        # running; that stop fails and the run ends before any file.
        before = _old_deployment(tmp_path / "deploy", "container", container="mon-old")
        newer = _own("mon-old", generation=1)
        deploy_dir = tmp_path / "deploy"
        probe = tmp_path / "replace-bin"
        probe.mkdir()
        write_docker_stub(probe, probe, calls=tmp_path / CALLS_LOG,
                          containers=tmp_path / CONTAINERS, other="print",
                          snapshot=[deploy_dir, tmp_path / "at-up"],
                          replace_at=[[r"^stop ", 1, [table_line(newer)]]])
        result, commands, _ = call(
            tmp_path, f"PATH={shlex.quote(str(probe))}:$PATH; main --ptp ptp-container",
            {"MONITORING_DOCKER_DIR": str(deploy_dir), "MONITORING_CONTAINER": "mon-new"},
            containers=[_own("mon-old")])
        assert result.returncode != 0, result.stdout + result.stderr
        assert [c for c in stub_calls(tmp_path) if c.split()[:2] == ["docker", "stop"]] == [
            f"docker stop -t {STOP_S} {container_id('mon-old')}"]
        assert read_table(tmp_path / CONTAINERS) == [newer]
        assert not [c for c in commands if f" {UP} " in f" {c} "], commands
        assert _tree(deploy_dir) == before
        assert not (tmp_path / "at-up").exists()

    @pytest.mark.parametrize(("recorded", "stopped"), [("/mon-old", True), ("/x/mon-old", False)],
                             ids=["the-name", "no-name-docker-can-hold"])
    def test_a_recorded_name_with_a_leading_slash_is_the_name(self, tmp_path, recorded, stopped):
        _env_in_place(tmp_path / "deploy", "MONITORING_PTP_STACK=container\n"
                                           f"MONITORING_CONTAINER={recorded}\n")
        result, commands, src, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env={"MONITORING_CONTAINER": "mon-new"},
            containers=[_own("mon-old")])
        assert result.returncode == 0, result.stdout + result.stderr
        assert commands == self._expected("ptp-container", src, deploy_dir,
                                          stop=_stop_id("mon-old") if stopped else None)

    def test_the_project_is_the_old_env_s_not_the_one_deployed(self, tmp_path):
        # The .env records mon-old, the run deploys monitoring: (C13) a rename
        # while mon-old has a container, refused before any change, so that
        # container is never stopped.
        before = _old_deployment(tmp_path / "deploy", "container", container="mon-old",
                                 project="mon-old")
        table = [_own("mon-old", project="mon-old")]
        result, commands, _, deploy_dir = self._main(
            tmp_path, "--ptp", "ptp-container", env={"MONITORING_CONTAINER": "mon-new"},
            containers=table)
        self._refused(tmp_path, result, commands, before,
                      RENAME_REFUSED.format(dir=deploy_dir, old="mon-old"))
        assert read_table(tmp_path / CONTAINERS) == table

    # ---- rule 2

    # (the stack of the deployment in place and of the run, its options, the
    # names it needs)
    NEEDS = {
        "container": ("container", [], ["monitoring-service"]),
        "ptp-container": ("ptp-container", ["--ptp", "ptp-container"],
                          ["monitoring-service", "monitoring-service-ptp"]),
        "ptp-only": ("ptp-container", ["--ptp-only"], ["monitoring-service-ptp"]),
    }
    FOREIGN = {
        "other-project": lambda name, state: _own(name, state, project="other"),
        "no-labels": lambda name, state: container(name, state),
        "one-off": lambda name, state: _own(name, state, oneoff="True"),
        "no-one-off-label": lambda name, state: container(name, state, labels={
            "com.docker.compose.project": "monitoring",
            "com.docker.compose.service": "monitoring"}),
    }
    TAKEN_CASES = _taken_cases(NEEDS, FOREIGN)

    def _in_place(self, tmp_path, how, container_name="monitoring-service"):
        """The same project's deployment in place, its stack the run's (nothing to stop)."""
        return _old_deployment(tmp_path / "deploy", self.NEEDS[how][0], container=container_name)

    def _refused(self, tmp_path, result, commands, before, error):
        assert result.returncode == 1, result.stdout + result.stderr
        assert _errors(result.stderr) == [error]
        assert _acted(tmp_path) == [] and commands == [], stub_calls(tmp_path)
        assert _tree(tmp_path / "deploy") == before
        assert not (tmp_path / "at-up").exists()

    @pytest.mark.parametrize(("how", "name", "kind", "state"), TAKEN_CASES,
                             ids=[f"{h}-{n}-{k}-{s}" for h, n, k, s in TAKEN_CASES])
    def test_a_needed_name_held_by_no_service_container_of_the_project_is_refused(
            self, tmp_path, how, name, kind, state):
        before = self._in_place(tmp_path, how)
        table = [self.FOREIGN[kind](name, state)]
        result, commands, _, _ = self._main(tmp_path, *self.NEEDS[how][1], containers=table)
        self._refused(tmp_path, result, commands, before,
                      NAME_TAKEN.format(name=name, project="monitoring"))
        assert read_table(tmp_path / CONTAINERS) == table

    @pytest.mark.parametrize("how", list(NEEDS))
    def test_the_project_deployed_is_the_one_named(self, tmp_path, how):
        # A holder of the default project, the run deploying another (its own
        # deployment in place records it): refused, naming that project.
        _old_deployment(tmp_path / "deploy", self.NEEDS[how][0], project="mon-test")
        before = _tree(tmp_path / "deploy")
        name = self.NEEDS[how][2][-1]
        result, commands, _, _ = self._main(tmp_path, *self.NEEDS[how][1],
                                            env={"MONITORING_PROJECT": "mon-test"},
                                            containers=[_own(name)])
        self._refused(tmp_path, result, commands, before,
                      NAME_TAKEN.format(name=name, project="mon-test"))

    @pytest.mark.parametrize("label", ["project", "oneoff"])
    def test_a_label_holding_a_newline_hides_no_holder(self, tmp_path, label):
        # One holder printed over two lines, the first as a service container
        # of the project would be, the second not: refused all the same.
        before = self._in_place(tmp_path, "container")
        if label == "project":
            holder = container("monitoring-service", project="monitoring|False\nother",
                               service="monitoring")
        else:
            holder = container("monitoring-service", project="monitoring", service="monitoring",
                               oneoff="False\nother|False")
        result, commands, _, _ = self._main(tmp_path, containers=[holder])
        self._refused(tmp_path, result, commands, before,
                      NAME_TAKEN.format(name="monitoring-service", project="monitoring"))
        assert read_table(tmp_path / CONTAINERS) == [holder]

    @pytest.mark.parametrize("label", ["project", "oneoff"])
    def test_a_label_whose_every_line_reads_as_the_project_s_hides_no_holder(self, tmp_path,
                                                                            label):
        # (C12 rule 2) A holder of another project (or a one-off) whose label
        # holds a newline such that each line it would print as plain text
        # reads "monitoring|False": still not a service container of the
        # project, refused before any change.
        before = self._in_place(tmp_path, "container")
        if label == "project":
            holder = container("monitoring-service", project="monitoring|False\nmonitoring",
                               service="monitoring")
        else:
            holder = container("monitoring-service", project="monitoring", service="monitoring",
                               oneoff="False\nmonitoring|False")
        result, commands, _, _ = self._main(tmp_path, containers=[holder])
        self._refused(tmp_path, result, commands, before,
                      NAME_TAKEN.format(name="monitoring-service", project="monitoring"))
        assert read_table(tmp_path / CONTAINERS) == [holder]

    @pytest.mark.parametrize("state", ["running", "exited", "created", "paused"])
    @pytest.mark.parametrize("how", list(NEEDS))
    def test_a_holder_inside_the_project_is_allowed(self, tmp_path, how, state):
        # Compose recreates it: no refusal, nothing stopped by the installer.
        self._in_place(tmp_path, how)
        table = [_own(name, state, service="ptp" if name.endswith("-ptp") else "monitoring")
                 for name in self.NEEDS[how][2]]
        result, commands, _, _ = self._main(tmp_path, *self.NEEDS[how][1], containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in commands if f" {UP} " in f" {c} "], commands
        assert not [c for c in stub_calls(tmp_path) if c.split()[:2] == ["docker", "stop"]]
        assert read_table(tmp_path / CONTAINERS) == table

    @pytest.mark.parametrize(("how", "name"), [("container", "monitoring-service-ptp"),
                                               ("ptp-only", "monitoring-service")])
    def test_a_name_the_run_does_not_need_is_not_checked(self, tmp_path, how, name):
        self._in_place(tmp_path, how)
        result, commands, _, _ = self._main(tmp_path, *self.NEEDS[how][1],
                                            containers=[container(name)])
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in commands if f" {UP} " in f" {c} "], commands

    @pytest.mark.parametrize("how", ["container", "ptp-container"])
    def test_look_alikes_of_a_dotted_name_hold_nothing(self, tmp_path, how):
        self._in_place(tmp_path, how, container_name="mon.a")
        table = [container(n) for n in ("monXa", "monXa-ptp", "mon.a-old", "x-mon.a", "mon.ab")]
        result, commands, _, _ = self._main(tmp_path, *self.NEEDS[how][1],
                                            env={"MONITORING_CONTAINER": "mon.a"}, containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in commands if f" {UP} " in f" {c} "], commands
        # The control: the dotted name itself held outside the project.
        second = tmp_path / "control"
        second.mkdir()
        self._in_place(second, how, container_name="mon.a")
        result, _, _, _ = self._main(second, *self.NEEDS[how][1],
                                     env={"MONITORING_CONTAINER": "mon.a"},
                                     containers=[*table, container("mon.a")])
        assert _errors(result.stderr) == [NAME_TAKEN.format(name="mon.a", project="monitoring")]

    @pytest.mark.parametrize("locale", LOCALES)
    @pytest.mark.parametrize(("requested", "holder"), [
        ("api[12]", "api1"), ("mon+a", "monna"), ("x|mon-a", "mon-a"), ("-mon", "-mon"),
        ("a", "a"), ("mon" + E_ACUTE, "mon" + E_ACUTE), (E_ACUTE + "mon", E_ACUTE + "mon"),
    ], ids=["bracket-class", "plus", "alternation", "leading-dash", "one-character",
            "e-acute-inside", "e-acute-first"])
    @pytest.mark.parametrize("how", ["container", "ptp-container"])
    def test_a_name_docker_cannot_hold_is_not_queried(self, tmp_path, how, requested, holder,
                                                      locale):
        # No container can bear it: no refusal, even with a container whose
        # name it matches read as a regular expression; and no query of it.
        _require_locale(locale)
        self._in_place(tmp_path, how, container_name=requested)
        result, commands, _, _ = self._main(
            tmp_path, *self.NEEDS[how][1],
            env={"MONITORING_CONTAINER": requested, "LC_ALL": locale, "LANG": locale},
            containers=[container(holder)])
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == []
        # The spec's rule, ASCII: [A-Za-z0-9][A-Za-z0-9_.-]+ (a "-ptp" twin of
        # a one-character name is a valid one, queried).
        needed = [requested, *([f"{requested}-ptp"] if how == "ptp-container" else [])]
        invalid = [n for n in needed if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]+", n,
                                                        re.ASCII)]
        assert invalid
        assert not [c for c in stub_calls(tmp_path) if c.split()[:2] == ["docker", "ps"]
                    and any(f"name=^{n}$" in c for n in invalid)], stub_calls(tmp_path)

    @pytest.mark.parametrize("locale", LOCALES)
    def test_a_valid_name_is_queried_in_every_locale(self, tmp_path, locale):
        # The control of the previous test: ASCII letters, digits, '_', '.', '-'.
        _require_locale(locale)
        self._in_place(tmp_path, "container", container_name="Mon_9.z-Q")
        result, _, _, _ = self._main(
            tmp_path, env={"MONITORING_CONTAINER": "Mon_9.z-Q", "LC_ALL": locale, "LANG": locale},
            containers=[container("Mon_9.z-Q")])
        assert _errors(result.stderr) == [NAME_TAKEN.format(name="Mon_9.z-Q", project="monitoring")]

    @pytest.mark.parametrize("how", ["container", "ptp-container"])
    def test_one_leading_slash_of_the_name_is_dropped(self, tmp_path, how):
        before = self._in_place(tmp_path, how, container_name="mon-a")
        result, commands, _, _ = self._main(tmp_path, *self.NEEDS[how][1],
                                            env={"MONITORING_CONTAINER": "/mon-a"},
                                            containers=[container("mon-a")])
        self._refused(tmp_path, result, commands, before,
                      NAME_TAKEN.format(name="mon-a", project="monitoring"))

    @pytest.mark.parametrize("how", list(NEEDS))
    def test_a_holder_removed_after_the_name_query_makes_no_refusal(self, tmp_path, how):
        # One query per name: a second one, finding the name free after
        # Compose removed its holder to recreate it, cannot refuse it.
        self._in_place(tmp_path, how)
        name = self.NEEDS[how][2][0]
        probe = tmp_path / "recreate-bin"
        probe.mkdir()
        write_docker_stub(probe, probe, calls=tmp_path / CALLS_LOG,
                          containers=tmp_path / CONTAINERS, other="print",
                          snapshot=[tmp_path / "deploy", tmp_path / "at-up"],
                          replace_at=[[rf"^ps .*name=\^{re.escape(name)}\$", 2, []]])
        result, commands, _ = call(
            tmp_path, f"PATH={shlex.quote(str(probe))}:$PATH; "
            f"main {shlex.join(self.NEEDS[how][1])}",
            {"MONITORING_DOCKER_DIR": str(tmp_path / "deploy")},
            containers=[_own(name, service="ptp" if name.endswith("-ptp") else "monitoring")])
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == []
        assert [c for c in commands if f" {UP} " in f" {c} "], commands

    @pytest.mark.parametrize("how", list(NEEDS))
    def test_a_failing_name_query_ends_the_run_before_any_change(self, tmp_path, how):
        before = self._in_place(tmp_path, how)
        name = self.NEEDS[how][2][0]
        probe = tmp_path / "failing-bin"
        probe.mkdir()
        write_docker_stub(probe, probe, calls=tmp_path / CALLS_LOG,
                          containers=tmp_path / CONTAINERS, other="print",
                          snapshot=[tmp_path / "deploy", tmp_path / "at-up"],
                          fail_matching=[rf"^ps (?!.*label=).*name=\^{re.escape(name)}\$"])
        result, commands, _ = call(
            tmp_path, f"PATH={shlex.quote(str(probe))}:$PATH; "
            f"main {shlex.join(self.NEEDS[how][1])}",
            {"MONITORING_DOCKER_DIR": str(tmp_path / "deploy")},
            containers=[_own(name, service="ptp" if name.endswith("-ptp") else "monitoring")])
        assert result.returncode != 0, result.stdout + result.stderr
        # The control: the failing query was made.
        assert [c for c in stub_calls(tmp_path) if re.search(rf"name=\^{re.escape(name)}\$", c)]
        assert _acted(tmp_path) == [] and commands == [], stub_calls(tmp_path)
        assert _tree(tmp_path / "deploy") == before
        assert not (tmp_path / "at-up").exists()


# ------------- ADR 0019 amendment 5 (C13, E2): no in-place project rename ----

RENAME_REFUSED = ("[ERROR] {dir}/.env records the Compose project {old}, which still has "
                  "containers: take it down first (docker compose -p {old} down --remove-orphans), "
                  "or keep MONITORING_PROJECT={old}.")
PROJECT_IN_USE = ("[ERROR] The Compose project {project} already has containers of another "
                  "deployment: choose another MONITORING_PROJECT, or take that one down first.")


class TestProjectRename:
    """A deployment directory keeps its Compose project while that project has containers (C13).

    Rule 1: the .env in place records another project than MONITORING_PROJECT
    (as Compose applies it, ``monitoring`` when none) and that project still
    has containers, in any state: refused, naming it and the remedy. Rule 2:
    the project deployed is new to this directory (no .env, or one recording
    another project) and already has containers, wherever: refused. Rule 3: a
    same-project rerun, a rename once the old project is down, a new project
    without containers proceed. Each before any change; a failing query aborts.
    """

    HOW = {"container": [], "ptp-container": ["--ptp", "ptp-container"],
           "ptp-only": ["--ptp-only"]}
    STACK = {"container": "container", "ptp-container": "ptp-container",
             "ptp-only": "ptp-container"}

    def _main(self, tmp_path, *args, env=None, **kwargs):
        return TestPtpContainer()._main(tmp_path, *args, env=env, **kwargs)

    def _refused(self, tmp_path, result, commands, before, error, table):
        assert result.returncode == 1, result.stdout + result.stderr
        assert _errors(result.stderr) == [error]
        assert _acted(tmp_path) == [] and commands == [], stub_calls(tmp_path)
        if before is None:
            assert not (tmp_path / "deploy").exists()
        else:
            assert _tree(tmp_path / "deploy") == before
        assert not (tmp_path / "at-up").exists()
        assert read_table(tmp_path / CONTAINERS) == table

    @staticmethod
    def _project_table(project: str, state: str, name: str = "monitoring-service"):
        return [_own(name, state, project=project, env=["MONITORING_PTP_STACK=host"])]

    # ---- rule 1

    @pytest.mark.parametrize("state", ["running", "exited", "created", "paused"])
    @pytest.mark.parametrize("renamed", [False, True], ids=["same-names", "container-renamed"])
    @pytest.mark.parametrize("how", list(HOW))
    def test_a_rename_while_the_old_project_has_containers_is_refused(self, tmp_path, how,
                                                                     renamed, state):
        before = _old_deployment(tmp_path / "deploy", self.STACK[how], project="mon-old")
        table = self._project_table("mon-old", state)
        env = {"MONITORING_PROJECT": "mon-new",
               **({"MONITORING_CONTAINER": "mon-x"} if renamed else {})}
        result, commands, _, deploy_dir = self._main(tmp_path, *self.HOW[how], env=env,
                                                     containers=table)
        self._refused(tmp_path, result, commands, before,
                      RENAME_REFUSED.format(dir=deploy_dir, old="mon-old"), table)

    def test_a_one_off_of_the_old_project_counts(self, tmp_path):
        before = _old_deployment(tmp_path / "deploy", "container", project="mon-old")
        table = [_own("mon-old-run-1", "exited", project="mon-old", oneoff="True")]
        result, commands, _, deploy_dir = self._main(
            tmp_path, env={"MONITORING_PROJECT": "mon-new"}, containers=table)
        self._refused(tmp_path, result, commands, before,
                      RENAME_REFUSED.format(dir=deploy_dir, old="mon-old"), table)

    OLD_PROJECT_LINES = [
        ("COMPOSE_PROJECT_NAME='mon-old'", "mon-old"),
        ('COMPOSE_PROJECT_NAME="mon-old"', "mon-old"),
        ("COMPOSE_PROJECT_NAME=mon-old # was mon-x", "mon-old"),
        ("COMPOSE_PROJECT_NAME=mon-old\r", "mon-old"),
        ("export COMPOSE_PROJECT_NAME : mon-old", "mon-old"),
        ("COMPOSE_PROJECT_NAME=mon-x\nCOMPOSE_PROJECT_NAME=mon-old", "mon-old"),
        ("COMPOSE_PROJECT_NAME=mon-old\n#COMPOSE_PROJECT_NAME=mon-x\nXCOMPOSE_PROJECT_NAME=mon-x",
         "mon-old"),
        ("COMPOSE_PROJECT_NAME=", "monitoring"),
        ("COMPOSE_PROJECT_NAME=mon-x\nCOMPOSE_PROJECT_NAME=''", "monitoring"),
        ("#COMPOSE_PROJECT_NAME=mon-x", "monitoring"),
    ]
    OLD_PROJECT_IDS = ["single-quoted", "double-quoted", "comment", "cr", "export-colon",
                       "last-wins", "comment-and-lookalike-after", "empty", "last-empty-quotes",
                       "none"]

    @pytest.mark.parametrize(("line", "old"), OLD_PROJECT_LINES, ids=OLD_PROJECT_IDS)
    def test_the_old_project_is_read_as_compose_applies_it(self, tmp_path, line, old):
        # Containers of the applied project and of the raw-reading decoy
        # mon-x: the refusal names the applied one.
        before = _env_in_place(tmp_path / "deploy", f"MONITORING_PTP_STACK=container\n{line}\n")
        table = [*self._project_table(old, "running"), _own("decoy", project="mon-x")]
        result, commands, _, deploy_dir = self._main(
            tmp_path, env={"MONITORING_PROJECT": "mon-new"}, containers=table)
        self._refused(tmp_path, result, commands, before,
                      RENAME_REFUSED.format(dir=deploy_dir, old=old), table)

    @pytest.mark.parametrize(("line", "old"), OLD_PROJECT_LINES, ids=OLD_PROJECT_IDS)
    def test_keeping_the_project_as_compose_applies_it_proceeds(self, tmp_path, line, old):
        # The same .env, MONITORING_PROJECT its applied project: a rerun.
        _env_in_place(tmp_path / "deploy", f"MONITORING_PTP_STACK=container\n{line}\n")
        table = self._project_table(old, "running")
        result, commands, src, deploy_dir = self._main(
            tmp_path, env={"MONITORING_PROJECT": old}, containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert commands == _deploy(None, src, deploy_dir, project=old)

    # ---- rule 2

    @pytest.mark.parametrize("state", ["running", "exited", "created"])
    @pytest.mark.parametrize("place", ["no-env", "no-deployment", "env-of-a-project-taken-down"])
    @pytest.mark.parametrize("how", list(HOW))
    def test_a_project_new_here_with_containers_elsewhere_is_refused(self, tmp_path, how, place,
                                                                     state):
        deploy_dir = tmp_path / "deploy"
        before = None
        if place == "no-env":
            deploy_dir.mkdir()
            (deploy_dir / "docker-compose.yml").write_text("# the earlier manifest\n")
            before = _tree(deploy_dir)
        elif place == "env-of-a-project-taken-down":
            before = _old_deployment(deploy_dir, self.STACK[how], project="mon-gone")
        # Another directory's deployment of the project, its container.
        table = self._project_table("monitoring", state, name="elsewhere")
        result, commands, _, _ = self._main(tmp_path, *self.HOW[how], containers=table)
        self._refused(tmp_path, result, commands, before,
                      PROJECT_IN_USE.format(project="monitoring"), table)

    @pytest.mark.parametrize("how", list(HOW))
    def test_the_refusal_names_the_project_deployed(self, tmp_path, how):
        # A project other than the default one, in use elsewhere (an exited
        # container): the line names it.
        table = self._project_table("mon-new", "exited", name="elsewhere")
        result, commands, _, _ = self._main(
            tmp_path, *self.HOW[how],
            env={"MONITORING_PROJECT": "mon-new", "MONITORING_CONTAINER": "mon-x"},
            containers=table)
        self._refused(tmp_path, result, commands, None,
                      PROJECT_IN_USE.format(project="mon-new"), table)

    def test_the_rename_refusal_names_the_physical_directory(self, tmp_path):
        # (C10) MONITORING_DOCKER_DIR given as <lex>/link/.. (the link to
        # <phys>/sub): the .env read and named is <phys>'s.
        lexical, physical = tmp_path / "lex", tmp_path / "phys"
        _old_deployment(physical, "container", project="mon-old")
        (physical / "sub").mkdir()
        lexical.mkdir()
        (lexical / "link").symlink_to(physical / "sub")
        before = _kinds(physical)
        table = self._project_table("mon-old", "running")
        result, commands, _ = call(tmp_path, _probe_docker(tmp_path, physical) + "main",
                                   {"MONITORING_DOCKER_DIR": f"{lexical}/link/..",
                                    "MONITORING_PROJECT": "mon-new"}, containers=table)
        assert result.returncode == 1, result.stdout + result.stderr
        assert _errors(result.stderr) == [RENAME_REFUSED.format(dir=physical, old="mon-old")]
        assert _acted(tmp_path) == [] and commands == [], stub_calls(tmp_path)
        assert _kinds(physical) == before
        assert _kinds(lexical) == {"link": "link"}
        assert read_table(tmp_path / CONTAINERS) == table

    # ---- rule 3

    def _expected(self, how, src, deploy_dir, project="monitoring"):
        """The run as before Phase 4, nothing to stop: build, up and ps."""
        if how == "ptp-only":
            return TestPtpContainer._ptp_only(src, deploy_dir, project=project)
        files = ("docker-compose.yml", *((PTP_FILE,) if how == "ptp-container" else ()))
        return _deploy(None, src, deploy_dir, project=project, files=files)

    @pytest.mark.parametrize("how", list(HOW))
    def test_a_rename_after_the_old_project_was_taken_down_proceeds(self, tmp_path, how):
        _old_deployment(tmp_path / "deploy", self.STACK[how], project="mon-old")
        table = [_own("unrelated", project="other")]
        result, commands, src, deploy_dir = self._main(
            tmp_path, *self.HOW[how], env={"MONITORING_PROJECT": "mon-new"}, containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in commands if c.startswith("docker compose -p mon-new ")
                and f" {UP} " in f" {c} "], commands
        assert commands == self._expected(how, src, deploy_dir, project="mon-new")
        assert _env_file(deploy_dir)["COMPOSE_PROJECT_NAME"] == "mon-new"
        assert read_table(tmp_path / CONTAINERS) == table

    @pytest.mark.parametrize("how", list(HOW))
    def test_a_new_project_without_containers_proceeds(self, tmp_path, how):
        table = [_own("monitoring-service", project="monitoring")]
        result, commands, src, deploy_dir = self._main(
            tmp_path, *self.HOW[how],
            env={"MONITORING_PROJECT": "mon-new", "MONITORING_CONTAINER": "mon-x"},
            containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in commands if c.startswith("docker compose -p mon-new ")
                and f" {UP} " in f" {c} "], commands
        assert commands == self._expected(how, src, deploy_dir, project="mon-new")
        assert read_table(tmp_path / CONTAINERS) == table

    @pytest.mark.parametrize("state", ["running", "exited"])
    @pytest.mark.parametrize("how", list(HOW))
    def test_a_same_project_rerun_proceeds(self, tmp_path, how, state):
        _old_deployment(tmp_path / "deploy", self.STACK[how])
        table = [_own("monitoring-service", state, env=["MONITORING_PTP_STACK=host"])]
        result, commands, src, deploy_dir = self._main(tmp_path, *self.HOW[how], containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in commands if c.startswith("docker compose -p monitoring ")
                and f" {UP} " in f" {c} "], commands
        assert commands == self._expected(how, src, deploy_dir)
        assert read_table(tmp_path / CONTAINERS) == table

    # ---- the safety controls (spec): the bench nodes, the dev PC

    def test_a_bench_node_s_host_stack_rerun_proceeds(self, tmp_path):
        # /opt/monitoring-docker's layout on the bench nodes: --ptp host, the
        # default project and names, its container running.
        _old_deployment(tmp_path / "deploy", "host")
        table = [_own("monitoring-service", env=["MONITORING_PTP_STACK=host"])]
        result, commands, src, deploy_dir = self._main(tmp_path, "--ptp", "host",
                                                       active=HOST_UNITS, containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == []
        assert commands == _deploy(None, src, deploy_dir)
        assert not [c for c in stub_calls(tmp_path) if c.split()[:2] == ["docker", "stop"]]
        assert read_table(tmp_path / CONTAINERS) == table

    @pytest.mark.parametrize("others_running", [False, True],
                             ids=["containers-removed", "the-other-s-running"])
    @pytest.mark.parametrize("rerun", ["monitoring", "monitoring-mcp39f"])
    def test_the_dev_pc_s_two_saved_deployments_side_by_side(self, tmp_path, meter, rerun,
                                                            others_running):
        # /opt/monitoring-docker (project monitoring) and
        # /opt/monitoring-mcp39f-docker (project monitoring-mcp39f), stack none,
        # their containers removed: each one's rerun proceeds, and so with the
        # other one's container running.
        dirs = {"monitoring": tmp_path / "monitoring-docker",
                "monitoring-mcp39f": tmp_path / "monitoring-mcp39f-docker"}
        names = {"monitoring": "monitoring-service", "monitoring-mcp39f": "monitoring-mcp39f"}
        for project, directory in dirs.items():
            _old_deployment(directory, "none", project=project, container=names[project])
        other = "monitoring-mcp39f" if rerun == "monitoring" else "monitoring"
        table = ([_own(names[other], project=other, env=["MONITORING_PTP_STACK=none"])]
                 if others_running else [])
        kept = _tree(dirs[other])
        env = {"MONITORING_PROJECT": rerun, "MONITORING_DOCKER_DIR": str(dirs[rerun]),
               "MONITORING_CONTAINER": names[rerun]}
        if rerun == "monitoring-mcp39f":
            env.update({"DRIVERS": "mcp39f", "MCP39F_CONFIG": str(meter.toml),
                        "MCP39F_PORT": str(meter.port)})
        result, commands, src = call(tmp_path, _probe_docker(tmp_path, dirs[rerun])
                                     + "main --ptp none", env, containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == []
        assert [c for c in commands if c.startswith(f"docker compose -p {rerun} -f {dirs[rerun]}/")
                and f" {UP} " in f" {c} "], commands
        # The whole run as before Phase 4: the build, one up and ps of its own
        # project and files, no stop (nor in the raw call log).
        assert commands == (
            _deploy(None, src, dirs[rerun]) if rerun == "monitoring" else
            _deploy(None, src, dirs[rerun], project=rerun, drivers="mcp39f",
                    files=("docker-compose.yml", MCP39F_ALONE)))
        assert not [c for c in stub_calls(tmp_path) if c.split()[:2] == ["docker", "stop"]]
        assert _tree(dirs[other]) == kept
        assert read_table(tmp_path / CONTAINERS) == table

    # ---- a failing query

    @pytest.mark.parametrize(("rule", "failing"), [
        ("rule-1", r"^ps .*label=com\.docker\.compose\.project=mon-old(\s|$)"),
        ("rule-2", r"^ps .*label=com\.docker\.compose\.project=mon-new(\s|$)"),
    ])
    @pytest.mark.parametrize("how", list(HOW))
    def test_a_failing_project_query_ends_the_run_before_any_change(self, tmp_path, how, rule,
                                                                    failing):
        # Rule 1's query (the old project's) and rule 2's (the new one's,
        # made on a rename once the old project is down).
        before = _old_deployment(tmp_path / "deploy", self.STACK[how], project="mon-old")
        probe = tmp_path / "failing-bin"
        probe.mkdir()
        write_docker_stub(probe, probe, calls=tmp_path / CALLS_LOG,
                          containers=tmp_path / CONTAINERS, other="print",
                          snapshot=[tmp_path / "deploy", tmp_path / "at-up"],
                          fail_matching=[failing])
        result, commands, _ = call(
            tmp_path, f"PATH={shlex.quote(str(probe))}:$PATH; main {shlex.join(self.HOW[how])}",
            {"MONITORING_DOCKER_DIR": str(tmp_path / "deploy"), "MONITORING_PROJECT": "mon-new"})
        assert result.returncode != 0, result.stdout + result.stderr
        # The control: the failing query was made.
        assert [c for c in stub_calls(tmp_path) if re.search(failing, c[len("docker "):])]
        assert _acted(tmp_path) == [] and commands == [], stub_calls(tmp_path)
        assert _tree(tmp_path / "deploy") == before
        assert not (tmp_path / "at-up").exists()


# ------- ADR 0019 amendment 5 (C14, E1): no stack beside another deployment's ----

FOREIGN_STACK = ("[ERROR] A PPS/PTP stack already runs in {name} (Compose project {project}): "
                 "stop it first (two ptp4l/phc2sys would share the NIC and the clock).")


def _foreign_ptp(name: str = "lab-ptp", state: str = "running", project: str = "lab",
                 env=("PTP_IFACE=eth0", "MONITORING_ROLE=ptp")) -> dict:
    """Another deployment's PTP container."""
    return container(name, state, project=project, service="ptp", env=env)


def _foreign_monitoring(name: str = "lab", state: str = "running", project: str = "lab",
                        stack: str = "container") -> dict:
    """Another deployment's monitoring container, its stack ``stack``."""
    return container(name, state, project=project, service="monitoring",
                     env=["MONITORING_CONTROL_ADDR=0.0.0.0:9000", f"MONITORING_PTP_STACK={stack}"])


class TestForeignStack:
    """No PPS/PTP stack beside the one another Compose project's container runs (C14, E1).

    For container and ptp-container (--ptp-only included): a running,
    restarting or paused container of another project (label != the project
    deployed) that is a PTP container (environment entry MONITORING_ROLE=ptp)
    or a monitoring service (label service=monitoring) whose stack is
    container (entry MONITORING_PTP_STACK=container) refuses the run before
    any change; STOP_HOST_PTP=1 does not lift it; host and none are not
    concerned; the state is that of the inspect; an inspect failure aborts.
    """

    HOW = {"container": [], "ptp-container": ["--ptp", "ptp-container"],
           "ptp-only": ["--ptp-only"]}
    KINDS = {"ptp-container": _foreign_ptp, "container-stack": _foreign_monitoring}

    def _main(self, tmp_path, *args, env=None, **kwargs):
        return TestPtpContainer()._main(tmp_path, *args, env=env, **kwargs)

    def _refused(self, tmp_path, result, commands, table, error=None):
        assert result.returncode == 1, result.stdout + result.stderr
        if error is not None:
            assert _errors(result.stderr) == [error]
        assert _acted(tmp_path) == [] and commands == [], stub_calls(tmp_path)
        assert not (tmp_path / "deploy").exists()
        assert not (tmp_path / "at-up").exists()
        assert read_table(tmp_path / CONTAINERS) == table

    def _proceeds(self, tmp_path, result, commands, table):
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == []
        assert [c for c in commands if f" {UP} " in f" {c} "], commands
        assert read_table(tmp_path / CONTAINERS) == table

    @pytest.mark.parametrize("stop_host_ptp", [None, "1"], ids=["plain", "stop-host-ptp"])
    @pytest.mark.parametrize("state", ["running", "restarting", "paused"])
    @pytest.mark.parametrize("kind", list(KINDS))
    @pytest.mark.parametrize("how", list(HOW))
    def test_a_foreign_stack_refuses_the_run(self, tmp_path, how, kind, state, stop_host_ptp):
        foreign = self.KINDS[kind](state=state)
        table = [_own("unrelated", project="other"), foreign]
        result, commands, _, _ = self._main(
            tmp_path, *self.HOW[how],
            env={} if stop_host_ptp is None else {"STOP_HOST_PTP": stop_host_ptp},
            containers=table)
        self._refused(tmp_path, result, commands, table,
                      FOREIGN_STACK.format(name=foreign["name"], project="lab"))

    @pytest.mark.parametrize("state", ["exited", "created", "dead"])
    @pytest.mark.parametrize("kind", list(KINDS))
    @pytest.mark.parametrize("how", list(HOW))
    def test_a_stopped_foreign_stack_is_no_stack(self, tmp_path, how, kind, state):
        table = [self.KINDS[kind](state=state)]
        result, commands, _, _ = self._main(tmp_path, *self.HOW[how], containers=table)
        self._proceeds(tmp_path, result, commands, table)

    @pytest.mark.parametrize("kind", list(KINDS))
    @pytest.mark.parametrize("stack", ["host", "none"])
    def test_host_and_none_are_not_concerned(self, tmp_path, kind, stack):
        table = [self.KINDS[kind]()]
        result, commands, _, _ = self._main(
            tmp_path, "--ptp", stack, containers=table,
            **({"active": HOST_UNITS} if stack == "host" else {}))
        self._proceeds(tmp_path, result, commands, table)
        assert not [c for c in stub_calls(tmp_path) if "inspect" in c.split()[:3]]

    ALLOWED = {
        "monitoring-host": lambda: _foreign_monitoring(stack="host"),
        "monitoring-none": lambda: _foreign_monitoring(stack="none"),
        "monitoring-of-a-ptp-container-deployment": lambda: _foreign_monitoring(
            stack="ptp-container"),
        "service-named-ptp-without-the-role": lambda: container(
            "lab-ptp", project="lab", service="ptp", env=["PTP_IFACE=eth0"]),
        "service-named-monitoring-without-a-stack": lambda: container(
            "lab", project="lab", service="monitoring", env=["A=1"]),
        "stack-entry-on-another-service": lambda: container(
            "lab-x", project="lab", service="worker", env=["MONITORING_PTP_STACK=container"]),
        "role-inside-another-entry": lambda: container(
            "lab-ptp", project="lab", service="ptp",
            env=["NOTE=a|MONITORING_ROLE=ptp|z", "X=MONITORING_ROLE=ptp"]),
        "role-of-another-value": lambda: container(
            "lab-ptp", project="lab", service="ptp", env=["MONITORING_ROLE=ptp2",
                                                          "MONITORING_ROLE=PTP"]),
        "stack-of-another-value": lambda: _foreign_monitoring(stack="container "),
        "same-project-ptp": lambda: _foreign_ptp("monitoring-service-ptp", project="monitoring"),
        "same-project-container-stack": lambda: _foreign_monitoring(
            "monitoring-service", project="monitoring"),
        "label-looking-like-a-record": lambda: container(
            "x", project='x\nrunning|/evil|r|"y"', service="worker"),
    }

    @pytest.mark.parametrize("allowed", list(ALLOWED))
    @pytest.mark.parametrize("how", list(HOW))
    def test_no_foreign_stack_proceeds(self, tmp_path, how, allowed):
        table = [self.ALLOWED[allowed]()]
        if how == "ptp-only" or allowed.startswith("same-project"):
            # A same-project rerun: its directory records the project.
            _old_deployment(tmp_path / "deploy", "ptp-container" if how != "container"
                            else "container")
        result, commands, _, _ = self._main(tmp_path, *self.HOW[how], containers=table)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _errors(result.stderr) == []
        assert [c for c in commands if f" {UP} " in f" {c} "], commands

    REFUSED_SHAPES = {
        "only-entry": lambda: container("lab-ptp", project="lab", env=["MONITORING_ROLE=ptp"]),
        "after-a-multiline-entry": lambda: container(
            "lab-ptp", project="lab", service="ptp",
            env=["NOTE=line one\nMONITORING_ROLE=none|", "MONITORING_ROLE=ptp"]),
        "project-with-a-bar": lambda: _foreign_ptp(project="a|b"),
        "project-like-the-deployed-one": lambda: _foreign_ptp(project="monitoring-x"),
        "project-prefix-of-the-deployed-one": lambda: _foreign_ptp(project="monitorin"),
        "container-stack-with-the-role-unset": lambda: container(
            "lab", project="lab", service="monitoring",
            env=["MONITORING_PTP_STACK=container", "MONITORING_ROLE="]),
        # The role on a container of the service monitoring (another stack in
        # its environment): a PTP container all the same.
        "role-on-the-monitoring-service": lambda: container(
            "lab", project="lab", service="monitoring",
            env=["MONITORING_PTP_STACK=host", "MONITORING_ROLE=ptp"]),
    }

    @pytest.mark.parametrize("shape", list(REFUSED_SHAPES))
    @pytest.mark.parametrize("how", ["container", "ptp-container"])
    def test_a_foreign_stack_in_any_shape_is_found(self, tmp_path, how, shape):
        foreign = self.REFUSED_SHAPES[shape]()
        table = [_own("unrelated", project="other"), foreign]
        result, commands, _, _ = self._main(tmp_path, *self.HOW[how], containers=table)
        project = foreign["labels"]["com.docker.compose.project"]
        self._refused(tmp_path, result, commands, table,
                      FOREIGN_STACK.format(name=foreign["name"], project=project))

    def test_a_foreign_stack_without_a_project_label_is_found(self, tmp_path):
        # A container no Compose made (docker run) runs the stack: refused (the
        # project's spelling in the message is not pinned here).
        foreign = container("bare-ptp", env=["MONITORING_ROLE=ptp"])
        result, commands, _, _ = self._main(tmp_path, "--ptp", "ptp-container",
                                            containers=[foreign])
        self._refused(tmp_path, result, commands, [foreign])
        errors = _errors(result.stderr)
        assert len(errors) == 1 and errors[0].startswith(
            "[ERROR] A PPS/PTP stack already runs in bare-ptp (Compose project "), errors

    def test_a_stack_that_exited_before_the_inspect_is_not_counted(self, tmp_path):
        # Listed by ps as running, exited by the time of the inspect: the
        # inspect's own state decides.
        running = _foreign_ptp()
        exited = _foreign_ptp(state="exited")
        probe = tmp_path / "race-bin"
        probe.mkdir()
        write_docker_stub(probe, probe, calls=tmp_path / CALLS_LOG,
                          containers=tmp_path / CONTAINERS, other="print",
                          snapshot=[tmp_path / "deploy", tmp_path / "at-up"],
                          replace_at=[[r"inspect", 1, [table_line(exited)]]])
        result, commands, _ = call(
            tmp_path, f"PATH={shlex.quote(str(probe))}:$PATH; main --ptp ptp-container",
            {"MONITORING_DOCKER_DIR": str(tmp_path / "deploy")}, containers=[running])
        assert result.returncode == 0, result.stdout + result.stderr
        # The control: the inspect ran (after the ps that listed it running).
        assert [c for c in stub_calls(tmp_path) if "inspect" in c.split()[:3]]
        assert [c for c in commands if f" {UP} " in f" {c} "], commands

    @pytest.mark.parametrize("failing", [r"inspect", r"^ps .*status=paused"],
                             ids=["inspect", "ps"])
    @pytest.mark.parametrize("how", list(HOW))
    def test_a_failing_query_ends_the_run_before_any_change(self, tmp_path, how, failing):
        table = [_foreign_monitoring(stack="host")]
        probe = tmp_path / "failing-bin"
        probe.mkdir()
        write_docker_stub(probe, probe, calls=tmp_path / CALLS_LOG,
                          containers=tmp_path / CONTAINERS, other="print",
                          snapshot=[tmp_path / "deploy", tmp_path / "at-up"],
                          fail_matching=[failing])
        result, commands, _ = call(
            tmp_path, f"PATH={shlex.quote(str(probe))}:$PATH; main {shlex.join(self.HOW[how])}",
            {"MONITORING_DOCKER_DIR": str(tmp_path / "deploy")}, containers=table)
        assert result.returncode != 0, result.stdout + result.stderr
        assert [c for c in stub_calls(tmp_path) if re.search(failing, c[len("docker "):])]
        assert _acted(tmp_path) == [] and commands == [], stub_calls(tmp_path)
        assert not (tmp_path / "deploy").exists()
        assert not (tmp_path / "at-up").exists()

    def test_several_running_containers_are_all_classified(self, tmp_path):
        # The stack runs in the last of several: found, whatever comes first.
        table = [_own("a", project="other"), _foreign_monitoring("b", stack="host"),
                 container("c"), _foreign_ptp("d", project="lab2")]
        result, commands, _, _ = self._main(tmp_path, containers=table)
        self._refused(tmp_path, result, commands, table,
                      FOREIGN_STACK.format(name="d", project="lab2"))

    def test_only_the_up_containers_are_inspected_by_full_id(self, tmp_path):
        # The ps selection is running, restarting and paused; the inspect is
        # docker container inspect (never an image or a volume of that name)
        # given their full IDs (--no-trunc), the stopped ones left out.
        up = [_foreign_monitoring("a", stack="host"),
              container("b", "restarting"), container("c", "paused")]
        down = [_foreign_ptp("d", state="exited"), container("e", "created"),
                container("f", "dead")]
        table = [down[0], up[0], down[1], up[1], down[2], up[2]]
        result, commands, _, _ = self._main(tmp_path, containers=table)
        self._proceeds(tmp_path, result, commands, table)
        inspects = [c for c in stub_calls(tmp_path) if "inspect" in c.split()[:3]]
        assert len(inspects) == 1, stub_calls(tmp_path)
        assert inspects[0].startswith("docker container inspect "), inspects
        given = [t for t in inspects[0].split() if re.fullmatch(r"[0-9a-f]{12,64}", t)]
        assert sorted(given) == sorted(c["id"] for c in up), inspects
        assert all(len(c["id"]) == 64 for c in up)

"""Non-invasive checks for install.sh.

These never run the installer (no clone, no apt, no systemd, no root): they read
the file and parse it with ``bash -n`` and ``shellcheck`` (required in CI, else
skipped when absent: ``shellcheck_support``), or source it and call its
functions with every command that would change the system stubbed.
"""

import os
import re
import shlex
import shutil
import signal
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
from drivers.registry import DRIVERS
from service_support import service_stop_worst_case_s
from shellcheck_support import shellcheck_at_error_level
from signal_support import terminal_signals

INSTALL_SH = Path(__file__).resolve().parent.parent / "install.sh"
DOCKERFILE = INSTALL_SH.parent / "docker" / "Dockerfile"
REPO_URL = "https://github.com/icube-inetlab/monitoring.git"


def test_install_sh_exists():
    assert INSTALL_SH.is_file(), "install.sh is missing"


def test_install_sh_is_executable():
    # The README documents running it as `./install.sh`, which needs the
    # executable bit to be set (and tracked by Git).
    assert os.access(INSTALL_SH, os.X_OK), "install.sh is not executable"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_install_sh_syntax_is_valid():
    # `bash -n` parses the script without executing any of it.
    result = subprocess.run(
        ["bash", "-n", str(INSTALL_SH)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


class TestInstallScriptContract:
    """Static invariants of the script's content (no execution)."""

    @pytest.fixture(scope="class")
    def text(self):
        return INSTALL_SH.read_text()

    def test_shebang(self, text):
        assert text.startswith("#!"), "missing shebang"

    def test_safety_flags(self, text):
        assert "set -euo pipefail" in text


def test_install_sh_shellcheck_clean_at_error_level():
    # Without shellcheck: fails in CI (ADR 0019, amendment 1, item 4), skips elsewhere.
    result = shellcheck_at_error_level(INSTALL_SH)
    assert result.returncode == 0, result.stdout + result.stderr


def _script(statements, model="", real=()):
    """The bash script of :func:`call`: install.sh sourced, its stubs, then ``statements``."""
    stubs = "\n".join(f'{name}() {{ echo "+ {name} $*"; }}' for name in (
        "git", "ensure_swig", "install_cli", "install_testptp", "install_service",
        "install_ptp_client_services", "runuser") if name not in real)
    return "\n".join([
        f"source {shlex.quote(str(INSTALL_SH))}",
        stubs,
        # Each argument shell-quoted: real uv refuses an empty argument or a
        # merged '--group dev', which "$*" would print as the right command.
        """uv() { local arg; printf '+ uv'; for arg in "$@"; do printf ' %q' "$arg"; done; echo; }""",
        *[f"{name}() {{ :; }}" for name in ("require_root", "ensure_git", "ensure_uv")
          if name not in real],
        *([] if model is None else [f"board_model() {{ printf %s {shlex.quote(model)}; }}"]),
        statements,
    ])


def _commands(stdout):
    """The stubbed commands, in order, from the ``+ <command>`` lines of ``stdout``."""
    return [line[2:].strip() for line in stdout.splitlines() if line.startswith("+ ")]


def _logical_lines(path):
    """``path``'s lines, those continued with a backslash joined."""
    joined, current = [], ""
    for line in path.read_text().splitlines():
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        joined.append(current + line)
        current = ""
    return joined


def call(statements, env=None, model="", stdin=subprocess.DEVNULL, real=(), cwd=None, prefix=()):
    """Source install.sh, stub what would change the system, then run ``statements``.

    Each stub prints the command it stands for as ``+ <command>``, ``uv`` with
    each argument shell-quoted (an empty one shows as ``''``); ``board_model``
    reports ``model`` (None: install.sh's own, not stubbed). ``require_root``,
    ``ensure_git`` and ``ensure_uv`` do nothing. ``real`` names functions left
    as install.sh's own.
    Only PATH and ``env`` reach the script, so the caller's own DRIVERS,
    FORCE_EXTRA, ... do not. Its standard
    input is ``stdin``, ``/dev/null`` by default, and it starts in ``cwd`` (the
    test's by default). Bounded: a prompt left unanswered fails the test
    instead of hanging the suite. bash runs under the command ``prefix`` (none
    by default; ``device_tree_support``'s bwrap). Returns the completed process
    and the stubbed commands in order.
    """
    # Without a terminal the prompts (choose_ptp_stack) take their defaults,
    # even when pytest runs in one.
    result = subprocess.run([*prefix, "bash", "-c", _script(statements, model, real)],
                            env={"PATH": os.environ["PATH"], **(env or {})},
                            stdin=stdin, capture_output=True, text=True, check=False,
                            timeout=60, cwd=cwd)
    return result, _commands(result.stdout)


CM4 = "Raspberry Pi Compute Module 4 Rev 1.1"
CM5 = "Raspberry Pi Compute Module 5 Rev 1.0"
PI4B = "Raspberry Pi 4 Model B Rev 1.5"

# The .git of a linked worktree: a file naming the main checkout's directory for it.
GITFILE = "gitdir: /srv/monitoring/.git/worktrees/bench\n"


def _git_entry(directory: Path, linked: bool) -> Path:
    """The .git making ``directory`` a git checkout: a directory, or a linked worktree's file."""
    entry = directory / ".git"
    if linked:
        entry.write_text(GITFILE)
    else:
        entry.mkdir()
    return entry


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestDrivers:
    """DRIVERS selects the submodules checked out and the uv extras installed (ADR 0013 S6).

    The default, ppk2, installs what install.sh installed before drivers were
    optional: the ppk2 submodule, and pyserial, now in the ppk2 extra. picoscope
    brings the picoscope_mso submodule and the picoscope extra.
    """

    def test_its_driver_map_is_the_registry(self):
        # DRIVER_SUBMODULE restates drivers/registry.py in bash: each registered
        # driver, its package's submodule, and an extra named after it, since
        # install.sh passes --extra <driver>.
        result, _ = call('for d in "${!DRIVER_SUBMODULE[@]}"; do echo "$d=${DRIVER_SUBMODULE[$d]}"; done')
        assert result.returncode == 0, result.stderr
        assert dict(line.split("=") for line in result.stdout.split()) == {
            name: entry.package for name, entry in DRIVERS.items()}
        assert all(entry.extra == name for name, entry in DRIVERS.items())

    @pytest.mark.parametrize("env", [{}, {"DRIVERS": "ppk2"}], ids=["default", "explicit"])
    def test_a_clone_checks_out_the_driver_submodules_only(self, tmp_path, env):
        target = tmp_path / "monitoring"
        result, commands = call(f"INSTALL_DIR={target}; resolve_drivers; clone_repo", env)
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"git clone {REPO_URL} {target}",
            f"git -C {target} submodule update --init --recursive -- ppk2",
        ]

    @pytest.mark.parametrize(("drivers", "submodules"), [
        ("picoscope", "picoscope_mso"), ("ppk2,picoscope", "ppk2 picoscope_mso"),
        ("picoscope,ppk2", "picoscope_mso ppk2"),
        # ADR 0021, 7: the MV2's driver is the submodule adecwatts.
        ("adecwatts", "adecwatts"), ("ppk2,picoscope,adecwatts", "ppk2 picoscope_mso adecwatts"),
        ("mcp39f", "mcp39f"), ("adecwatts,mcp39f", "adecwatts mcp39f"),
    ])
    def test_a_clone_checks_out_each_selected_driver_submodule(self, tmp_path, drivers, submodules):
        target = tmp_path / "monitoring"
        result, commands = call(f"INSTALL_DIR={target}; resolve_drivers; clone_repo",
                                {"DRIVERS": drivers})
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"git clone {REPO_URL} {target}",
            f"git -C {target} submodule update --init --recursive -- {submodules}",
        ]

    @pytest.mark.parametrize("linked", [False, True], ids=["checkout", "linked-worktree"])
    def test_an_existing_checkout_updates_the_driver_submodules_only(self, tmp_path, linked):
        _git_entry(tmp_path, linked)
        result, commands = call(f"INSTALL_DIR={tmp_path}; resolve_drivers; clone_repo")
        assert result.returncode == 0, result.stderr
        assert commands == [f"git -C {tmp_path} submodule update --init --recursive -- ppk2"]

    def test_skip_clone_touches_no_submodule(self, tmp_path):
        result, commands = call(f"INSTALL_DIR={tmp_path}; resolve_drivers; clone_repo",
                                {"SKIP_CLONE": "1"})
        assert result.returncode == 0, result.stderr
        assert commands == []

    @pytest.mark.parametrize("env", [
        {}, {"REPO_URL": "https://example.org/m.git"}, {"REPO_URL": ""}],
        ids=["no-repo-url", "repo-url", "empty-repo-url"])
    def test_main_with_skip_clone_never_clones(self, tmp_path, env):
        # SKIP_CLONE=1 bypasses the clone whatever the origin (tests/install/Dockerfile).
        result, commands = call(f"INSTALL_DIR={tmp_path}; main",
                                {"INSTALL_SERVICES": "0", "SKIP_CLONE": "1", **env})
        assert result.returncode == 0, result.stderr
        assert commands == ["uv sync --extra ppk2 --no-dev", "install_cli"]

    @pytest.mark.parametrize(("model", "env", "expected"), [
        ("Raspberry Pi Compute Module 4 Rev 1.1", {},
         ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --no-dev"]),
        ("Raspberry Pi Compute Module 5 Rev 1.0", {},
         ["ensure_swig", "uv sync --extra cm5 --extra ppk2 --no-dev"]),
        ("Raspberry Pi 4 Model B Rev 1.5", {}, ["uv sync --extra ppk2 --no-dev"]),
        ("", {}, ["uv sync --extra ppk2 --no-dev"]),
        ("", {"FORCE_EXTRA": "cm4"}, ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --no-dev"]),
        ("Raspberry Pi Compute Module 4 Rev 1.1", {"INSTALL_DEV": "1"},
         ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --group dev"]),
        ("", {"FORCE_EXTRA": "cm4", "INSTALL_DEV": "1", "DRIVERS": "ppk2"},
         ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --group dev"]),
        ("Raspberry Pi Compute Module 4 Rev 1.1", {"DRIVERS": "picoscope"},
         ["ensure_swig", "uv sync --extra cm4 --extra picoscope --no-dev"]),
        ("Raspberry Pi Compute Module 4 Rev 1.1", {"DRIVERS": "ppk2,picoscope"},
         ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --extra picoscope --no-dev"]),
        # A non-empty FORCE_EXTRA wins over whatever the model says.
        (PI4B, {"FORCE_EXTRA": "cm5"}, ["ensure_swig", "uv sync --extra cm5 --extra ppk2 --no-dev"]),
        (CM5, {"FORCE_EXTRA": "cm4"}, ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --no-dev"]),
        (CM4, {"FORCE_EXTRA": "cm5", "DRIVERS": "ppk2,picoscope"},
         ["ensure_swig", "uv sync --extra cm5 --extra ppk2 --extra picoscope --no-dev"]),
        # Set but empty (an image built with GPIO_EXTRA=, ADR 0019 amendment 3):
        # no GPIO extra and no lgpio build tools, even on a CM4 or CM5 model;
        # the driver extras and the dev group as usual.
        (CM4, {"FORCE_EXTRA": ""}, ["uv sync --extra ppk2 --no-dev"]),
        (CM5, {"FORCE_EXTRA": ""}, ["uv sync --extra ppk2 --no-dev"]),
        (PI4B, {"FORCE_EXTRA": ""}, ["uv sync --extra ppk2 --no-dev"]),
        ("", {"FORCE_EXTRA": ""}, ["uv sync --extra ppk2 --no-dev"]),
        (CM4, {"FORCE_EXTRA": "", "DRIVERS": "ppk2,picoscope"},
         ["uv sync --extra ppk2 --extra picoscope --no-dev"]),
        (CM5, {"FORCE_EXTRA": "", "DRIVERS": "picoscope"}, ["uv sync --extra picoscope --no-dev"]),
        (CM4, {"FORCE_EXTRA": "", "INSTALL_DEV": "1"}, ["uv sync --extra ppk2 --group dev"]),
        (CM5, {"FORCE_EXTRA": "", "INSTALL_DEV": "1", "DRIVERS": "ppk2,picoscope"},
         ["uv sync --extra ppk2 --extra picoscope --group dev"]),
        # The MV2's extra (ADR 0021, 7).
        (CM4, {"DRIVERS": "adecwatts"}, ["ensure_swig", "uv sync --extra cm4 --extra adecwatts --no-dev"]),
        ("", {"DRIVERS": "ppk2,picoscope,adecwatts"},
         ["uv sync --extra ppk2 --extra picoscope --extra adecwatts --no-dev"]),
    ], ids=["cm4", "cm5", "rpi4", "no-model", "forced-cm4", "cm4-dev", "docker-image-test",
            "cm4-picoscope", "cm4-both", "rpi4-forced-cm5", "cm5-forced-cm4", "cm4-forced-cm5-both",
            "cm4-given-empty", "cm5-given-empty", "rpi4-given-empty", "no-model-given-empty",
            "cm4-given-empty-both", "cm5-given-empty-picoscope", "cm4-given-empty-dev",
            "cm5-given-empty-both-dev", "cm4-adecwatts", "no-model-all-three"])
    def test_the_sync_installs_the_driver_extras(self, tmp_path, model, env, expected):
        result, commands = call(f"INSTALL_DIR={tmp_path}; resolve_drivers; setup_python_env",
                                env, model)
        assert result.returncode == 0, result.stderr
        assert commands == expected

    def test_the_default_install(self, tmp_path):
        result, commands = call(f"INSTALL_DIR={tmp_path}; main", {"INSTALL_SERVICES": "0"})
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"git clone {REPO_URL} {tmp_path}",
            f"git -C {tmp_path} submodule update --init --recursive -- ppk2",
            "uv sync --extra ppk2 --no-dev",
            "install_cli",
        ]

    @pytest.mark.parametrize(("drivers", "unknown"), [
        ("ppk3", "ppk3"), ("PPK2", "PPK2"), ("ppk2, ppk2", " ppk2"),
        ("picoscope_mso", "picoscope_mso"), ("ppk2,PicoScope", "PicoScope"),
        (",", ""), ("ppk2,,ppk2", ""),
    ])
    def test_an_unknown_driver_is_refused_before_any_change(self, tmp_path, drivers, unknown):
        result, commands = call(f"INSTALL_DIR={tmp_path}; main", {"DRIVERS": drivers})
        assert (result.returncode, commands) == (1, [])
        refusal = f"[ERROR] Unknown driver '{unknown}' in DRIVERS={drivers} (known: "
        assert result.stderr.startswith(refusal) and result.stderr.endswith(").\n")
        # bash lists an associative array's keys in no set order.
        known = result.stderr[len(refusal):-len(").\n")]
        assert sorted(known.split()) == ["adecwatts", "mcp39f", "picoscope", "ppk2"]


def _mcp39f_warnings(run) -> list[str]:
    """The warnings (``[WARN]``, ``[WARNING]``) of a run, stdout and stderr, that name the
    MCP39F (the driver or the MCP39F511N), in any case."""
    return [line for line in (run.result.stdout + run.result.stderr).splitlines()
            if line.startswith("[WARN") and "mcp39f" in line.lower()]


class TestMcp39fDeployment:
    """The MCP39F511N's CLI install, and its TCP unit without a warning (ADR 0023).

    P5 installed the CLI and warned, for --tcp-service, that the unit's
    environment file did not carry MONITORING_MCP39F_CONFIG. install.sh now
    manages that line (TestMcp39fConfig): the warning is gone, with and
    without the unit, whatever the drivers beside the MCP39F.
    """

    @pytest.fixture(autouse=True)
    def copied_installer(self, tmp_path, monkeypatch):
        copied = tmp_path / "install.sh"
        shutil.copyfile(INSTALL_SH, copied)
        monkeypatch.setitem(globals(), "INSTALL_SH", copied)

    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f", "mcp39f,adecwatts"])
    @pytest.mark.parametrize("enabled", [False, True])
    def test_no_service_warning_with_or_without_the_tcp_service(self, tmp_path, drivers, enabled):
        run = TestAdecwattsConfig()._main(
            tmp_path, ["--tcp-service"] if enabled else [], {"DRIVERS": drivers},
        )
        assert run.result.returncode == 0, run.result.stderr
        said = run.result.stdout + run.result.stderr
        assert "does not supply MONITORING_MCP39F_CONFIG" not in said
        assert _mcp39f_warnings(run) == [], said
        assert not [line for line in said.splitlines() if line.startswith("[ERROR]")], said
        if enabled:
            # No variable and no earlier file: the unit without an MCP39F line.
            assert "MONITORING_MCP39F_CONFIG=" not in run.env_file.read_text()
            assert ["systemctl", "restart", "monitoring-service.service"] in run.calls
        else:
            assert not run.env_file.exists()
            assert not [call for call in run.calls if call[0] == "systemctl"], run.calls
        expected_extras = [part for driver in drivers.split(",") for part in ("--extra", driver)]
        assert ["uv", "sync", *expected_extras, "--no-dev"] in run.calls

    def test_other_drivers_keep_their_service_output(self, tmp_path):
        run = TestAdecwattsConfig()._main(tmp_path, ["--tcp-service"], {"DRIVERS": "ppk2"})
        assert run.result.returncode == 0, run.result.stderr
        assert "MONITORING_MCP39F_CONFIG" not in run.result.stdout + run.result.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestRepoUrl:
    """install.sh clones its own URL: REPO_URL is not among the overrides it honors.

    Unlike install-docker.sh's, whose REPO_URL the environment may set. Another
    tree goes in with --archive (TestArchive).
    """

    def test_the_url_is_the_github_https_one(self):
        # The forge moved to GitHub (public repository: HTTPS, no credentials).
        assert REPO_URL == "https://github.com/icube-inetlab/monitoring.git"
        # The script's own value, not only this module's constant.
        result, _ = call('printf "%s\\n" "${REPO_URL}"')
        assert result.returncode == 0, result.stderr
        assert result.stdout == "https://github.com/icube-inetlab/monitoring.git\n"

    @pytest.mark.parametrize("given", [
        "https://example.org/m.git",
        "https://forge.example.org/icube-inetlab/monitoring.git",
        "https://github.com/icube-inetlab/monitoring.git",
        "",
    ], ids=["other-host", "other-forge", "github", "set-but-empty"])
    def test_an_archive_is_installed_without_a_clone_whatever_the_url(self, tmp_path, given):
        # --archive replaces the clone (ADR 0016); REPO_URL changes nothing.
        source = tmp_path / "source"
        _tree(source / "monitoring")
        archive = _pack(source, tmp_path / "m.tar.gz")
        target = tmp_path / "opt"
        result, commands = call(f"INSTALL_DIR={target}; main --archive {archive}",
                                {"INSTALL_SERVICES": "0", "REPO_URL": given})
        assert result.returncode == 0, result.stderr
        assert commands == ["uv sync --extra ppk2 --no-dev", "install_cli"]
        assert (target / "monitor.py").read_text() == "# monitor\n"
        assert (target / "ppk2" / "ppk2.py").read_text() == "# driver\n"
        assert not (target / ".git").exists()

    def test_the_driver_submodules_urls_stay_relative(self):
        # A clone's submodules come from beside the repository cloned (the
        # forge's, a mirror's): never an absolute URL of a given forge.
        # Parsed without git: CI's pytest image has none.
        urls, section = [], None
        for line in (INSTALL_SH.parent / ".gitmodules").read_text().splitlines():
            line = line.strip()
            if found := re.fullmatch(r'\[submodule "([^"]+)"\]', line):
                section = found[1]
            elif found := re.fullmatch(r"url\s*=\s*(\S.*)", line):
                urls.append(f"submodule.{section}.url {found[1]}")
        assert sorted(urls) == [
            "submodule.adecwatts.url ../adecwatts-api-python.git",
            "submodule.mcp39f.url ../mcp39f-api-python.git",
            "submodule.picoscope_mso.url ../picoscope-api-python.git",
            "submodule.ppk2.url ../ppk2-api-python.git",
        ]

    @pytest.mark.parametrize("given", [
        "{tmp}/mirror/monitoring.git",
        "file://{tmp}/mirror/monitoring.git",
        # Another forge's URL, the same project path: not honored.
        "https://forge.example.org/icube-inetlab/monitoring.git",
        "",
    ], ids=["path", "file-url", "other-forge", "set-but-empty"])
    def test_the_environment_does_not_redirect_the_clone(self, tmp_path, given):
        mirror = given.format(tmp=tmp_path)
        result, commands = call(f"INSTALL_DIR={tmp_path}; main",
                                {"INSTALL_SERVICES": "0", "REPO_URL": mirror})
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"git clone {REPO_URL} {tmp_path}",
            f"git -C {tmp_path} submodule update --init --recursive -- ppk2",
            "uv sync --extra ppk2 --no-dev",
            "install_cli",
        ]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestEmptyForceExtra:
    """A FORCE_EXTRA set but empty installs no GPIO extra, the board model unread (ADR 0019).

    docker/Dockerfile runs install.sh with ``FORCE_EXTRA="${GPIO_EXTRA}"``, so
    an image built with ``GPIO_EXTRA=`` (decision 6) gets FORCE_EXTRA set and
    empty. That used to fall through to the model detection: a build that could
    see a CM4's /proc/device-tree/model got the cm4 extra (gpiozero) anyway.
    Now the model is not read (amendment 3). Unset, the model decides, as before.
    """

    @staticmethod
    def _call(tmp_path, statements, model, env):
        """:func:`call`, ``board_model`` reporting ``model`` and recording each read.

        Returns the completed process, the stubbed commands, and whether the
        board model was read.
        """
        reads = tmp_path / "model-reads"
        result, commands = call(
            f"INSTALL_DIR={tmp_path}; "
            f"board_model() {{ echo read >> {shlex.quote(str(reads))}; "
            f"printf %s {shlex.quote(model)}; }}; {statements}", env)
        return result, commands, reads.exists()

    @pytest.mark.parametrize("model", [CM4, CM5, PI4B, ""], ids=["cm4", "cm5", "rpi4", "no-model"])
    def test_the_model_is_not_read_and_no_gpio_extra_is_installed(self, tmp_path, model):
        result, commands, read = self._call(tmp_path, "resolve_drivers; setup_python_env", model,
                                            {"FORCE_EXTRA": ""})
        assert result.returncode == 0, result.stderr
        # No ensure_swig either: the lgpio build tools only serve the GPIO extras.
        assert (commands, read) == (["uv sync --extra ppk2 --no-dev"], False)
        assert "[INFO] No GPIO extra (runs fall back to --no-pps-ptp)." in result.stdout.splitlines()

    @pytest.mark.parametrize(("model", "expected"), [
        (CM4, ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --no-dev"]),
        (CM5, ["ensure_swig", "uv sync --extra cm5 --extra ppk2 --no-dev"]),
        (PI4B, ["uv sync --extra ppk2 --no-dev"]),
        ("", ["uv sync --extra ppk2 --no-dev"]),
    ], ids=["cm4", "cm5", "rpi4", "no-model"])
    def test_unset_the_model_decides(self, tmp_path, model, expected):
        # Also the control of the probe above: unset, the model is read.
        result, commands, read = self._call(tmp_path, "resolve_drivers; setup_python_env", model,
                                            {})
        assert result.returncode == 0, result.stderr
        assert (commands, read) == (expected, True)

    @pytest.mark.parametrize("value", ["cm3", "pi4"])
    def test_another_value_is_never_replaced_by_the_model_or_none(self, tmp_path, value):
        # The ADR names cm4, cm5 and empty only. Whatever install.sh does with
        # another value (uv refuses an extra it does not know), it must not
        # install the model's extra or none in its place: an image built with a
        # mistyped GPIO_EXTRA would lose PPS/PTP without a word.
        result, commands, _ = self._call(tmp_path, "resolve_drivers; setup_python_env", CM4,
                                         {"FORCE_EXTRA": value})
        syncs = [command for command in commands if command.startswith("uv ")]
        assert syncs in ([f"uv sync --extra {value} --extra ppk2 --no-dev"], []), commands
        if not syncs:
            assert result.returncode != 0

    def _docker_build(self, tmp_path, model, build_args):
        """docker/Dockerfile's install.sh step run as a build would, ``build_args`` given.

        Its RUN command runs under ``sh -c`` with the ARGs of its stage in the
        environment: those of ``build_args``, else their defaults (an ARG
        without a default and not given is unset). ``/opt/monitoring/install.sh``
        is a stand-in that sources the real one with the stubs of :func:`call`,
        ``board_model`` reporting ``model`` and recording each read. Returns as
        :meth:`_call` does.
        """
        lines = _logical_lines(DOCKERFILE)
        run = [i for i, line in enumerate(lines)
               if line.startswith("RUN ") and "/opt/monitoring/install.sh" in line]
        assert len(run) == 1
        stage = max(i for i, line in enumerate(lines[:run[0]]) if line.startswith("FROM "))
        args = {}
        for line in lines[stage:run[0]]:
            if line.startswith("ARG ") and "=" in line:
                name, _, default = line[len("ARG "):].partition("=")
                args[name.strip()] = default.strip()
            elif line.startswith("ARG "):
                args[line[len("ARG "):].strip()] = None
        given = {name: build_args.get(name, default) for name, default in args.items()}
        assert set(build_args) <= set(args), "a build argument the stage does not declare"
        reads = tmp_path / "model-reads"
        installer = tmp_path / "install.sh"
        installer.write_text("#!/usr/bin/env bash\n" + _script(
            f"INSTALL_DIR={tmp_path}; "
            f"board_model() {{ echo read >> {shlex.quote(str(reads))}; "
            f"printf %s {shlex.quote(model)}; }}; main \"$@\"") + "\n")
        installer.chmod(0o755)
        command = lines[run[0]][len("RUN "):]
        assert command.count("/opt/monitoring/install.sh") == 1
        result = subprocess.run(
            ["sh", "-c", command.replace("/opt/monitoring/install.sh", shlex.quote(str(installer)))],
            env={"PATH": os.environ["PATH"],
                 **{name: value for name, value in given.items() if value is not None}},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=60)
        return result, _commands(result.stdout), reads.exists()

    # docker/Dockerfile's install.sh step (GPIO_EXTRA as FORCE_EXTRA), on a
    # build that could see the model.
    @pytest.mark.parametrize(("build_args", "model", "sync"), [
        ({"GPIO_EXTRA": ""}, CM4, ["uv sync --extra ppk2 --no-dev"]),
        ({"GPIO_EXTRA": ""}, CM5, ["uv sync --extra ppk2 --no-dev"]),
        ({"GPIO_EXTRA": "", "INSTALL_DEV": "1", "DRIVERS": "ppk2,picoscope"}, CM4,
         ["uv sync --extra ppk2 --extra picoscope --group dev"]),
        ({}, "", ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --no-dev"]),
        ({}, CM5, ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --no-dev"]),
        ({"GPIO_EXTRA": "cm5"}, PI4B, ["ensure_swig", "uv sync --extra cm5 --extra ppk2 --no-dev"]),
    ], ids=["empty-on-cm4", "empty-on-cm5", "empty-on-cm4-dev-both", "default-cm4",
            "default-cm4-on-cm5", "cm5-on-rpi4"])
    def test_the_docker_build_installs_the_gpio_extra_given(self, tmp_path, build_args, model,
                                                            sync):
        result, commands, read = self._docker_build(tmp_path, model, build_args)
        assert result.returncode == 0, result.stderr
        assert commands == [*sync, "install_cli", "install_testptp"]
        if build_args.get("GPIO_EXTRA") == "":
            assert not read
            assert "no gpio extra" in result.stdout.lower()


# install.sh's refusal of a FORCE_EXTRA it does not know (ADR 0019 amendment 4),
# {} the value as given.
FORCE_EXTRA_REFUSAL = ("[ERROR] Unknown GPIO extra '{}' in FORCE_EXTRA "
                       "(known: cm4 cm5, or empty for none).")


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_the_root_check():
    # The guard itself, which every other test replaces: this process's own user.
    result, _ = call("require_root; echo reached", real=("require_root",))
    expected = ((0, "reached\n", "") if os.geteuid() == 0 else
                (1, "", "[ERROR] This script must be run as root (sudo).\n"))
    assert (result.returncode, result.stdout, result.stderr) == expected


class TestSystemPackages:
    """What the install takes from apt: nothing when the command is there already."""

    # {command: (the function that needs it, its packages)}
    NEEDS = {"git": ("ensure_git", "git"), "unzip": ("ensure_unzip", "unzip"),
             "swig": ("ensure_swig", "swig python3-dev build-essential liblgpio-dev")}

    @staticmethod
    def _call(statements: str, missing: str = "", update: int = 0, **kwargs):
        """:func:`call`, the commands ``missing`` absent and any other there, apt-get
        printing its calls, ``apt-get update`` exiting ``update``."""
        return call("\n".join([
            f'command() {{ case " {missing} " in *" $2 "*) return 1 ;; esac; }}',
            f'apt-get() {{ echo "+ apt-get $*"; [ "$1" != update ] || return {update}; }}',
            statements]), **kwargs)

    @pytest.mark.parametrize("command", list(NEEDS))
    def test_only_a_missing_command_is_installed(self, command):
        function, packages = self.NEEDS[command]
        real = (function,)
        result, _ = self._call(f"{function}; echo done", real=real)
        assert (result.returncode, result.stdout) == (0, "done\n"), result.stderr
        result, commands = self._call(f"{function}; echo done", command, real=real)
        assert result.returncode == 0 and result.stdout.endswith("done\n"), result.stderr
        assert commands == ["apt-get update", f"apt-get install -y {packages}"]
        # Its list not refreshed (no network): apt's failure ends the install.
        result, commands = self._call(f"{function}; echo done", command, update=100, real=real)
        assert (result.returncode, commands) == (100, ["apt-get update"])
        assert "done" not in result.stdout
        result, _ = self._call(f"{function}; echo done", f"{command} apt-get", real=real)
        assert (result.returncode, result.stdout) == (1, "")
        assert result.stderr == f"[ERROR] Unable to install {packages}: apt-get is not available.\n"

    @pytest.mark.parametrize("missing", ["", "ptp4l", "phc2sys"], ids=["both-there", "no-ptp4l",
                                                                       "no-phc2sys"])
    def test_the_host_stack_s_units(self, tmp_path, missing):
        # Each unit file to its own place, then systemd told, as main orders them.
        services = tmp_path / "services"
        services.mkdir()
        for unit in HOST_UNITS:
            (services / unit).write_text(f"[Unit]\nDescription={unit}\n")
        result, commands = self._call(
            'cp() { echo "+ cp $*"; }; systemctl() { echo "+ systemctl $*"; }\n'
            # Their sources as install.sh names them, tmp_path for /opt/monitoring.
            "for name in SERVICE_SRC PTP_CLIENT_SERVICE1_SRC PTP_CLIENT_SERVICE2_SRC; do "
            f'printf -v "$name" %s "${{!name/#$INSTALL_DIR/{tmp_path}}}"; done\n'
            "install_ptp_client_services; install_service", missing,
            real=("install_ptp_client_services", "install_service"))
        assert result.returncode == 0, result.stderr
        apt = ["apt-get update", "apt-get install -y linuxptp"] if missing else []
        assert commands == [
            *apt,
            *[f"cp {services}/{unit} /etc/systemd/system/{unit}" for unit in HOST_UNITS[1:]],
            "systemctl daemon-reload",
            "systemctl enable ptp4l-client.service phc2sys-client.service",
            "systemctl restart ptp4l-client.service phc2sys-client.service",
            f"cp {services}/pps-enable.service /etc/systemd/system/pps-enable.service",
            "systemctl daemon-reload", "systemctl enable pps-enable.service",
            "systemctl restart pps-enable.service"]


class TestForceExtraValues:
    """FORCE_EXTRA set and not empty is cm4 or cm5, else refused before any change (amendment 4).

    Any other value (a typo, another case, blanks, a list, ``none``) used to
    reach ``uv sync --extra <value>`` after the clone, or to fail there. It is
    now refused with the other setting refusals, before the root check
    (``require_root`` exiting 17 still gives exit 1) and before any apt, uv,
    clone, swig or unit call, stderr its one line. Unset (the model decides),
    set but empty (no extra, the model unread), cm4 and cm5 are unchanged.
    """

    REFUSED = ["cm3", "CM4", "Cm5", " cm4", "cm4 ", "\tcm5", "cm4\n", "cm4,cm5", "cm4 cm5",
               "none", "cm", "cm45", "cm5-", "-cm4", "--extra", "cm[45]", "cm?", "*", "0", "pi4"]
    REFUSED_IDS = ["cm3", "upper-case", "mixed-case", "leading-space", "trailing-space",
                   "leading-tab", "trailing-newline", "comma-list", "space-list", "none", "cm",
                   "cm45", "trailing-dash", "leading-dash", "an-option", "bracket-pattern",
                   "question-pattern", "star", "zero", "pi4"]

    def _main(self, tmp_path, env, args=(), *, model=CM4, root="exit-17"):
        """install.sh's main ``args``, ``env`` its only variables (INSTALL_SERVICES=0
        unless given), every call that would change the host logged
        (TestAdecwattsConfig._stubs, its control there), ``board_model`` reporting
        ``model`` and recording each read. ``root``: ``exit-17`` a root check that
        exits 17, ``root`` one that passes. An install directory and the TCP unit's
        environment file are in place. Returns the process, the calls, whether the
        model was read, and the install directory's and the file's content before."""
        q = shlex.quote
        log, seen, reads = tmp_path / "calls.log", tmp_path / "seen", tmp_path / "model-reads"
        install_dir = tmp_path / "opt"
        (install_dir / ".venv").mkdir(parents=True)
        (install_dir / "monitor.py").write_text("# an earlier install's\n")
        unit = tmp_path / "monitoring-service.service"
        unit.write_text("[Unit]\n")
        env_file = tmp_path / "default" / "monitoring-service"
        env_file.parent.mkdir()
        env_file.write_text(EARLIER)
        result, _ = call("\n".join([
            TestAdecwattsConfig._stubs(tmp_path, log, seen, env_file),
            {"exit-17": "require_root() { exit 17; }", "root": "require_root() { :; }"}[root],
            f"board_model() {{ echo read >> {q(str(reads))}; printf %s {q(model)}; }}",
            f"INSTALL_DIR={q(str(install_dir))}",
            f"TCP_SERVICE_SRC={q(str(unit))}",
            f"TCP_SERVICE_ENV={q(str(env_file))}",
            f"main {shlex.join(args)}"]), {"INSTALL_SERVICES": "0", **env})
        calls = ([shlex.split(line) for line in log.read_text().splitlines()]
                 if log.exists() else [])
        return result, calls, reads.exists(), install_dir, env_file

    @staticmethod
    def _contents(directory: Path) -> dict[str, bytes | None]:
        return {str(path.relative_to(directory)): path.read_bytes() if path.is_file() else None
                for path in sorted(directory.rglob("*"))}

    MODES = {"plain": ([], {}), "tcp-service": (["--tcp-service"], {}),
             "host-stack-services": (["--ptp", "host"], {"INSTALL_SERVICES": "1"}),
             "both-dev": ([], {"DRIVERS": "ppk2,picoscope", "INSTALL_DEV": "1"}),
             "testptp-skip-clone": ([], {"BUILD_TESTPTP": "1", "SKIP_CLONE": "1"})}

    # Every value in one mode; one value in each other mode and as root.
    @pytest.mark.parametrize(("value", "args", "env", "root"), [
        *[pytest.param(value, [], {}, "exit-17", id=f"{name}-plain-exit-17")
          for value, name in zip(REFUSED, REFUSED_IDS)],
        *[pytest.param("cm3", *mode, root, id=f"cm3-{name}-{root}")
          for name, mode in MODES.items() for root in ("exit-17", "root")
          if (name, root) != ("plain", "exit-17")]])
    def test_another_value_is_refused_before_any_change(self, tmp_path, value, args, env, root):
        result, calls, _, install_dir, env_file = self._main(
            tmp_path, {**env, "FORCE_EXTRA": value}, args, root=root)
        # Exit 1, not the root check's 17: refused before it, and as root too.
        assert result.returncode == 1, result.stdout + result.stderr
        assert result.stderr == FORCE_EXTRA_REFUSAL.format(value) + "\n"
        assert calls == []
        assert self._contents(install_dir) == {".venv": None,
                                               "monitor.py": b"# an earlier install's\n"}
        assert env_file.read_text() == EARLIER

    @pytest.mark.parametrize("root", ["exit-17", "root"])
    @pytest.mark.parametrize("value", ["cm3", "CM4", "cm4,cm5"])
    def test_refused_with_an_archive_before_it_is_unpacked(self, tmp_path, value, root):
        source = tmp_path / "source"
        _tree(source / "monitoring")
        archive = _pack(source, tmp_path / "m.tar.gz")
        result, calls, _, install_dir, _ = self._main(
            tmp_path, {"FORCE_EXTRA": value}, ["--archive", str(archive)], root=root)
        assert result.returncode == 1, result.stdout + result.stderr
        assert result.stderr == FORCE_EXTRA_REFUSAL.format(value) + "\n"
        assert calls == []
        assert sorted(self._contents(install_dir)) == [".venv", "monitor.py"]

    @pytest.mark.parametrize(("model", "env", "sync", "read"), [
        (CM4, {}, ["uv", "sync", "--extra", "cm4", "--extra", "ppk2", "--no-dev"], True),
        (CM5, {}, ["uv", "sync", "--extra", "cm5", "--extra", "ppk2", "--no-dev"], True),
        (PI4B, {}, ["uv", "sync", "--extra", "ppk2", "--no-dev"], True),
        (CM4, {"FORCE_EXTRA": ""}, ["uv", "sync", "--extra", "ppk2", "--no-dev"], False),
        (CM5, {"FORCE_EXTRA": ""}, ["uv", "sync", "--extra", "ppk2", "--no-dev"], False),
        (PI4B, {"FORCE_EXTRA": "cm4"}, ["uv", "sync", "--extra", "cm4", "--extra", "ppk2", "--no-dev"], None),
        (CM4, {"FORCE_EXTRA": "cm5"}, ["uv", "sync", "--extra", "cm5", "--extra", "ppk2", "--no-dev"], None),
        (CM5, {"FORCE_EXTRA": "cm5", "DRIVERS": "ppk2,picoscope"},
         ["uv", "sync", "--extra", "cm5", "--extra", "ppk2", "--extra", "picoscope", "--no-dev"],
         None),
    ], ids=["unset-cm4", "unset-cm5", "unset-rpi4", "empty-cm4", "empty-cm5", "cm4-on-rpi4",
            "cm5-on-cm4", "cm5-both"])
    def test_unset_empty_cm4_and_cm5_install_as_before(self, tmp_path, model, env, sync, read):
        # The controls: no refusal, the install runs (the call log sees it),
        # the model read when unset, not when set but empty.
        result, calls, was_read, _, _ = self._main(tmp_path, env, model=model, root="root")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not [line for line in result.stderr.splitlines() if line.startswith("[ERROR]")]
        assert "Unknown GPIO extra" not in result.stdout + result.stderr
        assert sync in calls, calls
        gpio = any("--extra" in call and set(call) & {"cm4", "cm5"} for call in calls)
        assert (["ensure_swig"] in calls) == gpio, calls
        assert ["install_cli"] in calls, calls
        if read is not None:
            assert was_read == read

    @pytest.mark.parametrize("value", [None, "", "cm4", "cm5"], ids=["unset", "empty", "cm4", "cm5"])
    def test_a_known_value_reaches_the_root_check(self, tmp_path, value):
        # The control of the refusals' exit 1: a value taken goes on to the
        # root check, whose stand-in exits 17, before any call.
        env = {} if value is None else {"FORCE_EXTRA": value}
        result, calls, _, _, _ = self._main(tmp_path, env)
        assert (result.returncode, calls) == (17, []), result.stdout + result.stderr
        assert "Unknown GPIO extra" not in result.stdout + result.stderr

    @pytest.mark.parametrize("gpio_extra", ["cm3", "CM5", "none"])
    def test_the_docker_build_refuses_another_gpio_extra(self, tmp_path, gpio_extra):
        # docker/Dockerfile passes GPIO_EXTRA as FORCE_EXTRA: a mistyped one
        # fails the build at install.sh's checks, nothing synced.
        result, commands, _ = TestEmptyForceExtra()._docker_build(tmp_path, CM4,
                                                                  {"GPIO_EXTRA": gpio_extra})
        assert result.returncode == 1, result.stdout + result.stderr
        assert commands == []
        assert [line for line in result.stderr.splitlines() if line.startswith("[ERROR]")] == [
            FORCE_EXTRA_REFUSAL.format(gpio_extra)]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestInterpreter:
    """The environment's interpreter runs for every user, not root alone.

    uv puts the CPython it downloads under ``$HOME/.local/share/uv/python`` by
    default: root's home, mode 700, so ``monitoring`` failed for everyone else
    (exit 126). It goes under the install directory instead, and an earlier
    install's environment that another user cannot run is recreated.
    """

    def test_uv_puts_cpython_under_the_install_dir(self, tmp_path):
        result, commands = call(
            f"INSTALL_DIR={tmp_path}; resolve_drivers; "
            'uv() { echo "+ uv $* UV_PYTHON_INSTALL_DIR=${UV_PYTHON_INSTALL_DIR:-}"; }; '
            "setup_python_env")
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"uv sync --extra ppk2 --no-dev UV_PYTHON_INSTALL_DIR={tmp_path}/.python"]

    def _venv(self, root: Path) -> Path:
        python = root / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\n")
        python.chmod(0o755)
        return python

    def test_an_environment_others_cannot_run_is_recreated(self, tmp_path):
        python = self._venv(tmp_path)
        result, commands = call(
            f"INSTALL_DIR={tmp_path}; resolve_drivers; "
            'runuser() { echo "+ runuser $*"; return 1; }; setup_python_env')
        assert result.returncode == 0, result.stderr
        assert commands == [f"runuser -u nobody -- {python} -c", "uv sync --extra ppk2 --no-dev"]
        assert not (tmp_path / ".venv").exists()
        assert "cannot run as another user" in result.stdout

    def test_an_environment_others_can_run_is_kept(self, tmp_path):
        python = self._venv(tmp_path)
        result, commands = call(f"INSTALL_DIR={tmp_path}; resolve_drivers; setup_python_env")
        assert result.returncode == 0, result.stderr
        assert commands == [f"runuser -u nobody -- {python} -c", "uv sync --extra ppk2 --no-dev"]
        assert python.is_file()

    def test_no_environment_no_probe(self, tmp_path):
        result, commands = call(f"INSTALL_DIR={tmp_path}; resolve_drivers; setup_python_env")
        assert result.returncode == 0, result.stderr
        assert commands == ["uv sync --extra ppk2 --no-dev"]


# uv's official installer, as far as ensure_uv relies on it: into
# UV_UNMANAGED_INSTALL as given, no profile edited; else into $HOME/.local/bin,
# with a line appended to $HOME/.bashrc.
UV_INSTALLER = """\
if [ -n "${UV_UNMANAGED_INSTALL:-}" ]; then dir="$UV_UNMANAGED_INSTALL"
else dir="$HOME/.local/bin"; echo '. "$HOME/.local/bin/env"' >> "$HOME/.bashrc"; fi
mkdir -p "$dir" && printf '#!/bin/sh\\n' > "$dir/uv" && chmod 755 "$dir/uv"
"""


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestUvInstall:
    """ensure_uv installs uv into the install directory and leaves root's home alone.

    The official installer put uv and uvx in ``$HOME/.local/bin`` and a line
    sourcing its ``env`` in the shell profiles: root's home, which the
    installer then had to search for uv and copy it from.
    """

    def test_uv_goes_into_the_install_dir_and_home_stays_untouched(self, tmp_path):
        installer = tmp_path / "uv-install.sh"
        installer.write_text(UV_INSTALLER)
        home, target = tmp_path / "home", tmp_path / "opt"
        home.mkdir()
        result, commands = call(
            f"curl() {{ echo \"$*\" > {tmp_path}/curl-args; cat {installer}; }}; ln() {{ echo \"+ ln $*\"; }}; "
            f'INSTALL_DIR={target}; ensure_uv; echo "PATH=$PATH"',
            {"HOME": str(home)}, real=("ensure_uv",))
        assert result.returncode == 0, result.stderr
        # uv's redirect followed, an HTTP error never given to sh.
        flags, url = (tmp_path / "curl-args").read_text().split()
        assert url == "https://astral.sh/uv/install.sh" and set("-Lf") <= set(flags), flags
        assert commands == [f"ln -sf {target}/bin/uv /usr/local/bin/uv"]
        assert os.access(target / "bin" / "uv", os.X_OK)
        assert list(home.iterdir()) == []
        path = next(line for line in result.stdout.splitlines() if line.startswith("PATH="))
        assert path.startswith(f"PATH={target}/bin:/usr/local/bin:")
        assert str(home) not in path


def call_with_host(statements, env=None, active=(), enabled=(), processes=None, main_pids=None,
                   stdin=subprocess.DEVNULL):
    """:func:`call`, with the host's units and PTP processes stubbed too.

    ``systemctl`` reports each unit in ``active`` as active and each in
    ``enabled`` as enabled, ``show`` the MainPID ``main_pids`` gives it (0 by
    default), and prints any other call as a command; ``pgrep -x NAME`` lists
    ``processes[NAME]``. ``stdin`` is the script's standard input: a terminal,
    for the prompts.
    """
    processes = processes or {}
    main_pids = main_pids or {}
    stubs = "\n".join([
        "systemctl() {",
        '    case "$1" in',
        f'        is-active) case " {" ".join(active)} " in *" $2 "*) echo active ;; *) echo inactive ;; esac ;;',
        f'        is-enabled) case " {" ".join(enabled)} " in *" $2 "*) echo enabled ;; *) echo disabled ;; esac ;;',
        '        show) case "$*" in',
        *[f'            "show -p MainPID --value {unit}") echo {pid} ;;' for unit, pid in main_pids.items()],
        "            *) echo 0 ;;",
        "        esac ;;",
        '        *) echo "+ systemctl $*" ;;',
        "    esac",
        "}",
        "pgrep() {",
        '    case "$2" in',
        *[f"        {name}) echo {' '.join(map(str, pids))} | tr ' ' '\\n' ;;"
          for name, pids in processes.items()],
        "        *) return 1 ;;",
        "    esac",
        "}",
    ])
    return call(f"{stubs}\n{statements}", env, stdin=stdin)


HOST_UNITS = ["pps-enable.service", "ptp4l-client.service", "phc2sys-client.service"]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestPtpStack:
    """--ptp (PTP_STACK) puts the whole PPS/PTP stack on the host or in the container (ADR 0016).

    host installs the three units, as install.sh did before the choice;
    container installs none. Never a mix: the container stack retires the
    host's units, and the host stack refuses a stack already running outside
    them.
    """

    def _main(self, tmp_path, *args, **kwargs):
        return call_with_host(f"INSTALL_DIR={tmp_path}; main {' '.join(args)}", **kwargs)

    @pytest.mark.parametrize("args", [[], ["--ptp", "host"], ["--ptp=host"]],
                             ids=["default", "option", "option-equals"])
    def test_the_host_stack_installs_the_units(self, tmp_path, args):
        result, commands = self._main(tmp_path, *args)
        assert result.returncode == 0, result.stderr
        # ptp4l first: pps-enable waits for it to be SLAVE to re-arm the PPS.
        assert commands[-3:] == ["install_testptp", "install_ptp_client_services", "install_service"]
        assert "[INFO] PPS/PTP stack: host" in result.stdout

    def test_the_environment_chooses_too(self, tmp_path):
        result, commands = self._main(tmp_path, env={"PTP_STACK": "container"})
        assert result.returncode == 0, result.stderr
        assert commands[-1] == "install_cli"

    def test_the_container_stack_installs_no_unit(self, tmp_path):
        result, commands = self._main(tmp_path, "--ptp", "container")
        assert result.returncode == 0, result.stderr
        assert commands == [
            f"git clone {REPO_URL} {tmp_path}",
            f"git -C {tmp_path} submodule update --init --recursive -- ppk2",
            "uv sync --extra ppk2 --no-dev",
            "install_cli",
        ]
        assert "no systemd service installed" in result.stdout

    @pytest.mark.parametrize("args", [["--ptp", "both"], ["--ptp"], ["--bogus"]],
                             ids=["unknown-stack", "missing-value", "unknown-option"])
    def test_a_bad_option_is_refused_before_any_change(self, tmp_path, args):
        result, commands = self._main(tmp_path, *args)
        assert (result.returncode, commands) == (1, [])
        assert result.stderr.startswith("[ERROR] ")

    def test_the_container_stack_beside_host_units_is_refused_without_a_terminal(self, tmp_path):
        result, commands = self._main(tmp_path, "--ptp", "container",
                                      active=HOST_UNITS[1:], enabled=HOST_UNITS[:1])
        assert (result.returncode, commands) == (1, [])
        assert ("in use: pps-enable.service ptp4l-client.service phc2sys-client.service"
                in result.stderr)
        assert "STOP_HOST_PTP=1" in result.stderr

    def test_the_container_stack_retires_the_host_units_once_installed(self, tmp_path):
        result, commands = self._main(tmp_path, "--ptp", "container", env={"STOP_HOST_PTP": "1"},
                                      enabled=["ptp4l-client.service"])
        assert result.returncode == 0, result.stderr
        assert commands[-2:] == ["install_cli", "systemctl disable --now ptp4l-client.service"]

    def test_the_host_stack_refuses_one_already_running_elsewhere(self, tmp_path):
        # A ptp4l that is not the unit's: the container's stack, for instance.
        result, commands = self._main(tmp_path, "--ptp", "host",
                                      processes={"ptp4l": [4242, 77]},
                                      main_pids={"ptp4l-client.service": 77})
        assert (result.returncode, commands) == (1, [])
        assert "outside this host's units: ptp4l[4242]" in result.stderr

    def test_the_host_stack_accepts_its_own_units_running(self, tmp_path):
        result, commands = self._main(tmp_path, processes={"ptp4l": [77], "phc2sys": [78]},
                                      main_pids={"ptp4l-client.service": 77,
                                                 "phc2sys-client.service": 78})
        assert result.returncode == 0, result.stderr
        assert commands[-1] == "install_service"

    def test_the_skipped_services_ask_nothing(self, tmp_path):
        # INSTALL_SERVICES=0, the image's build: no choice, no check.
        result, commands = self._main(tmp_path, env={"INSTALL_SERVICES": "0"},
                                      active=HOST_UNITS)
        assert result.returncode == 0, result.stderr
        assert "PPS/PTP stack" not in result.stdout

    @pytest.mark.parametrize(("answer", "last"), [
        (b"container\n", "install_cli"), (b"\n", "install_service"),
    ], ids=["container", "default-host"])
    def test_a_terminal_is_asked(self, tmp_path, answer, last):
        leader, follower = os.openpty()
        try:
            os.write(leader, answer)
            result, commands = self._main(tmp_path, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        assert result.returncode == 0, result.stderr
        assert commands[-1] == last


# The places install.sh takes for the PPS/PTP stack (ADR 0016, 0022).
STACKS = {"host", "container", "ptp-container"}


def _listed(line: str, after: str) -> set[str]:
    """The words of ``line`` after ``after``, but "known", "expected", "or", "and"."""
    return set(re.findall(r"[A-Za-z][A-Za-z_-]*", line.split(after, 1)[1])) - {
        "known", "expected", "or", "and"}


def _asked(stderr: str) -> list[str] | None:
    """The stacks the terminal's question lists in its ``[a/b/...]``; None if not asked."""
    found = re.findall(r"\[([a-z-]+(?:/[a-z-]+)+)\]", stderr)
    return found[-1].split("/") if found else None


@dataclass
class PtpRun:
    """What install.sh's main did, as :meth:`TestPtpContainerStack._main` ran it."""

    result: subprocess.CompletedProcess
    calls: list[list[str]]       # each call that changes the host, its argv, in order


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestPtpContainerStack:
    """--ptp ptp-container: the stack in the PTP container, deployed by install-docker.sh
    --ptp-only (ADR 0022 s5).

    As container: no unit installed, the host's units in use retired (consent
    on a terminal, STOP_HOST_PTP=1 without one, refused otherwise before any
    change), and a line saying the stack is the PTP container's, which
    install-docker.sh --ptp-only runs. --ptp host keeps refusing beside
    another ptp4l/phc2sys, the PTP container's included; INSTALL_SERVICES=0
    as before (no choice, no check).
    """

    def _main(self, tmp_path, args=(), env=None, *, active=(), enabled=(), processes=None,
              main_pids=None, root=True, stdin=subprocess.DEVNULL, statements=None) -> PtpRun:
        """install.sh's main ``args`` (``env`` its only variables), every call that would
        change the host logged with its argv (``printf %q``, a call in ``$(...)`` or
        with its output discarded included); systemctl's is-active, is-enabled and
        show, and pgrep, answer from ``active``, ``enabled``, ``main_pids`` and
        ``processes`` as :func:`call_with_host`'s. ``root`` False: require_root
        refuses as for another user. ``statements``: run instead of main."""
        log = tmp_path / "calls.log"
        install_dir = tmp_path / "opt"
        install_dir.mkdir(exist_ok=True)
        processes, main_pids = processes or {}, main_pids or {}
        q = shlex.quote
        refuse = 'require_root() { echo "[ERROR] This script must be run as root (sudo)." >&2; exit 1; }'
        script = "\n".join([
            TestAdecwattsConfig._stubs(tmp_path, log, tmp_path / "seen", tmp_path / "env-file"),
            "systemctl() {",
            '    case "$1" in',
            f'        is-active) case " {" ".join(active)} " in *" $2 "*) echo active ;; *) echo inactive ;; esac ;;',
            f'        is-enabled) case " {" ".join(enabled)} " in *" $2 "*) echo enabled ;; *) echo disabled ;; esac ;;',
            '        show) case "$*" in',
            *[f'            "show -p MainPID --value {unit}") echo {pid} ;;' for unit, pid in main_pids.items()],
            "            *) echo 0 ;;",
            "        esac ;;",
            '        *) _record systemctl "$@" ;;',
            "    esac",
            "}",
            "pgrep() {",
            '    case "$2" in',
            *[f"        {name}) printf '%s\\n' {' '.join(map(str, pids))} ;;"
              for name, pids in processes.items()],
            "        *) return 1 ;;",
            "    esac",
            "}",
            "require_root() { :; }" if root else refuse,
            f"INSTALL_DIR={q(str(install_dir))}",
            statements if statements is not None else f"main {shlex.join(args)}"])
        result, _ = call(script, env, stdin=stdin)
        calls = [shlex.split(line) for line in log.read_text().splitlines()] if log.exists() else []
        return PtpRun(result, calls)

    def _installed_no_unit(self, tmp_path, run: PtpRun) -> None:
        assert run.result.returncode == 0, run.result.stderr
        opt = str(tmp_path / "opt")
        assert run.calls[:4] == [
            ["git", "clone", REPO_URL, opt],
            ["git", "-C", opt, "submodule", "update", "--init", "--recursive", "--", "ppk2"],
            ["uv", "sync", "--extra", "ppk2", "--no-dev"],
            ["install_cli"]]
        assert not [call for call in run.calls if call[0] in (
            "install_testptp", "install_service", "install_ptp_client_services")], run.calls
        assert "[INFO] PPS/PTP stack: ptp-container" in run.result.stdout.splitlines()
        # Whose it is, and what deploys it.
        said = [line for line in run.result.stdout.splitlines()
                if "install-docker.sh --ptp-only" in line]
        assert said and re.search(r"ptp container", said[0], re.IGNORECASE), run.result.stdout
        assert "install-docker.sh --ptp container" not in run.result.stdout
        # One such line, that one.
        assert [line for line in run.result.stdout.splitlines()
                if "no systemd service installed" in line] == said[:1], run.result.stdout

    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp", "container"], {}), ([], {"PTP_STACK": "container"}),
    ], ids=["option", "environment"])
    def test_the_container_stack_keeps_its_own_line(self, tmp_path, args, env):
        # The control of _installed_no_unit's line: container, which installs
        # no unit either, still names install-docker.sh --ptp container, and
        # never the PTP container nor --ptp-only.
        run = self._main(tmp_path, args, env)
        assert run.result.returncode == 0, run.result.stderr
        out = run.result.stdout.splitlines()
        assert "[INFO] PPS/PTP stack: container" in out
        assert [line for line in out if "no systemd service installed" in line] == [
            "[INFO] PPS/PTP stack in the container: no systemd service installed "
            "(install-docker.sh --ptp container runs it)."], out
        assert not [line for line in out if "--ptp-only" in line
                    or re.search(r"the ptp container", line, re.IGNORECASE)], out
        assert len(run.calls) == 4, run.calls

    def test_the_call_log_sees_calls_a_trace_would_miss(self, tmp_path):
        # The control of the "no call" checks below, with this systemctl:
        # its queries answer (and are not changes); its other calls are
        # logged, inside a command substitution or with their output
        # discarded too, their arguments' boundaries kept.
        run = self._main(tmp_path, enabled=["pps-enable.service"], statements="\n".join([
            'echo "enabled=$(systemctl is-enabled pps-enable.service)"',
            'echo "main=$(systemctl show -p MainPID --value ptp4l-client.service)"',
            'x="$(systemctl disable --now pps-enable.service)"',
            "install_cli >/dev/null 2>&1", "uv sync --group 'a b'"]))
        assert run.result.returncode == 0, run.result.stderr
        assert run.result.stdout.splitlines()[:2] == ["enabled=enabled", "main=0"]
        assert run.calls == [["systemctl", "disable", "--now", "pps-enable.service"],
                             ["install_cli"], ["uv", "sync", "--group", "a b"]]

    @pytest.mark.parametrize(("args", "env"), [
        (["--ptp", "ptp-container"], {}), (["--ptp=ptp-container"], {}),
        ([], {"PTP_STACK": "ptp-container"}),
        (["--ptp", "ptp-container"], {"PTP_STACK": "host"}),
    ], ids=["option", "option-equals", "environment", "option-over-environment"])
    def test_it_installs_no_unit(self, tmp_path, args, env):
        run = self._main(tmp_path, args, env)
        self._installed_no_unit(tmp_path, run)
        assert len(run.calls) == 4, run.calls

    def test_beside_the_ptp_container_s_own_processes(self, tmp_path):
        # The PTP container's ptp4l and phc2sys run already: kept, nothing
        # refused (the wizard's bare-metal choice beside it).
        run = self._main(tmp_path, ["--ptp", "ptp-container"],
                         processes={"ptp4l": [4242], "phc2sys": [4243]})
        self._installed_no_unit(tmp_path, run)
        assert len(run.calls) == 4, run.calls

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize(("active", "enabled"), [
        ([], ["pps-enable.service"]), (HOST_UNITS[1:], []), (HOST_UNITS, HOST_UNITS),
    ], ids=["one-enabled", "two-active", "all"])
    def test_units_in_use_are_refused_before_any_change_without_consent(self, tmp_path, active,
                                                                       enabled, root):
        run = self._main(tmp_path, ["--ptp", "ptp-container"], active=active, enabled=enabled,
                         root=root)
        assert run.result.returncode == 1, run.result.stdout
        assert run.calls == []
        if root:
            assert "STOP_HOST_PTP=1" in run.result.stderr

    @pytest.mark.parametrize(("active", "enabled", "in_use"), [
        ([], ["ptp4l-client.service"], ["ptp4l-client.service"]),
        (HOST_UNITS[1:], HOST_UNITS[:1], HOST_UNITS),
    ], ids=["one-enabled", "all-three"])
    def test_stop_host_ptp_retires_them_once_installed(self, tmp_path, active, enabled, in_use):
        run = self._main(tmp_path, ["--ptp", "ptp-container"], {"STOP_HOST_PTP": "1"},
                         active=active, enabled=enabled)
        self._installed_no_unit(tmp_path, run)
        assert run.calls[4:] == [["systemctl", "disable", "--now", *in_use]]

    @pytest.mark.parametrize(("answer", "retired"), [(b"y\n", True), (b"\n", True),
                                                      (b"n\n", False)],
                             ids=["yes", "default-yes", "no"])
    def test_a_terminal_is_asked_the_consent(self, tmp_path, answer, retired):
        leader, follower = os.openpty()
        try:
            os.write(leader, answer)
            run = self._main(tmp_path, ["--ptp", "ptp-container"], enabled=["pps-enable.service"],
                             stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        if retired:
            self._installed_no_unit(tmp_path, run)
            assert run.calls[4:] == [["systemctl", "disable", "--now", "pps-enable.service"]]
        else:
            assert (run.result.returncode, run.calls) == (1, [])

    def test_a_terminal_lists_it_and_can_answer_it(self, tmp_path):
        leader, follower = os.openpty()
        try:
            os.write(leader, b"ptp-container\n")
            run = self._main(tmp_path, stdin=follower)
        finally:
            os.close(leader)
            os.close(follower)
        self._installed_no_unit(tmp_path, run)
        assert sorted(_asked(run.result.stderr)) == sorted(STACKS), run.result.stderr

    @pytest.mark.parametrize(("args", "env"), [
        ([], {"PTP_STACK": ""}), (["--ptp="], {}), (["--ptp", ""], {}),
    ], ids=["variable-empty", "option-equals-empty", "option-empty"])
    def test_set_but_empty_is_the_default_host(self, tmp_path, args, env):
        run = self._main(tmp_path, args, env)
        assert run.result.returncode == 0, run.result.stderr
        assert [call[0] for call in run.calls][-3:] == [
            "install_testptp", "install_ptp_client_services", "install_service"]

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize("given", ["option", "environment"])
    @pytest.mark.parametrize("value", ["ptp", "PTP-container", "ptp_container", "ptp-containers",
                                       "ptp-container ", "none"])
    def test_a_near_miss_is_refused_before_any_change(self, tmp_path, value, given, root):
        run = self._main(tmp_path, ["--ptp", value] if given == "option" else [],
                         {"PTP_STACK": value} if given == "environment" else {}, root=root)
        assert (run.result.returncode, run.calls) == (1, []), run.result.stdout
        if root:
            line = next(line for line in run.result.stderr.splitlines()
                        if line.startswith("[ERROR]") and f"'{value}'" in line)
            assert _listed(line, f"'{value}'") == STACKS, line

    def test_the_host_stack_refuses_the_ptp_container_s_processes(self, tmp_path):
        # ADR 0022 s5: remove the PTP container first, as the monitoring
        # container's stack.
        run = self._main(tmp_path, ["--ptp", "host"], processes={"ptp4l": [4242], "phc2sys": [4243]})
        assert (run.result.returncode, run.calls) == (1, [])
        assert "outside this host's units: ptp4l[4242] phc2sys[4243]" in run.result.stderr
        # The steps that work, in order: install-docker.sh --ptp host alone would
        # be refused, the host's units not being installed yet.
        steps = run.result.stderr.splitlines()[-1]
        assert steps.startswith("[ERROR] Stop what runs it (a container: sudo docker stop -t 35 "
                                "<its name>), then run this again; "), steps
        places = [steps.find(step) for step in (
            "docker stop -t 35 ", "run this again", "install-docker.sh --ptp host")]
        assert places == sorted(places) and places[0] > 0, steps

    @pytest.mark.parametrize(("args", "env"), [
        ([], {"PTP_STACK": "ptp-container"}), (["--ptp", "ptp-container"], {}),
    ], ids=["variable", "option"])
    def test_without_the_services_nothing_is_chosen_or_retired(self, tmp_path, args, env):
        # INSTALL_SERVICES=0 (the image's build): no question, no check, no
        # unit retired, as before.
        run = self._main(tmp_path, args, {"INSTALL_SERVICES": "0", **env}, active=HOST_UNITS,
                         enabled=HOST_UNITS)
        assert run.result.returncode == 0, run.result.stderr
        assert not [call for call in run.calls if call[0] == "systemctl"], run.calls
        assert "PPS/PTP stack" not in run.result.stdout

    def test_usage_and_header_document_it(self):
        result, _ = call("main --help")
        assert result.returncode == 0, result.stderr
        assert "ptp-container" in result.stdout
        entry = [line for line in INSTALL_SH.read_text().splitlines()
                 if line.startswith("#   PTP_STACK=")]
        assert len(entry) == 1 and "ptp-container" in entry[0], entry


TCP_UNIT = INSTALL_SH.parent / "services" / "monitoring-service.service"


def _unit_settings(path: Path) -> dict[tuple[str, str], list[str]]:
    """``(section, key) -> values`` of a systemd unit file."""
    settings: dict[tuple[str, str], list[str]] = {}
    section = ""
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        key, value = line.split("=", 1)
        # systemd ignores blanks around the "=" (systemd.syntax(7)).
        settings.setdefault((section, key.strip()), []).append(value.strip())
    return settings


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestTcpService:
    """--tcp-service (TCP_SERVICE=1): the TCP service as the host unit monitoring-service (ADR 0019 s7)."""

    def _install(self, tmp_path, env=None, *, unit=True, earlier=None):
        source = tmp_path / "monitoring-service.service"
        if unit:
            source.write_text("[Unit]\n")
        env_file = tmp_path / "default" / "monitoring-service"
        env_file.parent.mkdir()
        if earlier is not None:
            env_file.write_text(earlier)
        result, commands = call(
            f"TCP_SERVICE_SRC={source}; TCP_SERVICE_ENV={env_file}; "
            'cp() { echo "+ cp $*"; }; systemctl() { echo "+ systemctl $*"; }; '
            "install_tcp_service", env)
        return result, commands, source, env_file

    @staticmethod
    def _settings(env_file: Path) -> list[str]:
        return [line for line in env_file.read_text().splitlines()
                if line.strip() and not line.startswith("#")]

    @pytest.mark.parametrize(("env", "expected"), [
        ({"MONITORING_CONTROL_ADDR": "127.0.0.1:9100", "MONITORING_DATA_ADDR": "127.0.0.1:9101"},
         ["MONITORING_CONTROL_ADDR=127.0.0.1:9100", "MONITORING_DATA_ADDR=127.0.0.1:9101"]),
        ({"MONITORING_CONTROL_ADDR": "0.0.0.0:9200"}, ["MONITORING_CONTROL_ADDR=0.0.0.0:9200"]),
        ({"MONITORING_DATA_ADDR": "0.0.0.0:9201"}, ["MONITORING_DATA_ADDR=0.0.0.0:9201"]),
        ({}, []),
    ], ids=["both", "control", "data", "defaults"])
    def test_the_unit_is_installed_with_the_endpoints_given(self, tmp_path, env, expected):
        result, commands, source, env_file = self._install(tmp_path, env)
        assert result.returncode == 0, result.stderr
        # The unit in place, systemd told, then enabled and (re)started: a
        # reinstall takes the new endpoints.
        assert sorted(commands) == sorted([
            f"cp {source} /etc/systemd/system/monitoring-service.service",
            "systemctl daemon-reload", "systemctl enable monitoring-service.service",
            "systemctl restart monitoring-service.service"])
        assert commands[0].startswith("cp ")
        assert commands.index("systemctl daemon-reload") < commands.index(
            "systemctl restart monitoring-service.service")
        assert sorted(self._settings(env_file)) == expected

    def test_an_earlier_endpoint_file_is_rewritten(self, tmp_path):
        result, _, _, env_file = self._install(
            tmp_path, {"MONITORING_CONTROL_ADDR": "127.0.0.1:9100"},
            earlier="MONITORING_CONTROL_ADDR=0.0.0.0:7000\nMONITORING_DATA_ADDR=0.0.0.0:7001\n")
        assert result.returncode == 0, result.stderr
        assert self._settings(env_file) == ["MONITORING_CONTROL_ADDR=127.0.0.1:9100"]

    def test_the_unit_starts_on_the_new_endpoints(self, tmp_path):
        # A reinstall with new endpoints: the file is in place before systemd
        # (re)starts the unit, which reads it then, not after.
        source = tmp_path / "monitoring-service.service"
        source.write_text("[Unit]\n")
        env_file = tmp_path / "default" / "monitoring-service"
        env_file.parent.mkdir()
        env_file.write_text("MONITORING_CONTROL_ADDR=0.0.0.0:7000\nMONITORING_DATA_ADDR=0.0.0.0:7001\n")
        seen = tmp_path / "seen"
        # Each call that starts the unit records the endpoints file as it is then.
        result, commands = call(
            f"TCP_SERVICE_SRC={source}; TCP_SERVICE_ENV={env_file}; "
            'cp() { echo "+ cp $*"; }; '
            'systemctl() { echo "+ systemctl $*"; case " $* " in '
            '*" restart "*|*" start "*|*" --now "*|*" reload-or-restart "*|*" try-restart "*) '
            f'{{ echo "== systemctl $*"; grep -v "^#" {env_file}; }} >> {seen} ;; esac; }}; '
            "install_tcp_service",
            {"MONITORING_CONTROL_ADDR": "127.0.0.1:9100", "MONITORING_DATA_ADDR": "127.0.0.1:9101"})
        assert result.returncode == 0, result.stderr
        assert "systemctl restart monitoring-service.service" in commands
        assert seen.read_text().splitlines() == [
            "== systemctl restart monitoring-service.service",
            "MONITORING_CONTROL_ADDR=127.0.0.1:9100", "MONITORING_DATA_ADDR=127.0.0.1:9101"]

    def test_a_missing_unit_file_is_refused(self, tmp_path):
        result, commands, _, env_file = self._install(
            tmp_path, {"MONITORING_CONTROL_ADDR": "127.0.0.1:9100"}, unit=False)
        assert (result.returncode, commands) == (1, [])
        assert "[ERROR]" in result.stderr
        assert not env_file.exists()

    def test_the_defaults_are_the_installed_unit_and_etc_default(self):
        result, _ = call('echo "$TCP_SERVICE_SRC"; echo "$TCP_SERVICE_ENV"')
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            "/opt/monitoring/services/monitoring-service.service",
            "/etc/default/monitoring-service"]

    @pytest.mark.parametrize(("args", "env", "installed"), [
        (["--tcp-service"], {"INSTALL_SERVICES": "0"}, True),
        ([], {"TCP_SERVICE": "1", "INSTALL_SERVICES": "0"}, True),
        (["--tcp-service"], {}, True),
        (["--ptp", "container", "--tcp-service"], {}, True),
        ([], {"INSTALL_SERVICES": "0"}, False),
        ([], {}, False),
        ([], {"TCP_SERVICE": "0"}, False),
    ], ids=["flag-no-services", "env-no-services", "flag-host-stack", "flag-container-stack",
            "no-services", "host-stack", "env-0"])
    def test_main_installs_it_only_when_asked(self, tmp_path, args, env, installed):
        result, commands = call_with_host(
            "install_tcp_service() { echo '+ install_tcp_service'; }; "
            f"INSTALL_DIR={tmp_path}; main {' '.join(args)}", env)
        assert result.returncode == 0, result.stderr
        assert commands.count("install_tcp_service") == (1 if installed else 0)
        if installed:
            # Once the code (its unit file) and the venv (its ExecStart) are in
            # place: after the clone and uv sync.
            position = commands.index("install_tcp_service")
            setup = [i for i, c in enumerate(commands) if c.startswith(("git clone ", "uv sync"))]
            assert len(setup) == 2, commands
            assert position > max(setup), commands
        # Nothing else of the install changes, whatever INSTALL_SERVICES.
        flagless = " ".join(arg for arg in args if arg != "--tcp-service")
        baseline_env = {k: v for k, v in env.items() if k != "TCP_SERVICE"}
        _, baseline = call_with_host(f"INSTALL_DIR={tmp_path}; main {flagless}", baseline_env)
        assert [c for c in commands if c != "install_tcp_service"] == baseline

    def test_the_unit_runs_the_service_as_the_container_does(self):
        settings = _unit_settings(TCP_UNIT)
        assert settings[("Service", "WorkingDirectory")] == ["/opt/monitoring"]
        assert settings[("Service", "ExecStart")] == [
            "/opt/monitoring/.venv/bin/python -m service.server"]
        assert settings[("Service", "EnvironmentFile")] == ["-/etc/default/monitoring-service"]
        assert settings[("Service", "KillMode")] == ["mixed"]
        # The container's stop_grace_period: SIGKILL only after the service's
        # own worst-case shutdown (TestTcpService.test_its_stop_deadline_...).
        assert settings[("Service", "TimeoutStopSec")] == ["35"]
        assert settings[("Service", "Restart")] == ["on-failure"]
        assert settings[("Install", "WantedBy")] == ["multi-user.target"]
        assert settings.get(("Service", "User"), ["root"]) == ["root"]
        # The module it runs, and the endpoints' names, are the service's.
        server = (INSTALL_SH.parent / "service" / "server.py").read_text()
        assert "MONITORING_CONTROL_ADDR" in server and "MONITORING_DATA_ADDR" in server

    def test_its_stop_deadline_covers_the_service_s_worst_case_shutdown(self):
        # systemd SIGKILLs what remains TimeoutStopSec after the SIGTERM; the
        # server's own shutdown (an acquisition inside a power-only session)
        # must fit, computed now from service/stopping.py's constants.
        settings = _unit_settings(TCP_UNIT)
        (deadline,) = settings[("Service", "TimeoutStopSec")]
        assert _systemd_seconds(deadline) >= service_stop_worst_case_s()
        # 35 s, however it is spelled (35, 35s, 35000ms are one span).
        assert _systemd_seconds(deadline) == 35.0
        # No TimeoutSec= (which also sets the stop timeout) beside it.
        assert ("Service", "TimeoutSec") not in settings
        # SIGTERM first (systemd's default KillSignal), to the server alone.
        assert settings.get(("Service", "KillSignal"), ["SIGTERM"]) == ["SIGTERM"]

    def test_nothing_else_cuts_its_stop_short(self):
        # The stop is SIGTERM to the server, then SIGKILL to what remains 35 s
        # later, on a restart too: no ExecStop= before the SIGTERM, no other
        # restart signal, the SIGKILL kept, no other action at the deadline.
        settings = _unit_settings(TCP_UNIT)
        assert [key for section, key in settings if section == "Service" and key in (
            "ExecStop", "RestartKillSignal", "SendSIGTERM", "SendSIGKILL", "FinalKillSignal",
            "TimeoutStopFailureMode", "TimeoutAbortSec", "TimeoutSec")] == []
        assert ("Unit", "JobRunningTimeoutSec") not in settings
        assert ("Unit", "JobTimeoutSec") not in settings

    def test_the_unit_reader_ignores_blanks_around_the_equals_sign(self, tmp_path):
        # As systemd (systemd.syntax(7)): ``Key = value`` sets Key; the last
        # assignment wins, so a spaced second one must not hide from the checks.
        unit = tmp_path / "x.service"
        unit.write_text("[Service]\nTimeoutStopSec=35\nTimeoutStopSec = 10 \n\tKillMode =mixed\n")
        assert _unit_settings(unit) == {("Service", "TimeoutStopSec"): ["35", "10"],
                                        ("Service", "KillMode"): ["mixed"]}

    @pytest.mark.parametrize(("span", "seconds"), [
        ("35", 35.0), ("35s", 35.0), ("35sec", 35.0), ("1min 5s", 65.0), ("1m5s", 65.0),
        ("500ms", 0.5), ("1h", 3600.0), ("infinity", float("inf")),
        ("35000ms", 35.0), ("35 s", 35.0), ("35seconds", 35.0), ("35000000us", 35.0),
        ("34.5s 500ms", 35.0), (" 35 ", 35.0)])
    def test_the_time_span_reader(self, span, seconds):
        assert _systemd_seconds(span) == seconds

    @pytest.mark.parametrize("span", ["", "s", "35x", "35 10", "-35", "35s x", "0x23", "inf"])
    def test_the_time_span_reader_refuses_what_is_no_span(self, span):
        # Never a silent 0 or a number for a value systemd would refuse: the
        # deadline check then reads a real span or fails.
        with pytest.raises(ValueError, match="time span"):
            _systemd_seconds(span)


# systemd.time(7) time span units, in seconds.
SYSTEMD_UNITS = {"us": 1e-6, "usec": 1e-6, "ms": 1e-3, "msec": 1e-3,
                 "s": 1.0, "sec": 1.0, "second": 1.0, "seconds": 1.0,
                 "m": 60.0, "min": 60.0, "minute": 60.0, "minutes": 60.0,
                 "h": 3600.0, "hr": 3600.0, "hour": 3600.0, "hours": 3600.0}


def _systemd_seconds(span: str) -> float:
    """A systemd time span in seconds: a bare number is seconds (systemd.time(7))."""
    span = span.strip()
    if span == "infinity":
        return float("inf")
    if re.fullmatch(r"\d+(?:\.\d+)?", span):
        return float(span)
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+)\s*", span)
    if (not parts or "".join(f"{n}{u}" for n, u in parts) != re.sub(r"\s+", "", span)
            or any(u not in SYSTEMD_UNITS for _, u in parts)):
        raise ValueError(f"not a systemd time span: {span!r}")
    return sum(float(n) * SYSTEMD_UNITS[u] for n, u in parts)


ADECWATTS_VAR = "MONITORING_ADECWATTS_CONFIG"
TOML = '[device]\nport = "/dev/serial/by-id/usb-Silicon_Labs_CP2102-if00-port0"\n'
ENDPOINTS = {"MONITORING_CONTROL_ADDR": "127.0.0.1:9100", "MONITORING_DATA_ADDR": "127.0.0.1:9101"}
NEW_ENDPOINTS = ["MONITORING_CONTROL_ADDR=127.0.0.1:9100", "MONITORING_DATA_ADDR=127.0.0.1:9101"]
# The file an earlier install left, a TOML line added by hand (quoted, with a
# space) and another setting.
EARLIER = ("# Written by install.sh: the endpoints of monitoring-service.service.\n"
           "MONITORING_CONTROL_ADDR=0.0.0.0:7000\nMONITORING_DATA_ADDR=0.0.0.0:7001\n"
           'MONITORING_ADECWATTS_CONFIG="/etc/mv2 bench.toml"\nOTHER_SETTING=1\n')
EARLIER_LINE = 'MONITORING_ADECWATTS_CONFIG="/etc/mv2 bench.toml"'
# Several lines: the last one is the effective one; commented lines are no lines.
SEVERAL = ("MONITORING_ADECWATTS_CONFIG=/etc/a.toml\nMONITORING_DATA_ADDR=0.0.0.0:7001\n"
           "MONITORING_ADECWATTS_CONFIG=/etc/b.toml\n#MONITORING_ADECWATTS_CONFIG=/etc/c.toml\n"
           "# MONITORING_ADECWATTS_CONFIG=/etc/d.toml\n")


def _env_settings(text: str) -> list[str]:
    """An environment file's settings: its lines but the blank and comment ones."""
    return [line for line in text.splitlines() if line.strip() and not line.startswith("#")]


@dataclass
class TcpRun:
    """What install.sh's main did, as :meth:`TestAdecwattsConfig._main` ran it."""

    result: subprocess.CompletedProcess
    calls: list[list[str]]       # each stubbed call's argv, in order
    env_file: Path               # the TCP unit's environment file
    seen: Path                   # that file as systemctl saw it at each (re)start
    install_dir_before: list[str]
    install_dir: Path

    def install_dir_now(self) -> list[str]:
        return sorted(str(path) for path in self.install_dir.rglob("*"))


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestAdecwattsConfig:
    """MONITORING_ADECWATTS_CONFIG: the TCP unit's Adecwatts TOML, set and kept (ADR 0021 s6, s7).

    The service refuses adecwatts starts while the variable is unset
    (service/server.py). install_tcp_service rewrote
    /etc/default/monitoring-service with the endpoints only, so a line added by
    hand was lost at every --tcp-service reinstall. Decided (maintainer),
    checked by resolve_adecwatts_config after parse_args and
    resolve_drivers, before require_root and any change:
    - given, not empty: refused without --tcp-service (TCP_SERVICE=1), without
      adecwatts in DRIVERS, unless a readable regular file, or with a newline or
      a backslash (the EnvironmentFile syntax would alter it); a relative path
      is made absolute against the directory install.sh started in; written as
      ``MONITORING_ADECWATTS_CONFIG=<absolute path>``, the only such line;
    - set but empty: refused without --tcp-service; with it, any DRIVERS, the
      line goes (how a node leaves the MV2);
    - unset: the file's last line starting ``MONITORING_ADECWATTS_CONFIG=`` is
      kept verbatim (a commented one is no line); none without one.
    The endpoints and the comment as before; other lines of the old file go.
    """

    @staticmethod
    def _stubs(tmp_path: Path, log: Path, seen: Path, env_file: Path) -> str:
        """Stubs for what install.sh's main runs that would change the host.

        Each appends its name and its arguments (``printf %q``) to ``log``, even
        when called inside a command substitution or with its output discarded,
        where a ``+ cmd`` trace would not show. ``cp`` and ``mv`` also act when
        their destination is under ``tmp_path``. ``systemctl`` appends the TCP
        unit's environment file, as it is then, to ``seen`` each time it
        (re)starts a unit.
        """
        q = shlex.quote
        record = ('_record() { local arg; { printf %s "$1"; shift; '
                  'for arg in "$@"; do printf " %q" "$arg"; done; echo; } >> ' + q(str(log)) + "; }")
        return "\n".join([
            record,
            *[f'{name}() {{ _record {name} "$@"; }}' for name in (
                "git", "uv", "ensure_swig", "install_cli", "install_testptp", "install_service",
                "install_ptp_client_services", "runuser", "curl", "apt-get", "ln")],
            *[f'{name}() {{ _record {name} "$@"; case "${{!#}}" in {q(str(tmp_path))}/*) '
              f'command {name} "$@" ;; esac; }}' for name in ("cp", "mv")],
            'systemctl() { _record systemctl "$@"; case " $* " in '
            '*" restart "*|*" start "*|*" --now "*|*" reload-or-restart "*|*" try-restart "*) '
            f'{{ echo "== systemctl $*"; cat {q(str(env_file))} 2>/dev/null || true; }} >> {q(str(seen))} ;; '
            "esac; }",
        ])

    def _main(self, tmp_path: Path, args=(), env=None, *, earlier=None, cwd=None,
              root=True, install_dir: Path | None = None) -> TcpRun:
        """install.sh's main ``args``, ``env`` its only variables (INSTALL_SERVICES=0 unless given).

        The TCP unit's file and its environment file are under ``tmp_path``,
        the latter holding ``earlier`` (None: no file); the install directory
        ``install_dir`` (``tmp_path/opt`` by default, as given) exists. ``root``
        False: require_root refuses as it does for another user. Bounded
        (:func:`call`).
        """
        log, seen = tmp_path / "calls.log", tmp_path / "seen"
        install_dir = tmp_path / "opt" if install_dir is None else install_dir
        install_dir.mkdir(exist_ok=True)
        unit = tmp_path / "monitoring-service.service"
        unit.write_text("[Unit]\n")
        env_file = tmp_path / "default" / "monitoring-service"
        env_file.parent.mkdir(exist_ok=True)
        if earlier is not None:
            env_file.write_text(earlier)
        before = sorted(str(path) for path in install_dir.rglob("*"))
        refuse = 'require_root() { echo "[ERROR] This script must be run as root (sudo)." >&2; exit 1; }'
        result, _ = call("\n".join([
            self._stubs(tmp_path, log, seen, env_file),
            "require_root() { :; }" if root else refuse,
            f"INSTALL_DIR={shlex.quote(str(install_dir))}",
            f"TCP_SERVICE_SRC={shlex.quote(str(unit))}",
            f"TCP_SERVICE_ENV={shlex.quote(str(env_file))}",
            f"main {shlex.join(args)}"]), {"INSTALL_SERVICES": "0", **(env or {})}, cwd=cwd)
        calls = ([shlex.split(line) for line in log.read_text().splitlines()]
                 if log.exists() else [])
        return TcpRun(result, calls, env_file, seen, before, install_dir)

    @staticmethod
    def _installed(run: TcpRun) -> list[str]:
        """The TCP unit installed as before, its file complete when it restarted; its settings."""
        assert run.result.returncode == 0, run.result.stderr
        systemctl = [call[1:] for call in run.calls if call[0] == "systemctl"]
        assert ["enable", "monitoring-service.service"] in systemctl, run.calls
        assert ["restart", "monitoring-service.service"] in systemctl, run.calls
        assert ["cp", str(run.env_file.parent.parent / "monitoring-service.service"),
                "/etc/systemd/system/monitoring-service.service"] in run.calls, run.calls
        # systemd reads the file when it (re)starts the unit: the final content
        # is in place by then (the kept or given line included).
        text = run.env_file.read_text()
        assert run.seen.read_text() == "== systemctl restart monitoring-service.service\n" + text
        # The comment as before, first, then settings only: no other comment
        # (an earlier file's commented lines are not kept as such either) and
        # no blank line.
        lines = text.splitlines()
        assert lines[0] == "# Written by install.sh: the endpoints of monitoring-service.service."
        assert lines[1:] == _env_settings(text), text
        return _env_settings(text)

    @staticmethod
    def _refused(run: TcpRun, earlier) -> None:
        """Refused naming the variable, before require_root and before any change."""
        assert run.result.returncode == 1, run.result.stdout + run.result.stderr
        errors = [line for line in run.result.stderr.splitlines() if line.startswith("[ERROR]")]
        assert any(ADECWATTS_VAR in line for line in errors), run.result.stderr
        assert "must be run as root" not in run.result.stderr
        assert run.calls == []
        assert (run.env_file.read_text() if run.env_file.exists() else None) == earlier
        assert run.install_dir_now() == run.install_dir_before

    def test_the_call_log_sees_calls_a_trace_would_miss(self, tmp_path):
        # The control of the "no call" checks below: a stub called inside a
        # command substitution, or with its output discarded, is still logged,
        # its arguments' boundaries kept; a cp out of tmp_path does nothing.
        log, seen, env_file = tmp_path / "calls.log", tmp_path / "seen", tmp_path / "env"
        source = tmp_path / "source"
        source.write_text("copied\n")
        outside = "/etc/monitoring-test-a-copy-never-made"
        result, commands = call("\n".join([
            self._stubs(tmp_path, log, seen, env_file),
            'x="$(systemctl restart a.service)"', "git clone 'u v' d >/dev/null 2>&1",
            f"cp {source} {shlex.quote(str(tmp_path / 'copied'))}",
            f"cp {source} {outside} >/dev/null"]))
        assert result.returncode == 0, result.stderr
        assert commands == []
        assert [shlex.split(line) for line in log.read_text().splitlines()] == [
            ["systemctl", "restart", "a.service"], ["git", "clone", "u v", "d"],
            ["cp", str(source), str(tmp_path / "copied")], ["cp", str(source), outside]]
        assert (tmp_path / "copied").read_text() == "copied\n"
        assert not Path(outside).exists()

    @staticmethod
    def _value(tmp_path: Path, kind: str) -> str:
        files = tmp_path / "files"
        files.mkdir(exist_ok=True)
        if kind == "empty":
            return ""
        if kind == "missing":
            return str(files / "missing.toml")
        if kind == "directory":
            (files / "bench.d").mkdir()
            return str(files / "bench.d")
        if kind == "relative-to-install-dir":
            # Exists in the install directory (where setup_python_env changes
            # to), not in the one install.sh started in.
            (tmp_path / "opt").mkdir(exist_ok=True)
            (tmp_path / "opt" / "bench.toml").write_text(TOML)
            return "bench.toml"
        name = {"file": "bench.toml", "newline": "mv2\nbench.toml",
                "backslash": "mv2\\bench.toml"}[kind]
        # A readable file even with a newline or a backslash in its name: only
        # the character is refused then.
        (files / name).write_text(TOML)
        return str(files / name)

    REFUSED = [
        ("file", [], {"DRIVERS": "adecwatts"}),
        ("file", [], {"DRIVERS": "adecwatts", "TCP_SERVICE": "0"}),
        ("file", ["--tcp-service"], {}),
        ("file", ["--tcp-service"], {"DRIVERS": "ppk2"}),
        ("file", [], {"TCP_SERVICE": "1", "DRIVERS": "ppk2,picoscope"}),
        ("missing", ["--tcp-service"], {"DRIVERS": "adecwatts"}),
        ("directory", ["--tcp-service"], {"DRIVERS": "adecwatts"}),
        ("newline", ["--tcp-service"], {"DRIVERS": "adecwatts"}),
        ("backslash", [], {"TCP_SERVICE": "1", "DRIVERS": "ppk2,adecwatts"}),
        ("relative-to-install-dir", ["--tcp-service"], {"DRIVERS": "adecwatts"}),
        ("empty", [], {}),
        ("empty", [], {"DRIVERS": "adecwatts"}),
        ("empty", [], {"DRIVERS": "adecwatts", "TCP_SERVICE": "0"}),
        # Neither 0 nor 1: no unit either (only 1 installs it), as
        # TestMcp39fConfig.NO_UNIT has it for the MCP39F.
        ("file", [], {"DRIVERS": "adecwatts", "TCP_SERVICE": "true"}),
        ("empty", [], {"DRIVERS": "adecwatts", "TCP_SERVICE": "true"}),
    ]
    REFUSED_IDS = ["no-tcp-service", "tcp-service-0", "drivers-unset", "ppk2", "ppk2-picoscope",
                   "missing", "directory", "newline", "backslash", "relative-to-install-dir",
                   "empty-no-tcp-service", "empty-adecwatts-no-tcp-service", "empty-tcp-service-0",
                   "tcp-service-true", "empty-tcp-service-true"]

    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    @pytest.mark.parametrize(("kind", "args", "env"), REFUSED, ids=REFUSED_IDS)
    def test_a_value_it_cannot_use_is_refused_before_any_change(self, tmp_path, kind, args, env,
                                                                 root):
        # non-root: refused for the value, not for root (checked before
        # require_root); root: still before any change. The earlier file stays
        # as it was.
        start = tmp_path / "start"
        start.mkdir()
        value = self._value(tmp_path, kind)
        run = self._main(tmp_path, args, {**env, **ENDPOINTS, ADECWATTS_VAR: value},
                         earlier=EARLIER, cwd=start, root=root)
        self._refused(run, EARLIER)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of mode 000")
    @pytest.mark.parametrize("root", [True, False], ids=["root", "non-root"])
    def test_an_unreadable_toml_is_refused_before_any_change(self, tmp_path, root):
        toml = tmp_path / "bench.toml"
        toml.write_text(TOML)
        toml.chmod(0)
        run = self._main(tmp_path, ["--tcp-service"],
                         {"DRIVERS": "adecwatts", ADECWATTS_VAR: str(toml)}, root=root)
        self._refused(run, None)

    @pytest.mark.parametrize(("args", "env", "first"), [
        (["--bogus"], {"DRIVERS": "adecwatts"}, "[ERROR] Unknown option: --bogus"),
        (["--ptp"], {"DRIVERS": "adecwatts"}, "[ERROR] --ptp needs a value."),
        (["--tcp-service"], {"DRIVERS": "ppk3"}, "[ERROR] Unknown driver 'ppk3'"),
    ], ids=["unknown-option", "missing-value", "unknown-driver"])
    def test_the_options_and_drivers_are_checked_first(self, tmp_path, args, env, first):
        # After parse_args and resolve_drivers: their refusals come first.
        run = self._main(tmp_path, args, {**env, ADECWATTS_VAR: str(tmp_path / "missing.toml")},
                         earlier=EARLIER)
        assert run.result.returncode == 1
        assert run.result.stderr.startswith(first), run.result.stderr
        errors = [line for line in run.result.stderr.splitlines() if line.startswith("[ERROR]")]
        assert not [line for line in errors if ADECWATTS_VAR in line], run.result.stderr
        assert run.calls == []
        assert run.env_file.read_text() == EARLIER

    @pytest.mark.parametrize("earlier", [None, EARLIER, SEVERAL],
                             ids=["no-file", "a-line-kept-before", "several-lines"])
    @pytest.mark.parametrize(("args", "env"), [
        (["--tcp-service"], {"DRIVERS": "adecwatts"}),
        (["--tcp-service"], {"DRIVERS": "ppk2,adecwatts"}),
        ([], {"TCP_SERVICE": "1", "DRIVERS": "adecwatts,picoscope"}),
    ], ids=["flag-alone", "flag-beside-ppk2", "env-before-picoscope"])
    def test_a_toml_given_is_written_in_place_of_any_earlier_line(self, tmp_path, args, env,
                                                                  earlier):
        # A space in its path: one value for systemd, written as it is.
        toml = tmp_path / "my mv2" / "bench.toml"
        toml.parent.mkdir()
        toml.write_text(TOML)
        run = self._main(tmp_path, args, {**env, **ENDPOINTS, ADECWATTS_VAR: str(toml)},
                         earlier=earlier)
        assert sorted(self._installed(run)) == sorted([*NEW_ENDPOINTS, f"{ADECWATTS_VAR}={toml}"])

    @pytest.mark.parametrize("relative", ["bench.toml", "conf/bench.toml"])
    def test_a_relative_toml_is_made_absolute_against_the_start_directory(self, tmp_path,
                                                                         relative):
        start = tmp_path / "start"
        (start / relative).parent.mkdir(parents=True, exist_ok=True)
        (start / relative).write_text(TOML)
        # The same name in the install directory, where setup_python_env
        # changes to: not the one meant.
        (tmp_path / "opt" / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "opt" / relative).write_text("# another\n")
        run = self._main(tmp_path, ["--tcp-service"], {"DRIVERS": "adecwatts", ADECWATTS_VAR: relative},
                         earlier=EARLIER, cwd=start)
        assert self._installed(run) == [f"{ADECWATTS_VAR}={start.resolve()}/{relative}"]

    @pytest.mark.parametrize("directory", ["start\\dir", "start\ndir"], ids=["backslash", "newline"])
    def test_a_relative_toml_is_checked_once_made_absolute(self, tmp_path, directory):
        # Made absolute first, then checked (maintainer): from a
        # start directory whose name holds a backslash or a newline, the path
        # written would be altered by the environment file (or split over two
        # lines), as when given absolute ("backslash" and "newline" above).
        start = tmp_path / directory
        start.mkdir()
        (start / "bench.toml").write_text(TOML)
        run = self._main(tmp_path, ["--tcp-service"],
                         {"DRIVERS": "adecwatts", ADECWATTS_VAR: "bench.toml"},
                         earlier=EARLIER, cwd=start)
        self._refused(run, EARLIER)

    @pytest.mark.parametrize("given", ["absolute", "relative"])
    def test_a_toml_through_a_symlink_is_written_as_given(self, tmp_path, given):
        # The path given (made absolute when relative), not where its links
        # lead: the service then follows the link, so re-pointing it switches
        # the TOML without a reinstall.
        start = tmp_path / "start"
        (tmp_path / "benches").mkdir()
        (tmp_path / "benches" / "a.toml").write_text(TOML)
        start.mkdir()
        (start / "mv2.toml").symlink_to(tmp_path / "benches" / "a.toml")
        (start / "current").symlink_to(tmp_path / "benches")
        value = str(start / "mv2.toml") if given == "absolute" else "current/a.toml"
        run = self._main(tmp_path, ["--tcp-service"], {"DRIVERS": "adecwatts", ADECWATTS_VAR: value},
                         earlier=EARLIER, cwd=start)
        expected = value if given == "absolute" else f"{start.resolve()}/current/a.toml"
        assert self._installed(run) == [f"{ADECWATTS_VAR}={expected}"]

    @pytest.mark.parametrize("relative", ["bench.toml", "conf/bench.toml"])
    def test_a_start_directory_reached_through_a_symlink_is_not_resolved(self, tmp_path,
                                                                        relative):
        # A root shell that changed to a linked directory hands its logical PWD
        # on: the path is made absolute against it, as given, not against the
        # directory the link leads to (pwd -P, realpath -s). The MCP39F's twin:
        # TestMcp39fConfig.
        real = tmp_path / "real"
        (real / relative).parent.mkdir(parents=True)
        (real / relative).write_text(TOML)
        linked = tmp_path / "linked"
        linked.symlink_to(real)
        run = self._main(tmp_path, ["--tcp-service"],
                         {"DRIVERS": "adecwatts", ADECWATTS_VAR: relative, "PWD": str(linked)},
                         earlier=EARLIER, cwd=linked)
        assert self._installed(run) == [f"{ADECWATTS_VAR}={linked}/{relative}"]

    @pytest.mark.parametrize("earlier", [None, EARLIER, SEVERAL],
                             ids=["no-file", "a-line-kept-before", "several-lines"])
    @pytest.mark.parametrize("env", [
        {}, {"DRIVERS": "picoscope"}, {"DRIVERS": "adecwatts"}, {"DRIVERS": "ppk2,adecwatts"},
        {"TCP_SERVICE": "1"},
    ], ids=["drivers-unset", "picoscope", "adecwatts", "ppk2-adecwatts", "env-tcp-service"])
    def test_an_empty_toml_with_the_tcp_unit_removes_the_line(self, tmp_path, env, earlier):
        # How a node leaves the MV2: whatever DRIVERS, no line left.
        args = [] if env.get("TCP_SERVICE") == "1" else ["--tcp-service"]
        run = self._main(tmp_path, args, {**env, **ENDPOINTS, ADECWATTS_VAR: ""}, earlier=earlier)
        assert sorted(self._installed(run)) == sorted(NEW_ENDPOINTS)

    KEPT = [
        (EARLIER, EARLIER_LINE),
        ("MONITORING_ADECWATTS_CONFIG='/etc/mv2/bench.toml'\n",
         "MONITORING_ADECWATTS_CONFIG='/etc/mv2/bench.toml'"),
        (SEVERAL, "MONITORING_ADECWATTS_CONFIG=/etc/b.toml"),
        # The last line without its newline.
        ("MONITORING_CONTROL_ADDR=0.0.0.0:7000\nMONITORING_ADECWATTS_CONFIG=/etc/e.toml",
         "MONITORING_ADECWATTS_CONFIG=/etc/e.toml"),
    ]
    KEPT_IDS = ["quoted-with-a-space", "single-quoted", "last-of-several", "no-final-newline"]

    @pytest.mark.parametrize("env", [
        {"DRIVERS": "adecwatts"}, {}, {"DRIVERS": "ppk2,picoscope"},
    ], ids=["adecwatts", "drivers-unset", "without-adecwatts"])
    @pytest.mark.parametrize(("earlier", "kept"), KEPT, ids=KEPT_IDS)
    def test_unset_the_earlier_line_is_kept_verbatim(self, tmp_path, env, earlier, kept):
        # A reinstall or an update: the line stays, beside the endpoints given
        # now (those of the old file and its other lines go).
        run = self._main(tmp_path, ["--tcp-service"], {**env, **ENDPOINTS}, earlier=earlier)
        assert sorted(self._installed(run)) == sorted([*NEW_ENDPOINTS, kept])

    @pytest.mark.parametrize(("earlier", "kept"), KEPT[:1], ids=KEPT_IDS[:1])
    def test_unset_the_line_is_kept_with_the_default_endpoints(self, tmp_path, earlier, kept):
        run = self._main(tmp_path, ["--tcp-service"], {"DRIVERS": "adecwatts"}, earlier=earlier)
        assert self._installed(run) == [kept]

    @pytest.mark.parametrize("earlier", [
        None, "", "MONITORING_CONTROL_ADDR=0.0.0.0:7000\nMONITORING_DATA_ADDR=0.0.0.0:7001\n",
        "#MONITORING_ADECWATTS_CONFIG=/etc/c.toml\n# MONITORING_ADECWATTS_CONFIG=/etc/d.toml\n",
        "MONITORING_ADECWATTS_CONFIG_OLD=/etc/f.toml\nMONITORING_ADECWATTS_CONFIGS=/etc/g.toml\n",
    ], ids=["no-file", "empty-file", "endpoints-only", "commented-only", "other-names"])
    def test_unset_without_an_earlier_line_none_is_written(self, tmp_path, earlier):
        run = self._main(tmp_path, ["--tcp-service"], {"DRIVERS": "adecwatts", **ENDPOINTS},
                         earlier=earlier)
        assert sorted(self._installed(run)) == sorted(NEW_ENDPOINTS)

    def test_unset_without_the_tcp_unit_the_file_is_left_as_it_is(self, tmp_path):
        run = self._main(tmp_path, [], {"DRIVERS": "adecwatts", **ENDPOINTS}, earlier=EARLIER)
        assert run.result.returncode == 0, run.result.stderr
        assert run.env_file.read_text() == EARLIER
        assert not [call for call in run.calls if call[0] == "systemctl"]

    def test_the_header_documents_it(self):
        # An entry of the header's variables, as TCP_SERVICE's.
        entries = [line for line in INSTALL_SH.read_text().splitlines()
                   if line.startswith(f"#   {ADECWATTS_VAR}")]
        assert entries, f"no '#   {ADECWATTS_VAR}' entry in the header"


MCP39F_VAR = "MONITORING_MCP39F_CONFIG"
MCP39F_TOML = ('[[device]]\nname = "bench"\n'
               'port = "/dev/serial/by-id/usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00"\n'
               'model = "MCP39F511N"\n')
# The first line of the TCP unit's environment file, as install.sh writes it.
ENV_FILE_COMMENT = "# Written by install.sh: the endpoints of monitoring-service.service."
# install.sh's refusals of MONITORING_MCP39F_CONFIG, each a whole line (ADR 0023,
# under ADR 0021 A1's rules): given without the TCP unit; given
# without mcp39f in DRIVERS (DRIVERS as install.sh holds it, ppk2 by default);
# a newline or a backslash (the unit's environment file named); not a readable
# regular file (its path, made absolute).
MCP39F_NO_UNIT = f"[ERROR] {MCP39F_VAR} applies to the TCP service only (--tcp-service)."
MCP39F_NO_DRIVER = f"[ERROR] {MCP39F_VAR} applies with the mcp39f driver only (DRIVERS={{}})."
MCP39F_CHARACTER = (f"[ERROR] {MCP39F_VAR} cannot hold a newline or a backslash "
                    "({} would alter it).")
MCP39F_UNREADABLE = (f"[ERROR] {MCP39F_VAR}={{}}: not a readable file (the MCP39F511N's TOML, "
                     "see mcp39f/examples).")
# The MV2's, unchanged (ADR 0021 A1), and checked before the MCP39F's.
MV2_NO_UNIT = f"[ERROR] {ADECWATTS_VAR} applies to the TCP service only (--tcp-service)."
MV2_NO_DRIVER = f"[ERROR] {ADECWATTS_VAR} applies with the adecwatts driver only (DRIVERS={{}})."
MV2_CHARACTER = (f"[ERROR] {ADECWATTS_VAR} cannot hold a newline or a backslash "
                 "({} would alter it).")
MV2_UNREADABLE = (f"[ERROR] {ADECWATTS_VAR}={{}}: not a readable file (the Adecwatts MV2's TOML, "
                  "see adecwatts/examples).")
# An earlier install's MCP39F line (single-quoted), in a file of its own (the
# endpoints and another setting beside it), or before the MV2's line (a file
# edited by hand: the new file's order is install.sh's own).
MCP39F_LINE = "MONITORING_MCP39F_CONFIG='/etc/mcp39f/bench.toml'"
EARLIER_MCP39F = (f"{ENV_FILE_COMMENT}\nMONITORING_CONTROL_ADDR=0.0.0.0:7000\n"
                  f"MONITORING_DATA_ADDR=0.0.0.0:7001\n{MCP39F_LINE}\nOTHER_SETTING=1\n")
EARLIER_BOTH = (f"{ENV_FILE_COMMENT}\nMONITORING_CONTROL_ADDR=0.0.0.0:7000\n"
                f"MONITORING_DATA_ADDR=0.0.0.0:7001\n{MCP39F_LINE}\n{EARLIER_LINE}\nOTHER_SETTING=1\n")
# Several MCP39F lines: the last one is the effective one. After it, none of
# them: commented, indented (a space, a tab), look-alike names, the MV2's line
# (kept as the MV2's).
SEVERAL_MV2_LINE = "MONITORING_ADECWATTS_CONFIG=/etc/mv2.toml"
MCP39F_SEVERAL = (
    "MONITORING_MCP39F_CONFIG=/etc/a.toml\nMONITORING_DATA_ADDR=0.0.0.0:7001\n"
    "MONITORING_MCP39F_CONFIG=/etc/b.toml\n#MONITORING_MCP39F_CONFIG=/etc/c.toml\n"
    "# MONITORING_MCP39F_CONFIG=/etc/d.toml\n  MONITORING_MCP39F_CONFIG=/etc/i.toml\n"
    "\tMONITORING_MCP39F_CONFIG=/etc/t.toml\nMONITORING_MCP39F_CONFIG_OLD=/etc/f.toml\n"
    "XMONITORING_MCP39F_CONFIG=/etc/x.toml\n" + SEVERAL_MV2_LINE + "\n")
SEVERAL_LAST = "MONITORING_MCP39F_CONFIG=/etc/b.toml"
ROOT_IDS = ["root", "non-root"]


def _tcp_main(tmp_path: Path, args=(), env=None, **kwargs) -> TcpRun:
    """install.sh's main as :meth:`TestAdecwattsConfig._main` runs it: ``env`` its only
    variables (INSTALL_SERVICES=0 unless given), every call that would change the host
    logged (its control: TestAdecwattsConfig.test_the_call_log_sees_calls_a_trace_would_miss),
    the TCP unit's files under ``tmp_path``, bounded."""
    return TestAdecwattsConfig()._main(tmp_path, args, env, **kwargs)


def _start(tmp_path: Path, name: str = "start") -> Path:
    """The directory install.sh starts in (not its install directory)."""
    start = tmp_path / name
    start.mkdir()
    return start


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestMcp39fConfig:
    """MONITORING_MCP39F_CONFIG: the TCP unit's MCP39F511N TOML, set and kept (ADR 0023).

    The service reads it at start-up and refuses an mcp39f start without it.
    install.sh rewrote the unit's environment file without it at every
    --tcp-service install (and warned). It now manages the line as it does
    MONITORING_ADECWATTS_CONFIG's (ADR 0021 A1, TestAdecwattsConfig), checked
    after parse_args, resolve_drivers and the MV2's variable, before
    require_root and any change:
    - given, even empty, without --tcp-service (TCP_SERVICE=1): refused;
    - with the unit, set but empty: the line removed, whatever DRIVERS;
      non-empty: refused without mcp39f in DRIVERS; made absolute against the
      start directory, then refused with a newline or a backslash, or unless a
      readable regular file; written as ``MONITORING_MCP39F_CONFIG=<path>``, the
      only such line, the path as given (never resolved);
    - unset: the earlier file's last line starting ``MONITORING_MCP39F_CONFIG=``
      kept verbatim, whatever DRIVERS; none without such a line.
    Each records driver's line is set, kept or removed on its own; the file
    holds its comment, the endpoints given, the MV2's line, then the MCP39F's,
    nothing else. Only the records drivers' variables are managed. A refusal's
    stderr is its one line. Each test runs a copy of install.sh, every call
    that would change the host stubbed.
    """

    @pytest.fixture(autouse=True)
    def copied_installer(self, tmp_path, monkeypatch):
        copied = tmp_path / "install.sh"
        shutil.copyfile(INSTALL_SH, copied)
        monkeypatch.setitem(globals(), "INSTALL_SH", copied)

    @staticmethod
    def _refused(run: TcpRun, earlier, error: str) -> None:
        """Refused with ``error``, stderr's only line: before require_root (which, as
        another user, prints its own) and before any change (no stub call; the earlier
        file and the install directory as they were)."""
        assert run.result.returncode == 1, run.result.stdout + run.result.stderr
        assert run.result.stderr.splitlines() == [error], run.result.stderr
        assert run.calls == []
        assert (run.env_file.read_text() if run.env_file.exists() else None) == earlier
        assert run.install_dir_now() == run.install_dir_before

    @staticmethod
    def _installed(run: TcpRun) -> list[str]:
        """:meth:`TestAdecwattsConfig._installed` (the unit installed, its file complete
        when it restarted, the comment first, settings only), no MCP39F warning; the
        settings, in order."""
        settings = TestAdecwattsConfig._installed(run)
        assert _mcp39f_warnings(run) == [], run.result.stdout + run.result.stderr
        return settings

    @staticmethod
    def _value(tmp_path: Path, kind: str, start: Path | None = None, owner: str = "mcp39f") -> str:
        """A value of the variable, of ``kind``; its files under ``tmp_path/<owner>-files``
        (the start directory ``start`` for a relative one)."""
        files = tmp_path / f"{owner}-files"
        files.mkdir(exist_ok=True)
        toml = MCP39F_TOML if owner == "mcp39f" else TOML
        if kind == "empty":
            return ""
        if kind == "missing":
            return str(files / "missing.toml")
        if kind == "directory":
            (files / "bench.d").mkdir()
            return str(files / "bench.d")
        if kind == "directory-with-a-space":
            (files / "my bench.d").mkdir()
            return str(files / "my bench.d")
        if kind == "dangling-link":
            (files / "gone.toml").symlink_to(files / "nowhere.toml")
            return str(files / "gone.toml")
        if kind == "character-device":
            # Readable, and no regular file.
            return "/dev/null"
        if kind in ("relative", "relative-missing", "relative-to-install-dir"):
            assert start is not None
            if kind == "relative":
                (start / f"{owner}.toml").write_text(toml)
            elif kind == "relative-to-install-dir":
                # Exists in the install directory (where setup_python_env changes
                # to), not in the one install.sh started in.
                (tmp_path / "opt").mkdir(exist_ok=True)
                (tmp_path / "opt" / f"{owner}.toml").write_text(toml)
            return f"{owner}.toml"
        name = {"file": "bench.toml", "newline": "mcp\nbench.toml", "backslash": "mcp\\bench.toml"}[kind]
        # A readable file even with a newline or a backslash in its name: only
        # the character is refused then.
        (files / name).write_text(toml)
        return str(files / name)

    # Without the unit: no --tcp-service, TCP_SERVICE 0, set but empty, or any
    # other value but 1 (true: main installs the unit for 1 only, its control in
    # test_unset_without_the_tcp_unit_nothing_changes).
    NO_UNIT = [([], {}), ([], {"TCP_SERVICE": "0"}), ([], {"TCP_SERVICE": ""}),
               ([], {"TCP_SERVICE": "true"})]
    NO_UNIT_IDS = ["no-flag", "tcp-service-0", "tcp-service-empty", "tcp-service-true"]
    UNIT = [(["--tcp-service"], {}), ([], {"TCP_SERVICE": "1"})]
    UNIT_IDS = ["flag", "variable"]

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("kind", ["file", "empty", "relative", "missing", "backslash",
                                      "directory"])
    @pytest.mark.parametrize(("args", "env"), NO_UNIT, ids=NO_UNIT_IDS)
    def test_given_without_the_unit_is_refused(self, tmp_path, args, env, kind, root):
        # Whatever its value, empty included: only the unit's file reads it.
        start = _start(tmp_path)
        value = self._value(tmp_path, kind, start)
        run = _tcp_main(tmp_path, args, {**env, "DRIVERS": "mcp39f", **ENDPOINTS, MCP39F_VAR: value},
                        earlier=EARLIER_BOTH, cwd=start, root=root)
        self._refused(run, EARLIER_BOTH, MCP39F_NO_UNIT)

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("kind", ["file", "empty"])
    @pytest.mark.parametrize("drivers", [None, "", "ppk2", "picoscope", "adecwatts,mcp39f",
                                         "mcp39f,ppk2"],
                             ids=["drivers-unset", "drivers-empty", "ppk2", "picoscope",
                                  "adecwatts-mcp39f", "mcp39f-ppk2"])
    def test_given_without_the_unit_is_refused_whatever_drivers(self, tmp_path, drivers, kind,
                                                                 root):
        env = {MCP39F_VAR: self._value(tmp_path, kind)}
        if drivers is not None:
            env["DRIVERS"] = drivers
        run = _tcp_main(tmp_path, [], env, earlier=None, root=root)
        self._refused(run, None, MCP39F_NO_UNIT)

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("kind", ["file", "relative"])
    @pytest.mark.parametrize(("args", "env"), UNIT, ids=UNIT_IDS)
    @pytest.mark.parametrize(("drivers", "shown"), [
        (None, "ppk2"), ("", "ppk2"), ("ppk2", "ppk2"), ("adecwatts", "adecwatts"),
        ("ppk2,adecwatts", "ppk2,adecwatts"), ("picoscope,adecwatts,ppk2", "picoscope,adecwatts,ppk2"),
    ], ids=["default", "drivers-empty", "ppk2", "adecwatts", "ppk2-adecwatts", "three-others"])
    def test_a_value_without_the_mcp39f_driver_is_refused(self, tmp_path, drivers, shown, args,
                                                          env, kind, root):
        # A readable TOML: only the driver is missing.
        start = _start(tmp_path)
        env = {**env, **ENDPOINTS, MCP39F_VAR: self._value(tmp_path, kind, start)}
        if drivers is not None:
            env["DRIVERS"] = drivers
        run = _tcp_main(tmp_path, args, env, earlier=EARLIER_BOTH, cwd=start, root=root)
        self._refused(run, EARLIER_BOTH, MCP39F_NO_DRIVER.format(shown))

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("drivers", ["mcp39f", "ppk2,mcp39f,adecwatts"])
    @pytest.mark.parametrize("kind", ["newline", "backslash"])
    def test_a_newline_or_a_backslash_is_refused(self, tmp_path, kind, drivers, root):
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": drivers, **ENDPOINTS, MCP39F_VAR: self._value(tmp_path, kind)},
                        earlier=EARLIER_BOTH, root=root)
        self._refused(run, EARLIER_BOTH, MCP39F_CHARACTER.format(run.env_file))

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("directory", ["start\\dir", "start\ndir"], ids=["backslash", "newline"])
    def test_a_relative_value_is_checked_once_made_absolute(self, tmp_path, directory, root):
        # Made absolute first, then checked: from a start directory whose name
        # holds a backslash or a newline, the path written would be altered by
        # the environment file (or split over two lines).
        start = _start(tmp_path, directory)
        (start / "bench.toml").write_text(MCP39F_TOML)
        run = _tcp_main(tmp_path, ["--tcp-service"], {"DRIVERS": "mcp39f", MCP39F_VAR: "bench.toml"},
                        earlier=EARLIER_BOTH, cwd=start, root=root)
        self._refused(run, EARLIER_BOTH, MCP39F_CHARACTER.format(run.env_file))

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("relative", ["bench.toml\n", "conf/bench.toml\n"],
                             ids=["in-the-start-directory", "below-it"])
    def test_a_relative_value_ending_with_a_newline_is_refused(self, tmp_path, relative, root):
        # The newline at its very end, the one a command substitution drops
        # (as $(cd "$(dirname ...)" && pwd)/$(basename ...) would, making it
        # absolute): refused as anywhere else. Both names are readable files,
        # with and without the newline: only the character is refused.
        start = _start(tmp_path)
        (start / relative).parent.mkdir(exist_ok=True)
        (start / relative).write_text(MCP39F_TOML)
        (start / relative.rstrip("\n")).write_text(MCP39F_TOML)
        run = _tcp_main(tmp_path, ["--tcp-service"], {"DRIVERS": "mcp39f", MCP39F_VAR: relative},
                        earlier=EARLIER_BOTH, cwd=start, root=root)
        self._refused(run, EARLIER_BOTH, MCP39F_CHARACTER.format(run.env_file))

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("kind", ["missing", "relative-missing", "directory",
                                      "directory-with-a-space", "dangling-link", "character-device",
                                      "relative-to-install-dir"])
    def test_not_a_readable_file_is_refused_with_its_absolute_path(self, tmp_path, kind, root):
        start = _start(tmp_path)
        value = self._value(tmp_path, kind, start)
        shown = value if value.startswith("/") else f"{start.resolve()}/{value}"
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": "ppk2,mcp39f", **ENDPOINTS, MCP39F_VAR: value},
                        earlier=EARLIER_BOTH, cwd=start, root=root)
        self._refused(run, EARLIER_BOTH, MCP39F_UNREADABLE.format(shown))

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of mode 000")
    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    def test_an_unreadable_toml_is_refused(self, tmp_path, root):
        toml = tmp_path / "mcp39f.toml"
        toml.write_text(MCP39F_TOML)
        toml.chmod(0)
        run = _tcp_main(tmp_path, ["--tcp-service"], {"DRIVERS": "mcp39f", MCP39F_VAR: str(toml)},
                        root=root)
        self._refused(run, None, MCP39F_UNREADABLE.format(toml))

    @pytest.mark.parametrize("value", ["missing", "empty"])
    @pytest.mark.parametrize(("args", "env", "first"), [
        (["--bogus"], {"DRIVERS": "mcp39f"}, "[ERROR] Unknown option: --bogus"),
        (["--ptp"], {"DRIVERS": "mcp39f"}, "[ERROR] --ptp needs a value."),
        (["--tcp-service", "--archive"], {"DRIVERS": "mcp39f"}, "[ERROR] --archive needs a value."),
        (["--tcp-service"], {"DRIVERS": "mcp39f,ppk3"}, "[ERROR] Unknown driver 'ppk3'"),
        ([], {"DRIVERS": "MCP39F"}, "[ERROR] Unknown driver 'MCP39F'"),
    ], ids=["unknown-option", "missing-value", "missing-archive", "unknown-driver",
            "upper-case-driver"])
    def test_the_options_and_drivers_are_checked_first(self, tmp_path, args, env, first, value):
        # After parse_args and resolve_drivers: their refusals come first.
        given = "" if value == "empty" else str(tmp_path / "missing.toml")
        run = _tcp_main(tmp_path, args, {**env, MCP39F_VAR: given}, earlier=EARLIER_BOTH)
        assert run.result.returncode == 1
        assert run.result.stderr.startswith(first), run.result.stderr
        errors = [line for line in run.result.stderr.splitlines() if line.startswith("[ERROR]")]
        assert not [line for line in errors if MCP39F_VAR in line], run.result.stderr
        assert run.calls == []
        assert run.env_file.read_text() == EARLIER_BOTH

    # Both records drivers' variables given: (unit, DRIVERS, the MV2's value, the
    # MCP39F's value), then the one error expected. The MV2's is checked first:
    # when both are wrong, its error alone; either one wrong, that one's alone.
    ORDER = [
        (False, "adecwatts,mcp39f", "file", "file", "mv2-no-unit"),
        (False, "adecwatts,mcp39f", "empty", "file", "mv2-no-unit"),
        (False, "adecwatts,mcp39f", "file", "empty", "mv2-no-unit"),
        (False, "mcp39f,adecwatts", "empty", "empty", "mv2-no-unit"),
        (True, "ppk2", "file", "file", "mv2-no-driver"),
        (True, "mcp39f", "file", "missing", "mv2-no-driver"),
        (True, "adecwatts", "missing", "file", "mv2-unreadable"),
        (True, "mcp39f,adecwatts", "missing", "missing", "mv2-unreadable"),
        (True, "adecwatts,mcp39f", "backslash", "directory", "mv2-character"),
        (True, "mcp39f,adecwatts", "directory", "backslash", "mv2-unreadable"),
        # Only the MCP39F's wrong, the MV2's valid or empty.
        (True, "adecwatts", "file", "file", "mcp39f-no-driver"),
        (True, "adecwatts,mcp39f", "file", "missing", "mcp39f-unreadable"),
        (True, "mcp39f,adecwatts", "empty", "backslash", "mcp39f-character"),
        # Only the MV2's wrong, the MCP39F's valid or empty.
        (True, "mcp39f", "file", "file", "mv2-no-driver"),
        (True, "adecwatts,mcp39f", "missing", "empty", "mv2-unreadable"),
    ]
    ORDER_IDS = ["no-unit-both-files", "no-unit-mv2-empty", "no-unit-mcp39f-empty",
                 "no-unit-both-empty", "ppk2-both-files", "mcp39f-mv2-no-driver-mcp39f-missing",
                 "adecwatts-mv2-missing-mcp39f-no-driver", "both-missing", "mv2-backslash-first",
                 "mv2-directory-mcp39f-backslash", "mcp39f-alone-no-driver", "mcp39f-alone-missing",
                 "mcp39f-alone-backslash", "mv2-alone-no-driver", "mv2-alone-missing"]

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize(("unit", "drivers", "mv2", "mcp39f", "expected"), ORDER, ids=ORDER_IDS)
    def test_the_mv2_s_variable_is_checked_first(self, tmp_path, unit, drivers, mv2, mcp39f,
                                                 expected, root):
        mv2_value = self._value(tmp_path, mv2, owner="mv2")
        mcp39f_value = self._value(tmp_path, mcp39f)
        run = _tcp_main(tmp_path, ["--tcp-service"] if unit else [],
                        {"DRIVERS": drivers, **ENDPOINTS, ADECWATTS_VAR: mv2_value,
                         MCP39F_VAR: mcp39f_value}, earlier=EARLIER_BOTH, root=root)
        error = {"mv2-no-unit": MV2_NO_UNIT, "mv2-no-driver": MV2_NO_DRIVER.format(drivers),
                 "mv2-unreadable": MV2_UNREADABLE.format(mv2_value),
                 "mv2-character": MV2_CHARACTER.format(run.env_file),
                 "mcp39f-no-driver": MCP39F_NO_DRIVER.format(drivers),
                 "mcp39f-unreadable": MCP39F_UNREADABLE.format(mcp39f_value),
                 "mcp39f-character": MCP39F_CHARACTER.format(run.env_file)}[expected]
        self._refused(run, EARLIER_BOTH, error)

    @pytest.mark.parametrize("earlier", [None, EARLIER_MCP39F, MCP39F_SEVERAL, EARLIER_BOTH],
                             ids=["no-file", "a-line-kept-before", "several-lines", "both-lines"])
    @pytest.mark.parametrize(("args", "env"), [
        (["--tcp-service"], {"DRIVERS": "mcp39f"}),
        (["--tcp-service"], {"DRIVERS": "ppk2,mcp39f"}),
        ([], {"TCP_SERVICE": "1", "DRIVERS": "mcp39f,picoscope"}),
    ], ids=["flag-alone", "flag-beside-ppk2", "variable-before-picoscope"])
    def test_a_toml_given_is_written_in_place_of_any_earlier_line(self, tmp_path, args, env,
                                                                  earlier):
        # A space in its path: one value for systemd, written as it is. The
        # MV2's variable unset: its earlier line, if any, kept before it.
        toml = tmp_path / "my mcp39f" / "bench.toml"
        toml.parent.mkdir()
        toml.write_text(MCP39F_TOML)
        run = _tcp_main(tmp_path, args, {**env, **ENDPOINTS, MCP39F_VAR: str(toml)}, earlier=earlier)
        mv2 = {EARLIER_BOTH: [EARLIER_LINE], MCP39F_SEVERAL: [SEVERAL_MV2_LINE]}.get(earlier, [])
        assert self._installed(run) == [*NEW_ENDPOINTS, *mv2, f"{MCP39F_VAR}={toml}"]

    @pytest.mark.parametrize("relative", ["bench.toml", "conf/bench.toml"])
    def test_a_relative_toml_is_made_absolute_against_the_start_directory(self, tmp_path,
                                                                         relative):
        start = _start(tmp_path)
        (start / relative).parent.mkdir(parents=True, exist_ok=True)
        (start / relative).write_text(MCP39F_TOML)
        # The same name in the install directory, where setup_python_env
        # changes to: not the one meant.
        (tmp_path / "opt" / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "opt" / relative).write_text("# another\n")
        run = _tcp_main(tmp_path, ["--tcp-service"], {"DRIVERS": "mcp39f", MCP39F_VAR: relative},
                        earlier=EARLIER_MCP39F, cwd=start)
        assert self._installed(run) == [f"{MCP39F_VAR}={start.resolve()}/{relative}"]

    @pytest.mark.parametrize("given", ["absolute", "relative"])
    def test_a_toml_through_a_symlink_is_written_as_given(self, tmp_path, given):
        # The path given (made absolute when relative), not where its links
        # lead: re-pointing the link switches the TOML without a reinstall.
        start = _start(tmp_path)
        (tmp_path / "benches").mkdir()
        (tmp_path / "benches" / "a.toml").write_text(MCP39F_TOML)
        (start / "mcp39f.toml").symlink_to(tmp_path / "benches" / "a.toml")
        (start / "current").symlink_to(tmp_path / "benches")
        value = str(start / "mcp39f.toml") if given == "absolute" else "current/a.toml"
        run = _tcp_main(tmp_path, ["--tcp-service"], {"DRIVERS": "mcp39f", MCP39F_VAR: value},
                        earlier=EARLIER_MCP39F, cwd=start)
        expected = value if given == "absolute" else f"{start.resolve()}/current/a.toml"
        assert self._installed(run) == [f"{MCP39F_VAR}={expected}"]

    @pytest.mark.parametrize("relative", ["bench.toml", "conf/bench.toml"])
    def test_a_start_directory_reached_through_a_symlink_is_not_resolved(self, tmp_path,
                                                                        relative):
        # A root shell that changed to a linked directory hands its logical PWD
        # on: the path is made absolute against it, as given, not against the
        # directory the link leads to.
        real = _start(tmp_path, "real")
        (real / relative).parent.mkdir(parents=True, exist_ok=True)
        (real / relative).write_text(MCP39F_TOML)
        linked = tmp_path / "linked"
        linked.symlink_to(real)
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": "mcp39f", MCP39F_VAR: relative, "PWD": str(linked)},
                        earlier=EARLIER_MCP39F, cwd=linked)
        assert self._installed(run) == [f"{MCP39F_VAR}={linked}/{relative}"]

    @pytest.mark.parametrize("earlier", [None, EARLIER_MCP39F, MCP39F_SEVERAL],
                             ids=["no-file", "a-line-kept-before", "several-lines"])
    @pytest.mark.parametrize("env", [
        {}, {"DRIVERS": ""}, {"DRIVERS": "picoscope"}, {"DRIVERS": "adecwatts"},
        {"DRIVERS": "mcp39f"}, {"DRIVERS": "ppk2,mcp39f"}, {"TCP_SERVICE": "1"},
    ], ids=["drivers-unset", "drivers-empty", "picoscope", "adecwatts", "mcp39f", "ppk2-mcp39f",
            "env-tcp-service"])
    def test_an_empty_toml_with_the_tcp_unit_removes_the_line(self, tmp_path, env, earlier):
        # How a node leaves the MCP39F: whatever DRIVERS, no line left (the
        # MV2's, its variable unset, kept).
        args = [] if env.get("TCP_SERVICE") == "1" else ["--tcp-service"]
        run = _tcp_main(tmp_path, args, {**env, **ENDPOINTS, MCP39F_VAR: ""}, earlier=earlier)
        mv2 = [SEVERAL_MV2_LINE] if earlier == MCP39F_SEVERAL else []
        assert self._installed(run) == [*NEW_ENDPOINTS, *mv2]

    KEPT = [
        (f"{ENV_FILE_COMMENT}\nMONITORING_CONTROL_ADDR=0.0.0.0:7000\n"
         'MONITORING_MCP39F_CONFIG="/etc/mcp39f bench.toml"\nOTHER_SETTING=1\n',
         [], 'MONITORING_MCP39F_CONFIG="/etc/mcp39f bench.toml"'),
        (EARLIER_MCP39F, [], MCP39F_LINE),
        (MCP39F_SEVERAL, [SEVERAL_MV2_LINE], SEVERAL_LAST),
        # The last line without its newline.
        ("MONITORING_CONTROL_ADDR=0.0.0.0:7000\nMONITORING_MCP39F_CONFIG=/etc/e.toml", [],
         "MONITORING_MCP39F_CONFIG=/etc/e.toml"),
        (EARLIER_BOTH, [EARLIER_LINE], MCP39F_LINE),
        # Blanks at its end (a file edited by hand): verbatim, they stay.
        ("MONITORING_MCP39F_CONFIG=/etc/mcp39f/bench.toml \t\nMONITORING_DATA_ADDR=0.0.0.0:7001\n", [],
         "MONITORING_MCP39F_CONFIG=/etc/mcp39f/bench.toml \t"),
    ]
    KEPT_IDS = ["quoted-with-a-space", "single-quoted", "last-of-several", "no-final-newline",
                "before-the-mv2-s", "trailing-blanks"]

    @pytest.mark.parametrize("env", [
        {"DRIVERS": "mcp39f"}, {}, {"DRIVERS": ""}, {"DRIVERS": "ppk2,picoscope"},
        {"DRIVERS": "adecwatts"},
    ], ids=["mcp39f", "drivers-unset", "drivers-empty", "without-mcp39f", "adecwatts"])
    @pytest.mark.parametrize(("earlier", "mv2", "kept"), KEPT, ids=KEPT_IDS)
    def test_unset_the_earlier_line_is_kept_verbatim(self, tmp_path, env, earlier, mv2, kept):
        # A reinstall or an update: the line stays, after the MV2's, beside the
        # endpoints given now (those of the old file and its other lines go).
        run = _tcp_main(tmp_path, ["--tcp-service"], {**env, **ENDPOINTS}, earlier=earlier)
        assert self._installed(run) == [*NEW_ENDPOINTS, *mv2, kept]

    def test_unset_the_lines_are_kept_with_the_default_endpoints(self, tmp_path):
        run = _tcp_main(tmp_path, ["--tcp-service"], {"DRIVERS": "mcp39f"}, earlier=EARLIER_BOTH)
        assert self._installed(run) == [EARLIER_LINE, MCP39F_LINE]

    @pytest.mark.parametrize(("earlier", "mv2"), [
        (None, []), ("", []),
        ("MONITORING_CONTROL_ADDR=0.0.0.0:7000\nMONITORING_DATA_ADDR=0.0.0.0:7001\n", []),
        ("#MONITORING_MCP39F_CONFIG=/etc/c.toml\n# MONITORING_MCP39F_CONFIG=/etc/d.toml\n", []),
        ("  MONITORING_MCP39F_CONFIG=/etc/i.toml\n\tMONITORING_MCP39F_CONFIG=/etc/t.toml\n", []),
        ("MONITORING_MCP39F_CONFIG_OLD=/etc/f.toml\nXMONITORING_MCP39F_CONFIG=/etc/x.toml\n"
         "MONITORING_MCP39F_CONFIGS=/etc/g.toml\nmonitoring_mcp39f_config=/etc/l.toml\n", []),
        (SEVERAL_MV2_LINE + "\n", [SEVERAL_MV2_LINE]),
    ], ids=["no-file", "empty-file", "endpoints-only", "commented-only", "indented-only",
            "look-alike-names", "the-mv2-s-only"])
    def test_unset_without_an_earlier_line_none_is_written(self, tmp_path, earlier, mv2):
        run = _tcp_main(tmp_path, ["--tcp-service"], {"DRIVERS": "mcp39f", **ENDPOINTS},
                        earlier=earlier)
        assert self._installed(run) == [*NEW_ENDPOINTS, *mv2]

    @pytest.mark.parametrize("earlier", [None, EARLIER_BOTH], ids=["no-file", "both-lines"])
    @pytest.mark.parametrize("drivers", ["mcp39f", "adecwatts,mcp39f"])
    @pytest.mark.parametrize("tcp_service", [None, "true"], ids=["no-flag", "tcp-service-true"])
    def test_unset_without_the_tcp_unit_nothing_changes(self, tmp_path, drivers, earlier,
                                                        tcp_service):
        # TCP_SERVICE=true is no unit either (NO_UNIT): only 1 installs it.
        env = {"DRIVERS": drivers, **ENDPOINTS}
        if tcp_service is not None:
            env["TCP_SERVICE"] = tcp_service
        run = _tcp_main(tmp_path, [], env, earlier=earlier)
        assert run.result.returncode == 0, run.result.stderr
        assert (run.env_file.read_text() if run.env_file.exists() else None) == earlier
        assert not [call for call in run.calls if call[0] == "systemctl"], run.calls
        # The control: the install itself ran.
        extras = [part for driver in drivers.split(",") for part in ("--extra", driver)]
        assert ["uv", "sync", *extras, "--no-dev"] in run.calls, run.calls
        assert _mcp39f_warnings(run) == []

    @pytest.mark.parametrize(("endpoints", "lines"), [
        (ENDPOINTS, NEW_ENDPOINTS),
        ({"MONITORING_DATA_ADDR": "127.0.0.1:9101"}, ["MONITORING_DATA_ADDR=127.0.0.1:9101"]),
        ({}, []),
    ], ids=["both-endpoints", "data-only", "default-endpoints"])
    def test_the_file_holds_the_endpoints_the_mv2_s_line_then_the_mcp39f_s(self, tmp_path,
                                                                           endpoints, lines):
        # Its comment, the endpoints given, the MV2's line, the MCP39F's: an
        # earlier file in another order (the MCP39F's line first) changes none.
        mv2 = tmp_path / "my mv2" / "bench.toml"
        mcp39f = tmp_path / "my mcp39f" / "bench.toml"
        for toml, text in ((mv2, TOML), (mcp39f, MCP39F_TOML)):
            toml.parent.mkdir()
            toml.write_text(text)
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": "mcp39f,adecwatts", **endpoints, ADECWATTS_VAR: str(mv2),
                         MCP39F_VAR: str(mcp39f)}, earlier=EARLIER_BOTH)
        assert self._installed(run) == [*lines, f"{ADECWATTS_VAR}={mv2}", f"{MCP39F_VAR}={mcp39f}"]
        assert run.env_file.read_text().splitlines() == [
            ENV_FILE_COMMENT, *lines, f"{ADECWATTS_VAR}={mv2}", f"{MCP39F_VAR}={mcp39f}"]

    # Earlier files: both records drivers' lines (the MCP39F's first), the MV2's
    # only, the MCP39F's only, none.
    EARLIER_FILES = {"both-lines": EARLIER_BOTH, "mv2-line": EARLIER, "mcp39f-line": EARLIER_MCP39F,
                     "no-file": None}

    @pytest.mark.parametrize("drivers", ["minimal", "both"])
    @pytest.mark.parametrize("earlier", list(EARLIER_FILES))
    @pytest.mark.parametrize("mcp39f", ["given", "empty", "unset"], ids=lambda s: f"mcp39f-{s}")
    @pytest.mark.parametrize("mv2", ["given", "empty", "unset"], ids=lambda s: f"mv2-{s}")
    def test_each_driver_s_line_is_set_kept_or_removed_on_its_own(self, tmp_path, mv2, mcp39f,
                                                                  earlier, drivers):
        # The 3x3 matrix of the two variables: given (a TOML each, a space in
        # its path), set but empty, unset. DRIVERS: only the drivers a given
        # value needs (ppk2 when none), or both records drivers and ppk2, the
        # MCP39F first.
        tomls = {"mv2": tmp_path / "my mv2" / "bench.toml",
                 "mcp39f": tmp_path / "my mcp39f" / "bench.toml"}
        for owner, toml in tomls.items():
            toml.parent.mkdir()
            toml.write_text(TOML if owner == "mv2" else MCP39F_TOML)
        env = dict(ENDPOINTS)
        for name, state, toml in ((ADECWATTS_VAR, mv2, tomls["mv2"]),
                                  (MCP39F_VAR, mcp39f, tomls["mcp39f"])):
            if state != "unset":
                env[name] = str(toml) if state == "given" else ""
        needed = [driver for driver, state in (("adecwatts", mv2), ("mcp39f", mcp39f))
                  if state == "given"]
        env["DRIVERS"] = (",".join(needed) or "ppk2") if drivers == "minimal" else "mcp39f,ppk2,adecwatts"
        old = self.EARLIER_FILES[earlier]
        run = _tcp_main(tmp_path, ["--tcp-service"], env, earlier=old)
        old_lines = old.splitlines() if old is not None else []
        expected_mv2 = {"given": [f"{ADECWATTS_VAR}={tomls['mv2']}"], "empty": [],
                        "unset": [line for line in old_lines if line == EARLIER_LINE]}[mv2]
        expected_mcp39f = {"given": [f"{MCP39F_VAR}={tomls['mcp39f']}"], "empty": [],
                           "unset": [line for line in old_lines if line == MCP39F_LINE]}[mcp39f]
        assert self._installed(run) == [*NEW_ENDPOINTS, *expected_mv2, *expected_mcp39f]

    OTHER_DRIVERS_VARIABLES = ["MONITORING_PPK2_CONFIG", "MONITORING_PICOSCOPE_CONFIG"]
    # An earlier file holding lines of those names: no more kept than the
    # other settings.
    EARLIER_OTHERS = (f"{ENV_FILE_COMMENT}\nMONITORING_PPK2_CONFIG=/etc/ppk2.toml\n"
                      f"MONITORING_PICOSCOPE_CONFIG=/etc/picoscope.toml\n{MCP39F_LINE}\n")

    @pytest.mark.parametrize("value", ["file", "missing", "empty"])
    @pytest.mark.parametrize("names", [["MONITORING_PPK2_CONFIG"], ["MONITORING_PICOSCOPE_CONFIG"],
                                       OTHER_DRIVERS_VARIABLES], ids=["ppk2", "picoscope", "both"])
    @pytest.mark.parametrize("drivers", ["ppk2", "picoscope", "ppk2,picoscope", "mcp39f"])
    def test_with_the_unit_other_drivers_variables_are_ignored(self, tmp_path, drivers, names,
                                                               value):
        # Only the records drivers' variables are managed: no refusal, no line
        # (the MCP39F's kept, its variable unset).
        given = self._value(tmp_path, value)
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": drivers, **ENDPOINTS, **dict.fromkeys(names, given)},
                        earlier=self.EARLIER_OTHERS)
        assert self._installed(run) == [*NEW_ENDPOINTS, MCP39F_LINE]

    @pytest.mark.parametrize("value", ["file", "missing", "empty"])
    @pytest.mark.parametrize("drivers", ["ppk2", "picoscope,ppk2", "mcp39f"])
    def test_without_the_unit_other_drivers_variables_are_ignored(self, tmp_path, drivers, value):
        given = self._value(tmp_path, value)
        run = _tcp_main(tmp_path, [], {"DRIVERS": drivers, **ENDPOINTS,
                                       **dict.fromkeys(self.OTHER_DRIVERS_VARIABLES, given)},
                        earlier=self.EARLIER_OTHERS)
        assert run.result.returncode == 0, run.result.stderr
        assert not [line for line in run.result.stderr.splitlines() if line.startswith("[ERROR]")]
        assert run.env_file.read_text() == self.EARLIER_OTHERS
        assert not [call for call in run.calls if call[0] == "systemctl"], run.calls
        assert ["install_cli"] in run.calls, run.calls

    def test_with_the_mcp39f_given_other_drivers_variables_add_no_line(self, tmp_path):
        toml = tmp_path / "mcp39f.toml"
        toml.write_text(MCP39F_TOML)
        others = tmp_path / "other.toml"
        others.write_text("# other\n")
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": "ppk2,picoscope,mcp39f", **ENDPOINTS, MCP39F_VAR: str(toml),
                         **dict.fromkeys(self.OTHER_DRIVERS_VARIABLES, str(others))},
                        earlier=self.EARLIER_OTHERS)
        assert self._installed(run) == [*NEW_ENDPOINTS, f"{MCP39F_VAR}={toml}"]

    def test_the_header_documents_it(self):
        # An entry of the header's variables, as the MV2's.
        lines = INSTALL_SH.read_text().splitlines()
        assert [line.rstrip() for line in lines if line.startswith(f"#   {MCP39F_VAR}")] == [
            f"#   {MCP39F_VAR}=<toml>"]

    def test_the_header_s_drivers_entry_names_both_records_drivers_variables(self):
        # DRIVERS' entry: each records driver's TOML for the TCP service.
        lines = INSTALL_SH.read_text().splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("#   DRIVERS="))
        entry = [lines[start]]
        for line in lines[start + 1:]:
            if not line.startswith("#") or re.match(r"#   [A-Z_]+=", line):
                break
            entry.append(line)
        words = " ".join(line.lstrip("#").strip() for line in entry).split()
        named = [word for word in words if "_CONFIG" in word]
        assert any(ADECWATTS_VAR in word for word in named), entry
        assert any(MCP39F_VAR in word for word in named), entry


def _tree(root: Path, *, driver: bool = True) -> None:
    """A minimal project tree: monitor.py, an executable install.sh, the ppk2 driver."""
    root.mkdir(parents=True)
    (root / "monitor.py").write_text("# monitor\n")
    (root / "install.sh").write_text("#!/bin/sh\n")
    (root / "install.sh").chmod(0o755)
    (root / "ppk2").mkdir()
    if driver:
        (root / "ppk2" / "ppk2.py").write_text("# driver\n")


def _pack(source: Path, archive: Path) -> Path:
    """``source``'s content as ``archive``, its format by extension, modes kept."""
    if archive.suffix == ".zip":
        import zipfile
        with zipfile.ZipFile(archive, "w") as packed:
            for path in sorted(source.rglob("*")):
                packed.write(path, path.relative_to(source))
    else:
        import tarfile
        with tarfile.open(archive, "w:gz") as packed:
            for path in sorted(source.iterdir()):
                packed.add(path, path.name)
    return archive


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestArchive:
    """--archive (ARCHIVE) installs from an archive instead of a clone (ADR 0016)."""

    @pytest.mark.parametrize("name", [
        pytest.param("m.zip", marks=pytest.mark.skipif(shutil.which("unzip") is None,
                                                         reason="unzip not installed")),
        "m.tar.gz", "m.tgz"])
    @pytest.mark.parametrize("top", [True, False], ids=["top-directory", "flat"])
    def test_the_archive_replaces_the_code_and_keeps_the_environment(self, tmp_path, name, top):
        source = tmp_path / "source"
        _tree(source / "monitoring" if top else source)
        archive = _pack(source, tmp_path / name)
        target = tmp_path / "opt"
        (target / ".venv").mkdir(parents=True)
        (target / ".python").mkdir()
        (target / "bin").mkdir()
        (target / "bin" / "uv").write_text("uv")
        (target / "stale.py").write_text("an earlier version's")
        result, commands = call(f"INSTALL_DIR={target}; ARCHIVE={archive}; resolve_drivers; "
                                "install_from_archive")
        assert result.returncode == 0, result.stderr
        assert commands == []
        assert sorted(p.name for p in target.iterdir()) == [
            ".python", ".venv", "bin", "install.sh", "monitor.py", "ppk2"]
        assert (target / "bin" / "uv").read_text() == "uv"
        assert os.access(target / "install.sh", os.X_OK)

    def test_main_installs_from_the_archive_without_cloning(self, tmp_path):
        source = tmp_path / "source"
        _tree(source / "monitoring")
        archive = _pack(source, tmp_path / "m.tar.gz")
        target = tmp_path / "opt"
        result, commands = call(f"INSTALL_DIR={target}; main --archive {archive}",
                                {"INSTALL_SERVICES": "0"})
        assert result.returncode == 0, result.stderr
        assert commands == ["uv sync --extra ppk2 --no-dev", "install_cli"]

    @pytest.mark.parametrize(("make", "message"), [
        (lambda root: _tree(root, driver=False), "lacks the ppk2 driver (DRIVERS=ppk2)"),
        (lambda root: (root.mkdir(parents=True), (root / "README").write_text("x")),
         "holds no monitoring tree"),
    ], ids=["no-driver", "not-the-project"])
    def test_an_incomplete_archive_is_refused_before_any_change(self, tmp_path, make, message):
        source = tmp_path / "source"
        make(source / "monitoring")
        archive = _pack(source, tmp_path / "m.tar.gz")
        target = tmp_path / "opt"
        target.mkdir()
        (target / "monitor.py").write_text("kept")
        result, _ = call(f"INSTALL_DIR={target}; ARCHIVE={archive}; resolve_drivers; "
                         "install_from_archive")
        assert result.returncode == 1
        assert message in result.stderr
        assert (target / "monitor.py").read_text() == "kept"

    @pytest.mark.parametrize(("archive", "message"), [
        ("m.rar", "Unsupported archive"), ("missing.zip", "Archive not found"),
    ])
    def test_an_unusable_archive_is_refused(self, tmp_path, archive, message):
        path = tmp_path / archive
        if archive == "m.rar":
            path.write_text("x")
        result, _ = call(f"INSTALL_DIR={tmp_path / 'opt'}; ARCHIVE={path}; resolve_drivers; "
                         "install_from_archive")
        assert result.returncode == 1
        assert message in result.stderr

    @pytest.mark.parametrize("linked", [False, True], ids=["checkout", "linked-worktree"])
    def test_a_git_checkout_is_not_overwritten(self, tmp_path, linked):
        source = tmp_path / "source"
        _tree(source / "monitoring")
        archive = _pack(source, tmp_path / "m.tar.gz")
        target = tmp_path / "opt"
        target.mkdir()
        entry = _git_entry(target, linked)
        result, commands = call(f"INSTALL_DIR={target}; ARCHIVE={archive}; resolve_drivers; "
                                "install_from_archive")
        assert (result.returncode, commands) == (1, [])
        assert "is a git checkout" in result.stderr
        assert sorted(p.name for p in target.iterdir()) == [".git"]
        assert (entry.read_text() == GITFILE) if linked else entry.is_dir()

    # The unpacked copy goes with the installer, however the install ends (the
    # successes and the failed downloads: TestArchiveDownload's).

    @pytest.mark.parametrize("ending", ["corrupt", "not-the-project", "failed-copy"])
    def test_a_failed_install_leaves_no_temporary_directory(self, tmp_path, ending):
        source, archive = tmp_path / "source", tmp_path / "m.tar.gz"
        if ending == "corrupt":
            archive.write_text("not a gzip file")
        elif ending == "not-the-project":
            (source / "x").mkdir(parents=True)
            _pack(source, archive)
        else:
            _tree(source / "monitoring")
            _pack(source, archive)
        tmpdir, made = tmp_path / "tmpdir", tmp_path / "made"
        tmpdir.mkdir()
        result, commands = call("\n".join([
            f'mktemp() {{ command mktemp "$@" | tee -a {shlex.quote(str(made))}; }}',
            "cp() { return 1; }" if ending == "failed-copy" else "",
            f"INSTALL_DIR={tmp_path / 'opt'}; main --archive {archive}"]),
            {"INSTALL_SERVICES": "0", "TMPDIR": str(tmpdir)})
        assert result.returncode != 0
        assert commands == []
        # The control: one was made there.
        assert [Path(line).parent for line in made.read_text().splitlines()] == [tmpdir]
        assert list(tmpdir.iterdir()) == []

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["ctrl-c", "sigterm"])
    def test_an_interrupted_install_leaves_no_temporary_directory(self, tmp_path, sig):
        # To the whole group, as a terminal sends it, while tar unpacks.
        archive = tmp_path / "m.tar.gz"
        archive.write_text("never read")
        stubs, tmpdir, unpacking = tmp_path / "stubs", tmp_path / "tmpdir", tmp_path / "unpacking"
        stubs.mkdir()
        tmpdir.mkdir()
        (stubs / "tar").write_text(
            f"#!/bin/sh\ntouch {shlex.quote(str(unpacking))}\nexec sleep 30\n")
        (stubs / "tar").chmod(0o755)
        proc = subprocess.Popen(
            ["bash", "-c", _script(f"INSTALL_DIR={tmp_path / 'opt'}; main --archive {archive}")],
            env={"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "INSTALL_SERVICES": "0",
                 "TMPDIR": str(tmpdir)},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            start_new_session=True, preexec_fn=terminal_signals)
        try:
            deadline = time.monotonic() + 30
            while not unpacking.exists():
                assert proc.poll() is None and time.monotonic() < deadline, "never unpacked"
                time.sleep(0.05)
            assert len(list(tmpdir.iterdir())) == 1
            os.killpg(proc.pid, sig)
            out, _ = proc.communicate(timeout=20)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        assert proc.returncode != 0
        assert _commands(out) == []
        assert list(tmpdir.iterdir()) == []

    def test_an_installer_killed_alone_changes_nothing_more(self, tmp_path):
        # Its process, not its group, while tar unpacks: tar goes on, then the
        # archive is whole. Nothing of the run may go on to the install tree.
        _tree(tmp_path / "source" / "monitoring")
        archive = _pack(tmp_path / "source", tmp_path / "m.tar.gz")
        opt, stubs, tmpdir = (tmp_path / name for name in ("opt", "stubs", "tmpdir"))
        for directory in (opt, stubs, tmpdir):
            directory.mkdir()
        (opt / "monitor.py").write_text("# an earlier version's\n")
        (opt / "stale.py").write_text("an earlier version's\n")
        before = _files_of(opt)
        unpacking, release = tmp_path / "unpacking", tmp_path / "release"
        (stubs / "tar").write_text(
            f"#!/bin/sh\ntouch {shlex.quote(str(unpacking))}\n"
            f"while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.05; done\n"
            f'exec {shlex.quote(shutil.which("tar"))} "$@"\n')
        (stubs / "tar").chmod(0o755)
        proc = subprocess.Popen(
            ["bash", "-c", _script(f"INSTALL_DIR={opt}; main --archive {archive}")],
            env={"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "INSTALL_SERVICES": "0",
                 "TMPDIR": str(tmpdir)},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            start_new_session=True, preexec_fn=terminal_signals)
        try:
            deadline = time.monotonic() + 30
            while not unpacking.exists():
                assert proc.poll() is None and time.monotonic() < deadline, "never unpacked"
                time.sleep(0.05)
            os.kill(proc.pid, signal.SIGTERM)
            # Dead at once, or once its tar ends.
            deadline = time.monotonic() + 1
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            release.touch()
            # The end of its output: no process of the run holds it any more.
            out, _ = proc.communicate(timeout=30)
        finally:
            release.touch()
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        assert _files_of(opt) == before
        assert list(tmpdir.iterdir()) == []
        assert proc.returncode != 0
        assert _commands(out) == []


@pytest.mark.parametrize("guarded", [False, True], ids=["normal", "caller-disables-errexit"])
def test_failed_testptp_build_stops_before_dependent_units(tmp_path, guarded):
    """A failed helper blocks both PTP units even inside a caller's condition."""
    main = "main --ptp host"
    if guarded:
        main = f"{main} || exit $?"
    result, commands = call_with_host(
        f"INSTALL_DIR={shlex.quote(str(tmp_path))}; "
        "install_testptp() { echo '+ install_testptp failed'; return 17; }; " + main)
    assert result.returncode != 0
    assert commands[-1] == "install_testptp failed"
    assert not any(command.startswith(("install_ptp_client_services", "install_service"))
                   for command in commands)


# The records drivers' TOMLs the TCP unit would lose or systemd would alter
# (ADR 0019 amendment 4): {} the variable, then the unit's environment file;
# the variable, its value (made absolute), then the install directory.
BLANK_END = "[ERROR] {} cannot end with a space or a tab ({} would alter it)."
INSIDE = ("[ERROR] {}={} is inside {}, which the archive install replaces: keep the TOML "
          "outside it.")
RECORDS_VARS = {"adecwatts": (ADECWATTS_VAR, TOML), "mcp39f": (MCP39F_VAR, MCP39F_TOML)}


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestRecordsTomlEdges:
    """A records driver's TOML ending with a blank, or inside the tree an archive replaces (amendment 4).

    MONITORING_ADECWATTS_CONFIG / MONITORING_MCP39F_CONFIG, made absolute as
    before: ending with a space or a tab, refused (systemd strips the blanks
    ending an EnvironmentFile value), right after the newline/backslash check;
    with an archive (--archive, ARCHIVE), a TOML reached through the install
    directory at any step (amendment 5: the path walked from /, each link
    followed one hop at a time; .venv, .python and bin included) refused
    after the readable check, the archive install deleting it
    (TestThroughTheInstallTree holds amendment 5's own cases). Without an
    archive it is accepted, as before. Both before require_root and any
    change; the MV2's variable still checked first. Each test runs a copy of
    install.sh, every call that would change the host stubbed.
    """

    @pytest.fixture(autouse=True)
    def copied_installer(self, tmp_path, monkeypatch):
        copied = tmp_path / "install.sh"
        shutil.copyfile(INSTALL_SH, copied)
        monkeypatch.setitem(globals(), "INSTALL_SH", copied)

    @staticmethod
    def _archive(tmp_path: Path) -> Path:
        """An archive of a project tree holding the ppk2 and both records drivers."""
        source = tmp_path / "source"
        _tree(source / "monitoring")
        for driver in ("adecwatts", "mcp39f"):
            (source / "monitoring" / driver).mkdir()
            (source / "monitoring" / driver / "__init__.py").write_text("# driver\n")
        return _pack(source, tmp_path / "m.tar.gz")

    @staticmethod
    def _expected(driver: str, value: str) -> list[str]:
        """The unit's settings once installed: the endpoints, then the TOML's line."""
        return [*NEW_ENDPOINTS, f"{RECORDS_VARS[driver][0]}={value}"]

    # ---- a value ending with a blank

    ENDINGS = [" ", "\t", "  ", " \t", "\t "]
    ENDING_IDS = ["space", "tab", "spaces", "space-tab", "tab-space"]

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("form", ["absolute", "relative"])
    @pytest.mark.parametrize("ending", ENDINGS, ids=ENDING_IDS)
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_a_value_ending_with_a_blank_is_refused(self, tmp_path, driver, ending, form, root):
        # A readable file of that very name, and its twin without the blanks.
        var, toml = RECORDS_VARS[driver]
        start = _start(tmp_path)
        where = tmp_path / "files" if form == "absolute" else start
        where.mkdir(exist_ok=True)
        (where / f"bench.toml{ending}").write_text(toml)
        (where / "bench.toml").write_text(toml)
        value = str(where / f"bench.toml{ending}") if form == "absolute" else f"bench.toml{ending}"
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": f"ppk2,{driver}", **ENDPOINTS, var: value},
                        earlier=EARLIER_BOTH, cwd=start, root=root)
        TestMcp39fConfig._refused(run, EARLIER_BOTH, BLANK_END.format(var, run.env_file))

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize(("kind", "expected"), [
        ("backslash-then-blank", "character"), ("newline-then-blank", "character"),
        ("missing-with-a-blank", "blank"), ("directory-with-a-blank", "blank"),
        ("without-the-unit", "no-unit"), ("without-the-driver", "no-driver"),
    ])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_its_place_among_the_refusals(self, tmp_path, driver, kind, expected, root):
        # Right after the newline/backslash check, before the readable one;
        # the unit and the driver checked first, as before.
        var, toml = RECORDS_VARS[driver]
        files = tmp_path / "files"
        files.mkdir()
        name = {"backslash-then-blank": "mcp\\bench.toml ", "newline-then-blank": "mcp\nbench.toml\t",
                "missing-with-a-blank": None, "directory-with-a-blank": "bench.d "}.get(
                    kind, "bench.toml ")
        if name is None:
            value = str(files / "missing.toml ")
        elif kind == "directory-with-a-blank":
            (files / name).mkdir()
            value = str(files / name)
        else:
            (files / name).write_text(toml)
            value = str(files / name)
        args = [] if kind == "without-the-unit" else ["--tcp-service"]
        drivers = "ppk2" if kind == "without-the-driver" else f"ppk2,{driver}"
        run = _tcp_main(tmp_path, args, {"DRIVERS": drivers, **ENDPOINTS, var: value},
                        earlier=EARLIER_BOTH, root=root)
        mv2 = driver == "adecwatts"
        error = {"character": (MV2_CHARACTER if mv2 else MCP39F_CHARACTER).format(run.env_file),
                 "blank": BLANK_END.format(var, run.env_file),
                 "no-unit": MV2_NO_UNIT if mv2 else MCP39F_NO_UNIT,
                 "no-driver": (MV2_NO_DRIVER if mv2 else MCP39F_NO_DRIVER).format(drivers)}[expected]
        TestMcp39fConfig._refused(run, EARLIER_BOTH, error)

    @pytest.mark.parametrize(("mv2", "mcp39f", "expected"), [
        ("blank", "blank", "mv2-blank"), ("blank", "missing", "mv2-blank"),
        ("file", "blank", "mcp39f-blank"), ("missing", "blank", "mv2-unreadable"),
        ("empty", "blank", "mcp39f-blank"), ("blank", "empty", "mv2-blank"),
    ], ids=["both-blank", "mv2-blank-mcp39f-missing", "mcp39f-blank", "mv2-missing-mcp39f-blank",
            "mv2-empty-mcp39f-blank", "mv2-blank-mcp39f-empty"])
    def test_the_mv2_s_variable_is_still_checked_first(self, tmp_path, mv2, mcp39f, expected):
        files = tmp_path / "files"
        files.mkdir()
        values = {}
        for driver, state in (("adecwatts", mv2), ("mcp39f", mcp39f)):
            name = f"{driver}.toml"
            if state == "empty":
                values[driver] = ""
                continue
            if state == "blank":
                name += " "
            if state != "missing":
                (files / name).write_text(RECORDS_VARS[driver][1])
            values[driver] = str(files / name)
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": "adecwatts,mcp39f", **ENDPOINTS,
                         ADECWATTS_VAR: values["adecwatts"], MCP39F_VAR: values["mcp39f"]},
                        earlier=EARLIER_BOTH, root=False)
        error = {"mv2-blank": BLANK_END.format(ADECWATTS_VAR, run.env_file),
                 "mcp39f-blank": BLANK_END.format(MCP39F_VAR, run.env_file),
                 "mv2-unreadable": MV2_UNREADABLE.format(values["adecwatts"])}[expected]
        TestMcp39fConfig._refused(run, EARLIER_BOTH, error)

    @pytest.mark.parametrize("place", ["space-before-the-suffix", "tab-before-the-suffix",
                                       "directory-ending-with-a-space", "leading-space",
                                       "start-directory-ending-with-a-space",
                                       "ending-with-an-em-space"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    @pytest.mark.parametrize("locale", ["C", "C.UTF-8", "fr_FR.UTF-8"])
    def test_blanks_elsewhere_in_the_path_are_written(self, tmp_path, driver, place, locale):
        # Only the value's end counts (once made absolute: a start directory
        # ending with a space ends no value), and only a space or a tab there
        # (U+2003, an em space, is no blank systemd strips).
        var, toml = RECORDS_VARS[driver]
        start = _start(tmp_path, "start " if place == "start-directory-ending-with-a-space"
                       else "start")
        relative = {"space-before-the-suffix": "bench .toml", "tab-before-the-suffix": "bench\t.toml",
                    "directory-ending-with-a-space": "conf /bench.toml",
                    "leading-space": " bench.toml",
                    "start-directory-ending-with-a-space": "bench.toml",
                    "ending-with-an-em-space": "bench.toml" + chr(0x2003)}[place]
        (start / relative).parent.mkdir(exist_ok=True)
        (start / relative).write_text(toml)
        value = relative if place == "start-directory-ending-with-a-space" else str(start / relative)
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": f"ppk2,{driver}", **ENDPOINTS, var: value, "LC_ALL": locale},
                        earlier=None, cwd=start)
        assert TestMcp39fConfig._installed(run) == self._expected(driver, str(start / relative))

    # ---- inside the install directory, with an archive

    def _inside(self, tmp_path: Path, place: str, driver: str) -> tuple[str, str, Path]:
        """A TOML at ``place`` in or through the install directory tmp_path/opt
        (made ahead of _tcp_main, which keeps it); the value, the value as the
        refusal shows it (absolute), and the directory to start in."""
        opt = tmp_path / "opt"
        toml = RECORDS_VARS[driver][1]
        start = _start(tmp_path)
        if place == "install-dir-a-link":
            real = tmp_path / "opt-real"
            real.mkdir()
            opt.symlink_to(real)
            (real / "bench.toml").write_text(toml)
            return str(real / "bench.toml"), str(real / "bench.toml"), start
        if place.startswith("link-in-it-to-outside-"):
            # (test-hardener) The given path names a link in the tree pointing
            # outside, reached through a link to the tree's directory: given
            # through the install directory itself, a link, or through another
            # link to it. The walk meets the tree before the link leading out.
            outside = tmp_path / "files"
            outside.mkdir()
            (outside / "bench.toml").write_text(toml)
            if place == "link-in-it-to-outside-install-dir-a-link":
                real = tmp_path / "opt-real"
                real.mkdir()
                opt.symlink_to(real)
                (real / "current.toml").symlink_to(outside / "bench.toml")
                return str(opt / "current.toml"), str(opt / "current.toml"), start
            opt.mkdir()
            (opt / "current.toml").symlink_to(outside / "bench.toml")
            (tmp_path / "tree").symlink_to(opt)
            value = str(tmp_path / "tree" / "current.toml")
            return value, value, start
        opt.mkdir()
        relative = {"top": "bench.toml", "venv": ".venv/bench.toml", "python": ".python/x.toml",
                    "bin": "bin/bench.toml", "deep": "conf/sub/bench.toml",
                    "link-into-it": "bench.toml", "through-a-linked-directory": "conf/bench.toml",
                    "dot-dot": "bench.toml", "relative-from-inside": ".venv/bench.toml",
                    "link-in-it-to-outside": "current.toml"}[place]
        (opt / relative).parent.mkdir(parents=True, exist_ok=True)
        (opt / relative).write_text(toml)
        value = str(opt / relative)
        if place == "link-in-it-to-outside":
            # The given path is in the tree (the archive deletes the link),
            # its target outside.
            outside = tmp_path / "files"
            outside.mkdir()
            (outside / "bench.toml").write_text(toml)
            (opt / relative).unlink()
            (opt / relative).symlink_to(outside / "bench.toml")
        elif place == "link-into-it":
            links = tmp_path / "etc-monitoring"
            links.mkdir()
            (links / "bench.toml").symlink_to(opt / relative)
            value = str(links / "bench.toml")
        elif place == "through-a-linked-directory":
            (tmp_path / "tree").symlink_to(opt)
            value = str(tmp_path / "tree" / relative)
        elif place == "dot-dot":
            value = f"{start}/../opt/{relative}"
        elif place == "relative-from-inside":
            return "bench.toml", value, opt / ".venv"
        return value, value, start

    INSIDE_PLACES = ["top", "venv", "python", "bin", "deep", "link-into-it",
                     "through-a-linked-directory", "dot-dot", "relative-from-inside",
                     "install-dir-a-link", "link-in-it-to-outside",
                     "link-in-it-to-outside-install-dir-a-link",
                     "link-in-it-to-outside-through-a-linked-directory"]
    ARCHIVE_HOW = ["option", "variable"]

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("how", ARCHIVE_HOW)
    @pytest.mark.parametrize("place", INSIDE_PLACES)
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_inside_the_install_directory_with_an_archive_is_refused(self, tmp_path, driver,
                                                                    place, how, root):
        var, _ = RECORDS_VARS[driver]
        value, shown, start = self._inside(tmp_path, place, driver)
        archive = self._archive(tmp_path)
        args = ["--tcp-service", *(["--archive", str(archive)] if how == "option" else [])]
        env = {"DRIVERS": f"ppk2,{driver}", **ENDPOINTS, var: value,
               **({"ARCHIVE": str(archive)} if how == "variable" else {})}
        run = _tcp_main(tmp_path, args, env, earlier=EARLIER_BOTH, cwd=start, root=root)
        TestMcp39fConfig._refused(run, EARLIER_BOTH, INSIDE.format(var, shown, tmp_path / "opt"))
        # The TOML and the tree as they were: no archive unpacked over them.
        assert Path(shown).read_text() == RECORDS_VARS[driver][1]
        assert not (tmp_path / "opt" / "monitor.py").exists()

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("how", ARCHIVE_HOW)
    @pytest.mark.parametrize("url", ["https://127.0.0.1:9/monitoring.tar.gz",
                                     "http://127.0.0.1:9/monitoring.zip"], ids=["https", "http"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_inside_with_an_archive_url_is_refused_before_the_download(self, tmp_path, driver,
                                                                      url, how, root):
        # (test-hardener) An http(s) archive replaces the tree as a file does:
        # refused before any change, curl never called (the stubbed curl
        # would log it), whatever the archive's form.
        var, _ = RECORDS_VARS[driver]
        value, shown, start = self._inside(tmp_path, "venv", driver)
        args = ["--tcp-service", *(["--archive", url] if how == "option" else [])]
        env = {"DRIVERS": f"ppk2,{driver}", **ENDPOINTS, var: value,
               **({"ARCHIVE": url} if how == "variable" else {})}
        run = _tcp_main(tmp_path, args, env, earlier=EARLIER_BOTH, cwd=start, root=root)
        TestMcp39fConfig._refused(run, EARLIER_BOTH, INSIDE.format(var, shown, tmp_path / "opt"))

    @pytest.mark.parametrize("archive", ["none", "set-but-empty"])
    @pytest.mark.parametrize("place", ["top", "venv", "link-into-it", "relative-from-inside",
                                       "link-in-it-to-outside",
                                       "link-in-it-to-outside-install-dir-a-link",
                                       "link-in-it-to-outside-through-a-linked-directory"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_inside_the_install_directory_without_an_archive_is_written(self, tmp_path, driver,
                                                                       place, archive):
        # A clone or a git update leaves the file in place: accepted as before.
        var, _ = RECORDS_VARS[driver]
        value, shown, start = self._inside(tmp_path, place, driver)
        env = {"DRIVERS": f"ppk2,{driver}", **ENDPOINTS, var: value,
               **({"ARCHIVE": ""} if archive == "set-but-empty" else {})}
        run = _tcp_main(tmp_path, ["--tcp-service"], env, earlier=None, cwd=start)
        # The value as given, made absolute when relative (a link not resolved).
        assert TestMcp39fConfig._installed(run) == self._expected(driver, shown)
        assert ["git", "clone", REPO_URL, str(tmp_path / "opt")] in run.calls, run.calls

    @pytest.mark.parametrize("place", ["files", "sibling-with-its-name-as-prefix",
                                       "sibling-with-a-suffix", "its-parent"])
    @pytest.mark.parametrize("how", ARCHIVE_HOW)
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_outside_the_install_directory_with_an_archive_is_written(self, tmp_path, driver,
                                                                      how, place):
        # The archive installed (the control that it ran), the TOML's line
        # written: a directory whose name starts with the install
        # directory's is not inside it.
        var, toml = RECORDS_VARS[driver]
        where = {"files": tmp_path / "files", "sibling-with-its-name-as-prefix": tmp_path / "opt2",
                 "sibling-with-a-suffix": tmp_path / "opt.d", "its-parent": tmp_path}[place]
        where.mkdir(exist_ok=True)
        (where / "bench.toml").write_text(toml)
        archive = self._archive(tmp_path)
        args = ["--tcp-service", *(["--archive", str(archive)] if how == "option" else [])]
        env = {"DRIVERS": f"ppk2,{driver}", **ENDPOINTS, var: str(where / "bench.toml"),
               **({"ARCHIVE": str(archive)} if how == "variable" else {})}
        run = _tcp_main(tmp_path, args, env, earlier=None)
        assert TestMcp39fConfig._installed(run) == self._expected(driver, str(where / "bench.toml"))
        assert (tmp_path / "opt" / "monitor.py").read_text() == "# monitor\n"
        assert not [call for call in run.calls if call[0] == "git"], run.calls

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize(("kind", "expected"), [
        ("missing", "unreadable"), ("directory", "unreadable"), ("blank", "blank"),
        ("without-the-unit", "no-unit"),
    ])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_inside_comes_after_the_other_checks(self, tmp_path, driver, kind, expected, root):
        var, toml = RECORDS_VARS[driver]
        opt = tmp_path / "opt"
        opt.mkdir()
        if kind == "missing":
            value = str(opt / "missing.toml")
        elif kind == "directory":
            (opt / "bench.d").mkdir()
            value = str(opt / "bench.d")
        else:
            name = "bench.toml " if kind == "blank" else "bench.toml"
            (opt / name).write_text(toml)
            value = str(opt / name)
        archive = self._archive(tmp_path)
        args = [*([] if kind == "without-the-unit" else ["--tcp-service"]), "--archive",
                str(archive)]
        run = _tcp_main(tmp_path, args, {"DRIVERS": f"ppk2,{driver}", **ENDPOINTS, var: value},
                        earlier=EARLIER_BOTH, root=root)
        mv2 = driver == "adecwatts"
        error = {"unreadable": (MV2_UNREADABLE if mv2 else MCP39F_UNREADABLE).format(value),
                 "blank": BLANK_END.format(var, run.env_file),
                 "no-unit": MV2_NO_UNIT if mv2 else MCP39F_NO_UNIT}[expected]
        TestMcp39fConfig._refused(run, EARLIER_BOTH, error)

    @pytest.mark.parametrize(("mv2", "mcp39f", "expected"), [
        ("inside", "missing", "mv2-inside"), ("inside", "inside", "mv2-inside"),
        ("outside", "inside", "mcp39f-inside"), ("missing", "inside", "mv2-unreadable"),
        ("empty", "inside", "mcp39f-inside"),
    ], ids=["mv2-inside-mcp39f-missing", "both-inside", "mcp39f-inside", "mv2-missing-mcp39f-inside",
            "mv2-empty-mcp39f-inside"])
    def test_inside_the_mv2_s_variable_is_still_checked_first(self, tmp_path, mv2, mcp39f,
                                                              expected):
        opt = tmp_path / "opt"
        opt.mkdir()
        (tmp_path / "files").mkdir()
        values = {}
        for driver, state in (("adecwatts", mv2), ("mcp39f", mcp39f)):
            where = {"inside": opt, "outside": tmp_path / "files", "missing": tmp_path / "files",
                     "empty": None}[state]
            if where is None:
                values[driver] = ""
                continue
            if state != "missing":
                (where / f"{driver}.toml").write_text(RECORDS_VARS[driver][1])
            values[driver] = str(where / f"{driver}.toml")
        archive = self._archive(tmp_path)
        run = _tcp_main(tmp_path, ["--tcp-service", "--archive", str(archive)],
                        {"DRIVERS": "adecwatts,mcp39f", **ENDPOINTS,
                         ADECWATTS_VAR: values["adecwatts"], MCP39F_VAR: values["mcp39f"]},
                        earlier=EARLIER_BOTH, root=False)
        error = {"mv2-inside": INSIDE.format(ADECWATTS_VAR, values["adecwatts"], opt),
                 "mcp39f-inside": INSIDE.format(MCP39F_VAR, values["mcp39f"], opt),
                 "mv2-unreadable": MV2_UNREADABLE.format(values["adecwatts"])}[expected]
        TestMcp39fConfig._refused(run, EARLIER_BOTH, error)


# ---- ADR 0019 amendment 5 (E7): a TOML reached THROUGH the install tree.

def _through(tree: str, path: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """install.sh's ``path_through tree path``, sourced (:func:`call`), its status echoed after
    it: a call that printed or exited would show. ``cwd`` (given as PWD too): the working
    directory, a link's logical name kept."""
    result, _ = call(f"rc=0; path_through {shlex.quote(tree)} {shlex.quote(path)} || rc=$?; "
                     'echo "status=$rc"', {"PWD": str(cwd)} if cwd is not None else None,
                     cwd=cwd)
    return result


def _status(result: subprocess.CompletedProcess) -> int:
    """path_through's status, once checked it printed nothing and did not exit."""
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr == "", result.stderr
    match = re.fullmatch(r"status=(\d+)\n", result.stdout)
    assert match, result.stdout
    return int(match[1])


def _links(root: Path) -> dict[str, str]:
    """Every symbolic link under ``root`` (not followed) and its target."""
    found = {}
    for directory, names, files in os.walk(root):
        for name in names + files:
            path = os.path.join(directory, name)
            if os.path.islink(path):
                found[path] = os.readlink(path)
    return found


# The layout of TestPathThrough: the tree t/opt, files outside it, links.
WALK_LINKS = {
    "opt/cal": "{t}/files",            # in the tree, leading out (absolute)
    "opt/rel": "../files",             # the same, relative
    "opt/x": "{t}/srv/real",           # in the tree, leading out
    "srv/l": "{t}/opt/x",              # outside, entering the tree (which leaves it again)
    "srv/rel": "../opt/sub",           # outside, entering the tree, relative
    "etc/l1": "{t}/srv/l2",            # a chain of two: absolute, then relative into the tree
    "srv/l2": "../opt/cal",
    "etc/o1": "{t}/srv/o2",            # a chain of two staying outside
    "srv/o2": "real",
    "files/out": "{t}/srv/real",       # outside to outside
    "files/to-opt.toml": "../opt/m.toml",
    "files/rl": "sub/m.toml",          # relative to its own directory
    "files/deep/rl": "../../opt/m.toml",
    "files/up": "..",                  # the tree's parent, outside
    "files/loop-a": "loop-b", "files/loop-b": "loop-a", "files/self": "self",
    "files/lt": "{t}/opt/lt",          # a loop through the tree
    "opt/lt": "{t}/files/lt",
    # Newlines, bytes of names and targets (ADR 0019 amendment 5, C15): a target
    # ending with one, a target holding one, and their outside twins.
    "files/sub\n": "{t}/opt",
    "files/nl-end": "sub\n",
    "files/a\nb": "{t}/opt",
    "files/nl-in": "a\nb",
    "files/o\n": "{t}/srv/real",
    "files/nl-out": "o\n",
    "files/sub\nx": "{t}/srv/real",
    "files/nl-in-out": "sub\nx",
    "work-in": "{t}/opt/cal",          # working directories
    "work-out": "{t}/files",
}


def _walk_layout(t: Path) -> None:
    for directory in ("opt/sub", "files/sub", "files/deep", "srv/real", "opt-old", "op", "opt.d",
                      "etc"):
        (t / directory).mkdir(parents=True)
    for name in ("opt/m.toml", "files/m.toml", "files/sub/m.toml", "srv/real/m.toml",
                 "opt-old/m.toml", "op/m.toml", "opt.d/m.toml"):
        (t / name).write_text("# toml\n")
    for name, target in WALK_LINKS.items():
        (t / name).symlink_to(target.format(t=t))


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestPathThrough:
    """install.sh's ``path_through TREE PATH`` (ADR 0019 amendment 5, E7): whether reaching PATH
    goes through TREE at any step.

    PATH (absolute, or relative to the working directory, its logical name)
    is walked from / one component at a time, each link met followed one hop
    at a time (absolute or relative targets, chains), each directory or link
    reached compared with TREE resolved, on a component boundary. ``..`` is a
    step too (``<tree>/../x`` goes through the tree). Names and link targets
    are walked byte for byte, a newline included (C15). A link
    loop (over 40 links followed) is not refused when it never reaches the
    tree (C15). Its status only: no output, no exit.
    """

    @pytest.fixture(autouse=True)
    def copied_installer(self, tmp_path, monkeypatch):
        copied = tmp_path / "install.sh"
        shutil.copyfile(INSTALL_SH, copied)
        monkeypatch.setitem(globals(), "INSTALL_SH", copied)

    WALKS = [
        # Through the tree (0).
        ("{t}/opt", 0), ("{t}/opt/", 0), ("{t}/opt/m.toml", 0), ("{t}/opt/missing/m.toml", 0),
        ("/{t}//opt///m.toml", 0), ("{t}/./opt/./m.toml", 0), ("/.{t}/opt/sub/.", 0),
        ("{t}/opt/../files/m.toml", 0), ("{t}/opt/sub/../../files/m.toml", 0),
        ("{t}/files/../opt/m.toml", 0), ("{t}/opt/cal/m.toml", 0), ("{t}/opt/rel/m.toml", 0),
        ("{t}/opt/cal/sub/m.toml", 0), ("{t}/srv/l/m.toml", 0), ("{t}/srv/rel/m.toml", 0),
        ("{t}/etc/l1/m.toml", 0), ("{t}/files/to-opt.toml", 0), ("{t}/files/deep/rl", 0),
        ("{t}/files/up/opt/m.toml", 0), ("{t}/files/lt/m.toml", 0),
        ("{t}/files/nl-end/m.toml", 0), ("{t}/files/nl-in/m.toml", 0),
        ("{t}/files/a\nb/m.toml", 0), ("{t}/files/sub\n/m.toml", 0),
        # ``..`` at / stays at / (as the kernel goes), then into the tree.
        ("/../{t}/opt/m.toml", 0), ("/../../..{t}/opt/m.toml", 0),
        # Never through it (1).
        ("{t}/files/m.toml", 1), ("{t}", 1), ("{t}/", 1), ("/", 1), ("{t}/opt-old/m.toml", 1),
        ("{t}/opt.d/m.toml", 1), ("{t}/op/m.toml", 1), ("{t}/files/out/m.toml", 1),
        ("{t}/etc/o1/m.toml", 1), ("{t}/files/sub/../m.toml", 1), ("{t}/files/rl", 1),
        ("{t}/files/up/files/m.toml", 1), ("{t}/files/loop-a/m.toml", 1), ("{t}/files/self", 1),
        ("{t}/missing/m.toml", 1), ("/../{t}/files/m.toml", 1),
        ("{t}/files/nl-out/m.toml", 1), ("{t}/files/nl-in-out/m.toml", 1),
        ("{t}/files/o\n/m.toml", 1),
    ]
    WALK_IDS = [
        "the-tree", "the-tree-trailing-slash", "in-it", "missing-in-it", "repeated-slashes",
        "dot-components", "dot-components-at-both-ends", "dot-dot-over-it",
        "dot-dot-through-a-sub-directory", "dot-dot-into-it", "link-in-it-leading-out",
        "relative-link-in-it-leading-out", "intermediate-link-in-it",
        "outside-link-entering-and-leaving", "relative-link-entering", "chain-of-two-links",
        "link-to-a-file-in-it", "relative-link-climbing-into-it", "link-to-the-parent-then-in-it",
        "loop-through-it", "target-ending-with-a-newline", "target-holding-a-newline",
        "name-holding-a-newline", "name-ending-with-a-newline",
        "dot-dot-above-the-root-into-it", "dot-dot-thrice-above-the-root-into-it",
        "outside", "the-parent", "the-parent-trailing-slash", "the-root", "name-extended",
        "name-with-a-suffix", "shorter-name", "outside-to-outside-link", "chain-of-two-outside",
        "dot-dot-outside", "relative-link-staying-outside", "link-to-the-parent-then-outside",
        "link-loop", "self-loop", "missing-outside", "dot-dot-above-the-root",
        "target-ending-with-a-newline-outside", "target-holding-a-newline-outside",
        "name-ending-with-a-newline-outside",
    ]

    @pytest.mark.parametrize(("path", "expected"), WALKS, ids=WALK_IDS)
    def test_the_walk(self, tmp_path, path, expected):
        _walk_layout(tmp_path)
        links = _links(tmp_path)
        assert _status(_through(f"{tmp_path}/opt", path.format(t=tmp_path))) == expected
        # Only read: every link as it was.
        assert _links(tmp_path) == links

    @pytest.mark.parametrize("tree", ["{t}/opt/", "{t}//opt", "{t}/./opt", "{t}/opt/.",
                                      "{t}/opt//", "{t}/files/../opt", "{t}/opt-link",
                                      "{t}/opt-link/", "{t}/lp/opt", "{t}/gone/../opt"],
                             ids=["trailing-slash", "repeated-slash", "dot-before", "dot-after",
                                  "two-trailing-slashes", "dot-dot", "a-link", "a-link-slash",
                                  "under-a-linked-parent", "dot-dot-over-a-missing-directory"])
    @pytest.mark.parametrize(("path", "expected"), [
        ("{t}/opt/m.toml", 0), ("{t}/opt-link/m.toml", 0), ("{t}/lp/opt/sub", 0),
        ("{t}/opt/cal/m.toml", 0), ("{t}/srv/l/m.toml", 0),
        ("{t}/opt-old/m.toml", 1), ("{t}/files/m.toml", 1), ("{t}/lp/files/m.toml", 1),
    ], ids=["in-it", "through-its-link", "through-a-linked-parent", "link-in-it-leading-out",
            "link-entering-it", "name-extended", "outside", "outside-through-a-linked-parent"])
    def test_the_tree_however_spelled(self, tmp_path, tree, path, expected):
        # The tree resolved first: a spelling of it, or a link to it, is the
        # same tree.
        _walk_layout(tmp_path)
        (tmp_path / "opt-link").symlink_to(tmp_path / "opt")
        (tmp_path / "lp").symlink_to(tmp_path)
        assert _status(_through(tree.format(t=tmp_path), path.format(t=tmp_path))) == expected

    @pytest.mark.parametrize(("path", "expected"), [
        ("{t}/gone/m.toml", 0), ("{t}/gone", 0), ("{t}/gone-old/m.toml", 1),
        ("{t}/files/m.toml", 1),
    ], ids=["in-it", "itself", "name-extended", "outside"])
    def test_a_missing_tree(self, tmp_path, path, expected):
        _walk_layout(tmp_path)
        assert _status(_through(f"{tmp_path}/gone", path.format(t=tmp_path))) == expected

    @pytest.mark.parametrize(("tree", "path", "expected"), [
        ("o*", "opt/m.toml", 1), ("o*", "o*/m.toml", 0), ("[o]pt", "opt/m.toml", 1),
        ("[o]pt", "[o]pt/m.toml", 0), ("op?", "opt/m.toml", 1), ("my opt", "my opt/m.toml", 0),
        ("my opt", "my/m.toml", 1), ("opt\\", "opt/m.toml", 1),
    ], ids=["star", "star-itself", "bracket", "bracket-itself", "question-mark", "space",
            "space-prefix", "backslash"])
    def test_the_tree_s_name_is_no_pattern(self, tmp_path, tree, path, expected):
        _walk_layout(tmp_path)
        (tmp_path / tree).mkdir(exist_ok=True)
        (tmp_path / "my").mkdir()
        assert _status(_through(f"{tmp_path}/{tree}", f"{tmp_path}/{path}")) == expected

    @pytest.mark.parametrize(("tree", "expected"), [("x/opt", 1), ("srv/opt", 0)],
                             ids=["lexical-parent", "physical-parent"])
    def test_dot_dot_after_a_link_is_the_link_target_s_parent(self, tmp_path, tree, expected):
        # x/l -> srv/dir: x/l/../opt is srv/opt (as the kernel goes), not x/opt.
        for directory in ("x/opt", "srv/dir", "srv/opt"):
            (tmp_path / directory).mkdir(parents=True)
        (tmp_path / "x" / "l").symlink_to(tmp_path / "srv" / "dir")
        assert _status(_through(f"{tmp_path}/{tree}", f"{tmp_path}/x/l/../opt/m.toml")) == expected

    @pytest.mark.parametrize(("cwd", "path", "expected"), [
        ("opt", "m.toml", 0), ("opt/sub", "../m.toml", 0), ("files", "../opt/m.toml", 0),
        ("files", "cal/m.toml", 1), ("files", "m.toml", 1), ("files", "./sub/../m.toml", 1),
        ("files", "rl", 1), ("work-in", "m.toml", 0), ("work-in", "sub/m.toml", 0),
        ("work-out", "m.toml", 1), ("work-out", "../files/m.toml", 1), ("opt-old", "m.toml", 1),
    ], ids=["in-it", "below-it-dot-dot", "dot-dot-into-it", "outside-name-of-a-link-in-it",
            "outside", "outside-dot-dot", "outside-relative-link", "linked-into-it",
            "linked-into-it-below", "linked-outside", "linked-outside-dot-dot", "name-extended"])
    def test_a_relative_path_from_the_working_directory(self, tmp_path, cwd, path, expected):
        # From the working directory as the shell names it (its logical
        # PWD): work-in leads into the tree, through opt/cal (which leads out
        # again: physically the TOML is outside, yet reached through it).
        _walk_layout(tmp_path)
        assert _status(_through(f"{tmp_path}/opt", path, cwd=tmp_path / cwd)) == expected

    @pytest.mark.parametrize("cwd", ["opt", "work-in"])
    def test_a_relative_link_target_is_taken_from_the_link_s_directory(self, tmp_path, cwd):
        # files/rl -> sub/m.toml is files/sub/m.toml, wherever the walk runs
        # from (sub/m.toml from the tree would be in it).
        _walk_layout(tmp_path)
        assert _status(_through(f"{tmp_path}/opt", f"{tmp_path}/files/rl",
                                cwd=tmp_path / cwd)) == 1

    @pytest.mark.parametrize(("links", "expected"), [(1, 0), (39, 0), (40, 0), (41, 1), (60, 1)])
    def test_over_40_links_followed_is_not_refused(self, tmp_path, links, expected):
        # c1 -> c2 -> ... -> c<links> -> the tree's m.toml: up to 40 links
        # followed, the walk reaches the tree; over 40, a loop, not refused
        # (the readability check decides).
        _walk_layout(tmp_path)
        chain = tmp_path / "chain"
        chain.mkdir()
        for i in range(1, links):
            (chain / f"c{i}").symlink_to(f"c{i + 1}")
        (chain / f"c{links}").symlink_to(tmp_path / "opt" / "m.toml")
        assert _status(_through(f"{tmp_path}/opt", f"{chain}/c1")) == expected

    def test_a_loop_ends(self, tmp_path):
        # A loop inside the tree is through it (met first); one outside ends
        # with "not through", bounded (call's timeout).
        _walk_layout(tmp_path)
        (tmp_path / "opt" / "loop").symlink_to("loop")
        assert _status(_through(f"{tmp_path}/opt", f"{tmp_path}/opt/loop/m.toml")) == 0
        assert _status(_through(f"{tmp_path}/opt", f"{tmp_path}/files/loop-a")) == 1

    @pytest.mark.parametrize("errexit", ["set -e", "set +e"])
    def test_no_output_and_no_exit_either_way(self, tmp_path, errexit):
        # Called bare, its status 1 under set +e and its status 0 under
        # either: the next statement runs, nothing printed.
        _walk_layout(tmp_path)
        q = shlex.quote
        result, _ = call("\n".join([
            errexit,
            f"path_through {q(str(tmp_path / 'opt'))} {q(str(tmp_path / 'opt' / 'm.toml'))}",
            'echo "inside=$?"',
            "set +e",
            f"path_through {q(str(tmp_path / 'opt'))} {q(str(tmp_path / 'files' / 'm.toml'))}",
            'echo "outside=$?"']))
        assert (result.returncode, result.stdout, result.stderr) == (
            0, "inside=0\noutside=1\n", "")


@dataclass
class Placed:
    """A records driver's TOML placed for :class:`TestThroughTheInstallTree`."""

    value: str          # the variable's value
    shown: str          # the value as written and refused (made absolute)
    start: Path         # the directory install.sh starts in
    install_dir: Path   # INSTALL_DIR, as given
    toml: Path          # the real file
    env: dict           # PWD, for a linked start directory


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestThroughTheInstallTree:
    """With an archive, a records driver's TOML reached through the install tree at any step
    is refused (ADR 0019 amendment 5, E7), whatever the links say.

    The rule of TestRecordsTomlEdges's "inside" refusal, now the walk of
    TestPathThrough: a link in the tree leading out (deleted with the tree), an
    outside link entering it, ``..`` over it, a linked start directory, the
    install directory itself a link or under one. Same exact line (the value
    as given, made absolute; the install directory as given), before the root
    check and any change, the links and the file intact. Outside-to-outside
    links, a name extending the install directory's: accepted, the archive
    installed. Without an archive, all accepted as before. Each test runs a
    copy of install.sh, every call that would change the host stubbed.
    """

    @pytest.fixture(autouse=True)
    def copied_installer(self, tmp_path, monkeypatch):
        copied = tmp_path / "install.sh"
        shutil.copyfile(INSTALL_SH, copied)
        monkeypatch.setitem(globals(), "INSTALL_SH", copied)

    @staticmethod
    def _place(t: Path, place: str, driver: str) -> Placed:
        text = RECORDS_VARS[driver][1]
        start, opt, files = _start(t), t / "opt", t / "files"
        files.mkdir()
        toml = files / "m.toml"
        toml.write_text(text)
        install_dir, env, value = opt, {}, None
        srv, etc = t / "srv", t / "etc"
        srv.mkdir()
        etc.mkdir()
        if place.startswith("install-dir-a-link"):
            real = t / "opt-real"
            real.mkdir()
            opt.symlink_to(real)
            (real / "cal").symlink_to(files)
            value = f"{real if place == 'install-dir-a-link' else opt}/cal/m.toml"
        elif place == "install-dir-under-a-linked-parent":
            parent = t / "parent"
            (parent / "opt").mkdir(parents=True)
            (t / "lp").symlink_to(parent)
            install_dir = t / "lp" / "opt"
            (parent / "opt" / "cal").symlink_to(files)
            value = f"{parent}/opt/cal/m.toml"
        else:
            opt.mkdir()
        if place in ("link-in-it-leading-out", "chain-of-two-links", "linked-start-directory"):
            (opt / "cal").symlink_to(files)
            value = f"{opt}/cal/m.toml"
        elif place == "relative-link-in-it-leading-out":
            (opt / "cal").symlink_to("../files")
            value = f"{opt}/cal/m.toml"
        elif place == "intermediate-link-in-it":
            (srv / "a" / "b").mkdir(parents=True)
            toml = srv / "a" / "b" / "m.toml"
            toml.write_text(text)
            (opt / "a").symlink_to(srv / "a")
            value = f"{opt}/a/b/m.toml"
        elif place == "outside-link-entering-and-leaving":
            (srv / "real").mkdir()
            toml = srv / "real" / "m.toml"
            toml.write_text(text)
            (opt / "x").symlink_to(srv / "real")
            (srv / "l").symlink_to(opt / "x")
            value = f"{srv}/l/m.toml"
        elif place == "dot-dot-over-it":
            value = f"{opt}/../files/m.toml"
        elif place == "dot-dot-through-a-sub-directory":
            (opt / "sub").mkdir()
            value = f"{opt}/sub/../../files/m.toml"
        # Outside: accepted.
        elif place == "outside-to-outside-link":
            (srv / "real").mkdir()
            toml = srv / "real" / "m.toml"
            toml.write_text(text)
            (files / "out").symlink_to(srv / "real")
            value = f"{files}/out/m.toml"
        elif place == "chain-of-two-outside":
            (srv / "real").mkdir()
            toml = srv / "real" / "m.toml"
            toml.write_text(text)
            (srv / "o2").symlink_to("real")
            (etc / "o1").symlink_to(srv / "o2")
            value = f"{etc}/o1/m.toml"
        elif place in ("name-extended", "shorter-name"):
            where = t / ("opt-old" if place == "name-extended" else "op")
            where.mkdir()
            toml = where / "m.toml"
            toml.write_text(text)
            value = str(toml)
        elif place == "dot-dot-outside":
            (files / "sub").mkdir()
            value = f"{files}/sub/../m.toml"
        elif place == "relative-link-outside":
            (srv / "real").mkdir()
            toml = srv / "real" / "m.toml"
            toml.write_text(text)
            (files / "rl").symlink_to("../srv/real")
            value = f"{files}/rl/m.toml"
        elif place == "link-to-the-tree-s-parent":
            (files / "up").symlink_to("..")
            value = f"{files}/up/files/m.toml"
        if place == "chain-of-two-links":
            (srv / "l2").symlink_to("../opt/cal")
            (etc / "l1").symlink_to(srv / "l2")
            value = f"{etc}/l1/m.toml"
        if place in ("linked-start-directory", "linked-start-directory-outside"):
            start = t / "work"
            start.symlink_to(opt / "cal" if place == "linked-start-directory" else files)
            env = {"PWD": str(start)}
            value = "m.toml"
        assert value is not None, place
        shown = value if value.startswith("/") else f"{start}/{value}"
        return Placed(value, shown, start, install_dir, toml, env)

    REFUSED = ["link-in-it-leading-out", "relative-link-in-it-leading-out",
               "intermediate-link-in-it", "outside-link-entering-and-leaving",
               "chain-of-two-links", "dot-dot-over-it", "dot-dot-through-a-sub-directory",
               "linked-start-directory", "install-dir-a-link", "install-dir-a-link-named-through-it",
               "install-dir-under-a-linked-parent"]
    ACCEPTED = ["outside-to-outside-link", "chain-of-two-outside", "name-extended", "shorter-name",
                "dot-dot-outside", "relative-link-outside", "linked-start-directory-outside",
                "link-to-the-tree-s-parent"]

    def _run(self, t: Path, placed: Placed, driver: str, *, archive: str | None, root=True,
             earlier=EARLIER_BOTH) -> TcpRun:
        var = RECORDS_VARS[driver][0]
        args = ["--tcp-service", *(["--archive", archive] if archive else [])]
        env = {"DRIVERS": f"ppk2,{driver}", **ENDPOINTS, var: placed.value, **placed.env,
               **({"ARCHIVE": ""} if archive == "" else {})}
        return _tcp_main(t, args, env, earlier=earlier, cwd=placed.start, root=root,
                         install_dir=placed.install_dir)

    @pytest.mark.parametrize("root", [True, False], ids=ROOT_IDS)
    @pytest.mark.parametrize("place", REFUSED)
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_through_the_tree_with_an_archive_is_refused(self, tmp_path, driver, place, root):
        var, text = RECORDS_VARS[driver]
        placed = self._place(tmp_path, place, driver)
        archive = TestRecordsTomlEdges._archive(tmp_path)
        links = _links(tmp_path)
        run = self._run(tmp_path, placed, driver, archive=str(archive), root=root)
        TestMcp39fConfig._refused(run, EARLIER_BOTH,
                                  INSIDE.format(var, placed.shown, placed.install_dir))
        # The links and the TOML as they were, nothing unpacked.
        assert _links(tmp_path) == links
        assert placed.toml.read_text() == text
        assert not (placed.install_dir / "monitor.py").exists()

    @pytest.mark.parametrize("archive", ["none", "set-but-empty"])
    @pytest.mark.parametrize("place", REFUSED)
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_the_same_without_an_archive_is_written(self, tmp_path, driver, place, archive):
        # A clone or a git update keeps the links: written as given.
        placed = self._place(tmp_path, place, driver)
        run = self._run(tmp_path, placed, driver, archive=None if archive == "none" else "",
                        earlier=None)
        assert TestMcp39fConfig._installed(run) == TestRecordsTomlEdges._expected(driver,
                                                                                placed.shown)
        assert ["git", "clone", REPO_URL, str(placed.install_dir)] in run.calls, run.calls

    @pytest.mark.parametrize("place", ACCEPTED)
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_never_through_the_tree_with_an_archive_is_written(self, tmp_path, driver, place):
        placed = self._place(tmp_path, place, driver)
        archive = TestRecordsTomlEdges._archive(tmp_path)
        run = self._run(tmp_path, placed, driver, archive=str(archive), earlier=None)
        assert TestMcp39fConfig._installed(run) == TestRecordsTomlEdges._expected(driver,
                                                                                placed.shown)
        # The archive installed, no clone.
        assert (tmp_path / "opt" / "monitor.py").read_text() == "# monitor\n"
        assert not [call for call in run.calls if call[0] == "git"], run.calls

    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_a_link_loop_is_left_to_the_readable_check(self, tmp_path, driver):
        # Not refused as inside: unreadable, as a missing file.
        var = RECORDS_VARS[driver][0]
        files = tmp_path / "files"
        files.mkdir()
        (files / "loop-a").symlink_to("loop-b")
        (files / "loop-b").symlink_to("loop-a")
        value = f"{files}/loop-a/m.toml"
        archive = TestRecordsTomlEdges._archive(tmp_path)
        run = _tcp_main(tmp_path, ["--tcp-service", "--archive", str(archive)],
                        {"DRIVERS": f"ppk2,{driver}", **ENDPOINTS, var: value},
                        earlier=EARLIER_BOTH)
        error = (MV2_UNREADABLE if driver == "adecwatts" else MCP39F_UNREADABLE).format(value)
        TestMcp39fConfig._refused(run, EARLIER_BOTH, error)


# ---- ADR 0019 amendment 5 (E6): an archive reinstall refuses a kept TOML line
# through the install tree. install.sh's lines, {0} the unit's environment
# file, {1} the variable, {2} the kept value (as the file holds it; bash's
# ${value@Q} for the second), {3} the install directory as given.
KEPT_INSIDE = ("[ERROR] {0} keeps {1}={2}, inside {3}, which the archive install replaces: "
               "give {1} a TOML outside it, or {1}= to remove the line.")
KEPT_UNWRITTEN = ("[ERROR] {0} keeps {1}={2}, which install.sh does not write that way: "
                  "give {1} a TOML outside {3}, or {1}= to remove the line.")
ROOT_REFUSAL = "[ERROR] This script must be run as root (sudo)."


def _bash_quoted(value: str) -> str:
    """``value`` as bash's ``${value@Q}`` shows it (bash itself, not install.sh)."""
    result = subprocess.run(["bash", "-c", 'printf %s "${V@Q}"'],
                            env={"PATH": os.environ["PATH"], "V": value},
                            capture_output=True, text=True, check=True, timeout=10)
    return result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestKeptRecordsConfigs:
    """With an archive and the TCP unit, a kept records driver's TOML line through the install
    tree is refused before any change (ADR 0019 amendment 5, C16, E6).

    install_tcp_service keeps, for each records driver whose variable is not
    given, the last ``MONITORING_<DRIVER>_CONFIG=`` line of the unit's
    environment file; the archive install deletes the tree. Right after the
    root check, whatever DRIVERS: a non-empty kept value refused when
    relative (the unit runs in the tree) or reached through the tree
    (TestPathThrough's walk), with its exact line; a value install.sh never
    writes (a leading or trailing space or tab, a CR, a leading quote, a
    backslash) refused with its own line, the value as ``${value@Q}``. A
    given variable (even empty) lifts it; a safe line stays verbatim; no
    archive, no unit, no file, no line, an empty value: nothing refused.
    Before the download and unpack, the tree's deletion, the file's rewrite,
    any systemctl or apt call. Each test runs a copy of install.sh, every call
    that would change the host stubbed, the unit's environment file a fixture.
    """

    @pytest.fixture(autouse=True)
    def copied_installer(self, tmp_path, monkeypatch):
        copied = tmp_path / "install.sh"
        shutil.copyfile(INSTALL_SH, copied)
        monkeypatch.setitem(globals(), "INSTALL_SH", copied)

    @staticmethod
    def _layout(t: Path) -> None:
        """The install tree t/opt (an earlier install's), TOMLs outside it, links."""
        opt, files, real = t / "opt", t / "files", t / "srv" / "real"
        for directory in (opt / "sub", files, real, t / "opt-old"):
            directory.mkdir(parents=True)
        (opt / "m.toml").write_text(TOML)
        (opt / "stale.py").write_text("an earlier version's\n")
        for toml in (files / "m.toml", files / "my bench.toml", files / 'a"b.toml', real / "m.toml",
                     t / "opt-old" / "m.toml"):
            toml.write_text(TOML)
        (opt / "cal").symlink_to(files)        # in the tree, leading out
        (opt / "x").symlink_to(real)
        (t / "srv" / "l").symlink_to(opt / "x")  # outside, entering the tree
        (files / "out").symlink_to(real)       # outside to outside

    @staticmethod
    def _archive(t: Path, name: str = "m.tar.gz") -> Path:
        source = t / f"source-{name}"
        _tree(source / "monitoring")
        for driver in ("adecwatts", "mcp39f"):
            (source / "monitoring" / driver).mkdir()
            (source / "monitoring" / driver / "__init__.py").write_text("# driver\n")
        return _pack(source, t / name)

    @staticmethod
    def _line(driver: str, value: str) -> str:
        return f"{RECORDS_VARS[driver][0]}={value}"

    @staticmethod
    def _other(driver: str) -> str:
        return "mcp39f" if driver == "adecwatts" else "adecwatts"

    @staticmethod
    def _earlier(*lines: str) -> str:
        return "\n".join([ENV_FILE_COMMENT, "MONITORING_CONTROL_ADDR=0.0.0.0:7000", *lines,
                          "OTHER_SETTING=1"]) + "\n"

    def _run(self, t: Path, earlier, env=None, *, args=None, archive="m.tar.gz", root=True,
             **kwargs) -> TcpRun:
        """install.sh's main with ``--tcp-service --archive <archive>`` (or ``args``), the
        endpoints and ``env`` (a None value: unset); DRIVERS ppk2 unless given. ``ARCHIVE``
        in ``args`` or as a value of ``env``: the archive's path or URL."""
        if archive.startswith("http"):
            given = archive
        else:
            given = str(self._archive(t, archive))
        args = ["--tcp-service", "--archive", given] if args is None else [
            arg.replace("ARCHIVE", given) for arg in args]
        env = {"DRIVERS": "ppk2", **ENDPOINTS, **(env or {})}
        env = {name: (given if value == "ARCHIVE" else value) for name, value in env.items()
               if value is not None}
        return _tcp_main(t, args, env, earlier=earlier, root=root, **kwargs)

    @staticmethod
    def _refused(run: TcpRun, earlier: str, error: str, links: dict[str, str]) -> None:
        """Refused with ``error`` alone, exit 1, before any change: no call logged, the
        file byte for byte (a CR kept: no universal-newline read), the tree, its links and
        the TOMLs as they were."""
        assert run.result.returncode == 1, run.result.stdout + run.result.stderr
        assert run.result.stderr.splitlines() == [error], run.result.stderr
        assert run.calls == []
        assert run.env_file.read_bytes() == earlier.encode()
        assert run.install_dir_now() == run.install_dir_before
        t = run.env_file.parent.parent
        assert (t / "opt" / "stale.py").read_text() == "an earlier version's\n"
        assert not (t / "opt" / "monitor.py").exists()
        assert _links(t / "opt") | _links(t / "srv") | _links(t / "files") == links
        assert (t / "opt" / "m.toml").read_text() == TOML

    @staticmethod
    def _snapshot(t: Path) -> dict[str, str]:
        return _links(t / "opt") | _links(t / "srv") | _links(t / "files")

    @staticmethod
    def _kept(run: TcpRun, lines: list[str]) -> None:
        """Installed from the archive, the file the comment, the endpoints, then ``lines``,
        byte for byte; nothing on stderr (no file: no grep error either)."""
        assert TestMcp39fConfig._installed(run) == [*NEW_ENDPOINTS, *lines]
        assert run.result.stderr == "", run.result.stderr
        assert run.env_file.read_bytes() == (
            "\n".join([ENV_FILE_COMMENT, *NEW_ENDPOINTS, *lines]) + "\n").encode()
        t = run.env_file.parent.parent
        assert (t / "opt" / "monitor.py").read_text() == "# monitor\n"
        assert not (t / "opt" / "stale.py").exists()

    INSIDE_VALUES = {
        "in-the-tree": "{opt}/m.toml", "missing-in-the-tree": "{opt}/gone.toml",
        "the-tree-itself": "{opt}", "in-tree-link-leading-out": "{opt}/cal/m.toml",
        "outside-link-entering-it": "{t}/srv/l/m.toml", "dot-dot-over-it": "{opt}/../files/m.toml",
        "dot-dot-through-a-sub-directory": "{opt}/sub/../../files/m.toml",
        "quote-inside-in-the-tree": '{opt}/a"b.toml',
        "single-quote-inside-in-the-tree": "{opt}/a'b.toml",
        "equals-inside-in-the-tree": "{opt}/a=b.toml", "dot-dot-above-the-root": "/..{opt}/m.toml",
        "relative": "m.toml", "relative-below": "conf/m.toml", "relative-dot": "./m.toml",
        "relative-leaving": "../files/m.toml", "relative-tilde": "~/m.toml",
    }
    # Values install.sh never writes: refused, not checked, even outside.
    UNWRITTEN_VALUES = {
        "leading-space": " {t}/files/m.toml", "leading-tab": "\t{t}/files/m.toml",
        "trailing-space": "{t}/files/m.toml ", "trailing-tab": "{t}/files/m.toml\t",
        "trailing-cr": "{t}/files/m.toml\r", "cr-inside": "{t}/files/m\r.toml",
        "double-quoted": '"{t}/files/my bench.toml"', "single-quoted": "'{t}/files/m.toml'",
        "double-quoted-in-the-tree": '"{opt}/m.toml"', "backslash": "{t}/files/m\\.toml",
        "backslash-at-the-end": "{t}/files/m.toml\\", "only-a-space": " ",
    }
    SAFE_VALUES = {
        "outside": "{t}/files/m.toml", "space-inside": "{t}/files/my bench.toml",
        "quote-inside": '{t}/files/a"b.toml', "outside-to-outside-link": "{t}/files/out/m.toml",
        "name-extended": "{t}/opt-old/m.toml", "missing-outside": "{t}/files/gone.toml",
        "empty": "",
        # Only a LEADING quote is refused (systemd keeps the others literally);
        # the value is all after the first "=".
        "single-quote-inside": "{t}/files/a'b.toml", "double-quote-at-the-end": '{t}/files/ab"',
        "single-quote-at-the-end": "{t}/files/ab'", "equals-inside": "{t}/files/a=b.toml",
    }

    def _value(self, t: Path, template: str) -> str:
        return template.format(t=t, opt=t / "opt")

    def _error(self, run: TcpRun, driver: str, value: str, kind: str = "inside") -> str:
        var = RECORDS_VARS[driver][0]
        if kind == "inside":
            return KEPT_INSIDE.format(run.env_file, var, value, run.install_dir)
        return KEPT_UNWRITTEN.format(run.env_file, var, _bash_quoted(value), run.install_dir)

    @pytest.mark.parametrize("kind", list(INSIDE_VALUES) + list(UNWRITTEN_VALUES))
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_a_kept_line_the_archive_would_break_is_refused(self, tmp_path, driver, kind):
        # DRIVERS ppk2 only: the line is kept either way. The other driver's
        # line safe, before or after it.
        self._layout(tmp_path)
        unwritten = kind in self.UNWRITTEN_VALUES
        value = self._value(tmp_path, {**self.INSIDE_VALUES, **self.UNWRITTEN_VALUES}[kind])
        other = self._line(self._other(driver), f"{tmp_path}/files/m.toml")
        earlier = self._earlier(*sorted([self._line(driver, value), other]))
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier)
        self._refused(run, earlier,
                      self._error(run, driver, value, "unwritten" if unwritten else "inside"), links)

    @pytest.mark.parametrize("drivers", [None, "", "ppk2", "picoscope", "adecwatts", "mcp39f",
                                         "adecwatts,mcp39f,ppk2"],
                             ids=["drivers-unset", "drivers-empty", "ppk2", "picoscope",
                                  "adecwatts", "mcp39f", "all"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_refused_whatever_drivers(self, tmp_path, driver, drivers):
        self._layout(tmp_path)
        value = f"{tmp_path}/opt/cal/m.toml"
        earlier = self._earlier(self._line(driver, value))
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier, {"DRIVERS": drivers})
        self._refused(run, earlier, self._error(run, driver, value), links)

    @pytest.mark.parametrize(("args", "env"), [
        (["--tcp-service", "--archive", "ARCHIVE"], {}),
        (["--archive=ARCHIVE", "--tcp-service"], {}),
        (["--tcp-service"], {"ARCHIVE": "ARCHIVE"}),
        (["--archive", "ARCHIVE"], {"TCP_SERVICE": "1"}),
        ([], {"TCP_SERVICE": "1", "ARCHIVE": "ARCHIVE"}),
        (["--tcp-service", "--archive", "ARCHIVE", "--ptp", "container"], {"INSTALL_SERVICES": "1"}),
    ], ids=["options", "archive-option-equals-first", "archive-variable", "unit-variable",
            "both-variables", "with-the-services"])
    @pytest.mark.parametrize("archive", ["m.tar.gz", "m.zip", "https://127.0.0.1:9/m.tar.gz"],
                             ids=["tar-gz", "zip", "url"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_refused_however_the_archive_and_the_unit_are_given(self, tmp_path, driver, archive,
                                                                 args, env):
        self._layout(tmp_path)
        value = f"{tmp_path}/srv/l/m.toml"
        earlier = self._earlier(self._line(driver, value))
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier, env, args=args, archive=archive)
        self._refused(run, earlier, self._error(run, driver, value), links)

    def test_parse_args_takes_the_equals_form(self, tmp_path):
        # The control of "archive-option-equals-first" above: --archive=X is
        # an archive install (installed when the kept line is safe).
        self._layout(tmp_path)
        earlier = self._earlier(self._line("mcp39f", f"{tmp_path}/files/m.toml"))
        run = self._run(tmp_path, earlier, args=["--archive=ARCHIVE", "--tcp-service"])
        self._kept(run, [self._line("mcp39f", f"{tmp_path}/files/m.toml")])

    @pytest.mark.parametrize("kind", ["inside", "relative", "unwritten"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_a_non_root_run_gets_the_root_refusal(self, tmp_path, driver, kind):
        # After the root check: the settings file is root's.
        self._layout(tmp_path)
        value = {"inside": f"{tmp_path}/opt/m.toml", "relative": "m.toml",
                 "unwritten": f"'{tmp_path}/opt/m.toml'"}[kind]
        earlier = self._earlier(self._line(driver, value))
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier, root=False)
        self._refused(run, earlier, ROOT_REFUSAL, links)

    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_the_earlier_checks_come_first(self, tmp_path, driver):
        # FORCE_EXTRA's and the given variables' refusals, before the root
        # check, come before it too.
        self._layout(tmp_path)
        value = f"{tmp_path}/opt/m.toml"
        earlier = self._earlier(self._line(driver, value))
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier, {"FORCE_EXTRA": "cm3"})
        self._refused(run, earlier, FORCE_EXTRA_REFUSAL.format("cm3"), links)
        other = self._other(driver)
        missing = f"{tmp_path}/files/missing.toml"
        run = self._run(tmp_path, earlier, {"DRIVERS": f"ppk2,{other}",
                                            RECORDS_VARS[other][0]: missing}, archive="m2.tar.gz")
        unreadable = MV2_UNREADABLE if other == "adecwatts" else MCP39F_UNREADABLE
        self._refused(run, earlier, unreadable.format(missing), links)

    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_both_lines_refused_the_mv2_s_named(self, tmp_path, driver):
        self._layout(tmp_path)
        lines = [self._line("mcp39f", f"{tmp_path}/opt/m.toml"),
                 self._line("adecwatts", f"{tmp_path}/opt/cal/m.toml")]
        earlier = self._earlier(*(lines if driver == "mcp39f" else lines[::-1]))
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier)
        self._refused(run, earlier, self._error(run, "adecwatts", f"{tmp_path}/opt/cal/m.toml"),
                      links)

    @pytest.mark.parametrize(("order", "refused"), [
        (["safe", "bad"], "bad"), (["bad", "safe"], None), (["bad", "bad2"], "bad2"),
        (["safe", "bad", "safe2"], None), (["bad", "safe", "unwritten"], "unwritten"),
        (["unwritten", "safe"], None), (["safe", "empty"], None), (["bad", "empty"], None),
        (["empty", "bad"], "bad"),
    ], ids=["safe-then-bad", "bad-then-safe", "two-bad", "bad-between-safe",
            "unwritten-last", "unwritten-first", "empty-last", "bad-then-empty", "empty-then-bad"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_of_several_lines_the_last_counts(self, tmp_path, driver, order, refused):
        self._layout(tmp_path)
        values = {"safe": f"{tmp_path}/files/m.toml", "safe2": f"{tmp_path}/files/out/m.toml",
                  "bad": f"{tmp_path}/opt/m.toml", "bad2": "relative.toml",
                  "unwritten": f"{tmp_path}/files/m.toml ", "empty": ""}
        lines = [self._line(driver, values[name]) for name in order]
        earlier = self._earlier(lines[0], "MONITORING_DATA_ADDR=0.0.0.0:7001", *lines[1:])
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier)
        if refused is None:
            self._kept(run, [lines[-1]])
        else:
            kind = "unwritten" if refused == "unwritten" else "inside"
            self._refused(run, earlier, self._error(run, driver, values[refused], kind), links)

    LOOK_ALIKES = ["{var}_OLD={v}", "{var}S={v}", "X{var}={v}", "#{var}={v}", "# {var}={v}",
                   "export {var}={v}", " {var}={v}", "\t{var}={v}", "{lower}={v}", "{var} ={v}"]
    LOOK_ALIKE_IDS = ["old-suffix", "plural", "prefixed", "commented", "commented-with-a-space",
                      "export", "leading-space", "leading-tab", "lower-case", "space-before-equals"]

    @pytest.mark.parametrize("before", [None, "safe"], ids=["alone", "after-a-safe-line"])
    @pytest.mark.parametrize("look_alike", LOOK_ALIKES, ids=LOOK_ALIKE_IDS)
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_look_alike_lines_do_not_count(self, tmp_path, driver, look_alike, before):
        # No kept line (install_tcp_service keeps none of them): nothing to
        # refuse, the inside value they hold included.
        self._layout(tmp_path)
        var = RECORDS_VARS[driver][0]
        bad = look_alike.format(var=var, lower=var.lower(), v=f"{tmp_path}/opt/m.toml")
        safe = self._line(driver, f"{tmp_path}/files/m.toml")
        earlier = self._earlier(*([safe] if before else []), bad)
        run = self._run(tmp_path, earlier)
        self._kept(run, [safe] if before else [])

    @pytest.mark.parametrize("kind", list(SAFE_VALUES))
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_a_safe_line_is_kept_verbatim(self, tmp_path, driver, kind):
        # Both drivers' lines kept, the MV2's first, as install_tcp_service
        # writes them.
        self._layout(tmp_path)
        value = self._value(tmp_path, self.SAFE_VALUES[kind])
        other = self._line(self._other(driver), f"{tmp_path}/files/out/m.toml")
        line = self._line(driver, value)
        run = self._run(tmp_path, self._earlier(line, other))
        self._kept(run, [line, other] if driver == "adecwatts" else [other, line])

    @pytest.mark.parametrize("given", ["outside", "empty", "relative-outside"])
    @pytest.mark.parametrize("kept", ["inside", "relative", "unwritten"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_a_given_variable_lifts_the_refusal(self, tmp_path, driver, kept, given):
        # The given value (even empty) replaces the line; the other driver's
        # safe line kept verbatim.
        self._layout(tmp_path)
        start = _start(tmp_path)
        (start / "given.toml").write_text(RECORDS_VARS[driver][1])
        var = RECORDS_VARS[driver][0]
        bad = {"inside": f"{tmp_path}/opt/cal/m.toml", "relative": "m.toml",
               "unwritten": f'"{tmp_path}/opt/m.toml"'}[kept]
        other = self._line(self._other(driver), f"{tmp_path}/files/m.toml")
        value = {"outside": f"{tmp_path}/files/my bench.toml", "empty": "",
                 "relative-outside": "given.toml"}[given]
        env = {var: value, "DRIVERS": f"ppk2,{driver}" if value else "ppk2"}
        run = self._run(tmp_path, self._earlier(self._line(driver, bad), other), env, cwd=start)
        written = {"outside": [f"{var}={tmp_path}/files/my bench.toml"], "empty": [],
                   "relative-outside": [f"{var}={start}/given.toml"]}[given]
        self._kept(run, [*written, other] if driver == "adecwatts" else [other, *written])

    @pytest.mark.parametrize("given", ["outside", "empty"])
    @pytest.mark.parametrize("other_kept", ["inside", "relative", "unwritten"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_the_other_driver_s_line_is_still_refused(self, tmp_path, driver, other_kept, given):
        self._layout(tmp_path)
        var, other = RECORDS_VARS[driver][0], self._other(driver)
        bad = {"inside": f"{tmp_path}/opt/cal/m.toml", "relative": "m.toml",
               "unwritten": f"{tmp_path}/files/m.toml\t"}[other_kept]
        earlier = self._earlier(self._line(driver, f"{tmp_path}/opt/m.toml"), self._line(other, bad))
        links = self._snapshot(tmp_path)
        value = f"{tmp_path}/files/my bench.toml" if given == "outside" else ""
        run = self._run(tmp_path, earlier, {var: value, "DRIVERS": f"ppk2,{driver}"})
        self._refused(run, earlier, self._error(
            run, other, bad, "unwritten" if other_kept == "unwritten" else "inside"), links)

    @pytest.mark.parametrize("kind", ["inside", "relative", "unwritten"])
    @pytest.mark.parametrize("archive", ["none", "set-but-empty"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_without_an_archive_the_line_is_kept_verbatim(self, tmp_path, driver, archive, kind):
        # A clone keeps the tree: the line kept as before.
        self._layout(tmp_path)
        value = {"inside": f"{tmp_path}/opt/cal/m.toml", "relative": "m.toml",
                 "unwritten": f"'{tmp_path}/opt/m.toml'"}[kind]
        line = self._line(driver, value)
        run = _tcp_main(tmp_path, ["--tcp-service"],
                        {"DRIVERS": "ppk2", **ENDPOINTS,
                         **({"ARCHIVE": ""} if archive == "set-but-empty" else {})},
                        earlier=self._earlier(line))
        assert TestMcp39fConfig._installed(run) == [*NEW_ENDPOINTS, line]
        assert run.env_file.read_bytes() == (
            "\n".join([ENV_FILE_COMMENT, *NEW_ENDPOINTS, line]) + "\n").encode()
        assert ["git", "clone", REPO_URL, str(tmp_path / "opt")] in run.calls, run.calls

    @pytest.mark.parametrize("unit", [([], {}), ([], {"TCP_SERVICE": "0"}),
                                      ([], {"TCP_SERVICE": "true"}), ([], {"TCP_SERVICE": ""})],
                             ids=["no-flag", "tcp-service-0", "tcp-service-true",
                                  "tcp-service-empty"])
    @pytest.mark.parametrize("driver", ["adecwatts", "mcp39f"])
    def test_without_the_unit_nothing_is_refused_or_rewritten(self, tmp_path, driver, unit):
        self._layout(tmp_path)
        args, env = unit
        earlier = self._earlier(self._line(driver, f"{tmp_path}/opt/m.toml"),
                                self._line(self._other(driver), "relative.toml"))
        run = self._run(tmp_path, earlier, env, args=[*args, "--archive", "ARCHIVE"])
        assert run.result.returncode == 0, run.result.stderr
        assert run.env_file.read_bytes() == earlier.encode()
        assert not [call for call in run.calls if call[0] == "systemctl"], run.calls
        assert (tmp_path / "opt" / "monitor.py").read_text() == "# monitor\n"

    @pytest.mark.parametrize("earlier", [
        None, "", f"{ENV_FILE_COMMENT}\nMONITORING_CONTROL_ADDR=0.0.0.0:7000\n",
        "MONITORING_ADECWATTS_CONFIG=\nMONITORING_MCP39F_CONFIG=\n",
    ], ids=["no-file", "empty-file", "no-line", "empty-values"])
    def test_no_file_no_line_or_an_empty_value_refuses_nothing(self, tmp_path, earlier):
        self._layout(tmp_path)
        run = self._run(tmp_path, earlier)
        self._kept(run, ["MONITORING_ADECWATTS_CONFIG=", "MONITORING_MCP39F_CONFIG="]
                   if earlier and "CONFIG=" in earlier else [])

    # ---- the order: before any change (the call log's control:
    # TestAdecwattsConfig.test_the_call_log_sees_calls_a_trace_would_miss).

    @pytest.mark.parametrize("safe", [True, False], ids=["control-safe", "refused"])
    def test_before_the_download(self, tmp_path, safe):
        self._layout(tmp_path)
        value = f"{tmp_path}/files/m.toml" if safe else f"{tmp_path}/opt/m.toml"
        earlier = self._earlier(self._line("mcp39f", value))
        run = self._run(tmp_path, earlier, archive="https://127.0.0.1:9/m.tar.gz")
        curl = [call for call in run.calls if call[0] == "curl"]
        if safe:
            # The download tried (the stub fetches nothing: not found).
            assert curl and curl[0][-1] == "https://127.0.0.1:9/m.tar.gz", run.calls
            assert run.result.returncode == 1
        else:
            assert curl == [] and run.calls == []
            assert run.result.stderr.splitlines() == [self._error(run, "mcp39f", value)]

    @staticmethod
    def _path_without(t: Path, name: str) -> str:
        """A PATH holding every command of this one but ``name``."""
        farm = t / "path-farm"
        farm.mkdir()
        for directory in os.environ["PATH"].split(os.pathsep):
            if not directory or not os.path.isdir(directory):
                continue
            for entry in os.listdir(directory):
                source = os.path.join(directory, entry)
                if entry == name or (farm / entry).exists() or (farm / entry).is_symlink():
                    continue
                if os.path.isfile(source) and os.access(source, os.X_OK):
                    (farm / entry).symlink_to(source)
        return str(farm)

    @pytest.mark.parametrize("safe", [True, False], ids=["control-safe", "refused"])
    def test_before_any_apt_call(self, tmp_path, safe):
        # A .zip without unzip: ensure_unzip runs apt-get (stubbed, logged).
        self._layout(tmp_path)
        value = f"{tmp_path}/files/m.toml" if safe else "m.toml"
        earlier = self._earlier(self._line("adecwatts", value))
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier, {"PATH": self._path_without(tmp_path, "unzip")},
                        archive="m.zip")
        if safe:
            assert ["apt-get", "update"] in run.calls, run.calls
        else:
            self._refused(run, earlier, self._error(run, "adecwatts", value), links)

    @pytest.mark.parametrize("safe", [True, False], ids=["control-safe", "refused"])
    def test_before_the_ptp_stack_s_queries(self, tmp_path, safe):
        # With the services, check_ptp_stack queries systemctl (logged by the
        # stub) before the install: the refusal comes before it.
        self._layout(tmp_path)
        value = f"{tmp_path}/files/m.toml" if safe else f"{tmp_path}/opt/m.toml"
        earlier = self._earlier(self._line("mcp39f", value))
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier, {"INSTALL_SERVICES": "1", "STOP_HOST_PTP": "1"},
                        args=["--tcp-service", "--archive", "ARCHIVE", "--ptp", "container"])
        if safe:
            assert run.calls and run.calls[0][0] == "systemctl", run.calls
        else:
            self._refused(run, earlier, self._error(run, "mcp39f", value), links)

    def test_the_install_directory_is_named_as_given(self, tmp_path):
        # Under a linked parent: the refusal names INSTALL_DIR as given, the
        # walk compares with it resolved.
        self._layout(tmp_path)
        (tmp_path / "lp").symlink_to(tmp_path)
        value = f"{tmp_path}/opt/cal/m.toml"
        earlier = self._earlier(self._line("adecwatts", value))
        links = self._snapshot(tmp_path)
        run = self._run(tmp_path, earlier, install_dir=tmp_path / "lp" / "opt")
        assert run.install_dir == tmp_path / "lp" / "opt"
        self._refused(run, earlier, KEPT_INSIDE.format(
            run.env_file, ADECWATTS_VAR, value, tmp_path / "lp" / "opt"), links)


# The board's model file; CI's container and the x86_64 dev PC have none.
DEVICE_TREE_MODEL = Path("/proc/device-tree/model")


def require_no_device_tree() -> None:
    """Skip (fail in CI) when this host has a device tree: the cases need its absence."""
    if DEVICE_TREE_MODEL.exists():
        skip_unless_ci(f"{DEVICE_TREE_MODEL} exists on this host")


def _kernel_model(model: str) -> bytes:
    """A device-tree model file as the kernel writes it: the model, then a NUL."""
    return model.encode() + b"\0"


# (test-hardener) Other models of the same classes, a Pi 5 and a compute module
# of neither (tests/test_setup_sh.py's board classes): "Compute Module 4" or "5"
# anywhere in the model decides, whatever the revision or variant.
CM4_REV_1_0 = "Raspberry Pi Compute Module 4 Rev 1.0"
CM5_LITE = "Raspberry Pi Compute Module 5 Lite Rev 1.0"
CM3_PLUS = "Raspberry Pi Compute Module 3 Plus Rev 1.0"
PI5 = "Raspberry Pi 5 Model B Rev 1.0"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestDeviceTreeModel:
    """With /proc/device-tree/model present, install.sh's own board_model reads it, its
    NUL dropped, and the uv extra follows it (C17: the read unchanged). The file is
    faked for the child alone (``device_tree_support``, bwrap)."""

    @pytest.mark.parametrize("model", [CM4, CM5, PI4B])
    def test_its_board_model_prints_the_model_without_its_nul(self, tmp_path, model):
        result = subprocess.run(
            [*fake_device_tree(tmp_path, _kernel_model(model)), "bash", "-c",
             f"source {shlex.quote(str(INSTALL_SH))}; board_model; "
             'echo "|status=$?"'],
            env={"PATH": os.environ["PATH"]}, stdin=subprocess.DEVNULL, capture_output=True,
            check=False, timeout=60)
        assert (result.returncode, result.stdout, result.stderr) == (
            0, model.encode() + b"|status=0\n", b"")

    @pytest.mark.parametrize(("model", "sync"), [
        (CM4, ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --no-dev"]),
        (CM5, ["ensure_swig", "uv sync --extra cm5 --extra ppk2 --no-dev"]),
        (PI4B, ["uv sync --extra ppk2 --no-dev"]),
        (CM4_REV_1_0, ["ensure_swig", "uv sync --extra cm4 --extra ppk2 --no-dev"]),
        (CM5_LITE, ["ensure_swig", "uv sync --extra cm5 --extra ppk2 --no-dev"]),
        (CM3_PLUS, ["uv sync --extra ppk2 --no-dev"]),
        (PI5, ["uv sync --extra ppk2 --no-dev"]),
        ("", ["uv sync --extra ppk2 --no-dev"]),
    ], ids=["cm4", "cm5", "rpi4", "cm4-rev-1.0", "cm5-lite", "cm3-plus", "pi5", "empty-model"])
    def test_an_install_syncs_the_extra_of_the_model(self, tmp_path, model, sync):
        prefix = fake_device_tree(tmp_path, _kernel_model(model))
        install_dir = tmp_path
        result, commands = call(f"INSTALL_DIR={install_dir}; main", {"INSTALL_SERVICES": "0"},
                                model=None, prefix=prefix)
        assert result.returncode == 0, result.stderr
        assert result.stderr == "", result.stderr
        assert f"Detected model: {model or 'unknown'}" in result.stdout.splitlines()
        assert commands == [
            f"git clone {REPO_URL} {install_dir}",
            f"git -C {install_dir} submodule update --init --recursive -- ppk2",
            *sync,
            "install_cli",
        ]

    def test_an_empty_force_extra_leaves_a_cm4_model_unread(self, tmp_path):
        # The Docker build's case (FORCE_EXTRA="${GPIO_EXTRA}" empty) on a host
        # whose model is a CM4's: no GPIO extra, no lgpio build tools.
        prefix = fake_device_tree(tmp_path, _kernel_model(CM4))
        result, commands = call(f"INSTALL_DIR={tmp_path}; resolve_drivers; setup_python_env",
                                {"FORCE_EXTRA": ""}, model=None, prefix=prefix)
        assert result.returncode == 0, result.stderr
        assert commands == ["uv sync --extra ppk2 --no-dev"]
        assert "Detected model" not in result.stdout


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestNoDeviceTree:
    """On a host without /proc/device-tree/model, install.sh's own board_model is silent
    (C17): nothing on stdout or stderr, status 0, the model empty.

    The input redirection used to fail before its ``2>/dev/null`` applied, so
    bash printed ``/proc/device-tree/model: No such file or directory`` with
    the script's line number. Every other test stubs board_model.
    """

    def test_its_board_model_is_silent(self):
        require_no_device_tree()
        result = subprocess.run(
            ["bash", "-c", f"source {shlex.quote(str(INSTALL_SH))}; board_model; "
                           'echo "status=$?"'],
            env={"PATH": os.environ["PATH"]}, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, check=False, timeout=60)
        assert (result.returncode, result.stdout, result.stderr) == (0, "status=0\n", "")

    @pytest.mark.parametrize("env", [{}, {"DRIVERS": "ppk2,picoscope", "INSTALL_DEV": "1"}],
                             ids=["default", "both-dev"])
    def test_an_install_reads_no_model_and_says_nothing_of_it(self, tmp_path, env):
        # The model read (FORCE_EXTRA unset), none found: no GPIO extra, no
        # lgpio build tools, as with an empty model; no device-tree message.
        require_no_device_tree()
        result, commands = call(f"INSTALL_DIR={tmp_path}; main",
                                {"INSTALL_SERVICES": "0", **env}, model=None)
        assert result.returncode == 0, result.stderr
        assert "device-tree" not in result.stdout + result.stderr, result.stderr
        assert result.stderr == "", result.stderr
        drivers = env.get("DRIVERS", "ppk2").split(",")
        submodules = " ".join("picoscope_mso" if d == "picoscope" else d for d in drivers)
        assert commands == [
            f"git clone {REPO_URL} {tmp_path}",
            f"git -C {tmp_path} submodule update --init --recursive -- {submodules}",
            "uv sync " + " ".join(f"--extra {d}" for d in drivers)
            + (" --group dev" if env.get("INSTALL_DEV") else " --no-dev"),
            "install_cli",
        ]


# ---------------------------------------------- the archive URL's download ----

# What main runs after the download that would change the host: each logged to
# a file (a command substitution cannot hide one).
DOWNLOAD_LATER = ("git", "uv", "ensure_swig", "install_cli", "install_testptp", "install_service",
                  "install_ptp_client_services", "install_tcp_service", "runuser", "apt-get",
                  "apt", "systemctl", "docker", "ln")
ARCHIVE_HOW = {"option": lambda url: ["--archive", url],
               "option-equals": lambda url: [f"--archive={url}"],
               "variable": lambda url: []}


@dataclass
class DownloadRun:
    """install.sh's main with an archive URL: what it did."""

    result: subprocess.CompletedProcess
    curl: list[list[str]]        # each curl call's argv
    later: list[list[str]]       # each later system-changing call's argv, in order
    tmpdir: Path                 # TMPDIR: the installer's temporary directories go there
    install_dir: Path
    before: dict[str, bytes | str]

    def tree(self) -> dict[str, bytes | str]:
        return _files_of(self.install_dir)


def _files_of(root: Path) -> dict[str, bytes | str]:
    """Every entry under ``root``: a file's bytes, ``<dir>`` for a directory."""
    return {str(path.relative_to(root)): "<dir>" if path.is_dir() else path.read_bytes()
            for path in sorted(root.rglob("*"))}


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
class TestArchiveDownload:
    """An http(s) ARCHIVE is downloaded bounded and checked (commit C1).

    curl ``--fail --location --retry 3 --connect-timeout 10 --max-time 600
    --retry-max-time 900``, the body into a file of the installer's temporary
    directory, ``--write-out '%{http_code}'``, the URL last. Success needs curl's
    exit 0 AND a final 2xx, then the archive is unpacked as before; any other
    outcome exits 1 with ``[ERROR] Archive <reason> (URL: <url>, HTTP: <status>,
    curl exit: <rc>).`` and nothing after it runs: no install directory change,
    no uv/apt/systemctl/docker/git call (as when curl is missing). A local path
    never calls curl. install-docker.sh's: TestArchiveDownload there.
    """

    def _run(self, t: Path, url: str, *, how: str = "option", **curl) -> DownloadRun:
        log, later = t / "curl.log", t / "later.log"
        write_curl_stub(t / "curl-bin", log, **curl)
        opt = t / "opt"
        opt.mkdir()
        (opt / "stale.py").write_text("an earlier version's\n")
        (opt / "bin").mkdir()
        (opt / "bin" / "uv").write_text("uv")
        tmpdir = t / "tmpdir"
        tmpdir.mkdir()
        before = _files_of(opt)
        record = ('_record() { local arg; { printf %s "$1"; shift; for arg in "$@"; do '
                  'printf " %q" "$arg"; done; echo; } >> ' + shlex.quote(str(later)) + "; }")
        env = {"PATH": f"{t / 'curl-bin'}{os.pathsep}{os.environ['PATH']}",
               "INSTALL_SERVICES": "0", "TMPDIR": str(tmpdir),
               **({"ARCHIVE": url} if how == "variable" else {})}
        result, _ = call("\n".join([
            CURL_RAN_TO_STDOUT,
            record, *[f'{name}() {{ _record {name} "$@"; }}' for name in DOWNLOAD_LATER],
            f"INSTALL_DIR={shlex.quote(str(opt))}",
            f"main {shlex.join(ARCHIVE_HOW[how](url))}"]), env)
        calls = ([shlex.split(line) for line in later.read_text().splitlines()]
                 if later.exists() else [])
        return DownloadRun(result, curl_calls(log), calls, tmpdir, opt, before)

    @staticmethod
    def _archive(t: Path) -> Path:
        source = t / "source"
        _tree(source / "monitoring")
        return _pack(source, t / "m.tar.gz")

    @staticmethod
    def _installed(run: DownloadRun) -> None:
        """Unpacked and installed as before: the tree replaced (bin/ kept), uv then the CLI."""
        assert run.result.returncode == 0, run.result.stdout + run.result.stderr
        assert run.result.stderr == "", run.result.stderr
        assert run.tree() == {"bin": "<dir>", "bin/uv": b"uv", "install.sh": b"#!/bin/sh\n",
                              "monitor.py": b"# monitor\n", "ppk2": "<dir>",
                              "ppk2/ppk2.py": b"# driver\n"}
        assert run.later == [["uv", "sync", "--extra", "ppk2", "--no-dev"], ["install_cli"]]
        assert sorted(run.tmpdir.rglob("*")) == []

    @staticmethod
    def _failed(run: DownloadRun, error: str) -> None:
        """Exit 1, ``error`` the installer's only stderr line (curl's own one aside),
        one download, then nothing: no later call, the install directory as it was."""
        assert run.result.returncode == 1, run.result.stdout + run.result.stderr
        assert installer_lines(run.result.stderr) == [error], run.result.stderr
        assert len(run.curl) == 1, run.curl
        assert run.later == [], run.later
        assert run.tree() == run.before
        assert "Installing" not in run.result.stdout, run.result.stdout
        # Nothing left in the temporary directory, the download included.
        assert sorted(run.tmpdir.rglob("*")) == []

    def _policy(self, run: DownloadRun, url: str) -> None:
        """One curl call with the bounded policy, its body into the temporary directory,
        announced on stdout before it ran."""
        assert len(run.curl) == 1, run.curl
        assert_announced_before_curl(run.result.stdout, url)
        output = assert_bounded_download(run.curl[0], url)
        assert output.is_absolute(), output
        assert output.is_relative_to(run.tmpdir), (output, run.tmpdir)

    # ---- success: exit 0 AND a final 2xx

    @pytest.mark.parametrize("how", list(ARCHIVE_HOW))
    @pytest.mark.parametrize("status", SUCCESSES)
    def test_a_final_2xx_with_curl_exit_0_installs(self, tmp_path, status, how):
        run = self._run(tmp_path, SCRIPTED_URL, how=how, http=status,
                        body=self._archive(tmp_path))
        self._policy(run, SCRIPTED_URL)
        self._installed(run)

    def test_the_url_is_given_whole_and_last(self, tmp_path):
        # A query string: the URL as given is curl's last argument (the
        # format is read without it).
        url = "https://127.0.0.1:9/m.tar.gz?token=a&x=1"
        run = self._run(tmp_path, url, http="200", body=self._archive(tmp_path))
        self._policy(run, url)
        self._installed(run)

    def test_a_local_path_never_calls_curl(self, tmp_path):
        archive = self._archive(tmp_path)
        run = self._run(tmp_path, str(archive), http="503", rc=22)
        assert run.curl == []
        assert "Downloading" not in run.result.stdout, run.result.stdout
        self._installed(run)

    # ---- failure: exit 1, one line, nothing after

    @pytest.mark.parametrize(("rc", "status", "body", "reason", "shown"),
                             [case[1:] for case in FAILURES], ids=FAILURE_IDS)
    def test_a_failed_download_stops_before_any_change(self, tmp_path, rc, status, body, reason,
                                                       shown):
        run = self._run(tmp_path, SCRIPTED_URL, rc=rc, http=status,
                        body=self._archive(tmp_path) if body else None)
        self._policy(run, SCRIPTED_URL)
        self._failed(run, expected_error(reason, SCRIPTED_URL, shown, rc))

    @pytest.mark.parametrize("how", list(ARCHIVE_HOW))
    @pytest.mark.parametrize(("rc", "status", "reason"), [
        (22, "200", FAILURE), (0, "503", TRANSIENT), (0, "404", NOT_2XX)],
        ids=["exit-22-2xx", "exit-0-503", "exit-0-404"])
    def test_however_the_url_is_given(self, tmp_path, how, rc, status, reason):
        run = self._run(tmp_path, SCRIPTED_URL, how=how, rc=rc, http=status,
                        body=self._archive(tmp_path))
        self._policy(run, SCRIPTED_URL)
        self._failed(run, expected_error(reason, SCRIPTED_URL, status, rc))

    # ---- a real curl against a loopback peer

    def test_real_curl_follows_redirects_to_a_final_2xx(self, tmp_path):
        body = self._archive(tmp_path).read_bytes()
        with serve([(301, {"Location": "/moved/m.tar.gz"}, b"moved"),
                    (302, {"Location": "/final/m.tar.gz"}, b"found"),
                    (200, {}, body)]) as (base, requests):
            run = self._run(tmp_path, f"{base}/m.tar.gz", real=True)
        assert requests == ["/m.tar.gz", "/moved/m.tar.gz", "/final/m.tar.gz"]
        self._policy(run, f"{base}/m.tar.gz")
        self._installed(run)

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
            run = self._run(tmp_path, f"{base}/m.tar.gz", real=True)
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
        # refused by curl, never fetched.
        archive = self._archive(tmp_path)
        with serve([(302, {"Location": archive.as_uri()}, b"elsewhere")]) as (base, requests):
            run = self._run(tmp_path, f"{base}/m.tar.gz", real=True)
        assert requests == ["/m.tar.gz"]
        self._policy(run, f"{base}/m.tar.gz")
        # curl: exit 1 (unsupported protocol), the 302 its last response.
        self._failed(run, expected_error(FAILURE, f"{base}/m.tar.gz", "302", 1))

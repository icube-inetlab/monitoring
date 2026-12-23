"""The rule of the shellcheck tests (ADR 0019, amendment 1, item 4).

In CI (``CI`` set and not empty) a missing shellcheck fails the test, since the
``pytest`` job installs it; elsewhere it skips; present, it runs
``shellcheck -S error <script>``, bounded, in CI or not.

Checked twice: ``shellcheck_support`` called directly, and the scripts'
shellcheck tests (``SHELLCHECK_TESTS``) run by a child pytest.
Each run sees a PATH without the host's shellcheck: an empty directory, a
directory holding only ``bash`` and ``sh`` (the scripts' tests need them), or a stub
shellcheck that logs its arguments and exits with a given status.
"""

import os
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import shellcheck_support
from shellcheck_support import shellcheck_at_error_level

REPO_ROOT = Path(__file__).resolve().parent.parent
CHILD_TIMEOUT_S = 120
# The former CI's forge, which the CI message must no longer name; split so the
# tests tree itself never spells it.
FORMER_FORGE = "git" + "lab"
# The whole CI message, as a literal: a substring check let a message name the
# right file but another job (ruff, wizard-run) or no job at all.
CI_MESSAGE = ("shellcheck is required in CI (CI is set) but is not on PATH: "
              "the pytest job of .github/workflows/ci.yml installs it")
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
SHELLCHECK_TESTS = {
    "tests/test_setup_sh.py::test_setup_sh_shellcheck_clean_at_error_level":
        REPO_ROOT / "setup.sh",
    "tests/test_install_sh.py::test_install_sh_shellcheck_clean_at_error_level":
        REPO_ROOT / "install.sh",
    "tests/test_pps_enable_sh.py::test_pps_enable_sh_shellcheck_clean_at_error_level":
        REPO_ROOT / "services" / "pps-enable.sh",
    "tests/test_entrypoint_sh.py::test_entrypoint_sh_shellcheck_clean_at_error_level":
        REPO_ROOT / "docker" / "entrypoint.sh",
}


def stub_shellcheck(directory: Path, log: Path, status: int = 0, finding: str = "",
                    then: str = "") -> None:
    """A shellcheck in ``directory`` that logs its arguments (tab-separated, one
    line per run) to ``log``, prints ``finding``, runs ``then``, exits ``status``."""
    directory.mkdir(exist_ok=True)
    stub = directory / "shellcheck"
    stub.write_text(
        "#!/bin/sh\n"
        f"{{ printf '%s' \"$1\"; shift; for a in \"$@\"; do printf '\\t%s' \"$a\"; done; "
        f"printf '\\n'; }} >> '{log}'\n"
        f"printf '%s' '{finding}'\n"
        f"{then}\n"
        f"exit {status}\n")
    stub.chmod(0o755)


def runs(log: Path) -> list[list[str]]:
    """The stub's runs, each its argument list."""
    if not log.exists():
        return []
    return [line.split("\t") for line in log.read_text().splitlines()]


def outcome(call) -> tuple[str, str]:
    """What ``call`` did to the calling test: skipped, xfailed, failed or returned,
    with the message."""
    try:
        call()
    except pytest.skip.Exception as exc:
        return "skipped", str(exc)
    except pytest.xfail.Exception as exc:
        # A subclass of pytest.fail.Exception, yet an xfail never fails the run.
        return "xfailed", str(exc)
    except pytest.fail.Exception as exc:
        return "failed", str(exc)
    return "returned", ""


@pytest.fixture
def without_shellcheck(tmp_path, monkeypatch):
    """PATH is one empty directory: no shellcheck anywhere."""
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))


class TestMissingShellcheck:
    @pytest.mark.usefixtures("without_shellcheck")
    def test_outside_ci_it_skips(self, monkeypatch, tmp_path):
        monkeypatch.delenv("CI", raising=False)
        result, message = outcome(lambda: shellcheck_at_error_level(tmp_path / "x.sh"))
        assert (result, message) == ("skipped", "shellcheck not installed")

    @pytest.mark.usefixtures("without_shellcheck")
    def test_an_empty_ci_is_not_ci_it_skips(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CI", "")
        result, message = outcome(lambda: shellcheck_at_error_level(tmp_path / "x.sh"))
        assert (result, message) == ("skipped", "shellcheck not installed")

    @pytest.mark.usefixtures("without_shellcheck")
    # "false" is CI too (ci_support's rule, which shellcheck_support shares).
    @pytest.mark.parametrize("ci", ["true", "false", "1"])
    def test_in_ci_it_fails_naming_the_ci_job(self, monkeypatch, tmp_path, ci):
        monkeypatch.setenv("CI", ci)
        result, message = outcome(lambda: shellcheck_at_error_level(tmp_path / "x.sh"))
        assert result == "failed"
        assert "shellcheck is required in CI" in message
        assert ".github/workflows/ci.yml" in message
        assert f".{FORMER_FORGE}-ci.yml" not in message
        assert FORMER_FORGE not in message.lower()
        assert message == CI_MESSAGE


def workflow_jobs(text: str) -> dict[str, str]:
    """The jobs of a GitHub Actions workflow, each name mapped to its block: the
    two-space keys under ``jobs:``, each up to the next one (no YAML parser here)."""
    jobs: dict[str, list[str]] = {}
    current = None
    in_jobs = False
    for line in text.splitlines():
        if not line.startswith(" ") and line.strip():
            in_jobs = line.rstrip() == "jobs:"
            current = None
        elif in_jobs and line.startswith("  ") and not line.startswith("   ") \
                and line.rstrip().endswith(":") and not line.lstrip().startswith("#"):
            current = line.strip()[:-1]
            jobs[current] = []
        elif current is not None:
            jobs[current].append(line)
    return {name: "\n".join(block) for name, block in jobs.items()}


class TestTheCiMessageNamesTheRightJob:
    """The job the message names is the one that installs shellcheck."""

    def test_the_pytest_job_of_the_workflow_installs_shellcheck(self):
        jobs = workflow_jobs(CI_WORKFLOW.read_text())
        # The parser found the jobs (an empty map would make the check below vacuous).
        assert {"pytest", "ruff"} <= set(jobs), sorted(jobs)
        installing = {
            name for name, block in jobs.items()
            if any(line.strip().startswith("apt-get install")
                   and "shellcheck" in line.split()
                   for line in block.splitlines())}
        assert "pytest" in installing, installing


class TestShellcheckPresent:
    @pytest.mark.parametrize("ci", [None, "", "true"])
    def test_it_runs_once_at_error_level_on_the_script(self, monkeypatch, tmp_path, ci):
        log = tmp_path / "log"
        stub_shellcheck(tmp_path / "bin", log)
        monkeypatch.setenv("PATH", str(tmp_path / "bin"))
        if ci is None:
            monkeypatch.delenv("CI", raising=False)
        else:
            monkeypatch.setenv("CI", ci)
        script = tmp_path / "my script.sh"
        result = shellcheck_at_error_level(script)
        assert result.returncode == 0
        assert runs(log) == [["-S", "error", str(script)]]

    def test_its_status_and_findings_come_back(self, monkeypatch, tmp_path):
        log = tmp_path / "log"
        stub_shellcheck(tmp_path / "bin", log, status=1, finding="SC2168 (error)")
        monkeypatch.setenv("PATH", str(tmp_path / "bin"))
        monkeypatch.setenv("CI", "true")
        result = shellcheck_at_error_level(tmp_path / "x.sh")
        assert (result.returncode, result.stdout) == (1, "SC2168 (error)")

    def test_a_hanging_shellcheck_is_cut_off(self, monkeypatch, tmp_path):
        # The shipped bound is a number, cutting a hang before the child pytest's own.
        shipped = shellcheck_support.TIMEOUT_S
        assert isinstance(shipped, int | float) and 0 < shipped < CHILD_TIMEOUT_S, shipped
        stub_shellcheck(tmp_path / "bin", tmp_path / "log", then="exec sleep 30")
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setattr(shellcheck_support, "TIMEOUT_S", 1)
        start = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            shellcheck_at_error_level(tmp_path / "x.sh")
        assert time.monotonic() - start < 10


def run_shellcheck_tests(tmp_path: Path, path: Path, ci: str | None) -> dict[str, tuple[str, str]]:
    """``SHELLCHECK_TESTS`` run by a child pytest with PATH=``path``; each node id
    mapped to its outcome (passed, skipped, failed, error) and message."""
    report = tmp_path / "report.xml"
    # Neither the outer run's CI nor its PYTEST_ADDOPTS (a -k would deselect them).
    env = {key: value for key, value in os.environ.items()
           if key not in ("CI", "PYTEST_ADDOPTS")}
    env["PATH"] = str(path)
    if ci is not None:
        env["CI"] = ci
    child = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q",
         f"--junitxml={report}", *SHELLCHECK_TESTS],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
        timeout=CHILD_TIMEOUT_S)
    assert report.exists(), child.stdout + child.stderr
    outcomes = {}
    for case in ET.parse(report).iter("testcase"):
        node = f"tests/{case.get('classname').split('.')[-1]}.py::{case.get('name')}"
        result, message = "passed", ""
        for tag in ("skipped", "failure", "error"):
            element = case.find(tag)
            if element is not None:
                result = {"failure": "failed"}.get(tag, tag)
                message = element.get("message", "")
        outcomes[node] = (result, message)
    return outcomes


@pytest.fixture
def shells_only(tmp_path) -> Path:
    """A directory holding only ``bash`` and ``sh``, which the scripts' tests require."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("bash", "sh"):
        shell = shutil.which(name)
        if shell is None:
            pytest.skip(f"{name} not available")
        (bin_dir / name).symlink_to(shell)
    return bin_dir


class TestTheShellcheckTests:
    """Each of ``SHELLCHECK_TESTS`` follows the rule."""

    def test_without_shellcheck_outside_ci_all_skip(self, tmp_path, shells_only):
        outcomes = run_shellcheck_tests(tmp_path, shells_only, ci=None)
        assert outcomes == {
            node: ("skipped", "shellcheck not installed") for node in SHELLCHECK_TESTS}

    def test_without_shellcheck_in_ci_all_fail_naming_the_ci_job(self, tmp_path, shells_only):
        outcomes = run_shellcheck_tests(tmp_path, shells_only, ci="true")
        assert {node: result for node, (result, _) in outcomes.items()} == {
            node: "failed" for node in SHELLCHECK_TESTS}
        for _, message in outcomes.values():
            assert "shellcheck is required in CI" in message
            assert ".github/workflows/ci.yml" in message
            assert f".{FORMER_FORGE}-ci.yml" not in message
            assert FORMER_FORGE not in message.lower()
            # junit's message: pytest's "Failed: " then the test's own text.
            assert message == f"Failed: {CI_MESSAGE}"

    @pytest.mark.parametrize("ci", [None, "true"])
    def test_with_shellcheck_each_runs_it_on_its_script(self, tmp_path, shells_only, ci):
        log = tmp_path / "log"
        stub_shellcheck(shells_only, log)
        outcomes = run_shellcheck_tests(tmp_path, shells_only, ci=ci)
        assert {node: result for node, (result, _) in outcomes.items()} == {
            node: "passed" for node in SHELLCHECK_TESTS}
        assert sorted(runs(log)) == sorted(
            ["-S", "error", str(script)] for script in SHELLCHECK_TESTS.values())

    def test_a_finding_fails_all(self, tmp_path, shells_only):
        stub_shellcheck(shells_only, tmp_path / "log", status=1, finding="SC2168 (error)")
        outcomes = run_shellcheck_tests(tmp_path, shells_only, ci=None)
        assert {node: result for node, (result, _) in outcomes.items()} == {
            node: "failed" for node in SHELLCHECK_TESTS}
        for _, message in outcomes.values():
            assert "SC2168 (error)" in message

    def test_an_unreadable_script_fails_all(self, tmp_path, shells_only):
        # As real shellcheck on a missing file: status 2, its error on stderr only.
        stub_shellcheck(shells_only, tmp_path / "log", status=2,
                        then="printf '%s' 'openBinaryFile: does not exist' >&2")
        outcomes = run_shellcheck_tests(tmp_path, shells_only, ci=None)
        assert {node: result for node, (result, _) in outcomes.items()} == {
            node: "failed" for node in SHELLCHECK_TESTS}
        for _, message in outcomes.values():
            assert "openBinaryFile: does not exist" in message

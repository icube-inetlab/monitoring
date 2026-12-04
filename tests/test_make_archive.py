"""Checks for make-archive.sh, the builder of install.sh's --archive (ADR 0016).

Each test builds a small git repository with a driver submodule in a temporary
directory, copies the builder into it, and runs it there; the repository's own
checkout is never archived.
"""

import os
import shlex
import shutil
import signal
import subprocess
import tarfile
import time
import zipfile
from pathlib import Path

import pytest

from signal_support import terminal_signals

REPO_ROOT = Path(__file__).resolve().parent.parent
MAKE_ARCHIVE = REPO_ROOT / "make-archive.sh"
INSTALL_SH = REPO_ROOT / "install.sh"

pytestmark = pytest.mark.skipif(shutil.which("git") is None or shutil.which("bash") is None,
                                reason="git or bash not available")

# Git without the developer's configuration (signing, hooks, ...), and allowed
# to add a submodule from a local path.
GIT_ENV = {
    "PATH": os.environ["PATH"], "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow",
    "GIT_CONFIG_VALUE_0": "always",
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, capture_output=True, text=True,
                          check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    """A project with monitor.py, an executable install.sh, the builder, report data,
    an unversioned CLAUDE.md, and the ppk2 driver as a submodule."""
    driver = tmp_path / "driver"
    driver.mkdir()
    git(driver, "init", "-q")
    (driver / "ppk2.py").write_text("# driver\n")
    (driver / "LICENSE").write_text("GPL-2.0\n")
    git(driver, "add", ".")
    git(driver, "commit", "-qm", "driver")

    project = tmp_path / "project"
    project.mkdir()
    git(project, "init", "-q")
    (project / "monitor.py").write_text("# monitor\n")
    (project / "install.sh").write_text("#!/bin/sh\n")
    (project / "install.sh").chmod(0o755)
    shutil.copy2(MAKE_ARCHIVE, project / "make-archive.sh")
    (project / "documentation" / "data").mkdir(parents=True)
    (project / "documentation" / "data" / "run.csv").write_text("1;2\n")
    (project / "documentation" / "report.md").write_text("# report\n")
    git(project, "submodule", "add", "-q", str(driver), "ppk2")
    git(project, "add", ".")
    git(project, "commit", "-qm", "project")
    (project / "CLAUDE.md").write_text("local only\n")
    return project


def build(project: Path, output: str) -> subprocess.CompletedProcess:
    return subprocess.run(["./make-archive.sh", "-o", output], cwd=project, env=GIT_ENV,
                          capture_output=True, text=True, check=False)


def members(archive: Path) -> dict[str, int]:
    """Each file of ``archive`` and its permission bits."""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as packed:
            return {info.filename: (info.external_attr >> 16) & 0o777
                    for info in packed.infolist() if not info.is_dir()}
    with tarfile.open(archive) as packed:
        return {member.name: member.mode & 0o777 for member in packed.getmembers()
                if member.isfile()}


def read(archive: Path, name: str) -> str:
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as packed:
            return packed.read(name).decode()
    with tarfile.open(archive) as packed:
        return packed.extractfile(name).read().decode()


@pytest.mark.parametrize("output", ["m.zip", "m.tar.gz", "m.tgz"])
def test_the_archive_holds_the_committed_tree_and_its_driver(repo, output):
    result = build(repo, output)
    assert result.returncode == 0, result.stderr
    files = members(repo / output)
    assert sorted(files) == [
        "monitoring/.gitmodules", "monitoring/ARCHIVE_VERSION", "monitoring/documentation/report.md",
        "monitoring/install.sh", "monitoring/make-archive.sh", "monitoring/monitor.py",
        "monitoring/ppk2/LICENSE", "monitoring/ppk2/ppk2.py"]
    # Executable as committed; the other bits follow the umask of the staging.
    assert files["monitoring/install.sh"] & 0o111 == 0o111
    assert files["monitoring/monitor.py"] & 0o111 == 0
    assert read(repo / output, "monitoring/ARCHIVE_VERSION").splitlines() == [
        f"monitoring {git(repo, 'rev-parse', 'HEAD')}",
        f"ppk2 {git(repo / 'ppk2', 'rev-parse', 'HEAD')}"]


def test_an_uncommitted_change_is_not_in_it(repo):
    (repo / "monitor.py").write_text("# changed\n")
    result = build(repo, "m.zip")
    assert result.returncode == 0, result.stderr
    assert "Uncommitted changes are not in the archive" in result.stderr
    assert read(repo / "m.zip", "monitoring/monitor.py") == "# monitor\n"


def test_a_driver_not_at_its_pinned_commit_is_refused(repo):
    (repo / "ppk2" / "ppk2.py").write_text("# moved on\n")
    git(repo / "ppk2", "commit", "-qam", "moved on")
    result = build(repo, "m.zip")
    assert result.returncode == 1
    assert "ppk2 is not at the commit monitoring pins" in result.stderr
    assert not (repo / "m.zip").exists()


def test_a_driver_not_checked_out_is_left_out(repo, tmp_path):
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    result = build(clone, "m.tar.gz")
    assert result.returncode == 0, result.stderr
    assert "ppk2: not checked out, left out." in result.stderr
    assert not any(name.startswith("monitoring/ppk2/") for name in members(clone / "m.tar.gz"))


def test_another_format_is_refused(repo):
    result = build(repo, "m.rar")
    assert result.returncode == 1
    # ADR 0019 adds the .run.
    assert "expected a .zip, .tar.gz, .tgz or .run output" in result.stderr
    assert not (repo / "m.rar").exists()


# Stands for the wizard in the .run's payload: records how it was called, and
# keeps a copy of the archive it was given.
SETUP_STUB = """#!/usr/bin/env bash
{
    echo "argv0=$0"
    echo "temporary_root=${MONITORING_WIZARD_TEMP_ROOT:-}"
    for arg in "$@"; do echo "arg=$arg"; done
    if [ -f "$2" ]; then echo "archive=present"; cp "$2" "$SETUP_COPY"; fi
} > "$SETUP_RECORD"
exit "${SETUP_EXIT:-0}"
"""


@pytest.fixture
def run_repo(repo) -> Path:
    """``repo`` with a setup.sh, the wizard the .run starts (ADR 0019)."""
    (repo / "setup.sh").write_text(SETUP_STUB)
    (repo / "setup.sh").chmod(0o755)
    git(repo, "add", "setup.sh")
    git(repo, "commit", "-qm", "wizard")
    return repo


def tree(root: Path) -> dict[str, tuple[bytes, int]]:
    """Each file under ``root``: its content and its execute bits."""
    return {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mode & 0o111)
            for path in root.rglob("*") if path.is_file()}


def tar_tree(archive: Path) -> dict[str, tuple[bytes, int]]:
    with tarfile.open(archive) as packed:
        return {member.name: (packed.extractfile(member).read(), member.mode & 0o111)
                for member in packed.getmembers() if member.isfile()}


def run_file(path: Path, *args: str, tmp: Path, **env: str) -> subprocess.CompletedProcess:
    """``sh path args``, its temporary directories under ``tmp``, bounded."""
    tmp.mkdir(exist_ok=True)
    return subprocess.run(["sh", str(path), *args],
                          env={"PATH": os.environ["PATH"], "TMPDIR": str(tmp), **env},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
                          timeout=60)


class TestRunFile:
    """-o X.run: a POSIX sh header followed by the .tar.gz (ADR 0019 s2)."""

    def test_it_is_an_executable_shell_script(self, run_repo):
        result = build(run_repo, "m.run")
        assert result.returncode == 0, result.stderr
        assert os.access(run_repo / "m.run", os.X_OK)
        assert (run_repo / "m.run").read_bytes().split(b"\n", 1)[0] == b"#!/bin/sh"

    def test_extract_unpacks_exactly_what_the_tar_gz_holds(self, run_repo, tmp_path):
        assert build(run_repo, "m.run").returncode == 0
        assert build(run_repo, "m.tar.gz").returncode == 0
        target = tmp_path / "unpacked"
        result = run_file(run_repo / "m.run", "--extract", str(target), tmp=tmp_path / "tmp")
        assert result.returncode == 0, result.stderr
        assert [p.name for p in target.iterdir()] == ["monitoring"]
        unpacked = tree(target)
        assert unpacked == tar_tree(run_repo / "m.tar.gz")
        assert "monitoring/ARCHIVE_VERSION" in unpacked
        assert "monitoring/setup.sh" in unpacked
        assert unpacked["monitoring/install.sh"][1] == 0o111

    def test_extract_without_a_directory_is_refused(self, run_repo, tmp_path):
        assert build(run_repo, "m.run").returncode == 0
        record = tmp_path / "record"
        result = run_file(run_repo / "m.run", "--extract", tmp=tmp_path / "tmp",
                          SETUP_RECORD=str(record), SETUP_COPY=str(tmp_path / "copy"))
        assert result.returncode != 0
        assert not record.exists()
        assert list((tmp_path / "tmp").iterdir()) == []

    def test_help(self, run_repo, tmp_path):
        assert build(run_repo, "m.run").returncode == 0
        record = tmp_path / "record"
        result = run_file(run_repo / "m.run", "--help", tmp=tmp_path / "tmp",
                          SETUP_RECORD=str(record), SETUP_COPY=str(tmp_path / "copy"))
        assert result.returncode == 0, result.stderr
        assert not record.exists()
        assert list((tmp_path / "tmp").iterdir()) == []

    def _damaged(self, run_repo: Path, tmp_path: Path, damage: str) -> Path:
        assert build(run_repo, "m.run").returncode == 0
        data = bytearray((run_repo / "m.run").read_bytes())
        # The payload, a gzip stream, follows the text header to the end.
        start = data.index(b"\x1f\x8b\x08")
        if damage == "truncated":
            del data[-1000:]
        else:
            position = {"first": start, "middle": (start + len(data)) // 2, "last": -10}[damage]
            data[position] ^= 0xFF
        damaged = tmp_path / "damaged.run"
        damaged.write_bytes(bytes(data))
        return damaged

    @pytest.mark.parametrize("damage", ["first", "middle", "last", "truncated"])
    def test_a_damaged_copy_extracts_nothing(self, run_repo, tmp_path, damage):
        target = tmp_path / "unpacked"
        result = run_file(self._damaged(run_repo, tmp_path, damage), "--extract", str(target),
                          tmp=tmp_path / "tmp")
        assert result.returncode == 1
        assert "damaged" in result.stderr
        assert not target.exists() or list(target.iterdir()) == []

    # The install itself (`sudo sh X.run`, no argument) as well as its dry run.
    @pytest.mark.parametrize("args", [[], ["--dry-run"]], ids=["install", "dry-run"])
    @pytest.mark.parametrize("damage", ["middle", "truncated"])
    def test_a_damaged_copy_runs_nothing(self, run_repo, tmp_path, damage, args):
        record = tmp_path / "record"
        result = run_file(self._damaged(run_repo, tmp_path, damage), *args,
                          tmp=tmp_path / "tmp",
                          SETUP_RECORD=str(record), SETUP_COPY=str(tmp_path / "copy"))
        assert result.returncode == 1
        assert "damaged" in result.stderr
        assert not record.exists()
        assert list((tmp_path / "tmp").iterdir()) == []

    @pytest.mark.parametrize("args", [[], ["--dry-run"], ["--dry-run", "an argument"]],
                             ids=["none", "dry-run", "two"])
    def test_it_runs_the_wizard_on_its_own_payload(self, run_repo, tmp_path, args):
        assert build(run_repo, "m.run").returncode == 0
        assert build(run_repo, "m.tar.gz").returncode == 0
        record, copy, tmp = tmp_path / "record", tmp_path / "copy.tar.gz", tmp_path / "tmp"
        result = run_file(run_repo / "m.run", *args, tmp=tmp, SETUP_RECORD=str(record),
                          SETUP_COPY=str(copy))
        assert result.returncode == 0, result.stderr
        lines = record.read_text().splitlines()
        argv0 = Path(lines[0].removeprefix("argv0="))
        given = [line.removeprefix("arg=") for line in lines[1:] if line.startswith("arg=")]
        assert given[0] == "--archive"
        archive = Path(given[1])
        assert given[2:] == args
        # <a temporary directory>/monitoring.tar.gz, the payload, beside its
        # unpacked monitoring/, whose setup.sh runs.
        assert archive.name == "monitoring.tar.gz"
        assert archive.parent.parent == tmp
        assert argv0 == archive.parent / "monitoring" / "setup.sh"
        assert f"temporary_root={archive.parent}" in lines
        assert "archive=present" in lines
        assert tar_tree(copy) == tar_tree(run_repo / "m.tar.gz")
        # The temporary directory is removed afterwards.
        assert list(tmp.iterdir()) == []

    def test_a_copy_under_a_path_with_a_space_runs_and_extracts(self, run_repo, tmp_path):
        # Copied by any means (ADR 0019 s2), e.g. into "My files": the header
        # reads its own payload from that path.
        assert build(run_repo, "m.run").returncode == 0
        assert build(run_repo, "m.tar.gz").returncode == 0
        copy_dir = tmp_path / "my files"
        copy_dir.mkdir()
        shutil.copy2(run_repo / "m.run", copy_dir / "m.run")
        record, copy, tmp = tmp_path / "record", tmp_path / "copy.tar.gz", tmp_path / "tmp"
        result = run_file(copy_dir / "m.run", "--dry-run", tmp=tmp, SETUP_RECORD=str(record),
                          SETUP_COPY=str(copy))
        assert result.returncode == 0, result.stderr
        assert "archive=present" in record.read_text().splitlines()
        assert tar_tree(copy) == tar_tree(run_repo / "m.tar.gz")
        assert list(tmp.iterdir()) == []
        target = tmp_path / "unpacked here"
        result = run_file(copy_dir / "m.run", "--extract", str(target), tmp=tmp)
        assert result.returncode == 0, result.stderr
        assert tree(target) == tar_tree(run_repo / "m.tar.gz")

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["ctrl-c", "sigterm"])
    def test_an_interrupted_wizard_leaves_no_temporary_directory(self, run_repo, tmp_path, sig):
        # Ctrl-C at the terminal: SIGINT to the whole foreground group (or a
        # kill of that group: SIGTERM), which a user's shell started with both
        # at their default dispositions, even when the test runner ignores them
        # (signal_support.py).
        (run_repo / "setup.sh").write_text(
            '#!/usr/bin/env bash\ntouch "$SETUP_RECORD"\nsleep 30\n')
        git(run_repo, "commit", "-qam", "a wizard that waits")
        assert build(run_repo, "m.run").returncode == 0
        tmp, record = tmp_path / "tmp", tmp_path / "record"
        tmp.mkdir()
        proc = subprocess.Popen(["sh", str(run_repo / "m.run"), "--dry-run"],
                                env={"PATH": os.environ["PATH"], "TMPDIR": str(tmp),
                                     "SETUP_RECORD": str(record)},
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                preexec_fn=terminal_signals)
        try:
            deadline = time.monotonic() + 30
            while not record.exists():
                assert proc.poll() is None and time.monotonic() < deadline, "the wizard never ran"
                time.sleep(0.05)
            os.killpg(proc.pid, sig)
            assert proc.wait(timeout=20) != 0
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        assert list(tmp.iterdir()) == []

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["ctrl-c", "sigterm"])
    def test_an_interruption_while_unpacking_leaves_no_temporary_directory(self, run_repo,
                                                                           tmp_path, sig):
        # Interrupted before the wizard starts, while tar unpacks the payload
        # already copied into the temporary directory.
        assert build(run_repo, "m.run").returncode == 0
        stubs, tmp, unpacking = tmp_path / "stubs", tmp_path / "tmp", tmp_path / "unpacking"
        stubs.mkdir()
        tmp.mkdir()
        (stubs / "tar").write_text('#!/bin/sh\ntouch "$TAR_RECORD"\nexec sleep 30\n')
        (stubs / "tar").chmod(0o755)
        proc = subprocess.Popen(["sh", str(run_repo / "m.run"), "--dry-run"],
                                env={"PATH": f"{stubs}:{os.environ['PATH']}", "TMPDIR": str(tmp),
                                     "TAR_RECORD": str(unpacking),
                                     "SETUP_RECORD": str(tmp_path / "record"),
                                     "SETUP_COPY": str(tmp_path / "copy")},
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True,
                                preexec_fn=terminal_signals)
        try:
            deadline = time.monotonic() + 30
            while not unpacking.exists():
                assert proc.poll() is None and time.monotonic() < deadline, "never unpacked"
                time.sleep(0.05)
            assert len(list(tmp.iterdir())) == 1, "no temporary directory yet"
            os.killpg(proc.pid, sig)
            assert proc.wait(timeout=20) != 0
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        assert list(tmp.iterdir()) == []

    def test_the_wizards_failure_is_its_exit_status(self, run_repo, tmp_path):
        assert build(run_repo, "m.run").returncode == 0
        tmp = tmp_path / "tmp"
        result = run_file(run_repo / "m.run", "--dry-run", tmp=tmp,
                          SETUP_RECORD=str(tmp_path / "record"), SETUP_COPY=str(tmp_path / "copy"),
                          SETUP_EXIT="3")
        assert result.returncode == 3
        assert (tmp_path / "record").exists()
        assert list(tmp.iterdir()) == []


@pytest.mark.parametrize("output", [
    pytest.param("m.zip", marks=pytest.mark.skipif(shutil.which("unzip") is None,
                                                     reason="unzip not installed")),
    "m.tar.gz"])
def test_install_sh_installs_what_it_builds(repo, tmp_path, output):
    assert build(repo, output).returncode == 0
    target = tmp_path / "opt"
    script = "\n".join([
        f"source {shlex.quote(str(INSTALL_SH))}",
        f"INSTALL_DIR={shlex.quote(str(target))}",
        f"ARCHIVE={shlex.quote(str(repo / output))}",
        "resolve_drivers",
        "install_from_archive",
    ])
    result = subprocess.run(["bash", "-c", script], env={"PATH": os.environ["PATH"]},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert (target / "ppk2" / "ppk2.py").read_text() == "# driver\n"
    assert os.access(target / "install.sh", os.X_OK)

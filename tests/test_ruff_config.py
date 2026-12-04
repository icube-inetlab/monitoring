"""monitoring's ruff verdict, with and without the driver submodules checked out.

The driver submodules (each path of .gitmodules, a gitlink of the tree) are
their own repositories: monitoring's ruff leaves them out of its own lint
(``extend-exclude``) but sorts their imports as first-party. That holds whether
the submodules are checked out or not: the CI's ruff job checks out without
them (a fresh work directory leaves their directories empty; a runner that
reuses its work directory may keep them filled), and the verdict must be the
one a local checkout with the submodules gets. Every driver submodule is
declared first-party (``[tool.ruff.lint.isort] known-first-party``), so adding
one without declaring it fails here.

The behavioral tests run the ruff of this environment (the dev group's) on two
copies of the tracked tree, one with the submodule directories empty, one with
their tracked files. Each copy is a checkout as ruff sees it: every tracked
path present, ruff's config and ignore files (``pyproject.toml``,
``ruff.toml``, ``.ruff.toml``, ``.gitignore``, ``.ignore``) with their tracked
contents, a ``.git`` directory at the top (ruff honors .gitignore files only
inside a git repository, and none above it), and the files ruff then chooses
to lint (``--show-files``) with their tracked contents. They skip without
ruff, outside a git checkout of this repository or with a driver submodule not
checked out, except in CI (``CI`` set and not empty, as for shellcheck): the
pytest job of .github/workflows/ci.yml has all three, so there they fail.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
# The driver submodules the project has at least; .gitmodules may list more.
KNOWN_DRIVERS = {"ppk2", "picoscope_mso", "adecwatts", "mcp39f"}
PROBE_PREFIX = "ruffprobe_"
# A module no driver has. Ruff classes a dotted import by the module it names:
# with a submodule empty, ``import ppk2`` still finds the directory but
# ``import ppk2.ppk2`` no longer finds the file (the CI failure's case). A
# module found in neither copy is classed by the declarations alone, whatever
# the driver's layout.
PROBE_MODULE = f"{PROBE_PREFIX}absent"
# An import block ruff's isort flags wherever it is linted.
UNSORTED = "import sys\nimport os\n"
# The files whose tracked contents decide what ruff lints and how.
DISCOVERY_FILES = {"pyproject.toml", "ruff.toml", ".ruff.toml", ".gitignore", ".ignore"}


def _skip_unless_ci(reason: str) -> None:
    # A missing tool or checkout in CI is a broken run, not a reason to skip.
    if os.environ.get("CI"):
        pytest.fail(f"{reason}: required in CI (CI is set), the pytest job of "
                    ".github/workflows/ci.yml provides it", pytrace=False)
    pytest.skip(reason)


def _git(*args: str) -> subprocess.CompletedProcess:
    # GIT_DIR and the like (set when a git hook runs the suite) would point
    # elsewhere than REPO_ROOT: dropped.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(["git", "-c", "safe.directory=*", "-C", str(REPO_ROOT), *args],
                          capture_output=True, text=True, timeout=60, env=env)


def _submodule_paths() -> list[str]:
    """Every submodule ``path`` of .gitmodules, in file order, as git reads it."""
    if shutil.which("git") is None:
        _skip_unless_ci("git not available")
    result = _git("config", "--file", str(REPO_ROOT / ".gitmodules"), "-z",
                  "--get-regexp", r"^submodule\..*\.path$")
    # Exit 1 without output: no path at all (the known drivers' check fails).
    assert result.returncode == 0 or (result.returncode == 1 and not result.stdout), result.stderr
    return [entry.split("\n", 1)[1] for entry in result.stdout.split("\0") if entry]


def _ruff_config() -> dict:
    with open(REPO_ROOT / "pyproject.toml", "rb") as file:
        return tomllib.load(file)["tool"]["ruff"]


def _require_checkout() -> None:
    if shutil.which("git") is None:
        _skip_unless_ci("git not available")
    # An extracted archive has no .git; one extracted inside another working
    # tree (a home under git) would answer for that tree: both skip.
    top = _git("rev-parse", "--show-toplevel")
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != REPO_ROOT:
        _skip_unless_ci(f"not a git checkout of {REPO_ROOT}: {top.stderr.strip()}")


class TestCiRule:
    def test_in_ci_a_missing_requirement_fails(self, monkeypatch):
        monkeypatch.setenv("CI", "true")
        with pytest.raises(pytest.fail.Exception) as failed:
            _skip_unless_ci("git not available")
        assert str(failed.value) == ("git not available: required in CI (CI is set), the pytest "
                                     "job of .github/workflows/ci.yml provides it")

    @pytest.mark.parametrize("ci", [None, ""])
    def test_elsewhere_a_missing_requirement_skips(self, monkeypatch, ci):
        if ci is None:
            monkeypatch.delenv("CI", raising=False)
        else:
            monkeypatch.setenv("CI", ci)
        with pytest.raises(pytest.skip.Exception) as skipped:
            _skip_unless_ci("git not available")
        assert str(skipped.value) == "git not available"


def _gitlinks() -> set[str]:
    result = _git("ls-files", "--stage", "-z")
    assert result.returncode == 0, result.stderr
    entries = [entry for entry in result.stdout.split("\0") if entry]
    return {entry.split("\t", 1)[1] for entry in entries if entry.startswith("160000 ")}


def _tracked(with_submodules: bool) -> list[str]:
    """The tracked files (the submodules' too when asked), gitlinks left out."""
    listed = _git("ls-files", "-z", *(["--recurse-submodules"] if with_submodules else []))
    assert listed.returncode == 0, listed.stderr
    links = _gitlinks()
    return [name for name in listed.stdout.split("\0") if name and name not in links]


class TestDeclarations:
    def test_gitmodules_lists_the_known_drivers_as_plain_names(self):
        paths = _submodule_paths()
        assert KNOWN_DRIVERS <= set(paths), paths
        assert len(paths) == len(set(paths)), paths
        # A path is also the package name ruff sorts: a top-level identifier.
        assert [path for path in paths if not path.isidentifier()] == []

    def test_gitmodules_paths_are_the_gitlinks_of_the_tree(self):
        _require_checkout()
        assert _gitlinks() == set(_submodule_paths())

    def test_every_driver_submodule_is_first_party(self):
        first_party = _ruff_config()["lint"]["isort"]["known-first-party"]
        assert [path for path in _submodule_paths() if path not in first_party] == []

    def test_every_driver_submodule_stays_out_of_monitoring_lint(self):
        excluded = _ruff_config()["extend-exclude"]
        assert [path for path in _submodule_paths() if path not in excluded] == []


# --- the behavioral check -----------------------------------------------------

def _ruff_binary() -> str:
    try:
        from ruff import find_ruff_bin

        return str(find_ruff_bin())
    except (ImportError, FileNotFoundError):
        # No ruff package, or one whose finder cannot locate its binary
        # (RuffNotFound is a FileNotFoundError): the one on PATH, if any.
        found = shutil.which("ruff")
        if found is None:
            _skip_unless_ci("ruff not available (the dev group)")
        return found


def _probe_sources(driver: str) -> dict[str, str]:
    """Two modules importing ``<driver>.PROBE_MODULE``, each of their blocks a single import.

    ``first``: the driver alone after pytest's block, sorted only if the driver
    is first-party. ``third``: the driver alone before ``monitor``'s
    (first-party) block, sorted only if the driver is third-party. One import
    per block, so no name order is involved (ruff's isort ignores case,
    Python's sorted() does not).
    """
    module = f"{driver}.{PROBE_MODULE}"
    return {
        f"{PROBE_PREFIX}first_{driver}.py": f"import os\n\nimport pytest\n\nimport {module}\n",
        f"{PROBE_PREFIX}third_{driver}.py": f"import os\n\nimport {module}\n\nimport monitor\n",
    }


def _root_probes() -> set[str]:
    """The probes written at the top of each copy (not the drivers' own)."""
    names = {f"{PROBE_PREFIX}unsorted.py"}
    for driver in _submodule_paths():
        names |= set(_probe_sources(driver))
    return names


def _require_drivers_checked_out() -> None:
    tracked = _tracked(with_submodules=True)
    for link in sorted(_gitlinks()):
        if not any(name.startswith(f"{link}/") for name in tracked):
            _skip_unless_ci(f"driver submodule {link} not checked out "
                            "(git submodule update --init)")


def _lint_copy(dest: Path, with_submodules: bool) -> list[dict]:
    """Lay out the tracked tree as a checkout ruff reads, add the probes, run ruff."""
    names = _tracked(with_submodules)
    links = _gitlinks()
    in_links = tuple(f"{link}/" for link in links)
    dest.mkdir()
    (dest / ".git").mkdir()
    for link in links:
        (dest / link).mkdir(parents=True)
    for name in names:
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        if name.startswith(in_links) or name.rsplit("/", 1)[-1] in DISCOVERY_FILES:
            shutil.copyfile(REPO_ROOT / name, dest / name)
        else:
            (dest / name).touch()
    # Every tracked file of each driver reached the filled copy, none the
    # empty one: checked before any probe goes there.
    for link in links:
        copied = sorted(path.relative_to(dest).as_posix()
                        for path in (dest / link).rglob("*") if path.is_file())
        tracked = sorted(name for name in names if name.startswith(f"{link}/"))
        assert copied == tracked, link
        assert bool(tracked) == with_submodules, link
    env = {key: value for key, value in os.environ.items() if not key.startswith("RUFF_")}
    ruff = _ruff_binary()
    shown = subprocess.run([ruff, "check", "--no-cache", "--show-files"],
                           cwd=dest, capture_output=True, text=True, timeout=300, env=env)
    assert shown.returncode == 0, shown.stderr
    copied = 0
    for line in shown.stdout.splitlines():
        name = Path(line).resolve().relative_to(dest.resolve()).as_posix()
        assert name in names, name
        shutil.copyfile(REPO_ROOT / name, dest / name)
        copied += 1
    assert copied > 50
    probes = {f"{PROBE_PREFIX}unsorted.py": UNSORTED}
    for driver in _submodule_paths():
        probes.update(_probe_sources(driver))
        assert not (dest / driver / f"{PROBE_MODULE}.py").exists(), driver
        assert not (dest / driver / PROBE_MODULE).exists(), driver
        if with_submodules:
            # Excluded: left alone although unsorted.
            probes[f"{driver}/{PROBE_PREFIX}unsorted.py"] = UNSORTED
    for name, text in probes.items():
        assert not (dest / name).exists(), name
        (dest / name).write_text(text)
    result = subprocess.run([ruff, "check", "--no-cache", "--output-format", "json"],
                            cwd=dest, capture_output=True, text=True, timeout=300, env=env)
    assert result.returncode in (0, 1), result.stderr
    findings = json.loads(result.stdout)
    for finding in findings:
        path = Path(finding["filename"]).resolve()
        finding["relpath"] = path.relative_to(dest.resolve()).as_posix()
    return findings


@pytest.fixture(scope="module")
def verdicts(tmp_path_factory) -> dict[str, list[dict]]:
    _require_checkout()
    _ruff_binary()
    _require_drivers_checked_out()
    base = tmp_path_factory.mktemp("ruffcopies")
    return {"without": _lint_copy(base / "without", with_submodules=False),
            "with": _lint_copy(base / "with", with_submodules=True)}


def _tree(findings: list[dict]) -> list[tuple[str, int, str, int, int, int, int, str]]:
    """Findings on monitoring's own files (the generated probes left out), a notebook's cell too.

    The cell is 0 outside notebooks (ruff numbers cells from 1).
    """
    probes = _root_probes()
    entries = []
    for f in findings:
        if f["relpath"] in probes:
            continue
        end = f["end_location"] or {"row": 0, "column": 0}
        entries.append((f["relpath"], 0 if f["cell"] is None else f["cell"], f["code"],
                        f["location"]["row"], f["location"]["column"], end["row"],
                        end["column"], f["message"]))
    return sorted(entries)


def _flagged(findings: list[dict], relpath: str) -> list[str]:
    """The import-sorting findings on ``relpath`` (a probe's imports are unused: F401)."""
    return [f["code"] for f in findings if f["relpath"] == relpath and f["code"].startswith("I")]


class TestRuffVerdict:
    def test_monitoring_verdict_is_the_same_without_the_submodules(self, verdicts):
        # The CI ruff job (no submodules) and a local checkout agree.
        assert _tree(verdicts["without"]) == _tree(verdicts["with"])

    @pytest.mark.parametrize("state", ["without", "with"])
    def test_monitoring_sorts_clean(self, verdicts, state):
        assert [entry for entry in _tree(verdicts[state]) if entry[2] == "I001"] == []

    @pytest.mark.parametrize("state", ["without", "with"])
    def test_every_driver_sorts_as_first_party(self, verdicts, state):
        findings = verdicts[state]
        paths = _submodule_paths()
        assert KNOWN_DRIVERS <= set(paths)
        for driver in paths:
            assert _flagged(findings, f"{PROBE_PREFIX}first_{driver}.py") == [], driver
            assert _flagged(findings, f"{PROBE_PREFIX}third_{driver}.py") == ["I001"], driver

    def test_driver_directories_stay_out_of_monitoring_lint(self, verdicts):
        findings = verdicts["with"]
        # The block each driver directory holds is one ruff flags where linted.
        assert _flagged(findings, f"{PROBE_PREFIX}unsorted.py") == ["I001"]
        assert KNOWN_DRIVERS <= set(_submodule_paths())
        drivers = tuple(f"{path}/" for path in _submodule_paths())
        assert [f["relpath"] for f in findings if f["relpath"].startswith(drivers)] == []

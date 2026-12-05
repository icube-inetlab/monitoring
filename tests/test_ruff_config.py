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
checked out (or missing tracked files on disk), before any copy, except in CI (``CI`` set and not empty, ``ci_support``'s rule):
the pytest job of .github/workflows/ci.yml has all three, so there they fail.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
import types
from pathlib import Path

import pytest

from ci_support import skip_unless_ci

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


def _git(*args: str) -> subprocess.CompletedProcess:
    # GIT_DIR and the like (set when a git hook runs the suite) would point
    # elsewhere than REPO_ROOT: dropped.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(["git", "-c", "safe.directory=*", "-C", str(REPO_ROOT), *args],
                          capture_output=True, text=True, timeout=60, env=env)


def _submodule_paths() -> list[str]:
    """Every submodule ``path`` of .gitmodules, in file order, as git reads it."""
    if shutil.which("git") is None:
        skip_unless_ci("git not available")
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
        skip_unless_ci("git not available")
    # An extracted archive has no .git; one extracted inside another working
    # tree (a home under git) would answer for that tree: both skip.
    top = _git("rev-parse", "--show-toplevel")
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != REPO_ROOT:
        skip_unless_ci(f"not a git checkout of {REPO_ROOT}: {top.stderr.strip()}")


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
            skip_unless_ci("ruff not available (the dev group)")
        # A relative PATH entry gives a relative path, which the runs from
        # the copy's directory would resolve against it: resolved here, as the
        # kernel does (``link/..`` is the link target's parent, not ``.``).
        return str(Path(found).resolve())


def _probe_sources(driver: str) -> dict[str, str]:
    """Three modules importing ``<driver>.PROBE_MODULE``.

    ``same1``/``same2``: the driver and ``monitor`` (a known first-party
    package) in one block, in both orders. Exactly one of the two sorts clean
    if and only if ruff puts the driver in monitor's section: first-party. In
    a section of its own (third-party, or a custom isort section wherever
    ``section-order`` places it) it needs a block of its own, and both are
    flagged; alone after pytest's block, it would sort clean in any section
    after third-party, ``local-folder`` and custom ones included. Both orders,
    so no name order is assumed (ruff's isort compares names its own way).
    ``third``: the driver alone before ``monitor``'s block, sorted only if the
    driver is third-party: flagged, the control that ruff reads the probes.
    """
    module = f"{driver}.{PROBE_MODULE}"
    return {
        f"{PROBE_PREFIX}same1_{driver}.py": f"import os\n\nimport {module}\nimport monitor\n",
        f"{PROBE_PREFIX}same2_{driver}.py": f"import os\n\nimport monitor\nimport {module}\n",
        f"{PROBE_PREFIX}third_{driver}.py": f"import os\n\nimport {module}\n\nimport monitor\n",
    }


def _sorts_with_monitor(findings: list[dict], driver: str, prefix: str = "") -> bool:
    """Whether the driver's probe import sorts in ``monitor``'s block (first-party).

    ``prefix`` locates the probes when they are not at the top of the run.
    """
    flagged = sorted([_flagged(findings, f"{prefix}{PROBE_PREFIX}same1_{driver}.py"),
                      _flagged(findings, f"{prefix}{PROBE_PREFIX}same2_{driver}.py")])
    return flagged == [[], ["I001"]]


def _src_matches(dest: Path, dotted: str) -> list[str]:
    """Every path that would give ruff a filesystem match for ``dotted`` in ``dest``.

    Under each configured ``src`` root (``[tool.ruff] src``; ruff's default
    when unset): the ``.py`` module or the ``.pyi`` stub as a file, or the
    package directory (a file of the bare name is none of them, for ruff too).
    """
    found = []
    for root in _ruff_config().get("src", [".", "src"]):
        base = (dest / root).joinpath(*dotted.split("."))
        for candidate in (base.with_name(f"{base.name}.py"), base.with_name(f"{base.name}.pyi")):
            if candidate.is_file():
                found.append(candidate.relative_to(dest).as_posix())
        if base.is_dir():
            found.append(base.relative_to(dest).as_posix())
    return found


def _root_probes() -> set[str]:
    """The probes written at the top of each copy (not the drivers' own)."""
    names = {f"{PROBE_PREFIX}unsorted.py"}
    for driver in _submodule_paths():
        names |= set(_probe_sources(driver))
    return names


def _require_drivers_checked_out() -> None:
    tracked = _tracked(with_submodules=True)
    for link in sorted(_gitlinks()):
        inside = [name for name in tracked if name.startswith(f"{link}/")]
        if not inside:
            skip_unless_ci(f"driver submodule {link} not checked out "
                           "(git submodule update --init)")
        # Initialised, its index lists its files, but its worktree may lack
        # them (emptied after the init): the copy would not find them.
        missing = [name for name in inside if not (REPO_ROOT / name).is_file()]
        if missing:
            skip_unless_ci(f"driver submodule {link} not checked out: {missing[0]} missing "
                           "(git submodule update --init --force)")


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
        # The probe module is absent: under no src root a filesystem match.
        assert _src_matches(dest, f"{driver}.{PROBE_MODULE}") == [], driver
        if with_submodules:
            # Excluded: left alone although unsorted.
            probes[f"{driver}/{PROBE_PREFIX}unsorted.py"] = UNSORTED
    for name, text in probes.items():
        assert not (dest / name).exists(), name
        (dest / name).write_text(text)
    return _run_ruff(dest)


def _run_ruff(dest: Path) -> list[dict]:
    """``ruff check`` in ``dest`` (bounded, ``RUFF_*`` dropped), with each ``relpath``."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("RUFF_")}
    result = subprocess.run([_ruff_binary(), "check", "--no-cache", "--output-format", "json"],
                            cwd=dest, capture_output=True, text=True, timeout=300, env=env)
    assert result.returncode in (0, 1), result.stderr
    findings = json.loads(result.stdout)
    for finding in findings:
        path = Path(finding["filename"]).resolve()
        finding["relpath"] = path.relative_to(dest.resolve()).as_posix()
    return findings


def _verdicts(base: Path) -> dict[str, list[dict]]:
    """Every prerequisite checked before any copy, then both copies linted under ``base``."""
    _require_checkout()
    _ruff_binary()
    _require_drivers_checked_out()
    return {"without": _lint_copy(base / "without", with_submodules=False),
            "with": _lint_copy(base / "with", with_submodules=True)}


@pytest.fixture(scope="module")
def ruff_copies(tmp_path_factory) -> Path:
    """Where ``verdicts`` lays out its two copies (``without``, ``with``)."""
    return tmp_path_factory.mktemp("ruffcopies")


@pytest.fixture(scope="module")
def verdicts(ruff_copies) -> dict[str, list[dict]]:
    return _verdicts(ruff_copies)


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
            assert _sorts_with_monitor(findings, driver), driver
            assert _flagged(findings, f"{PROBE_PREFIX}third_{driver}.py") == ["I001"], driver

    def test_driver_directories_stay_out_of_monitoring_lint(self, verdicts):
        findings = verdicts["with"]
        # The block each driver directory holds is one ruff flags where linted.
        assert _flagged(findings, f"{PROBE_PREFIX}unsorted.py") == ["I001"]
        assert KNOWN_DRIVERS <= set(_submodule_paths())
        drivers = tuple(f"{path}/" for path in _submodule_paths())
        assert [f["relpath"] for f in findings if f["relpath"].startswith(drivers)] == []

    def test_each_copy_holds_what_its_name_says(self, ruff_copies, verdicts):
        # Without the copies' contents both verdicts could come from two empty
        # submodule states, and the check above could find no driver probe.
        for state in ("without", "with"):
            # Each verdict is its own copy's run, not the other's.
            home = (ruff_copies / state).resolve()
            assert verdicts[state]
            assert [f["filename"] for f in verdicts[state]
                    if not Path(f["filename"]).resolve().is_relative_to(home)] == [], state
        tracked = _tracked(with_submodules=True)
        assert KNOWN_DRIVERS <= set(_submodule_paths())
        for driver in _submodule_paths():
            assert list((ruff_copies / "without" / driver).iterdir()) == [], driver
            filled = ruff_copies / "with" / driver
            assert (filled / f"{PROBE_PREFIX}unsorted.py").read_text() == UNSORTED, driver
            inside = [name for name in tracked if name.startswith(f"{driver}/")]
            assert inside, driver
            assert [name for name in inside
                    if (ruff_copies / "with" / name).read_bytes()
                    != (REPO_ROOT / name).read_bytes()] == [], driver


# --- the check's own parts, on small projects ----------------------------------

IN_CI = ": required in CI (CI is set), the pytest job of .github/workflows/ci.yml provides it"
ISORT_HEADER = "[tool.ruff.lint.isort]\n"
# Custom isort sections placed after first-party: each would give a driver a
# block of its own, its import still sorted alone after pytest's block.
SECTION_ORDERS = {
    "after-local-folder": ["future", "standard-library", "third-party", "first-party",
                           "local-folder", "drivers"],
    "before-local-folder": ["future", "standard-library", "third-party", "first-party",
                            "drivers", "local-folder"],
    "before-first-party": ["future", "standard-library", "third-party", "drivers",
                           "first-party", "local-folder"],
}
# The driver alone after pytest's block: the probe the check used to trust.
LONE_PROBE = "ruffprobe_lone.py"
SRC_ROOTS = [".", "tests"]
GIT_SETUP = ("-c", "user.name=test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main",
             "-c", "protocol.file.allow=always")


def _set_ci(monkeypatch, ci: str | None) -> None:
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)


def _outcome(call) -> tuple[str, str]:
    """(``skip`` or ``fail``, its message) of ``call``, which must stop the test."""
    try:
        call()
    except pytest.skip.Exception as skipped:
        return "skip", str(skipped)
    except pytest.xfail.Exception as xfailed:
        # A subclass of pytest.fail.Exception (pytest 9), yet it never fails the run.
        return "xfail", str(xfailed)
    except pytest.fail.Exception as failed:
        return "fail", str(failed)
    return "ran", ""


def _probe_project(dest: Path, pyproject: str, driver: str) -> list[dict]:
    """A project as the CI's checkout leaves it (the driver's directory empty), probed."""
    dest.mkdir()
    (dest / ".git").mkdir()
    (dest / "pyproject.toml").write_text(pyproject)
    (dest / "monitor.py").touch()
    (dest / driver).mkdir()
    for name, text in _probe_sources(driver).items():
        (dest / name).write_text(text)
    (dest / LONE_PROBE).write_text(f"import os\n\nimport pytest\n\nimport {driver}.{PROBE_MODULE}\n")
    return _run_ruff(dest)


def _with_custom_section(pyproject: str, driver: str, order: list[str]) -> str:
    """``pyproject`` with an isort section ``drivers`` claiming ``driver``, at ``order``."""
    assert pyproject.count(ISORT_HEADER) == 1
    keys = f"section-order = {json.dumps(order)}\nsections = {{ drivers = [\"{driver}\"] }}\n"
    text = pyproject.replace(ISORT_HEADER, ISORT_HEADER + keys)
    isort = tomllib.loads(text)["tool"]["ruff"]["lint"]["isort"]
    assert isort["sections"] == {"drivers": [driver]} and isort["section-order"] == order
    return text


class TestFirstPartyProbe:
    """The probe proves first-party only in ``monitor``'s block (real ruff, real config)."""

    @pytest.mark.parametrize("driver", sorted(KNOWN_DRIVERS))
    def test_the_real_config_sorts_each_driver_with_monitor(self, tmp_path, driver):
        pyproject = (REPO_ROOT / "pyproject.toml").read_text()
        findings = _probe_project(tmp_path / "project", pyproject, driver)
        assert _sorts_with_monitor(findings, driver)
        assert _flagged(findings, f"{PROBE_PREFIX}third_{driver}.py") == ["I001"]

    @pytest.mark.parametrize("order", sorted(SECTION_ORDERS))
    @pytest.mark.parametrize("driver", sorted(KNOWN_DRIVERS))
    def test_a_custom_section_claiming_the_driver_is_caught(self, tmp_path, driver, order):
        pyproject = _with_custom_section((REPO_ROOT / "pyproject.toml").read_text(), driver,
                                         SECTION_ORDERS[order])
        findings = _probe_project(tmp_path / "project", pyproject, driver)
        # The former probe sorts clean there too: it could not tell.
        assert _flagged(findings, LONE_PROBE) == []
        assert not _sorts_with_monitor(findings, driver)
        assert _flagged(findings, f"{PROBE_PREFIX}same1_{driver}.py") == ["I001"]
        assert _flagged(findings, f"{PROBE_PREFIX}same2_{driver}.py") == ["I001"]
        # Alone before monitor's block: sorted only where the section precedes it.
        before = SECTION_ORDERS[order].index("drivers") < SECTION_ORDERS[order].index("first-party")
        assert _flagged(findings, f"{PROBE_PREFIX}third_{driver}.py") == ([] if before
                                                                           else ["I001"])

    def test_a_third_party_driver_is_not_first_party(self, tmp_path):
        lines = (REPO_ROOT / "pyproject.toml").read_text().splitlines(keepends=True)
        declared = [i for i, line in enumerate(lines) if line.startswith("known-first-party")]
        assert len(declared) == 1 and '"ppk2", ' in lines[declared[0]]
        lines[declared[0]] = lines[declared[0]].replace('"ppk2", ', "")
        pyproject = "".join(lines)
        isort = tomllib.loads(pyproject)["tool"]["ruff"]["lint"]["isort"]
        assert "ppk2" not in isort["known-first-party"] and isort["known-first-party"]
        findings = _probe_project(tmp_path / "project", pyproject, "ppk2")
        assert not _sorts_with_monitor(findings, "ppk2")
        assert _flagged(findings, f"{PROBE_PREFIX}third_ppk2.py") == []

    @pytest.mark.parametrize("flags", [([], []), (["I001"], ["I001"]), ([], ["I001"]),
                                       (["I001"], [])])
    def test_exactly_one_order_sorts_clean(self, flags):
        findings = [{"relpath": f"{PROBE_PREFIX}{name}_ppk2.py", "code": code}
                    for name, codes in zip(("same1", "same2"), flags) for code in codes]
        assert _sorts_with_monitor(findings, "ppk2") is (sorted(flags) == [[], ["I001"]])
        # Another driver's probes, or the probes under another directory, do not count.
        assert _sorts_with_monitor(findings, "mcp39f") is False
        assert _sorts_with_monitor(findings, "ppk2", prefix="copy/") is False


class TestProbeModuleAbsent:
    """Any ``.py``, ``.pyi`` or package for the probe under any src root is a match."""

    def test_the_src_roots_are_the_configured_ones(self):
        assert _ruff_config()["src"] == SRC_ROOTS

    def test_nothing_there_no_match(self, tmp_path):
        (tmp_path / "ppk2").mkdir()
        (tmp_path / "tests" / "ppk2").mkdir(parents=True)
        for near in ("ppk2/ruffprobe_absent.pyc", "ppk2/ruffprobe_absent_x.py",
                     "ppk2/xruffprobe_absent.pyi", "tests/ruffprobe_absent.py",
                     "ruffprobe_absent.py", "docs/ppk2/ruffprobe_absent.py",
                     "tests/ppk2/ruffprobe_absent.py.bak"):
            (tmp_path / near).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / near).touch()
        assert _src_matches(tmp_path, f"ppk2.{PROBE_MODULE}") == []

    @pytest.mark.parametrize("kind", ["py", "pyi", "package"])
    @pytest.mark.parametrize("root", SRC_ROOTS)
    def test_each_kind_under_each_root_matches(self, tmp_path, root, kind):
        expected = _make_probe_module(tmp_path, root, kind)
        assert _src_matches(tmp_path, f"ppk2.{PROBE_MODULE}") == [expected]

    @pytest.mark.parametrize("kind", ["none", "py", "pyi", "package", "bare-file", "py-directory"])
    @pytest.mark.parametrize("root", SRC_ROOTS)
    def test_a_match_is_what_makes_ruff_class_it_first_party(self, tmp_path, root, kind):
        # Ruff itself as the oracle: no driver declared, src as configured. A
        # file of the module's bare name (no suffix), or a directory named as
        # its .py, is no match for ruff.
        dest = tmp_path / "project"
        dest.mkdir()
        made = _make_probe_module(dest, root, kind) if kind != "none" else None
        expected = None if kind in ("bare-file", "py-directory") else made
        pyproject = (f"[tool.ruff]\nsrc = {json.dumps(_ruff_config()['src'])}\n"
                     "[tool.ruff.lint]\nselect = [\"I\"]\n")
        (dest / "pyproject.toml").write_text(pyproject)
        (dest / ".git").mkdir()
        (dest / "monitor.py").touch()
        for name, text in _probe_sources("ppk2").items():
            (dest / name).write_text(text)
        findings = _run_ruff(dest)
        matches = _src_matches(dest, f"ppk2.{PROBE_MODULE}")
        assert matches == ([] if expected is None else [expected])
        assert _sorts_with_monitor(findings, "ppk2") is bool(matches)


def _make_probe_module(dest: Path, root: str, kind: str) -> str:
    """The probe module of ppk2 under ``root`` as a ``kind``; its path relative to ``dest``."""
    package = dest / root / "ppk2"
    package.mkdir(parents=True, exist_ok=True)
    if kind == "package":
        (package / PROBE_MODULE).mkdir()
        made = package / PROBE_MODULE
    elif kind == "bare-file":
        made = package / PROBE_MODULE
        made.touch()
    elif kind == "py-directory":
        made = package / f"{PROBE_MODULE}.py"
        made.mkdir()
    else:
        made = package / f"{PROBE_MODULE}.{kind}"
        made.touch()
    return made.relative_to(dest).as_posix()


class TestRuffOnPath:
    """The fallback to ``PATH`` gives a path that runs from any directory."""

    @pytest.fixture(params=["no-package", "package-without-binary"])
    def no_ruff_package(self, request, monkeypatch):
        if request.param == "no-package":
            monkeypatch.setitem(sys.modules, "ruff", None)
        else:
            def find_ruff_bin():
                raise FileNotFoundError("ruff binary not found")
            fake = types.ModuleType("ruff")
            fake.find_ruff_bin = find_ruff_bin
            monkeypatch.setitem(sys.modules, "ruff", fake)

    @pytest.fixture
    def stub_home(self, monkeypatch, tmp_path):
        home = tmp_path.resolve() / "home"
        (home / "bin").mkdir(parents=True)
        stub = home / "bin" / "ruff"
        stub.write_text('#!/bin/sh\necho "stub-ruff $*"\n')
        stub.chmod(0o755)
        monkeypatch.chdir(home)
        return stub

    @pytest.mark.parametrize("entry", ["bin", "./bin", "bin/../bin", "ABSOLUTE"])
    def test_the_path_found_runs_from_the_copy(self, monkeypatch, tmp_path, no_ruff_package,
                                               stub_home, entry):
        monkeypatch.setenv("PATH", str(stub_home.parent) if entry == "ABSOLUTE" else entry)
        found = _ruff_binary()
        assert found == str(stub_home)
        copy = tmp_path / "copy"
        copy.mkdir()
        ran = subprocess.run([found, "check", "--no-cache"], cwd=copy, capture_output=True,
                             text=True, timeout=30)
        assert (ran.returncode, ran.stdout) == (0, "stub-ruff check --no-cache\n")

    def test_a_symlink_then_dotdot_entry_is_resolved_as_the_kernel_does(
            self, monkeypatch, tmp_path, no_ruff_package, stub_home):
        # lnk/../bin is x/bin (lnk -> x/y), not the bin beside lnk (a decoy here).
        home = stub_home.parent.parent
        (home / "x" / "y").mkdir(parents=True)
        (home / "x" / "bin").mkdir()
        linked = home / "x" / "bin" / "ruff"
        linked.write_text('#!/bin/sh\necho "linked-ruff $*"\n')
        linked.chmod(0o755)
        (home / "lnk").symlink_to(home / "x" / "y")
        monkeypatch.setenv("PATH", "lnk/../bin")
        found = _ruff_binary()
        assert found == str(linked)
        copy = tmp_path / "copy"
        copy.mkdir()
        ran = subprocess.run([found, "check"], cwd=copy, capture_output=True, text=True,
                             timeout=30)
        assert (ran.returncode, ran.stdout) == (0, "linked-ruff check\n")

    @pytest.mark.parametrize("ci", [None, "", "true", "false"])
    def test_no_ruff_at_all_follows_the_ci_rule(self, monkeypatch, tmp_path, no_ruff_package, ci):
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        _set_ci(monkeypatch, ci)
        reason = "ruff not available (the dev group)"
        assert _outcome(_ruff_binary) == (("fail", reason + IN_CI) if ci else ("skip", reason))


def _git_at(directory: Path, *args: str) -> None:
    """git in ``directory`` (bounded, ``GIT_*`` dropped, a test identity); it must succeed."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    # Not the user's own git config either (a global excludes file would make
    # `git add` refuse a fixture file, a global hooks path run hooks on its commit).
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    result = subprocess.run(["git", *GIT_SETUP, "-C", str(directory), *args],
                            capture_output=True, text=True, timeout=60, env=env)
    assert result.returncode == 0, result.stderr


class TestDriverWorktree:
    """A driver submodule whose worktree lacks its tracked files stops the check before any copy.

    A real superproject with a driver submodule ``drv`` (``drv/a.py``,
    ``drv/sub/b.py``), REPO_ROOT pointed at it.
    """

    @pytest.fixture
    def superproject(self, monkeypatch, tmp_path):
        if shutil.which("git") is None:
            skip_unless_ci("git not available")
        _ruff_binary()  # checked by _verdicts before the drivers
        base = tmp_path.resolve()
        origin = base / "origin"
        (origin / "sub").mkdir(parents=True)
        (origin / "a.py").write_text("A = 1\n")
        (origin / "sub" / "b.py").write_text("B = 2\n")
        _git_at(origin, "init", "-q")
        _git_at(origin, "add", "a.py", "sub/b.py")
        _git_at(origin, "commit", "-q", "-m", "driver")
        top = base / "monitoring"
        top.mkdir()
        _git_at(top, "init", "-q")
        _git_at(top, "submodule", "add", "-q", str(origin), "drv")
        monkeypatch.setitem(globals(), "REPO_ROOT", top)
        assert _tracked(with_submodules=True) == [".gitmodules", "drv/a.py", "drv/sub/b.py"]
        return top

    @pytest.mark.parametrize("ci", [None, "true"])
    def test_a_checked_out_driver_proceeds(self, monkeypatch, superproject, ci):
        _set_ci(monkeypatch, ci)
        assert _require_drivers_checked_out() is None

    @pytest.mark.parametrize("ci", [None, "", "true", "false"])
    @pytest.mark.parametrize("gone, first", [
        (["drv/a.py", "drv/sub/b.py"], "drv/a.py"),
        (["drv/sub/b.py"], "drv/sub/b.py"),
        (["drv/a.py"], "drv/a.py"),
    ], ids=["emptied", "one-file-deeper", "one-file-first"])
    def test_tracked_files_missing_on_disk_stop_before_any_copy(self, monkeypatch, tmp_path,
                                                               superproject, gone, first, ci):
        for name in gone:
            (superproject / name).unlink()
        # Still listed from the submodule's index: what the copy would read.
        assert _tracked(with_submodules=True) == [".gitmodules", "drv/a.py", "drv/sub/b.py"]
        _set_ci(monkeypatch, ci)
        copies = tmp_path / "copies"
        copies.mkdir()
        reason = f"driver submodule drv not checked out: {first} missing " \
                 "(git submodule update --init --force)"
        assert _outcome(lambda: _verdicts(copies)) == (
            ("fail", reason + IN_CI) if ci else ("skip", reason))
        assert list(copies.iterdir()) == []

    @pytest.mark.parametrize("ci", [None, "true"])
    def test_a_tracked_file_turned_directory_stops_before_any_copy(self, monkeypatch, tmp_path,
                                                                   superproject, ci):
        # On disk, but no file the copy could read.
        (superproject / "drv" / "a.py").unlink()
        (superproject / "drv" / "a.py").mkdir()
        _set_ci(monkeypatch, ci)
        copies = tmp_path / "copies"
        copies.mkdir()
        reason = ("driver submodule drv not checked out: drv/a.py missing "
                  "(git submodule update --init --force)")
        assert _outcome(lambda: _verdicts(copies)) == (
            ("fail", reason + IN_CI) if ci else ("skip", reason))
        assert list(copies.iterdir()) == []

    @pytest.mark.parametrize("ci", [None, "", "true", "false"])
    def test_a_driver_not_initialised_stops_before_any_copy(self, monkeypatch, tmp_path,
                                                            superproject, ci):
        _git_at(superproject, "submodule", "deinit", "-q", "-f", "drv")
        assert _tracked(with_submodules=True) == [".gitmodules"]
        _set_ci(monkeypatch, ci)
        copies = tmp_path / "copies"
        copies.mkdir()
        reason = "driver submodule drv not checked out (git submodule update --init)"
        assert _outcome(lambda: _verdicts(copies)) == (
            ("fail", reason + IN_CI) if ci else ("skip", reason))
        assert list(copies.iterdir()) == []

    @pytest.mark.parametrize("ci", [None, "true"])
    @pytest.mark.parametrize("state", ["missing-file", "not-initialised"])
    def test_a_later_driver_is_checked_too(self, monkeypatch, tmp_path, superproject, state,
                                           ci):
        # Every driver, not only the first in order: a second one, after drv.
        _git_at(superproject, "submodule", "add", "-q", str(superproject.parent / "origin"),
                "zdrv")
        if state == "missing-file":
            (superproject / "zdrv" / "sub" / "b.py").unlink()
            reason = ("driver submodule zdrv not checked out: zdrv/sub/b.py missing "
                      "(git submodule update --init --force)")
        else:
            _git_at(superproject, "submodule", "deinit", "-q", "-f", "zdrv")
            reason = "driver submodule zdrv not checked out (git submodule update --init)"
        _set_ci(monkeypatch, ci)
        copies = tmp_path / "copies"
        copies.mkdir()
        assert _outcome(lambda: _verdicts(copies)) == (
            ("fail", reason + IN_CI) if ci else ("skip", reason))
        assert list(copies.iterdir()) == []

    @pytest.mark.parametrize("ci", [None, "true"])
    def test_no_ruff_stops_before_any_copy(self, monkeypatch, tmp_path, superproject, ci):
        # The drivers checked out, git on PATH, but no ruff package and none on PATH.
        tools = tmp_path / "tools"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        monkeypatch.setitem(sys.modules, "ruff", None)
        monkeypatch.setenv("PATH", str(tools))
        _set_ci(monkeypatch, ci)
        copies = tmp_path / "copies"
        copies.mkdir()
        reason = "ruff not available (the dev group)"
        assert _outcome(lambda: _verdicts(copies)) == (
            ("fail", reason + IN_CI) if ci else ("skip", reason))
        assert list(copies.iterdir()) == []


class TestCheckoutPrerequisite:
    """Outside a git checkout of REPO_ROOT the check stops before any copy, CI or not.

    REPO_ROOT pointed at a directory no git tree holds (an extracted archive,
    the run started inside it), or at one inside another tree's checkout.
    """

    @pytest.fixture
    def plain_directory(self, monkeypatch, tmp_path):
        if shutil.which("git") is None:
            skip_unless_ci("git not available")
        root = (tmp_path / "extracted").resolve()
        root.mkdir()
        monkeypatch.setitem(globals(), "REPO_ROOT", root)
        monkeypatch.chdir(root)
        return root

    @pytest.fixture
    def nested_directory(self, monkeypatch, tmp_path):
        if shutil.which("git") is None:
            skip_unless_ci("git not available")
        outer = (tmp_path / "home").resolve()
        outer.mkdir()
        (outer / "a.txt").write_text("a\n")
        _git_at(outer, "init", "-q")
        _git_at(outer, "add", "a.txt")
        root = outer / "extracted"
        root.mkdir()
        monkeypatch.setitem(globals(), "REPO_ROOT", root)
        return root

    @pytest.mark.parametrize("where", ["plain_directory", "nested_directory"])
    @pytest.mark.parametrize("ci", [None, "", "true", "false"])
    def test_outside_a_checkout_of_the_root_it_stops(self, request, monkeypatch, tmp_path,
                                                     where, ci):
        root = request.getfixturevalue(where)
        _set_ci(monkeypatch, ci)
        copies = tmp_path / "copies"
        copies.mkdir()
        kind, message = _outcome(lambda: _verdicts(copies))
        assert kind == ("fail" if ci else "skip"), message
        assert message.startswith(f"not a git checkout of {root}: ")
        assert message.endswith(IN_CI) is bool(ci)
        assert list(copies.iterdir()) == []

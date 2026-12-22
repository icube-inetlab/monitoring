"""The root .dockerignore: what the build context of the repository's images leaves out.

docker/Dockerfile (the application image, built by docker compose with the
repository root as context) and tests/install/Dockerfile (the install.sh
integration test's) both ``COPY . /opt/monitoring``: the context is the whole
working copy minus what .dockerignore excludes. The context leaves out, at any
depth, ``.claude`` directories, ``CLAUDE.md``, ``*handoff*.md`` and
``*.private.*`` files, ``*.egg-info`` and ``build`` directories, and the tool
caches ``.pytest_cache``, ``.mypy_cache`` and ``.ruff_cache`` (a driver's own
suite and linter leave theirs in its submodule directory, with local paths and
test IDs); at the root only, ``TODO.md`` and anything named ``bench-*``. Everything the images need
stays in: the packages, the driver submodules' source, pyproject.toml and
uv.lock, docker/, the installers and services, and every git-tracked file
(documentation/data/'s captures excepted, as before).

The patterns are evaluated with Docker's own matching rules (patternmatcher,
as in the adecwatts driver's .dockerignore test), not with fnmatch.
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ci_support import skip_unless_ci

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
DOCKERFILES = [REPO_ROOT / "docker" / "Dockerfile", REPO_ROOT / "tests" / "install" / "Dockerfile"]

Rules = list[tuple[bool, re.Pattern]]


def _docker_regex(pattern: str) -> re.Pattern:
    """A cleaned .dockerignore pattern as Docker's patternmatcher compiles it."""
    regex, index = "^", 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if pattern[index + 1:index + 2] == "*":
                index += 1
                if pattern[index + 1:index + 2] == "/":
                    index += 1
                regex += ".*" if index + 1 >= len(pattern) else "(.*/)?"
            else:
                regex += "[^/]*"
        elif char == "?":
            regex += "[^/]"
        elif char in ".+()|{}^$":
            regex += "\\" + char
        elif char == "\\":
            index += 1
            regex += "\\" + pattern[index] if index < len(pattern) else "\\\\"
        else:
            regex += char
        index += 1
    return re.compile(regex + "$", re.S)


def _ignore_rules(text: str) -> Rules:
    """(is an exception, pattern) per line, read as Docker's ignorefile.ReadAll reads them."""
    rules = []
    for number, line in enumerate(text.splitlines()):
        if number == 0:
            line = line.removeprefix(chr(0xFEFF))  # a UTF-8 BOM
        if line.startswith("#"):
            continue
        line = line.strip()
        if not line:
            continue
        exception = line.startswith("!")
        if exception:
            line = line[1:].strip()
        line = posixpath.normpath(line)  # Go's filepath.Clean
        if len(line) > 1 and line.startswith("/"):
            line = line.lstrip("/")
        rules.append((exception, _docker_regex(line)))
    return rules


def _excluded(rules: Rules, path: str) -> bool:
    """patternmatcher's MatchesOrParentMatches: a path goes with its excluded parent."""
    parts = path.split("/")
    parents = ["/".join(parts[:count]) for count in range(1, len(parts))]
    excluded = False
    for exception, pattern in rules:
        if exception != excluded:
            continue
        if pattern.match(path) or any(pattern.match(parent) for parent in parents):
            excluded = not exception
    return excluded


def _context_paths(rules: Rules) -> list[str]:
    """The working copy's files and directories the build context carries."""
    exceptions = any(exception for exception, _ in rules)
    paths: list[str] = []
    for directory, dirnames, filenames in os.walk(REPO_ROOT):
        relative = Path(directory).relative_to(REPO_ROOT).as_posix()
        prefix = "" if relative == "." else relative + "/"
        kept = []
        for name in dirnames:
            if not _excluded(rules, prefix + name):
                paths.append(prefix + name)
                kept.append(name)
            elif exceptions:
                kept.append(name)
        dirnames[:] = kept
        paths += [prefix + name for name in filenames if not _excluded(rules, prefix + name)]
    return paths


TOOL_CACHES = (".pytest_cache", ".mypy_cache", ".ruff_cache")


def _local_only(path: str) -> bool:
    """Whether a context path is one of the local files the spec leaves out (the oracle)."""
    parts = path.split("/")
    if parts[0] == "TODO.md" or parts[0].startswith("bench-"):
        return True
    # A driver's captures, in its checkout's root only (its tests' fixtures stay).
    if len(parts) == 2 and (parts[0], Path(path).suffix) in (("adecwatts", ".bin"),
                                                             ("mcp39f", ".jsonl")):
        return True
    return any(part in (".claude", "CLAUDE.md", "build") + TOOL_CACHES
               or fnmatch.fnmatchcase(part, "*handoff*.md")
               or fnmatch.fnmatchcase(part, "*.private.*")
               or part.endswith(".egg-info")
               for part in parts)


@pytest.fixture(scope="module")
def ignore_rules() -> Rules:
    assert DOCKERIGNORE.is_file()
    return _ignore_rules(DOCKERIGNORE.read_text())


LEFT_OUT = [
    # .claude directories, at any depth, with what they hold.
    ".claude", ".claude/settings.local.json", ".claude/agents/x.md",
    "ppk2/.claude", "ppk2/.claude/settings.json", "adecwatts/docs/.claude/settings.json",
    # CLAUDE.md, at any depth.
    "CLAUDE.md", "mcp39f/CLAUDE.md", "docs/a/CLAUDE.md",
    # *handoff*.md, at any depth.
    "handoff.md", "x-handoff.md", "docs/x-handoff.md", "mcp39f/docs/notes-handoff-2.md",
    "adecwatts/docs/a/b/handoff-notes.md",
    # *.private.*, at any depth.
    "site.private.toml", "adecwatts/examples/site.private.toml", "docs/notes.private.md",
    "picoscope_mso/a/b/c.private.txt",
    # *.egg-info directories, at any depth, with what they hold.
    "monitoring.egg-info", "monitoring.egg-info/SOURCES.txt",
    "adecwatts/adecwatts.egg-info", "adecwatts/adecwatts.egg-info/PKG-INFO",
    "mcp39f/mcp39f.egg-info/top_level.txt",
    # build directories, at any depth, with what they hold.
    "build", "build/lib/monitor.py", "mcp39f/build", "mcp39f/build/lib/mcp39f/cli.py",
    "ppk2/tests/build/x.o",
    # The tool caches, at any depth (the root, a driver submodule, deeper), with
    # what they hold.
    ".pytest_cache", ".pytest_cache/v/cache/nodeids", ".mypy_cache/3.12/x.json",
    ".ruff_cache", ".ruff_cache/0.6.0/123",
    "mcp39f/.pytest_cache", "mcp39f/.pytest_cache/v/cache/nodeids", "mcp39f/.ruff_cache/x",
    "adecwatts/.ruff_cache", "adecwatts/.ruff_cache/0.6.0/123",
    "adecwatts/.pytest_cache/v/cache/lastfailed",
    "picoscope_mso/.mypy_cache", "picoscope_mso/.mypy_cache/3.12/x.json",
    "picoscope_mso/.pytest_cache/CACHEDIR.TAG", "ppk2/.pytest_cache/v/cache/nodeids",
    "ppk2/.mypy_cache/3.12/ppk2.meta.json", "ppk2/.ruff_cache/x",
    "a/b/.ruff_cache/x", "a/b/.mypy_cache", "adecwatts/tests/.pytest_cache/README.md",
    "adecwatts/tests/a/.pytest_cache/v", "ppk2/a/b/.mypy_cache", "mcp39f/a/b/.ruff_cache/x",
    # At the root: TODO.md and anything named bench-*.
    "TODO.md",
    "bench-notes.md", "bench-tool.sh", "bench-data", "bench-data/run/summary.txt",
    # A driver's captures, in its checkout's root.
    "adecwatts/capture.bin", "mcp39f/poll.jsonl",
]


GOES_IN = [
    # TODO.md and bench-* are left out at the root only.
    "docs/TODO.md", "mcp39f/TODO.md", "docs/bench-notes.md", "adecwatts/tools/bench-check.py",
    # bench-* needs the dash.
    "benchmarks", "benchmarks/run.py", "bench.md",
    # *handoff*.md needs the .md ending.
    "handoff.py", "service/handoff.py", "docs/handoff.txt", "docs/handoff.md.txt",
    # *.private.* needs a dot on both sides.
    "private.toml", "docs/privatenotes.md", "adecwatts/examples/site.private",
    "adecwatts/examples/site-private.toml",
    # build and *.egg-info are whole names.
    "build.sh", "docs/building.md", "rebuild/x.py", "docs/egg-info.md",
    # .claude and CLAUDE.md are whole names.
    "docs/claude-notes.md", "x.claude",
    # The tool caches are whole names, with their leading dot.
    ".pytest_cache_old/x", "notes.pytest_cache", "pytest_cache/x", "mcp39f/ruff_cache.md",
    "mcp39f/.ruff_cache.md", "adecwatts/.mypy_cache-notes/x", "docs/mypy_cache",
    "a/b/pytest_cache/x", "ppk2/x.ruff_cache", "docs/notes.mypy_cache",
    # Other dot-names ending in _cache are not the three tool caches.
    ".npm_cache/x", "adecwatts/.build_cache/x", "mcp39f/.pyright_cache/x", "docs/.cache/x",
    # The dot itself, not any one character before the tool's name.
    "_pytest_cache/x", "docs/-mypy_cache", "a/_ruff_cache/x",
    # The captures below a driver's root are its tests' fixtures; each kind is
    # its own driver's.
    "adecwatts/tests/data/t1.6_cap0_head.bin", "mcp39f/tests/data/poll-short5s.jsonl",
    "adecwatts/run.jsonl", "mcp39f/run.bin", "capture.bin", "poll.jsonl", "adecwatts/bin",
]


# What the rules that came before the local-file globs and the any-depth tool
# caches leave out, and what they keep: unchanged.
EARLIER_LEFT_OUT = [
    # .git at any depth (a submodule's is a file).
    ".git", ".git/HEAD", "ppk2/.git", "mcp39f/.git", "a/b/.git",
    # .venv at the root and in a driver checkout, __pycache__ at any depth.
    ".venv", ".venv/bin/python", "adecwatts/.venv/bin/python", "a/b/.venv",
    "__pycache__/x.pyc", "ppk2/__pycache__/ppk2.cpython-312.pyc", "a/b/__pycache__",
    # The root's bytecode, interpreter and uv cache, captures, PID file and CSVs.
    "m.pyc", "m.pyo", "m.pyd", ".python", ".python/bin/python3", ".uv-cache", ".uv-cache/x",
    "documentation/data", "documentation/data/run.csv", "process.pid", "out.csv",
]
EARLIER_GOES_IN = [
    # Root-only rules keep their names below the root.
    "docs/.python/x", "a/.uv-cache/x", "a/process.pid", "docs/data/x", "x/documentation/data/y",
    # Near misses of the any-depth ones.
    "docs/git.md", ".gitignore", ".gitmodules", "venv/x", "m.py", "m.pyx",
    # *.csv and process.pid are root-only and exact.
    "docs/run.csv", "a/b/out.csv", "out.css", "out.csv.md", "daemon.pid",
]



NEEDED = [
    # The project's metadata, lock and interpreter pin (uv sync in install.sh).
    "pyproject.toml", "uv.lock", ".python-version", "README.md", "requirements.txt",
    # The packages and entry points.
    "monitor.py", "limits.py", "drivers/registry.py", "service/server.py",
    "data_collector", "reader", "serialize", "unix_time", "service", "drivers",
    # The installers, the image's files and the host units.
    "install.sh", "install-docker.sh", "setup.sh", "make-archive.sh",
    "docker", "docker/Dockerfile", "docker/entrypoint.sh", "docker/docker-compose.yml",
    "services", "services/pps-enable.sh", "services/ptp4l-compat.sh",
    "tests/install/Dockerfile",
    # The driver submodules' source.
    "ppk2", "ppk2/__init__.py", "ppk2/ppk2.py",
    "picoscope_mso", "picoscope_mso/__init__.py", "picoscope_mso/device.py",
    "adecwatts", "adecwatts/__init__.py", "adecwatts/cli.py", "adecwatts/pyproject.toml",
    "adecwatts/uv.lock", "adecwatts/docker",
    "mcp39f", "mcp39f/__init__.py", "mcp39f/cli.py", "mcp39f/pyproject.toml", "mcp39f/uv.lock",
]


class TestMatcher:
    def test_the_matcher_follows_docker_s_documented_rules(self):
        # The examples of Docker's build-context documentation (.dockerignore files).
        rules = _ignore_rules("# comment\n*/temp*\n*/*/temp*\ntemp?\n")
        assert _excluded(rules, "somedir/temporary.txt")
        assert _excluded(rules, "somedir/temp/inside.txt")
        assert _excluded(rules, "somedir/subdir/temporary.txt")
        assert _excluded(rules, "tempa")
        assert not _excluded(rules, "temporary.txt")
        rules = _ignore_rules("**/*.go\n")
        assert _excluded(rules, "main.go") and _excluded(rules, "a/b/c.go")
        assert not _excluded(rules, "a/go")
        rules = _ignore_rules("*.md\n!README.md\n")
        assert _excluded(rules, "CHANGES.md") and not _excluded(rules, "README.md")
        assert not _excluded(rules, "docs/guide.md")  # below the root, still included
        # A pattern without **/ matches from the root only.
        rules = _ignore_rules("bench-*\nTODO.md\n")
        assert _excluded(rules, "bench-x") and not _excluded(rules, "a/bench-x")
        assert _excluded(rules, "TODO.md") and not _excluded(rules, "a/TODO.md")

    def test_the_matcher_cleans_patterns_as_docker_does(self):
        # The spellings the real file uses or may come to use, each checked
        # against a BuildKit build of the same context (Docker 29.10).
        # A trailing slash is dropped: the pattern still names a file or a directory.
        rules = _ignore_rules(".venv/\n**/build/\n")
        assert _excluded(rules, ".venv") and _excluded(rules, ".venv/bin/python")
        assert _excluded(rules, "build") and _excluded(rules, "q/build/k")
        assert not _excluded(rules, "a/.venv")
        # A leading slash is the root, as without it.
        rules = _ignore_rules("/TODO.md\n")
        assert _excluded(rules, "TODO.md") and not _excluded(rules, "d/TODO.md")
        # A character class, from the root only.
        rules = _ignore_rules("*.py[cod]\n")
        assert _excluded(rules, "m.pyc") and _excluded(rules, "m.pyo")
        assert not _excluded(rules, "m.pyx") and not _excluded(rules, "n/m.pyc")
        # ** alone is everything; dir/** what dir holds, not dir itself.
        rules = _ignore_rules("**\n")
        assert _excluded(rules, "f.txt") and _excluded(rules, "h/i/f.txt")
        rules = _ignore_rules("z/**\n")
        assert _excluded(rules, "z/y") and not _excluded(rules, "z")
        # A UTF-8 BOM before the first pattern is not part of it.
        rules = _ignore_rules(chr(0xFEFF) + "TODO.md\n")
        assert _excluded(rules, "TODO.md")

    def test_the_oracle_names_each_kind(self):
        # The test's own predicate, held to the spec's examples before it judges a tree.
        assert all(_local_only(path) for path in LEFT_OUT)
        assert not any(_local_only(path) for path in GOES_IN + NEEDED)


class TestDockerignore:
    def test_it_is_the_ignore_file_of_both_builds(self):
        assert DOCKERIGNORE.is_file()
        for dockerfile in DOCKERFILES:
            # Both copy the whole context, so .dockerignore alone decides what goes in.
            assert "COPY . /opt/monitoring" in dockerfile.read_text().splitlines()
            # BuildKit would prefer <Dockerfile>.dockerignore beside the Dockerfile.
            assert not dockerfile.with_name(dockerfile.name + ".dockerignore").exists()

    def test_compose_builds_from_the_repository_root(self):
        # The root's .dockerignore applies only to a build whose context is the root:
        # docker/docker-compose.yml's context is docker/'s parent.
        lines = [line.strip() for line in
                 (REPO_ROOT / "docker" / "docker-compose.yml").read_text().splitlines()]
        assert "dockerfile: docker/Dockerfile" in lines
        assert [line for line in lines if line.startswith("context:")] == ["context: .."]

    def test_it_has_no_exception(self, ignore_rules):
        # A "!" line would let a parent's exclusion be undone below it.
        assert [exception for exception, _ in ignore_rules if exception] == []

    @pytest.mark.parametrize("path", LEFT_OUT)
    def test_the_context_leaves_it_out(self, ignore_rules, path):
        assert _excluded(ignore_rules, path)

    @pytest.mark.parametrize("path", GOES_IN)
    def test_a_name_that_only_looks_local_goes_in(self, ignore_rules, path):
        assert not _excluded(ignore_rules, path)

    @pytest.mark.parametrize("path", NEEDED)
    def test_what_the_images_need_goes_in(self, ignore_rules, path):
        assert not _excluded(ignore_rules, path)

    @pytest.mark.parametrize("path", EARLIER_LEFT_OUT)
    def test_an_earlier_rule_still_leaves_it_out(self, ignore_rules, path):
        assert _excluded(ignore_rules, path)

    @pytest.mark.parametrize("path", EARLIER_GOES_IN)
    def test_an_earlier_rule_still_keeps_it(self, ignore_rules, path):
        assert not _excluded(ignore_rules, path)

    def test_this_working_copy_s_context_carries_no_local_file(self, ignore_rules):
        # Whatever local files this checkout holds (an agent directory, a task
        # list, bench helpers, a driver's build or egg-info, a driver suite's
        # tool caches), none is in the context.
        context = _context_paths(ignore_rules)
        assert "pyproject.toml" in context and "docker/Dockerfile" in context
        assert [path for path in context if _local_only(path)] == []


def _git(*args: str) -> subprocess.CompletedProcess:
    # GIT_DIR and the like (set when a git hook runs the suite) would point
    # elsewhere than REPO_ROOT: dropped.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(["git", "-c", "safe.directory=*", "-C", str(REPO_ROOT), *args],
                          capture_output=True, text=True, timeout=60, env=env)


def _tracked_files() -> list[str]:
    # Both prerequisites follow ci_support's rule: skipped without them, but
    # failed in CI, whose pytest job has git and a real checkout.
    if shutil.which("git") is None:
        skip_unless_ci("git not available")
    # An extracted archive has no .git; one extracted inside another working
    # tree (a home under git) would answer for that tree: neither is this root.
    top = _git("rev-parse", "--show-toplevel")
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != REPO_ROOT:
        skip_unless_ci(f"not a git checkout of {REPO_ROOT}: {top.stderr.strip()}")
    result = _git("ls-files", "--recurse-submodules", "-z")
    assert result.returncode == 0, result.stderr
    return [path for path in result.stdout.split("\0") if path]


class TestTrackedFiles:
    def test_every_tracked_file_goes_in_but_the_documentation_captures(self, ignore_rules):
        tracked = _tracked_files()
        assert len(tracked) > 100
        assert {"pyproject.toml", "uv.lock", "docker/Dockerfile", "install.sh"} <= set(tracked)
        left_out = [path for path in tracked if _excluded(ignore_rules, path)]
        # documentation/data/ (the report's raw captures) was left out before the
        # local-file globs; nothing else tracked may be.
        assert left_out == [path for path in tracked if path.startswith("documentation/data/")]

    def test_no_tracked_file_is_a_local_one(self):
        # The globs target untracked files only: none of their names is tracked.
        assert [path for path in _tracked_files() if _local_only(path)] == []


# --- the tracked-file check's prerequisites (ci_support's rule) ---------------

IN_CI = ": required in CI (CI is set), the pytest job of .github/workflows/ci.yml provides it"


def _set_ci(monkeypatch, ci: str | None) -> None:
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)


def _ci_failure() -> str:
    """The message ``_tracked_files`` fails with; a skip there fails this test
    (``pytest.raises(pytest.fail.Exception)`` would let it skip the test)."""
    try:
        _tracked_files()
    except pytest.skip.Exception as skipped:
        pytest.fail(f"skipped instead of failing in CI: {skipped}")
    except pytest.xfail.Exception as xfailed:
        # A subclass of pytest.fail.Exception (pytest 9), yet it never fails the run.
        pytest.fail(f"xfailed instead of failing in CI: {xfailed}")
    except pytest.fail.Exception as failed:
        assert failed.pytrace is False
        return str(failed)
    pytest.fail("ran instead of failing in CI")


def _git_at(directory: Path, *args: str) -> None:
    """Run git in ``directory`` (bounded, ``GIT_*`` dropped); it must succeed."""
    if shutil.which("git") is None:
        skip_unless_ci("git not available")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    # Not the user's own git config either (a global excludes file would make
    # `git add` refuse a fixture file).
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    result = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(directory), *args],
                            capture_output=True, text=True, timeout=60, env=env)
    assert result.returncode == 0, result.stderr


def _checkout(directory: Path) -> Path:
    """A git work tree at ``directory`` with two files in its index."""
    (directory / "sub").mkdir(parents=True)
    (directory / "a.txt").write_text("a\n")
    (directory / "sub" / "b.txt").write_text("b\n")
    _git_at(directory, "init", "-q")
    _git_at(directory, "add", "a.txt", "sub/b.txt")
    return directory


class TestTrackedFilesPrerequisites:
    """``_tracked_files`` without git or outside a checkout of REPO_ROOT, CI or not.

    Real conditions: a PATH with no git on it, a directory no git tree holds,
    a directory inside another tree's checkout; REPO_ROOT pointed at them.
    """

    @pytest.fixture
    def no_git_on_path(self, monkeypatch, tmp_path):
        empty = tmp_path / "bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        assert shutil.which("git") is None

    @pytest.fixture
    def plain_directory(self, monkeypatch, tmp_path):
        # A directory no work tree holds (an extracted archive); were tmp_path
        # inside one, git would resolve that tree, still not this root.
        root = (tmp_path / "extracted").resolve()
        root.mkdir()
        monkeypatch.setitem(globals(), "REPO_ROOT", root)
        # The suite run from inside the archive, as it usually is: git's failure
        # must count even where its empty answer would resolve to the root.
        monkeypatch.chdir(root)
        return root

    @pytest.fixture
    def nested_directory(self, monkeypatch, tmp_path):
        # An archive extracted inside another tree's checkout (a home under git).
        outer = _checkout((tmp_path / "home").resolve())
        root = outer / "extracted"
        root.mkdir()
        (root / "pyproject.toml").write_text("")
        monkeypatch.setitem(globals(), "REPO_ROOT", root)
        return root

    @pytest.mark.parametrize("ci", [None, ""])
    def test_without_git_it_skips_outside_ci(self, monkeypatch, no_git_on_path, ci):
        _set_ci(monkeypatch, ci)
        with pytest.raises(pytest.skip.Exception) as skipped:
            _tracked_files()
        assert str(skipped.value) == "git not available"

    @pytest.mark.parametrize("ci", ["true", "false", "1"])
    def test_without_git_it_fails_in_ci(self, monkeypatch, no_git_on_path, ci):
        _set_ci(monkeypatch, ci)
        assert _ci_failure() == "git not available" + IN_CI

    @pytest.mark.parametrize("where", ["plain_directory", "nested_directory"])
    @pytest.mark.parametrize("ci", [None, ""])
    def test_outside_a_checkout_of_the_root_it_skips_outside_ci(self, request, monkeypatch,
                                                                 where, ci):
        root = request.getfixturevalue(where)
        _set_ci(monkeypatch, ci)
        with pytest.raises(pytest.skip.Exception) as skipped:
            _tracked_files()
        assert str(skipped.value).startswith(f"not a git checkout of {root}: ")
        assert not str(skipped.value).endswith(IN_CI)

    @pytest.mark.parametrize("where", ["plain_directory", "nested_directory"])
    @pytest.mark.parametrize("ci", ["true", "false", "1"])
    def test_outside_a_checkout_of_the_root_it_fails_in_ci(self, request, monkeypatch,
                                                           where, ci):
        root = request.getfixturevalue(where)
        _set_ci(monkeypatch, ci)
        message = _ci_failure()
        assert message.startswith(f"not a git checkout of {root}: ")
        assert message.endswith(IN_CI)

    @pytest.mark.parametrize("nested", [False, True], ids=["alone", "inside-another-checkout"])
    @pytest.mark.parametrize("ci", [None, "", "true", "false"])
    def test_a_checkout_of_the_root_proceeds_in_ci_or_not(self, monkeypatch, tmp_path,
                                                          nested, ci):
        base = tmp_path.resolve()
        if nested:
            base = _checkout(base / "home")
        root = _checkout(base / "monitoring")
        monkeypatch.setitem(globals(), "REPO_ROOT", root)
        _set_ci(monkeypatch, ci)
        assert sorted(_tracked_files()) == ["a.txt", "sub/b.txt"]

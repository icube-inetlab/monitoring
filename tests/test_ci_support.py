"""The rule for a missing test prerequisite (``ci_support``): fail in CI, skip elsewhere.

``CI`` set to any non-empty value (``false`` included) is CI: the test fails,
its whole message pinned (the requirement, then the pytest job of
.github/workflows/ci.yml as what provides it). ``CI`` unset or empty: the
test skips, the requirement alone as its reason. The callers' own
prerequisites are pinned by their tests (test_dockerignore.py,
test_ruff_config.py; shellcheck's messages by test_shellcheck_support.py).
"""

from __future__ import annotations

import pytest

from ci_support import in_ci, skip_unless_ci

CI_VALUES = ["true", "false", "1", "0", " "]
NOT_CI = [None, ""]
REASONS = ["git not available", "not a git checkout of /x/monitoring: fatal: no"]


def _set_ci(monkeypatch, ci: str | None) -> None:
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)


def _failure(reason: str) -> pytest.fail.Exception:
    """What ``skip_unless_ci(reason)`` fails with; a skip there fails this test
    (``pytest.raises(pytest.fail.Exception)`` would let it skip the test)."""
    try:
        skip_unless_ci(reason)
    except pytest.skip.Exception as skipped:
        pytest.fail(f"skipped instead of failing in CI: {skipped}")
    except pytest.xfail.Exception as xfailed:
        # A subclass of pytest.fail.Exception (pytest 9), yet it never fails the run.
        pytest.fail(f"xfailed instead of failing in CI: {xfailed}")
    except pytest.fail.Exception as failed:
        return failed
    pytest.fail("returned instead of failing in CI")


@pytest.mark.parametrize("ci", CI_VALUES)
def test_any_non_empty_ci_is_ci(monkeypatch, ci):
    _set_ci(monkeypatch, ci)
    assert in_ci() is True


@pytest.mark.parametrize("ci", NOT_CI)
def test_unset_or_empty_ci_is_not_ci(monkeypatch, ci):
    _set_ci(monkeypatch, ci)
    assert in_ci() is False


class TestCiRule:
    def test_in_ci_a_missing_requirement_fails(self, monkeypatch):
        monkeypatch.setenv("CI", "true")
        failed = _failure("git not available")
        assert str(failed) == ("git not available: required in CI (CI is set), the pytest "
                               "job of .github/workflows/ci.yml provides it")

    @pytest.mark.parametrize("reason", REASONS)
    @pytest.mark.parametrize("ci", CI_VALUES)
    def test_in_ci_the_failure_names_the_requirement(self, monkeypatch, ci, reason):
        _set_ci(monkeypatch, ci)
        failed = _failure(reason)
        assert str(failed) == (f"{reason}: required in CI (CI is set), the pytest "
                               "job of .github/workflows/ci.yml provides it")
        # No traceback of the helper: the message is the report.
        assert failed.pytrace is False

    @pytest.mark.parametrize("ci", NOT_CI)
    def test_elsewhere_a_missing_requirement_skips(self, monkeypatch, ci):
        _set_ci(monkeypatch, ci)
        with pytest.raises(pytest.skip.Exception) as skipped:
            skip_unless_ci("git not available")
        assert str(skipped.value) == "git not available"

    @pytest.mark.parametrize("reason", REASONS)
    @pytest.mark.parametrize("ci", NOT_CI)
    def test_elsewhere_the_skip_reason_is_the_requirement(self, monkeypatch, ci, reason):
        _set_ci(monkeypatch, ci)
        with pytest.raises(pytest.skip.Exception) as skipped:
            skip_unless_ci(reason)
        assert str(skipped.value) == reason

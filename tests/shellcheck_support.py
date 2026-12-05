"""shellcheck for the installers' tests (ADR 0019, amendment 1, item 4).

One rule for every shellcheck test, ``ci_support``'s: in CI (``CI`` set and
not empty; GitHub Actions sets ``CI=true``) a missing shellcheck fails the
test, since the ``pytest`` job of ``.github/workflows/ci.yml`` installs it;
elsewhere it skips. With shellcheck present, the test runs it whether in CI
or not. Its own messages, which tests pin.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from ci_support import in_ci

TIMEOUT_S = 60

MISSING_IN_CI = ("shellcheck is required in CI (CI is set) but is not on PATH: "
                 "the pytest job of .github/workflows/ci.yml installs it")


def require_shellcheck() -> str:
    """shellcheck's path; fails the calling test in CI without it, skips it elsewhere."""
    path = shutil.which("shellcheck")
    if path is None:
        if in_ci():
            pytest.fail(MISSING_IN_CI, pytrace=False)
        pytest.skip("shellcheck not installed")
    return path


def shellcheck_at_error_level(script: Path) -> subprocess.CompletedProcess[str]:
    """``shellcheck -S error <script>``, bounded by TIMEOUT_S (see :func:`require_shellcheck`)."""
    return subprocess.run([require_shellcheck(), "-S", "error", str(script)],
                          capture_output=True, text=True, check=False, timeout=TIMEOUT_S)

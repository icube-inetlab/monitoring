"""The rule for a missing test prerequisite: fail in CI, skip elsewhere.

In CI (``CI`` set to a non-empty value, whatever it is: GitHub Actions sets
``CI=true``, and ``CI=false`` counts too) a missing tool or checkout is a
broken run, since the pytest job of .github/workflows/ci.yml provides what
the tests need: the test fails, naming the missing requirement. Elsewhere it
skips, with that requirement as the reason.
"""

from __future__ import annotations

import os
from typing import NoReturn

import pytest


def in_ci() -> bool:
    """Whether the tests run in CI: ``CI`` set to a non-empty value."""
    return bool(os.environ.get("CI"))


def skip_unless_ci(reason: str) -> NoReturn:
    """Fail the calling test in CI, naming ``reason``; skip it with ``reason`` elsewhere."""
    if in_ci():
        pytest.fail(f"{reason}: required in CI (CI is set), the pytest job of "
                    ".github/workflows/ci.yml provides it", pytrace=False)
    pytest.skip(reason)

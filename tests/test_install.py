"""Docker-based smoke test for install.sh (opt-in: ``--run-install``).

Builds the image in tests/install/Dockerfile, which runs install.sh for real
inside a throwaway container with INSTALL_SERVICES=0 and SKIP_CLONE=1 (no
systemd, no PTP hardware, no clone from GitHub), twice: as an earlier
install did (its CPython in root's home), then over it. It checks that uv's
installer left root's home alone, then runs ``monitoring --help`` and
``monitoring --list-drivers`` as ``nobody``.

A successful ``docker build`` is the assertion: it proves the environment setup
(uv, the project virtualenv, the CLI, and the default ppk2 driver: its submodule
and the ``ppk2`` extra) works for a user other than root. This
only needs a Docker daemon (no PPK2/PTP hardware); the application image itself is
tested by the ``docker`` tier (``--run-docker``).
"""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "tests" / "install" / "Dockerfile"


@pytest.mark.install
def test_install_sh_runs_in_a_container():
    if shutil.which("docker") is None:
        pytest.skip("docker is not available")

    # No cache: a changed installer, or what it downloads, always runs.
    result = subprocess.run(
        ["docker", "build", "--quiet", "--no-cache",
         "-f", str(DOCKERFILE), "-t", "monitoring-install-test", "."],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=1200,
    )
    assert result.returncode == 0, (
        "install.sh failed inside the container:\n"
        + (result.stdout[-4000:] + result.stderr[-4000:])
    )

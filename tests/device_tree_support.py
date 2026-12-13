"""A child process that sees a given /proc/device-tree/model, nothing else changed.

The installers' ``board_model`` reads the fixed path ``/proc/device-tree/model``
and takes no override, and the dev PC and CI have no device tree. bubblewrap
(``bwrap``, unprivileged) gives one child a tmpfs over /proc holding only the
fake model file, the host's procfs mounted beside it as ``/proc/host`` with
``/proc/self`` pointing there (bash's ``/dev/fd`` keeps working); the rest of
the filesystem is the host's. Nothing outside the child changes. The prefix is
checked first: without a working bwrap the case is skipped.
"""

import subprocess
from pathlib import Path

import pytest

DEVICE_TREE_MODEL = "/proc/device-tree/model"


def fake_device_tree(directory: Path, model: bytes) -> list[str]:
    """The command prefix running a child whose /proc/device-tree/model holds
    ``model`` (written in ``directory``); skips the case when bwrap cannot."""
    model_file = directory / "device-tree-model"
    model_file.write_bytes(model)
    prefix = ["bwrap", "--dev-bind", "/", "/", "--tmpfs", "/proc", "--bind", "/proc", "/proc/host",
              "--symlink", "host/self", "/proc/self", "--ro-bind", str(model_file),
              DEVICE_TREE_MODEL, "--die-with-parent", "--"]
    # The probe reads the file back through bash's /dev/fd too.
    probe_script = f'cat <(cat {DEVICE_TREE_MODEL})'
    try:
        probe = subprocess.run([*prefix, "bash", "-c", probe_script], capture_output=True,
                               stdin=subprocess.DEVNULL, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        pytest.skip(f"no bwrap to fake {DEVICE_TREE_MODEL}: {error}")
    if probe.returncode != 0 or probe.stdout != model:
        pytest.skip(f"bwrap cannot fake {DEVICE_TREE_MODEL}: {probe.stderr!r}")
    return prefix

# Non-invasive integration test of install.sh in a throwaway container.
#
# It runs the *real* environment setup performed by install.sh (apt build deps,
# uv, the project virtualenv via `uv sync`, the testptp build, and the CLI), but
# skips the parts that cannot run in a plain container:
#   - INSTALL_SERVICES=0 : no systemd services (no init, no /dev/ptp0, no PTP NIC)
#   - SKIP_CLONE=1       : use the code copied into the image (no clone from GitHub)
#
# Build from the repository root:
#   docker build -f tests/install/Dockerfile -t monitoring-install-test .
# A successful build means install.sh produced a working `monitoring` CLI that
# a user other than root can run, also over an earlier install.

FROM debian:bookworm-slim

# install.sh assumes curl + ca-certificates exist; it installs everything else
# itself (git, swig/build-essential, uv, ...).
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# The build context is the repository root (with the ppk2 submodule checked out).
COPY . /opt/monitoring

# An earlier install: its environment's CPython in root's home (uv's default
# before install.sh chose one), which only root can run (/root is mode 700).
RUN INSTALL_SERVICES=0 SKIP_CLONE=1 UV_PYTHON_INSTALL_DIR=/root/.local/share/uv/python \
        /opt/monitoring/install.sh

# Run the installer for real over it, minus services and the clone: it must
# recreate that environment on a CPython under /opt/monitoring.
RUN INSTALL_SERVICES=0 SKIP_CLONE=1 /opt/monitoring/install.sh

# uv's installer must have left root's home alone: no ~/.local/bin, no shell
# profile edited or added, no ~/.config. (uv's cache, ~/.cache/uv, stays, and
# the earlier install's CPython under ~/.local/share.)
RUN test ! -e /root/.local/bin && test ! -e /root/.config && test ! -e /root/.zshrc \
    && ! grep -q 'local/bin/env' /root/.bashrc /root/.profile

# The installer must have produced a working CLI, with the default driver
# (DRIVERS=ppk2: its submodule and the ppk2 extra) usable, for a user other
# than root.
USER nobody
RUN /usr/local/bin/monitoring --help
RUN /usr/local/bin/monitoring --list-drivers | grep -qx 'ppk2 (default): usable'

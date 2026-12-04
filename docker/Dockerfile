# Containerized monitoring service (arm64 or x86_64).
#
# Builds on install.sh (without systemd) and runs the PPS/PTP processes plus the
# TCP service from docker/entrypoint.sh. The GPIO_EXTRA build argument is the uv
# extra (lgpio + gpiozero) of the board: cm4 (the default) or cm5, or empty on
# a host without the serialized Unix time's GPIO (a Pi 4B or 5, a PC), whose
# runs then fall back to --no-pps-ptp (ADR 0019). It is passed explicitly
# because the board model is not visible at build time (/proc/device-tree/model
# is absent in a build); install-docker.sh picks it from the host's model. The
# DRIVERS build argument selects the measurement drivers, as install.sh's DRIVERS
# does (default ppk2, the PPK2 alone; ADR 0013). With picoscope, the build also
# installs Pico's native libps2000a from Pico's apt repository: this project
# never redistributes it, so such an image is built on the node that runs it and
# never published.
#
#   docker build -f docker/Dockerfile -t monitoring-service .
#   docker build -f docker/Dockerfile --build-arg DRIVERS=ppk2,picoscope -t monitoring-service .
#   docker build -f docker/Dockerfile --build-arg GPIO_EXTRA= -t monitoring-service .
#
# The build context must be the repository root, with the submodule of each
# selected driver checked out (git submodule update --init --recursive ppk2,
# plus picoscope_mso for the PicoScope).

FROM debian:bookworm-slim

# The image provides: curl + ca-certs, the PTP tools (ptp4l/phc2sys, from
# linuxptp), tini (PID 1 / zombie reaping), and build-essential (gcc) to compile
# the testptp helper. swig + python3-dev are kept as a fallback toolchain in case
# lgpio ever has to be built from source; installing swig here also makes
# install.sh's ensure_swig short-circuit so it never tries to apt-install the
# Raspberry-Pi-OS-only liblgpio-dev package (absent from plain Debian).
#
# Note: lgpio is normally installed from a prebuilt PyPI wheel (no compilation,
# no liblgpio needed). A wheel only exists for some interpreters, so the lgpio
# extra is pinned to Python 3.12 in the install.sh step below; building lgpio
# from source would require liblgpio.so, which this base image does not provide.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl ca-certificates linuxptp tini \
        swig python3-dev build-essential \
    && rm -rf /var/lib/apt/lists/*

# Comma-separated drivers, among ppk2, picoscope, adecwatts and mcp39f
# (install.sh's DRIVERS). adecwatts adds the Adecwatts MV2 driver, mcp39f the
# MCP39F511N's (pyserial both); their TOML and port come with their compose
# overrides, docker-compose.adecwatts*.yml and docker-compose.mcp39f*.yml (ADR
# 0021, ADR 0023).
ARG DRIVERS=ppk2
# The board's GPIO extra: cm4, cm5, or empty for none (install.sh's FORCE_EXTRA).
ARG GPIO_EXTRA=cm4

# The PicoScope's native libps2000a, from Pico's apt repository, only when
# DRIVERS selects picoscope. Its install script runs ldconfig before it adds
# /opt/picoscope/lib to the loader's configuration, so ldconfig runs again here:
# picosdk finds the library through the ldconfig cache. Without udev, the script
# writes no udev rule; the host's own rule grants the USB access
# (docker/README.md).
RUN case ",${DRIVERS}," in \
        *,picoscope,*) \
            curl -fsSL https://labs.picotech.com/Release.gpg.key \
                -o /usr/share/keyrings/picotech-archive-keyring.asc \
            && echo "deb [signed-by=/usr/share/keyrings/picotech-archive-keyring.asc] https://labs.picotech.com/picoscope7/debian/ picoscope main" \
                > /etc/apt/sources.list.d/picoscope7.list \
            && apt-get update \
            && apt-get install -y --no-install-recommends libps2000a \
            && ldconfig \
            && rm -rf /var/lib/apt/lists/* ;; \
    esac

COPY . /opt/monitoring

# Set to 1 to include the dev dependency group (pytest) so the test suite can run
# inside the image (used by the application Docker image tests, --run-docker). The
# production image keeps the default (0) and stays lean.
ARG INSTALL_DEV=0

# Build the environment for real (uv venv + the GPIO_EXTRA extra and the
# DRIVERS extras + testptp), no systemd. DRIVERS is always given explicitly, so the
# image keeps its default driver if install.sh's default changes.
# UV_PYTHON=3.12 pins the interpreter so uv installs the prebuilt lgpio wheel
# (requires-python is ">=3.12", so uv would otherwise pick the latest Python,
# for which no lgpio wheel exists yet -> source build -> missing liblgpio).
# Pin testptp.c to a tag matching the Bookworm kernel headers (master uses newer
# PTP ioctls absent from this base image's headers).
RUN INSTALL_SERVICES=0 SKIP_CLONE=1 BUILD_TESTPTP=1 FORCE_EXTRA="${GPIO_EXTRA}" DRIVERS="${DRIVERS}" \
        TESTPTP_REF=v6.1 UV_PYTHON=3.12 INSTALL_DEV=${INSTALL_DEV} /opt/monitoring/install.sh

# Control + data TCP endpoints (informational; use --network host on the Pi).
EXPOSE 9000 9001

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/monitoring/docker/entrypoint.sh"]

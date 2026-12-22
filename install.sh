#!/usr/bin/env bash
set -euo pipefail

# Repository URL: HTTPS, a public clone (no credentials asked)
REPO_URL="https://github.com/icube-inetlab/monitoring.git"
INSTALL_DIR="/opt/monitoring"
TESTPTP_DIR="${INSTALL_DIR}/bin"
SERVICE_NAME="pps-enable.service"
PTP_CLIENT_SERVICE1="ptp4l-client.service"
PTP_CLIENT_SERVICE2="phc2sys-client.service"
CLI_NAME="monitoring"
CLI_TARGET="/usr/local/bin/${CLI_NAME}"
PYTHON_BIN="${INSTALL_DIR}/.venv/bin/python"

# Optional behavior flags (default to the full system install):
#   INSTALL_SERVICES=0  skip the systemd service install (pps-enable, ptp4l,
#                       phc2sys) -- useful on hosts without PTP/PPS hardware and
#                       for testing the environment setup in a container.
#   SKIP_CLONE=1        do not clone; use the code already present in
#                       INSTALL_DIR (e.g. copied into a container image).
#   BUILD_TESTPTP=1     build the testptp helper even when INSTALL_SERVICES=0
#                       (the container entrypoint needs it for the PPS setup).
#   FORCE_EXTRA=cm4|cm5 force the uv extra instead of detecting the board model
#                       (a Docker build has no /proc/device-tree/model). Set but
#                       empty: no GPIO extra, the model is not read (an image
#                       built with GPIO_EXTRA=, ADR 0019). Any other value is
#                       refused before any change.
#   DRIVERS=ppk2        comma-separated measurement drivers to install, among
#                       ppk2, picoscope, adecwatts and mcp39f (default: ppk2, the
#                       install of earlier versions). Only their submodules are
#                       checked out, and each one's uv extra is installed (ADR
#                       0013). picoscope also needs Pico's native libps2000a,
#                       which this script does not install; adecwatts and
#                       mcp39f need their TOML (--driver-config;
#                       MONITORING_ADECWATTS_CONFIG and MONITORING_MCP39F_CONFIG
#                       for the TCP service, ADR 0021, ADR 0023).
#   ARCHIVE=<path|URL>  install from an archive (.zip, .tar.gz or .tgz, as
#                       make-archive.sh builds) instead of cloning, so a host
#                       that cannot clone the repository can be installed
#                       (ADR 0016).
#                       Same as --archive.
#   PTP_STACK=host|container|ptp-container
#                       where the PPS/PTP stack (pps-enable, ptp4l, phc2sys)
#                       runs, all of it in one place (ADR 0016): host installs
#                       the systemd units, container installs none (the
#                       container of install-docker.sh runs them), nor does
#                       ptp-container (the PTP container of install-docker.sh
#                       --ptp-only runs them, ADR 0022). Same as --ptp. Unset:
#                       asked on a terminal, else host.
#   STOP_HOST_PTP=1     with a container's stack, stop and disable the host's
#                       units without asking (a run without a terminal refuses
#                       otherwise).
#   UV_PYTHON_INSTALL_DIR=<dir>
#                       where uv puts the CPython it downloads (the project pins
#                       3.12, which Debian does not ship). Default
#                       ${INSTALL_DIR}/.python, which every user can read; uv's
#                       own default is under root's home, mode 700.
#   TCP_SERVICE=1       also install the TCP service (control and data
#                       endpoints) as the systemd unit monitoring-service, the
#                       bare-metal counterpart of the container's (ADR 0019).
#                       Same as --tcp-service. Without it, an installed unit is
#                       left as it is.
#   MONITORING_CONTROL_ADDR, MONITORING_DATA_ADDR
#                       the TCP service's endpoints, written to
#                       /etc/default/monitoring-service (default: the
#                       service's, 0.0.0.0:9000 and 0.0.0.0:9001).
#   MONITORING_ADECWATTS_CONFIG=<toml>
#                       with --tcp-service and the adecwatts driver: the
#                       Adecwatts MV2's TOML (a readable file), written to
#                       /etc/default/monitoring-service for the service (ADR
#                       0021). Unset, the line an earlier install wrote there
#                       is kept; set but empty, it is removed.
#   MONITORING_MCP39F_CONFIG=<toml>
#                       the same with the mcp39f driver: the MCP39F511N's TOML
#                       (ADR 0023). Each driver's line is set, kept or removed
#                       on its own.
INSTALL_SERVICES="${INSTALL_SERVICES:-1}"
SKIP_CLONE="${SKIP_CLONE:-0}"
ARCHIVE="${ARCHIVE:-}"
PTP_STACK="${PTP_STACK:-}"
STOP_HOST_PTP="${STOP_HOST_PTP:-0}"
TCP_SERVICE="${TCP_SERVICE:-0}"
# The records drivers, whose TOML the TCP service reads from
# MONITORING_<DRIVER>_CONFIG in its environment file (ADR 0021 A1, ADR 0023):
# how a refusal names that TOML, and whether each variable was given, even
# empty (resolve_records_configs, install_tcp_service).
RECORDS_DRIVERS=(adecwatts mcp39f)
declare -A RECORDS_TOML=([adecwatts]="the Adecwatts MV2's TOML" [mcp39f]="the MCP39F511N's TOML")
declare -A CONFIG_GIVEN=([adecwatts]="${MONITORING_ADECWATTS_CONFIG+set}"
                         [mcp39f]="${MONITORING_MCP39F_CONFIG+set}")
MONITORING_ADECWATTS_CONFIG="${MONITORING_ADECWATTS_CONFIG:-}"
MONITORING_MCP39F_CONFIG="${MONITORING_MCP39F_CONFIG:-}"
# Set by unpack_archive.
ARCHIVE_ROOT=""
#   INSTALL_DEV=1       also install the dev dependency group (pytest), so the
#                       test suite can run inside the built image.
BUILD_TESTPTP="${BUILD_TESTPTP:-0}"
# Whether FORCE_EXTRA was given, even empty (setup_python_env).
FORCE_EXTRA_GIVEN="${FORCE_EXTRA+set}"
FORCE_EXTRA="${FORCE_EXTRA:-}"
INSTALL_DEV="${INSTALL_DEV:-0}"
DRIVERS="${DRIVERS:-ppk2}"
# Linux tag/branch to fetch testptp.c from. Defaults to master (matches a recent
# Raspberry Pi OS kernel); pin to a stable tag (e.g. v6.1) when building against
# older kernel headers, such as a Debian Bookworm container.
TESTPTP_REF="${TESTPTP_REF:-master}"

# Each driver DRIVERS may name -> its submodule (a path in the repository). A
# driver's uv extra bears its name (pyproject.toml, drivers/registry.py).
declare -A DRIVER_SUBMODULE=([ppk2]=ppk2 [picoscope]=picoscope_mso [adecwatts]=adecwatts [mcp39f]=mcp39f)
# Filled from DRIVERS by resolve_drivers.
DRIVER_SUBMODULES=()
DRIVER_SYNC_ARGS=()

# The systemd service files are taken from the cloned repository
SERVICE_SRC="${INSTALL_DIR}/services/${SERVICE_NAME}"
PTP_CLIENT_SERVICE1_SRC="${INSTALL_DIR}/services/${PTP_CLIENT_SERVICE1}"
PTP_CLIENT_SERVICE2_SRC="${INSTALL_DIR}/services/${PTP_CLIENT_SERVICE2}"
# The PPS/PTP stack, as host units.
HOST_PTP_SERVICES=("${SERVICE_NAME}" "${PTP_CLIENT_SERVICE1}" "${PTP_CLIENT_SERVICE2}")
# Set by check_ptp_stack: the host units to stop and disable once installed,
# since the container runs the stack.
RETIRE_HOST_PTP=()
# The TCP service as a host unit (TCP_SERVICE=1), and its endpoints' file.
TCP_SERVICE_NAME="monitoring-service.service"
TCP_SERVICE_SRC="${INSTALL_DIR}/services/${TCP_SERVICE_NAME}"
TCP_SERVICE_ENV="/etc/default/monitoring-service"

usage() {
    cat <<EOF
Usage: sudo ./install.sh [--archive PATH|URL] [--ptp host|container|ptp-container] [--tcp-service]

  --archive PATH|URL   install from an archive (.zip, .tar.gz, .tgz) instead of
                       cloning the repository
  --ptp host|container|ptp-container
                       where the PPS/PTP stack (pps-enable, ptp4l, phc2sys)
                       runs (ptp-container: the PTP container of
                       install-docker.sh --ptp-only); asked when omitted on a
                       terminal, else host
  --tcp-service        also install the TCP service as the systemd unit
                       monitoring-service

Environment variables: see the comment at the top of this script.
EOF
}

parse_args() {
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --archive|--ptp)
                if [ "$#" -lt 2 ]; then
                    echo "[ERROR] $1 needs a value." >&2
                    exit 1
                fi
                if [ "$1" = "--archive" ]; then ARCHIVE="$2"; else PTP_STACK="$2"; fi
                shift 2 ;;
            --archive=*) ARCHIVE="${1#*=}"; shift ;;
            --ptp=*) PTP_STACK="${1#*=}"; shift ;;
            --tcp-service) TCP_SERVICE=1; shift ;;
            -h|--help) usage; exit 0 ;;
            *)
                echo "[ERROR] Unknown option: $1" >&2
                usage >&2
                exit 1 ;;
        esac
    done
}

# Ask where the PPS/PTP stack runs, if neither --ptp nor PTP_STACK said.
choose_ptp_stack() {
    if [ -z "${PTP_STACK}" ]; then
        if [ -t 0 ]; then
            read -r -p "[INFO] Run the PPS/PTP stack (pps-enable, ptp4l, phc2sys) on the host, in the container, or in the PTP container? [host/container/ptp-container] (host) " PTP_STACK
        fi
        PTP_STACK="${PTP_STACK:-host}"
    fi
    case "${PTP_STACK}" in
        host|container|ptp-container) echo "[INFO] PPS/PTP stack: ${PTP_STACK}" ;;
        *)
            echo "[ERROR] Unknown PPS/PTP stack '${PTP_STACK}' (known: host container ptp-container)." >&2
            exit 1 ;;
    esac
}

# The host's PPS/PTP units that are active or enabled, one per line.
host_ptp_units_in_use() {
    command -v systemctl >/dev/null 2>&1 || return 0
    local svc
    for svc in "${HOST_PTP_SERVICES[@]}"; do
        if [ "$(systemctl is-active "${svc}" 2>/dev/null)" = "active" ] \
                || [ "$(systemctl is-enabled "${svc}" 2>/dev/null)" = "enabled" ]; then
            echo "${svc}"
        fi
    done
}

# The ptp4l and phc2sys processes this host's units did not start (a container's
# stack, for instance), one per line as name[PID].
foreign_ptp_processes() {
    local name unit pid main
    for name in ptp4l phc2sys; do
        unit="${PTP_CLIENT_SERVICE1}"
        [ "${name}" = "phc2sys" ] && unit="${PTP_CLIENT_SERVICE2}"
        main="$(systemctl show -p MainPID --value "${unit}" 2>/dev/null || true)"
        for pid in $(pgrep -x "${name}" || true); do
            [ "${pid}" = "${main}" ] || echo "${name}[${pid}]"
        done
    done
}

# Refuse a mix of the two stacks before any change: the whole stack runs on the
# host or in a container, the monitoring container's or the PTP container (two
# ptp4l fight over the NIC, two phc2sys over the clock, ADR 0016, ADR 0022).
check_ptp_stack() {
    local -a found
    if [ "${PTP_STACK}" = "host" ]; then
        mapfile -t found < <(foreign_ptp_processes)
        if [ "${#found[@]}" -gt 0 ]; then
            echo "[ERROR] A PPS/PTP stack already runs outside this host's units: ${found[*]}." >&2
            echo "[ERROR] Stop what runs it (a container: sudo docker stop -t 35 <its name>), then run this again; to keep the Docker service, run install-docker.sh --ptp host after it, with the deployment's own settings." >&2
            exit 1
        fi
        return
    fi
    mapfile -t found < <(host_ptp_units_in_use)
    [ "${#found[@]}" -gt 0 ] || return 0
    echo "[WARN] The host's PPS/PTP units are in use: ${found[*]}; with the container stack they must be stopped and disabled." >&2
    local answer=""
    if [ "${STOP_HOST_PTP}" = "1" ]; then
        answer="y"
    elif [ -t 0 ]; then
        read -r -p "[INFO] Stop and disable them once installed? [Y/n] " answer
        answer="${answer:-y}"
    fi
    case "${answer}" in
        [Yy]*) RETIRE_HOST_PTP=("${found[@]}") ;;
        *)
            echo "[ERROR] Refusing to install the container stack beside the host's (re-run with STOP_HOST_PTP=1, or --ptp host)." >&2
            exit 1 ;;
    esac
}

retire_host_ptp_units() {
    echo "[INFO] Stopping and disabling the host's PPS/PTP units: ${RETIRE_HOST_PTP[*]}"
    systemctl disable --now "${RETIRE_HOST_PTP[@]}"
}

require_root() {
    if [ "${EUID:-$(id -u)}" -ne 0 ]; then
		echo "[ERROR] This script must be run as root (sudo)." >&2
        exit 1
    fi
}

resolve_drivers() {
    local driver
    local -a drivers
    IFS=',' read -r -a drivers <<< "${DRIVERS}"
    for driver in "${drivers[@]}"; do
        if [ -z "${driver}" ] || [ -z "${DRIVER_SUBMODULE[${driver}]+set}" ]; then
            echo "[ERROR] Unknown driver '${driver}' in DRIVERS=${DRIVERS} (known: ${!DRIVER_SUBMODULE[*]})." >&2
            exit 1
        fi
        DRIVER_SUBMODULES+=("${DRIVER_SUBMODULE[${driver}]}")
        DRIVER_SYNC_ARGS+=(--extra "${driver}")
    done
    echo "[INFO] Drivers: ${DRIVERS}"
}

# A records driver's TOML for the TCP service, MONITORING_<DRIVER>_CONFIG with
# $1 the driver, refused before any change where it cannot apply: given, it
# needs the unit and the driver, and a readable file; set but empty (the line
# removed) needs the unit only.
resolve_records_config() {
    local driver="$1" var="MONITORING_${1^^}_CONFIG"
    [ -n "${CONFIG_GIVEN[${driver}]}" ] || return 0
    if [ "${TCP_SERVICE}" != "1" ]; then
        echo "[ERROR] ${var} applies to the TCP service only (--tcp-service)." >&2
        exit 1
    fi
    [ -n "${!var}" ] || return 0
    if [[ ",${DRIVERS}," != *,${driver},* ]]; then
        echo "[ERROR] ${var} applies with the ${driver} driver only (DRIVERS=${DRIVERS})." >&2
        exit 1
    fi
    # The service runs in INSTALL_DIR: a relative path would no longer resolve.
    case "${!var}" in
        /*) ;;
        *) printf -v "${var}" '%s' "${PWD}/${!var}" ;;
    esac
    case "${!var}" in
        *$'\n'*|*\\*)
            echo "[ERROR] ${var} cannot hold a newline or a backslash (${TCP_SERVICE_ENV} would alter it)." >&2
            exit 1 ;;
    esac
    # systemd strips the blanks ending an EnvironmentFile value.
    case "${!var}" in
        *" "|*$'\t')
            echo "[ERROR] ${var} cannot end with a space or a tab (${TCP_SERVICE_ENV} would alter it)." >&2
            exit 1 ;;
    esac
    if [ ! -f "${!var}" ] || [ ! -r "${!var}" ]; then
        echo "[ERROR] ${var}=${!var}: not a readable file (${RECORDS_TOML[${driver}]}, see ${driver}/examples)." >&2
        exit 1
    fi
    # An archive install replaces the install tree: a TOML reached through it
    # would leave the unit a missing path.
    if [ -n "${ARCHIVE}" ] && path_through "${INSTALL_DIR}" "${!var}"; then
        echo "[ERROR] ${var}=${!var} is inside ${INSTALL_DIR}, which the archive install replaces: keep the TOML outside it." >&2
        exit 1
    fi
}

# Whether reaching the path $2 goes through the directory $1 at any step (ADR
# 0019, amendment 5): $2 (absolute, or relative to the working directory) is
# walked from / one component at a time, each link met followed one hop at a
# time (its target, absolute or relative to the link's directory, walked in
# turn), every step compared with $1 resolved. A link in $1 is deleted with
# it, wherever it points; one leading into it loses its target. A link loop
# (over 40 links) that never reaches $1 is not refused here.
path_through() {
    local tree path="$2" done="" cur target part hops=0
    local -a todo more
    tree="$(realpath -m -- "$1")"
    case "${path}" in
        /*) ;;
        *) path="${PWD}/${path}" ;;
    esac
    # NUL-delimited reads: a newline is a byte of a name or a link target.
    IFS=/ read -r -d '' -a todo < <(printf '%s\0' "${path}") || true
    while [ "${#todo[@]}" -gt 0 ]; do
        part="${todo[0]}"
        todo=("${todo[@]:1}")
        case "${part}" in
            ""|.) continue ;;
            ..) done="${done%/*}"; continue ;;
        esac
        cur="${done}/${part}"
        case "${cur}" in
            "${tree}"|"${tree}"/*) return 0 ;;
        esac
        if [ -L "${cur}" ]; then
            hops=$((hops + 1))
            [ "${hops}" -le 40 ] || return 1
            IFS= read -r -d '' target < <(readlink -z -- "${cur}") || return 1
            [[ "${target}" != /* ]] || done=""
            IFS=/ read -r -d '' -a more < <(printf '%s\0' "${target}") || true
            todo=("${more[@]}" "${todo[@]}")
        else
            done="${cur}"
        fi
    done
    return 1
}

# FORCE_EXTRA, refused before any change unless cm4, cm5 or empty, as
# install-docker.sh refuses GPIO_EXTRA (ADR 0019, amendment 4): uv would refuse
# an unknown extra only after the clone and the build tools.
check_force_extra() {
    case "${FORCE_EXTRA}" in
        cm4|cm5|"") ;;
        *)
            echo "[ERROR] Unknown GPIO extra '${FORCE_EXTRA}' in FORCE_EXTRA (known: cm4 cm5, or empty for none)." >&2
            exit 1 ;;
    esac
}

# An archive reinstall of the TCP unit keeps the TOML line of each records
# driver not given again (install_tcp_service): refuse, before any change, one
# the archive install would leave pointing through the replaced tree (ADR
# 0019, amendment 5). The unit runs in INSTALL_DIR: a relative path lies in it.
check_kept_records_configs() {
    local driver var line value
    [ -n "${ARCHIVE}" ] && [ "${TCP_SERVICE}" = "1" ] && [ -f "${TCP_SERVICE_ENV}" ] || return 0
    for driver in "${RECORDS_DRIVERS[@]}"; do
        [ -z "${CONFIG_GIVEN[${driver}]}" ] || continue
        var="MONITORING_${driver^^}_CONFIG"
        line="$(grep "^${var}=" "${TCP_SERVICE_ENV}" | tail -n 1 || true)"
        value="${line#*=}"
        [ -n "${value}" ] || continue
        # A value install.sh never writes (blanks around it, a CR, a leading
        # quote, a backslash) is read otherwise by systemd: not checked, refused.
        case "${value}" in
            " "*|$'\t'*|*" "|*$'\t'|*$'\r'*|\"*|\'*|*\\*)
                echo "[ERROR] ${TCP_SERVICE_ENV} keeps ${var}=${value@Q}, which install.sh does not write that way: give ${var} a TOML outside ${INSTALL_DIR}, or ${var}= to remove the line." >&2
                exit 1 ;;
            /*) path_through "${INSTALL_DIR}" "${value}" || continue ;;
        esac
        echo "[ERROR] ${TCP_SERVICE_ENV} keeps ${var}=${value}, inside ${INSTALL_DIR}, which the archive install replaces: give ${var} a TOML outside it, or ${var}= to remove the line." >&2
        exit 1
    done
}

# Every records driver's TOML for the TCP service (ADR 0021 A1, ADR 0023).
resolve_records_configs() {
    local driver
    for driver in "${RECORDS_DRIVERS[@]}"; do
        resolve_records_config "${driver}"
    done
}

ensure_uv() {
    # uv lives under /opt alongside the project
    UV_OPT_BIN="${INSTALL_DIR}/bin/uv"
    if [ ! -x "${UV_OPT_BIN}" ]; then
        echo "[INFO] Installing uv under ${INSTALL_DIR}/bin..."
        if ! command -v curl >/dev/null 2>&1; then
            echo "[ERROR] curl is required to install uv." >&2
            exit 1
        fi

        # The official installer, unmanaged: uv and uvx go straight into bin/,
        # and root's home is left alone (no ~/.local/bin, no line in its shell
        # profiles, no install receipt).
        curl -LsSf https://astral.sh/uv/install.sh | env UV_UNMANAGED_INSTALL="${INSTALL_DIR}/bin" sh

        if [ ! -x "${UV_OPT_BIN}" ]; then
            echo "[ERROR] uv installer finished but ${UV_OPT_BIN} is missing." >&2
            exit 1
        fi

        # Optionally expose uv system-wide via a symlink
        mkdir -p /usr/local/bin
        ln -sf "${UV_OPT_BIN}" /usr/local/bin/uv
    fi

    export PATH="$(dirname "${UV_OPT_BIN}"):/usr/local/bin:${PATH}"
}

ensure_git() {
    if command -v git >/dev/null 2>&1; then
        return
    fi

    echo "[INFO] Installing git..."

    if command -v apt-get >/dev/null 2>&1; then
        PKG_MGR="apt-get"
    elif command -v apt >/dev/null 2>&1; then
        PKG_MGR="apt"
    else
        echo "[ERROR] Unable to install git: neither apt nor apt-get is available." >&2
        exit 1
    fi

    "${PKG_MGR}" update
    "${PKG_MGR}" install -y git

    if ! command -v git >/dev/null 2>&1; then
        echo "[ERROR] git could not be installed." >&2
        exit 1
    fi
}

ensure_swig() {
    if command -v swig >/dev/null 2>&1; then
        return
    fi

    echo "[INFO] Installing required build tools (swig, python3-dev, build-essential, liblgpio-dev)..."

    if command -v apt-get >/dev/null 2>&1; then
        PKG_MGR="apt-get"
    elif command -v apt >/dev/null 2>&1; then
        PKG_MGR="apt"
    else
		echo "[ERROR] Unable to install swig: neither apt nor apt-get is available." >&2
        exit 1
    fi

    "${PKG_MGR}" update
    "${PKG_MGR}" install -y swig python3-dev build-essential liblgpio-dev

        if ! command -v swig >/dev/null 2>&1; then
		echo "[ERROR] swig could not be installed." >&2
        exit 1
    fi
}

clone_repo() {
    if [ "${SKIP_CLONE}" = "1" ]; then
        echo "[INFO] SKIP_CLONE=1: using the code already present in ${INSTALL_DIR}."
        return
    fi

    if [ -e "${INSTALL_DIR}/.git" ]; then
        echo "[INFO] Repository already exists in ${INSTALL_DIR}, updating the driver submodules."
        ensure_git
        git -C "${INSTALL_DIR}" submodule update --init --recursive -- "${DRIVER_SUBMODULES[@]}"
        return
    fi

    ensure_git

    echo "[INFO] Cloning repository into ${INSTALL_DIR}..."
    mkdir -p "$(dirname "${INSTALL_DIR}")"
    git clone "${REPO_URL}" "${INSTALL_DIR}"
    # Only the selected drivers' submodules (e.g. ppk2); each uses a relative
    # URL, so it inherits this clone's transport (HTTPS here).
    git -C "${INSTALL_DIR}" submodule update --init --recursive -- "${DRIVER_SUBMODULES[@]}"
}

ensure_unzip() {
    if command -v unzip >/dev/null 2>&1; then
        return
    fi
    echo "[INFO] Installing unzip..."
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update
        apt-get install -y unzip
    else
        echo "[ERROR] unzip is required for a .zip archive, and apt-get is not available." >&2
        exit 1
    fi
}

# Download the ARCHIVE URL into $1, or exit 1. Bounded like the testptp fetch
# (three retries for transient errors, a 10 s connection timeout), with a
# 600 s limit per transfer and a 900 s retry budget, so that a long Retry-After
# cannot block the install. Success needs curl's exit 0 AND a final HTTP 2xx:
# curl 8.14 exits 0 after a --fail error it gives up retrying.
download_archive() {
    local file="$1" status="" curl_rc=0 http reason
    echo "[INFO] Downloading the archive ${ARCHIVE}..."
    status="$(curl --fail --location --proto-redir =http,https --silent --show-error \
        --retry 3 --connect-timeout 10 --max-time 600 --retry-max-time 900 \
        --output "${file}" --write-out '%{http_code}' "${ARCHIVE}")" || curl_rc=$?
    http="${status:-000}"
    [ "${http}" != "000" ] || http="no HTTP response"
    if [ "${curl_rc}" -ne 0 ]; then
        case "${curl_rc}:${status}" in
            28:*|22:408|22:429|22:500|22:502|22:503|22:504)
                reason="transient download failure; retry count or time budget exhausted" ;;
            *) reason="download failure" ;;
        esac
    else
        case "${status}" in
            2[0-9][0-9]) return 0 ;;
            408|429|500|502|503|504)
                reason="transient download failure; retry count or time budget exhausted" ;;
            *) reason="download failure: expected final HTTP 2xx" ;;
        esac
    fi
    echo "[ERROR] Archive ${reason} (URL: ${ARCHIVE}, HTTP: ${http}, curl exit: ${curl_rc})." >&2
    exit 1
}

# Unpack ARCHIVE (a path, or an http(s) URL fetched with curl; .zip, .tar.gz or
# .tgz) into the empty directory $1. ARCHIVE_ROOT is set to the directory that
# holds the project: the archive's single top-level directory, or the unpacked
# tree itself. (A variable, not printed: errexit does not reach a command
# substitution.)
unpack_archive() {
    local dest="$1" name="${ARCHIVE%%\?*}" file="${ARCHIVE}"
    case "${ARCHIVE}" in
        http://*|https://*)
            if ! command -v curl >/dev/null 2>&1; then
                echo "[ERROR] curl is required to download ${ARCHIVE}." >&2
                exit 1
            fi
            file="${dest}/download"
            download_archive "${file}" ;;
    esac
    if [ ! -f "${file}" ]; then
        echo "[ERROR] Archive not found: ${ARCHIVE}" >&2
        exit 1
    fi
    mkdir "${dest}/tree"
    case "${name}" in
        *.zip) ensure_unzip; unzip -q "${file}" -d "${dest}/tree" ;;
        *.tar.gz|*.tgz) tar -xzf "${file}" -C "${dest}/tree" ;;
        *)
            echo "[ERROR] Unsupported archive ${ARCHIVE}: expected .zip, .tar.gz or .tgz." >&2
            exit 1 ;;
    esac
    local entries=("${dest}/tree"/*)
    if [ "${#entries[@]}" -eq 1 ] && [ -d "${entries[0]}" ]; then
        ARCHIVE_ROOT="${entries[0]}"
    else
        ARCHIVE_ROOT="${dest}/tree"
    fi
}

# Refuse an unpacked tree that is not the project, or lacks a selected driver.
check_archive_tree() {
    local root="$1" submodule
    if [ ! -f "${root}/monitor.py" ]; then
        echo "[ERROR] ${ARCHIVE} holds no monitoring tree (no monitor.py at its top)." >&2
        exit 1
    fi
    for submodule in "${DRIVER_SUBMODULES[@]}"; do
        if [ -z "$(ls -A "${root}/${submodule}" 2>/dev/null)" ]; then
            echo "[ERROR] ${ARCHIVE} lacks the ${submodule} driver (DRIVERS=${DRIVERS}): build it from a checkout of that submodule (make-archive.sh)." >&2
            exit 1
        fi
    done
}

# Install the code from ARCHIVE in place of a clone (ADR 0016). An earlier
# install's code is replaced; its environment (.venv, its CPython in .python)
# and helpers (bin/: uv, testptp) stay. A subshell, whose exit removes the
# unpacked copy.
install_from_archive() (
    local tmp
    case "${INSTALL_DIR}" in
        ""|/)
            echo "[ERROR] Refusing to install into '${INSTALL_DIR}'." >&2
            exit 1 ;;
    esac
    if [ -e "${INSTALL_DIR}/.git" ]; then # a file in a linked worktree
        echo "[ERROR] ${INSTALL_DIR} is a git checkout: update it with git, or remove it to install from an archive." >&2
        exit 1
    fi
    tmp="$(mktemp -d)"
    trap 'rm -rf -- "${tmp}"' EXIT
    unpack_archive "${tmp}"
    check_archive_tree "${ARCHIVE_ROOT}"
    echo "[INFO] Installing ${ARCHIVE} into ${INSTALL_DIR}..."
    mkdir -p "${INSTALL_DIR}"
    find "${INSTALL_DIR}" -mindepth 1 -maxdepth 1 ! -name .venv ! -name .python ! -name bin -exec rm -rf {} +
    cp -a "${ARCHIVE_ROOT}/." "${INSTALL_DIR}/"
)

board_model() {
    # stderr silenced first: a failed input redirection reports before it.
    tr -d '\0' 2>/dev/null </proc/device-tree/model || true
}

setup_python_env() {
    echo "[INFO] Setting up Python environment with uv..."
    ensure_uv

    cd "${INSTALL_DIR}"

    # The environment's python links to the CPython uv downloads: under root's
    # home by default, which no other user can enter, so `monitoring` would run
    # for root alone.
    export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-${INSTALL_DIR}/.python}"
    # An earlier install's environment may link there, and uv keeps an
    # environment whose interpreter still matches: recreate it.
    local venv_python="${INSTALL_DIR}/.venv/bin/python"
    if [ -e "${venv_python}" ] && ! runuser -u nobody -- "${venv_python}" -c '' 2>/dev/null; then
        echo "[INFO] ${venv_python} cannot run as another user: recreating ${INSTALL_DIR}/.venv."
        rm -rf "${INSTALL_DIR}/.venv"
    fi

    # Optionally include the dev dependency group (pytest) so the test suite can
    # run inside the built image (used by the application Docker image tests).
    DEV_SYNC_ARGS=""
    if [ "${INSTALL_DEV}" = "1" ]; then
        echo "[INFO] Including dev dependencies (pytest)."
        DEV_SYNC_ARGS="--group dev"
    fi

    # Allow forcing the uv extra (e.g. in a Docker build, where the board model
    # is not visible via /proc/device-tree/model).
    if [ -n "${FORCE_EXTRA}" ]; then
        echo "[INFO] Forcing uv extra: ${FORCE_EXTRA}"
        ensure_swig
        uv sync --extra "${FORCE_EXTRA}" "${DRIVER_SYNC_ARGS[@]}" ${DEV_SYNC_ARGS}
        return
    fi
    if [ -n "${FORCE_EXTRA_GIVEN}" ]; then
        echo "[INFO] FORCE_EXTRA is empty: no GPIO extra (runs fall back to --no-pps-ptp)."
        uv sync "${DRIVER_SYNC_ARGS[@]}" ${DEV_SYNC_ARGS}
        return
    fi

    # Detect board model (Compute Module 4/5) to choose uv extras
    MODEL="$(board_model)"

    echo "Detected model: ${MODEL:-unknown}"

    # The build tools (incl. liblgpio-dev, a Raspberry Pi OS package) are only
    # needed to build lgpio for the cm4/cm5 extras; they are installed only on
    # those paths so the default install stays portable (e.g. plain Debian).
    if [[ "$MODEL" == *"Compute Module 4"* ]]; then
        echo "Installing CM4 dependencies (lgpio, gpiozero)..."
        ensure_swig
        uv sync --extra cm4 "${DRIVER_SYNC_ARGS[@]}" ${DEV_SYNC_ARGS}

    elif [[ "$MODEL" == *"Compute Module 5"* ]]; then
        echo "Installing CM5 dependencies (lgpio, gpiozero)..."
        ensure_swig
        uv sync --extra cm5 "${DRIVER_SYNC_ARGS[@]}" ${DEV_SYNC_ARGS}

    else
        echo "Unknown model, installing default dependencies..."
        echo "You may not be able to use PPS-PTP features without a supported board..."
        uv sync "${DRIVER_SYNC_ARGS[@]}" ${DEV_SYNC_ARGS}
    fi
}

# Keep build cleanup and working-directory changes local to this function.
install_testptp() (
    local tmpdir="" staged="" status="" curl_rc=0 http reason
    local url="https://raw.githubusercontent.com/torvalds/linux/${TESTPTP_REF}/tools/testing/selftests/ptp/testptp.c"
    echo "[INFO] Installing testptp into ${TESTPTP_DIR}..."

    if ! command -v gcc >/dev/null 2>&1; then
        echo "[ERROR] gcc is required to build testptp." >&2
        return 1
    fi

    if ! command -v curl >/dev/null 2>&1; then
        echo "[ERROR] curl is required to download testptp.c." >&2
        return 1
    fi

    trap '[ -z "${staged}" ] || rm -f -- "${staged}"; [ -z "${tmpdir}" ] || rm -rf -- "${tmpdir}"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    tmpdir="$(mktemp -d)" || return 1
    echo "[INFO] Downloading testptp.c (ref: ${TESTPTP_REF}, URL: ${url})..."
    status="$(curl --fail --location --silent --show-error \
        --retry 3 --connect-timeout 10 --max-time 60 --retry-max-time 180 \
        --output "${tmpdir}/testptp.c" --write-out '%{http_code}' "${url}")" || curl_rc=$?
    http="${status:-000}"
    [ "${http}" != "000" ] || http="no HTTP response"
    if [ "${curl_rc}" -ne 0 ]; then
        case "${curl_rc}:${status}" in
            28:*|22:408|22:429|22:500|22:502|22:503|22:504)
                reason="transient download failure; retry count or time budget exhausted" ;;
            *) reason="download failure" ;;
        esac
        echo "[ERROR] testptp ${reason} (ref: ${TESTPTP_REF}, URL: ${url}, HTTP: ${http}, curl exit: ${curl_rc})." >&2
        return 1
    fi
    case "${status}" in
        2[0-9][0-9]) ;;
        408|429|500|502|503|504)
            # curl 8.14 exits 0 after a --fail error it gives up retrying (a
            # Retry-After beyond --retry-max-time): the status tells it apart.
            echo "[ERROR] testptp transient download failure; retry count or time budget exhausted (ref: ${TESTPTP_REF}, URL: ${url}, HTTP: ${http}, curl exit: ${curl_rc})." >&2
            return 1 ;;
        *)
            echo "[ERROR] testptp download failure: expected final HTTP 2xx (ref: ${TESTPTP_REF}, URL: ${url}, HTTP: ${http}, curl exit: ${curl_rc})." >&2
            return 1 ;;
    esac
    if [ ! -s "${tmpdir}/testptp.c" ]; then
        echo "[ERROR] testptp download failure: empty source (ref: ${TESTPTP_REF}, URL: ${url}, HTTP: ${http}, curl exit: ${curl_rc})." >&2
        return 1
    fi
    echo "[INFO] Compiling testptp..."
    if ! gcc -Wall -lrt "${tmpdir}/testptp.c" -o "${tmpdir}/testptp"; then
        echo "[ERROR] testptp compilation failure (ref: ${TESTPTP_REF}, URL: ${url}, HTTP: ${http}, curl exit: ${curl_rc}); installed helper unchanged." >&2
        return 1
    fi
    if ! mkdir -p "${TESTPTP_DIR}" \
        || ! staged="$(mktemp "${TESTPTP_DIR}/.testptp.XXXXXX")" \
        || ! cp "${tmpdir}/testptp" "${staged}" \
        || ! chmod 755 "${staged}" \
        || ! mv -fT -- "${staged}" "${TESTPTP_DIR}/testptp"; then
        echo "[ERROR] Cannot install the compiled testptp; installed helper unchanged." >&2
        return 1
    fi
    echo "[INFO] testptp installed in ${TESTPTP_DIR}/testptp"
)

install_service() {
    if [ ! -f "${SERVICE_SRC}" ]; then
        echo "[ERROR] Service file not found: ${SERVICE_SRC}" >&2
        exit 1
    fi

    echo "[INFO] Installing systemd service ${SERVICE_NAME}..."
    cp "${SERVICE_SRC}" "/etc/systemd/system/${SERVICE_NAME}"

    systemctl daemon-reload
    systemctl enable "${SERVICE_NAME}"
    systemctl restart "${SERVICE_NAME}"

    echo "[INFO] Service ${SERVICE_NAME} installed and started."
}

install_ptp_client_services() {
    # Ensure linuxptp is installed (provides ptp4l and phc2sys)
    if ! command -v ptp4l >/dev/null 2>&1 || ! command -v phc2sys >/dev/null 2>&1; then
        if command -v apt-get >/dev/null 2>&1; then
            PKG_MGR="apt-get"
        elif command -v apt >/dev/null 2>&1; then
            PKG_MGR="apt"
        else
            echo "[ERROR] Unable to install linuxptp: neither apt nor apt-get is available." >&2
            return 1
        fi

        echo "[INFO] Installing linuxptp (ptp4l, phc2sys)..."
        "${PKG_MGR}" update
        "${PKG_MGR}" install -y linuxptp
    fi

    if [ ! -f "${PTP_CLIENT_SERVICE1_SRC}" ] || [ ! -f "${PTP_CLIENT_SERVICE2_SRC}" ]; then
        echo "[ERROR] PTP client service files not found in ${INSTALL_DIR}/services." >&2
        return 1
    fi

    echo "[INFO] Installing PTP client services (${PTP_CLIENT_SERVICE1}, ${PTP_CLIENT_SERVICE2})..."
    cp "${PTP_CLIENT_SERVICE1_SRC}" "/etc/systemd/system/${PTP_CLIENT_SERVICE1}"
    cp "${PTP_CLIENT_SERVICE2_SRC}" "/etc/systemd/system/${PTP_CLIENT_SERVICE2}"

    systemctl daemon-reload
    systemctl enable "${PTP_CLIENT_SERVICE1}" "${PTP_CLIENT_SERVICE2}"
    systemctl restart "${PTP_CLIENT_SERVICE1}" "${PTP_CLIENT_SERVICE2}"

    echo "[INFO] PTP client services installed and started."
}

# The TCP service as a host unit, with the endpoints given (the service's
# defaults otherwise) in its environment file, rewritten at every install, and
# each records driver's TOML: the one given, none when given empty, else the
# line an earlier install wrote (kept, so that a reinstall does not lose it).
install_tcp_service() {
    if [ ! -f "${TCP_SERVICE_SRC}" ]; then
        echo "[ERROR] Service file not found: ${TCP_SERVICE_SRC}" >&2
        exit 1
    fi

    local driver var line
    local -a config_lines=()
    for driver in "${RECORDS_DRIVERS[@]}"; do
        var="MONITORING_${driver^^}_CONFIG"
        if [ -n "${CONFIG_GIVEN[${driver}]}" ]; then
            if [ -n "${!var}" ]; then
                config_lines+=("${var}=${!var}")
            fi
        elif [ -f "${TCP_SERVICE_ENV}" ]; then
            line="$(grep "^${var}=" "${TCP_SERVICE_ENV}" | tail -n 1 || true)"
            if [ -n "${line}" ]; then
                config_lines+=("${line}")
            fi
        fi
    done

    echo "[INFO] Installing systemd service ${TCP_SERVICE_NAME}..."
    {
        echo "# Written by install.sh: the endpoints of ${TCP_SERVICE_NAME}."
        if [ -n "${MONITORING_CONTROL_ADDR:-}" ]; then
            echo "MONITORING_CONTROL_ADDR=${MONITORING_CONTROL_ADDR}"
        fi
        if [ -n "${MONITORING_DATA_ADDR:-}" ]; then
            echo "MONITORING_DATA_ADDR=${MONITORING_DATA_ADDR}"
        fi
        if [ "${#config_lines[@]}" -gt 0 ]; then
            printf '%s\n' "${config_lines[@]}"
        fi
    } > "${TCP_SERVICE_ENV}"
    cp "${TCP_SERVICE_SRC}" "/etc/systemd/system/${TCP_SERVICE_NAME}"

    systemctl daemon-reload
    systemctl enable "${TCP_SERVICE_NAME}"
    systemctl restart "${TCP_SERVICE_NAME}"

    echo "[INFO] Service ${TCP_SERVICE_NAME} installed and started."
}

install_cli() {
    if [ -z "${CLI_TARGET}" ]; then
        echo "[ERROR] CLI_TARGET is not set." >&2
        return 1
    fi

    echo "[INFO] Installing '${CLI_NAME}' command in ${CLI_TARGET}..."

    # Use the Python from the project virtual environment for consistency
    if [ ! -x "${PYTHON_BIN}" ]; then
        echo "[ERROR] Python virtual environment not found at ${PYTHON_BIN}." >&2
        echo "[ERROR] Make sure 'uv sync' (or another env creation step) has created the .venv." >&2
        return 1
    fi

    cat > "${CLI_TARGET}" << EOF
#!/usr/bin/env bash
set -euo pipefail

exec "${PYTHON_BIN}" "${INSTALL_DIR}/monitor.py" "\$@"
EOF

    chmod 755 "${CLI_TARGET}"
    echo "[INFO] Command '${CLI_NAME}' installed. You can now run: ${CLI_NAME}"
}

main() {
    parse_args "$@"
    resolve_drivers
    resolve_records_configs
    check_force_extra
    require_root
    check_kept_records_configs

    echo "[INFO] Starting installation of monitoring project."

    if [ "${INSTALL_SERVICES}" = "1" ]; then
        choose_ptp_stack
        check_ptp_stack
    fi
    if [ -n "${ARCHIVE}" ]; then
        install_from_archive
    else
        clone_repo
    fi
    setup_python_env
    install_cli

    if [ "${INSTALL_SERVICES}" != "1" ]; then
        echo "[INFO] INSTALL_SERVICES=0: skipping the systemd services (pps-enable, ptp4l, phc2sys)."
        # The container runs the PPS/PTP processes itself (no systemd), so it
        # still needs the testptp helper used by the PPS setup.
        if [ "${BUILD_TESTPTP}" = "1" ]; then
            install_testptp || return 1
        fi
    elif [ "${PTP_STACK}" = "host" ]; then
        # PPS/PTP infrastructure: testptp is built only because pps-enable.service
        # uses it, so it lives with the systemd services under this flag.
        install_testptp || return 1
        # ptp4l first: pps-enable re-arms the PPS once ptp4l is SLAVE.
        install_ptp_client_services
        install_service
    else
        if [ "${#RETIRE_HOST_PTP[@]}" -gt 0 ]; then
            retire_host_ptp_units
        fi
        if [ "${PTP_STACK}" = "ptp-container" ]; then
            echo "[INFO] PPS/PTP stack in the PTP container: no systemd service installed (install-docker.sh --ptp-only runs it)."
        else
            echo "[INFO] PPS/PTP stack in the container: no systemd service installed (install-docker.sh --ptp container runs it)."
        fi
    fi

    if [ "${TCP_SERVICE}" = "1" ]; then
        install_tcp_service
    fi

    echo "[INFO] Installation complete. Project installed in ${INSTALL_DIR}."
}

# Run only when executed, not when sourced (tests/test_install_sh.py calls the
# functions one by one).
if [ "${BASH_SOURCE[0]:-$0}" = "$0" ]; then
    main "$@"
fi

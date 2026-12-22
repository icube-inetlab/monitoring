#!/usr/bin/env bash
set -euo pipefail
# Shell options inherited through SHELLOPTS or BASHOPTS would change what the
# wizard exports (allexport), prints (xpg_echo) or matches (nocasematch).
set +o allexport
shopt -u nocasematch xpg_echo

# Install wizard (ADR 0019): a whiptail front end to install.sh (bare metal) and
# install-docker.sh (Docker). It probes the host first (board, PTP hardware
# clock, the PPS/PTP stack in place, Docker, USB devices, network), offers only
# the options this host can use, asks the questions left, then shows and runs
# the installer's command with every answer as a flag or a variable: the
# installer itself asks nothing. Docker with the host's PPS/PTP units, when
# they are not active yet, runs two commands: install.sh --ptp host first, then
# install-docker.sh (ADR 0019, amendment 2).
#
# Board policy: the PPS/PTP stack is offered on a CM4 or a CM5 whose PTP
# hardware clock has a periodic output (the PPS) and whose eth0 exists. A Pi 4B
# or 5 has no PPS output pin (sync_out), and a host that is not a Raspberry Pi
# has no GPIO for the serialized Unix time: no PPS/PTP there, the acquisitions
# use --no-pps-ptp.
#
# The .run file make-archive.sh builds runs this script with --archive (its
# payload), so a host that cannot clone the repository is installed from
# that one file.
#
# Usage: sudo ./setup.sh [--archive PATH|URL] [--dry-run]
#   --archive PATH|URL  install from this archive (make-archive.sh); without it,
#                       the installers clone the repository
#   --dry-run           probe and ask, then print the command; change nothing
#                       (runs without root, some probes then unknown)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# Only the self-extracting wrapper sets this: saved examples must outlive it.
WIZARD_TEMP_ROOT="${MONITORING_WIZARD_TEMP_ROOT:-}"

# Read-only inputs of the probes; tests point them at fake trees.
DEVICE_TREE_MODEL="${DEVICE_TREE_MODEL:-/proc/device-tree/model}"
SYS_ROOT="${SYS_ROOT:-/sys}"
DEV_ROOT="${DEV_ROOT:-/dev}"
INSTALL_DIR="${INSTALL_DIR:-/opt/monitoring}"
TCP_SERVICE_UNIT="${TCP_SERVICE_UNIT:-/etc/systemd/system/monitoring-service.service}"
# The deployment directory whose .env a re-run reads: the wizard's own input,
# passed to install-docker.sh by the command when it differs from the default.
DEFAULT_DOCKER_DIR="/opt/monitoring-docker"
DOCKER_DIR="${MONITORING_DOCKER_DIR:-${DEFAULT_DOCKER_DIR}}"
WHIPTAIL="${WHIPTAIL:-whiptail}"
LOG_FILE="${LOG_FILE:-/var/log/monitoring-install.log}"

TITLE="Monitoring installer"
HOST_PTP_UNITS=("pps-enable.service" "ptp4l-client.service" "phc2sys-client.service")
# install-docker.sh names the PTP container <container>-ptp (docker-compose.ptp.yml).
PTP_CONTAINER_SUFFIX="-ptp"
# The environment file of install.sh's TCP unit (--tcp-service).
TCP_SERVICE_ENV="/etc/default/monitoring-service"
# USB IDs: the PPK2, and Pico Technology's vendor (the PicoScope).
PPK2_USB_ID="1915:c00a"
PICO_USB_VENDOR="0ce9"
# The Adecwatts MV2's USB-serial bridge, a Silicon Labs CP2102: a generic chip,
# so a CP2102 is reported, never taken for an MV2 (ADR 0021).
CP2102_USB_ID="10c4:ea60"
# The MCP39F511N's board bridge, a Microchip MCP2221: a generic chip as well,
# reported, never taken for the meter (ADR 0023).
MCP2221_USB_ID="04d8:00dd"
# Hosts the installers download from: uv's installer, CPython and testptp.c
# (GitHub), the Python packages, and Docker with its base image.
NET_URLS=(https://astral.sh https://github.com https://raw.githubusercontent.com
          https://pypi.org https://files.pythonhosted.org
          https://download.docker.com https://registry-1.docker.io)
DEFAULT_CONTROL_ADDR="0.0.0.0:9000"
DEFAULT_DATA_ADDR="0.0.0.0:9001"
# The installers' settings and the variables their compose files interpolate.
# The wizard's command is their only source (ADR 0019, amendment 4): the
# command unsets those this shell would pass on and does not assign.
INSTALLER_SETTINGS=(ARCHIVE BUILD_TESTPTP FORCE_EXTRA INSTALL_DEV INSTALL_SERVICES PTP_STACK
    SKIP_CLONE STOP_HOST_PTP TCP_SERVICE TESTPTP_REF UV_PYTHON_INSTALL_DIR
    MONITORING_CONTROL_ADDR MONITORING_DATA_ADDR MONITORING_ADECWATTS_CONFIG
    MONITORING_MCP39F_CONFIG REPO_URL REPO_REF PTP_ONLY GPIO_EXTRA MONITORING_DOCKER_DIR
    MONITORING_IMAGE MONITORING_IMAGE_NAME MONITORING_CONTAINER MONITORING_PROJECT
    ADECWATTS_CONFIG ADECWATTS_PORT MCP39F_CONFIG MCP39F_PORT MONITORING_PTP_STACK
    MONITORING_GPIO_EXTRA)
# install-docker.sh's defaults for its image, container and Compose project.
DEFAULT_IMAGE_NAME="monitoring-service"
DEFAULT_CONTAINER_NAME="monitoring-service"
DEFAULT_PROJECT_NAME="monitoring"

# Options.
ARCHIVE=""
DRY_RUN=0

# Probe results.
BOARD_MODEL=""
BOARD=""
ARCH=""
PPS_OK=0
PPS_REASON=""
PHC_INFO=""
HOST_UNITS_IN_USE=()
HOST_UNITS_ACTIVE=0
FOREIGN_PTP=()
DOCKER_STATE=""
DOCKER_CONTAINER=""
DOCKER_PTP_RUNNING=0
EXISTING_BARE="none"
INSTALLED_VERSION=""
EXISTING_DOCKER=0
# Whether the Docker deployment's .env was read, its path, the stack it
# records (raw) and, when install-docker.sh refuses it, why
# (probe_recorded_docker).
RECORDED_DOCKER=0
RECORDED_ENV=""
RECORDED_STACK=""
RECORDED_REFUSAL=""
# A recorded stack or port Compose reads otherwise than written, until replaced.
PTP_REFUSED=""
MV2_PORT_REFUSED=""
MCP39F_PORT_REFUSED=""
SHIPPED_VERSION=""
USB_PPK2=0
USB_PICO=0
USB_CP2102=0
USB_MCP2221=0
PICO_LIB=0
PORTS_BUSY=()
NET_UNREACHABLE=()
NET_CHECKED=0

# Answers.
TARGET=""
DRIVERS=""
PTP_STACK=""
STOP_HOST_PTP=0
TCP_SERVICE=0
CONTROL_ADDR="${DEFAULT_CONTROL_ADDR}"
DATA_ADDR="${DEFAULT_DATA_ADDR}"
DATA_IP_INDEPENDENT=0
CUSTOM_DOCKER=0
IMAGE_NAME="${DEFAULT_IMAGE_NAME}"
CONTAINER_NAME="${DEFAULT_CONTAINER_NAME}"
PROJECT_NAME="${DEFAULT_PROJECT_NAME}"
ADD_USER=""
ADD_GROUPS=()
# The Adecwatts MV2's TOML and serial port (ADR 0021).
MV2_CONFIG=""
MV2_PORT=""
# The MCP39F511N's TOML and serial port (ADR 0023).
MCP39F_CONFIG=""
MCP39F_PORT=""
TEMPLATE_SAVED=0

# The installer's command, set by build_command.
CMD_ENV=()
CMD=()
# The command run before it, if any: install.sh installing the host's PPS/PTP
# units for a Docker install with the host stack (ADR 0019, amendment 2).
PRE_ENV=()
PRE_CMD=()

# whiptail's box size, set by ui_init.
UI_H=20
UI_W=76

log()  { echo "[INFO] $*"; }
err()  { echo "[ERROR] $*" >&2; }

usage() {
    cat <<EOF
Usage: sudo ./setup.sh [--archive PATH|URL] [--dry-run]

  --archive PATH|URL  install from this archive (make-archive.sh); without it,
                      the installers clone the repository
  --dry-run           probe and ask, then print the command; change nothing
EOF
}

parse_args() {
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --archive)
                if [ "$#" -lt 2 ]; then
                    err "$1 needs a value."
                    exit 1
                fi
                ARCHIVE="$2"; shift 2 ;;
            --archive=*) ARCHIVE="${1#*=}"; shift ;;
            --dry-run) DRY_RUN=1; shift ;;
            -h|--help) usage; exit 0 ;;
            *)
                err "Unknown option: $1"
                usage >&2
                exit 1 ;;
        esac
    done
    # The installers change directory: a relative path would no longer resolve.
    case "${ARCHIVE}" in
        ""|/*|http://*|https://*) ;;
        *) ARCHIVE="${PWD}/${ARCHIVE}" ;;
    esac
}

is_root() {
    [ "${EUID:-$(id -u)}" -eq 0 ]
}

# ---------------------------------------------------------------- probes ----

# The board's class from its device-tree model: cm4, cm5, pi4 (4B, 400), pi5
# (5, 500), pi_other, or other (not a Raspberry Pi).
board_class() {
    case "$1" in
        *"Compute Module 4"*) echo cm4 ;;
        *"Compute Module 5"*) echo cm5 ;;
        "Raspberry Pi 4"*) echo pi4 ;;
        "Raspberry Pi 5"*) echo pi5 ;;
        "Raspberry Pi"*) echo pi_other ;;
        *) echo other ;;
    esac
}

probe_board() {
    BOARD_MODEL="$(tr -d '\0' 2>/dev/null <"${DEVICE_TREE_MODEL}" || true)"
    BOARD="$(board_class "${BOARD_MODEL}")"
    ARCH="$(uname -m)"
}

# Whether the PPS/PTP stack can serve this host: a CM4 or CM5 (the PPS output
# pin and the GPIO of the serialized Unix time), /dev/ptp0 with a periodic
# output, and eth0, which the units and the entrypoint use. PPS_REASON says why
# not.
probe_pps() {
    PPS_OK=0
    PPS_REASON=""
    PHC_INFO=""
    case "${BOARD}" in
        cm4|cm5) ;;
        pi4|pi5)
            PPS_REASON="this Raspberry Pi has no PPS output pin (sync_out)"
            return 0 ;;
        pi_other)
            PPS_REASON="this Raspberry Pi model has no PPS output pin (sync_out)"
            return 0 ;;
        *)
            PPS_REASON="not a Raspberry Pi; no GPIO for the serialized Unix time"
            return 0 ;;
    esac
    if [ ! -e "${DEV_ROOT}/ptp0" ]; then
        PPS_REASON="no PTP hardware clock (/dev/ptp0)"
        return 0
    fi
    local outputs name
    outputs="$(cat "${SYS_ROOT}/class/ptp/ptp0/n_periodic_outputs" 2>/dev/null || true)"
    if ! [ "${outputs:-0}" -ge 1 ] 2>/dev/null; then
        PPS_REASON="/dev/ptp0 has no periodic output (the PPS)"
        return 0
    fi
    if [ ! -e "${SYS_ROOT}/class/net/eth0" ]; then
        PPS_REASON="no eth0 interface (the PTP client runs on eth0)"
        return 0
    fi
    name="$(cat "${SYS_ROOT}/class/ptp/ptp0/clock_name" 2>/dev/null || true)"
    PHC_INFO="/dev/ptp0${name:+ (${name})}, ${outputs} periodic output(s), eth0"
    PPS_OK=1
}

# Call one of install.sh's functions, in a subshell that sources it (its main
# runs only when executed).
installer_call() {
    ( . "${SCRIPT_DIR}/install.sh"; "$@" )
}

# The host's PPS/PTP units in use (active or enabled), how many are active, and
# the ptp4l/phc2sys processes those units did not start (a container's stack),
# as install.sh sees them.
probe_ptp_state() {
    HOST_UNITS_IN_USE=()
    HOST_UNITS_ACTIVE=0
    FOREIGN_PTP=()
    command -v systemctl >/dev/null 2>&1 || return 0
    mapfile -t HOST_UNITS_IN_USE < <(installer_call host_ptp_units_in_use)
    mapfile -t FOREIGN_PTP < <(installer_call foreign_ptp_processes)
    local unit
    for unit in "${HOST_PTP_UNITS[@]}"; do
        if [ "$(systemctl is-active "${unit}" 2>/dev/null)" = "active" ]; then
            HOST_UNITS_ACTIVE=$((HOST_UNITS_ACTIVE + 1))
        fi
    done
}

# Compose's blanks (the isSpace of its dotenv parser), one character as an
# extended regular expression over UTF-8 bytes: inside and around a name,
# after its separator.
ENV_BLANK=$'( |\t|\v|\f|\r|\xc2\x85|\xc2\xa0)'
# The rest of Unicode's white space (Go's unicode.IsSpace), likewise: with the
# blanks, it opens a statement and ends an unquoted value.
ENV_SPACE=$'(\xe1\x9a\x80|\xe2\x80[\x80-\x8a\xa8\xa9\xaf]|\xe2\x81\x9f|\xe3\x80\x80)'
# The blanks but the CR, which a raw unquoted value keeps at its end.
ENV_TRAIL=$'( |\t|\v|\f|\xc2\x85|\xc2\xa0)'
# The rest of a quoted value up to its closing quote, a backslash keeping
# the character after it.
ENV_DQ_END=$'^([^\\\\"]|\\\\.)*"'
ENV_SQ_END=$'^([^\\\\\']|\\\\.)*\''
# The values install-docker.sh reads from the .env of the deployment in place.
ENV_READ_KEYS=(MONITORING_PTP_STACK MONITORING_CONTAINER COMPOSE_PROJECT_NAME)

# Strip from ENV_STR the run of the expression $2 (one character) that starts
# it ($1 = start) or ends it ($1 = end).
env_strip() {
    local re
    if [ "$1" = "start" ]; then
        re="^($2)+"
        if [[ "${ENV_STR}" =~ ${re} ]]; then
            ENV_STR="${ENV_STR:${#BASH_REMATCH[0]}}"
        fi
    else
        re="($2)+\$"
        if [[ "${ENV_STR}" =~ ${re} ]]; then
            ENV_STR="${ENV_STR:0:$(( ${#ENV_STR} - ${#BASH_REMATCH[0]} ))}"
        fi
    fi
}

# Whether Compose v5.8.1 accepts a name part ($1: a statement's text up to its
# separator, export and the blanks after it dropped): letters, digits, '_',
# '.', '-', '[', ']' and blanks, neither empty nor holding a space once the
# blanks ending it are dropped. A non-ASCII character other than white space
# and the BOM is taken as a letter. Byte-wise (env_scan's locale).
env_name_ok() {
    local part="$1" re="${ENV_SPACE}|"$'\xef\xbb\xbf'
    if [[ "${part}" =~ ${re} ]]; then
        return 1
    fi
    ENV_STR="${part}"
    env_strip end "${ENV_BLANK}"
    if [ -z "${ENV_STR}" ] || [[ "${ENV_STR}" =~ " " ]]; then
        return 1
    fi
    part="${part//[$' \t\v\f\r']/}"
    part="${part//$'\xc2\x85'/}"
    part="${part//$'\xc2\xa0'/}"
    part="${part//[$'\x80'-$'\xff']/}"
    re='[^]A-Za-z0-9_.[-]'
    ! [[ "${part}" =~ ${re} ]]
}

# An environment file's text ($1, env_file_text's) as Compose v5.8.1 reads it,
# into ENV_KEYS, ENV_VALUES and ENV_LINES (each assignment in order, the last
# one of a name winning: its name, raw value and line) and ENV_REFUSAL
# ("<line>: <reason>" for the first statement Compose refuses, else for the
# first '$' Compose would replace in a value install-docker.sh reads; else
# empty). Byte-wise, in every locale.
# A statement opens after white space (blank lines included), at a line's
# start or after a closing quote; # there opens a comment to the end of the
# line. "export" and blanks may precede the name, which ends at the first
# '=' or ':' (none: a bare name, which assigns nothing from the file). A value
# opening with a quote, after the separator's blanks, runs to its closing
# quote, across lines, a backslash keeping the character after it; any other
# is the rest of its line without the white space ending it (a CR kept). The
# values stay raw: a quoted one keeps its quotes, an unquoted one a CR or a
# comment after it.
env_scan() {
    local LC_ALL=C
    local text="$1" line name key rest raw re value
    local -a lines
    local i=0 n k at first=""
    [ "${text:0:3}" != $'\xef\xbb\xbf' ] || text="${text:3}"
    ENV_KEYS=()
    ENV_VALUES=()
    ENV_LINES=()
    ENV_REFUSAL=""
    mapfile -t lines < <(printf '%s\n' "${text}")
    n="${#lines[@]}"
    while [ "${i}" -lt "${n}" ] && [ -z "${ENV_REFUSAL}" ]; do
        line="${lines[i]}"
        i=$((i + 1))
        while true; do
            ENV_STR="${line}"
            env_strip start "${ENV_BLANK}|${ENV_SPACE}"
            line="${ENV_STR}"
            case "${line}" in
                ""|"#"*) break ;;
                export|export[$' \t\f\r']*)
                    ENV_STR="${line:6}"
                    env_strip start "${ENV_BLANK}"
                    line="${ENV_STR}" ;;
            esac
            [[ "${line}" =~ ^[^=:]* ]]
            name="${BASH_REMATCH[0]}"
            if ! env_name_ok "${name}"; then
                ENV_REFUSAL="${i}: an invalid name, which Compose refuses"
                break
            fi
            # A bare name takes its value from the environment, not the file.
            [ "${name}" != "${line}" ] || break
            ENV_STR="${name}"
            env_strip end "${ENV_BLANK}"
            key="${ENV_STR}"
            ENV_STR="${line:$(( ${#name} + 1 ))}"
            env_strip start "${ENV_BLANK}"
            rest="${ENV_STR}"
            at="${i}"
            case "${rest}" in
                \"*|\'*)
                    raw="${rest:0:1}"
                    re="${ENV_SQ_END}"
                    [ "${raw}" = "'" ] || re="${ENV_DQ_END}"
                    rest="${rest:1}"
                    while ! [[ "${rest}" =~ ${re} ]]; do
                        if [ "${i}" -ge "${n}" ]; then
                            ENV_REFUSAL="${at}: an unterminated quoted value, which Compose refuses"
                            break 3
                        fi
                        raw+="${rest}"$'\n'
                        rest="${lines[i]}"
                        i=$((i + 1))
                    done
                    raw+="${BASH_REMATCH[0]}"
                    line="${rest:${#BASH_REMATCH[0]}}" ;;
                *)
                    ENV_STR="${rest}"
                    env_strip end "${ENV_TRAIL}|${ENV_SPACE}"
                    raw="${ENV_STR}"
                    line="" ;;
            esac
            ENV_KEYS+=("${key}")
            ENV_VALUES+=("${raw}")
            ENV_LINES+=("${at}")
        done
    done
    [ -z "${ENV_REFUSAL}" ] || return 0
    # Compose replaces a '$' outside single quotes ('${X:-y}'): install-docker.sh
    # could not tell the value it applies.
    for key in "${ENV_READ_KEYS[@]}"; do
        value=""
        for k in "${!ENV_KEYS[@]}"; do
            if [ "${ENV_KEYS[k]}" = "${key}" ]; then
                value="${ENV_VALUES[k]}"
                at="${ENV_LINES[k]}"
            fi
        done
        if [[ "${value}" != \'* && "${value}" == *'$'* ]] \
                && { [ -z "${first}" ] || [ "${at}" -lt "${first}" ]; }; then
            first="${at}"
            ENV_REFUSAL="${at}: ${key} holds a '\$', which Compose replaces"
        fi
    done
}

# The raw value of NAME ($1) in the last env_scan, into ENV_VALUE: its last
# assignment, even empty; empty when there is none.
env_value() {
    local i
    ENV_VALUE=""
    for i in "${!ENV_KEYS[@]}"; do
        [ "${ENV_KEYS[i]}" != "$1" ] || ENV_VALUE="${ENV_VALUES[i]}"
    done
}

# The value of NAME ($1) in an environment file's text ($2), raw (env_scan,
# env_value).
env_file_value() {
    env_scan "$2"
    env_value "$1"
    printf '%s\n' "${ENV_VALUE}"
}

# "<line>: <reason>" for the statement of an environment file's text ($1)
# that makes install-docker.sh refuse the file (env_scan), else nothing.
env_file_refusal() {
    env_scan "$1"
    [ -z "${ENV_REFUSAL}" ] || printf '%s\n' "${ENV_REFUSAL}"
}

# An environment file's text ($1, its path) for env_scan, a NUL byte (no
# shell string holds one) read as \001: Compose refuses both in a name and
# keeps them in a value. Fails when the file cannot be read.
env_file_text() {
    LC_ALL=C tr '\000' '\001' <"$1"
}

# A recorded value as a screen shows it, on one line: its first 200
# characters, "..." after a longer one; a newline as <LF> and a backslash as
# <backslash> (whiptail breaks the line at both a newline and a "\n").
shown() {
    local value="$1" nl=$'\n'
    [ "${#value}" -le 200 ] || value="${value:0:200}..."
    value="${value//\\/<backslash>}"
    printf '%s' "${value//${nl}/<LF>}"
}

# The names, endpoints and records ports the Docker deployment in DOCKER_DIR
# records in its .env: a re-run shows and keeps them (ADR 0019, amendment 3).
# A missing or empty one is install-docker.sh's default, as Compose then runs
# it. Read once, before the probes that look for its container.
probe_recorded_docker() {
    local env="${DOCKER_DIR}/.env" text
    RECORDED_DOCKER=0
    RECORDED_ENV=""
    RECORDED_STACK=""
    RECORDED_REFUSAL=""
    PTP_REFUSED=""
    MV2_PORT_REFUSED=""
    MCP39F_PORT_REFUSED=""
    [ -f "${env}" ] && [ -r "${env}" ] || return 0
    text="$(env_file_text "${env}" 2>/dev/null)" || return 0
    RECORDED_ENV="${env}"
    # Read once, as Compose reads it. A file install-docker.sh refuses records
    # nothing: its line is shown, and Keep waits for a Change (ADR 0019,
    # amendment 5).
    env_scan "${text}"
    RECORDED_REFUSAL="${ENV_REFUSAL}"
    [ -z "${RECORDED_REFUSAL}" ] || return 0
    RECORDED_DOCKER=1
    env_value COMPOSE_PROJECT_NAME
    PROJECT_NAME="${ENV_VALUE:-${DEFAULT_PROJECT_NAME}}"
    env_value MONITORING_IMAGE_NAME
    IMAGE_NAME="${ENV_VALUE:-${DEFAULT_IMAGE_NAME}}"
    env_value MONITORING_CONTAINER
    CONTAINER_NAME="${ENV_VALUE:-${DEFAULT_CONTAINER_NAME}}"
    env_value MONITORING_CONTROL_ADDR
    CONTROL_ADDR="${ENV_VALUE:-${DEFAULT_CONTROL_ADDR}}"
    env_value MONITORING_DATA_ADDR
    DATA_ADDR="${ENV_VALUE:-${DEFAULT_DATA_ADDR}}"
    # The data IP follows the control IP only where they are the same.
    if [ "${DATA_ADDR%:*}" != "${CONTROL_ADDR%:*}" ]; then
        DATA_IP_INDEPENDENT=1
    fi
    env_value ADECWATTS_PORT
    MV2_PORT="${ENV_VALUE}"
    env_value MCP39F_PORT
    MCP39F_PORT="${ENV_VALUE}"
    env_value MONITORING_PTP_STACK
    RECORDED_STACK="${ENV_VALUE}"
    ! recorded_refused "${MV2_PORT}" || MV2_PORT_REFUSED="${MV2_PORT}"
    ! recorded_refused "${MCP39F_PORT}" || MCP39F_PORT_REFUSED="${MCP39F_PORT}"
    ! recorded_refused "${RECORDED_STACK}" || PTP_REFUSED="${RECORDED_STACK}"
}

# Whether a recorded value ($1, raw) is one Compose reads otherwise than it is
# written: quoted, holding a CR or a newline, a comment (" #") or a '$'. The
# menu that owns it asks for a replacement (ADR 0019, amendment 5).
recorded_refused() {
    [[ "$1" == \"* || "$1" == \'* || "$1" == *$'\r'* || "$1" == *$'\n'* \
        || "$1" == *" #"* || "$1" == *'$'* ]]
}

# DOCKER_STATE: absent, unknown (no access to the daemon) or up; the
# deployment's container, if one exists; and whether its PTP container
# (ADR 0022) runs.
probe_docker() {
    DOCKER_STATE="absent"
    DOCKER_CONTAINER=""
    DOCKER_PTP_RUNNING=0
    command -v docker >/dev/null 2>&1 || return 0
    if ! docker info >/dev/null 2>&1; then
        DOCKER_STATE="unknown"
        return 0
    fi
    DOCKER_STATE="up"
    # docker's name filter is a regular expression: a recorded name the wizard
    # refuses never reaches it, and a '.' of a valid one is matched literally.
    valid_container "${CONTAINER_NAME}" || return 0
    local name="${CONTAINER_NAME//./\\.}"
    DOCKER_CONTAINER="$(docker ps -a --filter "name=^${name}\$" \
        --format '{{.Names}} ({{.Status}})' 2>/dev/null || true)"
    if [ -n "$(docker ps --filter "name=^${name}${PTP_CONTAINER_SUFFIX}\$" --filter status=running \
            --format '{{.Names}}' 2>/dev/null || true)" ]; then
        DOCKER_PTP_RUNNING=1
    fi
}

# The first line of an ARCHIVE_VERSION file, "monitoring <sha>", as a short sha.
archive_version() {
    local name sha
    read -r name sha 2>/dev/null <"$1" || return 0
    [ "${name}" = "monitoring" ] || return 0
    echo "${sha:0:7}"
}

probe_versions() {
    EXISTING_BARE="none"
    INSTALLED_VERSION=""
    if [ -e "${INSTALL_DIR}/.git" ]; then # a file in a linked worktree
        EXISTING_BARE="git"
        INSTALLED_VERSION="$(git -C "${INSTALL_DIR}" rev-parse --short HEAD 2>/dev/null || true)"
    elif [ -f "${INSTALL_DIR}/monitor.py" ]; then
        EXISTING_BARE="tree"
        INSTALLED_VERSION="$(archive_version "${INSTALL_DIR}/ARCHIVE_VERSION")"
    fi
    EXISTING_DOCKER=0
    if [ -f "${DOCKER_DIR}/.env" ]; then
        EXISTING_DOCKER=1
    fi
    if [ -f "${SCRIPT_DIR}/ARCHIVE_VERSION" ]; then
        SHIPPED_VERSION="$(archive_version "${SCRIPT_DIR}/ARCHIVE_VERSION")"
    else
        SHIPPED_VERSION="$(git -C "${SCRIPT_DIR}" rev-parse --short HEAD 2>/dev/null || true)"
    fi
}

probe_usb() {
    USB_PPK2=0
    USB_PICO=0
    USB_CP2102=0
    USB_MCP2221=0
    local dev vendor product
    for dev in "${SYS_ROOT}"/bus/usb/devices/*; do
        [ -r "${dev}/idVendor" ] || continue
        vendor="$(cat "${dev}/idVendor" 2>/dev/null || true)"
        product="$(cat "${dev}/idProduct" 2>/dev/null || true)"
        if [ "${vendor}:${product}" = "${PPK2_USB_ID}" ]; then
            USB_PPK2=1
        fi
        if [ "${vendor}" = "${PICO_USB_VENDOR}" ]; then
            USB_PICO=1
        fi
        if [ "${vendor}:${product}" = "${CP2102_USB_ID}" ]; then
            USB_CP2102=1
        fi
        if [ "${vendor}:${product}" = "${MCP2221_USB_ID}" ]; then
            USB_MCP2221=1
        fi
    done
}

# The tty a /dev/serial/by-id link ($1, its name) resolves to.
by_id_tty() {
    basename "$(readlink -f "${DEV_ROOT}/serial/by-id/$1")"
}

# The /dev/serial/by-id links, one name per line, whose tty's USB device is $1
# (vendor:product), read at $2 above the tty's device: ../.. for a USB-serial
# bridge (its tty's device is the bridge's port, under the interface), .. for a
# CDC ACM tty (its device is the interface). A dangling link is left out.
usb_serial_ports() {
    local link tty vendor product
    for link in "${DEV_ROOT}"/serial/by-id/*; do
        [ -e "${link}" ] || continue
        tty="$(by_id_tty "$(basename "${link}")")"
        vendor="$(cat "${SYS_ROOT}/class/tty/${tty}/device/$2/idVendor" 2>/dev/null || true)"
        product="$(cat "${SYS_ROOT}/class/tty/${tty}/device/$2/idProduct" 2>/dev/null || true)"
        if [ "${vendor}:${product}" = "$1" ]; then
            basename "${link}"
        fi
    done
}

# The CP2102 ports (the MV2's bridge, a USB-serial chip).
cp2102_ports() {
    usb_serial_ports "${CP2102_USB_ID}" ../..
}

# The MCP2221 ports (the MCP39F511N board's bridge, a CDC ACM device).
mcp2221_ports() {
    usb_serial_ports "${MCP2221_USB_ID}" ..
}

probe_pico_lib() {
    PICO_LIB=0
    local ldconfig
    ldconfig="$(command -v ldconfig || echo /sbin/ldconfig)"
    # grep reads the whole list: with -q, its early exit could kill ldconfig
    # with SIGPIPE, which pipefail reports as a failure.
    if "${ldconfig}" -p 2>/dev/null | grep 'libps2000a' >/dev/null; then
        PICO_LIB=1
    fi
}

# Whether something listens on TCP port $1 (unknown without ss: no).
port_in_use() {
    command -v ss >/dev/null 2>&1 || return 1
    [ -n "$(ss -ltnH "sport = :$1" 2>/dev/null)" ]
}

probe_ports() {
    PORTS_BUSY=()
    local port
    for port in 9000 9001; do
        if port_in_use "${port}"; then
            PORTS_BUSY+=("${port}")
        fi
    done
}

# The hosts of NET_URLS that do not answer, asked in parallel.
probe_network() {
    NET_UNREACHABLE=()
    NET_CHECKED=0
    command -v curl >/dev/null 2>&1 || return 0
    NET_CHECKED=1
    local url
    local -A pids=()
    for url in "${NET_URLS[@]}"; do
        curl -sS -o /dev/null -I --connect-timeout 5 --max-time 10 "${url}" >/dev/null 2>&1 &
        pids["${url}"]=$!
    done
    for url in "${NET_URLS[@]}"; do
        if ! wait "${pids[${url}]}"; then
            NET_UNREACHABLE+=("${url}")
        fi
    done
}

probe_all() {
    probe_board
    probe_pps
    probe_ptp_state
    probe_recorded_docker
    probe_docker
    probe_versions
    probe_usb
    probe_pico_lib
    probe_ports
    probe_network
}

# --------------------------------------------------------------- choices ----

# Why install.sh cannot install over the tree in INSTALL_DIR, if it cannot: an
# archive never replaces a git checkout, and a clone needs an empty directory.
bare_metal_refusal() {
    case "${EXISTING_BARE}:${ARCHIVE:+archive}" in
        git:archive) echo "install.sh does not overwrite the git checkout ${INSTALL_DIR} with an archive" ;;
        tree:) echo "${INSTALL_DIR} was installed from an archive: update it with --archive or a .run file" ;;
    esac
}

bare_metal_possible() {
    [ -z "$(bare_metal_refusal)" ]
}

# Whether the host's three PPS/PTP units are active.
host_units_active() {
    [ "${HOST_UNITS_ACTIVE}" -eq "${#HOST_PTP_UNITS[@]}" ]
}

# Whether install.sh runs first, installing the host's units for a Docker
# install with the host stack (ADR 0019, amendment 2).
host_units_install() {
    [ "${TARGET}" = "docker" ] && [ "${PTP_STACK}" = "host" ] && ! host_units_active
}

# The install targets this host allows, one "tag" per line.
target_choices() {
    if bare_metal_possible; then
        echo bare-metal
    fi
    case "${ARCH}" in
        aarch64|x86_64) echo docker ;;
    esac
}

# The PPS/PTP stacks offered for TARGET, one per line, in the order container,
# ptp-container, host, none: none always; the others only with PPS_OK, under
# ADR 0016's rules (never two stacks).
ptp_choices() {
    if [ "${PPS_OK}" = "1" ]; then
        if [ "${TARGET}" = "bare-metal" ]; then
            # install.sh refuses the host stack beside another one; a
            # container's (the PTP container's, ADR 0022) is kept only when it
            # runs.
            if [ "${#FOREIGN_PTP[@]}" -eq 0 ]; then
                echo host
            elif [ "${DOCKER_PTP_RUNNING}" = "1" ]; then
                echo ptp-container
            else
                echo container
            fi
        else
            # install-docker.sh runs records drivers alone unprivileged,
            # without the stack (ADR 0021, ADR 0023); the PTP container runs it
            # beside any driver.
            records_only || echo container
            echo ptp-container
            # install-docker.sh needs the host's three units active:
            # install.sh installs them first where it can, beside no other
            # stack (ADR 0019, amendment 2).
            if host_units_active || { [ "${#FOREIGN_PTP[@]}" -eq 0 ] && bare_metal_possible; }; then
                echo host
            fi
        fi
    fi
    echo none
}

# Whether DRIVERS selects the Adecwatts MV2.
mv2_selected() {
    [[ ",${DRIVERS}," == *,adecwatts,* ]]
}

# Whether DRIVERS selects the Adecwatts MV2 and nothing else.
mv2_alone() {
    local driver
    local -a drivers
    IFS=',' read -r -a drivers <<< "${DRIVERS}"
    [ "${#drivers[@]}" -gt 0 ] || return 1
    for driver in "${drivers[@]}"; do
        [ "${driver}" = "adecwatts" ] || return 1
    done
}

# Whether DRIVERS selects the MCP39F511N.
mcp39f_selected() {
    [[ ",${DRIVERS}," == *,mcp39f,* ]]
}

# Whether DRIVERS selects records drivers only: the Adecwatts MV2, the
# MCP39F511N, or both (install-docker.sh's records_only).
records_only() {
    local driver
    local -a drivers
    IFS=',' read -r -a drivers <<< "${DRIVERS}"
    [ "${#drivers[@]}" -gt 0 ] || return 1
    for driver in "${drivers[@]}"; do
        case "${driver}" in
            adecwatts|mcp39f) ;;
            *) return 1 ;;
        esac
    done
}

# The PPS/PTP stack the Docker deployment in place records in its .env, if
# any: the launch directory's, as its other settings (ADR 0019, amendment 3).
# A refused one preselects nothing: its menu asks for a replacement
# (amendment 5).
recorded_ptp_stack() {
    [ "${RECORDED_DOCKER}" = "1" ] || return 0
    ! recorded_refused "${RECORDED_STACK}" || return 0
    printf '%s\n' "${RECORDED_STACK}"
}

# The stack preselected: the one the Docker deployment in place records, else
# the one in place, else the target's own. Never the PTP container for a new
# install (ADR 0022), nor the host's units it would install (ADR 0019,
# amendment 2): none then with records drivers only on Docker.
ptp_default() {
    local -a choices
    mapfile -t choices < <(ptp_choices)
    local preferred="" recorded="" choice
    if [ "${TARGET}" = "docker" ]; then
        recorded="$(recorded_ptp_stack)"
        for choice in "${choices[@]}"; do
            [ -z "${recorded}" ] || [ "${choice}" != "${recorded}" ] || preferred="${recorded}"
        done
    fi
    if [ -n "${preferred}" ]; then
        :
    elif [ "${#HOST_UNITS_IN_USE[@]}" -gt 0 ]; then
        preferred="host"
    elif [ "${#FOREIGN_PTP[@]}" -gt 0 ] && [ "${DOCKER_PTP_RUNNING}" = "1" ]; then
        preferred="ptp-container"
    elif [ "${#FOREIGN_PTP[@]}" -gt 0 ]; then
        preferred="container"
    elif [ "${TARGET}" = "bare-metal" ]; then
        preferred="host"
    else
        preferred="container"
    fi
    for choice in "${choices[@]}"; do
        if [ "${choice}" = "${preferred}" ]; then
            echo "${preferred}"
            return 0
        fi
    done
    for choice in "${choices[@]}"; do
        if [ "${choice}" != "ptp-container" ] && [ "${choice}" != "host" ]; then
            echo "${choice}"
            return 0
        fi
    done
}

# The groups among dialout and gpio that exist and USER ($1) is not in.
missing_groups() {
    local group
    for group in dialout gpio; do
        getent group "${group}" >/dev/null 2>&1 || continue
        if [[ " $(id -nG "$1" 2>/dev/null) " != *" ${group} "* ]]; then
            echo "${group}"
        fi
    done
}

# The ASCII sets of the checks below, spelled out: a range such as a-z follows
# the locale's collation, which can put accented letters inside it.
LOWER_DIGITS="abcdefghijklmnopqrstuvwxyz0123456789"
ALNUM="ABCDEFGHIJKLMNOPQRSTUVWXYZ${LOWER_DIGITS}"

# HOST:PORT: HOST of letters, digits, '.', '-', ':', '[', ']', not starting
# with '-'; the port within 1..65535.
valid_addr() {
    local host="${1%:*}" port="${1##*:}"
    local host_re="^[][${ALNUM}.:][][${ALNUM}.:-]*\$" port_re='^[0123456789]+$'
    [ -n "${host}" ] && [ "${host}" != "$1" ] || return 1
    [[ "${host}" =~ ${host_re} ]] || return 1
    [[ "${port}" =~ ${port_re} ]] || return 1
    [ "${port}" -ge 1 ] 2>/dev/null && [ "${port}" -le 65535 ] 2>/dev/null
}

# Whether a Docker setting (name, directory, endpoint) differs from
# install-docker.sh's default: the command then passes them all, so that the
# summary shows what the command deploys.
docker_settings_changed() {
    [ "${IMAGE_NAME}" != "${DEFAULT_IMAGE_NAME}" ] \
        || [ "${CONTAINER_NAME}" != "${DEFAULT_CONTAINER_NAME}" ] \
        || [ "${PROJECT_NAME}" != "${DEFAULT_PROJECT_NAME}" ] \
        || [ "${DOCKER_DIR}" != "${DEFAULT_DOCKER_DIR}" ] \
        || [ "${CONTROL_ADDR}" != "${DEFAULT_CONTROL_ADDR}" ] \
        || [ "${DATA_ADDR}" != "${DEFAULT_DATA_ADDR}" ]
}

# A Compose project name, as Compose accepts it.
valid_project() {
    local re="^[${LOWER_DIGITS}][${LOWER_DIGITS}_-]*\$"
    [[ "$1" =~ ${re} ]]
}

# A Docker image name: a lowercase reference, its path parts separated by '/',
# and an optional tag.
valid_image() {
    local part="[${LOWER_DIGITS}]+((\\.|_|__|-+)[${LOWER_DIGITS}]+)*"
    local re="^${part}(/${part})*(:[${ALNUM}_][${ALNUM}_.-]{0,127})?\$"
    [[ "$1" =~ ${re} ]]
}

# A container name, as Docker accepts it (two characters at least), in
# lowercase.
valid_container() {
    local re="^[${LOWER_DIGITS}][${LOWER_DIGITS}_.-]+\$"
    [[ "$1" =~ ${re} ]]
}

# An absolute directory path, without spaces, shell characters, or '.' and
# '..' components, other than the root directory ('/', '//'...).
valid_dir() {
    local re="^/[${ALNUM}._/-]+\$"
    [[ "$1" =~ ${re} ]] || return 1
    [[ "$1" == *[!/]* ]] || return 1
    [[ "/$1/" != */./* && "/$1/" != */../* ]]
}

# Fill CMD_ENV and CMD, and PRE_ENV and PRE_CMD, from the answers.
build_command() {
    CMD_ENV=("DRIVERS=${DRIVERS}")
    CMD=()
    PRE_ENV=()
    PRE_CMD=()
    if [ "${STOP_HOST_PTP}" = "1" ]; then
        CMD_ENV+=("STOP_HOST_PTP=1")
    fi
    if [ "${TARGET}" = "bare-metal" ]; then
        CMD=(bash "${SCRIPT_DIR}/install.sh")
        [ -z "${ARCHIVE}" ] || CMD+=(--archive "${ARCHIVE}")
        if [ "${PTP_STACK}" = "none" ]; then
            CMD_ENV+=("INSTALL_SERVICES=0")
        else
            CMD+=(--ptp "${PTP_STACK}")
        fi
        if [ "${TCP_SERVICE}" = "1" ]; then
            CMD+=(--tcp-service)
            CMD_ENV+=("MONITORING_CONTROL_ADDR=${CONTROL_ADDR}" "MONITORING_DATA_ADDR=${DATA_ADDR}")
            # The unit's TOML, which install.sh writes beside the endpoints.
            if mv2_selected; then
                CMD_ENV+=("MONITORING_ADECWATTS_CONFIG=${MV2_CONFIG}")
            fi
            if mcp39f_selected; then
                CMD_ENV+=("MONITORING_MCP39F_CONFIG=${MCP39F_CONFIG}")
            fi
        fi
    else
        CMD=(bash "${SCRIPT_DIR}/install-docker.sh")
        [ -z "${ARCHIVE}" ] || CMD+=(--archive "${ARCHIVE}")
        CMD+=(--ptp "${PTP_STACK}")
        # The host's units first: install-docker.sh --ptp host needs them
        # active. The bare-metal install without its TCP unit, since the
        # container serves the endpoints.
        if host_units_install; then
            PRE_ENV=("DRIVERS=${DRIVERS}")
            PRE_CMD=(bash "${SCRIPT_DIR}/install.sh")
            [ -z "${ARCHIVE}" ] || PRE_CMD+=(--archive "${ARCHIVE}")
            PRE_CMD+=(--ptp host)
        fi
        # install-docker.sh needs each records driver's TOML and port (ADR 0021,
        # ADR 0023).
        if mv2_selected; then
            CMD_ENV+=("ADECWATTS_CONFIG=${MV2_CONFIG}" "ADECWATTS_PORT=${MV2_PORT}")
        fi
        if mcp39f_selected; then
            CMD_ENV+=("MCP39F_CONFIG=${MCP39F_CONFIG}" "MCP39F_PORT=${MCP39F_PORT}")
        fi
        if [ "${CUSTOM_DOCKER}" = "1" ]; then
            CMD_ENV+=("MONITORING_IMAGE_NAME=${IMAGE_NAME}" "MONITORING_CONTAINER=${CONTAINER_NAME}"
                      "MONITORING_PROJECT=${PROJECT_NAME}" "MONITORING_DOCKER_DIR=${DOCKER_DIR}"
                      "MONITORING_CONTROL_ADDR=${CONTROL_ADDR}" "MONITORING_DATA_ADDR=${DATA_ADDR}")
        fi
    fi
}

# Its arguments as one shell line.
render_line() {
    local word line=""
    for word in "$@"; do
        line+="$(printf '%q' "${word}") "
    done
    echo "${line% }"
}

# The names of INSTALLER_SETTINGS that a child of this shell would inherit (set
# and exported) and that the command's assignments ($@, NAME=value words) do
# not set, one per line.
inherited_settings() {
    local name word assigned
    for name in "${INSTALLER_SETTINGS[@]}"; do
        [ -n "${!name+set}" ] || continue
        [[ "$(declare -p "${name}" 2>/dev/null)" =~ ^declare\ -[A-Za-z]*x ]] || continue
        assigned=0
        for word in "$@"; do
            [ "${word%%=*}" != "${name}" ] || assigned=1
        done
        [ "${assigned}" = "1" ] || echo "${name}"
    done
}

# Fill the array named $1 with a command as it runs and as it is shown: env,
# which unsets the inherited installer settings and sets the command's
# assignments (the array named $2), then the command itself (named $3).
run_words() {
    local -n words="$1" assignments="$2" command="$3"
    local name
    words=(env)
    while IFS= read -r name; do
        words+=(-u "${name}")
    done < <(inherited_settings "${assignments[@]}")
    words+=(DEBIAN_FRONTEND=noninteractive "${assignments[@]}" "${command[@]}")
}

# The command as one shell line, after the one run before it, if any.
render_command() {
    local -a pre_words=() main_words=()
    if [ "${#PRE_CMD[@]}" -gt 0 ]; then
        run_words pre_words PRE_ENV PRE_CMD
        render_line "${pre_words[@]}"
    fi
    run_words main_words CMD_ENV CMD
    render_line "${main_words[@]}"
}

# ------------------------------------------------------------------- UI -----

ui_init() {
    local rows=24 cols=80
    read -r rows cols < <(stty size 2>/dev/null || echo "24 80") || true
    UI_H=$(( rows > 28 ? 24 : rows - 4 ))
    UI_W=$(( cols > 84 ? 78 : cols - 4 ))
    [ "${UI_H}" -ge 12 ] || UI_H=12
    [ "${UI_W}" -ge 60 ] || UI_W=60
}

# whiptail, its answer on stdout; exit status 0 OK/Yes, 1 Cancel/No, 255 Esc.
ui() {
    "${WHIPTAIL}" --title "${TITLE}" "$@" 3>&1 1>&2 2>&3
}

# A message box; "--" keeps a text starting with '-' (a refused value) from
# being taken for an option.
ui_msg() {
    ui --scrolltext --msgbox -- "$1" "${UI_H}" "${UI_W}"
}

# A question with Yes/No buttons, or $2/$3 as their labels; $4 = no to default
# to No.
ui_yesno() {
    local -a args=(--yes-button "${2:-Yes}" --no-button "${3:-No}")
    [ "${4:-}" != "no" ] || args+=(--defaultno)
    ui --scrolltext "${args[@]}" --yesno "$1" "${UI_H}" "${UI_W}"
}

# A menu: text, default tag, then tag/description pairs.
ui_menu() {
    local text="$1" default="$2"; shift 2
    ui --default-item "${default}" --menu "${text}" "${UI_H}" "${UI_W}" $(( $# / 2 )) "$@"
}

# A checklist: text, then tag/description/ON|OFF triples; one tag per line.
ui_checklist() {
    local text="$1"; shift
    ui --separate-output --checklist "${text}" "${UI_H}" "${UI_W}" $(( $# / 3 )) "$@"
}

# An input box; "--" keeps an initial value starting with '-' from being taken
# for an option.
ui_input() {
    ui --inputbox "$1" 10 "${UI_W}" -- "$2"
}

# ---------------------------------------------------------------- screens ---

board_notes() {
    case "${BOARD}" in
        cm5)
            echo "Direct USB loses PPK2 samples on CM5. Connect the PPK2 through an"
            echo "external USB 2.0 or USB 3 hub (powered or bus-powered)." ;;
        pi5)
            echo "PPK2 USB sample loss is reported on Pi 5."
            echo "The CM5 hub workaround has not been validated on Pi 5." ;;
    esac
}

hardware_report() {
    local line
    echo "Board:       ${BOARD_MODEL:-unknown (no device tree)} (${ARCH})"
    if [ "${PPS_OK}" = "1" ]; then
        echo "PPS/PTP:     available (${PHC_INFO})"
    else
        echo "PPS/PTP:     unavailable (${PPS_REASON})."
        echo "             Acquisitions use --no-pps-ptp (the system clock)."
    fi
    if ! command -v systemctl >/dev/null 2>&1; then
        echo "PTP now:     unknown (no systemd)"
    else
        echo "PTP now:     host units in use: ${HOST_UNITS_IN_USE[*]:-none}"
        if [ "${#FOREIGN_PTP[@]}" -gt 0 ]; then
            echo "             other ptp4l/phc2sys (a container's): ${FOREIGN_PTP[*]}"
        fi
    fi
    local ppk2="not found" pico="not found" lib="not installed"
    [ "${USB_PPK2}" = "0" ] || ppk2="found"
    [ "${USB_PICO}" = "0" ] || pico="found"
    [ "${PICO_LIB}" = "0" ] || lib="installed"
    echo "USB:         PPK2 ${ppk2}, PicoScope ${pico} (libps2000a ${lib})"
    case "${DOCKER_STATE}" in
        absent) echo "Docker:      not installed (a Docker install adds it, get.docker.com)" ;;
        unknown) echo "Docker:      installed, daemon not reachable$(is_root || echo ' (not root)')" ;;
        up) echo "Docker:      running${DOCKER_CONTAINER:+; container ${DOCKER_CONTAINER}}" ;;
    esac
    case "${EXISTING_BARE}" in
        none) echo "Installed:   bare metal none" ;;
        git) echo "Installed:   ${INSTALL_DIR} is a git checkout (${INSTALLED_VERSION:-?})" ;;
        tree) echo "Installed:   ${INSTALL_DIR} (${INSTALLED_VERSION:-version unknown})" ;;
    esac
    if [ "${EXISTING_DOCKER}" = "1" ]; then
        echo "             Docker deployment in ${DOCKER_DIR}"
    fi
    echo "Ports:       9000/9001 in use: ${PORTS_BUSY[*]:-none}"
    if [ "${NET_CHECKED}" = "0" ]; then
        echo "Network:     not checked (no curl; the install adds it)"
    elif [ "${#NET_UNREACHABLE[@]}" -eq 0 ]; then
        echo "Network:     the download hosts answer"
    else
        echo "Network:     no answer from: ${NET_UNREACHABLE[*]}"
        echo "             (the installers download uv, CPython, packages, Docker)"
    fi
    while IFS= read -r line; do
        [ -z "${line}" ] || echo "Note:        ${line}"
    done < <(board_notes)
}

step_welcome() {
    local text="This wizard installs monitoring for PPK2, PicoScope, Adecwatts MV2 and MCP39F511N."
    text+=$'\n'"PPS/PTP timestamps are available on supported hosts."$'\n\n'
    text+="To install:  ${SHIPPED_VERSION:-unknown version}${ARCHIVE:+ (archive)}"$'\n'
    text+="Installed:   ${INSTALLED_VERSION:-none}"$'\n\n'
    text+="It detects the hardware first, offers only what this host can use,"$'\n'
    text+="and shows the exact command before running it."
    if [ "${DRY_RUN}" = "1" ]; then
        text+=$'\n\n'"Dry run: nothing will be changed."
    fi
    ui_yesno "${text}" "Continue" "Abort"
}

step_hardware() {
    ui_yesno "Detected on this host:"$'\n\n'"$(hardware_report)" "Continue" "Back"
}

step_target() {
    local -a choices items=()
    mapfile -t choices < <(target_choices)
    if [ "${#choices[@]}" -eq 0 ]; then
        ui_msg "Nothing can be installed here: $(bare_metal_refusal), and Docker is offered on aarch64 and x86_64 only."
        exit 1
    fi
    local text="How should the software be installed?" choice
    for choice in "${choices[@]}"; do
        case "${choice}" in
            bare-metal) items+=(bare-metal "On this host: ${INSTALL_DIR}, the 'monitoring' command") ;;
            docker) items+=(docker "In a container: the TCP service (${DOCKER_DIR})") ;;
        esac
    done
    if ! bare_metal_possible; then
        text+=$'\n\n'"Not offered: bare metal ($(bare_metal_refusal))."
    fi
    case "${ARCH}" in
        aarch64|x86_64) ;;
        *) text+=$'\n\n'"Not offered: Docker (aarch64 and x86_64 only)." ;;
    esac
    # Cancel or Esc changes no answer: the earlier one is focused next time.
    local answer
    answer="$(ui_menu "${text}" "${TARGET:-${choices[0]}}" "${items[@]}")" || return 1
    TARGET="${answer}"
}

step_drivers() {
    local ppk2="ON" pico="OFF" mv2="OFF" mcp39f="OFF" found_ppk2="not found" found_pico="not found"
    local found_cp2102="not found" found_mcp2221="not found" answer
    [ "${USB_PPK2}" = "0" ] || found_ppk2="found"
    [ "${USB_PICO}" = "0" ] || { found_pico="found"; pico="ON"; }
    # Reported, never ticked: the CP2102 and the MCP2221 are generic chips
    # (ADR 0021, ADR 0023).
    [ "${USB_CP2102}" = "0" ] || found_cp2102="found"
    [ "${USB_MCP2221}" = "0" ] || found_mcp2221="found"
    if [ -n "${DRIVERS}" ]; then
        ppk2="OFF"; pico="OFF"; mv2="OFF"; mcp39f="OFF"
        [[ ",${DRIVERS}," != *,ppk2,* ]] || ppk2="ON"
        [[ ",${DRIVERS}," != *,picoscope,* ]] || pico="ON"
        [[ ",${DRIVERS}," != *,adecwatts,* ]] || mv2="ON"
        [[ ",${DRIVERS}," != *,mcp39f,* ]] || mcp39f="ON"
    fi
    while true; do
        answer="$(ui_checklist "Measurement drivers to install (space toggles; a device can be plugged in later):" \
            ppk2 "Nordic PPK2 (USB: ${found_ppk2})" "${ppk2}" \
            picoscope "PicoScope 2000 MSO (USB: ${found_pico})" "${pico}" \
            adecwatts "Adecwatts MV2 / 6I (USB: CP2102 ${found_cp2102}, a generic chip)" "${mv2}" \
            mcp39f "Microchip MCP39F511N (USB: MCP2221 ${found_mcp2221}, a generic chip)" "${mcp39f}")" || return 1
        answer="$(echo "${answer}" | grep -x -e ppk2 -e picoscope -e adecwatts -e mcp39f | paste -sd, -)" || true
        [ -z "${answer}" ] || break
        ui_msg "Select at least one driver." || true
    done
    DRIVERS="${answer}"
    # A message box has only OK: Esc dismisses it too, and the step goes on.
    if [[ ",${DRIVERS}," == *,picoscope,* ]] && [ "${TARGET}" = "bare-metal" ] && [ "${PICO_LIB}" = "0" ]; then
        ui_msg "The PicoScope needs Pico's libps2000a, which the bare-metal install does not add: install it afterwards (README, 'PicoScope SDK'). Until then 'monitoring --list-drivers' reports the picoscope driver unusable." || true
    fi
}

step_ptp() {
    if [ "${PPS_OK}" != "1" ]; then
        PTP_STACK="none"
        return 2
    fi
    local -a choices items=()
    mapfile -t choices < <(ptp_choices)
    local text="Where should the PPS/PTP stack (pps-enable, ptp4l, phc2sys) run?" choice
    for choice in "${choices[@]}"; do
        case "${TARGET}:${choice}" in
            bare-metal:host) items+=(host "On this host: systemd units") ;;
            bare-metal:container) items+=(container "In the container that runs it now") ;;
            bare-metal:ptp-container) items+=(ptp-container "In the PTP container that runs it now") ;;
            docker:container) items+=(container "In the container (its entrypoint)") ;;
            docker:ptp-container) items+=(ptp-container "In a container of its own, beside the service's (${CONTAINER_NAME}${PTP_CONTAINER_SUFFIX})") ;;
            docker:host)
                if host_units_active; then
                    items+=(host "On the host: its active units")
                else
                    items+=(host "On this host: systemd units, installed first (install.sh --ptp host)")
                fi ;;
            *:none) items+=(none "None: acquisitions use --no-pps-ptp") ;;
        esac
    done
    if [ "${TARGET}" = "bare-metal" ] && [ "${#FOREIGN_PTP[@]}" -gt 0 ]; then
        text+=$'\n\n'"Not offered: host (a stack already runs outside the host's units: ${FOREIGN_PTP[*]})."
    fi
    if [ "${TARGET}" = "docker" ] && mv2_alone; then
        text+=$'\n\n'"Not offered: container (with the Adecwatts MV2 alone the container runs unprivileged, without the stack: ptp-container runs it in a container of its own; MV2 runs use the host clock)."
    elif [ "${TARGET}" = "docker" ] && records_only && mv2_selected; then
        text+=$'\n\n'"Not offered: container (with the Adecwatts MV2 and the MCP39F511N alone the container runs unprivileged, without the stack: ptp-container runs it in a container of its own; their runs use the host clock)."
    elif [ "${TARGET}" = "docker" ] && records_only; then
        text+=$'\n\n'"Not offered: container (with the MCP39F511N alone the container runs unprivileged, without the stack: ptp-container runs it in a container of its own; MCP39F runs use the host clock)."
    fi
    if [ "${TARGET}" = "docker" ] && ! host_units_active; then
        if [ "${#FOREIGN_PTP[@]}" -gt 0 ]; then
            text+=$'\n\n'"Not offered: host (a stack already runs outside the host's units: ${FOREIGN_PTP[*]}; stop that container first, then run the wizard again)."
        fi
        if ! bare_metal_possible; then
            text+=$'\n\n'"Not offered: host ($(bare_metal_refusal))."
        fi
    fi
    local container_offered=0
    for choice in "${choices[@]}"; do
        [ "${choice}" != "container" ] || container_offered=1
    done
    if [ "${TARGET}" = "docker" ] && [ "${#FOREIGN_PTP[@]}" -gt 0 ] && [ "${container_offered}" = "1" ]; then
        text+=$'\n\n'"A stack already runs (${FOREIGN_PTP[*]}): with container, it must be this deployment's container, which is replaced."
    fi
    # An earlier answer is focused while it is offered: Back to other drivers
    # can withdraw it (container, with records drivers only). Cancel or Esc
    # changes no answer: the step's entry values come back.
    local focus="" answer entry_stack="${PTP_STACK}" entry_stop="${STOP_HOST_PTP}"
    for choice in "${choices[@]}"; do
        [ "${choice}" != "${PTP_STACK}" ] || focus="${PTP_STACK}"
    done
    # A refused recorded stack: a first item that does not advance, focused,
    # until a stack is chosen, its consent included (ADR 0019, amendment 5).
    if [ "${TARGET}" = "docker" ] && [ -n "${PTP_REFUSED}" ]; then
        text+=$'\n\n'"Recorded MONITORING_PTP_STACK=$(shown "${PTP_REFUSED}") is not accepted: choose a replacement."
        items=("(replace)" "Choose a replacement" "${items[@]}")
        focus="(replace)"
    fi
    while true; do
        if ! answer="$(ui_menu "${text}" "${focus:-$(ptp_default)}" "${items[@]}")"; then
            PTP_STACK="${entry_stack}"
            STOP_HOST_PTP="${entry_stop}"
            return 1
        fi
        if [ "${answer}" = "(replace)" ] && [ "${TARGET}" = "docker" ] && [ -n "${PTP_REFUSED}" ]; then
            continue
        fi
        PTP_STACK="${answer}"
        focus="${PTP_STACK}"
        STOP_HOST_PTP=0
        case "${PTP_STACK}" in
            container|ptp-container) ;;
            *)
                [ "${TARGET}" != "docker" ] || PTP_REFUSED=""
                return 0 ;;
        esac
        if [ "${#HOST_UNITS_IN_USE[@]}" -eq 0 ]; then
            [ "${TARGET}" != "docker" ] || PTP_REFUSED=""
            return 0
        fi
        if ui_yesno "The host's PPS/PTP units are in use: ${HOST_UNITS_IN_USE[*]}."$'\n\n'"With the container's stack they must be stopped and disabled (two ptp4l on one NIC, two phc2sys on one clock). Stop and disable them?" "Yes" "Back" no; then
            STOP_HOST_PTP=1
            [ "${TARGET}" != "docker" ] || PTP_REFUSED=""
            return 0
        fi
    done
}

# Ask for an endpoint: prompt, variable name, current value; 1 on Cancel.
ask_addr() {
    local value="$3"
    while true; do
        value="$(ui_input "$1 (HOST:PORT):" "${value}")" || return 1
        if valid_addr "${value}"; then
            printf -v "$2" '%s' "${value}"
            return 0
        fi
        ui_msg "${value}: expected HOST:PORT (HOST: letters, digits, '.', '-', ':', '[', ']', not starting with '-'), the port within 1..65535." || true
    done
}

# The data IP follows the control IP until an independent IP is accepted; its
# port is the data endpoint's while that endpoint is valid, else the default,
# whether the IP follows or not.
ask_endpoints() {
    local data_default data_port="${DATA_ADDR##*:}"
    valid_addr "${DATA_ADDR}" || data_port="${DEFAULT_DATA_ADDR##*:}"
    data_default="${DATA_ADDR%:*}:${data_port}"
    ask_addr "Control endpoint" CONTROL_ADDR "${CONTROL_ADDR}" || return 1
    if [ "${DATA_IP_INDEPENDENT}" = "0" ]; then
        data_default="${CONTROL_ADDR%:*}:${data_port}"
    fi
    while true; do
        ask_addr "Data endpoint" data_default "${data_default}" || return 1
        [ "${data_default##*:}" -eq "${CONTROL_ADDR##*:}" ] || break
        ui_msg "${data_default}: the control endpoint uses this port. Give the data endpoint another one." || true
    done
    DATA_ADDR="${data_default}"
    if [ "${DATA_ADDR%:*}" != "${CONTROL_ADDR%:*}" ]; then
        DATA_IP_INDEPENDENT=1
    fi
    check_ports_free || return 1
}

# Ask for a Docker name: prompt, variable name, current value, its check and
# the rule the refusal states; 1 on Cancel.
ask_name() {
    local value="$3"
    while true; do
        value="$(ui_input "$1:" "${value}")" || return 1
        if "$4" "${value}"; then
            printf -v "$2" '%s' "${value}"
            return 0
        fi
        ui_msg "${value}: $5" || true
    done
}

# Ask for the deployment directory: prompt, variable name, current value; 1 on
# Cancel. A directory whose .env install-docker.sh refuses is refused too; the
# one chosen ends the refusal of the launch directory's (ADR 0019,
# amendment 5).
ask_dir() {
    local value="$3" text refusal
    while true; do
        value="$(ui_input "$1:" "${value}")" || return 1
        if ! valid_dir "${value}"; then
            ui_msg "${value}: expected an absolute path (letters, digits, '.', '_', '-', '/') without '.' or '..' components, other than the root directory." || true
            continue
        fi
        if replaced_by_archive "${value}"; then
            ui_msg "${value}: inside ${INSTALL_DIR}, which install.sh, run first, replaces with the archive's tree. Choose a directory outside it, and move a deployment that is there." || true
            continue
        fi
        refusal=""
        if [ -f "${value}/.env" ] && text="$(env_file_text "${value}/.env" 2>/dev/null)"; then
            env_scan "${text}"
            refusal="${ENV_REFUSAL}"
        fi
        if [ -n "${refusal}" ]; then
            ui_msg "${value}/.env, line ${refusal%%: *}: ${refusal#*: }: install-docker.sh refuses the file. Fix or remove it, or choose another directory." || true
            continue
        fi
        printf -v "$2" '%s' "${value}"
        RECORDED_REFUSAL=""
        return 0
    done
}

# Warn when an endpoint's port is taken; 1 to go back.
check_ports_free() {
    local addr port busy=()
    for addr in "${CONTROL_ADDR}" "${DATA_ADDR}"; do
        port="${addr##*:}"
        if port_in_use "${port}"; then
            busy+=("${port}")
        fi
    done
    [ "${#busy[@]}" -gt 0 ] || return 0
    ui_yesno "Port(s) ${busy[*]} already in use on this host (an earlier service or container?). The service cannot start beside another listener on them. Continue anyway?" "Continue" "Back" no
}

step_service() {
    if [ "${TARGET}" = "bare-metal" ]; then
        local text="Run the TCP service (the control and data endpoints of the Docker deployment) on this host, as the systemd unit monitoring-service?"
        if [ -f "${TCP_SERVICE_UNIT}" ]; then
            text+=$'\n\n'"The unit is installed already. No keeps its endpoints: restart it afterwards to run the new code. Yes replaces them (${TCP_SERVICE_ENV}) with those of the next screens and restarts it."
        fi
        if [ "${EXISTING_DOCKER}" = "1" ] || [ -n "${DOCKER_CONTAINER}" ]; then
            text+=$'\n\n'"A Docker deployment exists here: both cannot use the same ports."
        fi
        local default=no rc=0
        [ "${TCP_SERVICE}" = "0" ] || default=""
        # No is an answer; Esc goes back, as on every other screen.
        ui_yesno "${text}" "Yes" "No" "${default}" || rc=$?
        case "${rc}" in
            0)
                TCP_SERVICE=1
                ask_endpoints || return 1 ;;
            1) TCP_SERVICE=0 ;;
            *) return 1 ;;
        esac
        return 0
    fi
    # A value the screen's checks refuse can only come from the .env: it is
    # shown as read, and Keep waits for a Change (ADR 0019, amendment 3).
    local -a labels=("Image" "Container" "Compose project" "Deployment directory"
                     "Control endpoint" "Data endpoint")
    local -a values=("${IMAGE_NAME}" "${CONTAINER_NAME}" "${PROJECT_NAME}" "${DOCKER_DIR}"
                     "${CONTROL_ADDR}" "${DATA_ADDR}")
    local -a checks=(valid_image valid_container valid_project : valid_addr valid_addr)
    local text="Current Docker settings:" refused="" line i
    local -a notes=()
    for i in "${!labels[@]}"; do
        line="- ${labels[i]}: $(shown "${values[i]}")"
        if ! "${checks[i]}" "${values[i]}"; then
            line+=" (not accepted: Change it)"
            refused+=$'\n'"- ${labels[i]}: $(shown "${values[i]}")"
        fi
        text+=$'\n'"${line}"
    done
    if [ "${PPS_OK}" != "1" ] && [ -n "${PTP_REFUSED}" ]; then
        text+=$'\n\n'"Recorded MONITORING_PTP_STACK=$(shown "${PTP_REFUSED}") is not accepted; PPS/PTP is unavailable here: none."
    fi
    if [ -n "${RECORDED_REFUSAL}" ]; then
        notes+=("${RECORDED_ENV}, line ${RECORDED_REFUSAL%%: *}: ${RECORDED_REFUSAL#*: }: install-docker.sh refuses the file. Fix or remove it, or Change the deployment directory.")
    fi
    if replaced_by_archive "${DOCKER_DIR}"; then
        notes+=("${DOCKER_DIR} is inside ${INSTALL_DIR}, which install.sh, run first, replaces with the archive's tree. Move the deployment out of it, then Change the directory.")
    fi
    for line in "${notes[@]}"; do
        text+=$'\n\n'"${line}"
        refused+=$'\n'"- ${line}"
    done
    text+=$'\n\n'"Change these names and endpoints (for a test deployment beside another one)?"
    local rc
    while true; do
        rc=0
        ui_yesno "${text}" "Change" "Keep" no || rc=$?
        case "${rc}" in
            0)
                CUSTOM_DOCKER=1
                ask_name "Image name" IMAGE_NAME "${IMAGE_NAME}" valid_image \
                    "an image name: lowercase letters and digits, '.', '_' or '-' between them, '/' between path parts, an optional :tag." || return 1
                ask_name "Container name" CONTAINER_NAME "${CONTAINER_NAME}" valid_container \
                    "lowercase letters, digits, '_', '.', '-', starting with a letter or digit, two characters at least." || return 1
                ask_name "Compose project" PROJECT_NAME "${PROJECT_NAME}" valid_project \
                    "lowercase letters, digits, '_', '-', starting with a letter or digit (a Compose project name)." || return 1
                ask_dir "Deployment directory (its compose file and .env)" DOCKER_DIR "${DOCKER_DIR}" || return 1
                ask_endpoints || return 1
                return 0 ;;
            1)
                if [ -n "${refused}" ]; then
                    ui_msg "These settings${RECORDED_ENV:+ from ${RECORDED_ENV}} are not accepted by the wizard:${refused}"$'\n\n'"Choose Change to enter valid values." || true
                    continue
                fi
                # Keep keeps the values shown, an earlier change included; those
                # of a deployment in place are all passed, so that nothing else
                # (an installer default, the environment) can replace them.
                CUSTOM_DOCKER=0
                if [ "${RECORDED_DOCKER}" = "1" ] || docker_settings_changed; then
                    CUSTOM_DOCKER=1
                fi
                return 0 ;;
            *) return 1 ;;
        esac
    done
}

# Save a records driver's ($1) bundled example, <driver>/examples/
# <driver>.example.toml, to $2 without replacing a file or linking into the
# .run's temporary source tree. A subshell keeps cleanup separate from the
# caller.
save_template() (
    local driver="$1" path="$2" parent leaf transient stage=""
    local template="${SCRIPT_DIR}/${driver}/examples/${driver}.example.toml"
    trap '[ -z "${stage}" ] || rm -f -- "${stage}"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    if [ -z "${path}" ] || [[ "${path}" == */ ]]; then
        err "Choose a TOML file in an existing writable directory."
        return 1
    fi
    if [ -e "${path}" ] || [ -L "${path}" ]; then
        err "Already exists; the example will not overwrite it: ${path}"
        return 1
    fi
    leaf="$(basename -- "${path}")"
    if ! parent="$(realpath -e -- "$(dirname -- "${path}")")" \
        || [ ! -d "${parent}" ] || [ ! -w "${parent}" ] || [ ! -x "${parent}" ]; then
        err "Choose an existing writable parent directory: ${path}"
        return 1
    fi
    path="${parent}/${leaf}"
    if [ -n "${WIZARD_TEMP_ROOT}" ]; then
        if ! transient="$(realpath -e -- "${WIZARD_TEMP_ROOT}")"; then
            err "Cannot resolve the installer's temporary directory."
            return 1
        fi
        case "${path}" in
            "${transient}"|"${transient}"/*)
                err "Choose a persistent path outside the installer's temporary directory: ${path}"
                return 1 ;;
        esac
    fi
    if [ ! -f "${template}" ] || [ ! -r "${template}" ]; then
        err "Bundled example not found or unreadable: ${template}"
        return 1
    fi
    if [ "${DRY_RUN}" = "1" ]; then
        log "Dry run: would save the example TOML to ${path}; no file written."
        return 0
    fi
    if ! stage="$(mktemp "${parent}/.${driver}-example.XXXXXX")"; then
        err "Cannot stage the example in ${parent}."
        return 1
    fi
    if ! cat -- "${template}" >"${stage}" || ! chmod 644 "${stage}"; then
        err "Cannot write the example TOML: ${path}"
        return 1
    fi
    if is_root && [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
        if ! [[ "${SUDO_UID:-}" =~ ^[0-9]+$ && "${SUDO_GID:-}" =~ ^[0-9]+$ ]] \
            || ! chown "${SUDO_UID}:${SUDO_GID}" "${stage}"; then
            err "Cannot give the example to the invoking user ${SUDO_USER}."
            return 1
        fi
    fi
    # -T refuses directories and ln refuses an existing name, even after a race.
    if ! ln -T -- "${stage}" "${path}"; then
        err "Cannot save the example without overwriting a file: ${path}"
        return 1
    fi
    log "Saved the example TOML to ${path}."
)

# The Adecwatts MV2's example (ADR 0021 A1).
save_mv2_template() {
    save_template adecwatts "$1"
}

# Whether reaching the file or directory $1 goes through INSTALL_DIR when this
# install runs install.sh with an archive, which replaces that tree: install.sh's
# own check (ADR 0019, amendment 5).
replaced_by_archive() {
    [ -n "${ARCHIVE}" ] || return 1
    [ "${TARGET}" = "bare-metal" ] || host_units_install || return 1
    installer_call path_through "${INSTALL_DIR}" "$1"
}

# A records driver's TOML (ADR 0021 A1, ADR 0023): install-docker.sh deploys it
# beside its manifest as <driver>.toml, the bare-metal TCP unit reads it. $1 the
# driver, $2 the variable that takes it, $3 the action menu's text, $4 the
# input's, $5 what to edit once the example is saved. 1 on Cancel.
ask_records_toml() {
    local driver="$1" var="$2" value="${!2}" path choice message copy
    local default_destination="${PWD}/$1.toml"
    local destination="${default_destination}"
    while true; do
        choice="$(ui_menu "$3" existing existing "Use existing TOML" save "Save example TOML")" || return 1
        case "${choice}" in
            existing) break ;;
            save)
                if ! destination="$(ui_input "Save example TOML to a persistent file (an existing writable parent; no overwrite):" "${destination}")"; then
                    destination="${default_destination}"
                    continue
                fi
                if message="$(save_template "${driver}" "${destination}" 2>&1)"; then
                    [ "${DRY_RUN}" = "1" ] || TEMPLATE_SAVED=1
                    ui_msg "${message}"$'\n\n'"$5" || true
                else
                    ui_msg "${message}" || true
                fi ;;
            *) return 1 ;;
        esac
    done
    while true; do
        value="$(ui_input "$4" "${value}")" || return 1
        # The installers change directory: a relative path would no longer
        # resolve.
        case "${value}" in
            /*) path="${value}" ;;
            *) path="${PWD}/${value}" ;;
        esac
        # install-docker.sh copies each selected records driver's TOML into
        # DOCKER_DIR, after the build: cp refuses a TOML that is its own copy,
        # and the MV2's copy is replaced before the MCP39F's is read (ADR 0019,
        # amendment 3).
        copy=""
        if [ "${TARGET}" = "docker" ]; then
            if mv2_selected && [ "${path}" -ef "${DOCKER_DIR}/adecwatts.toml" ]; then
                copy="${DOCKER_DIR}/adecwatts.toml"
            elif mcp39f_selected && [ "${path}" -ef "${DOCKER_DIR}/mcp39f.toml" ]; then
                copy="${DOCKER_DIR}/mcp39f.toml"
            fi
        fi
        # The first rule broken is the one install.sh would name: the characters
        # the TCP unit's settings file cannot hold, then the file itself (an
        # empty value: the file).
        if [ -n "${value}" ] && [ "${TARGET}" = "bare-metal" ] \
                && [[ "${path}" == *\\* || "${path}" == *$'\n'* ]]; then
            # install.sh refuses it: /etc/default/monitoring-service would alter it.
            ui_msg "${value}: a newline or a backslash cannot go into ${TCP_SERVICE_ENV}, which the TCP unit reads." || true
        elif [ -n "${value}" ] && [ "${TARGET}" = "bare-metal" ] \
                && [[ "${path}" == *" " || "${path}" == *$'\t' ]]; then
            # install.sh refuses it too: systemd strips the blanks ending a value.
            ui_msg "${value}: a path ending with a space or a tab cannot go into ${TCP_SERVICE_ENV}, which the TCP unit reads." || true
        elif [ ! -f "${path}" ] || [ ! -r "${path}" ]; then
            ui_msg "Not a readable file: ${value}" || true
        elif replaced_by_archive "${path}"; then
            ui_msg "${value}: inside ${INSTALL_DIR}, which the archive install replaces: keep the TOML outside it." || true
        elif [ -n "${copy}" ]; then
            ui_msg "${value}: this is the deployment's copy (${copy}), which the install replaces: give the original or a copy elsewhere." || true
        else
            printf -v "${var}" '%s' "${path}"
            return 0
        fi
    done
}

# The Adecwatts MV2's TOML. Asked with adecwatts on Docker, and on bare metal
# with the unit.
step_mv2_config() {
    if ! mv2_selected || { [ "${TARGET}" = "bare-metal" ] && [ "${TCP_SERVICE}" != "1" ]; }; then
        return 2
    fi
    ask_records_toml adecwatts MV2_CONFIG \
        "Adecwatts MV2 configuration: select a configured TOML or save the bundled example." \
        "Adecwatts MV2: configured TOML on this host (edit the serial port, device serial numbers, modules and channels first):" \
        "Edit the serial port, device serial numbers, modules and channels in another terminal. Then choose Use existing TOML and select the configured file. A dry run saves nothing; copy and edit the example separately if needed."
}

# A records driver's serial port, which install-docker.sh maps into the
# container at the same path (the TOML names it so): one of the
# /dev/serial/by-id links its lister gives. $1 the variable that takes it (its
# value, the earlier answer or the .env's, is preselected when offered), $2 the
# lister, $3 the question when there is none, $4 the menu's text, $5 the .env
# name it is recorded as. A recorded value Compose reads otherwise than
# written (<var>_REFUSED) is refused: a first item that does not advance,
# focused, until a port is chosen (ADR 0019, amendment 5). 1 on Back.
ask_records_port() {
    local var="$1" lister="$2" text="$4" refused="$1_REFUSED"
    local -a ports items=()
    local name default answer
    while true; do
        mapfile -t ports < <("${lister}")
        [ "${#ports[@]}" -eq 0 ] || break
        ui_yesno "$3" "Rescan" "Back" || return 1
    done
    default="${ports[0]}"
    if [ -n "${!refused}" ]; then
        text+=$'\n\n'"Recorded $5=$(shown "${!refused}") is not accepted: choose a replacement."
        items+=("(replace)" "Choose a replacement")
        default="(replace)"
    fi
    for name in "${ports[@]}"; do
        items+=("${name}" "($(by_id_tty "${name}"))")
        [ -n "${!refused}" ] || [ "${DEV_ROOT}/serial/by-id/${name}" != "${!var}" ] || default="${name}"
    done
    while true; do
        answer="$(ui_menu "${text}" "${default}" "${items[@]}")" || return 1
        if [ -z "${!refused}" ] || [ "${answer}" != "(replace)" ]; then
            break
        fi
    done
    printf -v "${var}" '%s' "${DEV_ROOT}/serial/by-id/${answer}"
    printf -v "${refused}" '%s' ""
}

# The MV2's port: a CP2102 link. Asked with adecwatts on Docker only.
step_mv2_port() {
    if ! mv2_selected || [ "${TARGET}" != "docker" ]; then
        return 2
    fi
    ask_records_port MV2_PORT cp2102_ports \
        "Adecwatts MV2: no CP2102 serial port in ${DEV_ROOT}/serial/by-id. Plug the MV2's USB cable in, then Rescan." \
        "Adecwatts MV2: its serial port (a CP2102). The TOML must name it as ${DEV_ROOT}/serial/by-id/<name>: the container sees it at that path." \
        ADECWATTS_PORT
}

# The MCP39F511N's TOML (ADR 0023). Asked with mcp39f on Docker, and on bare
# metal with the unit.
step_mcp39f_config() {
    if ! mcp39f_selected || { [ "${TARGET}" = "bare-metal" ] && [ "${TCP_SERVICE}" != "1" ]; }; then
        return 2
    fi
    ask_records_toml mcp39f MCP39F_CONFIG \
        "MCP39F511N configuration: select a configured TOML or save the bundled example." \
        "MCP39F511N: configured TOML on this host (edit the serial port, device name, channels and register resolutions first):" \
        "Edit the serial port, the device name, the channels and the board's register resolutions (mcp39f/docs/configuration.md) in another terminal. Then choose Use existing TOML and select the configured file. A dry run saves nothing; copy and edit the example separately if needed."
}

# The MCP39F511N's port: an MCP2221 link. Asked with mcp39f on Docker only.
step_mcp39f_port() {
    if ! mcp39f_selected || [ "${TARGET}" != "docker" ]; then
        return 2
    fi
    ask_records_port MCP39F_PORT mcp2221_ports \
        "MCP39F511N: no MCP2221 serial port in ${DEV_ROOT}/serial/by-id. Plug the meter's USB cable in, then Rescan." \
        "MCP39F511N: its serial port (an MCP2221). The TOML must name it as ${DEV_ROOT}/serial/by-id/<name>: the container sees it at that path." \
        MCP39F_PORT
}

step_groups() {
    ADD_USER=""
    ADD_GROUPS=()
    local user="${SUDO_USER:-}"
    if [ "${TARGET}" != "bare-metal" ] || [ -z "${user}" ] || [ "${user}" = "root" ]; then
        return 2
    fi
    local -a groups
    mapfile -t groups < <(missing_groups "${user}")
    [ "${#groups[@]}" -gt 0 ] || return 2
    local rc=0
    ui_yesno "Add ${user} to the group(s) ${groups[*]}, so that it runs 'monitoring' without sudo (from its next login)?" || rc=$?
    case "${rc}" in
        0)
            ADD_USER="${user}"
            ADD_GROUPS=("${groups[@]}") ;;
        1) ;;
        *) return 1 ;;
    esac
}

summary_text() {
    local source="clone of the repository (no --archive)"
    [ -z "${ARCHIVE}" ] || source="archive ${ARCHIVE}"
    echo "Target:       ${TARGET}"
    echo "Source:       ${source}"
    echo "Drivers:      ${DRIVERS}"
    echo "PPS/PTP:      ${PTP_STACK}"
    if host_units_install; then
        echo "              install.sh --ptp host first: the host's units, ${INSTALL_DIR}, the 'monitoring' command"
    fi
    if [ "${STOP_HOST_PTP}" = "1" ]; then
        echo "              stop and disable: ${HOST_UNITS_IN_USE[*]}"
    fi
    if [ "${TARGET}" = "docker" ] && [ "${PTP_STACK}" = "ptp-container" ]; then
        echo "              container ${CONTAINER_NAME}${PTP_CONTAINER_SUFFIX}"
    fi
    if [ "${TARGET}" = "bare-metal" ]; then
        if [ "${TCP_SERVICE}" = "1" ]; then
            echo "TCP service:  unit monitoring-service on ${CONTROL_ADDR}, ${DATA_ADDR}"
        else
            echo "TCP service:  no"
        fi
        if [ "${TCP_SERVICE}" = "1" ] && mv2_selected; then
            echo "Adecwatts:    TOML ${MV2_CONFIG}, read by the TCP service"
        fi
        if [ "${TCP_SERVICE}" = "1" ] && mcp39f_selected; then
            echo "MCP39F:       TOML ${MCP39F_CONFIG}, read by the TCP service"
        fi
        if [ -n "${ADD_USER}" ]; then
            echo "Groups:       add ${ADD_USER} to ${ADD_GROUPS[*]}"
        fi
    else
        echo "Deployment:   image ${IMAGE_NAME}, container ${CONTAINER_NAME}, project ${PROJECT_NAME}"
        echo "Directory:    ${DOCKER_DIR}"
        echo "Endpoints:    ${CONTROL_ADDR}, ${DATA_ADDR}"
        if mv2_selected; then
            echo "Adecwatts:    TOML ${MV2_CONFIG}, port ${MV2_PORT}"
        fi
        if mcp39f_selected; then
            echo "MCP39F:       TOML ${MCP39F_CONFIG}, port ${MCP39F_PORT}"
        fi
    fi
    echo
    if [ "${#PRE_CMD[@]}" -gt 0 ]; then
        echo "Commands:"
    else
        echo "Command:"
    fi
    render_command
    echo
    echo "Log: ${LOG_FILE}"
}

step_summary() {
    build_command
    local install="Install"
    [ "${DRY_RUN}" = "0" ] || install="Print"
    ui_yesno "$(summary_text)" "${install}" "Back"
}

# Run the steps in order: 0 goes on, 2 (nothing to ask) keeps the direction,
# anything else goes back; back from the first step asks to abort.
run_wizard() {
    local -a steps=(welcome hardware target drivers ptp service mv2_config mv2_port
                    mcp39f_config mcp39f_port groups summary)
    local i=0 dir=1 rc abort_text
    while [ "${i}" -lt "${#steps[@]}" ]; do
        rc=0
        "step_${steps[i]}" || rc=$?
        case "${rc}" in
            0) dir=1 ;;
            2) ;;
            *) dir=-1 ;;
        esac
        i=$((i + dir))
        if [ "${i}" -lt 0 ]; then
            abort_text="Abort the installation? Nothing has been changed."
            [ "${TEMPLATE_SAVED}" = "0" ] || abort_text="Abort the installation? Saved example TOMLs will be kept."
            if ui_yesno "${abort_text}" "Abort" "Back"; then
                exit 1
            fi
            i=0
            dir=1
        fi
    done
}

# ------------------------------------------------------------------- run ----

next_steps() {
    if [ "${TARGET}" = "bare-metal" ]; then
        local check=""
        [[ ",${DRIVERS}," != *,ppk2,* ]] || check="; monitoring --check"
        echo "Check it:  monitoring --list-drivers${check}"
        if [ "${TCP_SERVICE}" = "1" ]; then
            echo "Service:   systemctl status monitoring-service"
        fi
        if [ -n "${ADD_USER}" ]; then
            echo "Groups:    ${ADD_USER} gets ${ADD_GROUPS[*]} at its next login."
        fi
    else
        # The project's running containers, the PTP container's included.
        echo "Check it:  docker compose -p $(printf '%q' "${PROJECT_NAME}") ps"
        echo "Logs:      docker logs -f $(printf '%q' "${CONTAINER_NAME}")"
        if [ "${PTP_STACK}" = "ptp-container" ]; then
            echo "PTP:       docker logs -f $(printf '%q' "${CONTAINER_NAME}${PTP_CONTAINER_SUFFIX}")"
        fi
        if host_units_install; then
            echo "Host PTP:  systemctl status ptp4l-client phc2sys-client pps-enable"
        fi
    fi
    if mv2_selected; then
        if [ "${TARGET}" != "bare-metal" ]; then
            echo "Adecwatts: TOML ${MV2_CONFIG}, deployed as ${DOCKER_DIR}/adecwatts.toml; port ${MV2_PORT} (docker/README.md, 'An Adecwatts MV2 host')."
        elif [ "${TCP_SERVICE}" = "1" ]; then
            echo "Adecwatts: the service reads ${MV2_CONFIG} (MONITORING_ADECWATTS_CONFIG in ${TCP_SERVICE_ENV}); CLI runs take: --driver adecwatts --driver-config $(printf '%q' "${MV2_CONFIG}")"
        else
            echo "Adecwatts: write its TOML (adecwatts/examples/adecwatts.example.toml); run with --driver adecwatts --driver-config <toml>, and for the TCP service set MONITORING_ADECWATTS_CONFIG=<toml> in ${TCP_SERVICE_ENV}."
        fi
    fi
    if mcp39f_selected; then
        if [ "${TARGET}" != "bare-metal" ]; then
            echo "MCP39F:    TOML ${MCP39F_CONFIG}, deployed as ${DOCKER_DIR}/mcp39f.toml; port ${MCP39F_PORT} (docker/README.md, 'An MCP39F511N host')."
        elif [ "${TCP_SERVICE}" = "1" ]; then
            echo "MCP39F:    the service reads ${MCP39F_CONFIG} (MONITORING_MCP39F_CONFIG in ${TCP_SERVICE_ENV}); CLI runs take: --driver mcp39f --driver-config $(printf '%q' "${MCP39F_CONFIG}")"
        else
            echo "MCP39F:    write its TOML (mcp39f/examples/mcp39f.example.toml); run with --driver mcp39f --driver-config <toml>, and for the TCP service set MONITORING_MCP39F_CONFIG=<toml> in ${TCP_SERVICE_ENV}."
        fi
    fi
    if [ "${PTP_STACK}" = "none" ]; then
        case "${BOARD}" in
            cm4|cm5) echo "PPS/PTP:   off: give each acquisition --no-pps-ptp (CLI) or pps_ptp false (service)." ;;
            *) echo "PPS/PTP:   unavailable on this board: acquisitions fall back to --no-pps-ptp." ;;
        esac
    else
        echo "PPS/PTP:   wait for ptp4l to reach SLAVE (a minute or two) before a PPS/PTP acquisition."
    fi
    local line
    while IFS= read -r line; do
        [ -z "${line}" ] || echo "Note:      ${line}"
    done < <(board_notes)
}

# Install what the installers need and do not add: curl (uv's installer, the
# downloads) and its certificates.
ensure_prerequisites() {
    command -v curl >/dev/null 2>&1 && return 0
    log "Installing curl..."
    apt-get update
    apt-get install -y curl ca-certificates
}

run_install() {
    local rc
    clear 2>/dev/null || true
    {
        echo "=== $(date -Is) setup.sh"
        render_command
    } >>"${LOG_FILE}"
    log "Running: $(render_command)"
    log "Log: ${LOG_FILE}"
    # The commands run are the ones shown: the installers get the settings
    # the command names and no others from this environment.
    local -a pre_words=() main_words=()
    if [ "${#PRE_CMD[@]}" -gt 0 ]; then
        run_words pre_words PRE_ENV PRE_CMD
    fi
    run_words main_words CMD_ENV CMD
    set +e
    (
        set -e
        ensure_prerequisites
        # install.sh first when it installs the host's units: a failure stops
        # here, before install-docker.sh.
        if [ "${#pre_words[@]}" -gt 0 ]; then
            "${pre_words[@]}"
        fi
        "${main_words[@]}"
    ) </dev/null 2>&1 | tee -a "${LOG_FILE}"
    rc="${PIPESTATUS[0]}"
    set -e
    # Esc closes these last screens with 255: the exit status stays the
    # installer's.
    if [ "${rc}" -ne 0 ]; then
        ui_msg "The installation failed (exit ${rc})."$'\n\n'"Its output is in ${LOG_FILE}." || true
        exit "${rc}"
    fi
    if [ -n "${ADD_USER}" ]; then
        local groups
        groups="$(IFS=,; echo "${ADD_GROUPS[*]}")"
        if ! usermod -aG "${groups}" "${ADD_USER}" >>"${LOG_FILE}" 2>&1; then
            ui_msg "Installed, but adding ${ADD_USER} to ${groups} failed (${LOG_FILE})." || true
        fi
    fi
    ui_msg "Installation complete."$'\n\n'"$(next_steps)"$'\n\n'"Log: ${LOG_FILE}" || true
}

# ----------------------------------------------------------------- main -----

preflight() {
    if [ "${DRY_RUN}" = "0" ] && ! is_root; then
        err "Run it as root: sudo $0"
        exit 1
    fi
    if [ ! -t 0 ] || [ ! -t 1 ]; then
        err "No terminal: run install.sh or install-docker.sh with their flags instead (README)."
        exit 1
    fi
    if ! command -v apt-get >/dev/null 2>&1; then
        err "apt-get not found: the installers support Debian and Raspberry Pi OS."
        exit 1
    fi
    if ! command -v "${WHIPTAIL}" >/dev/null 2>&1; then
        # A dry run changes nothing, whiptail included.
        if [ "${DRY_RUN}" = "1" ] || ! is_root; then
            err "whiptail is missing: sudo apt-get install whiptail"
            exit 1
        fi
        local answer=""
        read -r -p "[INFO] whiptail, which this wizard needs, is missing. Install it with apt-get? [y/N] " answer
        case "${answer}" in
            [Yy]*) apt-get update && apt-get install -y whiptail ;;
            *) exit 1 ;;
        esac
    fi
}

main() {
    parse_args "$@"
    preflight
    ui_init
    "${WHIPTAIL}" --title "${TITLE}" --infobox "Detecting the hardware..." 7 40 || true
    probe_all
    run_wizard
    if [ "${DRY_RUN}" = "1" ]; then
        clear 2>/dev/null || true
        summary_text
        exit 0
    fi
    run_install
}

# Run only when executed, not when sourced (tests call the functions one by
# one).
if [ "${BASH_SOURCE[0]:-$0}" = "$0" ]; then
    main "$@"
fi

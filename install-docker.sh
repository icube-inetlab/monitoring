#!/usr/bin/env bash
set -euo pipefail

# Docker-only installer for the monitoring service.
#
# This is the "I only want the container" path. It installs Docker if needed,
# fetches the source (a clone of the repository with the submodules of the
# drivers DRIVERS selects, or an archive) into a temporary directory, builds the
# application image with those drivers (see docker/Dockerfile), and starts the
# service with `docker compose up -d`. The temporary source is removed
# afterwards; a small deployment compose file and its .env are kept under
# DEPLOY_DIR so the container can be managed later.
#
# The PPS/PTP stack (pps-enable, ptp4l, phc2sys) runs either in the container
# (the default) or on the host, all of it in one place (ADR 0016): with the host
# stack, the host's systemd units (install.sh --ptp host) must be active, and
# the container runs none of them. none runs no stack at all, on a host without
# PPS/PTP (ADR 0019). ptp-container runs it in a container of its own, the PTP
# container, beside the monitoring container (ADR 0022); --ptp-only deploys the
# PTP container alone, for a bare-metal install (install.sh --ptp ptp-container).
#
# The image gets the board's GPIO extra (lgpio, gpiozero), as install.sh picks
# it from /proc/device-tree/model: cm4 on a CM4, cm5 on a CM5, none elsewhere (a
# Pi 4B or 5 has no PPS output pin, a PC no GPIO), where runs fall back to
# --no-pps-ptp (ADR 0019).
#
# For a full bare-metal install (system-wide CLI + systemd PPS/PTP services),
# use install.sh instead.
#
# Usage:
#   curl -fLO https://raw.githubusercontent.com/icube-inetlab/monitoring/main/install-docker.sh
#   chmod +x install-docker.sh
#   sudo ./install-docker.sh [--archive PATH|URL] [--ptp container|host|ptp-container|none]
#                            [--ptp-only]
#
# Environment overrides (all optional):
#   REPO_URL              repository to clone (default: the GitHub HTTPS URL)
#   REPO_REF              branch/tag/commit to check out after cloning
#   ARCHIVE               install from this archive (a path or URL; .zip, .tar.gz
#                         or .tgz, as make-archive.sh builds) instead of cloning;
#                         same as --archive. REPO_URL and REPO_REF are refused
#                         with it.
#   PTP_STACK             container, host, ptp-container or none: where the
#                         PPS/PTP stack runs; same as --ptp. Unset: asked on a
#                         terminal, else container.
#   PTP_ONLY              set to 1 to deploy the PTP container alone (the
#                         ptp-container stack, no monitoring container), for a
#                         bare-metal install; same as --ptp-only
#   STOP_HOST_PTP         set to 1 to stop and disable the host's PPS/PTP units
#                         without asking when the container runs the stack (a
#                         run without a terminal refuses otherwise)
#   MONITORING_DOCKER_DIR directory for the deployment compose file
#                         (default: /opt/monitoring-docker)
#   MONITORING_IMAGE      pull this image reference instead of building locally
#                         (it is retagged to MONITORING_IMAGE_NAME)
#   MONITORING_IMAGE_NAME the image's local name (default: monitoring-service)
#   MONITORING_CONTAINER  the container's name (default: monitoring-service)
#   MONITORING_PROJECT    the compose project (default: monitoring)
#   MONITORING_CONTROL_ADDR, MONITORING_DATA_ADDR
#                         the service's endpoints (default: 0.0.0.0:9000, :9001)
#   DRIVERS               comma-separated measurement drivers to build into the
#                         image, among ppk2, picoscope, adecwatts and mcp39f
#                         (default: ppk2). With picoscope, the build installs
#                         Pico's libps2000a: never publish that image.
#   ADECWATTS_CONFIG      with adecwatts in DRIVERS (required; refused with
#                         --ptp-only): the host's Adecwatts TOML, installed
#                         beside the manifest as adecwatts.toml (ADR 0021)
#   ADECWATTS_PORT        with adecwatts in DRIVERS (required; refused with
#                         --ptp-only): the MV2's serial port as the TOML names
#                         it (/dev/serial/by-id/...), present on this host
#   MCP39F_CONFIG         with mcp39f in DRIVERS (required; refused with
#                         --ptp-only): the host's MCP39F TOML, installed beside
#                         the manifest as mcp39f.toml (ADR 0023)
#   MCP39F_PORT           with mcp39f in DRIVERS (required; refused with
#                         --ptp-only): the meter's serial port as the TOML names
#                         it (/dev/serial/by-id/...), present on this host.
#                         With records drivers only (adecwatts, mcp39f) the
#                         container runs unprivileged with their ports mapped,
#                         so the PPS/PTP stack defaults to none and cannot run
#                         in the container; beside ppk2 or picoscope it stays
#                         privileged and mounts /dev/serial read-only
#                         (docker/README.md).
#   GPIO_EXTRA            cm4, cm5, or empty for none: the GPIO extra built into
#                         the image (default: from the board's model).

# Shell options inherited through SHELLOPTS or BASHOPTS would change what the
# installer exports (allexport), prints (xpg_echo) or matches (nocasematch).
set +o allexport
shopt -u nocasematch xpg_echo

REPO_URL_GIVEN="${REPO_URL+set}"
REPO_URL="${REPO_URL:-https://github.com/icube-inetlab/monitoring.git}"
REPO_REF="${REPO_REF:-}"
ARCHIVE="${ARCHIVE:-}"
PTP_STACK="${PTP_STACK:-}"
PTP_ONLY="${PTP_ONLY:-0}"
STOP_HOST_PTP="${STOP_HOST_PTP:-0}"
DEPLOY_DIR="${MONITORING_DOCKER_DIR:-/opt/monitoring-docker}"
IMAGE_NAME="${MONITORING_IMAGE_NAME:-monitoring-service}"
DEFAULT_PROJECT_NAME="monitoring"
PROJECT_NAME="${MONITORING_PROJECT:-${DEFAULT_PROJECT_NAME}}"
# ASCII letters and digits, spelled out: what a range matches depends on the
# locale.
ALNUM="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
# The .env of the deployment in place, read once (check_deployed_env).
OLD_ENV=0
OLD_STACK=""
OLD_CONTAINER=""
OLD_PROJECT=""
DEFAULT_CONTAINER_NAME="monitoring-service"
CONTAINER_NAME="${MONITORING_CONTAINER:-${DEFAULT_CONTAINER_NAME}}"
# docker compose reads them when it builds and starts (the compose files'
# build args, image and container names).
export DRIVERS="${DRIVERS:-ppk2}"
export MONITORING_IMAGE_NAME="${IMAGE_NAME}" MONITORING_CONTAINER="${CONTAINER_NAME}"

# Each driver DRIVERS may name -> its submodule, as in install.sh.
declare -A DRIVER_SUBMODULE=([ppk2]=ppk2 [picoscope]=picoscope_mso [adecwatts]=adecwatts [mcp39f]=mcp39f)
# Filled from DRIVERS by resolve_drivers.
DRIVER_SUBMODULES=()
# The records drivers (ADR 0021, ADR 0023). Each one's settings are
# <PREFIX>_CONFIG, the host's TOML, deployed beside the manifest as
# <driver>.toml, and <PREFIX>_PORT, its serial port as the TOML names it, mapped
# into the container (resolve_records_drivers). The names are how errors and
# logs call its TOML and its port's owner.
RECORDS_DRIVERS=(adecwatts mcp39f)
declare -A RECORDS_PREFIX=([adecwatts]=ADECWATTS [mcp39f]=MCP39F)
declare -A RECORDS_NAME=([adecwatts]=Adecwatts [mcp39f]=MCP39F)
declare -A RECORDS_PORT_OWNER=([adecwatts]="the MV2's" [mcp39f]="the meter's")
ADECWATTS_CONFIG="${ADECWATTS_CONFIG:-}"
ADECWATTS_PORT="${ADECWATTS_PORT:-}"
MCP39F_CONFIG="${MCP39F_CONFIG:-}"
MCP39F_PORT="${MCP39F_PORT:-}"
# Set by resolve_records_drivers: the compose override deployed beside the
# manifest for each records driver DRIVERS selects (none with --ptp-only).
declare -A RECORDS_OVERRIDE=()
# The image's GPIO extra; set (even empty) it overrides the detection
# (resolve_gpio_extra).
GPIO_EXTRA_GIVEN="${GPIO_EXTRA+set}"
GPIO_EXTRA="${GPIO_EXTRA:-}"

# Host systemd units that run the same PPS/PTP stack as the container and would
# conflict with it (two ptp4l fight over the NIC, two phc2sys over the clock).
HOST_PTP_SERVICES=("pps-enable.service" "ptp4l-client.service" "phc2sys-client.service")
# Set by check_ptp_stack: the host units to stop and disable before the
# container starts, since the container runs the stack.
RETIRE_HOST_PTP=()
# The PTP container's compose file (ADR 0022), deployed with --ptp ptp-container.
PTP_COMPOSE="docker-compose.ptp.yml"
# Seconds a stop gives the service before SIGKILL: the compose files'
# stop_grace_period (its own shutdown can take ~30 s, service/stopping.py).
STOP_TIMEOUT_S=35

# Resolved by ensure_compose: the compose command as an array ("docker compose"
# or the legacy "docker-compose").
COMPOSE=()
# Temporary directory of the source, set by fetch_source and cleaned up on exit,
# and the source tree in it (the directory itself for a clone).
WORK_DIR=""
SRC_DIR=""

log()  { echo "[INFO] $*"; }
warn() { echo "[WARN] $*" >&2; }
err()  { echo "[ERROR] $*" >&2; }

cleanup() {
    if [ -n "${WORK_DIR}" ] && [ -d "${WORK_DIR}" ]; then
        rm -rf "${WORK_DIR}"
    fi
}
trap cleanup EXIT

is_macos() {
    [ "$(uname -s)" = "Darwin" ]
}

usage() {
    cat <<EOF
Usage: sudo ./install-docker.sh [--archive PATH|URL] [--ptp container|host|ptp-container|none]
                               [--ptp-only]

  --archive PATH|URL     build from an archive (.zip, .tar.gz, .tgz) instead of
                         cloning the repository
  --ptp container|host|ptp-container|none
                         where the PPS/PTP stack (pps-enable, ptp4l, phc2sys)
                         runs (ptp-container: a container of its own), or none;
                         asked when omitted on a terminal, else container
  --ptp-only             deploy the PTP container alone, for a bare-metal
                         install (install.sh --ptp ptp-container)

Environment variables: see the comment at the top of this script.
EOF
}

parse_args() {
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --archive|--ptp)
                if [ "$#" -lt 2 ]; then
                    err "$1 needs a value."
                    exit 1
                fi
                if [ "$1" = "--archive" ]; then ARCHIVE="$2"; else PTP_STACK="$2"; fi
                shift 2 ;;
            --archive=*) ARCHIVE="${1#*=}"; shift ;;
            --ptp=*) PTP_STACK="${1#*=}"; shift ;;
            --ptp-only) PTP_ONLY=1; shift ;;
            -h|--help) usage; exit 0 ;;
            *)
                err "Unknown option: $1"
                usage >&2
                exit 1 ;;
        esac
    done
    if [ "${PTP_ONLY}" = "1" ]; then
        if [ -n "${PTP_STACK}" ] && [ "${PTP_STACK}" != "ptp-container" ]; then
            err "--ptp-only deploys the PTP container alone: it cannot run the stack in '${PTP_STACK}'."
            exit 1
        fi
        if [ -n "${ADECWATTS_CONFIG}" ] || [ -n "${ADECWATTS_PORT}" ]; then
            err "--ptp-only deploys no monitoring container: ADECWATTS_CONFIG and ADECWATTS_PORT do not apply."
            exit 1
        fi
        if [ -n "${MCP39F_CONFIG}" ] || [ -n "${MCP39F_PORT}" ]; then
            err "--ptp-only deploys no monitoring container: MCP39F_CONFIG and MCP39F_PORT do not apply."
            exit 1
        fi
        PTP_STACK="ptp-container"
    fi
    if [ -n "${ARCHIVE}" ] && { [ -n "${REPO_URL_GIVEN}" ] || [ -n "${REPO_REF}" ]; }; then
        err "REPO_URL and REPO_REF select a clone; they cannot be given with an archive."
        exit 1
    fi
}

# Map DRIVERS to the submodules to fetch, refusing an unknown driver.
resolve_drivers() {
    local driver
    local -a drivers
    IFS=',' read -r -a drivers <<< "${DRIVERS}"
    for driver in "${drivers[@]}"; do
        if [ -z "${driver}" ] || [ -z "${DRIVER_SUBMODULE[${driver}]+set}" ]; then
            err "Unknown driver '${driver}' in DRIVERS=${DRIVERS} (known: ${!DRIVER_SUBMODULE[*]})."
            exit 1
        fi
        DRIVER_SUBMODULES+=("${DRIVER_SUBMODULE[${driver}]}")
    done
    log "Drivers: ${DRIVERS}"
}

# Whether DRIVERS selects records drivers only (no ppk2 or picoscope): the
# container then runs unprivileged, with their ports mapped.
records_only() {
    local driver
    local -a drivers
    IFS=',' read -r -a drivers <<< "${DRIVERS}"
    for driver in "${drivers[@]}"; do
        [ -n "${RECORDS_PREFIX[${driver}]+set}" ] || return 1
    done
}

# One records driver's settings, $1 the driver and $2 its override's suffix
# (empty, or -privileged). Without the driver in DRIVERS both settings are
# refused rather than ignored. With it both are required and choose the
# override deployed beside the manifest, docker-compose.<driver><suffix>.yml;
# --ptp-only, which refuses them (parse_args) and deploys no monitoring
# container, needs neither.
resolve_records_driver() {
    local driver="$1" suffix="$2"
    local config_var="${RECORDS_PREFIX[$1]}_CONFIG" port_var="${RECORDS_PREFIX[$1]}_PORT"
    if [[ ",${DRIVERS}," != *,${driver},* ]]; then
        if [ -n "${!config_var}" ] || [ -n "${!port_var}" ]; then
            err "${config_var} and ${port_var} apply with the ${driver} driver only (DRIVERS=${DRIVERS})."
            exit 1
        fi
        return 0
    fi
    [ "${PTP_ONLY}" != "1" ] || return 0
    if [ -z "${!config_var}" ] || [ ! -f "${!config_var}" ] || [ ! -r "${!config_var}" ]; then
        err "DRIVERS=${DRIVERS} needs ${config_var}, the host's ${RECORDS_NAME[${driver}]} TOML: a readable file (see ${driver}/examples)."
        exit 1
    fi
    if [ -z "${!port_var}" ] || [ ! -c "${!port_var}" ]; then
        err "DRIVERS=${DRIVERS} needs ${port_var}, ${RECORDS_PORT_OWNER[${driver}]} serial port as the TOML names it (/dev/serial/by-id/...), present on this host."
        exit 1
    fi
    export "${port_var?}"
    RECORDS_OVERRIDE[${driver}]="docker-compose.${driver}${suffix}.yml"
    log "${RECORDS_NAME[${driver}]}: ${!config_var}, port ${!port_var}, override ${RECORDS_OVERRIDE[${driver}]}"
}

# The records drivers' settings (ADR 0021, ADR 0023). With records drivers only
# the container runs unprivileged (docker-compose.<driver>.yml each), which
# cannot run the PPS/PTP stack: the stack defaults to none there, and container
# is refused. Beside ppk2 or picoscope the container stays privileged
# (docker-compose.<driver>-privileged.yml each).
resolve_records_drivers() {
    local driver suffix="-privileged"
    local -a selected=()
    records_only && suffix=""
    for driver in "${RECORDS_DRIVERS[@]}"; do
        resolve_records_driver "${driver}" "${suffix}"
        if [ -n "${RECORDS_OVERRIDE[${driver}]:-}" ]; then
            selected+=("${driver}")
        fi
    done
    if [ -z "${suffix}" ] && [ "${#selected[@]}" -gt 0 ]; then
        if [ "${PTP_STACK}" = "container" ]; then
            if [ "${#selected[@]}" -eq 1 ]; then
                err "With the ${selected[0]} driver alone the container runs unprivileged and cannot run the PPS/PTP stack: choose host, ptp-container or none."
            else
                err "With the ${selected[0]} and ${selected[1]} drivers alone the container runs unprivileged and cannot run the PPS/PTP stack: choose host, ptp-container or none."
            fi
            exit 1
        fi
        PTP_STACK="${PTP_STACK:-none}"
    fi
    check_records_copies
}

# Refuse, before any change, a records TOML that is a file the deployment
# writes in DEPLOY_DIR (cp would then copy a file onto itself, or the manifest
# over the TOML before the TOML is copied), and a <driver>.toml there that is
# not a regular file (cp would copy into it, or through it). Same file: by
# inode, or by path (DEPLOY_DIR's '.', '..' and links resolved by
# resolve_deploy_dir), even before it exists (ADR 0019, amendments 4 and 5).
check_records_copies() {
    local driver config_var name dir="${DEPLOY_DIR}" toml_real target
    local -a selected=() names=(docker-compose.yml .env "${PTP_COMPOSE}")
    for driver in "${RECORDS_DRIVERS[@]}"; do
        [ -n "${RECORDS_OVERRIDE[${driver}]:-}" ] || continue
        selected+=("${driver}")
        names+=("${RECORDS_OVERRIDE[${driver}]}" "${driver}.toml")
    done
    [ "${#selected[@]}" -gt 0 ] || return 0
    for driver in "${selected[@]}"; do
        config_var="${RECORDS_PREFIX[${driver}]}_CONFIG"
        toml_real="$(realpath -e -- "${!config_var}" 2>/dev/null)" || toml_real=""
        for name in "${names[@]}"; do
            if [ "${!config_var}" -ef "${dir}/${name}" ] \
                    || { [ -n "${toml_real}" ] && [ "${toml_real}" = "${dir}/${name}" ]; }; then
                err "${config_var}=${!config_var} is ${DEPLOY_DIR}/${name}, which the deployment writes: give the original TOML or a copy elsewhere."
                exit 1
            fi
        done
    done
    for driver in "${selected[@]}"; do
        target="${dir}/${driver}.toml"
        if [ -L "${target}" ] || { [ -e "${target}" ] && [ ! -f "${target}" ]; }; then
            err "${DEPLOY_DIR}/${driver}.toml exists and is not a regular file: remove it first."
            exit 1
        fi
    done
}

# The deployment directory, resolved once and physically (links before '..',
# a relative one from the working directory): the files are written where
# Compose reads them (ADR 0019, amendment 5). Without realpath -m (macOS): an
# existing directory resolved, a missing one as given, made absolute. The 'x'
# keeps a final newline that a command substitution would drop.
resolve_deploy_dir() {
    local dir
    if dir="$(realpath -m -- "${DEPLOY_DIR}" 2>/dev/null && printf x)"; then
        :
    elif [ -d "${DEPLOY_DIR}" ]; then
        if ! dir="$(CDPATH='' cd -P -- "${DEPLOY_DIR}" && pwd -P && printf x)"; then
            err "Cannot resolve the deployment directory ${DEPLOY_DIR}."
            exit 1
        fi
    elif [ "${DEPLOY_DIR:0:1}" != "/" ]; then
        if ! dir="$(pwd -P && printf x)"; then
            err "Cannot resolve the deployment directory ${DEPLOY_DIR}."
            exit 1
        fi
        dir="${dir%x}"
        dir="${dir%$'\n'}"
        DEPLOY_DIR="${dir%/}/${DEPLOY_DIR}"
        return 0
    else
        return 0
    fi
    dir="${dir%x}"
    DEPLOY_DIR="${dir%$'\n'}"
}

board_model() {
    # stderr silenced first: a failed input redirection reports before it.
    tr -d '\0' 2>/dev/null </proc/device-tree/model || true
}

# The image's GPIO extra, as install.sh picks the extra from the board's model:
# GPIO_EXTRA when given (even empty), else cm4 on a CM4, cm5 on a CM5, none
# elsewhere. docker compose reads MONITORING_GPIO_EXTRA as the build argument.
resolve_gpio_extra() {
    if [ -z "${GPIO_EXTRA_GIVEN}" ]; then
        case "$(board_model)" in
            *"Compute Module 4"*) GPIO_EXTRA="cm4" ;;
            *"Compute Module 5"*) GPIO_EXTRA="cm5" ;;
            *) GPIO_EXTRA="" ;;
        esac
    fi
    case "${GPIO_EXTRA}" in
        cm4|cm5|"") ;;
        *)
            err "Unknown GPIO extra '${GPIO_EXTRA}' (known: cm4 cm5, or empty for none)."
            exit 1 ;;
    esac
    export MONITORING_GPIO_EXTRA="${GPIO_EXTRA}"
    log "GPIO extra: ${GPIO_EXTRA:-none}"
}

require_root() {
    # macOS uses Docker Desktop (run as the regular user), so root is neither
    # expected nor helpful there.
    if is_macos; then
        return
    fi
    if [ "${EUID:-$(id -u)}" -ne 0 ]; then
        err "This script must be run as root (sudo) on Linux."
        exit 1
    fi
}

# Refuse, before any change, a manifest or TOML this run writes in DEPLOY_DIR
# that exists and is not a regular file, or is a link: cp would write into
# it, or through it (ADR 0019, amendment 5; the .env: check_deployed_env).
check_deploy_outputs() {
    local name driver
    local -a names=()
    if [ "${PTP_ONLY}" != "1" ]; then
        names+=(docker-compose.yml)
        for driver in "${RECORDS_DRIVERS[@]}"; do
            [ -n "${RECORDS_OVERRIDE[${driver}]:-}" ] || continue
            names+=("${RECORDS_OVERRIDE[${driver}]}" "${driver}.toml")
        done
    fi
    [ "${PTP_STACK}" != "ptp-container" ] || names+=("${PTP_COMPOSE}")
    for name in "${names[@]}"; do
        if [ -L "${DEPLOY_DIR}/${name}" ] \
                || { [ -e "${DEPLOY_DIR}/${name}" ] && [ ! -f "${DEPLOY_DIR}/${name}" ]; }; then
            err "${DEPLOY_DIR}/${name} exists and is not a regular file: remove it first."
            exit 1
        fi
    done
}

# The full IDs of the containers, in any state, that docker ps selects with
# the filters given ($@), in CONTAINER_IDS. A failed query ends the run: call
# it in the installer's shell, never in a command substitution.
container_ids() {
    if ! CONTAINER_IDS="$(docker ps -a -q --no-trunc "$@")"; then
        err "Cannot list the containers (docker ps)."
        exit 1
    fi
}

# Refuse a project name Compose refuses, before the build (which takes none) and
# the host's units.
check_project_name() {
    local lower="${ALNUM:26}"
    if ! [[ "${PROJECT_NAME}" =~ ^[${lower}][${lower}_-]*$ ]]; then
        err "Not a Compose project name: MONITORING_PROJECT=${PROJECT_NAME} (lowercase letters, digits, '_' and '-', starting with a letter or a digit)."
        exit 1
    fi
}

# Refuse, before any change, a Compose project this directory does not
# record when containers still use the one it records, or when the project
# deployed already has containers elsewhere: up --remove-orphans would leave
# the first running and remove or recreate the second's (ADR 0019,
# amendment 5). down --remove-orphans also removes the one-off containers of
# docker compose run, which down alone leaves.
check_project() {
    local old_project
    if [ "${OLD_ENV}" = "1" ]; then
        old_project="${OLD_PROJECT:-${DEFAULT_PROJECT_NAME}}"
        [ "${old_project}" != "${PROJECT_NAME}" ] || return 0
        container_ids --filter "label=com.docker.compose.project=${old_project}"
        if [ -n "${CONTAINER_IDS}" ]; then
            err "${DEPLOY_DIR}/.env records the Compose project ${old_project}, which still has containers: take it down first (docker compose -p ${old_project} down --remove-orphans), or keep MONITORING_PROJECT=${old_project}."
            exit 1
        fi
    fi
    container_ids --filter "label=com.docker.compose.project=${PROJECT_NAME}"
    if [ -n "${CONTAINER_IDS}" ]; then
        err "The Compose project ${PROJECT_NAME} already has containers of another deployment: choose another MONITORING_PROJECT, or take that one down first."
        exit 1
    fi
}

# Refuse, before any change, to run a PPS/PTP stack beside one a running,
# restarting or paused container of another Compose project runs: a PTP
# container (MONITORING_ROLE=ptp), or a monitoring service whose stack is
# container (ADR 0019, amendment 5). The template tests the service label and
# each whole environment entry itself (m: service monitoring, r: role ptp,
# s: stack container) and prints the project last, JSON-quoted: no label or
# environment value can shift a field or a line. A container that left those
# states between the two queries is not counted.
check_foreign_stack() {
    local ids info status name flags project
    local -a id_list
    case "${PTP_STACK}" in
        container|ptp-container) ;;
        *) return 0 ;;
    esac
    if ! ids="$(docker ps -q --no-trunc --filter status=running --filter status=restarting --filter status=paused)"; then
        err "Cannot list the containers (docker ps)."
        exit 1
    fi
    [ -n "${ids}" ] || return 0
    mapfile -t id_list <<< "${ids}"
    if ! info="$(docker container inspect --format '{{.State.Status}}|{{.Name}}|{{if eq (index .Config.Labels "com.docker.compose.service") "monitoring"}}m{{end}}{{range .Config.Env}}{{if eq . "MONITORING_ROLE=ptp"}}r{{end}}{{if eq . "MONITORING_PTP_STACK=container"}}s{{end}}{{end}}|{{json (index .Config.Labels "com.docker.compose.project")}}' "${id_list[@]}")"; then
        err "Cannot inspect the running containers (docker inspect)."
        exit 1
    fi
    while IFS='|' read -r status name flags project; do
        case "${status}" in
            running|restarting|paused) ;;
            *) continue ;;
        esac
        [ "${project}" != "\"${PROJECT_NAME}\"" ] || continue
        if [[ "${flags}" == *r* ]] || [[ "${flags}" == m*s* ]]; then
            project="${project#\"}"
            project="${project%\"}"
            err "A PPS/PTP stack already runs in ${name#/} (Compose project ${project:-none}): stop it first (two ptp4l/phc2sys would share the NIC and the clock)."
            exit 1
        fi
    done <<< "${info}"
}

# Refuse, before any change, a container name this deployment needs that a
# container holds other than a service container of its Compose project (one
# of another project, of none, or a one-off of docker compose run): Compose
# could not create its own (ADR 0019, amendment 5). Holders are read in one
# query, their labels JSON-quoted: no label value can make or hide a line.
# docker drops one leading '/' of a name; a name docker cannot hold names no
# container.
check_container_names() {
    local name holders line
    local -a names=()
    [ "${PTP_ONLY}" = "1" ] || names+=("${CONTAINER_NAME#/}")
    [ "${PTP_STACK}" != "ptp-container" ] || names+=("${CONTAINER_NAME#/}-ptp")
    for name in "${names[@]}"; do
        [[ "${name}" =~ ^[${ALNUM}][${ALNUM}_.-]+$ ]] || continue
        if ! holders="$(docker ps -a --filter "name=^${name//./\\.}\$" \
                --format '{{json (.Label "com.docker.compose.project")}}|{{json (.Label "com.docker.compose.oneoff")}}')"; then
            err "Cannot list the containers (docker ps)."
            exit 1
        fi
        [ -n "${holders}" ] || continue
        while IFS= read -r line; do
            if [ "${line}" != "\"${PROJECT_NAME}\"|\"False\"" ]; then
                err "The container name ${name} is taken by a container that is not a service container of the Compose project ${PROJECT_NAME}: remove or rename it first."
                exit 1
            fi
        done <<< "${holders}"
    done
}

# Ask where the PPS/PTP stack runs, if neither --ptp nor PTP_STACK said.
choose_ptp_stack() {
    if [ -z "${PTP_STACK}" ]; then
        if [ -t 0 ]; then
            read -r -p "[INFO] Run the PPS/PTP stack (pps-enable, ptp4l, phc2sys) in the container, on the host, in a container of its own, or none? [container/host/ptp-container/none] (container) " PTP_STACK
        fi
        PTP_STACK="${PTP_STACK:-container}"
    fi
    case "${PTP_STACK}" in
        container|host|ptp-container|none) log "PPS/PTP stack: ${PTP_STACK}" ;;
        *)
            err "Unknown PPS/PTP stack '${PTP_STACK}' (known: container host ptp-container none)."
            exit 1 ;;
    esac
}

# Refuse a mix of the two stacks before any change: the whole stack runs in a
# container (the monitoring container's or the PTP container, ADR 0022) or on
# the host (ADR 0016). none runs no stack, so nothing can mix.
check_ptp_stack() {
    local svc
    local -a inactive=() in_use=()
    if [ "${PTP_STACK}" = "none" ]; then
        return 0
    fi
    if [ "${PTP_STACK}" = "host" ]; then
        # The container will run none of the stack: the host's units must.
        for svc in "${HOST_PTP_SERVICES[@]}"; do
            if ! command -v systemctl >/dev/null 2>&1 \
                    || [ "$(systemctl is-active "${svc}" 2>/dev/null)" != "active" ]; then
                inactive+=("${svc}")
            fi
        done
        if [ "${#inactive[@]}" -gt 0 ]; then
            err "The host stack was chosen, but these host units are not active: ${inactive[*]}."
            err "Install and start them with: sudo ./install.sh --ptp host"
            exit 1
        fi
        return
    fi

    command -v systemctl >/dev/null 2>&1 || return 0
    for svc in "${HOST_PTP_SERVICES[@]}"; do
        if [ "$(systemctl is-active "${svc}" 2>/dev/null)" = "active" ] \
                || [ "$(systemctl is-enabled "${svc}" 2>/dev/null)" = "enabled" ]; then
            in_use+=("${svc}")
        fi
    done
    [ "${#in_use[@]}" -gt 0 ] || return 0

    warn "Host PPS/PTP services are in use: ${in_use[*]}."
    warn "They conflict with the container's own PPS/PTP stack (two ptp4l on the"
    warn "NIC, two phc2sys on CLOCK_REALTIME): they must be stopped and disabled."
    local answer=""
    if [ "${STOP_HOST_PTP}" = "1" ]; then
        answer="y"
    elif [ -t 0 ]; then
        read -r -p "[INFO] Stop and disable them before the container starts? [Y/n] " answer
        answer="${answer:-y}"
    fi
    case "${answer}" in
        [Yy]*) RETIRE_HOST_PTP=("${in_use[@]}") ;;
        *)
            err "Refusing to start the container's stack beside the host's."
            err "Re-run with STOP_HOST_PTP=1 to stop and disable them, or with --ptp host."
            exit 1 ;;
    esac
}

retire_host_ptp_units() {
    log "Stopping and disabling host PPS/PTP services: ${RETIRE_HOST_PTP[*]}"
    systemctl disable --now "${RETIRE_HOST_PTP[@]}"
}

ensure_docker() {
    if command -v docker >/dev/null 2>&1; then
        log "Docker already installed: $(docker --version 2>/dev/null || echo present)."
        return
    fi

    if is_macos; then
        err "Docker is not installed. On macOS, install Docker Desktop and re-run:"
        err "  brew install --cask docker   # then launch Docker Desktop once"
        err "  https://www.docker.com/products/docker-desktop/"
        exit 1
    fi

    log "Docker not found; installing it via the official script (get.docker.com)..."
    if ! command -v curl >/dev/null 2>&1; then
        err "curl is required to install Docker."
        exit 1
    fi
    curl -fsSL https://get.docker.com | sh

    if command -v systemctl >/dev/null 2>&1; then
        systemctl enable --now docker || warn "could not enable/start the docker service."
    fi

    if ! command -v docker >/dev/null 2>&1; then
        err "Docker installation finished but the 'docker' command is still missing."
        exit 1
    fi
    log "Docker installed: $(docker --version 2>/dev/null || echo present)."
}

ensure_compose() {
    if docker compose version >/dev/null 2>&1; then
        COMPOSE=(docker compose)
    elif command -v docker-compose >/dev/null 2>&1; then
        COMPOSE=(docker-compose)
    else
        err "Docker Compose is not available (neither 'docker compose' nor 'docker-compose')."
        err "Install the Docker Compose v2 plugin (get.docker.com provides it)."
        exit 1
    fi
    log "Using compose command: ${COMPOSE[*]}."
}

ensure_git() {
    command -v git >/dev/null 2>&1 && return

    log "Installing git..."
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update && apt-get install -y git
    elif command -v apt >/dev/null 2>&1; then
        apt update && apt install -y git
    else
        err "Unable to install git: neither apt nor apt-get is available."
        exit 1
    fi
    command -v git >/dev/null 2>&1 || { err "git could not be installed."; exit 1; }
}

ensure_unzip() {
    command -v unzip >/dev/null 2>&1 && return

    log "Installing unzip..."
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update && apt-get install -y unzip
    else
        err "unzip is required for a .zip archive, and apt-get is not available."
        exit 1
    fi
}

# Download the ARCHIVE URL into $1, or exit 1. As install.sh's: three retries
# for transient errors, a 10 s connection timeout, 600 s per transfer, a 900 s
# retry budget; success needs curl's exit 0 AND a final HTTP 2xx (curl 8.14
# exits 0 after a --fail error it gives up retrying).
download_archive() {
    local file="$1" status="" curl_rc=0 http reason
    log "Downloading the archive ${ARCHIVE}..."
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
    err "Archive ${reason} (URL: ${ARCHIVE}, HTTP: ${http}, curl exit: ${curl_rc})."
    exit 1
}

# Unpack ARCHIVE (a path, or an http(s) URL fetched with curl; .zip, .tar.gz or
# .tgz) into the empty directory $1, and set SRC_DIR to the directory that holds
# the project: the archive's single top-level directory, or the unpacked tree
# itself. Refuse a tree that lacks a selected driver. As install.sh's.
unpack_archive() {
    local dest="$1" name="${ARCHIVE%%\?*}" file="${ARCHIVE}"
    case "${ARCHIVE}" in
        http://*|https://*)
            if ! command -v curl >/dev/null 2>&1; then
                err "curl is required to download ${ARCHIVE}."
                exit 1
            fi
            file="${dest}/download"
            download_archive "${file}" ;;
    esac
    if [ ! -f "${file}" ]; then
        err "Archive not found: ${ARCHIVE}"
        exit 1
    fi
    mkdir "${dest}/tree"
    case "${name}" in
        *.zip) ensure_unzip; unzip -q "${file}" -d "${dest}/tree" ;;
        *.tar.gz|*.tgz) tar -xzf "${file}" -C "${dest}/tree" ;;
        *)
            err "Unsupported archive ${ARCHIVE}: expected .zip, .tar.gz or .tgz."
            exit 1 ;;
    esac
    local entries=("${dest}/tree"/*)
    if [ "${#entries[@]}" -eq 1 ] && [ -d "${entries[0]}" ]; then
        SRC_DIR="${entries[0]}"
    else
        SRC_DIR="${dest}/tree"
    fi
    local submodule
    for submodule in "${DRIVER_SUBMODULES[@]}"; do
        if [ -z "$(ls -A "${SRC_DIR}/${submodule}" 2>/dev/null)" ]; then
            err "${ARCHIVE} lacks the ${submodule} driver (DRIVERS=${DRIVERS}): build it from a checkout of that submodule (make-archive.sh)."
            exit 1
        fi
    done
}

fetch_source() {
    if [ -n "${ARCHIVE}" ]; then
        WORK_DIR="$(mktemp -d)"
        log "Unpacking ${ARCHIVE} into a temporary directory (${WORK_DIR})..."
        unpack_archive "${WORK_DIR}"
    else
        ensure_git
        SRC_DIR="$(mktemp -d)"
        WORK_DIR="${SRC_DIR}"
        log "Cloning ${REPO_URL} into a temporary directory (${SRC_DIR})..."
        git clone "${REPO_URL}" "${SRC_DIR}"
        if [ -n "${REPO_REF}" ]; then
            log "Checking out ${REPO_REF}..."
            git -C "${SRC_DIR}" checkout "${REPO_REF}"
        fi
        # Only the selected drivers' submodules, which the image's build installs;
        # their relative URLs inherit this clone's transport (HTTPS by default).
        git -C "${SRC_DIR}" submodule update --init --recursive -- "${DRIVER_SUBMODULES[@]}"
    fi

    # The Docker support must be present in the source. If it is not (e.g. the
    # default branch predates it), fail early with a clear message instead of a
    # cryptic "no such file or directory" from docker compose.
    if [ ! -f "${SRC_DIR}/docker/docker-compose.yml" ] || [ ! -f "${SRC_DIR}/docker/Dockerfile" ]; then
        if [ -n "${ARCHIVE}" ]; then
            err "${ARCHIVE} does not contain the Docker support (docker/)."
            exit 1
        fi
        local ref
        ref="$(git -C "${SRC_DIR}" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "?")"
        err "The cloned ref (${ref}) does not contain the Docker support (docker/)."
        err "Select a branch/tag that has it, e.g.: sudo REPO_REF=main ${0}"
        exit 1
    fi
}

build_image() {
    if [ -n "${MONITORING_IMAGE:-}" ]; then
        log "Pulling image ${MONITORING_IMAGE} and tagging it as ${IMAGE_NAME}..."
        docker pull "${MONITORING_IMAGE}"
        docker tag "${MONITORING_IMAGE}" "${IMAGE_NAME}"
        return
    fi

    log "Building the ${IMAGE_NAME} image (this can take a few minutes)..."
    "${COMPOSE[@]}" -f "${SRC_DIR}/docker/docker-compose.yml" build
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

# A raw .env value ($1, env_scan's) as Compose v5.8.1 applies it, into
# COMPOSE_VALUE (where a final newline survives): the text between the quotes
# of a quoted one, its escapes as they are; another cut at its first " #" and
# stripped of the white space ending it, a CR included. env_scan refuses a
# '$' Compose would replace in the values this installer reads.
compose_value() {
    local LC_ALL=C
    local value="$1" re=' #.*'
    case "${value}" in
        \"*|\'*)
            [ "${#value}" -lt 2 ] || value="${value:1:$(( ${#value} - 2 ))}" ;;
        *)
            if [[ "${value}" =~ ${re} ]]; then
                value="${value:0:$(( ${#value} - ${#BASH_REMATCH[0]} ))}"
            fi
            ENV_STR="${value}"
            env_strip end "${ENV_BLANK}|${ENV_SPACE}"
            value="${ENV_STR}" ;;
    esac
    COMPOSE_VALUE="${value}"
}

# Read, before any change, the .env of the deployment in place (OLD_ENV=1):
# the stack, container and project it records, as Compose applies them
# (OLD_STACK, OLD_CONTAINER, OLD_PROJECT; empty when unset), the one read this
# run takes them from.
# Refuse one that is not a regular file (a link included), that cannot be
# read, that Compose refuses, or whose stack, container or project Compose
# would replace a '$' in (ADR 0019, amendment 5).
check_deployed_env() {
    local env="${DEPLOY_DIR}/.env" text
    if [ -L "${env}" ] || { [ -e "${env}" ] && [ ! -f "${env}" ]; }; then
        err "${env} exists and is not a regular file: remove it first."
        exit 1
    fi
    [ -f "${env}" ] || return 0
    if ! text="$(env_file_text "${env}")"; then
        err "Cannot read ${env}."
        exit 1
    fi
    env_scan "${text}"
    if [ -n "${ENV_REFUSAL}" ]; then
        err "${env}, line ${ENV_REFUSAL%%: *}: ${ENV_REFUSAL#*: }: fix or remove it."
        exit 1
    fi
    OLD_ENV=1
    env_value MONITORING_PTP_STACK
    compose_value "${ENV_VALUE}"
    OLD_STACK="${COMPOSE_VALUE}"
    env_value MONITORING_CONTAINER
    compose_value "${ENV_VALUE}"
    OLD_CONTAINER="${COMPOSE_VALUE}"
    env_value COMPOSE_PROJECT_NAME
    compose_value "${ENV_VALUE}"
    OLD_PROJECT="${COMPOSE_VALUE}"
}

# The settings the deployment compose file interpolates, kept beside it: docker
# compose reads .env from the compose file's directory, so a later `docker
# compose -f ${DEPLOY_DIR}/docker-compose.yml ...` finds the same project, names
# and stack, even without -p. $@: the deployment's compose files, in order.
write_env_file() {
    local driver port_var
    {
        echo "# Written by install-docker.sh; docker compose reads it from this directory."
        echo "COMPOSE_PROJECT_NAME=${PROJECT_NAME}"
        echo "MONITORING_IMAGE_NAME=${IMAGE_NAME}"
        echo "MONITORING_CONTAINER=${CONTAINER_NAME}"
        echo "MONITORING_PTP_STACK=${PTP_STACK}"
        if [ -n "${MONITORING_CONTROL_ADDR:-}" ]; then
            echo "MONITORING_CONTROL_ADDR=${MONITORING_CONTROL_ADDR}"
        fi
        if [ -n "${MONITORING_DATA_ADDR:-}" ]; then
            echo "MONITORING_DATA_ADDR=${MONITORING_DATA_ADDR}"
        fi
        if [ "$#" -ne 1 ] || [ "$1" != "docker-compose.yml" ]; then
            # A `docker compose` run from this directory without -f uses them all.
            echo "COMPOSE_FILE=$(IFS=:; echo "$*")"
        fi
        for driver in "${RECORDS_DRIVERS[@]}"; do
            if [ -n "${RECORDS_OVERRIDE[${driver}]:-}" ]; then
                port_var="${RECORDS_PREFIX[${driver}]}_PORT"
                echo "${port_var}=${!port_var}"
            fi
        done
    } > "${DEPLOY_DIR}/.env"
}

deploy() {
    local -a names=() files=()
    local name old_stack="" old_container="" old_project="" running="" driver override config_var compose
    mkdir -p "${DEPLOY_DIR}"
    # The stack and container of the deployment in place, as Compose runs them
    # from its .env (the manifest's defaults when unset or empty), as read
    # before any change (check_deployed_env).
    if [ "${OLD_ENV}" = "1" ]; then
        old_stack="${OLD_STACK:-container}"
        old_container="${OLD_CONTAINER}"
        old_project="${OLD_PROJECT}"
    fi
    old_container="${old_container:-${DEFAULT_CONTAINER_NAME}}"
    old_container="${old_container#/}"
    old_project="${old_project:-${DEFAULT_PROJECT_NAME}}"

    # Never two stacks (ADR 0022): Compose may start the PTP container before it
    # recreates the one that ran the stack, so that one stops first: the old
    # .env's container, also when the deployment was renamed, running or
    # restarting, and only the old project's monitoring service container by
    # that name (no one-off of docker compose run), stopped by its full ID
    # (ADR 0019, amendment 5). It stops before this deployment's files are
    # written, so that a failed stop leaves the old .env for a retry. docker
    # drops one leading '/' of a name, and its name filter is a regular
    # expression: a name docker cannot hold names no container, and a '.' of a
    # valid one is matched literally.
    if [ "${PTP_STACK}" = "ptp-container" ] && [ "${old_stack}" = "container" ] \
            && [[ "${old_container}" =~ ^[${ALNUM}][${ALNUM}_.-]+$ ]]; then
        running="$(docker ps -q --no-trunc --filter "name=^${old_container//./\\.}\$" \
            --filter "label=com.docker.compose.project=${old_project}" \
            --filter label=com.docker.compose.service=monitoring \
            --filter label=com.docker.compose.oneoff=False \
            --filter status=running --filter status=restarting)"
    fi
    if [ -n "${running}" ]; then
        log "Stopping ${old_container}, which runs the PPS/PTP stack, before the PTP container starts..."
        docker stop -t "${STOP_TIMEOUT_S}" "${running}"
    fi

    if [ "${PTP_ONLY}" != "1" ]; then
        log "Installing the deployment compose file into ${DEPLOY_DIR}..."
        cp "${SRC_DIR}/docker/docker-compose.deploy.yml" "${DEPLOY_DIR}/docker-compose.yml"
        names+=(docker-compose.yml)
        for driver in "${RECORDS_DRIVERS[@]}"; do
            override="${RECORDS_OVERRIDE[${driver}]:-}"
            [ -n "${override}" ] || continue
            config_var="${RECORDS_PREFIX[${driver}]}_CONFIG"
            log "Installing the ${RECORDS_NAME[${driver}]} override and TOML into ${DEPLOY_DIR}..."
            cp "${SRC_DIR}/docker/${override}" "${DEPLOY_DIR}/${override}"
            cp -- "${!config_var}" "${DEPLOY_DIR}/${driver}.toml"
            names+=("${override}")
        done
    fi
    if [ "${PTP_STACK}" = "ptp-container" ]; then
        log "Installing the PTP container's compose file into ${DEPLOY_DIR}..."
        cp "${SRC_DIR}/docker/${PTP_COMPOSE}" "${DEPLOY_DIR}/${PTP_COMPOSE}"
        names+=("${PTP_COMPOSE}")
    fi
    for name in "${names[@]}"; do
        files+=(-f "${DEPLOY_DIR}/${name}")
    done
    write_env_file "${names[@]}"

    # --remove-orphans: a service no longer in the files (the PTP container's,
    # after a move away from it) is removed. -t: a container an older install
    # created has no stop_grace_period; it is recreated with the same budget.
    log "Starting the service (docker compose up -d)..."
    "${COMPOSE[@]}" -p "${PROJECT_NAME}" "${files[@]}" up -d --remove-orphans -t "${STOP_TIMEOUT_S}"

    echo
    "${COMPOSE[@]}" -p "${PROJECT_NAME}" "${files[@]}" ps
    echo
    printf -v compose '%q ' "${COMPOSE[@]}" -p "${PROJECT_NAME}" "${files[@]}"
    log "Service started. Useful commands:"
    log "  ${compose}logs -f"
    log "  ${compose}down"
}

main() {
    parse_args "$@"
    check_project_name
    resolve_deploy_dir
    resolve_drivers
    resolve_records_drivers
    resolve_gpio_extra
    require_root
    check_deployed_env
    log "Starting Docker-only installation of the monitoring service."

    choose_ptp_stack
    check_deploy_outputs
    check_ptp_stack
    # Compose reads the stack from the environment before the .env: the
    # validated one, never an inherited MONITORING_PTP_STACK.
    export MONITORING_PTP_STACK="${PTP_STACK}"
    ensure_docker
    ensure_compose
    check_project
    check_container_names
    check_foreign_stack
    fetch_source
    build_image
    if [ "${#RETIRE_HOST_PTP[@]}" -gt 0 ]; then
        retire_host_ptp_units
    fi
    deploy

    log "Installation complete."
}

# Run only when executed, not when sourced (tests/test_install_docker_sh.py calls
# the functions one by one).
if [ "${BASH_SOURCE[0]:-$0}" = "$0" ]; then
    main "$@"
fi

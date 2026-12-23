#!/usr/bin/env bash
# Container entrypoint.
#
# There is no systemd in the container, so the PPS/PTP units are run here as plain
# processes (the same commands as services/*.service), then, in the `service`
# role, the TCP monitoring service is exec'd as the main process so it receives
# SIGTERM from `docker stop` (the `ptp` role runs the stack alone, below).
#
# MONITORING_PTP_STACK says where the PPS/PTP stack (pps-enable, ptp4l, phc2sys)
# runs, all of it in one place (ADR 0016): `container` (the default) runs it
# here; `host` runs none of it, the host's systemd units owning the PHC, the PPS
# and the clock; `none` runs none of it either, on a host without PPS/PTP
# (ADR 0019); `ptp-container` runs none of it, the PTP container beside this
# one running it (ADR 0022).
#
# MONITORING_ROLE says what this container is (ADR 0022): `service` (the
# default) runs the stack MONITORING_PTP_STACK says, then the TCP service;
# `ptp` is the PTP container: the whole stack, as `container` runs it, and no
# service.
set -euo pipefail

INSTALL_DIR="/opt/monitoring"
TESTPTP="${INSTALL_DIR}/bin/testptp"
PTP4L="${INSTALL_DIR}/services/ptp4l-compat.sh"
PYTHON="${INSTALL_DIR}/.venv/bin/python"
PTP_STACK="${MONITORING_PTP_STACK:-container}"
ROLE="${MONITORING_ROLE:-service}"
PTP_IFACE="${PTP_IFACE:-eth0}"
PTP_DEVICE="${PTP_DEVICE:-/dev/ptp0}"
# Bounds of the PPS re-arm below: how long to wait for ptp4l to reach SLAVE, and
# how often to ask it.
PPS_REARM_TIMEOUT="${PPS_REARM_TIMEOUT:-60}"
PPS_REARM_INTERVAL="${PPS_REARM_INTERVAL:-2}"

log() { echo "[entrypoint] $*"; }

# testptp exits 0 even when the kernel refuses its request, and says so on stderr
# alone: anything there is a failure. Its stdout is not checked (the wording of
# "okay" is upstream's).
run_testptp() {
    local errors status=0
    errors="$("${TESTPTP}" -d "${PTP_DEVICE}" "$@" 2>&1 >&3)" || status=$?
    [ -z "${errors}" ] || { echo "${errors}" >&2; status=1; }
    return "${status}"
} 3>&1

# Program the PHC pin as a periodic output and request one pulse per second.
arm_pps() {
    run_testptp -L0,2 || log "warning: testptp -L0,2 failed"
    run_testptp -p 1000000000 || log "warning: testptp -p failed"
}

# The periodic output has been observed to die silently while a node keeps
# running: PTP stays healthy (ptp4l SLAVE, sub-microsecond phc2sys offsets) but
# the PPK2 sees no pulse on D0, so every acquisition in PPS/PTP mode streams
# nothing and only logs "no pps after N samples". Re-arming the output once the
# PHC is disciplined repairs that state, so do it at every start. It runs in the
# background, before the service can have been asked for an acquisition, so the
# short gap in the pulse train it causes disturbs no measurement.
rearm_pps_when_synchronized() {
    local waited=0
    while [ "${waited}" -lt "${PPS_REARM_TIMEOUT}" ]; do
        if pmc -u -b 0 'GET PORT_DATA_SET' 2>/dev/null \
                | grep -q 'portState[[:space:]]\+SLAVE'; then
            log "ptp4l is SLAVE; re-arming PPS on ${PTP_DEVICE}"
            arm_pps
            return
        fi
        sleep "${PPS_REARM_INTERVAL}"
        waited=$((waited + PPS_REARM_INTERVAL))
    done
    log "warning: ptp4l did not reach SLAVE within ${PPS_REARM_TIMEOUT}s;" \
        "re-arming PPS anyway"
    arm_pps
}

# Supervise a long-running command: restart on exit (mirrors Restart=always).
supervise() {
    local name="$1"; shift
    while true; do
        log "starting ${name}"
        "$@" || log "${name} exited ($?); restarting in 3s"
        sleep 3
    done
}

# Start the PPS/PTP stack in the background, or nothing if the host runs it or
# there is none.
start_ptp_stack() {
    case "${PTP_STACK}" in
        container) ;;
        host)
            log "PPS/PTP stack on the host: running none of pps-enable, ptp4l, phc2sys"
            return ;;
        none)
            log "no PPS/PTP stack: running none of pps-enable, ptp4l, phc2sys"
            return ;;
        ptp-container)
            log "PPS/PTP stack in the PTP container: running none of pps-enable, ptp4l, phc2sys"
            return ;;
        *)
            log "error: MONITORING_PTP_STACK=${PTP_STACK} (expected container, host, ptp-container or none)"
            exit 1 ;;
    esac

    # 1) Enable the 1 PPS output on the PTP device (pps-enable.service equivalent).
    if [ -e "${PTP_DEVICE}" ]; then
        log "configuring PPS on ${PTP_DEVICE}"
        arm_pps
    else
        log "warning: ${PTP_DEVICE} not present; skipping PPS setup"
    fi

    # 2) ptp4l: discipline the NIC PHC to the PTP grand master (slave-only).
    supervise ptp4l "${PTP4L}" -i "${PTP_IFACE}" -m --summary_interval 3 -s \
        --tx_timestamp_timeout 10 --step_threshold=1 &

    # 3) phc2sys: discipline the system clock (CLOCK_REALTIME) to the NIC PHC.
    supervise phc2sys /usr/sbin/phc2sys -s "${PTP_IFACE}" -c CLOCK_REALTIME -O 0 \
        --step_threshold=1 -m &

    # 3 bis) Re-arm the PPS once ptp4l has locked (see rearm_pps_when_synchronized).
    if [ -e "${PTP_DEVICE}" ]; then
        rearm_pps_when_synchronized &
    fi
}

main() {
    case "${ROLE}" in
        service) ;;
        ptp)
            # The PTP container: the stack alone, whatever MONITORING_PTP_STACK
            # says; its supervisors never return.
            log "PTP container: running pps-enable, ptp4l, phc2sys, and no service"
            PTP_STACK=container
            start_ptp_stack
            wait
            return ;;
        *)
            log "error: MONITORING_ROLE=${ROLE} (expected service or ptp)"
            exit 1 ;;
    esac

    start_ptp_stack

    cd "${INSTALL_DIR}"

    # Self-test mode: run the test suite inside the container instead of the
    # service (used by the application Docker image tests, --run-docker). The
    # PPS/PTP processes started above keep running, so the rpi4 tier has
    # /dev/ptp0 and a disciplined clock. SELFTEST holds the pytest flags, e.g.
    # "--run-ppk2 --run-rpi4".
    if [ -n "${SELFTEST:-}" ]; then
        log "self-test: waiting ${SELFTEST_PTP_WAIT:-15}s for PTP to settle, then: pytest ${SELFTEST}"
        sleep "${SELFTEST_PTP_WAIT:-15}"
        exec "${PYTHON}" -m pytest ${SELFTEST}
    fi

    # 4) The TCP service is the main process (run as a module so the package
    #    imports resolve; it spawns monitor.py from this directory).
    log "starting monitoring service"
    exec "${PYTHON}" -m service.server
}

# Run only when executed, not when sourced (tests/test_entrypoint_sh.py calls the
# functions one by one).
if [ "${BASH_SOURCE[0]:-$0}" = "$0" ]; then
    main "$@"
fi

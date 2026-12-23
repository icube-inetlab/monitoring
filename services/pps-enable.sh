#!/bin/sh
# Arm the PHC's 1 PPS output, then again once ptp4l is SLAVE.
#
# An output armed before ptp4l has synchronized the PHC can stay dead without
# an error (ADR 0013 A23, A25): testptp reports success, but the PPK2 sees no
# pulse on D0. Re-arming it once ptp4l reports SLAVE repairs that, as
# docker/entrypoint.sh does for the container's stack. The first arm
# serves a node whose PTP never converges: without SLAVE within
# PPS_REARM_TIMEOUT seconds, the output is re-armed anyway.
#
# Used by services/pps-enable.service, ordered after ptp4l-client.service. A
# failed testptp fails the unit.
set -e

TESTPTP="${TESTPTP:-/opt/monitoring/bin/testptp}"
PMC="${PMC:-/usr/sbin/pmc}"
PTP_DEVICE="${PTP_DEVICE:-/dev/ptp0}"
# How long to wait for ptp4l to reach SLAVE, and how often to ask it.
PPS_REARM_TIMEOUT="${PPS_REARM_TIMEOUT:-60}"
PPS_REARM_INTERVAL="${PPS_REARM_INTERVAL:-2}"

# testptp exits 0 even when the kernel refuses its request, and says so on stderr
# alone: anything there is a failure. Its stdout is not checked (the wording of
# "okay" is upstream's).
run_testptp() {
    status=0
    errors="$("${TESTPTP}" -d "${PTP_DEVICE}" "$@" 2>&1 >&3)" || status=$?
    [ -z "${errors}" ] || { echo "${errors}" >&2; status=1; }
    return "${status}"
} 3>&1

# Program the PHC pin as a periodic output and request one pulse per second.
arm_pps() {
    run_testptp -L0,2
    run_testptp -p 1000000000
}

# True once the local ptp4l reports its port in SLAVE.
ptp4l_is_slave() {
    "${PMC}" -u -b 0 'GET PORT_DATA_SET' 2>/dev/null \
        | grep -Eq 'portState[[:space:]]+SLAVE'
}

echo "arming the PPS on ${PTP_DEVICE}"
arm_pps

waited=0
while [ "${waited}" -lt "${PPS_REARM_TIMEOUT}" ]; do
    if ptp4l_is_slave; then
        echo "ptp4l is SLAVE; re-arming the PPS on ${PTP_DEVICE}"
        arm_pps
        exit 0
    fi
    sleep "${PPS_REARM_INTERVAL}"
    waited=$((waited + PPS_REARM_INTERVAL))
done
echo "warning: ptp4l did not reach SLAVE within ${PPS_REARM_TIMEOUT}s;" \
    "re-arming the PPS anyway"
arm_pps

#!/bin/sh
# Run ptp4l with the given options, plus --ptp_minor_version=0 where ptp4l
# knows that option (ADR 0016).
#
# linuxptp 4.x (Debian 13) sends PTP 2.1 messages by default, and the CM4's
# BCM54210PE PHY returns no transmit timestamp for a 2.1 Delay_Req: ptp4l then
# loops from UNCALIBRATED to FAULTY and never reaches SLAVE. Version 0 makes it
# send PTP 2.0 again. linuxptp 3.1.1 (Debian 12, the image) sends 2.0 already
# and refuses the option as unrecognized, so it is passed only when ptp4l
# accepts it: options are parsed in order, and -v then prints the version and
# exits 0. Probed at every start, so an upgrade of linuxptp needs no reinstall.
#
# Used by services/ptp4l-client.service and docker/entrypoint.sh. exec keeps
# the PID, so systemd and the entrypoint's supervisor watch ptp4l itself.
PTP4L="${PTP4L:-/usr/sbin/ptp4l}"

if "${PTP4L}" --ptp_minor_version=0 -v >/dev/null 2>&1; then
    exec "${PTP4L}" --ptp_minor_version=0 "$@"
fi
exec "${PTP4L}" "$@"

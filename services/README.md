# The host's systemd units

The units a bare-metal host runs, which `install.sh` installs
([docs/installation.md](../docs/installation.md#installsh-bare-metal-system-wide)):

- `pps-enable.service`: arms the 1 PPS output of the NIC's PHC (`/dev/ptp0`);
- `ptp4l-client.service` and `phc2sys-client.service`: the PTP client, the
  host's PPS/PTP stack with `pps-enable` (`install.sh --ptp host`, ADR 0016);
- `monitoring-service.service`: the TCP service, with `install.sh
  --tcp-service` ([below](#the-tcp-service-on-the-host-monitoring-serviceservice)).

`install.sh` copies each unit into `/etc/systemd/system/`, then enables and
starts it. The steps below do the same by hand, from an installed
`/opt/monitoring`.

### Enable and start `pps-enable.service`
`pps-enable.sh` runs `/opt/monitoring/bin/testptp`, which `install.sh` builds
with the host stack (`BUILD_TESTPTP=1` builds it without the units):
```bash
sudo cp /opt/monitoring/services/pps-enable.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable pps-enable.service
sudo systemctl start pps-enable.service
```
`pps-enable.sh` arms the PPS, then again once `ptp4l` is SLAVE (at most 60 s
later), so the unit is ordered after `ptp4l-client.service` and `start` returns
once re-armed.

### Check status
```bash
systemctl status pps-enable.service
journalctl -u pps-enable.service -b
```

### Enable and start PTP client services (time synchronization):
These services are installed by `install.sh` and configure the board as a PTP client (slave):

- `ptp4l-client.service`: synchronizes the NIC PHC with the PTP Grand Master.
- `phc2sys-client.service`: synchronizes the system clock (CLOCK_REALTIME) with the NIC PHC.

To enable and start them manually:
```bash
sudo cp /opt/monitoring/services/ptp4l-client.service /opt/monitoring/services/phc2sys-client.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable ptp4l-client.service phc2sys-client.service
sudo systemctl start ptp4l-client.service phc2sys-client.service
```

To monitor their status and logs:
```bash
systemctl status ptp4l-client.service phc2sys-client.service
journalctl -u ptp4l-client.service -f
journalctl -u phc2sys-client.service -f
```

### The TCP service on the host (`monitoring-service.service`)
The bare-metal counterpart of the container's service (ADR 0006, ADR 0019):
`python -m service.server` in `/opt/monitoring`, as root, its endpoints in
`/etc/default/monitoring-service` (`MONITORING_CONTROL_ADDR`,
`MONITORING_DATA_ADDR`; default `0.0.0.0:9000` and `0.0.0.0:9001`). With an
Adecwatts MV2, `MONITORING_ADECWATTS_CONFIG=<the MV2's TOML>` there: without
it, an `adecwatts` start is refused (ADR 0021); with an MCP39F511N,
`MONITORING_MCP39F_CONFIG=<its TOML>` likewise (ADR 0023). `install.sh
--tcp-service` writes each from the variable of the same name (with its driver
in `DRIVERS`), and a later install without that variable keeps its line
([docs/installation.md](../docs/installation.md#drivers)); added by hand,
restart the unit. It cannot share its ports with a Docker deployment.
It does not arbitrate the `monitoring` CLI: a run started from a shell holds
the PPK2 outside the service, so a `start` answered `ok` meanwhile then fails
on the busy device (the container has the same caveat:
[docker/README.md](../docker/README.md#without-the-service)).
`install.sh --tcp-service` installs and starts it; by hand:
```bash
sudo cp /opt/monitoring/services/monitoring-service.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now monitoring-service.service
journalctl -u monitoring-service.service -f
```

To remove it:
```bash
sudo systemctl disable --now monitoring-service.service
sudo rm /etc/systemd/system/monitoring-service.service /etc/default/monitoring-service
sudo systemctl daemon-reload
```

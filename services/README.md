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

### The PPS/PTP stack
`ptp4l-client.service` synchronizes the NIC's PHC with the PTP grandmaster and
`phc2sys-client.service` the system clock with the PHC. Start them first:
`pps-enable.sh` arms the PPS, then again once `ptp4l` is SLAVE (at most 60 s
later), and its `start` returns once re-armed. It fails if the kernel refuses
the PPS, with the reason in its journal. It runs
`/opt/monitoring/bin/testptp`, which `install.sh` builds with the host stack
(`BUILD_TESTPTP=1` builds it without the units).
```bash
cd /opt/monitoring/services
sudo cp ptp4l-client.service phc2sys-client.service pps-enable.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ptp4l-client.service phc2sys-client.service
sudo systemctl enable --now pps-enable.service
systemctl status ptp4l-client.service phc2sys-client.service pps-enable.service
journalctl -b -u ptp4l-client.service -u phc2sys-client.service -u pps-enable.service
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

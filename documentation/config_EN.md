## PTP Configuration (linuxptp)

All services run as daemons managed by systemd.  
Replace `eth0` with the actual name of your network interface if needed (`ip -br l`).

---

### 1) PTP Grand Master Configuration (Raspberry Pi 5)

0. Install linuxptp
```bash
sudo apt update
sudo apt install -y linuxptp
```

1. Synchronize the Grand Master system clock (CLOCK_REALTIME) via NTP (systemd-timesyncd)
```bash
sudo apt install -y systemd-timesyncd
sudo timedatectl set-ntp true
```

Edit `/etc/systemd/timesyncd.conf`:
```ini
[Time]
NTP=ntp.u-strasbg.fr
```

Restart and check:
```bash
sudo systemctl restart systemd-timesyncd.service
sudo timedatectl timesync-status
```

2. Synchronize the network card hardware clock (PHC) from the system clock (GM)
Create `/etc/systemd/system/phc2sys-grandmaster.service`:
```ini
[Unit]
Description=Synchronize PHC with system clock (Grand Master)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# Source = CLOCK_REALTIME (system), Target = interface PHC (eth0)
# -O 0: no offset, --step_threshold=0.5: allow a step up to 0.5 s
ExecStart=/usr/sbin/phc2sys -s CLOCK_REALTIME -c eth0 -O 0 --step_threshold=0.5
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

3. Reduce NIC driver latency (coalesce)
On Raspberry Pi 5, the Ethernet driver aggregates packets every 49 µs by default. We reduce this to the minimum (4 µs).
Create `/etc/systemd/system/ptp_nic_coalesce.service`:
```ini
[Unit]
Description=Reduce network card latency (minimum latency)
Requires=network.target
After=network.target

[Service]
Type=oneshot
ExecStart=/usr/sbin/ethtool -C eth0 tx-usecs 4 rx-usecs 4

[Install]
WantedBy=multi-user.target
```
Check after boot:
```bash
sudo ethtool -c eth0
```

4. Serve the PHC on the network (ptp4l in Grand Master mode)
Create `/etc/linuxptp/ptp-gm.conf`:
```ini
[global]
# More verbose logging
verbose               1

# Use hardware timestamping (much more accurate than software)
time_stamping         hardware

# Domain number (similar to a PTP VLAN). Uncomment if needed.
#domainNumber          0

# Force this node to remain Master (never switch to Slave)
masterOnly            1

# BMCA priorities (the lower the value, the higher the priority)
priority1             128

# Clock class: 248 (not traceable, the default) for a GM fed by NTP as here;
# 6 for a GNSS reference
# Class table: https://documentation.nokia.com/srlinux/24-10/books/network-synchronization/ieee-1588-ptp.html
clockClass            248

# Advertised time source: 0xA0 = internal oscillator (the default) for a GM
# fed by NTP as here; 0x20 for a GNSS reference
# Ref. https://support.spirent.com/csc30/s/article/FAQ14011
timeSource            0xA0

# Announced UTC offset: 0, because phc2sys -O 0 (step 2) puts UTC, not TAI,
# in the PHC; a client that applies the announced offset (phc2sys -w without
# -O) then reads UTC, as the -O 0 clients below do
utc_offset            0

# Periodic logging (every 2^s seconds)
# In this example summary_interval=1, so log every 2^1 seconds
# You can also use the -m option
#summary_interval      1
#logfile               /var/log/ptp4l.log
```

Create `/etc/systemd/system/ptp4l-grandmaster.service`:
```ini
[Unit]
Description=Precision Time Protocol (PTP) - Grand Master
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# -f: config file, -i: interface
ExecStart=/usr/sbin/ptp4l -f /etc/linuxptp/ptp-gm.conf -i eth0
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

5. Enable/start the daemons
```bash
sudo systemctl daemon-reload
sudo systemctl enable ptp_nic_coalesce.service
sudo systemctl enable phc2sys-grandmaster.service
sudo systemctl enable ptp4l-grandmaster.service

sudo systemctl start phc2sys-grandmaster.service
sudo systemctl start ptp4l-grandmaster.service
sudo systemctl start ptp_nic_coalesce.service
```

Useful checks:
```bash
# Interface timestamping capabilities
ethtool -T eth0

# Follow ptp4l GM logs
journalctl -u ptp4l-grandmaster.service -f

# Follow phc2sys GM logs
journalctl -u phc2sys-grandmaster.service -f
```

---

### 2) PTP Client Configuration (Raspberry Pi CM4 or CM5 on an IO board)

The client outputs the PPS, so it must be a CM4 or a CM5: a Raspberry Pi 4B,
400, 5 or 500 has no PPS output pin ([installation](../docs/installation.md)).
`install.sh` installs these units from [`services/`](../services/); the steps
below set them up by hand.

0. Install linuxptp and disable NTP (the system time will be slaved to the PHC)
```bash
sudo apt update
sudo apt install -y linuxptp
sudo timedatectl set-ntp false
```

1. Synchronize the client PHC with the Grand Master (ptp4l in Slave mode)
Create `/etc/systemd/system/ptp4l-client.service`:
```ini
[Unit]
Description=Precision Time Protocol (PTP) - Client (Slave)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# -s: slaveOnly
# --summary_interval 3: summary every 2^3=8 s
# --tx_timestamp_timeout 10: timeout in ms
# --step_threshold=1: allow a step from 1 s
# --ptp_minor_version=0: send PTP 2.0 messages. Required with linuxptp 4.x
#   (Debian 13): with its default, 2.1, the CM4's PHY returns no transmit
#   timestamp and ptp4l never reaches SLAVE. linuxptp 3.x (Debian 12) refuses
#   the option: remove it there (services/ptp4l-compat.sh chooses at each start)
ExecStart=/usr/sbin/ptp4l --ptp_minor_version=0 -i eth0 -m --summary_interval 3 -s --tx_timestamp_timeout 10 --step_threshold=1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```
Monitor:
```bash
journalctl -u ptp4l-client.service -f
```

2. Slave the client system clock (CLOCK_REALTIME) to its PHC
Create `/etc/systemd/system/phc2sys-client.service`:
```ini
[Unit]
Description=Synchronize system clock with PHC (Client)
After=ptp4l-client.service
Requires=ptp4l-client.service

[Service]
Type=simple
# Source = PHC (eth0), Target = CLOCK_REALTIME (system)
# -m: log to stdout
ExecStart=/usr/sbin/phc2sys -s eth0 -c CLOCK_REALTIME -O 0 --step_threshold=1 -m
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```
Monitor:
```bash
journalctl -u phc2sys-client.service -f
```

3. Enable/start the daemons
```bash
sudo systemctl daemon-reload
sudo systemctl enable ptp4l-client.service phc2sys-client.service
sudo systemctl start  ptp4l-client.service phc2sys-client.service
```

---

### Notes and Best Practices

- Stability of the GM time source: in production, prefer GNSS/GPS over NTP (avoids abrupt adjustments).
- `domainNumber`: isolate your PTP islands if multiple GMs coexist.
- Check that the interface supports hardware timestamping (`time_stamping hardware`).

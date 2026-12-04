## Configuration PTP (linuxptp)

Tous les services tournent en tant que démons gérés par systemd.  
Remplacer eth0 par le nom réel de votre interface réseau si nécessaire (ip -br l).

---

### 1) Configuration du Grand Master PTP (Raspberry Pi 5)

0. Installer linuxptp
```bash
sudo apt update
sudo apt install -y linuxptp
```

1. Synchroniser l’horloge système du GM (CLOCK_REALTIME) via NTP (systemd-timesyncd)
```bash
sudo apt install -y systemd-timesyncd
sudo timedatectl set-ntp true
```

Éditer /etc/systemd/timesyncd.conf
```ini
[Time]
NTP=ntp.u-strasbg.fr
```

Redémarrer et vérifier
```bash
sudo systemctl restart systemd-timesyncd.service
sudo timedatectl timesync-status
```

2. Synchroniser l’horloge matérielle de la carte réseau (PHC) depuis l’horloge système (GM)
Créer /etc/systemd/system/phc2sys-grandmaster.service
```ini
[Unit]
Description=Synchronise la PHC avec horloge système (Grand Master)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# Source = CLOCK_REALTIME (système), Cible = PHC de l'interface (eth0)
# -O 0 : sans offset, --step_threshold=0.5 : autoriser un step jusqu’à 0,5 s
ExecStart=/usr/sbin/phc2sys -s CLOCK_REALTIME -c eth0 -O 0 --step_threshold=0.5
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

3. Réduire la latence du driver NIC (coalesce)
Sur Raspberry Pi 5, le driver Ethernet agrège les paquets toutes les 49 µs par défaut. On réduit au minimum (4 µs).
Créer /etc/systemd/system/ptp_nic_coalesce.service
```ini
[Unit]
Description=Réduction latence de la carte réseau (latence min)
Requires=network.target
After=network.target

[Service]
Type=oneshot
ExecStart=/usr/sbin/ethtool -C eth0 tx-usecs 4 rx-usecs 4

[Install]
WantedBy=multi-user.target
```
Vérifier après démarrage:
```bash
sudo ethtool -c eth0
```

4. Servir la PHC sur le réseau (ptp4l en mode Grand Master)
Créer /etc/linuxptp/ptp-gm.conf
```ini
[global]
# Journalisation plus verbeuse
verbose               1

# Utiliser le timestamping matériel (bien plus précis que logiciel)
time_stamping         hardware

# Numéro de domaine (analogue à un VLAN PTP). Décommentez si nécessaire.
#domainNumber          0

# Forcer ce nœud à rester Master (ne pas basculer en Slave)
masterOnly            1

# Priorités du BMCA (plus la valeur est basse, plus la priorité est forte)
priority1             128

# Classe d'horloge : 248 (non traçable, la valeur par défaut) pour un GM
# alimenté par NTP comme ici ; 6 pour une référence GNSS
# Tableau des classes: https://documentation.nokia.com/srlinux/24-10/books/network-synchronization/ieee-1588-ptp.html
clockClass            248

# Source de temps annoncée : 0xA0 = oscillateur interne (la valeur par
# défaut) pour un GM alimenté par NTP comme ici ; 0x20 pour une référence GNSS
# Réf. https://support.spirent.com/csc30/s/article/FAQ14011
timeSource            0xA0

# Décalage UTC annoncé : 0, car phc2sys -O 0 (étape 2) met l'UTC, et non le
# TAI, dans la PHC ; un client qui applique le décalage annoncé (phc2sys -w
# sans -O) lit alors l'UTC, comme les clients -O 0 ci-dessous
utc_offset            0

# Journalisation périodique (toutes les 2^s secondes)
# Dans l'exemple summary_interval=1, donc log toutes les 2^1 secondes
# Possibilité d'utiliser l'option -m
#summary_interval      1
#logfile               /var/log/ptp4l.log
```

Créer /etc/systemd/system/ptp4l-grandmaster.service
```ini
[Unit]
Description=Precision Time Protocol (PTP) - Grand Master
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# -f: fichier de config, -i: interface
ExecStart=/usr/sbin/ptp4l -f /etc/linuxptp/ptp-gm.conf -i eth0
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

5. Activer/démarrer les démons
```bash
sudo systemctl daemon-reload
sudo systemctl enable ptp_nic_coalesce.service
sudo systemctl enable phc2sys-grandmaster.service
sudo systemctl enable ptp4l-grandmaster.service

sudo systemctl start phc2sys-grandmaster.service
sudo systemctl start ptp4l-grandmaster.service
sudo systemctl start ptp_nic_coalesce.service
```

Vérifications utiles
```bash
# Capacités timestamping de l’interface
ethtool -T eth0

# Suivre les logs ptp4l GM
journalctl -u ptp4l-grandmaster.service -f

# Suivre les logs phc2sys GM
journalctl -u phc2sys-grandmaster.service -f
```

---

### 2) Configuration des clients PTP (Raspberry Pi CM4 ou CM5 sur une carte IO)

Le client produit le PPS : ce doit donc être un CM4 ou un CM5. Un Raspberry
Pi 4B, 400, 5 ou 500 n'a pas de broche de sortie PPS
([installation](../docs/installation.md)). `install.sh` installe ces unités
depuis [`services/`](../services/) ; les étapes ci-dessous les mettent en place
à la main.

0. Installer linuxptp et désactiver NTP (le temps système sera asservi à la PHC)
```bash
sudo apt update
sudo apt install -y linuxptp
sudo timedatectl set-ntp false
```

1. Synchroniser la PHC du client sur le Grand Master (ptp4l en mode Slave)
Créer /etc/systemd/system/ptp4l-client.service
```ini
[Unit]
Description=Precision Time Protocol (PTP) - Client (Slave)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
# -s : slaveOnly
# --summary_interval 3 : résumé toutes les 2^3=8 s
# --tx_timestamp_timeout 10 : timeout en ms
# --step_threshold=1 : autoriser un step à partir de 1 s
# --ptp_minor_version=0 : envoyer des messages PTP 2.0. Requis avec linuxptp
#   4.x (Debian 13) : avec sa valeur par défaut, 2.1, le PHY du CM4 ne renvoie
#   pas d'horodatage d'émission et ptp4l n'atteint jamais SLAVE. linuxptp 3.x
#   (Debian 12) refuse l'option : l'y retirer (services/ptp4l-compat.sh choisit
#   à chaque démarrage)
ExecStart=/usr/sbin/ptp4l --ptp_minor_version=0 -i eth0 -m --summary_interval 3 -s --tx_timestamp_timeout 10 --step_threshold=1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```
Suivi:
```bash
journalctl -u ptp4l-client.service -f
```

2. Asservir l’horloge système (CLOCK_REALTIME) du client à sa PHC
Créer /etc/systemd/system/phc2sys-client.service
```ini
[Unit]
Description=Synchronise horloge système avec la PHC (Client)
After=ptp4l-client.service
Requires=ptp4l-client.service

[Service]
Type=simple
# Source = PHC (eth0), Cible = CLOCK_REALTIME (système)
# -m : log sur stdout
ExecStart=/usr/sbin/phc2sys -s eth0 -c CLOCK_REALTIME -O 0 --step_threshold=1 -m
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```
Suivi:
```bash
journalctl -u phc2sys-client.service -f
```

3. Activer/démarrer les démons
```bash
sudo systemctl daemon-reload
sudo systemctl enable ptp4l-client.service phc2sys-client.service
sudo systemctl start  ptp4l-client.service phc2sys-client.service
```

---

### Notes et bonnes pratiques

- Stabilité de la source de temps GM : préférer GNSS/GPS à NTP en production (évite les réajustements brusques).
- domainNumber: isolez vos îlots PTP si plusieurs GM coexistent.
- Vérifiez que l’interface supporte le timestamping matériel (time_stamping hardware).
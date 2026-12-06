# Dispositif de Monitoring Énergétique pour Objets Connectés

> **À propos de ce document.** Ce rapport a été rédigé à l'origine pendant le
> développement de la première version du logiciel, qui ne pilotait que le
> PPK2, pour présenter l'architecture d'horodatage et le protocole de
> validation expérimentale de cette version. Il est depuis tenu à jour avec
> l'architecture actuelle (pilotes multiples, service TCP, installation), mais
> reste centré sur la validation et sur la justification des choix techniques.
> La documentation de référence du logiciel (installation, utilisation,
> protocole du service) se trouve dans le [README](../README.md) et le
> répertoire [docs/](../docs/), en anglais.

## Table des matières
1. [Contexte](#1-contexte)
2. [Solutions envisagées](#2-solutions-envisagées)
3. [Solution retenue : Nordic PPK2](#3-solution-retenue--nordic-ppk2)
4. [Architecture logicielle](#4-architecture-logicielle)
5. [Horodatage synchronisé des mesures](#5-horodatage-synchronisé-des-mesures)
6. [Choix du SBC utilisé comme BMC](#6-choix-du-sbc-utilisé-comme-bmc)
7. [Logiciel de monitoring](#7-logiciel-de-monitoring)
8. [Validation expérimentale en mode ampèremètre](#8-validation-expérimentale-en-mode-ampèremètre)
9. [Validation expérimentale en mode source](#9-validation-expérimentale-en-mode-source)
10. [Résultats et perspectives](#10-résultats-et-perspectives)
11. [Glossaire technique](#11-glossaire-technique)

## 1. Contexte

Ce projet vise à développer un dispositif permettant de monitorer finement la consommation énergétique d'objets connectés. Plusieurs solutions ont été examinées en prenant en compte les contraintes de :
- **Coût** : Solution économiquement viable
- **Encombrement** : Faible impact sur l'installation existante  
- **Compatibilité** : Support de différentes architectures d'objets connectés
- **Précision temporelle** : Horodatage précis des mesures pour leur exploitation ultérieure

### 1.1 Contraintes spécifiques

Une contrainte importante intégrée dans notre approche est la **modularité du système**. En effet, différentes architectures sont utilisées au sein des objets connectés présents sur le site de Strasbourg :
- M3
- A8  
- Zigduino
- LoPy 4/ESP32
- OpenMote B

Ces objets sont réservables en ligne avec possibilité de téléverser du code personnalisé. Chaque objet est couplé à un **appareil d'administration**  - généralement un SBC (Single-board computer) de type Raspberry Pi - qui assure :
- La gestion de l'objet
- Les mises à jour
- Le téléversement de code
- La remontée d'informations vers les serveurs
- Le monitoring (en utilisant éventuellement un matériel dédié externe)

### 1.2 Nomenclature
Dans la suite du document, nous utiliserons la terminologie suivante :

- **OpenNode** : appareil embarqué auquel l'utilisateur peut accéder pour reprogrammer le firmware
- **Gateway/BMC (Baseboard Management Controller)** : appareil d'administration permettant d'accéder à distance à l'OpenNode et au ControlNode
- **ControlNode** : appareil d'administration permettant de surveiller l'OpenNode, pouvant faire partie du matériel BMC ou être un matériel dédié externe


### 1.3 Approche non-invasive

Il est primordial de préserver cette topologie **OpenNode-BMC-ControlNode** en restant le moins invasif possible. Notre approche consiste donc à :
- **Ne pas modifier** les objets connectés eux-mêmes
- **Ajouter au BMC** la capacité de monitoring énergétique

## 2. Solutions envisagées

Nous nous sommes naturellement orientés vers des solutions commerciales "sur étagère" qui pourraient remplir notre cahier des charges. Plusieurs solutions ont été évaluées lors d'une étude préliminaire :

| Solution | Type | Avantages | Inconvénients |
|----------|------|-----------|---------------|
| [Nordic Power Profiler Kit II](https://www.nordicsemi.com/Products/Development-hardware/Power-Profiler-Kit-2) | Kit de profilage | Faible coût, polyvalent | Précision, firmware propriétaire |
| [Red Pitaya](https://redpitaya.readthedocs.io/en/latest/intro.html) | Oscilloscope USB | Haute précision | Coût élevé |
| [PicoScope](https://www.picotech.com/products/oscilloscope) | Oscilloscope USB | Précision | Coût |
| [µCurrent GOLD](https://www.eevblog.com/projects/ucurrent/) | Amplificateur de courant | Très haute précision | Nécessite oscilloscope |
| [RocketLogger](https://rocketlogger.ethz.ch/) | Enregistreur | Autonome | Disponibilité limitée |
| [Joulescope](https://www.joulescope.com/) | Analyseur de puissance | Précision, interface | Coût élevé |
| [Libera Current Meter](https://redpitaya.com/product/libera-current-meter/) | Compteur de courant | Précision | Coût |
| [Otii Arc](https://www.qoitech.com/otii-arc-pro/) | Kit de profilage | Pas de *burden voltage* | Coût, échantillonnage |

> **Note :** Aucune de ces solutions ne permet nativement un horodatage précis des mesures.

## 3. Solution retenue : Nordic PPK2

La solution retenue pour la conception du prototype repose sur l'utilisation du **Power Profiler Kit II (PPK2)** de Nordic. Il s'agit d'une carte USB basée sur le SoC nRF52840.

### 3.1 Principe de fonctionnement

Le PPK2 utilise un convertisseur analogique-numérique (ADC) pour mesurer une chute de tension aux bornes de résistances de shunt. À partir de ces valeurs, il calcule le **courant**. Le PPK2 dispose de cinq plages de mesure différentes, gérées par un circuit de commutation automatique. 

> **Note :** La reprogrammation de ce circuit et le choix de la plage de mesure ne sont **pas accessibles à l'utilisateur**.

### 3.2 Caractéristiques techniques

- **Modes** : Ampèremètre et source
- **Tension d'alimentation VCC** : 0,8 V à 5,0 V (mode source)
- **Plage de mesure** : 100 nA à 1 A
  - Plage 1 : 100 nA – 50 µA    
  - Plage 2 : 50 µA – 500 µA    
  - Plage 3 : 500 µA – 5 mA   
  - Plage 4 : 5 mA – 50 mA    
  - Plage 5 : 50 mA – 1000 mA       
- **Résolution** : 100 nA à 1 mA (selon la plage de mesure)
- **Vitesse d'échantillonnage** : 100 kS/s
- **Commutation automatique** : 5 plages de courant distinctes
- **Analyseur logique** : 8 entrées numériques

### 3.3 Justification du choix

Notre choix s'est porté sur cette carte pour plusieurs raisons clés :

1. **Coût attractif** : Faible coût par rapport aux autres solutions
2. **Performances adaptées** : Taux d'échantillonnage et précision suffisants
3. **Encombrement réduit** : Faible impact sur l'installation
4. **Autonomie** : Utilisation facile en USB sur SBC de type Raspberry Pi
5. **Modularité** : Agit comme un capteur (**ControlNode**) ajouté au **BMC**
6. **Interface standardisée** : Transmission via USB CDC-ACM (Communications Device Class - Abstract Control Model)
7. **Mode source** : Fourniture d'alimentation "propre" pour réduire le bruit de mesure

### 3.4 Diagramme
Voir le diagramme bloc du PPK2 dans la documentation de Nordic Semiconductor : [Nordic PPK2 block diagram](https://docs.nordicsemi.com/bundle/ug_ppk2/page/UG/ppk/ppk_block_diagram.html)

## 4. Architecture logicielle

### 4.1 Limitations du logiciel Nordic

Le logiciel fourni par Nordic ([nRF Connect](https://www.nordicsemi.com/Products/Development-tools/nRF-Connect-for-Desktop) / [Power Profiler app](https://github.com/NordicSemiconductor/pc-nrfconnect-ppk)) présente plusieurs limitations pour notre usage :
- **Horodatage imprécis** : Basé sur la date d'arrivée sur la machine
- **Dépendance à la charge système** : Affecté par la charge CPU et USB
- **Pas d'automatisation** : Interface graphique non adaptée au déploiement automatisé

### 4.2 Développement d'une solution custom

#### 4.2.1 Base de développement

La communication avec le PPK2 utilise CDC-ACM via la liaison USB. Nous nous sommes basés sur l'API open-source non officielle [ppk2-api-python](https://github.com/IRNAS/ppk2-api-python) développée par la communauté.

#### 4.2.2 Optimisations apportées

**1. Optimisation de la lecture série**
- Vidage du buffer avant lecture
- Optimisation du nombre d'octets lus par opération
- Réduction des pertes de mesure (en pratique ~0% de perte)

**2. Architecture multiprocessing**
- Processus dédié à l'acquisition des données
- Possibilité d'isolation sur un cœur CPU spécifique
- Élimination des goulots d'étranglement liés à la charge système
- La communication entre le processus d'acquisition et le processus de calcul (recalage, horodatage, moyennes, récupération des erreurs, etc.) est réalisée via des files (Queues) du module Python multiprocessing ([multiprocessing.Queue](https://docs.python.org/3/library/multiprocessing.html#multiprocessing.Queue))
    - cette communication est donc gérée au niveau système par des tubes

> **Note** : Les auteurs de la librairie originale ont proposé une version multithread qui ne résout pas le problème de perte de données en cas de charge CPU élevée, entraînant des lectures trop lentes. Notre implémentation, basée sur multiprocessing, isole complètement l'acquisition et résout ce problème, avec une moyenne de 100 000 échantillons par seconde, correspondant aux capacités d'échantillonnage du PPK2.

## 5. Horodatage synchronisé des mesures


### 5.1 Objectifs scientifiques

Un aspect critique du projet est la capacité à comparer les mesures de différents objets connectés d'un même réseau, afin de superposer leurs courbes de consommation.
- **Analyse énergétique fine** : Caractérisation des patterns de consommation
- **Corrélation réseau** : Identification des pics liés aux communications
- **Optimisation des protocoles** : Données pour l'amélioration des protocoles IoT
- **Validation expérimentale** : Support pour la recherche en réseaux de capteurs

### 5.2 Problématique de l'horodatage distribué

Plusieurs défis techniques :
- **Latence USB** : Variable selon la charge système
- **Jitter système** : Variations dues au scheduling OS
- **Dérive d'horloge** : Différences entre **BMC**
- **Synchronisation réseau** : Cohérence temporelle multi-sites

### 5.3 Limitations de l'horodatage classique

Par défaut, le PPK2 ne date pas les mesures. Le logiciel Nordic date les échantillons à leur réception sur la machine. Cette approche est inadéquate car :
1. **Incompatibilité** avec notre architecture autonome
2. **Imprécision** due aux latences USB variables
3. **Dépendance** à la charge système, qualité du câble USB, etc.

### 5.4 Architecture d'horodatage développée
#### 5.4.1 Gateway/BMC
Il assure les fonctions suivantes :
  - Synchronisation PTP slave
  - Génération des signaux temporels
  - Acquisition et traitement des données
  - Interface avec l'objet connecté (**OpenNode**)

#### 5.4.2 Principe général

Notre solution utilise l'horloge du **BMC** pour horodater précisément les mesures selon le processus suivant :

| Événement/localisation | Détail | 
|--|--|
| **Synchronisation temporelle** <br> (BMC) | **1. Synchronisation PTP (Precision Time Protocol, IEEE 1588)** <ul><li>Étape 1 : Synchronisation de l'horloge matérielle PHC (PTP Hardware Clock) intégrée dans la NIC<ul><li> Nécessite un PTP Grand Master (GM) </li><li> Utilise des commutateurs réseau compatibles PTP </li></ul><li> Étape 2 : Synchronisation de l'horloge système (`CLOCK_REALTIME`) depuis la PHC </ul>|
| **Signalisation temporelle** <br> (BMC → PPK2) | **2. Signal PPS (Pulse Per Second)** <ul><li>Émis par la PHC vers la voie numérique D0 du PPK2</li><li> Latence très faible (quelques nano à dizaines de nanosecondes)</li><li>Indépendant de la charge du BMC</li></ul>**3. Transmission du temps UNIX**<ul><li>Sérialisation du temps UNIX (`CLOCK_REALTIME`) type RS-232 : 32 bits de données + parité + stop bit</li><li>Transmission via GPIO vers voie numérique D1 du PPK2</li><li>Vitesse : 110 bauds, choix d'une vitesse lente puisque nous disposons d'une seconde entière pour transférer 35 bits (start, stop, data, parity)</li></ul>|
| **Acquisition des mesures** <br> (PPK2) | **4. Acquisition sur le PPK2** <ul><li> Mesures de courant sur la voie analogique</li><li> Acquisition simultanée des signaux numériques sur les voies D0 et D1</li></ul>|
| **Reconstruction temporelle** <br> (PPK2 → BMC) | **5. Traitement des données**<ul><li>Réception des données échantillonnées (voies numériques et analogique) via USB ACM-CDC sur processus dédié</li><li>Horodatage sur processus séparé basé sur :<ul><li>100 000 échantillons/seconde (fluctuations ±2 échantillons observées, corrigé logiciellement si besoin)</li><li>Détection du début de seconde via signal PPS encodé dans les données provenant de la voie D0</li><li>Désérialisation du temps UNIX encodé dans les données provenant de la voie D1</li><li>Horodatage des 100 000 échantillons lus sur une seconde</li><li>Précision théorique finale : **±10 µs**</li></ul></li></ul>|

#### 5.4.3 Schéma d'architecture (en mode source)
<div style="text-align: center;">
<img src="pics/architecture_base.png" alt="architecture de base" width="700"/>
</div>

#### 5.4.4 Sérialisation du temps UNIX - Émission
**Exemple de capture du temps UNIX sérialisé sur un GPIO du BMC :**
<table>
  <tr>
    <td align="center"><img src="pics/serialized_unix_time.png" alt="sérialisation du temps" width="400"/></td>
    <td align="center"><img src="pics/serialized_unix_time_2.png" alt="sérialisation du temps" width="400"/></td>
  </tr>
</table>

#### 5.4.5 Temps UNIX et PPS - Réception
**Exemple d'acquisition du temps UNIX et du PPS sur les voies D0 et D1 du PPK2 en utilisant [Power Profiler app](https://github.com/NordicSemiconductor/pc-nrfconnect-ppk) :**
- Le PPK2 est utilisé en mode ampèremètre
- Le circuit mesuré est alimenté par un GBF fournissant une tension carrée alimentant une LED en série avec une résistance
- Le signal PPS étant très bref, il n'est visible que sur la capture d'écran fortement zoomée
<table>
  <tr>
    <td align="center"><img src="pics/ppk-20250723T160651.png" alt="acquisition PPK2" width="400"/></td>
    <td align="center"><img src="pics/ppk-20250723T160304.png" alt="acquisition PPK2" width="400"/></td>
    <td align="center"><img src="pics/ppk-20250723T160558.png" alt="acquisition PPK2" width="400"/></td>
  </tr>
</table>

## 6. Choix du SBC utilisé comme BMC
Pour le choix du SBC servant de Gateway/BMC, nous avons trois contraintes principales :
1) Présence d'une NIC intégrant une puce PHY compatible PTP (ou possibilité d'ajouter une NIC compatible PTP)
2) Possibilité de récupérer le signal PPS depuis la PHY de manière non invasive (idéalement depuis un GPIO)
3) Maintenir un faible coût

### 6.1 NIC intégrant une puce PHY compatible PTP
Dans le but de maintenir un faible coût, il a été décidé de s'orienter exclusivement vers des SBC dotés d'une puce PHY compatible PTP [IEEE 1588](https://standards.ieee.org/ieee/1588/4355/).


| SBC | PHY | Avantages | Inconvénients |
|----------|--|---------|---------------|
| [Raspberry Pi 5 ](https://www.raspberrypi.com/products/raspberry-pi-5/) | [Broadcom BCM54210](https://www.broadcom.com/products/ethernet-connectivity/phy-and-poe/copper/gigabit/bcm54210) | Faible coût, performance CPU | Pas de GPIO utilisable comme sortie PPS (SYNC_OUT) |
|[Compute Module 5](https://www.raspberrypi.com/products/compute-module-5/) + [CM5 IO board](https://www.raspberrypi.com/products/compute-module-5-io-board/) | [Broadcom BCM54210](https://www.broadcom.com/products/ethernet-connectivity/phy-and-poe/copper/gigabit/bcm54210) | Performance CPU, présence d'une broche SYNC_OUT | Encombrement, surcoût de l'IO board |
|[Compute Module 4](https://www.raspberrypi.com/products/compute-module-4/) + [CM4 IO board](https://www.raspberrypi.com/products/compute-module-4-io-board/) | [Broadcom BCM54210](https://www.broadcom.com/products/ethernet-connectivity/phy-and-poe/copper/gigabit/bcm54210) | Performance CPU, présence d'une broche SYNC_OUT | Encombrement, surcoût de l'IO board |

Ces trois solutions ont été testées en utilisant [Linux PTP](https://linuxptp.nwtime.org/) et ont toutes permis d'atteindre une synchronisation des horloges PHC largement suffisante pour notre application (avec des écarts de ± 30 ns). Les tests ont été effectués dans un réseau local en utilisant un commutateur *PTP transparent* : [MikroTik CRS326-24G-2S+](https://mikrotik.com/product/CRS326-24G-2SplusRM) qui permet "d'effacer" le temps de commutation au niveau de la couche physique.


**Compatibilité PTP hardware sur CM4, CM5, RPI5 :**
```
$ ethtool -T eth0
Time stamping parameters for eth0:
Capabilities:
	hardware-transmit
	software-transmit
	hardware-receive
	software-receive
	software-system-clock
	hardware-raw-clock
PTP Hardware Clock: 0
Hardware Transmit Timestamp Modes:
	off
	on
	onestep-sync
Hardware Receive Filter Modes:
	none
	all
```
**Extrait logs de synchronisation PTP :**

```
août 25 12:02:36 rpi4B-1 ptp4l[570]: [395.808] rms   11 max   16 freq  -1450 +/-   7 delay  3785 +/-   0
août 25 12:02:44 rpi4B-1 ptp4l[570]: [403.808] rms   20 max   33 freq  -1447 +/-  19 delay  3787 +/-   1
août 25 12:02:52 rpi4B-1 ptp4l[570]: [411.808] rms   29 max   38 freq  -1447 +/-  26 delay  3785 +/-   1
```

Les logs montrent une synchronisation stable de la PHC avec un RMS généralement inférieur à 30 ns et un délai **constant** autour de 3,8 µs.

**Captures d'écran RouterOS (MikroTik) :**
<div style="text-align: center;"> <img src="pics/Mikrotik-PTP-8ns.png" alt="interface Switch PTP" width="700"/> </div> 

<div style="text-align: center;"> <img src="pics/Mikrotik-PTP-10ns.png" alt="interface Switch PTP" width="700"/> </div> 
L'offset au niveau du commutateur reste également sous les 30 ns entre le switch et le GM (ici machine rpi5).

#### 6.1.1 Configuration PTP Grand Master et Clients

Nous avons consigné les différentes manipulations à effectuer pour configurer PTP en utilisant des daemons [systemd](https://man7.org/linux/man-pages/man1/systemd.1.html) dans un document séparé. Le fichier [config_FR.md](config_FR.md) résume les étapes de configuration à suivre côté GM et côté slave. De manière schématique :
  - [phc2sys](https://linuxptp.nwtime.org/documentation/phc2sys/) est utilisé pour : 
    - Synchroniser la PHC du GM depuis une source de temps fiable
    - Synchroniser les horloges systèmes (`CLOCK_REALTIME`) des clients depuis leur PHC
  - [ptp4l](https://linuxptp.nwtime.org/documentation/ptp4l/) est utilisé pour :
    - Propager la PHC du GM dans le réseau
    - Synchroniser les PHC des clients depuis le réseau


> **Note : Considérations importantes pour la stabilité temporelle**
>
>Le Grand Master doit lui-même être synchronisé avec une horloge de référence stable. Dans notre configuration d'exemple, la source de temps du GM utilise `ntp.u-strasbg.fr`. La synchronisation NTP du Grand Master présente une limitation importante :
>1. **Impact sur l'horloge système** : Les ajustements NTP modifient `CLOCK_REALTIME` sur le GM
>2. **Propagation vers la PHC** : Ces changements affectent directement la PHC du GM
>3. **Répercussion PTP** : Les modifications sont transmises via PTP aux clients
>4. **Désynchronisation des clients** : Chaque client réagit avec une vitesse différente, créant des décalages entre eux
>
>Pour éviter ces fluctuations, lors des tests nous avons opté pour l'utilisation de la **RTC (Real-Time Clock)** du GM comme source d'initialisation de la PHC, contournant ainsi les variations induites par NTP.
>
>**Pour une mise en production**, il est recommandé d'utiliser une **source de temps plus stable** telle qu'un **récepteur GPS** pour alimenter directement le Grand Master.


### 6.2 Émission PPS
Parmi les trois SBC considérés, seuls deux d'entre eux possèdent une broche permettant d'émettre le signal PPS (`SYNC_OUT`). Nous avons donc comparé deux approches :

1) Émission d'un signal PPS de manière logicielle sur un GPIO en utilisant une librairie bas niveau
2) Présence d'une broche `SYNC_OUT`, émission du signal PPS par la PHY

#### 6.2.1 PPS logiciel
Pour émettre un signal PPS de manière fiable, il est indispensable que le code soit de plus bas niveau possible (utilisation d'interruptions matérielles). Nous avons utilisé la librairie [pigpio](http://abyz.me.uk/rpi/pigpio/index.html) ainsi que le code fourni par son auteur ([Pulse Per Second generator](http://abyz.me.uk/rpi/pigpio/examples.html#C_pps_c)) pour émettre un signal PPS en se calant sur l'horloge système (`CLOCK_REALTIME`), elle-même synchronisée par PTP. Le [Pulse Per Second generator](http://abyz.me.uk/rpi/pigpio/examples.html#C_pps_c) permet de choisir la largeur du signal PPS (200 µs par défaut) ainsi que le GPIO utilisé.

```
$ sudo ./pps -g 26
# gpio=26, level=1 slack=5000us, off=994800us
#  count drift offby sched slack
       0    -3    -7   724  5010
       1    -3    -1   984  5004
       2    -4    -2  1047  5006
       3    -4     1    73  5003
       4    -4     0   132  5004
       5    -4    -1   155  5005
```

La librairie [pigpio](http://abyz.me.uk/rpi/pigpio/index.html) n'est pas compatible avec le Raspberry Pi 5 ni avec la CM 5, en raison de la nouvelle puce *southbridge (I/O Controller)* [RP1](https://datasheets.raspberrypi.com/rp1/rp1-peripherals.pdf). Le portage du code vers Raspberry Pi 5 / CM 5 en utilisant l'[API GPIO](https://www.kernel.org/doc/html/v4.18/driver-api/gpio/index.html) sans passer par une bibliothèque tierce s'avère être une tâche très complexe. Nous avons donc effectué les tests sur des CM 4.

**Protocole de test :** deux CM 4 connectées à leurs IO Board, synchronisées en PTP, sur un même réseau possédant un GM.


<table>
  <tr>
    <td align="center"><img src="pics/PPS_C_1.png" alt="exemple d'offset avec PPS_C" width="400"/></td>
    <td align="center"><img src="pics/PPS_C_2.png" alt="exemple d'offset avec PPS_C" width="400"/></td>
    <td align="center"><img src="pics/PPS_C_3.png" alt="exemple d'offset avec PPS_C" width="400"/></td>
  </tr>
</table>

**Résultats observés :** entre deux CM 4 nous constatons des offsets **variables** allant jusqu'à 1 µs. L'offset dépend de la charge du CPU, ainsi que des variations des horloges système (`CLOCK_REALTIME`) puisque ces dernières tentent de se synchroniser en permanence avec la PHC.

#### 6.2.2 PPS matériel
Les IO Boards 4 et 5 disposant chacune d'une broche `SYNC_OUT`, nous avons utilisé 2 IO Board 4 équipées de CM4 avec le même setup que précédemment.

**Protocole de test :** deux CM 4 connectées à leurs IO Board, synchronisées en PTP, sur un même réseau possédant un GM.

Afin de configurer la PHY pour qu'elle émette le signal PPS sur la broche `SYNC_OUT`, nous avons utilisé l'utilitaire [testptp](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/tree/tools/testing/selftests/ptp/testptp.c) qui se compile sans dépendance.

```
# Configure la sortie PPS de la carte BCM54210PE (broche sync_out de la IO Board)
$ sudo testptp/testptp -d /dev/ptp0 -L0,2
set pin function okay

# Active la sortie PPS toutes les secondes (la largeur d'impulsion maximale est de 4 microsecondes)
$ sudo testptp/testptp -d /dev/ptp0 -p 1000000000
periodic output request okay
```

<table>
  <tr>
    <td align="center"><img src="pics/PPS_1.png" alt="exemple d'offset avec PPS NIC" width="400"/></td>
    <td align="center"><img src="pics/PPS_2.png" alt="exemple d'offset avec PPS NIC" width="400"/></td>
    <td align="center"><img src="pics/PPS_3.png" alt="exemple d'offset avec PPS NIC" width="400"/></td>
  </tr>
</table>

**Résultats observés :** entre deux CM 4 nous constatons des offsets **variables** allant jusqu'à 30 ns. Ces offsets sont cohérents avec les observations faites sur la synchronisation des PHC. Par rapport à la précision de notre horodatage, cet offset variable est négligeable.

#### 6.2.3 Augmentation de la largeur d'impulsion du PPS matériel

La largeur d'impulsion maximale est de 4 µs, cette limite est non configurable et semble être codée en dur dans la BCM54210PE. Pour nos besoins cette limitation est problématique puisque le PPK2 échantillonne à 100 kHz, nous ne détecterons qu'une fraction des signaux PPS, ce qui remettrait en cause notre mécanisme d'horodatage basé sur la détection synchrone des signaux PPS sur les différents BMC. 

Pour pallier ce problème nous augmentons la largeur d'impulsion en utilisant un montage basé sur un [timer NE555](https://www.ti.com/lit/ds/symlink/ne555.pdf) en mode monostable. Les valeurs R1 et C1 ont été choisies pour fournir une impulsion d'environ 30 µs pour nos tests (la largeur d'impulsion de sortie T est donnée par T = 1,1 × R × C). 

**Schéma du circuit :**
<div style="text-align: center;"> <img src="pics/PPS-NE555.png" alt="schéma circuit NE555" width="700"/> </div> 

**Mesures du PPS élargi :**
<table>
  <tr>
    <td align="center"><img src="pics/extended_PPS_0.png" alt="exemple d'offset avec PPS NIC" width="400"/></td>
    <td align="center"><img src="pics/extended_PPS_1.png" alt="exemple d'offset avec PPS NIC" width="400"/></td>
    <td align="center"><img src="pics/extended_PPS_2.png" alt="exemple d'offset avec PPS NIC" width="400"/></td>
  </tr>
</table>

**Résultats observés :** à partir d'un signal PPS de 4 µs produit par la NIC d'une IO Board 4 nous constatons un offset quasi **fixe** d'environ 255 ns sur le signal en sortie de montage. Cet offset étant fixe, il ne modifie pas la synchronicité des mesures en sortie de chaîne. Il faut lui additionner l'offset variable du PPS original (< 30 ns) qui est considéré négligeable dans notre application.

### 6.3 Problèmes avec la puce RP1 du Raspberry Pi 5 / CM5
L'étude initiale du [RP1](https://datasheets.raspberrypi.com/rp1/rp1-peripherals.pdf)
a mis en évidence des limitations GPIO et des pertes d'échantillons USB sur
Pi 5 / CM5.

1. **Limitations GPIO**
  - Bibliothèque d'accès GPIO bas niveau [pigpio](http://abyz.me.uk/rpi/pigpio/index.html) non portée
  - Code C pour PPS logiciel inutilisable sans développement lourd

2. **Transport USB**
  - Branché directement sur un port USB de la CM5 (géré par la puce RP1), le
    PPK2 perdait systématiquement environ 30 % de ses échantillons avec notre
    code ; plusieurs noyaux et distributions testés n'y changeaient rien.
  - Plus tard, sur une CM5 Lite / IO Board 5, il en perdait encore environ
    17 % ; une mise à jour de l'EEPROM n'y a rien changé (16,54 à 16,68 %
    après la mise à jour).
  - Sur CM5, le logiciel a été testé et validé avec le PPK2 branché via un
    hub USB externe, ainsi qu'avec le Waveshare USB HAT.
  - Le Raspberry Pi 5 n'a pas été testé.

### 6.4 Sélection du Raspberry Pi 4

| SBC | PPS logiciel | PPS matériel + NE555 | Remarques |
|----------|--|---------|---------------|
| [Raspberry Pi 5](https://www.raspberrypi.com/products/raspberry-pi-5/) | N/A | N/A | Aucune broche de sortie PPS (SYNC_OUT) ; PPS logiciel indisponible ; pertes USB du PPK2 signalées, non testé |
| [Compute Module 5](https://www.raspberrypi.com/products/compute-module-5/) + [CM5 IO board](https://www.raspberrypi.com/products/compute-module-5-io-board/) | N/A | offset variable jusqu'à 30 ns + fixe de 255 ns (mesures PPS précédentes) | PPS logiciel indisponible ; PPK2 à brancher via un hub USB externe ou le Waveshare USB HAT (branché directement, il perd des échantillons) |
|[Compute Module 4](https://www.raspberrypi.com/products/compute-module-4/) + [CM4 IO board](https://www.raspberrypi.com/products/compute-module-4-io-board/) | offset **variable** jusqu'à 1 µs | offset **variable** allant jusqu'à 30 ns + offset **fixe** 255 ns | **Solution retenue comme BMC** |

## 7. Logiciel de monitoring

### 7.1 Architecture simplifiée

Nous avons développé un logiciel de monitoring en Python qui permet de piloter un PPK2 et de récupérer les données afin de les horodater. Ce logiciel est destiné à tourner sur un BMC afin de monitorer la consommation énergétique d'un objet connecté.

Le code source est disponible sur GitHub : [icube-inetlab/monitoring](https://github.com/icube-inetlab/monitoring).

Ce logiciel utilise l'architecture présentée précédemment. Il lance les différents processus nécessaires :
  - Pilotage du PPK2 en USB
  - Acquisition des données
  - Horodatage et recalage (désérialisation du temps UNIX, détection des PPS)
  - Moyennes en fonction du nombre d'échantillons souhaités par seconde
  - Récupération des erreurs :
    - PPS non détecté
    - Erreurs de désérialisation ou de cohérence du temps UNIX
    - Perte d'échantillons
    - Excédent d'échantillons (nous avons constaté des variations de ±2 échantillons sur 1 s)
  - Signal PPS **(configuré via le service systemd `pps-enable.service`, installé par `install.sh`)**
  - Temps UNIX sérialisé **(lancé automatiquement par `monitor.py`, processus dédié)**

### 7.2 Interface en ligne de commande
Le script de lancement (`monitor.py`) offre les options suivantes :

```bash
python3 monitor.py [-h] [-stop] [--power-off] [-t TIME]
                   [-m {source_meter,ampere_meter}] [-f FILE] [-v VOLTAGE]
                   [-s SAMPLES] [-d] [-V] [-npps] [--output-addr OUTPUT_ADDR]
                   [-P] [--hold] [--driver NAME] [--device SERIAL]
                   [--list-drivers] [--check] [--pico-range-mv MV]
                   [--pico-shunt-ohm OHM] [--pico-gain GAIN]
                   [--format {legacy,rich}] [--driver-config PATH]
                   [--channels IDS]
```

**Options disponibles :**

| Option | Description | Valeurs |
|--------|-------------|---------|
| `-h, --help` | Affiche l'aide | - |
| `-stop, --stop` | Arrêt de l'acquisition en cours ; refuse un processus `--power-only` ou `--hold`, qui maintient l'alimentation du DUT (ADR 0020) | - |
| `--power-off` | Termine le processus `--power-only` ou `--hold` en cours et coupe l'alimentation du DUT (un `--hold` arrête d'abord son acquisition en cours) ; refuse une acquisition | - |
| `-t, --time` | Durée d'acquisition (secondes ; par défaut jusqu'à `--stop`) | Entier |
| `-m, --mode` | Mode de fonctionnement | `source_meter`, `ampere_meter` |
| `-f, --file` | Fichier de sortie (format CSV ; par défaut stdout) | Chemin |
| `--output-addr` | Diffuse les mesures vers un point TCP `HOST:PORT` au lieu d'un fichier ou de stdout (utilisé par le service) ; exclusif avec `-f` | `HOST:PORT` |
| `-v, --voltage` | Tension de source en mV (PPK2 uniquement) | 800-5000 mV |
| `-s, --samples` | Échantillons/seconde ; pour `adecwatts` et `mcp39f`, lignes par seconde et par série | 1-100000 ; 1-100 pour `adecwatts`, 1-3 pour `mcp39f` |
| `-d, --debug` | Mode debug détaillé | - |
| `-V, --verbose` | Sortie détaillée | - |
| `-npps, --no-pps-ptp` | Désactive PPS/PTP (utilisé par défaut) : horodatage au temps système sur une échelle continue ancrée sur la première lecture ; l'option `--samples` fixe le débit de sortie (moyennage d'échantillons bruts consécutifs) | - |
| `-P, --power-only` | Alimente uniquement le DUT, sans acquisition : maintient la circulation du courant dans le PPK2 pour qu'un DUT câblé en mode ampèremètre reste alimenté (p. ex. pour flasher un firmware depuis un autre shell) ; s'arrête avec Ctrl-C, SIGTERM ou `--power-off` | - |
| `--hold` | Session `power_only` du service (ADR 0014) : alimente le DUT, puis lance des acquisitions sur les commandes JSON lues sur stdin, le DUT restant alimenté entre elles ; événements sur stdout. À utiliser via la commande `power_only` du service plutôt qu'à la main | - |
| `--driver` | Pilote d'acquisition (ADR 0013, ADR 0021, ADR 0023) | `ppk2` (défaut), `picoscope`, `adecwatts`, `mcp39f` |
| `--device` | Numéro de série de l'unité, quand plusieurs unités du pilote sont connectées (pour `mcp39f`, le nom de l'appareil dans le TOML : la puce n'a pas de numéro de série) | Numéro de série |
| `--list-drivers` | Liste les pilotes enregistrés et indique s'ils sont utilisables, sans toucher au matériel | - |
| `--check` | Vérifie le pilote, les options et l'unité, sans alimenter le DUT ni acquérir | - |
| `--pico-range-mv` | PicoScope : calibre de la voie A, +/- mV | une plage du modèle (défaut 1000) |
| `--pico-shunt-ohm`, `--pico-gain` | PicoScope : résistance du shunt (ohms) et gain de l'amplificateur ; obligatoires avec `--driver picoscope` | Réels positifs |
| `--format` | Format des lignes d'un pilote d'enregistrements (`adecwatts`, `mcp39f`) | `legacy` (défaut), `rich` |
| `--driver-config` | Fichier TOML décrivant l'appareil d'un pilote d'enregistrements (Adecwatts MV2, MCP39F511N) ; obligatoire avec `--driver adecwatts` ou `--driver mcp39f` | Chemin |
| `--channels` | Voies d'un pilote d'enregistrements à acquérir, séparées par des virgules (défaut : les voies activées du TOML ; `legacy` en exige une seule) | `m0.ch1,m1.ch2` |

**Exemples d'utilisation :**

```bash
# Acquisition de 60 secondes en mode source à 3,3 V
python3 monitor.py -t 60 -m source_meter -v 3300 -f mesure_lopy4.csv

# Mode debug avec échantillonnage réduit
python3 monitor.py -t 30 -s 10000 -d -V

# Acquisition sans PPS/PTP (horodatage au temps système ; -s fixe le débit de sortie)
python3 monitor.py -t 60 -m source_meter -v 3300 -f mesure.csv --no-pps-ptp

# Alimenter uniquement le DUT (câblage ampèremètre) le temps de le programmer :
# dans un shell, maintenir l'alimentation (Ctrl-C une fois la programmation finie)...
python3 monitor.py --power-only
# ...et dans un AUTRE shell, lancer l'outil de programmation (esptool, pio, etc.)
esptool.py write_flash ...

# Stopper un monitoring en cours
python3 monitor.py --stop

# Couper l'alimentation du DUT maintenue par --power-only
python3 monitor.py --power-off

# Affichage de l'aide
python3 monitor.py -h
usage: monitor.py [-h] [-stop] [--power-off] [-t TIME]
                  [-m {source_meter,ampere_meter}] [-f FILE] [-v VOLTAGE]
                  [-s SAMPLES] [-d] [-V] [-npps] [--output-addr OUTPUT_ADDR]
                  [-P] [--hold] [--driver NAME] [--device SERIAL]
                  [--list-drivers] [--check] [--pico-range-mv MV]
                  [--pico-shunt-ohm OHM] [--pico-gain GAIN]
                  [--format {legacy,rich}] [--driver-config PATH]
                  [--channels IDS]

Monitor the current a device under test draws, through the selected
acquisition driver (--driver).

options:
  -h, --help            show this help message and exit
  -stop, --stop         Stop the running acquisition. Refuses a --power-only
                        or --hold process, which holds the DUT power: --power-
                        off ends it.
  --power-off           End the running --power-only or --hold process,
                        powering the DUT off (a --hold process stops its
                        running acquisition first). Refuses an acquisition:
                        --stop ends it.
  -t TIME, --time TIME  Duration of the acquisition in seconds (default: until
                        --stop).
  -m {source_meter,ampere_meter}, --mode {source_meter,ampere_meter}
                        Specifies the mode of operation (source_meter or
                        ampere_meter, default = ampere_meter). source_meter
                        powers the DUT from the PPK2 and must be requested
                        explicitly.
  -f FILE, --file FILE  Output file for the rows (default: stdout; --output-
                        addr streams them instead).
  -v VOLTAGE, --voltage VOLTAGE
                        PPK2 only: the source voltage in mV (must be between
                        800 and 5000mV, default = 5000mV); the other drivers
                        refuse it.
  -s SAMPLES, --samples SAMPLES
                        Specifies the number of samples per second (must be
                        between 1 and 100000, default = 100000). A records
                        driver takes 1 to its own maximum and writes every
                        value when it is omitted.
  -d, --debug           Enable debug mode to display detailed execution logs.
  -V, --verbose         Enable verbose mode to provide more detailed output.
  -npps, --no-pps-ptp   Disable the use of PPS and PTP for time
                        synchronization. Use system time for timestamping
                        (continuous timeline anchored on the first read).
                        --samples selects the output rate by averaging
                        consecutive raw samples.
  --output-addr OUTPUT_ADDR
                        Stream measurements as text lines to HOST:PORT (TCP)
                        instead of writing to a file/stdout. Mutually
                        exclusive with -f.
  -P, --power-only      Only power the DUT, without acquiring: keep the PPK2
                        conducting so a DUT cabled in ampere-meter mode stays
                        powered (e.g. to flash firmware from another shell).
                        Runs until Ctrl-C, SIGTERM, or --power-off.
  --hold                Power the DUT, then run acquisitions on the JSON
                        commands read from stdin, keeping the DUT powered
                        between them; events are written to stdout (service-
                        facing, ADR 0014). Runs until end of input, Ctrl-C,
                        SIGTERM, or --power-off.
  --driver NAME         Acquisition driver: ppk2, picoscope, adecwatts, mcp39f
                        (default = ppk2).
  --device SERIAL       Serial number of the unit to use when several units of
                        the driver are connected.
  --list-drivers        List the registered drivers and whether each can be
                        loaded here, then exit. Touches no hardware.
  --check               Check the driver, its dependencies, the options, the
                        unit and its initialization, then exit without
                        powering the DUT or acquiring.
  --pico-range-mv MV    PicoScope CH A input range, +/- mV: one of the unit's
                        model's ranges (default = 1000).
  --pico-shunt-ohm OHM  Resistance of the current sensor's shunt, in ohms.
                        Required with --driver picoscope.
  --pico-gain GAIN      Gain of the amplifier between the shunt and PicoScope
                        CH A. Required with --driver picoscope.
  --format {legacy,rich}
                        Line format of a records driver: legacy ("<t> ; <mA>",
                        one channel) or rich (one JSON record per line)
                        (default = legacy). A samples driver writes legacy
                        lines only.
  --driver-config PATH  The driver's configuration file. Required when the
                        driver needs one.
  --channels IDS        Comma-separated channel ids (m<module>.ch<index>) to
                        acquire (default = every enabled channel; legacy needs
                        exactly one).

```

### 7.3 Déploiement conteneurisé (Docker)

En complément de l'installation bare-metal (`install.sh`, qui installe le logiciel
et les services systemd PPS/PTP à l'échelle du système), un déploiement
**uniquement via Docker** est disponible. Dans ce mode, le logiciel s'exécute dans
un conteneur qui, par défaut, embarque sa propre pile PPS/PTP (`ptp4l`, `phc2sys`,
PPS sur `/dev/ptp0`) et expose le monitoring sous forme de **service** via deux sockets
TCP : un socket de **contrôle** (commandes JSON équivalentes aux options de la CLI)
et un socket de **données** (mesures diffusées en texte en temps réel). Voir
`docker/README.md`.

La pile PPS/PTP s'exécute en un seul endroit, jamais répartie (ADR 0016) :
dans le conteneur (`--ptp container`, le défaut), sur l'hôte avec ses unités
systemd (`--ptp host`, installées par `install.sh --ptp host`), dans un
conteneur PTP séparé à côté de celui du service (`--ptp ptp-container`,
ADR 0022 ; `--ptp-only` le déploie seul pour une installation bare-metal), ou
nulle part (`--ptp none`, acquisitions en `--no-pps-ptp`).

Avec l'Adecwatts MV2 (`DRIVERS=adecwatts`), `install-docker.sh` demande le TOML
du MV2 (`ADECWATTS_CONFIG`) et son port série (`ADECWATTS_PORT`, un lien de
`/dev/serial/by-id`) ; seul, le MV2 tourne dans un conteneur non privilégié,
qui n'exécute pas la pile PPS/PTP (`host`, `ptp-container` ou `none`, ADR 0021).

L'assistant d'installation (`setup.sh`, ou un fichier unique `.run` construit
par `make-archive.sh -o monitoring.run`, ADR 0019) détecte la carte, la pile
PPS/PTP en place, Docker et les périphériques USB, ne propose que ce que
l'hôte peut utiliser, puis lance `install.sh` ou `install-docker.sh` avec les
réponses ; pour Docker avec les unités de l'hôte pas encore installées, il
lance d'abord `install.sh --ptp host`, puis `install-docker.sh --ptp host`
(ADR 0019, amendement 2). Voir `docs/installation.md`.

Le script `install-docker.sh` automatise ce déploiement : il vérifie/installe
Docker, clone le dépôt dans un répertoire temporaire, construit l'image, puis
démarre le conteneur via `docker compose up -d`.

```bash
curl -fLO https://raw.githubusercontent.com/icube-inetlab/monitoring/main/install-docker.sh
chmod +x install-docker.sh
sudo ./install-docker.sh
```

Sur un hôte qui a déjà installé les services systemd PPS/PTP (`install.sh`),
ceux-ci doivent être arrêtés quand un conteneur exécute la pile, pour éviter un
conflit : le script les détecte et **propose de les arrêter** (`[Y/n]`).

## 8. Validation expérimentale en mode ampèremètre
### 8.1 Phases de test préliminaires

#### 8.1.1 Set-up de test initial 
- **But :** validation de synchronicité des mesures entre deux dispositifs identiques en mode ampèremètre
- Duplication de notre architecture de monitoring afin de mesurer l'évolution de la consommation d'un **même** circuit simple (LED + résistance)
- Alimentation par un GBF délivrant un signal carré unipolaire
- Les deux PPK2 sont utilisés en mode **ampèremètre**  et placés en **série** dans ce montage pour effectuer les mesures

#### 8.1.2 Premiers résultats
- Des écarts d'horodatage significatifs et **variables** (> 200 µs) ont été constatés
- Le second PPK2 présente systématiquement un retard de mesure sur le premier
  - Le retard augmente avec la fréquence du signal
- L'amplitude des signaux mesurés par le second PPK2 baisse avec l'augmentation de la fréquence 

#### 8.1.3 Hypothèses
Nous avons formulé quelques **hypothèses** pour expliquer le phénomène observé lors des tests initiaux :
- Bande passante et filtrage interne des PPK2
  - Filtrage interne des PPK2 (filtre anti‐repliement, passe bas 50 kHz) introduisant une constante de temps
  - Le 2e PPK2 est traversé par un signal déjà filtré par le 1er, puis il applique son propre filtrage, d'où retard cumulé et atténuation plus marquée
- Capacité parasite à la masse entre les deux PPK2 (chemin de dérivation HF)
  - Le 1er PPK2 présente des capacités parasites vers la masse (filtres, découplage interne). Pour les fronts rapides, une partie du courant (composante HF) se dérive à travers ces capacités avant d'atteindre le 2e PPK2
  - À mesure que la fréquence augmente (ou que les fronts sont plus raides), la part capacitive augmente, donc l'amplitude lue par le 2ème baisse et le déphasage augmente

#### 8.1.4 Caractérisation de la capacité de filtrage à l'entrée V_in du PPK2
- En injectant un signal carré unipolaire (0–2 V) sur l'entrée V_in du PPK2 et en le sondant après une résistance série relativement élevée (3,9 kΩ), on observe une réponse exponentielle typique de charge/décharge RC
- Ce phénomène est visible même lorsque l'acquisition PPK2 est arrêtée, ce qui met en évidence une capacité d'entrée effective (filtres anti‑repliement, découplages, pistes) vue par la source
- La constante de temps τ = R_source × C_in augmente avec la résistance série, expliquant l'accentuation du lissage et le retard des fronts lorsque l'impédance du circuit mesuré **côté V_in** croît

**Exemple : signal carré appliqué à V_in du PPK2, avant et après une résistance de 3,9 kΩ :**
<div style="text-align: center;"> <img src="pics/PPK2_Vin_C.png" alt="réponse RC sur V_in avec R=3,9 kΩ" width="400"/> </div> 

> **Conséquences pratiques importantes :**
> En mode ampèremètre, le PPK2 doit **impérativement** être placé avant la charge (**high‑side**) pour avoir des mesures fiables. Par conséquent, cela **exclut la possibilité de placer 2 PPK2 en série**.




### 8.2 Topologie de test retenue
- Compte tenu du fait que plusieurs PPK2 branchés en série se perturbent entre eux, nous avons décidé de ne pas mesurer un **unique** circuit pour valider la synchronicité de l'horodatage entre plusieurs dispositifs 
- Notre dispositif de test est donc composé de **deux** circuits identiques. Chacun de ces circuits est monitoré par un dispositif **indépendant**, ce qui permet d'éviter les interactions entre PPK2 observées lors des tests préliminaires, telles que les perturbations capacitives et les effets de filtrage introduits par le placement en série de plusieurs PPK2, qui faussent la mesure et la synchronisation temporelle
- Pour assurer la synchronicité de l'évolution du courant dans les deux circuits, nous utilisons les deux voies d'un GBF avec deux signaux carrés unipolaires de même fréquence et **en phase**
  - Seule l'amplitude du signal sera modifiée pour tester le retard éventuel dû à un changement de plage et au délai de commutation entre résistances de shunt
- Le GBF ayant une impédance de sortie de 50 Ω, cela introduira une constante de temps à cause de la capacité en entrée du PPK2
  - Pour palier à ce problème, nous utilisons un buffer à gain unitaire basé sur un amplificateur opérationnel ([LF353](https://www.ti.com/lit/ds/symlink/lf353.pdf)) pour adapter l'impédance, ce qui permet de réduire l'offset de mesure lié à la dynamique du circuit et d'améliorer la synchronicité des acquisitions entre dispositifs

> **Note :** Le GBF utilisé peut délivrer au maximum 150 mA - Le LF353 peut délivrer au maximum 35 mA

#### 8.2.1 Topologie
- Synchronisation PTP :
  - 1 x Raspberry Pi 5 (Grand Master) ↔ Commutateur PTP transparent ↔ 2 x IO Board / CM 4 (PTP Slave)
- Alimentation :
  - GBF à deux voies, signal carré unipolaire
  - Signaux en phase
  - Montage suiveur pour l'adaptation d'impédance (amplificateur opérationnel double LF353)
  - Plusieurs fréquences et rapports cycliques testés
  - Amplitudes 0 V - 5 V (maximum)
- Circuit mesuré :
  - 2 circuits identiques
  - Même valeur de résistance (10 Ω, 680 Ω et 1,2 kΩ suivant la plage de mesure à tester)

Nous utilisons une **charge purement résistive** afin de limiter l'offset de mesure lié à la dynamique du circuit. 

En revanche, notre montage ayant été réalisé avec des câbles de prototypage sur breadboard, il est probable que les **capacités et inductances parasites** du câblage influent malgré tout sur la dynamique du circuit.

**Schéma de la manipulation de test et de validation :**

<div style="text-align: center;"> <img src="pics/topologie_V3.png" alt="topologie" width="800"/> </div> 

### 8.3 Exemples d'acquisition
#### 8.3.1 Acquisitions sans adaptation d'impédance
Les caractéristiques de cette campagne sont les suivantes :
- **Pas d'adaption d'impédance**, le GBF est directement connecté à l'entrée du PPK2
- Résistances identiques (10 Ω)
- Fréquence du signal carré unipolaire de 1 Hz et rapport cyclique 50 %
- Amplitudes 0 V - 5 V
- Nous mesurons le délai entre les fronts montants observés par les PPK2 sur les deux DUTs pour différentes amplitudes de signal afin de tester les différentes plages du PPK2

**Exemple d'acquisition : ~17 µA sur DUT 1 et DUT 2 (plage 1), Δ = 20 µs** [⬇︎Télécharger le CSV](data/manip25_R10_200mV_1Hz.csv)
<table>
  <tr>
    <td align="center"><img src="pics/manip25/00.png" alt="exemple d'acquisition plage 1" width="500"/></td>
    <td align="center"><img src="pics/manip25/01.png" alt="exemple d'acquisition plage 1" width="500"/></td>
    <td align="center"><img src="pics/manip25/02.png" alt="exemple d'acquisition plage 1" width="500"/></td>
  </tr>
</table>

**Exemple d'acquisition : ~95 mA sur DUT 1 / ~2,5 µA sur DUT 2 (plage 1-plage 5), Δ = 40 µs** [⬇︎Télécharger le CSV](data/manip26_R10_20mV_5V_1Hz.csv)

<table>
  <tr>
    <td align="center"><img src="pics/manip26/00.png" alt="exemple d'acquisition plage 1-plage 5" width="500"/></td>
    <td align="center"><img src="pics/manip26/01.png" alt="exemple d'acquisition plage 1-plage 5" width="500"/></td>
    <td align="center"><img src="pics/manip26/02.png" alt="exemple d'acquisition plage 1-plage 5" width="500"/></td>
  </tr>
</table>

> Sur cette mesure, nous constatons clairement l'impact de la dynamique du circuit sur la forme du signal mesuré (ESR et ESL liés au câblage, choix de la résistance, tension appliquée, capacités de filtrage, **impédance de la source**). Pour cette raison nous avons réalisé une variante de cette expérience en modifiant la tension, tout en restant dans la plage 1 au niveau du courant mesuré par le PPK2. L'offset mesuré est comparable dans les deux cas (40 à 50 µs) mais en **sens opposé** :

**Exemple d'acquisition : ~95 mA sur DUT 1 / ~17 µA sur DUT 2 (plage 1-plage 5), Δ = -50 µs** [⬇︎Télécharger le CSV](data/manip29_R10_200mV_5V_1Hz.csv)

<table>
  <tr>
    <td align="center"><img src="pics/manip29/00.png" alt="exemple d'acquisition plage 1-plage 5" width="500"/></td>
    <td align="center"><img src="pics/manip29/01.png" alt="exemple d'acquisition plage 1-plage 5" width="500"/></td>
    <td align="center"><img src="pics/manip29/02.png" alt="exemple d'acquisition plage 1-plage 5" width="500"/></td>
  </tr>
</table>

**Exemple d'acquisition : ~2,7 mA sur DUT 1 / ~95 mA sur DUT 2 (plage 3-plage 5), Δ = 20 µs** [⬇︎Télécharger le CSV](data/manip27_R10_1V_5V_1Hz.csv)

<table>
  <tr>
    <td align="center"><img src="pics/manip27/00.png" alt="exemple d'acquisition plage 3-plage 5" width="500"/></td>
    <td align="center"><img src="pics/manip27/01.png" alt="exemple d'acquisition plage 3-plage 5" width="500"/></td>
    <td align="center"><img src="pics/manip27/02.png" alt="exemple d'acquisition plage 3-plage 5" width="500"/></td>
  </tr>
</table>

**Exemple d'acquisition : ~2,7 mA max sur DUT 1 et DUT 2 (plage 3), Δ = 10 µs** [⬇︎Télécharger le CSV](data/manip28_R10_1V_1V_1Hz.csv)
<table>
  <tr>
    <td align="center"><img src="pics/manip28/00.png" alt="exemple d'acquisition plage 3" width="500"/></td>
    <td align="center"><img src="pics/manip28/01.png" alt="exemple d'acquisition plage 3" width="500"/></td>
    <td align="center"><img src="pics/manip28/02.png" alt="exemple d'acquisition plage 3" width="500"/></td>
  </tr>
</table>


#### 8.3.2 Acquisitions sans adaptation d'impédance : synthèse
 - Lorsque les deux PPK2 fonctionnent sur la **même plage de mesure**, l'offset de temps observé est de **10 à 20 µs**, ce qui correspond à environ **1 à 2 échantillons** à une fréquence d'échantillonnage de 100 kS/s
    - Les PPK2 utilisent les mêmes résistances de shunt (et donc les mêmes capacités de filtrage)
    - Les constantes de temps sont similaires sur les deux dispositifs de mesure
- En revanche, lorsque des DUT identiques sont alimentés par des sources de courant carrées en phase mais sur des plages différentes, nous constatons des décalages temporels plus élevés
  - de l'ordre de **40 à 50 µs (≈ 4 à 5 échantillons)**, lorsque l'écart entre les plages de mesure est maximal (plage 1 sur le premier DUT vs plage 5 sur le second)
  - Dans ce contexte, les délais introduits ne sont plus similaires car les commutations de shunts modifient les plages de mesure utilisées par le PPK2
  - Chaque plage de mesure possède ses propres capacités de filtrage, ce qui fait varier la constante de temps et entraîne des offsets différents lors des transitions entre plages
  - Dans ce contexte, les délais introduits ne sont plus similaires car les commutations de shunts font varier la constante de temps en fonction des capacités de filtrage utilisées sur chaque plage de mesure
  - Par ailleurs, lors de nos tests, le temps de montée contraint le PPK2 à traverser toutes les plages lors des commutations (par exemple, pour passer de la plage 3 à la plage 5, le PPK2 passe par la plage 4)


**Tableau récapitulatif des tests présentés sans adaptation d'impédance :**
| Plage de mesure DUT 1 | Plage de mesure DUT 2 | Offset maximum|
|--------|-------------|---------|
|Plage 1|Plage 1|20 µs (2 échantillons)|
|Plage 1|Plage 5|50 µs (5 échantillons)|
|Plage 3|Plage 3|10 µs (1 échantillon)|
|Plage 3|Plage 5|20 µs (2 échantillons)|

#### 8.3.3 Acquisitions avec adaptation d'impédance
Les exemples présentés ici font partie d'une même campagne de mesure présentant les caractéristiques suivantes :
- **Adaptation d'impédance** sur chaque voie du GBF en utilisant un amplificateur opérationnel double LF353 en mode suiveur
- Résistances identiques sur chaque DUT (valeurs testées : 10 Ω, 680 Ω et 1,2 kΩ selon la plage de mesure à tester)
- Fréquence du signal carré unipolaire de 10 Hz et rapport cyclique 50 % (ce choix permet de limiter les effets de filtrage liés à la capacité d'entrée du PPK2 et de faciliter la mesure précise de l'offset temporel entre dispositifs)
- Amplitudes 0 V - 1 V (choisies afin de rester dans une plage de courant compatible avec l'amplificateur opérationnel utilisé et d'éviter sa saturation)


**Exemple d'acquisition : ~46 µA sur DUT 1 / ~2,5 µA sur DUT 2 (plage 1), Δ = 0 µs** [⬇︎Télécharger le CSV](data/manip38_R10_520mV_20mV_10Hz.csv)
<table>
  <tr>
    <td align="center"><img src="pics/manip38/00.png" alt="exemple d'acquisition plage 1" width="500"/></td>
    <td align="center"><img src="pics/manip38/01.png" alt="exemple d'acquisition plage 1" width="500"/></td>
    <td align="center"><img src="pics/manip38/02.png" alt="exemple d'acquisition plage 1" width="500"/></td>
  </tr>
</table>

**Exemple d'acquisition : ~420 µA sur DUT 1 / ~2,5 µA sur DUT 2 (plage 2-plage 1), Δ = 10 µs** [⬇︎Télécharger le CSV](data/manip49_R1200_560mV_20mV_10Hz.csv)

<table>
  <tr>
    <td align="center"><img src="pics/manip49/00.png" alt="exemple d'acquisition plage 1-plage 2" width="500"/></td>
    <td align="center"><img src="pics/manip49/01.png" alt="exemple d'acquisition plage 1-plage 2" width="500"/></td>
    <td align="center"><img src="pics/manip49/02.png" alt="exemple d'acquisition plage 1-plage 2" width="500"/></td>
  </tr>
</table>

**Exemple d'acquisition : ~600 µA sur DUT 1 / ~2,5 µA sur DUT 2 (plage 3-plage 1), Δ = 10 µs** [⬇︎Télécharger le CSV](data/manip47_R1200_700mV_20mV_10Hz.csv)

<table>
  <tr>
    <td align="center"><img src="pics/manip47/00.png" alt="exemple d'acquisition plage 1-plage 3" width="500"/></td>
    <td align="center"><img src="pics/manip47/01.png" alt="exemple d'acquisition plage 1-plage 3" width="500"/></td>
    <td align="center"><img src="pics/manip47/02.png" alt="exemple d'acquisition plage 1-plage 3" width="500"/></td>
  </tr>
</table>

**Exemple d'acquisition : ~420 µA sur DUT 1 / ~1,7 mA sur DUT 2 (plage 2-plage 3), Δ = 10 µs** [⬇︎Télécharger le CSV](data/manip50_R1200_560mV_2V_10Hz.csv)

<table>
  <tr>
    <td align="center"><img src="pics/manip50/00.png" alt="exemple d'acquisition plage 2-plage 3" width="500"/></td>
    <td align="center"><img src="pics/manip50/01.png" alt="exemple d'acquisition plage 2-plage 3" width="500"/></td>
    <td align="center"><img src="pics/manip50/02.png" alt="exemple d'acquisition plage 2-plage 3" width="500"/></td>
  </tr>
</table>

**Exemple d'acquisition : ~35 mA sur DUT 1 / ~2,5 µA sur DUT 2 (plage 4-plage 1), Δ = 10 µs** [⬇︎Télécharger le CSV](data/manip37_R10_600mV_20mV_10Hz.csv)

<table>
  <tr>
    <td align="center"><img src="pics/manip37/00.png" alt="exemple d'acquisition plage 1-plage 4" width="500"/></td>
    <td align="center"><img src="pics/manip37/01.png" alt="exemple d'acquisition plage 1-plage 4" width="500"/></td>
    <td align="center"><img src="pics/manip37/02.png" alt="exemple d'acquisition plage 1-plage 4" width="500"/></td>
  </tr>
</table>

> Sur cette mesure, nous atteignons la limite de courant de sortie de l'amplificateur opérationnel utilisé ici (LF353). Nous n'avons donc pas testé la plage 5 (> 50 mA) avec cette méthode.

#### 8.3.4 Acquisitions avec adaptation d'impédance : synthèse
 - L'offset de temps observé est de **10 µs** entre les deux PPK2 y compris sur des **plages de mesure différentes** 
    - Le montage suiveur permet de réduire l'impédance de la source
- Nous n'avons pas testé la plage 5 (> 50 mA) à cause de la limite de courant de sortie de l'amplificateur opérationnel utilisé (~35 mA). Des tests complémentaires sur cette plage pourront être envisagés en utilisant un amplificateur opérationnel ou une source de courant adaptée, afin de valider la synchronisation sur toute la gamme de mesure du PPK2


**Tableau récapitulatif des tests présentés sans adaptation d'impédance :**
| Plage de mesure DUT 1 | Plage de mesure DUT 2 | Offset maximum|
|--------|-------------|---------|
|Plage 1|Plage 1|10 µs (1 échantillon)|
|Plage 1|Plage 2|10 µs (1 échantillon)|
|Plage 1|Plage 3|10 µs (1 échantillon)|
|Plage 1|Plage 4|10 µs (1 échantillon)|
|Plage 2|Plage 3|10 µs (1 échantillon)|

## 9. Validation expérimentale en mode source
### 9.1 Objectifs et matériel monitoré
#### 9.1.1 Objectifs
- Validation de synchronicité des mesures entre deux dispositifs identiques en mode **source**
- Validation de la synchronicité du monitoring sur des circuits complexes
- Tests sur une carte utilisée au sein de certains **OpenNode** de notre plateforme :
  - Carte [expansion board 3](https://docs.pycom.io/datasheets/expansionboards/expansion3/)
  - Module [LoPy 4](https://docs.pycom.io/datasheets/development/lopy4/)

#### 9.1.2 Spécifications du LoPy 4
Ce module de développement a été intégré dans notre plateforme pour sa riche connectivité radio et sa faible consommation énergétique. Les spécifications principales du LoPy 4 sont les suivantes :

- Basé sur la plateforme Espressif ESP32
- Connectivité radio
  - Bluetooth (BLE et classique)
  - WiFi (802.11b/g/n)
  - LoRa / Sigfox
- CPU 
  - Double cœur Xtensa LX6 32 bits
  - Coprocesseur ULP capable de surveiller les GPIOs
- LED RGB adressable WS2812

### 9.2 Mise en oeuvre
#### 9.2.1 Topologie
La topologie est très proche de celle utilisée pour les tests en mode ampèremètre. La différence principale est que le GBF n'est plus utilisé pour alimenter les circuits monitorés, mais pour émettre un signal de synchronisation permettant l'exécution **simultanée** d'une tâche lourde sur chaque LoPy 4 :

- Synchronisation PTP :
  - 1 x Raspberry Pi 5 (Grand Master) ↔ Commutateur PTP transparent ↔ 2 x IO Board / CM 4 (PTP Slave)

- Alimentation :
  - 2 x 5V fournis par 2 x PPK2 en mode source

- Circuits mesurés :
  - 2 x modules LoPy4 sur leur carte d'extension
  - Chaque LoPy 4 execute le **même code**
  - La synchronisation de tâches lourdes et réalisée grâce à la detection d'un front montant sur un GPIO **simultanément** sur les deux LoPy 4

- Synchronisation :
  - GBF à deux voies, signal carré unipolaire 3V3 (compatible TTL) relié à un GPIO de chaque LoPy 4
  - Signaux en phase

- Objectif du code exécuté par les LoPy 4 :
  - Détecter un front montant externe et exécuter une tâche lourde avec un délai précis et reproductible
    - éclairer une LED RGB à pleine puissance 
    - passage en veille profonde

**Schéma de la manipulation de test et de validation :**

<div style="text-align: center;"> <img src="pics/topologie_V4.png" alt="topologie" width="700"/> </div> 



#### 9.2.2 Principe de fonctionnement logiciel - Synchronisation inter-cartes

- Détection d'événement: une interruption GPIO (front montant sur INPUT_PIN=21 avec pull-down interne) capture l'événement, avec antirebond logiciel (~5 ms)
- Temporisation déterministe : l'ISR GPIO arme un timer matériel à 1 MHz pour exécuter l'action exactement Δt = 2000 µs après le front
- Exécution de l'action : à l'expiration du timer, une notification [FreeRTOS](https://www.freertos.org/)
 réveille une tâche haute priorité qui :
  - allume la LED WS2812B
  - maintient l'allumage pendant 400 ms
  - éteint la LED
  - met l'ESP32 en deep sleep pendant 1 seconde
- Intérêt et caractéristiques :
  - Synchronisation : en appliquant le même délai matériel après la détection du front, plusieurs ESP32 peuvent agir quasi simultanément
  - Déterminisme : la logique critique (temporisation) est hors de `loop()`
    - l'ISR ne fait pas de travail lourd
    - `FastLED.show()` et `esp_deep_sleep_start()` sont exécutés dans une tâche dédiée FreeRTOS

- Le programme de test a été écrit en C++ en utilisant les bibliothèques Arduino, FreeRTOS et FastLED [⬇︎Télécharger le code](code/syncRiseLoPy4.ino)

### 9.3 Exemples d'acquisition
#### 9.3.1 Acquisitions synchro et déclenchement tâche lourde (LED + deep sleep)
Après reception d'un front montant, la tâche lourde est exécutée après Δt = 2000 µs sur les 2 LoPy 4. Dans cet exemple la tâche lourde commence par allumer la LED, ce qui correspond à l'événement synchrone permettant d'observer l'offset de mesure entre les 2 PPK2 :
<div style="text-align: center;"> <img src="pics/manip60/00.png" alt="Acquisitions LED + deep sleep" width="700"/> </div> 

**Exemple d'acquisition : LED + deep sleep + FreeRTOS, Δ = 10 µs** [⬇︎Télécharger le CSV](data/manip60_LoPy_0.3Hz_V3.csv)

<table>
  <tr>
    <td align="center"><img src="pics/manip60/01.png" alt="Acquisitions LED + deep sleep" width="500"/></td>
    <td align="center"><img src="pics/manip60/02.png" alt="Acquisitions LED + deep sleep" width="500"/></td>
    <td align="center"><img src="pics/manip60/03.png" alt="Acquisitions LED + deep sleep" width="500"/></td>
  </tr>
</table>

#### 9.3.1 Acquisitions synchro et déclenchement tâche lourde (deep sleep uniquement)
Dans cette seconde campagne de tests en mode source, la tâche lourde bascule de LoPy 4 en mode deep sleep pour 1 seconde, ce qui correspond à l'événement synchrone permettant d'observer l'offset de mesure entre les 2 PPK2 :

<div style="text-align: center;"> <img src="pics/manip58/00.png" alt="interface Switch PTP" width="700"/> </div> 

**Exemple d'acquisition : deep sleep + FreeRTOS, Δ = 10 µs** [⬇︎Télécharger le CSV](data/manip58_LoPy_0.3Hz_V4.csv)


<table>
  <tr>
    <td align="center"><img src="pics/manip58/01.png" alt="acquisition deep sleep" width="500"/></td>
    <td align="center"><img src="pics/manip58/02.png" alt="acquisition deep sleep" width="500"/></td>
    <td align="center"><img src="pics/manip58/03.png" alt="acquisition deep sleep" width="500"/></td>
  </tr>
</table>

#### 9.4 Acquisition en mode source : synthèse
Les résultats sont conformes à la précision théorique attendue : ±10 µs d'offset temporel entre les deux systèmes monitorés. Cela correspond également aux résultats obtenus lors des tests en mode ampèremètre. 

## 10. Résultats et perspectives

### 10.1 Performances atteintes

- **Précision temporelle** : ±10 µs
- **Fréquence d'échantillonnage** : 100 kS/s
- **Synchronisation PTP** : RMS ~30 ns, délai ~3,8 µs (fixe). Ces caractéristiques sont dépendantes de l'infrastructure réseau. La précision de synchronisation réseau (RMS et délai) est bien supérieure à la précision de nos mesures (~10 µs), ce qui garantit que l'infrastructure PTP n'est pas un facteur limitant pour l'exactitude globale des horodatages
- **Plage de mesure** : 100 nA - 1 A (synchronicité des horodatages inter-plages testée jusqu'à 35 mA, limitation liée au courant maximal de l'amplificateur opérationnel utilisé lors des tests)

### 10.2 État d'avancement

**Réalisé**
- Architecture complète de monitoring
- Implémentation logicielle
- Prototype fonctionnel CM4 + PPK2
- Synchronisation PTP opérationnelle avec un Grand Master RPI 5
- Interface utilisateur en CLI
- Tests de synchronisation 
    - en mode ampèremètre sur des circuits résistifs purs
    - en mode source sur des DUTs basés sur ESP32 / LoPy 4

**En cours**
- Validation expérimentale complète
- Tests de synchronisation multi-dispositifs
- Variabilité inter-dispositifs PPK2
- Amélioration du code (robustesse, débogage, lisibilité)

**Perspectives**
 - Tests complémentaires sur la plage 5 en utilisant un amplificateur opérationnel ou une source de courant adaptée, afin de valider la synchronisation sur toute la gamme de mesure du PPK2
- Déploiement à grande échelle
- Intégration dans l'infrastructure existante
- Interface web pour le monitoring distant

## 11. Glossaire technique

| Terme | Définition |
|-------|------------|
| **ADC** | Analog-to-Digital Converter |
| **BMC** | Baseboard Management Controller |
| **CDC-ACM** | Communications Device Class |
| **DUT** | Device Under Test |
| **ESL** | Equivalent Series Inductance |
| **ESR** | Equivalent Series Resistance |
| **GBF** | Générateur de basses fréquences |
| **Grand Master (GM)** | Référence temporelle principale dans un réseau PTP |
| **ISR** | Interrupt Service Routine |
| **NIC** | Network Interface Controller |
| **NTP** | Network Time Protocol|
| **PHC** | PTP Hardware Clock |
| **PHY** | Physical Layer chip |
| **PPK2** | Power Profiler Kit II |
| **PPS** | Pulse Per Second |
| **PTP** | Precision Time Protocol (IEEE 1588) |
| **SBC** | Single-Board Computer |
| **SoC** | System on a Chip |
| **Shunt** | Résistance de mesure pour ampèremètre |
| **SYNC_OUT** | Sortie de synchronisation matérielle |

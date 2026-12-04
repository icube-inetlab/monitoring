# Power Monitoring Documentation

This directory contains documentation related to the monitoring system, including test reports, validation procedures, and configuration guides.

## Contents

### Main Documentation Files

- **`monitoring_FR.md`** - The project report, in French. First written while developing the original,
  PPK2-only version of the software, to present the timestamping architecture and its experimental
  validation protocol; kept up to date with the current architecture, it focuses on validation and on
  the reasons behind the design choices. The reference documentation of the software is the
  [README](../README.md) and [docs/](../docs/).

- **`config_FR.md`** / **`config_EN.md`** - Everything related to PTP (Precision Time Protocol) configuration for both Grandmaster (GM) and slave devices, available in French and English.

### Images, Data and Code

- **`pics/`** - Images, diagrams, and visual documentation:
  - Architecture diagrams
  - PTP timing measurements
  - Test results screenshots
  - Circuit diagrams and schematics
  - Experimental data visualizations
- **`data/`** - CSV capture files referenced by the test reports.
- **`code/`** - Auxiliary device code used in the experiments (e.g. the LoPy 4 sync sketch).

## Language Note

`monitoring_FR.md` is currently available in French only; an English translation will be provided in the future. The PTP configuration guide is available in both French (`config_FR.md`) and English (`config_EN.md`).

### Author

Yacine Zemali - ICube Laboratory

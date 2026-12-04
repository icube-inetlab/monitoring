# Third-Party Notices

This project incorporates source code from third-party open-source components,
and its PicoScope driver depends at run time on third-party components it does
not redistribute. The components and the obligations attached to them are listed
below.

This document records observable facts about provenance and licensing. It is
not legal advice.

---

## ppk2-api-python

- **Component**: ppk2-api-python (unofficial Python API for the Nordic
  Semiconductor Power Profiler Kit II)
- **Source repository**: https://github.com/IRNAS/ppk2-api-python
- **Upstream file**: `src/ppk2_api/ppk2_api.py`
- **Copyright**: Institute IRNAS and contributors
- **License**: GNU General Public License v2.0 (GPL-2.0)
  (see https://www.gnu.org/licenses/old-licenses/gpl-2.0.en.html)

### Where it is used in this project

- The PPK2 driver is **not vendored** in this (BSD-3-Clause) repository. It lives
  in a **separate GPL-2.0 repository** and is consumed here as a **git submodule**
  mounted at `ppk2/` (see `.gitmodules`). The submodule's own `LICENSE` (GPL-2.0)
  ships with it.
- The submodule's `ppk2.py` is **derived from** the upstream `ppk2_api.py`. A
  large part of it (notably the `PPK2_API`, `PPK2_Command` and `PPK2_Modes`
  classes and the ADC/calibration conversion code) is copied from the upstream
  project, with modifications.

### Modifications made in this project

Relative to the upstream `ppk2_api.py`:

- Type annotations were modernized (PEP 585 built-in generics, `X | None`).
- The `PPK_Fetch` (threading) and `PPK2_MP` (multiprocessing) classes were
  **removed**; this project implements its own multiprocessing acquisition
  pipeline in `monitor.py` / `reader/` / `data_collector/`.
- An `EfficientSerial` helper class was **added**.
- `digital_channels()` was reduced from 8 channels to the 2 channels used here.
- `_read_metadata()` was modified to accumulate bytes until the `END` marker
  (robust metadata read on slower USB CDC links) and to decode tolerantly.
- Serial read/buffer sizes were adjusted and assorted robustness fixes applied
  (the driver's README lists the changes by month, and its Git history dates
  each one).

The ADC-to-current conversion (`get_adc_result`), source-voltage conversion
(`_convert_source_voltage`) and most low-level helpers are functionally
unchanged from the upstream code.

### License obligation note (factual, not legal advice)

The PPK2 driver is licensed under **GPL-2.0**, a copyleft license (version 2
only: upstream grants no "or any later version" option), and is kept in its own
repository (consumed here as a submodule) so that this repository's tree contains
no GPL-licensed source -- only a reference to it. The top-level `LICENSE` of this
repository remains **BSD-3-Clause**, which is compatible with GPL-2.0.

This project imports the driver in the same process, so a distribution that
includes `ppk2/` (a recursive clone, an archive from `make-archive.sh`, an image
built with the `ppk2` driver) is treated as a combined work under GPL-2.0 as a
whole. Each BSD-3-Clause file in it keeps its own terms and may be reused alone
on them. Such a distribution is Python source and carries the driver's
`LICENSE`. See ADR 0002, amendment 1. This note states observable facts and the
project's position only and is not legal advice.

---

## picoscope-api-python (the PicoScope 2000A MSO driver)

- **Component**: the PicoScope 2000A MSO driver, written for this project;
  consumed as the git submodule `picoscope_mso/`
- **Source repository**: [icube-inetlab/picoscope-api-python](https://github.com/icube-inetlab/picoscope-api-python)
- **Copyright**: Copyright (c) 2026, Yacine Zemali and ICube Laboratory
- **License**: BSD-3-Clause, in `picoscope_mso/LICENSE`

### Where it is used in this project

- `drivers/picoscope_adapter.py` imports it; the driver registry loads that
  adapter for `--driver picoscope`, and tries to for `--list-drivers`. No other
  application module imports it.
- The driver builds on the first PicoScope 2205 MSO acquisition, written by
  Yann Florance (ICube Laboratory) for this project. `ACKNOWLEDGEMENTS.md`
  credits them as the author of that acquisition.
- The `picoscope` extra installs its Python dependencies, picosdk and NumPy;
  it also needs Pico's native `libps2000a`. The two Pico Technology components
  are listed below.

---

## picosdk (Pico Technology Python wrappers)

- **Component**: picosdk, Pico Technology's Python wrappers for its PicoSDK C
  libraries
- **Source repository**: https://github.com/picotech/picosdk-python-wrappers
- **Release used**: `picosdk` 1.1 from PyPI, pinned in the `picoscope` extra of
  `pyproject.toml`
- **Copyright**: Copyright (c) 2018-2019 Pico Technology Ltd.
- **License**: ISC (the `LICENSE.md` shipped with the package)

### Where it is used in this project

- It is **not vendored**: the `picoscope` extra installs it as a Python
  dependency (`uv sync --extra picoscope`), only where the PicoScope driver is
  wanted.
- The PicoScope driver, a separate BSD-3-Clause repository consumed as the git
  submodule `picoscope_mso/`, imports it at run time (`picoscope_mso/sdk.py`).
  Neither repository contains its source.

---

## libps2000a (Pico Technology PicoSDK native library)

- **Component**: libps2000a, Pico Technology's proprietary native driver for
  the PicoScope 2000A series ("A API"), distributed in binary form
- **Source**: Pico Technology's packages (for example the Debian package
  `libps2000a` from `https://labs.picotech.com/picoscope7/debian/`)
- **Copyright**: (C) 2007-2014 Pico Technology Limited (as stated by the
  `libps2000a` 2.2.158 package)
- **License**: Pico Technology's end-user license, shipped with the package
  (`/usr/share/doc/libps2000a/copyright`). Among its conditions: the software
  is licensed, not sold, to the person who installs it; it is for use only with
  Pico products or with data collected using them; access is limited to persons
  informed of the conditions; mission-critical use (for example life-support
  systems) is excluded.

### Where it is used in this project

- It is **never redistributed**: it is in neither this repository nor the
  driver submodule, and the default Docker image (`DRIVERS=ppk2`) does not
  contain it. Each host that runs the PicoScope driver installs it from Pico's
  packages, and picosdk loads it at run time. An image built with
  `DRIVERS=picoscope` installs it from Pico's repository at build time: such an
  image is built on the node that runs it and never published
  (`docker/Dockerfile`).

### License obligation note (factual, not legal advice)

Pico's license is granted to the person who installs `libps2000a`; this project
neither ships nor sublicenses it. This note states observable facts only and is
not legal advice.

## adecwatts-api-python (the Adecwatts MV2 / 6I driver)

- **Component**: the read-only driver for the Adecwatts MV2 master and its 6I
  extensions, written for this project (ADR 0021)
- **Source repository**:
  [icube-inetlab/adecwatts-api-python](https://github.com/icube-inetlab/adecwatts-api-python),
  consumed here as the git submodule `adecwatts/`
- **Copyright**: Copyright (c) 2026, Yacine Zemali and ICube Laboratory
- **License**: BSD-3-Clause, as this project

### Where it is used in this project

- `drivers/adecwatts_adapter.py` imports it when `--driver adecwatts` is
  selected; nothing else does.
- Its frame description (`adecwatts/docs/protocol.md`) was reconstructed from
  read-only sources (the vendor's reader, a desk audit and an earlier
  investigation), none of which is included in the driver or in this project.
- Its only runtime dependency, pyserial (BSD-3-Clause), is installed by the
  `adecwatts` extra (`uv sync --extra adecwatts`), not vendored.

## mcp39f-api-python (the MCP39F511N driver)

- **Component**: the read-only MCP39F511N mains-meter driver, written for
  this project; consumed as the git submodule `mcp39f/`
- **Source repository**:
  [icube-inetlab/mcp39f-api-python](https://github.com/icube-inetlab/mcp39f-api-python)
- **Copyright**: Copyright (c) 2026, Yacine Zemali and ICube Laboratory
- **License**: BSD-3-Clause, in `mcp39f/LICENSE`
- `drivers/mcp39f_adapter.py` imports it only when selected. Register units
  come from required configuration, never inferred calibration defaults.
- Its only runtime dependency, pyserial (BSD-3-Clause), is installed by the
  `mcp39f` extra and is not vendored. Protocol references and provenance are
  recorded in `mcp39f/docs/protocol.md`.

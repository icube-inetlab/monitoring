# ADR 0002 -- PPK2 driver as a separate GPL-2.0 submodule

Status: Accepted (phase 1); amendment 1 (2026-11-12) settles the license
question; phase 2 done by ADR 0025 (2026-12-04)

## Context

The PPK2 serial driver (`ppk2/ppk2.py`) is **derived from**
[IRNAS/ppk2-api-python](https://github.com/IRNAS/ppk2-api-python), which is
licensed under **GPL-2.0** (a copyleft license). Large parts -- notably the
ADC/calibration conversion -- are copied near-verbatim. This project's own code is
**BSD-3-Clause**. Vendoring the GPL driver directly into the BSD tree produced an
apparent license conflict (GPL source inside a BSD-declared repository).

## Decision

Move the driver out of the main tree into its **own GPL-2.0 repository**
(`forge.icube.unistra.fr/icube-inetlab/ppk2-api-python`, shipping its own GPL-2.0
`LICENSE`) and consume it in `monitoring` as a **git submodule** mounted at
`ppk2/`. The submodule uses a **relative URL** (`../ppk2-api-python.git`) so it
inherits the parent's transport (HTTPS/SSH) for `install.sh` and CI.

Provenance and modifications are recorded in
[`THIRD_PARTY_NOTICES.md`](../../THIRD_PARTY_NOTICES.md) and attribution in
`ACKNOWLEDGEMENTS.md`.

## Consequences

- The `monitoring` tree contains **no GPL source** -- only a gitlink (the "pin").
  Each repository's licensing is internally self-consistent. Imports are
  unchanged (`from ppk2 import PPK2_API`).
- Cloning and CI must handle submodules: `git clone --recurse-submodules`,
  `GIT_SUBMODULE_STRATEGY: recursive`. CI also needs the driver project to
  authorize the parent project's job token (on the GitLab forge of the time;
  the public GitHub repositories need none, ADR 0025).
- Pushing requires ordering: **push the driver first**, then `monitoring` (which
  pins a driver commit that must already exist on the remote).
- **License question:** whether a program importing the GPL-2.0 driver forms a
  combined work subject to GPL-2.0 was left open here; amendment 1 settles it.
- **Phase 2 (deferred):** replace the forge-hosted repo with an
  official GitHub fork of IRNAS preserving upstream history, then repoint the
  submodule (the URL becomes absolute → revisit CI auth and `install.sh`).
  *Done by ADR 0025:* the fork keeps the name `ppk2-api-python` under the same
  owner as this project, so the URL stays relative.

## Amendment 1 (maintainer, 2026-11-12): the license position

Context: the open question above had to be settled before the public release.
Upstream IRNAS states "GPL V2" with no "or any later version" option (its README,
`LICENSE` and PyPI classifier), so the driver is under GPL-2.0, version 2 only.
BSD-3-Clause is compatible with GPL-2.0.

Decision: this project stays **BSD-3-Clause**.

- Its own files stay BSD-3-Clause; anyone may reuse them on those terms without
  the driver.
- `drivers/ppk2_adapter.py` imports the driver in the same process, so a
  distribution that includes `ppk2/` (a recursive clone, an archive from
  `make-archive.sh`, an image built with the `ppk2` driver) is treated as a
  combined work under GPL-2.0 as a whole. Each BSD-3-Clause file in it keeps its
  own terms.
- Each such distribution is Python source and carries the driver's `LICENSE`,
  which meets GPL-2.0's source and license-text duties. A PicoScope- or
  Adecwatts-only deployment never imports the driver (ADR 0013).
- The driver's modified file states who changed it and since when, and points at
  the Git history for each change's date (GPL-2.0 section 2(a)).
- Rejected: relicensing this project to GPL-2.0. It grants no permission the
  combination needs, ends proprietary reuse of this project's own code, and, at
  version 2 only, rules out combining with Apache-2.0, GPL-3.0-only or LGPL-3.0
  code.
- Rejected: a permissive driver. Nordic's `pc-nrfconnect-ppk` is not a permissive
  source (`LicenseRef-Nordic-4-Clause`: use with Nordic ICs only, binary
  redistribution only), and a clean-room rewrite of the frozen calibration core
  (ADR 0003) is out of proportion.

This records the project's reading of the licenses; it is not legal advice.

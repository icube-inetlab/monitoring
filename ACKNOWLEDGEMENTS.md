# Acknowledgements

This project builds on the work of the open-source community.

## ppk2-api-python (Institute IRNAS)

The PPK2 serial driver used by this project -- kept in a separate GPL-2.0
repository and consumed here as a git submodule mounted at `ppk2/` -- is derived
from the **ppk2-api-python** project, an unofficial Python API for the Nordic
Semiconductor Power Profiler Kit II:

- Repository: https://github.com/IRNAS/ppk2-api-python
- Author: Institute IRNAS and contributors
- License: GNU General Public License v2.0 (GPL-2.0)

We gratefully acknowledge Institute IRNAS and the project's contributors for
making this API available. The low-level PPK2 communication and the
ADC/calibration conversion logic used here originate from their work.

Please refer to [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for the precise
provenance, the modifications made, and the applicable license obligations.

> Note: "IRNAS" is the name and mark of Institute IRNAS. It is referenced here
> only to attribute the original work, not to imply any endorsement.

## PicoScope acquisition (Yann Florance, ICube Laboratory)

Yann Florance (ICube Laboratory) wrote the first PicoScope 2205 MSO acquisition
for this project. The PicoScope driver -- kept in the separate BSD-3-Clause
repository `picoscope-api-python` and consumed here as a git submodule mounted
at `picoscope_mso/` -- builds on that work. We thank Yann Florance for this groundwork.

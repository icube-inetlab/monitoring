"""Accepted ranges and defaults for the acquisition parameters, and the
constants a --hold session shares with the service.

Single source of truth for the bounds that both entry points enforce:

* ``monitor`` -- the CLI, and the final authority: it re-validates every value
  whatever produced it. The source voltage is checked against the selected
  driver's capabilities, which the PPK2 adapter takes from here.
* ``service.protocol`` -- pre-validates the JSON commands so the service can
  answer with a clean error instead of spawning a subprocess that will exit 1.

The two used to carry their own copies of these numbers, which could drift apart
silently. This module holds nothing but constants and imports the standard
library only, so the service side keeps its property of being testable without
the PPK2 driver or the GPIO stack.
"""

import signal

# Source voltage the PPK2 can be asked to produce, in millivolts.
VOLTAGE_MIN_MV = 800
VOLTAGE_MAX_MV = 5000
DEFAULT_VOLTAGE_MV = 5000

# Requested output rows per second (-s). The upper bound is the PPK2's full
# sampling rate, at which every sample is a row (in PPS/PTP mode, one per sample
# of the PPS period: ADR 0026); the collector averages down to any lower value.
SAMPLES_MIN = 1
SAMPLES_MAX = 100_000
DEFAULT_SAMPLES = 100_000
# The Adecwatts MV2's largest -s (ADR 0021): a value per mains half-cycle,
# 100 per second at 50 Hz. Omitted, a records driver writes every value.
ADECWATTS_SAMPLES_MAX = 100
# The MCP39F511N's largest -s (ADR 0024): one result per line cycle, 50 per
# second at 50 Hz; -s picks the chip's accumulation interval.
MCP39F_SAMPLES_MAX = 50

# Measurement modes. ampere_meter is the default as a fail-safe: forgetting the
# option must not make the PPK2 source voltage into an externally-powered DUT
# (see ADR 0007).
MODES = ("source_meter", "ampere_meter")
DEFAULT_MODE = "ampere_meter"

# The PicoScope's CH A input range, +/- millivolts; the unit's model lists the
# ranges it accepts. With the nominal sensor (0.025 ohm shunt, gain 12, i.e.
# 0.3 V per ampere), +/-1 V spans +/-3.3 A (ADR 0013, 2.3).
PICO_DEFAULT_RANGE_MV = 1000

# A --hold session (ADR 0014): the only mode it runs acquisitions in (a
# source-meter hold is the maintainer's decision, not taken), and the signal
# the service sends it to abort the acquisition running inside it (SIGTERM to
# its workers on the first, SIGKILL on the next).
HOLD_ACQUISITION_MODE = "ampere_meter"
HOLD_ABORT_SIGNAL = signal.SIGUSR2

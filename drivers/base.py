"""Device-agnostic interface between the pipeline and a driver (ADR 0013, 2.1).

A ``Driver`` detects and opens units. The open unit, a ``Device``, is then used
from three processes, and each of its methods belongs to exactly one of them:
the parent powers, starts and closes it, the reader pulls raw chunks from it,
and the collector decodes those chunks. A device may therefore keep state per
process, as the PPK2's decoder does when a sample straddles two reads. A device
whose hardware must not be touched from the parent (the PicoScope SDK) does its
open, configuration and teardown in ``reader_session()`` instead.

Contract of the samples pipeline: every device delivers 100 000 samples per
second, current in microamperes as floats, D0 carrying the PPS and D1 the
serialized Unix time. Timestamping belongs to the pipeline, not to a driver.

A driver of the records pipeline (ADR 0021; ``registry.pipeline_of``) instead
timestamps and formats its own lines: :class:`RecordDriver` and
:class:`RecordDevice`. The pipeline only writes those lines out.

Failures are reported as :class:`drivers.errors.MonitoringDriverError`
subclasses. This module imports the standard library only, so it stays
importable whichever drivers are installed, including none.
"""

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Protocol

# One raw read, as the device produced it. Opaque to the pipeline: only the
# device that read it decodes it. It travels from the reader process to the
# collector process, so it must be picklable.
Chunk = Any

# The line formats of a records driver (monitor.py --format, the service's
# ``format``); a samples driver writes legacy lines only (ADR 0021).
OUTPUT_FORMATS = ("legacy", "rich")
DEFAULT_OUTPUT_FORMAT = "legacy"


@dataclass(frozen=True)
class DeviceInfo:
    """A connected unit, as detection reports it.

    Plain data, so it can cross a process boundary: the PicoScope is detected in
    a short-lived helper process.
    """

    driver: str
    model: str
    serial: str
    # How the host addresses the unit (the PPK2's serial port); None when the
    # driver opens units by serial alone.
    location: str | None


@dataclass(frozen=True)
class DriverCapabilities:
    """What a driver can do, checked against the options before any hardware is touched."""

    sample_rate_hz: int
    # Measurement modes the driver accepts for -m.
    modes: tuple[str, ...]
    # (min, max) source voltage in millivolts; None if the driver cannot supply
    # the DUT.
    source_voltage_mv: tuple[int, int] | None
    # Whether the driver can switch DUT power (--power-only needs it).
    dut_power_control: bool
    # (min, max) of -s for a records driver (ADR 0021); None for a samples
    # driver, whose bounds are limits.SAMPLES_MIN and SAMPLES_MAX.
    samples_range: tuple[int, int] | None = None
    # Whether a run requires a driver configuration file (--driver-config).
    config_file: bool = False
    # Whether a run can select channel ids (--channels).
    channel_selection: bool = False


@dataclass(frozen=True)
class DeviceSettings:
    """The run options a driver applies when it opens a unit.

    None means the option does not apply to the selected driver. The values are
    checked against :class:`DriverCapabilities` before :meth:`Driver.open`.
    """

    mode: str | None = None
    source_voltage_mv: int | None = None
    # The PicoScope's (--pico-*): the CH A input range, +/- millivolts, and the
    # current sensor's transfer function, its shunt resistance in ohms and the
    # gain of the amplifier between the shunt and CH A.
    range_mv: int | None = None
    shunt_ohm: float | None = None
    gain: float | None = None
    # The driver's configuration file (--driver-config) and selected channel
    # ids (--channels), when its capabilities allow them (ADR 0023).
    config_path: str | None = None
    # A records driver's line format (legacy or rich).
    output_format: str | None = None
    channels: str | None = None
    # A records driver's output rows per second (-s; None: every value).
    rows_per_s: int | None = None


class Device(Protocol):
    """An open unit; each method is called from one process only."""

    # Samples per second the unit delivers. The collector refuses a device that
    # declares a rate other than the contract's (see the module docstring).
    sample_rate_hz: int

    # Parent process.

    def power_on(self) -> None:
        """Switch DUT power on; a no-op without ``dut_power_control``."""

    def power_off(self) -> None:
        """Switch DUT power off; a no-op without ``dut_power_control``."""

    def start(self) -> None:
        """Start measuring, before the reader takes its first read."""

    def stop(self) -> None:
        """Stop measuring, once the reader has left its loop."""

    def close(self) -> None:
        """Release the unit."""

    # Reader process.

    def reader_session(self) -> AbstractContextManager[None]:
        """Bracket the reads: set up on entry, tear down on exit, error included."""

    def read(self) -> Chunk:
        """Return the next raw chunk; called in a loop inside ``reader_session()``."""

    # Collector process.

    def decode(self, chunk: Chunk) -> tuple[list[float], list[int], list[int]]:
        """Return ``(current_uA, d0, d1)`` for one chunk, one entry per sample.

        May keep state between calls, such as a sample split across two chunks.
        """


class Driver(Protocol):
    """A kind of acquisition hardware, registered under ``name``."""

    name: str
    capabilities: DriverCapabilities

    def detect(self) -> list[DeviceInfo]:
        """List the connected units of this driver."""

    def open(self, info: DeviceInfo, settings: DeviceSettings) -> Device:
        """Open the unit ``info`` names and apply ``settings`` to it."""


class RecordDevice(Protocol):
    """An open unit of a records driver (ADR 0021); each method is called from one process only.

    The device timestamps and formats its own lines; the pipeline writes them
    out unchanged.
    """

    # Whether its lines take a plain "\n" terminator in every sink (the rich
    # format); False keeps the legacy terminators (sinks.make_sink).
    plain_lines: bool

    # Parent process.

    def power_on(self) -> None:
        """A no-op: a records driver does not switch DUT power."""

    def power_off(self) -> None:
        """A no-op: a records driver does not switch DUT power."""

    def start(self) -> None:
        """Start measuring, before the reader takes its first read."""

    def stop(self) -> None:
        """Stop measuring, once the reader has left its loop."""

    def close(self) -> None:
        """Release the unit."""

    # Reader process.

    def reader_session(self) -> AbstractContextManager[None]:
        """Bracket the reads: set up on entry, tear down on exit, error included."""

    def read(self) -> Chunk:
        """Return the next item for :meth:`lines` within 0.5 s, so a stop is never held up.

        The item is a raw chunk, or, once, when the port failed, a marker of
        the device's own that :meth:`lines` turns into the output's end; the
        call after it raises.

        Raises:
            DeviceInitError: the port failed; the reader sends it to the parent.
        """

    # Collector process.

    def lines(self, chunk: Chunk) -> list[str]:
        """Return the complete output lines ``chunk`` produced, without terminator."""

    def final_lines(self) -> list[str]:
        """Return the lines held back until the end of the run (the summary last)."""


class RecordDriver(Protocol):
    """A records driver (ADR 0021), registered under ``name``.

    ``detect`` takes the run's settings: its units are listed in the driver's
    configuration file.
    """

    name: str
    capabilities: DriverCapabilities

    def detect(self, settings: DeviceSettings) -> list[DeviceInfo]:
        """List the connected units of this driver."""

    def open(self, info: DeviceInfo, settings: DeviceSettings) -> RecordDevice:
        """Open the unit ``info`` names and apply ``settings`` to it."""

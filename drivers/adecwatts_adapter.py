"""The Adecwatts MV2 / 6I mains wattmeter behind the records interface (ADR 0021).

``DRIVER`` is what :func:`drivers.registry.load_driver` returns for
``adecwatts``. Its units are the ``[[device]]`` entries of the TOML
configuration the run names (``--driver-config``). The driver package (the
``adecwatts`` submodule) reads, decodes, timestamps and formats the stream;
this adapter selects the channels, checks the port, and maps the driver's
failures to the errors of :mod:`drivers.errors`, with the hint that fixes each.

:class:`AdecwattsDevice` implements :class:`drivers.base.RecordDevice`. Its
port is opened read-only and exclusively in the parent, which probes it, and
reaches the reader through ``fork``, as the PPK2's does; the collector builds
the driver's pipeline at its first chunk, so the run's clock anchor and its
``run`` record belong to the run, not to the open; the pipeline dates the run
from that chunk's read (its ``start_mono_ns``). The device streams by
itself and its DUT is mains-powered: starting and DUT power are no-ops;
stopping releases the port (below).
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum

from adecwatts.averaging import check_rows_per_s
from adecwatts.config import Config as AdecwattsConfig
from adecwatts.config import Device as AdecwattsUnit
from adecwatts.config import load_config
from adecwatts.errors import (
    ConfigError,
    PortError,
    PortNotFoundError,
    ProbeError,
    TopologyMismatchError,
    UsageError,
)
from adecwatts.measure import Selection, parse_channel_ids, select
from adecwatts.pipeline import Pipeline
from adecwatts.probe import PROBE_FRAMES, PROBE_SECONDS, check_probe, probe
from adecwatts.protocol.constants import FRAMES_PER_S
from adecwatts.transport import Chunk, SerialPort
from drivers.base import DEFAULT_OUTPUT_FORMAT, DeviceInfo, DeviceSettings, DriverCapabilities
from drivers.errors import DeviceInitError, DeviceNotFoundError, DriverConfigurationError
from limits import ADECWATTS_SAMPLES_MAX

# The registry name of this driver, as its errors report it.
NAME = "adecwatts"
# Detection reports every unit under this name: the master is what the port
# and the serial number identify.
MODEL = "MV2"
# One frame per mains half-cycle at 50 Hz, the only mains frequency the driver
# accepts; the 6I values come at this rate, the master's at a quarter of it.
SAMPLE_RATE_HZ = FRAMES_PER_S


class Marker(Enum):
    """What the reader queues besides chunks; an Enum member stays itself through the queue's pickling."""

    PORT_LOST = "adecwatts:port_lost"


# What the reader queues, once, when the port fails mid-run: the collector
# then ends the pipeline with this end reason, and the next read raises.
PORT_LOST = Marker.PORT_LOST
END_REASON_PORT_LOST = "port_lost"
# Every other run ends on the reader's SIGALRM (-t or --stop).
END_REASON_STOPPED = "signal"

HINT_CONFIG = "see adecwatts/docs/configuration.md"
HINT_TOPOLOGY = ("declare the modules the master found at boot, the 6I in ascending serial "
                 "number; then check the RJ chain and power-cycle the master with USB connected")


def _config_error(error: Exception) -> DriverConfigurationError:
    return DriverConfigurationError(str(error), driver=NAME, model=MODEL, hint=HINT_CONFIG)


def _port_error_as[E: (DeviceNotFoundError, DeviceInitError)](kind: type[E],
                                                                error: PortError) -> E:
    """A port failure as a driver error of ``kind``, naming the port and its hint."""
    return kind(f"{error.port}: {error.detail}", driver=NAME, model=MODEL, hint=error.hint or None)


def _port_error(error: PortError) -> DeviceNotFoundError | DeviceInitError:
    """A port failure as the driver error it means: a missing port, or one that cannot be used."""
    if isinstance(error, PortNotFoundError):
        return _port_error_as(DeviceNotFoundError, error)
    return _port_error_as(DeviceInitError, error)


def _lost_port_error(error: PortError) -> DeviceInitError:
    """A port failure while reading: the run cannot go on, whatever the kind (a vanished port too)."""
    return _port_error_as(DeviceInitError, error)


def _load(settings: DeviceSettings) -> AdecwattsConfig:
    """The configuration the run names."""
    if settings.config_path is None:
        raise DriverConfigurationError("no configuration file given (--driver-config)",
                                       driver=NAME, model=MODEL, hint=HINT_CONFIG)
    try:
        return load_config(settings.config_path)
    except ConfigError as error:
        raise _config_error(error) from error


def _selection(unit: AdecwattsUnit, settings: DeviceSettings) -> Selection:
    """The channels and series the run writes, checked before the port is opened."""
    try:
        ids = None if settings.channels is None else parse_channel_ids(settings.channels)
        if settings.rows_per_s is not None:
            check_rows_per_s(settings.rows_per_s)
        return select(unit, settings.output_format or DEFAULT_OUTPUT_FORMAT, ids)
    except (ConfigError, UsageError) as error:
        raise _config_error(error) from error


class AdecwattsDevice:
    """An open, probed MV2 as a :class:`drivers.base.RecordDevice`."""

    def __init__(self, port: SerialPort, selection: Selection, rows_per_s: int | None) -> None:
        self.port = port
        self.selection = selection
        self.rows_per_s = rows_per_s
        # Rich lines are one JSON record each, ended by "\n" alone.
        self.plain_lines = selection.fmt == "rich"
        # The reader's: the port failure it reported, raised on the next read.
        self._lost: DeviceInitError | None = None
        # The collector's: built at its first chunk (module docstring).
        self._pipeline: Pipeline | None = None

    # Parent process.

    def power_on(self) -> None:
        """A no-op: the DUT is mains-powered."""

    def power_off(self) -> None:
        """A no-op: the DUT is mains-powered."""

    def start(self) -> None:
        """A no-op: the device streams by itself."""

    def stop(self) -> None:
        """Release the port: the reader has left it, and the run is over.

        The device streams by itself, so there is nothing to stop. Its
        exclusive mode (TIOCEXCL) would otherwise stay set until every
        process holding the port has exited, refusing the next run's open
        meanwhile (on a pty, as long as its master is open).
        """
        self.port.close()

    def close(self) -> None:
        """Release the port; a no-op once :meth:`stop` has released it."""
        self.port.close()

    # Reader process.

    @contextmanager
    def reader_session(self) -> Iterator[None]:
        """Drop the input buffered since the probe; after the reads, raise a port failure they met.

        The port buffers about 210 ms of stream, which the run would otherwise
        start on. A run stopped right after the reader queued :data:`PORT_LOST`
        still fails with that error.
        """
        try:
            self.port.reset_input()
        except PortError as error:
            raise _port_error(error) from error
        yield
        if self._lost is not None:
            raise self._lost

    def read(self) -> Chunk | Marker:
        """Return the next chunk within the port's 0.1 s timeout (an empty one if it was silent).

        A port failure is returned once as :data:`PORT_LOST`, so the collector
        ends the run's output with it; the next call raises it.
        """
        if self._lost is not None:
            raise self._lost
        try:
            return self.port.read()
        except PortError as error:
            self._lost = _lost_port_error(error)
            return PORT_LOST

    # Collector process.

    def lines(self, chunk: Chunk | Marker) -> list[str]:
        """The complete lines ``chunk`` produced; the last lines once the port was lost."""
        if chunk is PORT_LOST:
            return self._collector_pipeline(None).finish(END_REASON_PORT_LOST)
        pipeline = self._collector_pipeline(chunk.t_mono_ns)
        return pipeline.feed(chunk.data, chunk.t_mono_ns)

    def final_lines(self) -> list[str]:
        """The lines held back to the end (the rich summary last); none after a lost port."""
        return self._collector_pipeline(None).finish(END_REASON_STOPPED)

    def _collector_pipeline(self, first_mono_ns: int | None) -> Pipeline:
        """The run's pipeline, built at its first call, dated from ``first_mono_ns`` if given."""
        if self._pipeline is None:
            self._pipeline = Pipeline(self.selection, self.rows_per_s, start_mono_ns=first_mono_ns)
        return self._pipeline


class AdecwattsDriver:
    """The Adecwatts MV2 master with its 6I extensions, registered as ``adecwatts``."""

    name = NAME
    capabilities = DriverCapabilities(
        sample_rate_hz=SAMPLE_RATE_HZ,
        modes=(),
        source_voltage_mv=None,
        dut_power_control=False,
        samples_range=(1, ADECWATTS_SAMPLES_MAX),
        config_file=True,
        channel_selection=True,
    )

    def detect(self, settings: DeviceSettings) -> list[DeviceInfo]:
        """Return the configuration's devices whose port exists; the serial is the master's."""
        return [DeviceInfo(driver=NAME, model=MODEL, serial=unit.serial_number, location=unit.port)
                for unit in _load(settings).devices if os.path.exists(unit.port)]

    def open(self, info: DeviceInfo, settings: DeviceSettings) -> AdecwattsDevice:
        """Select the channels, open the port of the unit ``info`` names and probe it.

        Raises :class:`DriverConfigurationError` for the configuration or the
        selection, :class:`DeviceNotFoundError` if the port is gone, and
        :class:`DeviceInitError` if it cannot be used, carries no frame, or
        carries another block count than the configuration declares.
        """
        try:
            unit = _load(settings).device(info.serial)
        except UsageError as error:
            raise _config_error(error) from error
        selection = _selection(unit, settings)
        try:
            port = SerialPort(unit.port)
        except PortError as error:
            raise _port_error(error) from error
        try:
            check_probe(probe(port, PROBE_SECONDS, PROBE_FRAMES), unit)
        except BaseException as error:
            port.close()
            if isinstance(error, PortError):
                raise _port_error(error) from error
            if isinstance(error, ProbeError):
                hint = HINT_TOPOLOGY if isinstance(error, TopologyMismatchError) else None
                raise DeviceInitError(str(error), driver=NAME, model=MODEL, hint=hint) from error
            raise
        return AdecwattsDevice(port, selection, settings.rows_per_s)


DRIVER = AdecwattsDriver()

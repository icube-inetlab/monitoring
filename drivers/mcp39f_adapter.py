"""The MCP39F511N mains meter behind the records interface (ADR 0021).

The parent opens and probes the configured port without writing to it (a
check stays read-only). A run's start sets the chip's accumulation interval N
to the one the run's -s picks (ADR 0024), before the workers fork. The reader
process polls it into picklable readings; the collector timestamps and formats
those readings through the driver's own pipeline. The meter and DUT are
mains-powered, so switching DUT power is a no-op. Stopping releases the port.
"""

import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from enum import Enum

from drivers.base import DEFAULT_OUTPUT_FORMAT, DeviceInfo, DeviceSettings, DriverCapabilities
from drivers.errors import (
    DeviceInitError,
    DeviceNotFoundError,
    DriverConfigurationError,
    UnsupportedModelError,
)
from limits import MCP39F_SAMPLES_MAX
from mcp39f.averaging import check_rows_per_s
from mcp39f.config import Config as Mcp39fConfig
from mcp39f.config import Device as Mcp39fUnit
from mcp39f.config import load_config
from mcp39f.device.models import Meter, accumulation_n_for
from mcp39f.device.polling import Detector, Poller, Reading
from mcp39f.errors import (
    ConfigError,
    NoAnswerError,
    PortError,
    PortNotFoundError,
    ProbeError,
    UnvalidatedError,
    UsageError,
)
from mcp39f.errors import UnsupportedModelError as Mcp39fUnsupportedModelError
from mcp39f.measure import Selection, parse_channel_ids, select
from mcp39f.pipeline import Pipeline
from mcp39f.probe import HINT_NO_ANSWER, probe, set_accumulation_n
from mcp39f.protocol.constants import ACCUMULATION_N_VALUES
from mcp39f.transport import SerialPort

NAME = "mcp39f"
MODEL = "MCP39F511N"
# Nominal result rate without -s: one result per cycle of 50 Hz mains (N=0).
SAMPLE_RATE_HZ = 50
HINT_CONFIG = "see mcp39f/docs/configuration.md"


class Marker(Enum):
    """Reader markers that retain their identity through queue pickling."""

    PORT_LOST = "mcp39f:port_lost"
    ERROR = "mcp39f:error"


PORT_LOST = Marker.PORT_LOST
ERROR = Marker.ERROR
END_REASON_PORT_LOST = "port_lost"
END_REASON_ERROR = "error"
END_REASON_STOPPED = "signal"


def _config_error(error: Exception) -> DriverConfigurationError:
    return DriverConfigurationError(str(error), driver=NAME, model=MODEL, hint=HINT_CONFIG)


def _port_error_as[E: (DeviceNotFoundError, DeviceInitError)](kind: type[E],
                                                           error: PortError) -> E:
    """Preserve the port failure's detail and actionable hint."""
    return kind(f"{error.port}: {error.detail}", driver=NAME, model=MODEL, hint=error.hint)


def _port_error(error: PortError) -> DeviceNotFoundError | DeviceInitError:
    """A missing port is not found; other port failures prevent initialization."""
    if isinstance(error, PortNotFoundError):
        return _port_error_as(DeviceNotFoundError, error)
    return _port_error_as(DeviceInitError, error)


def _lost_port_error(error: PortError) -> DeviceInitError:
    """Every port failure during a run means that the run cannot continue."""
    return _port_error_as(DeviceInitError, error)


def _probe_error(error: BaseException, unit: Mcp39fUnit) -> BaseException:
    """The monitoring error for a failure while probing or setting up the chip."""
    if isinstance(error, PortError):
        return _port_error(error)
    if isinstance(error, Mcp39fUnsupportedModelError):
        return UnsupportedModelError(str(error), driver=NAME, model=unit.model,
                                     variant=f"0x{error.id_byte:02x}", serial=unit.name)
    if isinstance(error, ProbeError):
        hint = HINT_NO_ANSWER if isinstance(error, NoAnswerError) else None
        return DeviceInitError(str(error), driver=NAME, model=unit.model, hint=hint)
    return error


def _release(port: SerialPort) -> None:
    """Close the port after a failure; a failing close must not hide that failure."""
    with suppress(OSError):
        port.close()


def _check_accumulation_n(port: SerialPort, meter: Meter) -> None:
    """Refuse, without writing, a chip whose N a run would not change (ADR 0024)."""
    if meter.accumulation_n not in ACCUMULATION_N_VALUES:
        raise UnvalidatedError(
            f"{port.path}: the chip's accumulation interval parameter is "
            f"{meter.accumulation_n}: not {ACCUMULATION_N_VALUES.start}.."
            f"{ACCUMULATION_N_VALUES.stop - 1} (cut the board's mains to reload the value "
            "of its flash)"
        )


def _load(settings: DeviceSettings) -> Mcp39fConfig:
    """Load the configuration selected by the neutral monitoring interface."""
    if settings.config_path is None:
        raise DriverConfigurationError("no configuration file given (--driver-config)",
                                       driver=NAME, model=MODEL, hint=HINT_CONFIG)
    try:
        return load_config(settings.config_path)
    except ConfigError as error:
        raise _config_error(error) from error


def _selection(unit: Mcp39fUnit, settings: DeviceSettings) -> Selection:
    """Validate channels and averaging before opening the port."""
    try:
        ids = None if settings.channels is None else parse_channel_ids(settings.channels)
        if settings.rows_per_s is not None:
            check_rows_per_s(settings.rows_per_s)
        return select(unit, settings.output_format or DEFAULT_OUTPUT_FORMAT, ids)
    except (ConfigError, UsageError) as error:
        raise _config_error(error) from error


class Mcp39fDevice:
    """An open, probed MCP39F511N as a records device."""

    def __init__(self, port: SerialPort, selection: Selection, rows_per_s: int | None,
                 meter: Meter) -> None:
        self.port = port
        self.selection = selection
        self.rows_per_s = rows_per_s
        self.meter = meter
        # The accumulation interval N the run's -s picks, set by start().
        self.accumulation_n = accumulation_n_for(rows_per_s)
        self.plain_lines = selection.fmt == "rich"
        # Reader state is built after the fork; collector state at its first reading.
        self._poller: Poller | None = None
        self._lost: DeviceInitError | None = None
        self._pipeline: Pipeline | None = None

    def power_on(self) -> None:
        """A no-op: the DUT is mains-powered."""

    def power_off(self) -> None:
        """A no-op: the DUT is mains-powered."""

    def start(self) -> None:
        """Set the run's N on the chip (ADR 0024); polling starts in the reader process.

        Writes only when the chip holds another N, then reads it back. Runs
        before the workers fork, so both inherit the meter as set. On any
        failure the port is released before the error propagates.
        """
        try:
            self.meter = set_accumulation_n(self.port, self.meter, self.accumulation_n)
        except BaseException as error:
            _release(self.port)
            mapped = _probe_error(error, self.selection.device)
            if mapped is error:
                raise
            raise mapped from error

    def stop(self) -> None:
        """Release the port after the reader has left its loop."""
        self.port.close()

    def close(self) -> None:
        """Release the port; safe after stop has already released it."""
        self.port.close()

    @contextmanager
    def reader_session(self) -> Iterator[None]:
        """Build the poller in the reader process and report a port failure on exit."""
        detector = Detector(self.meter.accumulation_n, self.selection.device.mains_hz,
                            write=self.meter.write)
        self._poller = Poller(self.port, detector)
        yield
        if self._lost is not None:
            raise self._lost

    def read(self) -> Reading | Marker:
        """Return one poll, or a marker once before raising the run's failure.

        The port lost, or the chip found at an N outside 0..4 (a restart that
        loaded it from flash), ends the run.
        """
        if self._lost is not None:
            raise self._lost
        assert self._poller is not None
        try:
            return self._poller.poll()
        except PortError as error:
            self._lost = _lost_port_error(error)
            return PORT_LOST
        except ProbeError as error:
            self._lost = DeviceInitError(f"{self.port.path}: {error}", driver=NAME, model=MODEL)
            return ERROR

    def lines(self, chunk: Reading | Marker) -> list[str]:
        """Format one reading, or end the output when the run failed."""
        if chunk is PORT_LOST:
            return self._collector_pipeline(None).finish(END_REASON_PORT_LOST)
        if chunk is ERROR:
            return self._collector_pipeline(None).finish(END_REASON_ERROR)
        return self._collector_pipeline(chunk.t_mono_ns).feed(chunk)

    def final_lines(self) -> list[str]:
        """Flush averaged rows and the rich summary once, including an empty run."""
        return self._collector_pipeline(None).finish(END_REASON_STOPPED)

    def _collector_pipeline(self, first_mono_ns: int | None) -> Pipeline:
        """Anchor the run at its first reading and include the probe's metadata."""
        if self._pipeline is None:
            self._pipeline = Pipeline(self.selection, self.rows_per_s,
                                      start_mono_ns=first_mono_ns, meter=self.meter)
        return self._pipeline


class Mcp39fDriver:
    """Configured MCP39F511N meters registered under the mcp39f name."""

    name = NAME
    capabilities = DriverCapabilities(
        sample_rate_hz=SAMPLE_RATE_HZ,
        modes=(),
        source_voltage_mv=None,
        dut_power_control=False,
        samples_range=(1, MCP39F_SAMPLES_MAX),
        config_file=True,
        channel_selection=True,
    )

    def detect(self, settings: DeviceSettings) -> list[DeviceInfo]:
        """List configured units whose ports exist, without sending a request."""
        return [DeviceInfo(driver=NAME, model=unit.model, serial=unit.name, location=unit.port)
                for unit in _load(settings).devices if os.path.exists(unit.port)]

    def open(self, info: DeviceInfo, settings: DeviceSettings) -> Mcp39fDevice:
        """Select channels, open the named unit and probe it without writing.

        A chip whose N is outside 0..4 is refused here, so a check fails as the
        run would; the run's N is written by :meth:`Mcp39fDevice.start`.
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
            meter = probe(port)
            _check_accumulation_n(port, meter)
        except BaseException as error:
            _release(port)
            mapped = _probe_error(error, unit)
            if mapped is error:
                raise
            raise mapped from error
        return Mcp39fDevice(port, selection, settings.rows_per_s, meter)


DRIVER = Mcp39fDriver()

"""The PicoScope 2000A MSO behind the driver interface (ADR 0013).

``DRIVER`` is what :func:`drivers.registry.load_driver` returns for
``picoscope``.

This process never loads Pico's SDK (ADR 0013, addenda A1 and A3), so each worker
it forks loads one of its own. Everything that loads it runs in a helper process
(:mod:`drivers.spawn_helper`):

- importing this module checks there that the SDK loads, so the import fails,
  and the registry reports why, wherever the driver is not installed: the
  ``picoscope_mso`` submodule not checked out, the ``picoscope`` extra (picosdk,
  numpy) missing, or libps2000a not found or not loadable;
- :meth:`PicoScopeDriver.detect` finds and identifies the units there, and
  returns them as :class:`PicoScopeUnit`.

:meth:`PicoScopeDriver.open` touches no hardware: detection has already opened
each unit to identify it. The reader process opens it again and streams it
(:meth:`PicoScopeDevice.reader_session`, S12), loading the SDK itself; the
collector converts each read to microamperes and extracts D0 and D1
(:meth:`PicoScopeDevice.decode`), loading numpy itself.
"""

import logging
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

import picoscope_mso
from drivers import spawn_helper
from drivers.base import DeviceInfo, DeviceSettings, DriverCapabilities
from drivers.errors import DeviceInitError, DriverConfigurationError, UnsupportedModelError
from picoscope_mso import Samples, Stream, device, digital_line, models, sdk

# The registry name of this driver, as its errors report it.
NAME = "picoscope"
# Samples per second: the rate of the ADR 0013 contract.
SAMPLE_RATE_HZ = 100_000
# decode() returns the current in microamperes (ADR 0013, 2.1).
MICROAMPS_PER_AMP = 1_000_000
# The PORT0 lines carrying the PPS and the serialized Unix time (ADR 0013, 2.5).
PPS_LINE = 0
UNIX_TIME_LINE = 1

logger = logging.getLogger(__name__)

spawn_helper.call(sdk.check_loadable)


@dataclass(frozen=True)
class PicoScopeUnit(DeviceInfo):
    """A detected unit, with what identifying it read, so opening it reads nothing."""

    # The unit's PICO_VARIANT_INFO string, e.g. "2206BMSO".
    variant: str
    # ps2000aMaximumValue: the ADC count of a full-scale reading.
    maximum_value: int


class PicoScopeDevice:
    """A unit chosen for a run, streamed in the reader and decoded in the collector.

    The parent holds no handle and loads neither the SDK nor numpy: its calls
    have nothing to do. ``range_mv`` is CH A's input range, +/- millivolts;
    ``shunt_ohm`` and ``gain`` are the current sensor's transfer function, so a
    CH A level of V volts is a current of V / (shunt_ohm * gain) amperes
    (ADR 0013, 2.5).
    """

    sample_rate_hz = SAMPLE_RATE_HZ

    def __init__(self, unit: PicoScopeUnit, range_mv: int, shunt_ohm: float, gain: float) -> None:
        self.unit = unit
        self.range_mv = range_mv
        self.shunt_ohm = shunt_ohm
        self.gain = gain
        # Microamperes per CH A volt, applied to every sample by decode().
        self._microamps_per_volt = MICROAMPS_PER_AMP / (shunt_ohm * gain)
        # The stream reader_session() opened, in the reader process.
        self._stream: Stream | None = None

    def power_on(self) -> None:
        """Nothing to do: the PicoScope does not switch DUT power."""

    def power_off(self) -> None:
        """Nothing to do: the PicoScope does not switch DUT power."""

    def start(self) -> None:
        """Nothing to do: the reader starts streaming when it opens the unit."""

    def stop(self) -> None:
        """Nothing to do: the reader stops streaming when it leaves its session."""

    def close(self) -> None:
        """Nothing to release: the unit is not open in this process."""

    @contextmanager
    def reader_session(self) -> Iterator[None]:
        """Open the unit and stream CH A and PORT0 for the reads; stop and close it on exit.

        Runs in the reader process, which loads the SDK here: open by serial
        (about 3 s on the bench), CH A on ``range_mv``, PORT0, then one sample
        every 10 us (``picoscope_mso.open_stream``). The unit is stopped and
        closed on exit, error included.

        Raises:
            DeviceInitError: an SDK call failed (``status`` names its status), or
                the unit does not stream at exactly 10 us.
            UnsupportedModelError: the unit's variant is not in the model table.
        """
        with ExitStack() as session:
            with _driver_errors(self.unit.model):
                self._stream = session.enter_context(
                    picoscope_mso.open_stream(self.unit.serial, self.range_mv))
            yield

    def read(self) -> Samples:
        """Return the CH A and PORT0 samples that arrived since the last read.

        Blocks until samples arrive, about every 48 ms on the bench. A
        :class:`picoscope_mso.Samples` pickles, so it travels to the collector as
        it is.

        Raises:
            DeviceInitError: polling the unit failed mid-run (``status`` names
                its status), e.g. the unit was unplugged.
        """
        try:
            return self._stream.read()
        except picoscope_mso.PicoStatusError as error:
            raise DeviceInitError(f"{error.call} failed for unit {error.serial} while streaming",
                                  driver=NAME, model=self.unit.model,
                                  status=error.status) from error

    def decode(self, chunk: Samples) -> tuple[list[float], list[int], list[int]]:
        """Decode one read into ``(current_uA, d0, d1)``.

        The current is CH A in volts (``picoscope_mso.convert``), divided by
        ``shunt_ohm * gain``, in microamperes; D0 and D1 are PORT0's lines 0 and 1.
        A read holds whole samples, so nothing carries over to the next one.
        """
        # numpy comes with it, so it is loaded here, in the collector process,
        # never in the parent.
        from picoscope_mso.convert import adc_to_volts

        volts = adc_to_volts(chunk.ch_a, self.range_mv, self.unit.maximum_value)
        current_uA = (volts * self._microamps_per_volt).tolist()
        return (current_uA, digital_line(chunk.port0, PPS_LINE),
                digital_line(chunk.port0, UNIX_TIME_LINE))


class PicoScopeDriver:
    """The PicoScope 2000A MSO, registered as ``picoscope``."""

    name = NAME
    # It measures the current an externally powered DUT draws: it neither
    # supplies nor switches the DUT.
    capabilities = DriverCapabilities(
        sample_rate_hz=SAMPLE_RATE_HZ,
        modes=("ampere_meter",),
        source_voltage_mv=None,
        dut_power_control=False,
    )

    def detect(self) -> list[DeviceInfo]:
        """Return every connected unit no other process holds, each one identified.

        Each unit is opened, read and closed in the helper process: about 1 s to
        enumerate, then 3 s per unit (ADR 0013, addendum A1).

        Raises:
            UnsupportedModelError: a unit's variant is not in the model table.
            DeviceInitError: an SDK call failed; ``status`` names its status.
        """
        units = [_unit(identity) for identity in _in_helper(device.discover)]
        for unit in units:
            logger.info(f"PicoScope {unit.serial}: {unit.model} (variant {unit.variant}), "
                        f"MaximumValue {unit.maximum_value}")
        return units

    def open(self, info: DeviceInfo, settings: DeviceSettings) -> PicoScopeDevice:
        """Return the unit ``info`` names, identifying it first unless :meth:`detect` did.

        Touches no hardware: the reader applies ``settings`` when it opens the
        unit to stream. Their range must be one of the unit's model's; the
        shunt resistance and gain are set (``monitor.py`` requires them), and
        the mode is ``ampere_meter``, the only one the capabilities allow.

        Raises:
            DriverConfigurationError: the range is not one of the model's.
        """
        if not isinstance(info, PicoScopeUnit):
            info = _unit(_in_helper(device.identify, info.serial))
        ranges = models.MODELS[info.variant].input_ranges_mv
        if settings.range_mv not in ranges:
            raise DriverConfigurationError(
                f"no +/-{settings.range_mv} mV range for --pico-range-mv; the model's ranges (mV): "
                f"{', '.join(map(str, ranges))}", driver=NAME, model=info.model)
        return PicoScopeDevice(info, settings.range_mv, settings.shunt_ohm, settings.gain)


def _unit(identity: picoscope_mso.UnitIdentity) -> PicoScopeUnit:
    return PicoScopeUnit(driver=NAME, model=identity.model.name, serial=identity.serial,
                         location=None, variant=identity.variant,
                         maximum_value=identity.maximum_value)


def _in_helper[T](function: Callable[..., T], *args: object) -> T:
    """Run a function of the driver in the helper process, its errors as the application's."""
    with _driver_errors():
        return spawn_helper.call(function, *args)


@contextmanager
def _driver_errors(model: str | None = None) -> Iterator[None]:
    """Raise the driver's errors as the application's, naming ``model`` when known (ADR 0013, 3)."""
    try:
        yield
    except picoscope_mso.UnsupportedModelError as error:
        raise UnsupportedModelError(
            "the unit is not a supported PicoScope MSO", driver=NAME, model=model,
            variant=error.variant, serial=error.serial,
            hint=f"supported variants: {', '.join(models.MODELS)}",
        ) from error
    except picoscope_mso.PicoStatusError as error:
        unit = "" if error.serial is None else f" for unit {error.serial}"
        raise DeviceInitError(f"{error.call} failed{unit}", driver=NAME, model=model,
                              status=error.status) from error
    except picoscope_mso.SampleIntervalError as error:
        # The SDK accepted the call: there is no status to report, only the
        # intervals.
        raise DeviceInitError(str(error), driver=NAME, model=model) from error


DRIVER = PicoScopeDriver()

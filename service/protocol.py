"""Translation between service commands and monitor.py CLI options.

The service receives structured commands (JSON) on its control socket and turns
them into a ``monitor.py`` argv. This module is the single place that knows the
mapping and pre-validates parameters, so the service can return clean errors
before spawning a subprocess. ``monitor.py`` remains the final authority: it
re-validates every value it receives.

The validation bounds come from :mod:`limits`, which ``monitor.py`` uses as well
so the two cannot drift apart. That module holds only constants and imports
the standard library only, so this mapping stays testable without the PPK2
driver or the GPIO stack.

The ``driver`` parameter selects the acquisition hardware (ADR 0013, S13); an
absent one means the PPK2, with the argv it has always had. What each driver
can do is restated in :data:`CAPABILITIES`, since loading a driver's adapter
would load the driver itself; :mod:`drivers.base` and :mod:`drivers.registry`
use the standard library only and load no adapter.

A ``power_only`` session holds the DUT power and runs acquisitions inside it
(ADR 0014): :func:`build_hold_start_argv` maps a ``start`` sent during one.

A records driver (ADR 0021; ``registry.is_records``) timestamps and formats
its own lines: it takes ``format`` (legacy or rich), ``samples`` within its own
range and only when given, and no ``pps_ptp``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from drivers.base import DEFAULT_OUTPUT_FORMAT, OUTPUT_FORMATS, DriverCapabilities
from drivers.registry import DEFAULT_DRIVER, is_records
from limits import (
    ADECWATTS_SAMPLES_MAX,
    DEFAULT_MODE,
    DEFAULT_SAMPLES,
    DEFAULT_VOLTAGE_MV,
    MCP39F_SAMPLES_MAX,
    MODES,
    PICO_DEFAULT_RANGE_MV,
    SAMPLES_MAX,
    SAMPLES_MIN,
    VOLTAGE_MAX_MV,
    VOLTAGE_MIN_MV,
)

# The driver the pico_* parameters belong to, as monitor.py's --pico-* options.
PICOSCOPE_DRIVER = "picoscope"
# The registered MV2 driver; its bounds and configuration remain device-specific.
ADECWATTS_DRIVER = "adecwatts"
MCP39F_DRIVER = "mcp39f"

# Each registered driver's capabilities, restated: importing its adapter loads
# the driver, and the PicoScope's checks that the native SDK loads.
# tests/test_protocol.py holds them equal to the adapters' own, which monitor.py
# re-checks the options against (ADR 0013, 2.3). Every samples driver delivers
# SAMPLES_MAX samples per second (2.1); a records driver declares its -s range
# (ADR 0021).
CAPABILITIES: dict[str, DriverCapabilities] = {
    "ppk2": DriverCapabilities(sample_rate_hz=SAMPLES_MAX, modes=MODES,
                               source_voltage_mv=(VOLTAGE_MIN_MV, VOLTAGE_MAX_MV),
                               dut_power_control=True),
    PICOSCOPE_DRIVER: DriverCapabilities(sample_rate_hz=SAMPLES_MAX, modes=("ampere_meter",),
                                         source_voltage_mv=None, dut_power_control=False),
    # One frame, and at most one row, per mains half-cycle.
    ADECWATTS_DRIVER: DriverCapabilities(sample_rate_hz=ADECWATTS_SAMPLES_MAX, modes=(),
                                         source_voltage_mv=None, dut_power_control=False,
                                         samples_range=(1, ADECWATTS_SAMPLES_MAX),
                                         config_file=True, channel_selection=True),
    MCP39F_DRIVER: DriverCapabilities(sample_rate_hz=MCP39F_SAMPLES_MAX, modes=(),
                                      source_voltage_mv=None, dut_power_control=False,
                                      samples_range=(1, MCP39F_SAMPLES_MAX),
                                      config_file=True, channel_selection=True),
}


# The records channel ids a ``channels`` param lists, comma-separated, as
# monitor.py's --channels takes them: m<module id>.ch<index>.
CHANNEL_ID = re.compile(r"m[0-9]+\.ch[0-9]+")

# The PicoScope's parameters and the monitor.py option each one maps to.
PICO_OPTIONS = {
    "pico_range_mv": "--pico-range-mv",
    "pico_shunt_ohm": "--pico-shunt-ohm",
    "pico_gain": "--pico-gain",
}


@dataclass(frozen=True)
class HoldSettings:
    """What a power-only session holds, and every acquisition inside it keeps (ADR 0014).

    ``device`` is the ``device`` param as given (None: the only unit connected);
    ``voltage`` is None for a driver that does not supply the DUT.
    """

    driver: str
    device: str | None
    mode: str
    voltage: int | None


class CommandError(ValueError):
    """Invalid command or parameters.

    ``code`` is a short machine-readable token echoed back to the client.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _is_int(value: Any) -> bool:
    # bool is a subclass of int; reject it where a real integer is expected.
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _require_object(params: Any) -> None:
    if not isinstance(params, dict):
        raise CommandError("invalid_params", "'params' must be an object")


def _driver(params: dict[str, Any]) -> str:
    """Return the selected driver's name; absent, the default (the PPK2)."""
    driver = params.get("driver", DEFAULT_DRIVER)
    if not isinstance(driver, str) or driver not in CAPABILITIES:
        raise CommandError("invalid_params", f"'driver' must be one of {list(CAPABILITIES)}")
    return driver


def _device(params: dict[str, Any]) -> str | None:
    """The ``device`` param: the unit's serial, None when absent."""
    device = params.get("device")
    if device is not None and (not isinstance(device, str) or not device):
        raise CommandError("invalid_params",
                           "'device' must be a non-empty string: the unit's serial number")
    return device


def _selection_args(driver: str, params: dict[str, Any]) -> list[str]:
    """``--driver`` unless it is the default, so a PPK2 argv stays as it was; ``--device`` if given."""
    argv = [] if driver == DEFAULT_DRIVER else ["--driver", driver]
    device = _device(params)
    if device is not None:
        argv += ["--device", device]
    return argv


def _mode(driver: str, params: dict[str, Any]) -> str:
    """The ``mode`` param, one of the driver's modes; absent, the fail-safe default (ADR 0007)."""
    modes = CAPABILITIES[driver].modes
    mode = params.get("mode", DEFAULT_MODE)
    if mode not in modes:
        raise CommandError("invalid_params", f"'mode' must be one of {list(modes)}")
    return mode


def _mode_args(driver: str, params: dict[str, Any]) -> list[str]:
    """``-m`` and the mode; nothing for a driver without modes, which refuses a given one."""
    if not CAPABILITIES[driver].modes:
        if "mode" in params:
            raise CommandError("invalid_params",
                               f"'mode' does not apply to driver {driver}: it has no measurement modes")
        return []
    return ["-m", _mode(driver, params)]


def _voltage(driver: str, params: dict[str, Any]) -> int | None:
    """The ``voltage`` param, within the driver's range; None for a driver that does not supply the DUT."""
    bounds = CAPABILITIES[driver].source_voltage_mv
    if bounds is None:
        # A driver that does not supply the DUT takes no -v; monitor.py refuses one.
        if "voltage" in params:
            raise CommandError("invalid_params",
                               f"'voltage' does not apply to driver {driver}: it does not supply the DUT")
        return None
    low, high = bounds
    voltage = params.get("voltage", DEFAULT_VOLTAGE_MV)
    if not _is_int(voltage) or not (low <= voltage <= high):
        raise CommandError(
            "invalid_params",
            f"'voltage' must be an integer between {low} and {high} mV",
        )
    return voltage


def _voltage_args(driver: str, params: dict[str, Any]) -> list[str]:
    voltage = _voltage(driver, params)
    return [] if voltage is None else ["-v", str(voltage)]


def _pico_args(driver: str, params: dict[str, Any]) -> list[str]:
    """The PicoScope's CH A range and sensor transfer function (ADR 0013, 2.3).

    Any other driver refuses them. With the PicoScope, ``pico_shunt_ohm`` and
    ``pico_gain`` are required, since a wrong transfer function would silently
    scale every sample; ``pico_range_mv`` defaults as on the CLI, and monitor.py
    checks it against the unit's model.
    """
    if driver != PICOSCOPE_DRIVER:
        given = [f"'{key}'" for key in PICO_OPTIONS if key in params]
        if given:
            verb = "applies" if len(given) == 1 else "apply"
            raise CommandError("invalid_params",
                               f"{', '.join(given)} {verb} to driver {PICOSCOPE_DRIVER} only")
        return []

    range_mv = params.get("pico_range_mv", PICO_DEFAULT_RANGE_MV)
    if not _is_int(range_mv) or range_mv < 1:
        raise CommandError("invalid_params", "'pico_range_mv' must be a positive integer")
    argv = [PICO_OPTIONS["pico_range_mv"], str(range_mv)]

    transfer = ("pico_shunt_ohm", "pico_gain")
    missing = [f"'{key}'" for key in transfer if key not in params]
    if missing:
        verb = "is" if len(missing) == 1 else "are"
        raise CommandError("invalid_params",
                           f"{' and '.join(missing)} {verb} required with driver "
                           f"{PICOSCOPE_DRIVER}: the sensor's transfer function has no default")
    for key in transfer:
        value = params[key]
        # Also refuses NaN and infinities, which Python's JSON parser accepts.
        if not _is_number(value) or not (0 < value < math.inf):
            raise CommandError("invalid_params", f"'{key}' must be a positive number")
        argv += [PICO_OPTIONS[key], str(value)]
    return argv


def _config_args(driver: str, driver_configs: Mapping[str, str] | None) -> list[str]:
    """The selected driver's node-owned configuration file, when required (ADR 0023)."""
    if not CAPABILITIES[driver].config_file:
        return []
    config = driver_configs.get(driver) if driver_configs is not None else None
    if not config:
        raise CommandError("invalid_params",
                           f"driver {driver} is not configured on this node: "
                           f"MONITORING_{driver.upper()}_CONFIG is unset")
    return ["--driver-config", config]


def _channels_args(driver: str, params: dict[str, Any]) -> list[str]:
    """Validate optional channel ids using the driver's independent capability flag."""
    if not CAPABILITIES[driver].channel_selection:
        if "channels" in params:
            raise CommandError("invalid_params",
                               f"'channels' does not apply to driver {driver}: "
                               "it has no channel selection")
        return []
    channels = params.get("channels")
    if channels is None:
        return []
    if not (isinstance(channels, str)
            and all(CHANNEL_ID.fullmatch(item.strip()) for item in channels.split(","))):
        raise CommandError("invalid_params",
                           "'channels' must list channel ids m<module id>.ch<index>, "
                           "comma-separated (e.g. \"m0.ch1,m1.ch2\")")
    return ["--channels", channels]


def _logging_args(params: dict[str, Any]) -> list[str]:
    argv: list[str] = []
    if params.get("debug", False):
        argv.append("-d")
    if params.get("verbose", False):
        argv.append("-V")
    return argv


def build_start_argv(params: dict[str, Any], output_addr: tuple[str, int],
                     driver_configs: Mapping[str, str] | None = None) -> list[str]:
    """Build the ``monitor.py`` argv for a ``start`` command.

    Args:
        params: the command's ``params`` object (every key is optional and falls
            back to the same default as the CLI, except the PicoScope's transfer
            function).
        output_addr: ``(host, port)`` of the service ingest endpoint; injected as
            ``--output-addr`` so measurements stream back instead of writing a CSV.
        driver_configs: node-owned paths keyed by driver name, from the service's
            ``MONITORING_<DRIVER>_CONFIG`` environment variables, never a client.
            A missing or empty path refuses a driver requiring configuration.

    Returns:
        The argv list (without the program name).

    Raises:
        CommandError: if a parameter has the wrong type, is out of range, or
            does not apply to the selected driver.
    """
    _require_object(params)
    driver = _driver(params)

    argv = _selection_args(driver, params)
    argv += _time_args(params)
    argv += _mode_args(driver, params)
    argv += _voltage_args(driver, params)
    argv += _samples_args(driver, params)
    argv += _pps_args(driver, params)
    argv += _logging_args(params)
    argv += _pico_args(driver, params)
    argv += _format_args(driver, params)
    argv += _config_args(driver, driver_configs)
    argv += _channels_args(driver, params)
    argv += _output_args(output_addr)
    return argv


def _time_args(params: dict[str, Any]) -> list[str]:
    time_s = params.get("time")
    if time_s is None:
        return []
    if not _is_int(time_s) or time_s < 1:
        raise CommandError("invalid_params", "'time' must be a positive integer")
    return ["-t", str(time_s)]


def _samples_args(driver: str, params: dict[str, Any]) -> list[str]:
    """``-s``: always for a samples driver (its default when absent); only when given for a records one.

    A records driver writes every value when ``samples`` is absent, and takes
    one within its own ``samples_range`` (ADR 0021).
    """
    if is_records(driver):
        if "samples" not in params:
            return []
        low, high = CAPABILITIES[driver].samples_range or (SAMPLES_MIN, SAMPLES_MAX)
        samples = params["samples"]
    else:
        low, high = SAMPLES_MIN, SAMPLES_MAX
        samples = params.get("samples", DEFAULT_SAMPLES)
    if not _is_int(samples) or not (low <= samples <= high):
        raise CommandError(
            "invalid_params",
            f"'samples' must be an integer between {low} and {high}",
        )
    return ["-s", str(samples)]


def _pps_args(driver: str, params: dict[str, Any]) -> list[str]:
    """``--no-pps-ptp`` when ``pps_ptp`` is false; a records driver takes no PPS/PTP (ADR 0021)."""
    pps_ptp = params.get("pps_ptp", not is_records(driver))
    if not isinstance(pps_ptp, bool):
        raise CommandError("invalid_params", "'pps_ptp' must be a boolean")
    if is_records(driver):
        if pps_ptp:
            raise CommandError("invalid_params",
                               f"'pps_ptp' does not apply to driver {driver}: "
                               "it timestamps its own lines")
        return []
    return [] if pps_ptp else ["--no-pps-ptp"]


def _format_args(driver: str, params: dict[str, Any]) -> list[str]:
    """``--format rich`` for a records driver; absent or legacy emits nothing (ADR 0021).

    So a samples driver's argv stays as it was, and it refuses ``rich``.
    """
    output_format = params.get("format", DEFAULT_OUTPUT_FORMAT)
    if output_format not in OUTPUT_FORMATS:
        raise CommandError("invalid_params", f"'format' must be one of {list(OUTPUT_FORMATS)}")
    if output_format == DEFAULT_OUTPUT_FORMAT:
        return []
    if not is_records(driver):
        raise CommandError("invalid_params",
                           f"'format' {output_format} does not apply to driver {driver}: "
                           "it writes legacy lines only")
    return ["--format", output_format]


def _output_args(output_addr: tuple[str, int]) -> list[str]:
    host, port = output_addr
    return ["--output-addr", f"{host}:{port}"]


def build_hold_start_argv(params: dict[str, Any], hold: HoldSettings, serial: str | None,
                          output_addr: tuple[str, int]) -> list[str]:
    """Build the acquisition options of a ``start`` sent during a power-only session (ADR 0014).

    The session holds the driver, the unit, the mode and the voltage, and the
    DUT stays powered with them: each one absent is the hold's, and a given one
    must equal it. The voltage enters the PPK2's calibration, so it cannot
    differ without reconfiguring the PPK2 under a powered DUT. ``device`` is
    compared with ``serial``, the unit the hold opened (its ``device`` param
    when it has not reported one). The other params are the acquisition's own,
    checked as for a ``start`` from idle.

    Returns:
        The options ``monitor.py --hold`` runs the acquisition with: no
        ``--driver``, ``--device``, ``-m`` or ``-v``, which are the hold's.

    Raises:
        CommandError: a param is invalid, or differs from the hold's.
    """
    _require_object(params)
    held = {"driver": hold.driver, "device": serial or hold.device,
            "mode": hold.mode, "voltage": hold.voltage}
    for key, value in held.items():
        given = params.get(key)
        # A null device means "absent", as for any start.
        if given is not None and given != value:
            raise CommandError("invalid_params",
                               f"'{key}' is held by the power-only session: {value}")
    return [*_time_args(params), *_samples_args(hold.driver, params),
            *_pps_args(hold.driver, params), *_logging_args(params),
            *_pico_args(hold.driver, params), *_format_args(hold.driver, params),
            *_config_args(hold.driver, None), *_channels_args(hold.driver, params),
            *_output_args(output_addr)]


def build_power_only_argv(params: dict[str, Any]) -> list[str]:
    """Build the ``monitor.py`` argv for a ``power_only`` command.

    Power-only keeps the PPK2 conducting so a DUT cabled in ampere-meter mode
    stays powered; it runs until it is stopped. It is a hold (``--hold``, ADR
    0014): acquisitions can run inside it while the DUT stays powered.

    Args:
        params: the command's ``params`` object (``driver``, ``device``,
            ``mode``, ``voltage``, ``debug`` and ``verbose``; every key is
            optional).

    Returns:
        The argv list (without the program name). No ``--output-addr``: each
        acquisition inside the hold brings its own (:func:`build_hold_start_argv`),
        and ``monitor.py`` rejects the option under ``--hold``.

    Raises:
        CommandError: if a parameter has the wrong type, is out of range, or only
            applies to an acquisition, or the driver cannot switch DUT power.
    """
    driver = _power_only_driver(params)

    # Acquisition-only parameters are rejected rather than ignored: monitor.py
    # refuses them under --hold too, and silently dropping a 'time' would
    # leave the DUT powered indefinitely when the client expected a bounded run.
    for key in ("time", "samples", "pps_ptp", "format", "channels", *PICO_OPTIONS):
        if key in params:
            raise CommandError(
                "invalid_params", f"'{key}' does not apply to power-only mode"
            )

    return ["--hold", *_selection_args(driver, params), *_mode_args(driver, params),
            *_voltage_args(driver, params), *_logging_args(params)]


def _power_only_driver(params: dict[str, Any]) -> str:
    """The driver of a ``power_only``: one that switches DUT power.

    monitor.py refuses --hold for a driver that does not, the PicoScope's case
    (ADR 0013, 2.3).
    """
    _require_object(params)
    driver = _driver(params)
    if not CAPABILITIES[driver].dut_power_control:
        raise CommandError("invalid_params",
                           f"power_only needs a driver that switches DUT power; {driver} does not")
    return driver


def hold_settings(params: dict[str, Any]) -> HoldSettings:
    """What the power-only session ``params`` start holds, defaults applied.

    Through the checks :func:`build_power_only_argv` makes, so the two cannot
    differ on a default.

    Raises:
        CommandError: as :func:`build_power_only_argv` does for these params.
    """
    driver = _power_only_driver(params)
    return HoldSettings(driver=driver, device=_device(params), mode=_mode(driver, params),
                        voltage=_voltage(driver, params))

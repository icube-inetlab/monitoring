"""Driver failures, each with a stable code (ADR 0013, 2.1 and 3).

Every error names the driver, the model when known, and carries a ``code``
token that does not change with the wording of the message, so the CLI, the
service and the tests can rely on it. ``str()`` renders
``<driver>[/<model>]: <message>``, followed by the details the class carries;
the CLI prints it as ``error[<code>]: <str>``. An error may also carry a
``hint``, the action that fixes it (``git submodule update --init ppk2``);
``str()`` leaves it out, so the CLI can print it on a line of its own.

The errors must survive pickling: the PicoScope is detected in a helper process
and streamed from the reader process, and a failure there is reported to the
parent. Standard library only, like :mod:`drivers.base`.
"""

from collections.abc import Sequence
from typing import Any, ClassVar

from drivers.base import DeviceInfo


def _restore(cls: type["MonitoringDriverError"], args: tuple[Any, ...],
             state: dict[str, Any]) -> "MonitoringDriverError":
    """Rebuild an unpickled error without calling its keyword-only constructor."""
    error = cls.__new__(cls, *args)
    error.__dict__.update(state)
    return error


class MonitoringDriverError(Exception):
    """Base of every driver failure; catch it to handle any of them.

    Raise a subclass: each one fixes the ``code`` of its kind of failure.
    """

    code: ClassVar[str]

    def __init__(self, message: str, *, driver: str, model: str | None = None,
                 hint: str | None = None) -> None:
        if not hasattr(self, "code"):
            raise TypeError(f"{type(self).__name__} defines no code; raise one of its subclasses")
        super().__init__(message)
        self.message = message
        self.driver = driver
        self.model = model
        self.hint = hint

    def __str__(self) -> str:
        source = self.driver if self.model is None else f"{self.driver}/{self.model}"
        return f"{source}: {self.message}"

    def __reduce__(self) -> tuple[Any, ...]:
        # The default reduction calls cls(*args), which lacks the keyword-only
        # arguments.
        return _restore, (type(self), self.args, self.__dict__.copy())


class DriverNotRegisteredError(MonitoringDriverError):
    """The driver name is not in the registry."""

    code = "driver_not_registered"


class DriverNotInstalledError(MonitoringDriverError):
    """The driver package (its submodule) is absent."""

    code = "driver_not_installed"


class DriverDependencyError(MonitoringDriverError):
    """A Python dependency or the native SDK the driver needs is missing."""

    code = "driver_dependency_missing"


class DeviceNotFoundError(MonitoringDriverError):
    """No compatible unit is connected."""

    code = "device_not_found"


class MultipleDevicesError(MonitoringDriverError):
    """Several units are connected and none was chosen with --device.

    ``devices`` lists them, so the report names each serial and model.
    """

    code = "multiple_devices"

    def __init__(self, message: str, *, driver: str, devices: Sequence[DeviceInfo],
                 model: str | None = None, hint: str | None = None) -> None:
        super().__init__(message, driver=driver, model=model, hint=hint)
        self.devices = tuple(devices)

    def __str__(self) -> str:
        units = ", ".join(f"{unit.serial} ({unit.model})" for unit in self.devices)
        return f"{super().__str__()}: {units}"


class UnsupportedModelError(MonitoringDriverError):
    """The unit identifies as a model the driver does not support.

    ``variant`` is the identity the unit reported, ``serial`` the unit's serial.
    """

    code = "unsupported_model"

    def __init__(self, message: str, *, driver: str, variant: str, serial: str,
                 model: str | None = None, hint: str | None = None) -> None:
        super().__init__(message, driver=driver, model=model, hint=hint)
        self.variant = variant
        self.serial = serial

    def __str__(self) -> str:
        return f"{super().__str__()} (variant {self.variant!r}, serial {self.serial})"


class DeviceInitError(MonitoringDriverError):
    """Opening, calibrating or configuring the unit failed.

    ``status`` is the SDK's status name (``PICO_...``) when the SDK reported one.
    """

    code = "device_init_failed"

    def __init__(self, message: str, *, driver: str, model: str | None = None,
                 status: str | None = None, hint: str | None = None) -> None:
        super().__init__(message, driver=driver, model=model, hint=hint)
        self.status = status

    def __str__(self) -> str:
        text = super().__str__()
        return text if self.status is None else f"{text} ({self.status})"


class DriverConfigurationError(MonitoringDriverError):
    """An option is invalid for the selected driver or model."""

    code = "invalid_configuration"

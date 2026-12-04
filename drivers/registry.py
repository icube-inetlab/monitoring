"""Registered drivers, and loading one on demand (ADR 0013, 2.2).

``DRIVERS`` maps each driver name to where its code lives, and ``DEFAULT_DRIVER``
is the driver used when ``--driver`` is omitted. A driver's adapter is a module
of this repository that exposes its :class:`drivers.base.Driver` (or, for the
records pipeline, its :class:`drivers.base.RecordDriver`) as ``DRIVER``;
:func:`pipeline_of` says which (ADR 0021).
:func:`load_driver` imports it only when that driver is selected or listed, so an
unselected driver is never touched and a missing one breaks no other.

A failed import is reported as the failure the user can fix, with a hint:

- the driver package (its submodule) is absent or not checked out:
  :class:`DriverNotInstalledError`;
- a third-party Python module is missing: :class:`DriverDependencyError`;
- picosdk cannot find the native library, or finds it but cannot load it:
  :class:`DriverDependencyError`, naming the library.

Anything else (a missing adapter, an error in the adapter's own code) is a
defect and propagates unchanged. Standard library only, like
:mod:`drivers.base`: importing this module loads no adapter.
"""

import importlib
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from drivers.base import Driver, RecordDriver
from drivers.errors import (
    DriverDependencyError,
    DriverNotInstalledError,
    DriverNotRegisteredError,
    MonitoringDriverError,
)

# The two pipelines (ADR 0021): the samples contract of ADR 0013, 2.1, or a
# driver that timestamps and formats its own lines.
PipelineName = Literal["samples", "records"]
SAMPLES_PIPELINE: PipelineName = "samples"
RECORDS_PIPELINE: PipelineName = "records"


@dataclass(frozen=True)
class DriverEntry:
    """Where a driver's code lives and what it needs, for loading and for the hints."""

    # Dotted name of the adapter module, which exposes DRIVER.
    adapter: str
    # The driver package the adapter imports; also the path of its submodule.
    package: str
    # The pyproject extra holding the driver's Python dependencies; None if
    # they are core dependencies.
    extra: str | None
    # The native library picosdk loads for this driver; None if it needs none.
    native_library: str | None = None
    # "samples": the ADR 0013 2.1 contract, timestamped by the pipeline;
    # "records": the driver timestamps and formats its own lines (ADR 0021).
    pipeline: PipelineName = SAMPLES_PIPELINE


DRIVERS: Mapping[str, DriverEntry] = {
    "ppk2": DriverEntry(adapter="drivers.ppk2_adapter", package="ppk2", extra="ppk2"),
    "picoscope": DriverEntry(adapter="drivers.picoscope_adapter", package="picoscope_mso",
                             extra="picoscope", native_library="libps2000a"),
    "adecwatts": DriverEntry(adapter="drivers.adecwatts_adapter", package="adecwatts",
                             extra="adecwatts", pipeline=RECORDS_PIPELINE),
    "mcp39f": DriverEntry(adapter="drivers.mcp39f_adapter", package="mcp39f",
                           extra="mcp39f", pipeline=RECORDS_PIPELINE),
}
DEFAULT_DRIVER = "ppk2"

# Where picosdk defines what it raises when the native library cannot be found,
# or is found but cannot be loaded (built for another architecture, or a library
# it needs is missing). Looked up in sys.modules, never imported here: when
# picosdk has raised one of them, that module is loaded.
_NATIVE_SDK_ERRORS = "picosdk.errors"
_NATIVE_SDK_NOT_FOUND = "CannotFindPicoSDKError"
_NATIVE_SDK_NOT_LOADABLE = "CannotOpenPicoSDKError"


def pipeline_of(name: str) -> PipelineName:
    """The pipeline of driver ``name``; the samples pipeline for a name not registered.

    Loads nothing: an unregistered name still fails in :func:`load_driver`.
    """
    entry = DRIVERS.get(name)
    return SAMPLES_PIPELINE if entry is None else entry.pipeline


def is_records(name: str) -> bool:
    """Whether driver ``name`` timestamps and formats its own lines; False for a name not registered.

    Loads nothing, as :func:`pipeline_of`.
    """
    return pipeline_of(name) == RECORDS_PIPELINE


def load_driver(name: str) -> Driver | RecordDriver:
    """Import the adapter of driver ``name`` and return its ``DRIVER``.

    Raises :class:`DriverNotRegisteredError` for a name not in ``DRIVERS``, and
    the error a failed import means (see the module docstring).
    """
    entry = DRIVERS.get(name)
    if entry is None:
        raise DriverNotRegisteredError("not a registered driver", driver=name,
                                       hint=f"choose one of: {', '.join(sorted(DRIVERS))}")
    try:
        module = importlib.import_module(entry.adapter)
    except Exception as exc:
        error = _classify(name, entry, exc)
        if error is None:
            raise
        raise error from exc
    return module.DRIVER


def _classify(name: str, entry: DriverEntry, exc: Exception) -> MonitoringDriverError | None:
    """Return the error a failed adapter import means, or None for a defect."""
    missing = exc.name if isinstance(exc, ImportError) else None
    if missing is not None and _within(missing, entry.package):
        # An uninitialized submodule leaves an empty directory, which imports as
        # a namespace package: "from ppk2 import X" then raises a plain
        # ImportError naming the package.
        return DriverNotInstalledError(
            f"driver package {entry.package!r} is missing or not checked out", driver=name,
            hint=f"git submodule update --init {entry.package}")
    if (isinstance(exc, ModuleNotFoundError) and missing is not None
            and not _within(missing, entry.adapter.partition(".")[0])):
        extra = "" if entry.extra is None else f" --extra {entry.extra}"
        # A plain "uv sync" removes the packages of the extras it is not given.
        return DriverDependencyError(
            f"Python module {missing!r} is missing", driver=name,
            hint=f"uv sync{extra} (plus the extras already in use, e.g. --extra cm4)")
    library = entry.native_library
    if library is not None and _is_native_sdk_error(exc, _NATIVE_SDK_NOT_FOUND):
        return DriverDependencyError(
            f"native library {library} cannot be found ({exc})", driver=name,
            hint=f"install {library} from Pico's packages; this project "
                 "does not redistribute it")
    if library is not None and _is_native_sdk_error(exc, _NATIVE_SDK_NOT_LOADABLE):
        return DriverDependencyError(
            f"native library {library} cannot be loaded ({exc})", driver=name,
            hint=f"install the {library} build for this host's architecture, with the "
                 "libraries it needs, from Pico's packages")
    return None


def _within(module: str, package: str) -> bool:
    """Whether ``module`` is ``package`` or one of its submodules."""
    return module == package or module.startswith(f"{package}.")


def _is_native_sdk_error(exc: Exception, class_name: str) -> bool:
    """Whether ``exc`` is picosdk's error ``class_name``."""
    sdk_error = getattr(sys.modules.get(_NATIVE_SDK_ERRORS), class_name, None)
    return isinstance(sdk_error, type) and isinstance(exc, sdk_error)

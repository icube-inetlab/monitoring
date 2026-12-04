"""Unit tests for the driver interface and error taxonomy (drivers/, ADR 0013 S1).

Hardware-free. They pin the stable codes the CLI and the service will report,
the driver/model context every error carries, and the two properties the process
model relies on: the package imports with no driver installed, and its errors
survive pickling across a process boundary.
"""

import pickle
import subprocess
import sys
from pathlib import Path

import pytest

from drivers.base import DeviceInfo
from drivers.errors import (
    DeviceInitError,
    DeviceNotFoundError,
    DriverConfigurationError,
    DriverDependencyError,
    DriverNotInstalledError,
    DriverNotRegisteredError,
    MonitoringDriverError,
    MultipleDevicesError,
    UnsupportedModelError,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

# The table of ADR 0013, section 2.1.
EXPECTED_CODES = {
    DriverNotRegisteredError: "driver_not_registered",
    DriverNotInstalledError: "driver_not_installed",
    DriverDependencyError: "driver_dependency_missing",
    DeviceNotFoundError: "device_not_found",
    MultipleDevicesError: "multiple_devices",
    UnsupportedModelError: "unsupported_model",
    DeviceInitError: "device_init_failed",
    DriverConfigurationError: "invalid_configuration",
}

UNIT_A = DeviceInfo(driver="ppk2", model="PPK2", serial="C4F1A2B3", location="/dev/ttyACM0")
UNIT_B = DeviceInfo(driver="ppk2", model="PPK2", serial="D5E6F7A8", location="/dev/ttyACM1")

# Arguments each class requires beyond message, driver and model.
EXTRA_ARGS = {
    MultipleDevicesError: {"devices": [UNIT_A, UNIT_B]},
    UnsupportedModelError: {"variant": "2204A", "serial": "JO123/0456"},
    DeviceInitError: {"status": "PICO_NOT_FOUND"},
}

ALL_CLASSES = list(EXPECTED_CODES)


def _make(cls, model=None, hint=None):
    return cls("it failed", driver="picoscope", model=model, hint=hint, **EXTRA_ARGS.get(cls, {}))


class TestTaxonomy:
    def test_codes_match_the_adr_table(self):
        assert {cls: cls.code for cls in ALL_CLASSES} == EXPECTED_CODES

    def test_every_error_class_is_in_the_table(self):
        # A new class must get its code and a row in ADR 0013 too.
        assert set(MonitoringDriverError.__subclasses__()) == set(ALL_CLASSES)

    def test_codes_are_unique(self):
        assert len(set(EXPECTED_CODES.values())) == len(EXPECTED_CODES)

    def test_the_base_cannot_be_raised_without_a_code(self):
        with pytest.raises(TypeError, match="no code"):
            MonitoringDriverError("it failed", driver="ppk2")


@pytest.mark.parametrize("cls", ALL_CLASSES, ids=lambda cls: cls.__name__)
class TestContext:
    def test_carries_driver_model_and_code(self, cls):
        error = _make(cls, model="PS2205 MSO")
        assert isinstance(error, MonitoringDriverError)
        assert (error.driver, error.model, error.code) == ("picoscope", "PS2205 MSO", EXPECTED_CODES[cls])
        assert error.message == "it failed"

    def test_model_is_none_when_unknown(self, cls):
        assert _make(cls).model is None

    def test_driver_is_required(self, cls):
        with pytest.raises(TypeError):
            cls("it failed", **EXTRA_ARGS.get(cls, {}))

    def test_rendering_names_driver_and_model(self, cls):
        assert str(_make(cls, model="PS2205 MSO")).startswith("picoscope/PS2205 MSO: it failed")
        assert str(_make(cls)).startswith("picoscope: it failed")

    def test_hint_is_optional_and_left_out_of_the_rendering(self, cls):
        assert _make(cls).hint is None
        error = _make(cls, hint="git submodule update --init ppk2")
        assert error.hint == "git submodule update --init ppk2"
        assert str(error) == str(_make(cls))

    def test_survives_pickling(self, cls):
        error = _make(cls, model="PS2205 MSO", hint="git submodule update --init ppk2")
        restored = pickle.loads(pickle.dumps(error))
        assert type(restored) is cls
        assert vars(restored) == vars(error)
        assert restored.args == error.args
        assert str(restored) == str(error)


class TestDetails:
    def test_plain_errors_render_the_message_alone(self):
        error = DeviceNotFoundError("no PPK2 found", driver="ppk2")
        assert str(error) == "ppk2: no PPK2 found"

    def test_multiple_devices_lists_each_serial_and_model(self):
        error = MultipleDevicesError("several units connected; choose one with --device",
                                     driver="ppk2", devices=[UNIT_A, UNIT_B])
        assert error.devices == (UNIT_A, UNIT_B)
        assert str(error) == ("ppk2: several units connected; choose one with --device: "
                              "C4F1A2B3 (PPK2), D5E6F7A8 (PPK2)")

    def test_unsupported_model_names_variant_and_serial(self):
        error = UnsupportedModelError("no digital ports", driver="picoscope",
                                      variant="2204A", serial="JO123/0456")
        assert (error.variant, error.serial, error.model) == ("2204A", "JO123/0456", None)
        assert str(error) == "picoscope: no digital ports (variant '2204A', serial JO123/0456)"

    def test_init_error_appends_the_sdk_status(self):
        error = DeviceInitError("RunStreaming failed", driver="picoscope",
                                model="PS2205 MSO", status="PICO_NOT_FOUND")
        assert str(error) == "picoscope/PS2205 MSO: RunStreaming failed (PICO_NOT_FOUND)"

    def test_init_error_without_status(self):
        error = DeviceInitError("no calibration", driver="ppk2", model="PPK2")
        assert error.status is None
        assert str(error) == "ppk2/PPK2: no calibration"


# Runs in a fresh interpreter: block every driver dependency, import the package,
# and print whatever it pulled in from outside the standard library.
_IMPORT_PROBE = """
import sys
for name in ("ppk2", "serial", "picosdk", "picoscope_mso", "numpy"):
    sys.modules[name] = None  # importing it now raises ImportError
before = set(sys.modules)
import drivers.base, drivers.errors
loaded = {name.split(".")[0] for name in set(sys.modules) - before}
print(sorted(loaded - set(sys.stdlib_module_names) - {"drivers"}))
"""


def test_importable_without_any_driver_installed():
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE],
        cwd=REPO_ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"

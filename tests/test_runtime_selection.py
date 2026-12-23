"""Runtime selection in monitor.py (ADR 0013 S5): an argv matrix through main().

Hardware-free and independent of the drivers actually installed. The registry is
a fake (``registry.DRIVERS`` monkeypatched) read by the real ``load_driver``: its
usable drivers are fake adapter modules placed in sys.modules, and its broken
ones fail to import the way an absent submodule or a missing dependency does.
Detection is fake too: a fake driver's, or a faked USB bus behind the real
``ppk2`` driver. Every driver failure must reach the user as
``error[<code>]: <driver>[/<model>]: <message>`` (then its hint) on stderr, with
exit status 1, and leave every unit unopened and unpowered.
"""

import dataclasses
import importlib
import importlib.abc
import os
import sys
from types import ModuleType

import pytest

import monitor
from drivers import ppk2_adapter, registry, spawn_helper
from drivers.base import DeviceInfo, DeviceSettings, DriverCapabilities
from drivers.errors import DeviceInitError, UnsupportedModelError
from drivers.registry import DriverEntry
from limits import MODES, VOLTAGE_MAX_MV, VOLTAGE_MIN_MV
from ppk2_support import FakeDevice as FakePpk2Api

# The adapter of the "needs_dep" driver, written under tmp_path: it imports a
# module that is not installed, as an adapter whose extra is missing does.
NEEDS_DEP_ADAPTER = "s5_needs_dep_adapter"

# What the PPK2 can do.
PPK2_LIKE = DriverCapabilities(sample_rate_hz=100_000, modes=MODES,
                               source_voltage_mv=(VOLTAGE_MIN_MV, VOLTAGE_MAX_MV),
                               dut_power_control=True)
# A driver that only measures, as the PicoScope will: it neither supplies nor
# switches the DUT.
MEASURE_ONLY = DriverCapabilities(sample_rate_hz=100_000, modes=("ampere_meter",),
                                  source_voltage_mv=None, dut_power_control=False)


def unit(driver, serial, model="FAKE-1"):
    return DeviceInfo(driver=driver, model=model, serial=serial, location=f"/dev/{serial}")


class FakeDevice:
    """An open unit; records the parent's calls in its driver's log."""

    def __init__(self, info, calls):
        self.info = info
        self.calls = calls

    def power_on(self):
        self.calls.append(("power_on", self.info.serial))

    def power_off(self):
        self.calls.append(("power_off", self.info.serial))

    def close(self):
        self.calls.append(("close", self.info.serial))


class FakeDriver:
    """A driver whose detection returns ``units`` (or raises ``detect_error``).

    ``open`` returns a :class:`FakeDevice`, or raises ``open_error``. Every call
    is recorded in ``calls``.
    """

    def __init__(self, name, units=(), detect_error=None, open_error=None, capabilities=PPK2_LIKE):
        self.name = name
        self.capabilities = capabilities
        self.units = list(units)
        self.detect_error = detect_error
        self.open_error = open_error
        self.calls = []

    def detect(self):
        self.calls.append("detect")
        if self.detect_error is not None:
            raise self.detect_error
        return list(self.units)

    def open(self, info, settings):
        self.calls.append(("open", info.serial, settings))
        if self.open_error is not None:
            raise self.open_error
        return FakeDevice(info, self.calls)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
    monkeypatch.setattr(monitor, "PID_FILE", str(tmp_path / "process.pid"))


@pytest.fixture
def drivers(monkeypatch, tmp_path):
    """Install the fake registry; return its usable drivers by name."""
    usable = {
        "ppk2": FakeDriver("ppk2", [unit("ppk2", "P1", model="PPK2")]),
        "fake": FakeDriver("fake", [unit("fake", "AAAA"), unit("fake", "BBBB")]),
        "scope": FakeDriver("scope", [unit("scope", "S1", model="FAKE-SCOPE")],
                            capabilities=MEASURE_ONLY),
        "empty": FakeDriver("empty"),
        "unknown_model": FakeDriver("unknown_model", detect_error=UnsupportedModelError(
            "the unit has no digital ports", driver="unknown_model", variant="2204A", serial="XY1")),
        "broken": FakeDriver("broken", [unit("broken", "CCCC")], open_error=DeviceInitError(
            "the unit did not open", driver="broken", model="FAKE-1", status="PICO_NOT_FOUND")),
    }
    entries = {}
    for name, driver in usable.items():
        adapter = ModuleType(f"s5_{name}_adapter")
        adapter.DRIVER = driver
        monkeypatch.setitem(sys.modules, adapter.__name__, adapter)
        entries[name] = DriverEntry(adapter=adapter.__name__, package=f"s5_{name}_pkg", extra=None)
    # Neither the package nor its adapter exist: an uninitialized submodule.
    entries["absent"] = DriverEntry(adapter="s5_absent_pkg.adapter", package="s5_absent_pkg", extra=None)
    (tmp_path / f"{NEEDS_DEP_ADAPTER}.py").write_text("import s5_absent_dependency\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    entries["needs_dep"] = DriverEntry(adapter=NEEDS_DEP_ADAPTER, package="s5_needs_dep_pkg",
                                       extra="needs_dep")
    monkeypatch.setattr(registry, "DRIVERS", entries)
    return usable


@pytest.fixture
def powered(monkeypatch):
    """Stand in for the --power-only loop; return the devices it was handed."""
    devices = []
    monkeypatch.setattr(monitor, "power_dut_until_stopped", lambda device, driver: devices.append(device))
    return devices


def fail(argv, capsys):
    """Run main(argv), which must exit with status 1; return its stderr lines."""
    with pytest.raises(SystemExit) as exc:
        monitor.main(argv)
    assert exc.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    return err.splitlines()


class TestSelection:
    def test_an_omitted_driver_means_ppk2(self, drivers, powered):
        monitor.main(["--power-only"])
        assert drivers["ppk2"].calls == [
            "detect",
            ("open", "P1", DeviceSettings(mode="ampere_meter", source_voltage_mv=5000)),
            ("power_on", "P1"),
        ]
        assert powered[0].info.serial == "P1"
        assert all(driver.calls == [] for name, driver in drivers.items() if name != "ppk2")

    def test_driver_selects_the_driver_and_device_the_unit(self, drivers, powered):
        monitor.main(["--driver", "fake", "--device", "BBBB", "--power-only"])
        assert drivers["fake"].calls == [
            "detect",
            ("open", "BBBB", DeviceSettings(mode="ampere_meter", source_voltage_mv=5000)),
            ("power_on", "BBBB"),
        ]
        # Only the selected driver is loaded and probed.
        assert drivers["ppk2"].calls == []

    def test_config_carries_the_selection(self):
        config = monitor.process_arguments(["--driver", "fake", "--device", "BBBB"])
        assert (config.driver, config.device) == ("fake", "BBBB")


class TestDriverErrors:
    """Each failure is printed with its code and exits 1, before any unit is opened."""

    @pytest.mark.parametrize("argv, expected", [
        (["--driver", "nope"], [
            "error[driver_not_registered]: nope: not a registered driver",
            "hint: choose one of: absent, broken, empty, fake, needs_dep, ppk2, scope, unknown_model",
        ]),
        (["--driver", "absent"], [
            "error[driver_not_installed]: absent: driver package 's5_absent_pkg' is missing "
            "or not checked out",
            "hint: git submodule update --init s5_absent_pkg",
        ]),
        (["--driver", "needs_dep"], [
            "error[driver_dependency_missing]: needs_dep: Python module 's5_absent_dependency' "
            "is missing",
            "hint: uv sync --extra needs_dep (plus the extras already in use, e.g. --extra cm4)",
        ]),
        (["--driver", "empty"], [
            "error[device_not_found]: empty: no unit is connected",
        ]),
        (["--driver", "fake"], [
            "error[multiple_devices]: fake: several units are connected: AAAA (FAKE-1), BBBB (FAKE-1)",
            "hint: choose one with --device SERIAL",
        ]),
        (["--driver", "fake", "--device", "CCCC"], [
            "error[device_not_found]: fake: no unit with serial CCCC is connected "
            "(connected: AAAA (FAKE-1), BBBB (FAKE-1))",
        ]),
        (["--driver", "ppk2", "--device", "AAAA"], [
            "error[device_not_found]: ppk2: no unit with serial AAAA is connected (connected: P1 (PPK2))",
        ]),
        (["--driver", "unknown_model"], [
            "error[unsupported_model]: unknown_model: the unit has no digital ports "
            "(variant '2204A', serial XY1)",
        ]),
        (["--driver", "broken"], [
            "error[device_init_failed]: broken/FAKE-1: the unit did not open (PICO_NOT_FOUND)",
        ]),
    ])
    @pytest.mark.parametrize("action", ["--power-only", "--check"])
    def test_reported_with_its_code(self, drivers, powered, capsys, argv, expected, action):
        assert fail([*argv, action], capsys) == expected
        assert powered == []
        for driver in drivers.values():
            assert not any(call[0] in ("power_on", "close")
                           for call in driver.calls if isinstance(call, tuple))

    def test_a_unit_not_chosen_is_never_opened(self, drivers, capsys):
        fail(["--driver", "fake"], capsys)
        assert drivers["fake"].calls == ["detect"]


class TestPowerOnErrors:
    """A unit that does not power the DUT is reported as one that does not open."""

    @pytest.fixture
    def stages(self, monkeypatch):
        """Stand in for what follows the power-on; return the names of the stages reached."""
        stages = []
        for stage in ("run_acquisition", "power_dut_until_stopped", "hold_until_ended"):
            monkeypatch.setattr(monitor, stage, lambda *args, stage=stage: stages.append(stage))
        return stages

    @staticmethod
    def _fail_power_on(monkeypatch, error):
        def power_on(device):
            device.calls.append(("power_on", device.info.serial))
            raise error

        monkeypatch.setattr(FakeDevice, "power_on", power_on)

    @pytest.mark.parametrize("argv", [[], ["--power-only"], ["--hold"]],
                             ids=["run", "power-only", "hold"])
    @pytest.mark.parametrize("make_error, expected", [
        (lambda: DeviceInitError("no answer", driver="fake", model="FAKE-1", hint="plug it in again"),
         ["error[device_init_failed]: fake/FAKE-1: no answer", "hint: plug it in again"]),
        (lambda: UnsupportedModelError("no DUT switch", driver="fake", variant="X", serial="AAAA"),
         ["error[unsupported_model]: fake: no DUT switch (variant 'X', serial AAAA)"]),
    ], ids=["hint", "another-code"])
    def test_reported_with_its_code(self, drivers, stages, monkeypatch, tmp_path, capsys, argv,
                                    make_error, expected):
        self._fail_power_on(monkeypatch, make_error())
        assert fail(["--driver", "fake", "--device", "AAAA", *argv], capsys) == expected
        assert stages == []
        assert not (tmp_path / "process.pid").exists()
        calls = drivers["fake"].calls
        assert calls[2] == ("power_on", "AAAA")
        # Nothing after it but what releases the unit, once each, in the teardown's order.
        off, close = ("power_off", "AAAA"), ("close", "AAAA")
        assert calls[3:] in ([], [off], [close], [off, close])

    def test_an_error_that_is_not_a_drivers_is_not_reported_as_one(self, drivers, stages,
                                                                   monkeypatch, capsys):
        error = RuntimeError("a bug")
        self._fail_power_on(monkeypatch, error)
        with pytest.raises(RuntimeError) as exc:
            monitor.main([])
        assert exc.value is error
        assert capsys.readouterr() == ("", "")
        assert stages == []


class TestListDrivers:
    def test_lists_each_driver_and_whether_it_loads(self, drivers, capsys, tmp_path):
        # Even while a run holds the PID file: listing touches no unit.
        (tmp_path / "process.pid").write_text("4242")
        monitor.main(["--list-drivers"])
        out, err = capsys.readouterr()
        assert out.splitlines() == [
            "ppk2 (default): usable",
            "fake: usable",
            "scope: usable",
            "empty: usable",
            "unknown_model: usable",
            "broken: usable",
            "absent: not usable: error[driver_not_installed]: absent: driver package "
            "'s5_absent_pkg' is missing or not checked out",
            "  hint: git submodule update --init s5_absent_pkg",
            "needs_dep: not usable: error[driver_dependency_missing]: needs_dep: Python module "
            "'s5_absent_dependency' is missing",
            "  hint: uv sync --extra needs_dep (plus the extras already in use, e.g. --extra cm4)",
        ]
        assert err == ""
        assert all(driver.calls == [] for driver in drivers.values())

    def test_the_real_registry_lists_the_ppk2_first(self, capsys):
        # The picoscope line depends on what is installed here; see
        # TestPicoscopeInstallStates.
        monitor.main(["--list-drivers"])
        assert capsys.readouterr().out.splitlines()[0] == "ppk2 (default): usable"


class TestWithoutThePpk2Extra:
    """The real registry where pyserial, which the ppk2 extra installs, is absent (S6)."""

    ERROR = "error[driver_dependency_missing]: ppk2: Python module 'serial' is missing"
    HINT = "hint: uv sync --extra ppk2 (plus the extras already in use, e.g. --extra cm4)"

    @pytest.fixture(autouse=True)
    def _no_pyserial(self, monkeypatch):
        # Re-import the adapter with pyserial blocked; both are restored afterwards.
        monkeypatch.delitem(sys.modules, "drivers.ppk2_adapter")
        monkeypatch.setitem(sys.modules, "serial", None)

    def test_list_drivers_reports_the_missing_extra(self, capsys):
        monitor.main(["--list-drivers"])
        out, err = capsys.readouterr()
        assert out.splitlines()[:2] == [f"ppk2 (default): not usable: {self.ERROR}", f"  {self.HINT}"]
        assert err == ""

    @pytest.mark.parametrize("argv", [[], ["--check"], ["--power-only"]])
    def test_a_run_reports_the_missing_extra(self, powered, capsys, argv):
        assert fail(argv, capsys) == [self.ERROR, self.HINT]
        assert powered == []


class NotInstalled(importlib.abc.MetaPathFinder):
    """Fails the import of ``name`` the way an uninstalled package does, even where it is installed.

    None in sys.modules would not do for a package: importing one of its
    submodules would then name the submodule as the missing module.
    """

    def __init__(self, name):
        self.name = name

    def find_spec(self, fullname, path, target=None):
        if fullname == self.name:
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None


class TestPicoscopeInstallStates:
    """--list-drivers on the real registry, in each install state of the picoscope driver (S8).

    The states are made whatever is installed here: the submodule, picosdk or
    numpy is hidden, or picosdk is a fake under tmp_path whose ps2000a import
    loads, or raises as the real one does without a usable libps2000a. The PPK2
    and the Adecwatts MV2 (ADR 0021) stay installed: their lines come before
    and after the picoscope's, unchanged whatever its state.

    The adapter loads picosdk in a helper process (S9), which imports the fake
    from the module search path it shares with this process. A module hidden by
    a finder in this process is not hidden there, so those states run the helper
    in this process instead.
    """

    PPK2 = "ppk2 (default): usable"
    ADECWATTS = "adecwatts: usable"
    MCP39F = "mcp39f: usable"
    # picosdk.errors as installed (picosdk 1.1), reduced to what ps2000a raises.
    PICOSDK_ERRORS = ("class CannotFindPicoSDKError(IOError): pass\n"
                      "class CannotOpenPicoSDKError(IOError): pass\n")

    @staticmethod
    def _reimported(name):
        return name == "drivers.picoscope_adapter" or name.partition(".")[0] == "picosdk"

    @pytest.fixture(autouse=True)
    def _fresh_import(self, monkeypatch, tmp_path):
        # The adapter and picosdk are imported anew, then the originals restored.
        for name in [name for name in sys.modules if self._reimported(name)]:
            monkeypatch.delitem(sys.modules, name)
        monkeypatch.syspath_prepend(str(tmp_path))
        yield
        for name in [name for name in sys.modules if self._reimported(name)]:
            del sys.modules[name]

    def _fake_picosdk(self, tmp_path, ps2000a_source):
        package = tmp_path / "picosdk"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "errors.py").write_text(self.PICOSDK_ERRORS)
        (package / "ps2000a.py").write_text(ps2000a_source)
        importlib.invalidate_caches()

    def _list(self, capsys):
        monitor.main(["--list-drivers"])
        out, err = capsys.readouterr()
        assert err == ""
        return out.splitlines()

    def test_without_the_submodule(self, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "picoscope_mso", None)
        assert self._list(capsys) == [
            self.PPK2,
            "picoscope: not usable: error[driver_not_installed]: picoscope: driver package "
            "'picoscope_mso' is missing or not checked out",
            "  hint: git submodule update --init picoscope_mso",
            self.ADECWATTS,
            self.MCP39F,
        ]

    @pytest.mark.parametrize("missing", ["picosdk", "numpy"])
    def test_without_the_extra(self, monkeypatch, tmp_path, capsys, missing):
        # picosdk itself, or numpy, which picosdk imports when ps2000a loads.
        monkeypatch.setattr(spawn_helper, "call", lambda function, *args: function(*args))
        self._fake_picosdk(tmp_path, "import numpy\nps2000a = object()\n")
        monkeypatch.delitem(sys.modules, missing, raising=False)
        monkeypatch.setattr(sys, "meta_path", [NotInstalled(missing), *sys.meta_path])
        assert self._list(capsys) == [
            self.PPK2,
            f"picoscope: not usable: error[driver_dependency_missing]: picoscope: Python module "
            f"'{missing}' is missing",
            "  hint: uv sync --extra picoscope (plus the extras already in use, e.g. --extra cm4)",
            self.ADECWATTS,
            self.MCP39F,
        ]

    def test_with_both_and_the_native_library(self, tmp_path, capsys):
        # The fake records the process that loads it.
        self._fake_picosdk(tmp_path, "import os, pathlib\n"
                                     "pathlib.Path(__file__).with_name('loaded_by').write_text("
                                     "str(os.getpid()))\n"
                                     "ps2000a = object()\n")
        assert self._list(capsys) == [self.PPK2, "picoscope: usable", self.ADECWATTS, self.MCP39F]
        # It only measures, so the options it cannot honour are refused (ADR 0013, 2.3).
        assert registry.load_driver("picoscope").capabilities == MEASURE_ONLY
        # Loaded by the helper, never here (ADR 0013, addendum A1).
        assert int((tmp_path / "picosdk" / "loaded_by").read_text()) != os.getpid()
        assert "picosdk.ps2000a" not in sys.modules

    @pytest.mark.parametrize(("raised", "message", "problem", "hint"), [
        ("CannotFindPicoSDKError", "PicoSDK (ps2000a) not found, check LD_LIBRARY_PATH",
         "cannot be found",
         "install libps2000a from Pico's packages; this project does not redistribute it"),
        ("CannotOpenPicoSDKError",
         "PicoSDK (ps2000a) not compatible (check 32 vs 64-bit): libpicoipp.so.1: cannot open "
         "shared object file: No such file or directory",
         "cannot be loaded",
         "install the libps2000a build for this host's architecture, with the libraries it "
         "needs, from Pico's packages"),
    ], ids=["not-found", "not-loadable"])
    def test_with_both_but_no_usable_native_library(self, tmp_path, capsys, raised, message,
                                                    problem, hint):
        self._fake_picosdk(tmp_path, f"from picosdk.errors import {raised}\n"
                                     f"raise {raised}({message!r})\n")
        assert self._list(capsys) == [
            self.PPK2,
            f"picoscope: not usable: error[driver_dependency_missing]: picoscope: native library "
            f"libps2000a {problem} ({message})",
            f"  hint: {hint}",
            self.ADECWATTS,
            self.MCP39F,
        ]


class TestCheck:
    def test_opens_then_releases_the_unit_without_powering_it(self, drivers, capsys):
        monitor.main(["--check"])
        assert capsys.readouterr() == ("ok: ppk2/PPK2: serial P1 at /dev/P1\n", "")
        assert drivers["ppk2"].calls == [
            "detect",
            ("open", "P1", DeviceSettings(mode="ampere_meter", source_voltage_mv=5000)),
            ("close", "P1"),
        ]

    def test_checks_the_unit_and_options_of_the_command_line(self, drivers, capsys):
        monitor.main(["--driver", "fake", "--device", "BBBB", "-v", "3300", "--check"])
        assert capsys.readouterr().out == "ok: fake/FAKE-1: serial BBBB at /dev/BBBB\n"
        assert drivers["fake"].calls[1:] == [
            ("open", "BBBB", DeviceSettings(mode="ampere_meter", source_voltage_mv=3300)),
            ("close", "BBBB"),
        ]

    def test_a_unit_without_location(self, drivers, capsys):
        drivers["scope"].units = [DeviceInfo(driver="scope", model="FAKE-SCOPE", serial="S1",
                                             location=None)]
        monitor.main(["--driver", "scope", "--check"])
        assert capsys.readouterr().out == "ok: scope/FAKE-SCOPE: serial S1\n"

    def test_refused_while_a_run_holds_the_pid_file(self, drivers, tmp_path):
        (tmp_path / "process.pid").write_text("4242")
        with pytest.raises(SystemExit) as exc:
            monitor.main(["--check"])
        assert exc.value.code == 1
        assert drivers["ppk2"].calls == []

    @pytest.mark.parametrize("argv", [
        ["--check", "--stop"], ["--check", "--list-drivers"], ["--list-drivers", "--stop"],
    ])
    def test_one_action_at_a_time(self, argv):
        with pytest.raises(SystemExit) as exc:
            monitor.process_arguments(argv)
        assert exc.value.code == 2


class TestCapabilities:
    """Options are checked against the selected driver's capabilities, before detection."""

    @pytest.mark.parametrize("argv, expected", [
        (["-v", "799"],
         "error[invalid_configuration]: ppk2: the -v (voltage) value must be between 800 and 5000 mV, "
         "got 799"),
        (["-v", "5001"],
         "error[invalid_configuration]: ppk2: the -v (voltage) value must be between 800 and 5000 mV, "
         "got 5001"),
        (["--driver", "scope", "-m", "source_meter"],
         "error[invalid_configuration]: scope: -m source_meter is not supported "
         "(supported modes: ampere_meter)"),
        (["--driver", "scope", "-v", "3300"],
         "error[invalid_configuration]: scope: -v does not apply: the driver does not supply the DUT"),
        (["--driver", "scope", "-v", "5000"],
         "error[invalid_configuration]: scope: -v does not apply: the driver does not supply the DUT"),
        (["--driver", "scope", "--power-only"],
         "error[invalid_configuration]: scope: --power-only needs a driver that switches DUT power"),
        (["--driver", "scope", "--hold"],
         "error[invalid_configuration]: scope: --hold needs a driver that switches DUT power"),
        (["--pico-gain", "12"],
         "error[invalid_configuration]: ppk2: --pico-gain applies to --driver picoscope only"),
        (["--driver", "scope", "--pico-range-mv", "1000", "--pico-shunt-ohm", "1", "--pico-gain", "1"],
         "error[invalid_configuration]: scope: --pico-range-mv, --pico-shunt-ohm, --pico-gain apply "
         "to --driver picoscope only"),
    ])
    def test_an_option_the_driver_cannot_honour(self, drivers, powered, capsys, argv, expected):
        assert fail(argv, capsys) == [expected]
        # Rejected before any hardware is touched.
        assert all(driver.calls == [] for driver in drivers.values())

    @pytest.mark.parametrize("rate", [50_000, 100_001])
    def test_a_driver_off_the_contract_rate(self, drivers, powered, capsys, rate):
        # The collector would refuse it only once forked, leaving the reader
        # queuing and the run ending with status 0.
        drivers["scope"].capabilities = dataclasses.replace(MEASURE_ONLY, sample_rate_hz=rate)
        assert fail(["--driver", "scope", "-t", "5"], capsys) == [
            f"error[invalid_configuration]: scope: the driver delivers {rate} samples per second; "
            "the collector needs 100000"]
        assert all(driver.calls == [] for driver in drivers.values())

    @pytest.mark.parametrize("voltage", [800, 3300, 5000])
    def test_a_voltage_within_the_range(self, drivers, powered, voltage):
        monitor.main(["-v", str(voltage), "--power-only"])
        assert drivers["ppk2"].calls[1] == (
            "open", "P1", DeviceSettings(mode="ampere_meter", source_voltage_mv=voltage))

    def test_source_meter_is_passed_to_a_driver_that_has_it(self, drivers, powered):
        monitor.main(["-m", "source_meter", "-v", "3300", "--power-only"])
        assert drivers["ppk2"].calls[1] == (
            "open", "P1", DeviceSettings(mode="source_meter", source_voltage_mv=3300))

    def test_a_measure_only_driver_opens_without_a_voltage(self, drivers, monkeypatch):
        runs = []
        monkeypatch.setattr(monitor, "run_acquisition", lambda config, device: runs.append(device))
        monitor.main(["--driver", "scope", "-t", "5"])
        assert drivers["scope"].calls == [
            "detect",
            ("open", "S1", DeviceSettings(mode="ampere_meter", source_voltage_mv=None)),
            ("power_on", "S1"),
        ]
        assert [device.info.serial for device in runs] == ["S1"]

    def test_a_driver_without_modes_gets_none(self):
        config = monitor.process_arguments([])
        driver = FakeDriver("plain", capabilities=DriverCapabilities(
            sample_rate_hz=100_000, modes=(), source_voltage_mv=None, dut_power_control=False))
        assert monitor.device_settings(config, driver) == DeviceSettings(mode=None, source_voltage_mv=None)


class Bus:
    """The PPK2s a faked USB bus lists, and the ports (and fake APIs) the driver opened."""

    def __init__(self):
        self.connected = []
        self.opened = []
        self.apis = []
        self.calibrated = True


@pytest.fixture
def bus(monkeypatch):
    """Put the real ppk2 driver on a faked USB bus, with no delay between retries."""
    bus = Bus()

    class Api(FakePpk2Api):
        list_devices = staticmethod(lambda: list(bus.connected))

        def __init__(self, port, **kwargs):
            super().__init__(calibrated=bus.calibrated)
            bus.opened.append(port)
            bus.apis.append(self)

    monkeypatch.setattr(ppk2_adapter, "PPK2_API", Api)
    monkeypatch.setattr(ppk2_adapter, "configure_serial_line", lambda port: None)
    monkeypatch.setattr(ppk2_adapter, "read_calibration", lambda api, **kw: api.calibrated)
    monkeypatch.setattr(ppk2_adapter.time, "sleep", lambda _: None)
    return bus


class TestPpk2:
    """The real ppk2 driver through main(): detection reports every unit, --device picks one."""

    def test_no_unit_connected(self, bus, powered, capsys):
        # What an unplugged PPK2 gives, once detection has waited out a USB
        # re-enumeration.
        assert fail(["--power-only"], capsys) == ["error[device_not_found]: ppk2: no unit is connected"]
        assert bus.opened == []

    def test_several_units_without_device(self, bus, powered, capsys):
        bus.connected = [("/dev/ttyACM0", "AAAA0000"), ("/dev/ttyACM1", "BBBB1111")]
        assert fail(["--power-only"], capsys) == [
            "error[multiple_devices]: ppk2: several units are connected: AAAA0000 (PPK2), BBBB1111 (PPK2)",
            "hint: choose one with --device SERIAL",
        ]
        assert bus.opened == []

    def test_device_opens_the_unit_it_names(self, bus, powered):
        bus.connected = [("/dev/ttyACM0", "AAAA0000"), ("/dev/ttyACM1", "BBBB1111")]
        monitor.main(["--device", "BBBB1111", "--power-only"])
        assert bus.opened == ["/dev/ttyACM1"]
        # The PPK2 receives the commands of a run without --device.
        assert powered[0].api.commands == [("set_source_voltage", 5000), ("use_ampere_meter",),
                                           ("toggle_DUT_power", "ON")]

    def test_check_on_an_unplugged_ppk2(self, bus, capsys):
        assert fail(["--check"], capsys) == ["error[device_not_found]: ppk2: no unit is connected"]

    def test_check_configures_then_releases_the_unit_without_powering_it(self, bus, capsys):
        bus.connected = [("/dev/ttyACM0", "AAAA0000")]
        monitor.main(["--check"])
        assert capsys.readouterr() == ("ok: ppk2/PPK2: serial AAAA0000 at /dev/ttyACM0\n", "")
        [api] = bus.apis
        assert api.commands == [("set_source_voltage", 5000), ("use_ampere_meter",), ("close",)]

    def test_a_unit_that_never_calibrates(self, bus, powered, capsys):
        bus.connected = [("/dev/ttyACM0", "AAAA0000")]
        bus.calibrated = False
        assert fail(["--power-only"], capsys) == [
            "error[device_init_failed]: ppk2/PPK2: failed to read the calibration metadata of "
            "AAAA0000; aborting to avoid inaccurate measurements",
        ]
        assert powered == []

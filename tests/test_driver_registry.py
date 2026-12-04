"""Unit tests for the driver registry (drivers/registry.py, ADR 0013 S2).

Hardware-free and independent of the drivers actually installed: each test
points a monkeypatched registry at fake adapter modules. A fake that must load is
placed in sys.modules. A fake whose import must fail is a source file under
tmp_path, so the import machinery itself raises the failure; an empty directory
is exactly what an uninitialized submodule leaves. A missing dependency is
blocked through sys.modules, where None makes importing it raise
ModuleNotFoundError.
"""

import importlib
import re
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Literal, get_args, get_origin, get_type_hints

import pytest

import limits
from drivers import registry
from drivers.base import DeviceSettings, DriverCapabilities
from drivers.errors import (
    DriverDependencyError,
    DriverNotInstalledError,
    DriverNotRegisteredError,
    MonitoringDriverError,
)
from drivers.registry import DEFAULT_DRIVER, DRIVERS, DriverEntry, load_driver

REPO_ROOT = Path(__file__).resolve().parent.parent

# The fake driver: its adapter imports the driver package, as the real ones do.
ADAPTER = "fake_adapter"
PACKAGE = "fake_pkg"
ENTRY = DriverEntry(adapter=ADAPTER, package=PACKAGE, extra="fake")

# picosdk.errors as installed (picosdk 1.1); ps2000a raises one of them at import.
PICOSDK_ERRORS = """
class PicoError(Exception):
    pass

class CannotFindPicoSDKError(PicoError, IOError):
    pass

class CannotOpenPicoSDKError(PicoError, IOError):
    pass
"""
SDK_NOT_FOUND = "PicoSDK (ps2000a) not found, check LD_LIBRARY_PATH"
SDK_NOT_LOADABLE = ("PicoSDK (ps2000a) not compatible (check 32 vs 64-bit): libpicoipp.so.1: "
                    "cannot open shared object file: No such file or directory")


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """Write fake modules under tmp_path, importable for this test only.

    ``tree(path, source)`` writes one file, ``tree(path)`` creates an empty
    directory. Every module imported from tmp_path is dropped afterwards.
    """
    monkeypatch.syspath_prepend(str(tmp_path))

    def write(relative, source=None):
        path = tmp_path / relative
        if source is None:
            path.mkdir(parents=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(source))
        importlib.invalidate_caches()

    yield write
    tops = {path.stem for path in tmp_path.iterdir()}
    for name in [name for name in sys.modules if name.partition(".")[0] in tops]:
        del sys.modules[name]


def _register(monkeypatch, **entries):
    monkeypatch.setattr(registry, "DRIVERS", entries)


def _fake_picosdk(tree, raised, message=SDK_NOT_FOUND):
    """A driver package on a fake picosdk whose ps2000a raises ``raised(message)`` at import."""
    tree("picosdk/__init__.py", "")
    tree("picosdk/errors.py", PICOSDK_ERRORS)
    tree("picosdk/ps2000a.py", f"from picosdk.errors import {raised}\nraise {raised}({message!r})\n")
    tree(f"{PACKAGE}/__init__.py", "from picosdk.ps2000a import ps2000a\n")
    tree(f"{ADAPTER}.py", f"import {PACKAGE}\nDRIVER = None\n")


def _load_error(name="fake"):
    with pytest.raises(MonitoringDriverError) as caught:
        load_driver(name)
    return caught.value


class TestRealRegistry:
    def test_the_default_is_the_registered_ppk2_driver(self):
        # Omitting --driver keeps meaning the PPK2 (ADR 0013, 2.3).
        assert DEFAULT_DRIVER == "ppk2"
        assert DEFAULT_DRIVER in DRIVERS

    def test_every_driver_package_is_a_submodule(self):
        # The not-installed hint is "git submodule update --init <package>".
        lines = (REPO_ROOT / ".gitmodules").read_text().splitlines()
        paths = {line.split("=", 1)[1].strip() for line in lines if line.strip().startswith("path")}
        assert {entry.package for entry in DRIVERS.values()} <= paths

    def test_every_extra_is_declared(self):
        # The dependency hint is "uv sync --extra <extra>".
        with open(REPO_ROOT / "pyproject.toml", "rb") as file:
            declared = set(tomllib.load(file)["project"]["optional-dependencies"])
        assert {entry.extra for entry in DRIVERS.values()} - {None} <= declared

    def test_no_driver_dependency_is_a_core_dependency(self):
        # A deployment without a driver must not install that driver's
        # dependencies (ADR 0013, 1: "Why drivers must be optional").
        with open(REPO_ROOT / "pyproject.toml", "rb") as file:
            project = tomllib.load(file)["project"]
        def names(requirements):
            return {re.match(r"[A-Za-z0-9._-]+", requirement)[0].lower() for requirement in requirements}

        in_extras = names(requirement for entry in DRIVERS.values() if entry.extra is not None
                          for requirement in project["optional-dependencies"][entry.extra])
        assert {"pyserial", "picosdk", "numpy"} <= in_extras
        assert not in_extras & names(project["dependencies"])


class TestLoading:
    def test_returns_the_adapter_driver(self, monkeypatch):
        adapter = ModuleType(ADAPTER)
        adapter.DRIVER = object()
        monkeypatch.setitem(sys.modules, ADAPTER, adapter)
        _register(monkeypatch, fake=ENTRY)
        assert load_driver("fake") is adapter.DRIVER

    def test_imports_only_the_selected_adapter(self, monkeypatch, tree):
        tree("alpha_adapter.py", "DRIVER = 'alpha'\n")
        tree("beta_adapter.py", "DRIVER = 'beta'\n")
        _register(monkeypatch,
                  alpha=DriverEntry(adapter="alpha_adapter", package="alpha_pkg", extra=None),
                  beta=DriverEntry(adapter="beta_adapter", package="beta_pkg", extra=None))
        assert load_driver("alpha") == "alpha"
        assert "alpha_adapter" in sys.modules
        assert "beta_adapter" not in sys.modules

    def test_importing_the_registry_loads_no_adapter(self):
        # A fresh interpreter, every driver dependency blocked: the import pulls
        # in the drivers package and the standard library only.
        probe = textwrap.dedent("""
            import sys
            for name in ("ppk2", "serial", "picosdk", "picoscope_mso", "numpy", "adecwatts", "mcp39f"):
                sys.modules[name] = None
            before = set(sys.modules)
            import drivers.registry
            loaded = set(sys.modules) - before
            print(sorted(name for name in loaded if name.split(".")[0] not in sys.stdlib_module_names))
        """)
        result = subprocess.run([sys.executable, "-c", probe], cwd=REPO_ROOT,
                                capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(["drivers", "drivers.base", "drivers.errors", "drivers.registry"])


class TestUnknownDriver:
    def test_raises_not_registered_and_lists_the_registered_drivers(self, monkeypatch):
        # Neither adapter exists, so any import attempt would raise ModuleNotFoundError.
        _register(monkeypatch,
                  beta=DriverEntry(adapter="absent_beta_adapter", package="beta_pkg", extra=None),
                  alpha=DriverEntry(adapter="absent_alpha_adapter", package="alpha_pkg", extra=None))
        error = _load_error("gamma")
        assert type(error) is DriverNotRegisteredError
        assert (error.code, error.driver, error.model) == ("driver_not_registered", "gamma", None)
        assert error.message == "not a registered driver"
        assert error.hint == "choose one of: alpha, beta"
        assert error.__cause__ is None


class TestNotInstalled:
    @pytest.mark.parametrize(("empty_dir", "statement", "cause"), [
        (False, f"from {PACKAGE} import API", ModuleNotFoundError),
        # The empty directory imports as a namespace package lacking API.
        (True, f"from {PACKAGE} import API", ImportError),
        (True, f"import {PACKAGE}.core", ModuleNotFoundError),
    ], ids=["absent", "uninitialized-from-import", "uninitialized-submodule-import"])
    def test_missing_driver_package(self, monkeypatch, tree, empty_dir, statement, cause):
        if empty_dir:
            tree(PACKAGE)
        tree(f"{ADAPTER}.py", f"{statement}\nDRIVER = None\n")
        _register(monkeypatch, fake=ENTRY)
        error = _load_error()
        assert type(error) is DriverNotInstalledError
        assert (error.code, error.driver, error.model) == ("driver_not_installed", "fake", None)
        assert error.message == "driver package 'fake_pkg' is missing or not checked out"
        assert error.hint == "git submodule update --init fake_pkg"
        assert type(error.__cause__) is cause


class TestDependencyMissing:
    @pytest.mark.parametrize(("extra", "hint"), [
        ("fake", "uv sync --extra fake (plus the extras already in use, e.g. --extra cm4)"),
        (None, "uv sync (plus the extras already in use, e.g. --extra cm4)"),
    ], ids=["in-an-extra", "core-dependency"])
    def test_missing_python_module(self, monkeypatch, tree, extra, hint):
        # The driver package is checked out, but pyserial is not installed.
        tree(f"{PACKAGE}/__init__.py", "import serial\nAPI = object()\n")
        tree(f"{ADAPTER}.py", f"from {PACKAGE} import API\nDRIVER = API\n")
        monkeypatch.setitem(sys.modules, "serial", None)
        _register(monkeypatch, fake=DriverEntry(adapter=ADAPTER, package=PACKAGE, extra=extra))
        error = _load_error()
        assert type(error) is DriverDependencyError
        assert (error.code, error.driver, error.model) == ("driver_dependency_missing", "fake", None)
        assert error.message == "Python module 'serial' is missing"
        assert error.hint == hint
        assert type(error.__cause__) is ModuleNotFoundError

    @pytest.mark.parametrize("missing", [f"{PACKAGE}_dep", f"{ADAPTER}_dep"],
                             ids=["named-like-the-package", "named-like-the-adapter"])
    def test_a_module_named_like_the_driver_is_a_dependency(self, monkeypatch, tree, missing):
        # Only the package or one of its submodules means it is not checked out,
        # and only the adapter's own package a defect: a prefix is not enough.
        tree(f"{PACKAGE}/__init__.py", f"import {missing}\nAPI = object()\n")
        tree(f"{ADAPTER}.py", f"from {PACKAGE} import API\nDRIVER = API\n")
        monkeypatch.setitem(sys.modules, missing, None)
        _register(monkeypatch, fake=ENTRY)
        error = _load_error()
        assert type(error) is DriverDependencyError
        assert error.message == f"Python module {missing!r} is missing"
        assert error.hint == "uv sync --extra fake (plus the extras already in use, e.g. --extra cm4)"


class TestNativeSDKMissing:
    ENTRY = DriverEntry(adapter=ADAPTER, package=PACKAGE, extra="fake", native_library="libps2000a")

    def test_reported_as_a_dependency_naming_the_library(self, monkeypatch, tree):
        _fake_picosdk(tree, "CannotFindPicoSDKError")
        _register(monkeypatch, fake=self.ENTRY)
        error = _load_error()
        assert type(error) is DriverDependencyError
        assert (error.code, error.driver, error.model) == ("driver_dependency_missing", "fake", None)
        assert error.message == f"native library libps2000a cannot be found ({SDK_NOT_FOUND})"
        assert error.hint == "install libps2000a from Pico's packages; this project does not redistribute it"
        assert type(error.__cause__) is sys.modules["picosdk.errors"].CannotFindPicoSDKError

    def test_an_unloadable_library_is_reported_as_a_dependency(self, monkeypatch, tree):
        # Found, but built for another architecture or missing a library it needs.
        _fake_picosdk(tree, "CannotOpenPicoSDKError", SDK_NOT_LOADABLE)
        _register(monkeypatch, fake=self.ENTRY)
        error = _load_error()
        assert type(error) is DriverDependencyError
        assert (error.code, error.driver, error.model) == ("driver_dependency_missing", "fake", None)
        assert error.message == f"native library libps2000a cannot be loaded ({SDK_NOT_LOADABLE})"
        assert error.hint == ("install the libps2000a build for this host's architecture, "
                              "with the libraries it needs, from Pico's packages")
        assert type(error.__cause__) is sys.modules["picosdk.errors"].CannotOpenPicoSDKError

    @pytest.mark.parametrize("raised", ["CannotFindPicoSDKError", "CannotOpenPicoSDKError"])
    def test_not_classified_for_a_driver_without_a_native_library(self, monkeypatch, tree, raised):
        _fake_picosdk(tree, raised)
        _register(monkeypatch, fake=ENTRY)
        with pytest.raises(OSError) as caught:
            load_driver("fake")
        assert type(caught.value) is getattr(sys.modules["picosdk.errors"], raised)


class TestDefectsPropagate:
    """Failures no install step fixes are bugs: they keep their own type."""

    @pytest.mark.parametrize(("adapter", "files", "raised"), [
        # Registered, but the adapter module does not exist.
        ("fake_drivers.absent_adapter", {"fake_drivers/__init__.py": ""}, ModuleNotFoundError),
        (ADAPTER, {f"{ADAPTER}.py": "raise RuntimeError('adapter bug')\n"}, RuntimeError),
        # A dependency that is installed but lacks the name imported from it.
        (ADAPTER, {"fake_dep.py": "", f"{ADAPTER}.py": "from fake_dep import nothing\n"}, ImportError),
    ], ids=["absent-adapter", "adapter-raises", "name-missing-from-a-dependency"])
    def test_raised_unchanged(self, monkeypatch, tree, adapter, files, raised):
        for path, source in files.items():
            tree(path, source)
        _register(monkeypatch, fake=DriverEntry(adapter=adapter, package=PACKAGE, extra="fake"))
        with pytest.raises(raised) as caught:
            load_driver("fake")
        assert type(caught.value) is raised


# ADR 0021: a records driver timestamps and formats its own lines.
RECORDS = DriverEntry(adapter="records_adapter", package="records_pkg", extra=None,
                      pipeline="records")
SAMPLES = DriverEntry(adapter="samples_adapter", package="samples_pkg", extra=None)


class TestPipelines:
    """Which pipeline a driver runs on (ADR 0021, 1): its registry entry alone says."""

    def test_the_two_pipeline_names(self):
        assert (registry.SAMPLES_PIPELINE, registry.RECORDS_PIPELINE) == ("samples", "records")

    def test_an_entry_is_on_the_samples_pipeline_unless_it_says_otherwise(self):
        assert DriverEntry(adapter="a", package="p", extra=None).pipeline == "samples"
        assert DriverEntry(adapter="a", package="p", extra="x", native_library="lib").pipeline == "samples"
        assert RECORDS.pipeline == "records"

    @pytest.mark.parametrize("name", ["ppk2", "picoscope"])
    def test_the_ppk2_and_picoscope_are_samples_drivers(self, name):
        assert DRIVERS[name].pipeline == "samples"
        assert registry.pipeline_of(name) == "samples"

    def test_pipeline_of_returns_the_entry_pipeline(self, monkeypatch):
        _register(monkeypatch, smp=SAMPLES, rec=RECORDS)
        assert registry.pipeline_of("rec") == "records"
        assert registry.pipeline_of("smp") == "samples"

    @pytest.mark.parametrize("entries", [
        {},
        {"rec": RECORDS},
        # The default driver and the first entry on the records pipeline: an
        # unknown name must not borrow either's.
        {"ppk2": RECORDS, "rec": RECORDS, "smp": SAMPLES},
    ], ids=["empty", "records-only", "default-is-records"])
    def test_an_unregistered_name_is_on_the_samples_pipeline(self, monkeypatch, entries):
        _register(monkeypatch, **entries)
        assert registry.pipeline_of("nope") == "samples"
        assert registry.pipeline_of("") == "samples"

    def test_an_unregistered_name_still_fails_in_load_driver(self, monkeypatch):
        _register(monkeypatch, rec=RECORDS)
        assert registry.pipeline_of("nope") == "samples"
        error = _load_error("nope")
        assert type(error) is DriverNotRegisteredError
        assert (error.code, error.driver) == ("driver_not_registered", "nope")

    def test_pipeline_of_imports_no_adapter(self, monkeypatch, tree):
        # One adapter would load, the other fails at import: asking their
        # pipeline imports neither.
        tree("records_adapter.py", "DRIVER = 'records'\n")
        tree("samples_adapter.py", "raise RuntimeError('imported')\n")
        _register(monkeypatch, rec=RECORDS, smp=SAMPLES)
        assert registry.pipeline_of("rec") == "records"
        assert registry.pipeline_of("smp") == "samples"
        assert "records_adapter" not in sys.modules
        assert "samples_adapter" not in sys.modules
        assert load_driver("rec") == "records"


class TestIsRecords:
    """``is_records(name)``: the records dispatch of every site (ADR 0021, 1), asked of the registry.

    True exactly for a registered entry on the records pipeline; the entry
    alone decides, never the name, and nothing is loaded to answer.
    """

    @pytest.mark.parametrize("name", ["ppk2", "picoscope", "adecwatts", "mcp39f"])
    def test_the_real_entries(self, name):
        assert registry.is_records(name) is (name in {"adecwatts", "mcp39f"})

    def test_the_entry_decides_not_the_name(self, monkeypatch):
        # "adecwatts" is registered here on the samples pipeline, and the
        # records entries have other names.
        _register(monkeypatch, smp=SAMPLES, rec=RECORDS, adecwatts=SAMPLES, other=RECORDS)
        assert registry.is_records("rec") is True
        assert registry.is_records("other") is True
        assert registry.is_records("smp") is False
        assert registry.is_records("adecwatts") is False

    @pytest.mark.parametrize("entries", [
        {},
        {"rec": RECORDS},
        # The default driver and the first entry on the records pipeline: an
        # unregistered name must not borrow either's.
        {"ppk2": RECORDS, "rec": RECORDS, "smp": SAMPLES},
        {"smp": SAMPLES, "ppk2": RECORDS},
    ], ids=["empty", "records-only", "default-and-first-records", "default-records"])
    @pytest.mark.parametrize("name", ["nope", "", "adecwatts", "REC", "rec "])
    def test_an_unregistered_name_is_not_a_records_driver(self, monkeypatch, entries, name):
        _register(monkeypatch, **entries)
        assert name not in entries
        assert registry.is_records(name) is False

    def test_it_agrees_with_pipeline_of(self, monkeypatch):
        _register(monkeypatch, smp=SAMPLES, rec=RECORDS)
        for name in ("smp", "rec", "nope"):
            assert registry.is_records(name) is (registry.pipeline_of(name) == "records")

    def test_it_imports_no_adapter(self, monkeypatch, tree):
        # One adapter would load, the other fails at import: asking imports neither.
        tree("records_adapter.py", "DRIVER = 'records'\n")
        tree("samples_adapter.py", "raise RuntimeError('imported')\n")
        _register(monkeypatch, rec=RECORDS, smp=SAMPLES)
        assert registry.is_records("rec") is True
        assert registry.is_records("smp") is False
        assert registry.is_records("nope") is False
        assert "records_adapter" not in sys.modules
        assert "samples_adapter" not in sys.modules
        # The control: the records adapter does load when asked to.
        assert load_driver("rec") == "records"

    def test_the_real_registry_answers_with_every_driver_blocked(self):
        # A fresh interpreter, every driver package and dependency blocked (an
        # import of one raises): the answers come, and only the registry and
        # the standard library are loaded.
        probe = textwrap.dedent("""
            import sys
            for name in ("ppk2", "serial", "picosdk", "picoscope_mso", "numpy", "adecwatts", "mcp39f"):
                sys.modules[name] = None
            import drivers.registry as registry
            before = set(sys.modules)
            answers = {name: registry.is_records(name) for name in ("ppk2", "picoscope", "adecwatts", "mcp39f", "nope")}
            loaded = set(sys.modules) - before
            print(answers)
            print(sorted(loaded))
        """)
        result = subprocess.run([sys.executable, "-c", probe], cwd=REPO_ROOT,
                                capture_output=True, text=True, check=False, timeout=60)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            str({"ppk2": False, "picoscope": False, "adecwatts": True, "mcp39f": True, "nope": False}), "[]"]

    def test_pipeline_of_is_typed_with_the_two_pipelines_only(self):
        returned = get_type_hints(registry.pipeline_of)["return"]
        assert get_origin(returned) is Literal
        assert get_args(returned) == ("samples", "records")
        assert get_type_hints(registry.is_records)["return"] is bool
        # Every real entry is on one of them.
        assert {registry.pipeline_of(name) for name in DRIVERS} <= {"samples", "records"}


class TestRecordsContract:
    """The contract fields ADR 0021, 2 adds; every existing value stays as it was."""

    def test_samples_range_defaults_to_none(self):
        capabilities = DriverCapabilities(sample_rate_hz=100_000, modes=("ampere_meter",),
                                          source_voltage_mv=None, dut_power_control=False)
        assert capabilities.samples_range is None
        assert DriverCapabilities(sample_rate_hz=100, modes=(), source_voltage_mv=None,
                                  dut_power_control=False, samples_range=(1, 100)).samples_range == (1, 100)

    def test_the_ppk2_declares_no_samples_range(self):
        # Its -s bounds stay limits.SAMPLES_MIN and SAMPLES_MAX.
        ppk2_adapter = importlib.import_module("drivers.ppk2_adapter")
        assert ppk2_adapter.DRIVER.capabilities.samples_range is None

    def test_the_adecwatts_maximum(self):
        # A value per mains half-cycle: 100 per second at 50 Hz.
        assert limits.ADECWATTS_SAMPLES_MAX == 100

    def test_the_new_settings_are_none_by_default(self):
        settings = DeviceSettings(mode="ampere_meter", source_voltage_mv=5000)
        assert (settings.config_path, settings.output_format, settings.channels,
                settings.rows_per_s) == (None, None, None, None)
        # A samples driver's settings compare equal to what they were before.
        assert settings == DeviceSettings(mode="ampere_meter", source_voltage_mv=5000, range_mv=None,
                                          shunt_ohm=None, gain=None)

    def test_the_new_settings_are_kept_as_given(self):
        settings = DeviceSettings(config_path="/etc/adecwatts.toml", output_format="rich",
                                  channels="m1.ch1,m2.ch3", rows_per_s=10)
        assert (settings.mode, settings.source_voltage_mv) == (None, None)
        assert (settings.config_path, settings.output_format, settings.channels,
                settings.rows_per_s) == ("/etc/adecwatts.toml", "rich", "m1.ch1,m2.ch3", 10)



class TestDriverConfigurationCapabilities:
    """ADR 0023: configuration and channel selection are independent opt-ins."""

    def test_the_existing_constructor_defaults_to_neither_option(self):
        capabilities = DriverCapabilities(100_000, ("ampere_meter",), None, False)
        assert (capabilities.config_file, capabilities.channel_selection) == (False, False)
        assert capabilities.samples_range is None

    def test_the_existing_fifth_positional_argument_remains_the_samples_range(self):
        capabilities = DriverCapabilities(100, (), None, False, (1, 100))
        assert capabilities.samples_range == (1, 100)
        assert capabilities.config_file is False
        assert capabilities.channel_selection is False

    @pytest.mark.parametrize(("config_file", "channel_selection"), [
        (False, False), (True, False), (False, True), (True, True),
    ])
    def test_each_flag_is_kept_independently(self, config_file, channel_selection):
        capabilities = DriverCapabilities(100, (), None, False, config_file=config_file,
                                          channel_selection=channel_selection)
        assert capabilities.config_file is config_file
        assert capabilities.channel_selection is channel_selection

    def test_the_real_ppk2_keeps_both_options_disabled(self):
        capabilities = importlib.import_module("drivers.ppk2_adapter").DRIVER.capabilities
        assert (capabilities.config_file, capabilities.channel_selection) == (False, False)

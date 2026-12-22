"""monitor.py with a records driver (ADR 0021, 3): a driver that timestamps and formats its own lines.

Hardware-free and independent of the drivers installed: the registry is a
fake (``registry.DRIVERS`` monkeypatched, read by the real ``load_driver`` and
``pipeline_of``) holding two samples drivers ("ppk2", "scope") and two records
drivers: "adecwatts", offering configuration and channels, and "rec",
any other records driver. Their adapters are fake modules in sys.modules.

A samples driver's ``detect()`` takes no argument and a records driver's
``detect(settings)`` one, so calling either the other way fails. The end to end
runs go through ``monitor.main`` in a child Python, so their workers are real
forked processes and a run that never ends cannot hang the suite.
"""

import dataclasses
import logging
import multiprocessing
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType

import pytest

import monitor
from data_collector.records import data_collector_records
from drivers import registry
from drivers.base import DeviceInfo, DeviceSettings, DriverCapabilities
from drivers.errors import DeviceInitError, DriverConfigurationError
from drivers.registry import DriverEntry
from limits import MODES, VOLTAGE_MAX_MV, VOLTAGE_MIN_MV

REPO = Path(monitor.__file__).parent

PPK2_LIKE = DriverCapabilities(sample_rate_hz=100_000, modes=MODES,
                               source_voltage_mv=(VOLTAGE_MIN_MV, VOLTAGE_MAX_MV),
                               dut_power_control=True)
MEASURE_ONLY = DriverCapabilities(sample_rate_hz=100_000, modes=("ampere_meter",),
                                  source_voltage_mv=None, dut_power_control=False)
# What the MV2 declares (ADR 0021, 2): 100 values per second, no mode, no
# source, no DUT power control, -s from 1 to 100.
MV2_LIKE = DriverCapabilities(sample_rate_hz=100, modes=(), source_voltage_mv=None,
                              dut_power_control=False, samples_range=(1, 100))

SAMPLES_DRIVERS = ["ppk2", "scope"]
RECORDS_DRIVERS = ["adecwatts", "rec"]


def unit(driver, serial, model):
    return DeviceInfo(driver=driver, model=model, serial=serial, location=f"/dev/{serial}")


class FakeDevice:
    """An open unit; records the parent's calls in its driver's log."""

    def __init__(self, info, calls):
        self.info = info
        self.calls = calls

    def _note(self, name):
        self.calls.append((name, self.info.serial))

    def power_on(self):
        self._note("power_on")

    def power_off(self):
        self._note("power_off")

    def start(self):
        self._note("start")

    def stop(self):
        self._note("stop")

    def close(self):
        self._note("close")


class SamplesDriver:
    """A samples driver: ``detect()`` takes no settings (ADR 0013)."""

    def __init__(self, name, units, capabilities=PPK2_LIKE):
        self.name = name
        self.units = list(units)
        self.capabilities = capabilities
        self.calls = []

    def detect(self):
        self.calls.append("detect")
        return list(self.units)

    def open(self, info, settings):
        self.calls.append(("open", info.serial, settings))
        return FakeDevice(info, self.calls)


class RecordsDriver(SamplesDriver):
    """A records driver: ``detect(settings)``, its units come from its configuration (ADR 0021, 2)."""

    def __init__(self, name, units, capabilities=MV2_LIKE):
        super().__init__(name, units, capabilities)

    def detect(self, settings):
        self.calls.append(("detect", settings))
        return list(self.units)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
    monkeypatch.setattr(monitor, "PID_FILE", str(tmp_path / "process.pid"))


@pytest.fixture
def drivers(monkeypatch):
    """Install the fake registry; return its drivers by name."""
    usable = {
        "ppk2": SamplesDriver("ppk2", [unit("ppk2", "P1", "PPK2")]),
        "scope": SamplesDriver("scope", [unit("scope", "S1", "FAKE-SCOPE")], MEASURE_ONLY),
        "adecwatts": RecordsDriver("adecwatts", [unit("adecwatts", "SN1", "MV2")],
                                   dataclasses.replace(MV2_LIKE, config_file=True,
                                                       channel_selection=True)),
        "rec": RecordsDriver("rec", [unit("rec", "R1", "REC-1")]),
    }
    entries = {}
    for name, driver in usable.items():
        adapter = ModuleType(f"a21_{name}_adapter")
        adapter.DRIVER = driver
        monkeypatch.setitem(sys.modules, adapter.__name__, adapter)
        entries[name] = DriverEntry(adapter=adapter.__name__, package=f"a21_{name}_pkg", extra=None,
                                    pipeline="records" if name in RECORDS_DRIVERS else "samples")
    monkeypatch.setattr(registry, "DRIVERS", entries)
    return usable


@pytest.fixture
def runs(monkeypatch):
    """Stand in for what main() runs once the unit is open; return what it was asked to run."""
    started = []
    monkeypatch.setattr(monitor, "run_acquisition",
                        lambda config, device: started.append(("run", device.info.serial)))
    monkeypatch.setattr(monitor, "hold_until_ended",
                        lambda config, device, serial: started.append(("hold", serial)))
    monkeypatch.setattr(monitor, "power_dut_until_stopped",
                        lambda device, driver: started.append(("power_only", device.info.serial)))
    return started


def named(option, message):
    """Whether ``message`` names ``option`` as a whole word (-s is not in --samples-x)."""
    return re.search(rf"(?<![\w-]){re.escape(option)}(?![\w-])", message) is not None


ERROR_LINE = re.compile(r"error\[(?P<code>[a-z_]+)\]: (?P<source>[^:]+): (?P<message>.+)")


def failed(argv, capsys):
    """Run main(argv), which must exit with status 1; return (code, source, message) of its error."""
    with pytest.raises(SystemExit) as exc:
        monitor.main(argv)
    assert exc.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    first, *rest = err.splitlines()
    match = ERROR_LINE.fullmatch(first)
    assert match is not None, err
    assert all(line.startswith("hint: ") for line in rest), err
    return match["code"], match["source"], match["message"]


class TestOptions:
    def test_omitted_they_are_none(self, drivers):
        config = monitor.process_arguments([])
        assert (config.output_format, config.driver_config, config.channels) == (
            None, None, None)

    @pytest.mark.parametrize("output_format", ["legacy", "rich"])
    def test_given_they_are_kept_as_given(self, drivers, output_format):
        config = monitor.process_arguments(
            ["--driver", "adecwatts", "--format", output_format,
             "--driver-config", "/etc/monitoring/adecwatts.toml",
             "--channels", "m1.ch1, m2.ch3"])
        assert (config.output_format, config.driver_config, config.channels) == (
            output_format, "/etc/monitoring/adecwatts.toml", "m1.ch1, m2.ch3")

    def test_another_format_is_a_usage_error(self, drivers, capsys):
        with pytest.raises(SystemExit) as exc:
            monitor.process_arguments(["--driver", "rec", "--format", "ndjson"])
        assert exc.value.code == 2
        assert "--format" in capsys.readouterr().err


class TestFileOption:
    """``--f`` stopped abbreviating ``--file``: it matches ``--format`` too (ADR 0021, 3)."""

    def test_f_is_ambiguous(self, drivers, runs, capsys, tmp_path):
        out = tmp_path / "out.csv"
        with pytest.raises(SystemExit) as exc:
            monitor.main(["--f", str(out), "-t", "1"])
        assert exc.value.code == 2
        assert "ambiguous option: --f" in capsys.readouterr().err
        assert runs == []
        assert all(driver.calls == [] for driver in drivers.values())
        assert not out.exists()

    @pytest.mark.parametrize("option", ["-f", "--file"])
    def test_f_and_file_still_name_the_output(self, drivers, option):
        assert monitor.process_arguments([option, "out.csv"]).file == "out.csv"
        assert monitor.process_arguments(["--driver", "rec", option, "out.csv"]).file == "out.csv"


class TestSamplesResolution:
    """-s omitted: DEFAULT_SAMPLES for a samples driver, None (every value) for a records one."""

    @pytest.mark.parametrize("for_hold", [False, True], ids=["command-line", "hold-run"])
    @pytest.mark.parametrize(("driver", "expected"), [
        ("ppk2", 100_000), ("scope", 100_000), ("nope", 100_000),
        ("adecwatts", None), ("rec", None),
    ])
    def test_omitted(self, drivers, driver, expected, for_hold):
        assert monitor.process_arguments(["--driver", driver], for_hold=for_hold).samples == expected

    def test_omitted_with_the_default_driver(self, drivers):
        assert monitor.process_arguments([]).samples == 100_000

    @pytest.mark.parametrize("for_hold", [False, True], ids=["command-line", "hold-run"])
    @pytest.mark.parametrize("driver", ["ppk2", "scope", "nope", "adecwatts", "rec"])
    @pytest.mark.parametrize("samples", [1, 100, 101, 100_000])
    def test_given_it_is_kept(self, drivers, driver, samples, for_hold):
        config = monitor.process_arguments(["--driver", driver, "-s", str(samples)], for_hold=for_hold)
        assert config.samples == samples

    @pytest.mark.parametrize("driver", ["ppk2", "scope", "nope", "adecwatts", "rec"])
    @pytest.mark.parametrize("samples", ["0", "100001", "-5"])
    def test_outside_1_to_100000_refused_before_any_driver_loads(self, drivers, runs, monkeypatch,
                                                                 driver, samples):
        loaded = []
        monkeypatch.setattr(registry, "load_driver", lambda name: loaded.append(name))
        with pytest.raises(SystemExit) as exc:
            monitor.main(["--driver", driver, "-s", samples, "--check"])
        assert exc.value.code == 1
        assert loaded == []
        with pytest.raises(SystemExit) as exc:
            monitor.process_arguments(["--driver", driver, "-s", samples], for_hold=True)
        assert exc.value.code == 1
        assert runs == []
        assert all(fake.calls == [] for fake in drivers.values())


class TestPpsPtp:
    """A records driver timestamps its own lines: no PPS/PTP, said at INFO, no warning (ADR 0021, 3)."""

    @pytest.mark.parametrize("for_hold", [False, True], ids=["command-line", "hold-run"])
    @pytest.mark.parametrize("available", [True, False], ids=["stack", "no-stack"])
    @pytest.mark.parametrize("flag", [[], ["--no-pps-ptp"], ["-npps"]], ids=["default", "long", "short"])
    @pytest.mark.parametrize("driver", RECORDS_DRIVERS)
    def test_never_for_a_records_driver(self, drivers, monkeypatch, caplog, driver, flag, available,
                                        for_hold):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", available)
        caplog.set_level(logging.INFO)
        config = monitor.process_arguments(["--driver", driver, *flag], for_hold=for_hold)
        assert config.ppsptp is False
        assert any(record.levelno == logging.INFO and "PPS/PTP does not apply" in record.getMessage()
                   for record in caplog.records), caplog.text
        assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []

    @pytest.mark.parametrize("driver", ["ppk2", "scope", "nope"])
    def test_a_samples_driver_uses_it_when_available(self, drivers, caplog, driver):
        caplog.set_level(logging.INFO)
        assert monitor.process_arguments(["--driver", driver]).ppsptp is True
        assert "PPS/PTP does not apply" not in caplog.text
        assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []

    @pytest.mark.parametrize("driver", ["ppk2", "scope", "nope"])
    def test_a_samples_driver_falls_back_with_the_warning(self, drivers, monkeypatch, caplog, driver):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", False)
        caplog.set_level(logging.INFO)
        assert monitor.process_arguments(["--driver", driver]).ppsptp is False
        warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "Forcing --no-pps-ptp" in warnings[0]
        assert "PPS/PTP does not apply" not in caplog.text

    @pytest.mark.parametrize("available", [True, False], ids=["stack", "no-stack"])
    @pytest.mark.parametrize("driver", ["ppk2", "scope", "nope"])
    def test_a_samples_driver_without_it_on_request(self, drivers, monkeypatch, caplog, driver,
                                                    available):
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", available)
        caplog.set_level(logging.INFO)
        assert monitor.process_arguments(["--driver", driver, "--no-pps-ptp"]).ppsptp is False
        assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []


# A refusal: the command line, the driver the error names, the options it must
# name, and those it must not (given or not, they are not the cause).
REFUSALS = [
    # --format rich: a samples driver writes legacy lines only.
    (["--driver", "ppk2", "--format", "rich"], "ppk2", ["--format"], []),
    (["--format", "rich"], "ppk2", ["--format"], []),
    (["--driver", "scope", "--format", "rich"], "scope", ["--format"], []),
    # Drivers with neither capability refuse the two options independently.
    (["--driver-config", "a.toml"], "ppk2", ["--driver-config"], ["--channels"]),
    (["--channels", "m1.ch1"], "ppk2", ["--channels"], ["--driver-config"]),
    (["--driver-config", "a.toml", "--channels", "m1.ch1"], "ppk2",
     ["--driver-config"], ["--channels"]),
    (["--driver", "scope", "--driver-config", "a.toml"], "scope", ["--driver-config"],
     ["--channels"]),
    (["--driver", "scope", "--driver-config", "a.toml", "--channels", "m1.ch1"], "scope",
     ["--driver-config"], ["--channels"]),
    (["--driver", "rec", "--driver-config", "a.toml"], "rec", ["--driver-config"],
     ["--channels"]),
    (["--driver", "rec", "--channels", "m1.ch1"], "rec", ["--channels"],
     ["--driver-config"]),
    (["--driver", "rec", "--driver-config", "a.toml", "--channels", "m1.ch1"], "rec",
     ["--driver-config"], ["--channels"]),
    # Given empty, they are still given.
    (["--channels", ""], "ppk2", ["--channels"], ["--driver-config"]),
    (["--driver", "rec", "--driver-config", ""], "rec", ["--driver-config"],
     ["--channels"]),
    # The adecwatts driver needs its configuration file.
    (["--driver", "adecwatts"], "adecwatts", ["--driver-config"], []),
    (["--driver", "adecwatts", "--channels", "m1.ch1"], "adecwatts", ["--driver-config"], []),
    (["--driver", "adecwatts", "--format", "rich", "-s", "10"], "adecwatts", ["--driver-config"], []),
    # -s within the records driver's own range.
    (["--driver", "adecwatts", "--driver-config", "a.toml", "-s", "101"], "adecwatts", ["-s"], []),
    (["--driver", "adecwatts", "--driver-config", "a.toml", "-s", "100000"], "adecwatts", ["-s"], []),
    (["--driver", "rec", "-s", "101"], "rec", ["-s"], []),
    (["--driver", "rec", "--format", "rich", "-s", "5000"], "rec", ["-s"], []),
    # The capability checks: no mode, no source, no DUT power control, not a PicoScope.
    (["--driver", "rec", "-m", "ampere_meter"], "rec", ["-m"], []),
    (["--driver", "rec", "-m", "source_meter"], "rec", ["-m"], []),
    (["--driver", "adecwatts", "--driver-config", "a.toml", "-m", "ampere_meter"], "adecwatts",
     ["-m"], []),
    (["--driver", "rec", "-v", "3300"], "rec", ["-v"], []),
    (["--driver", "adecwatts", "--driver-config", "a.toml", "-v", "5000"], "adecwatts", ["-v"], []),
    (["--driver", "rec", "--pico-range-mv", "1000"], "rec", ["--pico-range-mv"], []),
    (["--driver", "rec", "--pico-shunt-ohm", "1"], "rec", ["--pico-shunt-ohm"], []),
    (["--driver", "adecwatts", "--driver-config", "a.toml", "--pico-gain", "12"], "adecwatts",
     ["--pico-gain"], []),
]
# These two acquire nothing: no -t, no output.
NOT_ACQUIRING_REFUSALS = [
    (["--driver", "rec", "--power-only"], "rec", ["--power-only"], []),
    (["--driver", "rec", "--hold"], "rec", ["--hold"], []),
    (["--driver", "adecwatts", "--driver-config", "a.toml", "--hold"], "adecwatts", ["--hold"], []),
    (["--driver", "adecwatts", "--driver-config", "a.toml", "-P"], "adecwatts", ["--power-only"], []),
]
# The records options refused on the PPK2, which can power-only and hold: the
# checks are the same whatever the command line then runs.
SAMPLES_DRIVER_REFUSALS = [refusal for refusal in REFUSALS if refusal[1] == "ppk2"]


class TestRefusals:
    """Refused by device_settings, before detection, with invalid_configuration (ADR 0021, 3)."""

    @staticmethod
    def _check(argv, source, names, not_names, drivers, runs, capsys, tmp_path):
        code, error_source, message = failed(argv, capsys)
        assert (code, error_source) == ("invalid_configuration", source)
        for option in names:
            assert named(option, message), (option, message)
        for option in not_names:
            assert not named(option, message), (option, message)
        # Nothing touched: no detection, no unit opened, nothing run.
        assert all(driver.calls == [] for driver in drivers.values())
        assert runs == []
        assert not (tmp_path / "process.pid").exists()

    @pytest.mark.parametrize(("argv", "source", "names", "not_names"), REFUSALS)
    def test_an_acquisition(self, drivers, runs, capsys, tmp_path, argv, source, names, not_names):
        out = tmp_path / "out.txt"
        self._check([*argv, "-t", "1", "-f", str(out)], source, names, not_names, drivers, runs, capsys,
                    tmp_path)
        assert not out.exists()

    @pytest.mark.parametrize(("argv", "source", "names", "not_names"), REFUSALS)
    def test_a_check(self, drivers, runs, capsys, tmp_path, argv, source, names, not_names):
        self._check([*argv, "--check"], source, names, not_names, drivers, runs, capsys, tmp_path)

    @pytest.mark.parametrize(("argv", "source", "names", "not_names"), NOT_ACQUIRING_REFUSALS)
    def test_power_only_and_hold(self, drivers, runs, capsys, tmp_path, argv, source, names, not_names):
        self._check(argv, source, names, not_names, drivers, runs, capsys, tmp_path)

    @pytest.mark.parametrize("action", ["--power-only", "-P", "--hold"])
    @pytest.mark.parametrize(("argv", "source", "names", "not_names"), SAMPLES_DRIVER_REFUSALS)
    def test_the_records_options_with_power_only_or_hold(self, drivers, runs, capsys, tmp_path, action,
                                                         argv, source, names, not_names):
        # The PPK2 may power-only and hold: only the records option is wrong,
        # and it is refused before the DUT is powered or the hold starts.
        assert len(SAMPLES_DRIVER_REFUSALS) == 6
        self._check([*argv, action], source, names, not_names, drivers, runs, capsys, tmp_path)

    @pytest.mark.parametrize(("argv", "source", "names", "not_names"), REFUSALS + NOT_ACQUIRING_REFUSALS)
    def test_device_settings_raises_it(self, drivers, argv, source, names, not_names):
        config = monitor.process_arguments(argv)
        with pytest.raises(DriverConfigurationError) as caught:
            monitor.device_settings(config, drivers[config.driver])
        assert (caught.value.code, caught.value.driver) == ("invalid_configuration", source)
        for option in names:
            assert named(option, caught.value.message), (option, caught.value.message)
        for option in not_names:
            assert not named(option, caught.value.message), (option, caught.value.message)
        assert all(driver.calls == [] for driver in drivers.values())

    def test_a_samples_driver_declaring_100_per_second_is_still_refused(self, drivers, runs, capsys):
        drivers["scope"].capabilities = dataclasses.replace(MEASURE_ONLY, sample_rate_hz=100)
        code, source, message = failed(["--driver", "scope", "-t", "1"], capsys)
        assert (code, source, message) == (
            "invalid_configuration", "scope",
            "the driver delivers 100 samples per second; the collector needs 100000")
        assert drivers["scope"].calls == []
        assert runs == []


class TestAcceptedSettings:
    """What a records driver opens with; a samples driver's settings exactly as before."""

    @pytest.mark.parametrize(("argv", "expected"), [
        (["--driver", "adecwatts", "--driver-config", "/etc/a.toml"],
         DeviceSettings(output_format="legacy", config_path="/etc/a.toml")),
        (["--driver", "adecwatts", "--driver-config", "a.toml", "--format", "legacy"],
         DeviceSettings(output_format="legacy", config_path="a.toml")),
        (["--driver", "adecwatts", "--driver-config", "a.toml", "--format", "rich", "-s", "10",
          "--channels", "m1.ch1,m3.ch6"],
         DeviceSettings(output_format="rich", rows_per_s=10, config_path="a.toml",
                        channels="m1.ch1,m3.ch6")),
        (["--driver", "adecwatts", "--driver-config", "a.toml", "-s", "1"],
         DeviceSettings(output_format="legacy", rows_per_s=1, config_path="a.toml")),
        (["--driver", "adecwatts", "--driver-config", "a.toml", "-s", "100", "--no-pps-ptp"],
         DeviceSettings(output_format="legacy", rows_per_s=100, config_path="a.toml")),
        (["--driver", "rec"], DeviceSettings(output_format="legacy")),
        (["--driver", "rec", "--format", "rich", "-s", "50"],
         DeviceSettings(output_format="rich", rows_per_s=50)),
        (["--driver", "rec", "--format", "legacy", "-s", "100"],
         DeviceSettings(output_format="legacy", rows_per_s=100)),
        # Samples drivers: as before this change, --format legacy included.
        ([], DeviceSettings(mode="ampere_meter", source_voltage_mv=5000)),
        (["--format", "legacy"], DeviceSettings(mode="ampere_meter", source_voltage_mv=5000)),
        (["--format", "legacy", "-s", "1000", "-v", "3300", "-m", "source_meter"],
         DeviceSettings(mode="source_meter", source_voltage_mv=3300)),
        (["--driver", "scope", "--format", "legacy"],
         DeviceSettings(mode="ampere_meter", source_voltage_mv=None)),
        (["--driver", "scope", "-s", "100"], DeviceSettings(mode="ampere_meter", source_voltage_mv=None)),
    ])
    def test_device_settings(self, drivers, argv, expected):
        config = monitor.process_arguments(argv)
        assert monitor.device_settings(config, drivers[config.driver]) == expected
        assert all(driver.calls == [] for driver in drivers.values())

    @pytest.mark.parametrize("rate", [100, 1, 50_000, 100_000])
    def test_a_records_driver_may_declare_any_rate(self, drivers, rate):
        drivers["rec"].capabilities = dataclasses.replace(MV2_LIKE, sample_rate_hz=rate)
        config = monitor.process_arguments(["--driver", "rec"])
        assert monitor.device_settings(config, drivers["rec"]) == DeviceSettings(output_format="legacy")

    def test_a_records_driver_with_these_settings_runs(self, drivers, runs):
        monitor.main(["--driver", "adecwatts", "--driver-config", "a.toml", "--format", "rich",
                      "-s", "100", "-t", "1", "-f", "out.ndjson"])
        settings = DeviceSettings(output_format="rich", rows_per_s=100, config_path="a.toml")
        assert drivers["adecwatts"].calls == [("detect", settings), ("open", "SN1", settings),
                                              ("power_on", "SN1")]
        assert runs == [("run", "SN1")]

    def test_a_samples_driver_with_format_legacy_runs_as_before(self, drivers, runs):
        monitor.main(["--format", "legacy", "-t", "1", "-f", "out.csv"])
        assert drivers["ppk2"].calls == [
            "detect", ("open", "P1", DeviceSettings(mode="ampere_meter", source_voltage_mv=5000)),
            ("power_on", "P1")]
        assert runs == [("run", "P1")]


class TestSamplesRange:
    """-s within the records driver's own ``samples_range``, both ends included (ADR 0021, 2 and 3).

    The range here is neither the MV2's (1, 100) nor the command line's
    (1, 100000), so only the driver's declaration can give these answers.
    """

    RANGE = (10, 1000)

    @pytest.fixture
    def rec(self, drivers):
        drivers["rec"].capabilities = dataclasses.replace(MV2_LIKE, samples_range=self.RANGE)
        return drivers["rec"]

    @pytest.mark.parametrize("samples", [None, 10, 11, 999, 1000], ids=lambda s: f"s-{s}")
    def test_inside_it_accepted(self, drivers, rec, samples):
        argv = ["--driver", "rec"] + ([] if samples is None else ["-s", str(samples)])
        config = monitor.process_arguments(argv)
        assert monitor.device_settings(config, rec) == DeviceSettings(output_format="legacy",
                                                                      rows_per_s=samples)
        assert all(driver.calls == [] for driver in drivers.values())

    @pytest.mark.parametrize("samples", [1, 9, 1001, 100_000], ids=lambda s: f"s-{s}")
    def test_outside_it_refused_before_detection(self, drivers, rec, runs, capsys, tmp_path, samples):
        out = tmp_path / "out.txt"
        code, source, message = failed(["--driver", "rec", "-s", str(samples), "-t", "1", "-f", str(out)],
                                       capsys)
        assert (code, source) == ("invalid_configuration", "rec")
        assert named("-s", message), message
        assert all(driver.calls == [] for driver in drivers.values())
        assert runs == []
        assert not out.exists()
        assert not (tmp_path / "process.pid").exists()


def detect_taking_anything(monkeypatch, driver):
    """Let ``driver.detect`` accept any arguments, and record them: only the registry tells the calls apart."""
    def detect(*args):
        driver.calls.append(("detect", args))
        return list(driver.units)

    monkeypatch.setattr(driver, "detect", detect)


class TestTheRegistryDecidesThePipeline:
    """The registry entry alone says a driver's pipeline: no capability and no signature (ADR 0021, 1)."""

    def test_a_records_driver_without_samples_range(self, drivers):
        # Records by its entry: no rate refusal, the records settings, -s
        # omitted writing every value.
        drivers["rec"].capabilities = dataclasses.replace(MV2_LIKE, samples_range=None)
        config = monitor.process_arguments(["--driver", "rec", "--format", "rich"])
        assert (config.samples, config.ppsptp) == (None, False)
        assert monitor.device_settings(config, drivers["rec"]) == DeviceSettings(output_format="rich")

    def test_a_samples_driver_declaring_a_samples_range(self, drivers, runs, capsys):
        # Samples by its entry: its settings as before, --format rich refused.
        drivers["scope"].capabilities = dataclasses.replace(MEASURE_ONLY, samples_range=(1, 100_000))
        config = monitor.process_arguments(["--driver", "scope"])
        assert monitor.device_settings(config, drivers["scope"]) == DeviceSettings(
            mode="ampere_meter", source_voltage_mv=None)
        code, source, message = failed(["--driver", "scope", "--format", "rich", "--check"], capsys)
        assert (code, source) == ("invalid_configuration", "scope")
        assert named("--format", message), message

    def test_a_samples_driver_detects_with_no_argument(self, drivers, monkeypatch):
        detect_taking_anything(monkeypatch, drivers["ppk2"])
        monitor.open_device(monitor.process_arguments([]))
        assert drivers["ppk2"].calls[0] == ("detect", ())

    def test_a_records_driver_detects_with_its_settings(self, drivers, monkeypatch):
        detect_taking_anything(monkeypatch, drivers["rec"])
        monitor.open_device(monitor.process_arguments(["--driver", "rec", "-s", "5"]))
        assert drivers["rec"].calls[0] == ("detect", (DeviceSettings(output_format="legacy", rows_per_s=5),))


class TestOpenDevice:
    """detect(settings) for a records driver, detect() for a samples one; then the unit as before."""

    def test_a_records_driver_detects_with_its_settings(self, drivers):
        config = monitor.process_arguments(["--driver", "adecwatts", "--driver-config", "a.toml",
                                            "--channels", "m2.ch1", "-s", "20"])
        info, device = monitor.open_device(config)
        settings = DeviceSettings(output_format="legacy", rows_per_s=20, config_path="a.toml",
                                  channels="m2.ch1")
        assert drivers["adecwatts"].calls == [("detect", settings), ("open", "SN1", settings)]
        assert info == unit("adecwatts", "SN1", "MV2")
        assert device.info == info

    @pytest.mark.parametrize("driver", SAMPLES_DRIVERS)
    def test_a_samples_driver_detects_without_settings(self, drivers, driver):
        info, _ = monitor.open_device(monitor.process_arguments(["--driver", driver]))
        assert drivers[driver].calls[0] == "detect"
        assert drivers[driver].calls[1][:2] == ("open", info.serial)

    def test_device_chooses_among_the_units(self, drivers):
        drivers["rec"].units = [unit("rec", "R1", "REC-1"), unit("rec", "R2", "REC-1")]
        info, _ = monitor.open_device(monitor.process_arguments(["--driver", "rec", "--device", "R2"]))
        settings = DeviceSettings(output_format="legacy")
        assert info.serial == "R2"
        assert drivers["rec"].calls == [("detect", settings), ("open", "R2", settings)]

    @pytest.mark.parametrize(("units", "argv", "code"), [
        ([("R1", "REC-1"), ("R2", "REC-1")], [], "multiple_devices"),
        ([], [], "device_not_found"),
        ([("R1", "REC-1")], ["--device", "R9"], "device_not_found"),
    ], ids=["several", "none", "not-that-one"])
    def test_the_unit_errors(self, drivers, runs, capsys, units, argv, code):
        drivers["rec"].units = [unit("rec", serial, model) for serial, model in units]
        error_code, source, _ = failed(["--driver", "rec", *argv, "-t", "1", "-f", "out.txt"], capsys)
        assert (error_code, source) == (code, "rec")
        assert drivers["rec"].calls == [("detect", DeviceSettings(output_format="legacy"))]
        assert runs == []


class TestCheck:
    def test_opens_then_closes_the_unit_and_starts_nothing(self, drivers, runs, monkeypatch, capsys):
        class NoFork:
            def __getattr__(self, name):
                raise AssertionError(f"--check used MP_CONTEXT.{name}")

        monkeypatch.setattr(monitor, "MP_CONTEXT", NoFork())
        monitor.main(["--driver", "adecwatts", "--driver-config", "a.toml", "--check"])
        assert capsys.readouterr() == ("ok: adecwatts/MV2: serial SN1 at /dev/SN1\n", "")
        settings = DeviceSettings(output_format="legacy", config_path="a.toml")
        assert drivers["adecwatts"].calls == [("detect", settings), ("open", "SN1", settings),
                                              ("close", "SN1")]
        assert runs == []

    def test_a_unit_without_location(self, drivers, runs, capsys):
        drivers["rec"].units = [DeviceInfo(driver="rec", model="REC-1", serial="R1", location=None)]
        monitor.main(["--driver", "rec", "--check"])
        assert capsys.readouterr().out == "ok: rec/REC-1: serial R1\n"


class Worker:
    """A worker as the Process API shows it once started: no exit code until a SIGTERM ends it.

    It loses its first ``lost`` SIGTERMs, as one still being forked does (ADR
    0014 A4). One whose start failed was never started: terminating or joining
    it fails, as the Process API raises; so does a wait without a timeout on a
    worker that never exits, and a release that keeps signalling or waiting.
    """

    MAX_CALLS = 50

    def __init__(self, calls, target, args, lost=0, start_error=None):
        self.calls = calls
        self.target = target
        self.name = target.__name__
        self.args = args
        self.lost = lost
        self.start_error = start_error
        self.started = False
        self.exitcode = None
        self.pid = 4242
        self.terminates = 0
        self.waits = []

    def start(self):
        self.calls.append(("start", self.name))
        if self.start_error is not None:
            raise self.start_error
        self.started = True

    def terminate(self):
        self.calls.append(("terminate", self.name))
        assert self.started, f"{self.name} was never started"
        self.terminates += 1
        assert self.terminates <= self.MAX_CALLS, f"{self.name}: SIGTERM sent without end"
        if self.exitcode is None:
            if self.lost:
                self.lost -= 1
            else:
                self.exitcode = -signal.SIGTERM

    def join(self, timeout=None):
        self.calls.append(("join", self.name))
        assert self.started, f"{self.name} was never started"
        self.waits.append(timeout)
        assert len(self.waits) <= self.MAX_CALLS, f"{self.name}: waited on without end"
        assert timeout is not None or self.exitcode is not None, f"join() on {self.name} forever"

    def is_alive(self):
        return self.started and self.exitcode is None


class Measuring:
    """The parent's side of a device for start_workers: start() and stop(), recorded."""

    def __init__(self, calls, error=None):
        self.calls = calls
        self.error = error

    def start(self):
        self.calls.append("start")
        if self.error is not None:
            raise self.error

    def stop(self):
        self.calls.append("stop")


def fake_context(calls, workers, failing=None, error=None, lost=None):
    """An MP_CONTEXT whose processes are Workers, kept in ``workers`` by target name.

    The process of target ``failing`` fails to start with ``error``.
    """
    class Context:
        def Process(self, target, args=()):
            name = target.__name__
            workers[name] = Worker(calls, target, args, lost=(lost or {}).get(name, 0),
                                   start_error=error if name == failing else None)
            return workers[name]

        Pipe = staticmethod(multiprocessing.Pipe)

    return Context()


class TestStartWorkers:
    """A records run: the device, then its collector, then the reader; no timestamp sender.

    A records device starts before either worker forks, so both inherit what
    its start set up (ADR 0024 A2); samples drivers keep their order.
    """

    @pytest.fixture(autouse=True)
    def _unix_time(self, monkeypatch):
        # Absent where gpiozero is (this machine may lack it).
        def unix_time():
            pass

        monkeypatch.setattr(monitor, "unix_time", unix_time, raising=False)

    @pytest.mark.parametrize("ppsptp", [False, True], ids=["config-without", "config-with"])
    @pytest.mark.parametrize(("argv", "collector_args"), [
        (["--driver", "rec", "-s", "10", "-f", "x.txt"], ("x.txt", 10, None)),
        (["--driver", "adecwatts", "--output-addr", "127.0.0.1:9000", "-t", "5"],
         (None, None, ("127.0.0.1", 9000))),
        # Neither -f nor --output-addr: stdout; the device still starts first.
        (["--driver", "rec"], (None, None, None)),
    ], ids=["file", "socket", "stdout"])
    def test_its_workers(self, drivers, monkeypatch, argv, collector_args, ppsptp):
        # Even a Config that says PPS/PTP starts no timestamp sender.
        config = dataclasses.replace(monitor.process_arguments(argv), ppsptp=ppsptp)
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(calls, workers))
        device, q = Measuring(calls), object()
        started = monitor.start_workers(config, device, q)
        started.reader_failure.close()

        assert calls == ["start", ("start", "data_collector_records"), ("start", "read_until_stopped")]
        assert list(workers) == ["data_collector_records", "read_until_stopped"]
        assert workers["data_collector_records"].target is data_collector_records
        assert started.collector is workers["data_collector_records"]
        assert started.reader is workers["read_until_stopped"]
        assert started.unix_time is None
        file_value, samples, collector_device, collector_queue, output_addr = started.collector.args
        assert (file_value, samples, output_addr) == collector_args
        assert collector_device is device
        assert collector_queue is q
        assert started.reader.args[1] is device

    @pytest.mark.parametrize(("failing", "error"), [
        ("collector", OSError(11, "fork failed")),
        ("collector", KeyboardInterrupt()),
        ("device", OSError(5, "write failed")),
        ("device", KeyboardInterrupt()),
        ("reader", OSError(11, "fork failed")),
    ], ids=["collector", "collector-interrupt", "device", "device-interrupt", "reader"])
    @pytest.mark.parametrize("driver", RECORDS_DRIVERS)
    def test_a_failed_start_releases_what_it_started(self, drivers, monkeypatch, driver, failing,
                                                      error):
        # The device starts first: one whose start fails started nothing and
        # is not stopped. The collector loses its first three SIGTERMs: one
        # SIGTERM and one bounded wait per try until it ends. The device, once
        # started, is stopped once the collector has ended; a worker whose own
        # fork failed is never signalled; the step's own error is raised.
        config = dataclasses.replace(monitor.process_arguments(["--driver", driver, "-f", "x.txt"]),
                                     ppsptp=True)
        forking = {"collector": "data_collector_records", "reader": "read_until_stopped"}.get(failing)
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(
            calls, workers, failing=forking, error=error, lost={"data_collector_records": 3}))
        device = Measuring(calls, error if failing == "device" else None)
        with pytest.raises(BaseException) as caught:
            monitor.start_workers(config, device, q=None)

        assert caught.value is error
        collector = ("start", "data_collector_records")
        released = [("terminate", "data_collector_records"), ("join", "data_collector_records")] * 4
        if failing == "device":
            assert calls == ["start"]
            assert not any(worker.started for worker in workers.values())
            return
        if failing == "collector":
            assert calls == ["start", collector, "stop"]
            assert list(workers) == ["data_collector_records"]
            return
        assert calls == ["start", collector, ("start", "read_until_stopped"), *released, "stop"]
        ended = workers["data_collector_records"]
        assert (ended.exitcode, ended.terminates) == (-signal.SIGTERM, 4)
        assert ended.waits == [monitor.HOLD_POLL_S] * 4

    @pytest.mark.parametrize("driver", SAMPLES_DRIVERS)
    @pytest.mark.parametrize(("ppsptp", "expected"), [
        (True, [("start", "unix_time"), ("start", "data_collector"), "start",
                ("start", "read_until_stopped")]),
        (False, [("start", "data_collector_noptp"), "start", ("start", "read_until_stopped")]),
    ], ids=["pps-ptp", "no-pps-ptp"])
    def test_a_samples_run_is_dispatched_as_before(self, drivers, monkeypatch, driver, ppsptp,
                                                   expected):
        config = dataclasses.replace(monitor.process_arguments(["--driver", driver, "-f", "x.csv"]),
                                     ppsptp=ppsptp)
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(calls, workers))
        device, q = Measuring(calls), object()
        started = monitor.start_workers(config, device, q)
        started.reader_failure.close()
        assert calls == expected
        assert started.collector.args[:2] == ("x.csv", 100_000)
        assert started.collector.args[2] is device

    # The registry entry alone decides the order (ADR 0021, 1), whatever the
    # driver declares: capabilities contradicting the entry change nothing.

    @pytest.mark.parametrize("ppsptp", [False, True], ids=["config-without", "config-with"])
    def test_a_records_driver_declaring_no_samples_range_still_starts_first(
            self, drivers, monkeypatch, ppsptp):
        drivers["rec"].capabilities = dataclasses.replace(MV2_LIKE, samples_range=None)
        config = dataclasses.replace(monitor.process_arguments(["--driver", "rec", "-f", "x.txt"]),
                                     ppsptp=ppsptp)
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(calls, workers))
        started = monitor.start_workers(config, Measuring(calls), object())
        started.reader_failure.close()
        assert calls == ["start", ("start", "data_collector_records"), ("start", "read_until_stopped")]

    @pytest.mark.parametrize(("ppsptp", "expected"), [
        (True, [("start", "unix_time"), ("start", "data_collector"), "start",
                ("start", "read_until_stopped")]),
        (False, [("start", "data_collector_noptp"), "start", ("start", "read_until_stopped")]),
    ], ids=["pps-ptp", "no-pps-ptp"])
    def test_a_samples_driver_declaring_a_samples_range_still_starts_between_its_workers(
            self, drivers, monkeypatch, ppsptp, expected):
        drivers["scope"].capabilities = dataclasses.replace(MEASURE_ONLY, samples_range=(1, 100_000))
        config = dataclasses.replace(monitor.process_arguments(["--driver", "scope", "-f", "x.csv"]),
                                     ppsptp=ppsptp)
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(calls, workers))
        started = monitor.start_workers(config, Measuring(calls), object())
        started.reader_failure.close()
        assert calls == expected


# The registry's own drivers by name: the real DRIVERS, no fake registry.
REGISTERED_RECORDS = ["adecwatts", "mcp39f"]
REGISTERED_SAMPLES = ["ppk2", "picoscope"]


class TestRegisteredDriversStartOrder:
    """start_workers with the real registry: the driver's name alone picks the order.

    A records driver's device (``adecwatts``, ``mcp39f``) starts before either
    worker forks, then the collector, then the reader (ADR 0024 A2); a samples
    driver's (``ppk2``, ``picoscope``) between its collector and its reader,
    as before. The stand-in device is the same for every name. A failed step
    releases what had started: the device is stopped only if its start
    returned, and the step's own error propagates.
    """

    COLLECTOR = "data_collector_records"
    READER = "read_until_stopped"

    @pytest.fixture(autouse=True)
    def _unix_time(self, monkeypatch):
        # Absent where gpiozero is (this machine may lack it).
        def unix_time():
            pass

        monkeypatch.setattr(monitor, "unix_time", unix_time, raising=False)

    @staticmethod
    def _config(driver, ppsptp=True):
        # Even a Config that says PPS/PTP starts no timestamp sender for a
        # records driver.
        return dataclasses.replace(monitor.process_arguments(["--driver", driver, "-f", "x.txt"]),
                                   ppsptp=ppsptp)

    @pytest.mark.parametrize("ppsptp", [False, True], ids=["config-without", "config-with"])
    @pytest.mark.parametrize("driver", REGISTERED_RECORDS)
    def test_a_records_device_starts_before_either_worker(self, monkeypatch, driver, ppsptp):
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(calls, workers))
        device, q = Measuring(calls), object()
        started = monitor.start_workers(self._config(driver, ppsptp), device, q)
        started.reader_failure.close()

        assert calls == ["start", ("start", self.COLLECTOR), ("start", self.READER)]
        assert list(workers) == [self.COLLECTOR, self.READER]
        assert started.collector.target is data_collector_records
        assert started.unix_time is None
        file_value, samples, collector_device, collector_queue, output_addr = started.collector.args
        assert (file_value, samples, output_addr) == ("x.txt", None, None)
        assert collector_device is device
        assert collector_queue is q
        assert started.reader.args[1] is device

    @pytest.mark.parametrize(("ppsptp", "expected"), [
        (True, [("start", "unix_time"), ("start", "data_collector"), "start",
                ("start", "read_until_stopped")]),
        (False, [("start", "data_collector_noptp"), "start", ("start", "read_until_stopped")]),
    ], ids=["pps-ptp", "no-pps-ptp"])
    @pytest.mark.parametrize("driver", REGISTERED_SAMPLES)
    def test_a_samples_device_still_starts_between_its_workers(self, monkeypatch, driver, ppsptp,
                                                               expected):
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(calls, workers))
        device = Measuring(calls)
        started = monitor.start_workers(self._config(driver, ppsptp), device, object())
        started.reader_failure.close()
        assert calls == expected
        assert started.collector.args[2] is device
        assert started.reader.args[1] is device

    @pytest.mark.parametrize("error", [
        lambda: OSError(5, "write failed"),
        lambda: DeviceInitError("the write of N got no answer", driver="mcp39f",
                                model="MCP39F511N"),
        KeyboardInterrupt,
    ], ids=["oserror", "driver-error", "interrupt"])
    @pytest.mark.parametrize("driver", REGISTERED_RECORDS)
    def test_a_device_that_fails_to_start_forks_nothing(self, monkeypatch, driver, error):
        # It never started: no worker, no stop(), its own error.
        error = error()
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(calls, workers))
        with pytest.raises(BaseException) as caught:
            monitor.start_workers(self._config(driver), Measuring(calls, error), q=None)

        assert caught.value is error
        assert calls == ["start"]
        assert not any(worker.started for worker in workers.values())

    @pytest.mark.parametrize("error", [lambda: OSError(11, "fork failed"), KeyboardInterrupt],
                             ids=["oserror", "interrupt"])
    @pytest.mark.parametrize("driver", REGISTERED_RECORDS)
    def test_a_failed_collector_fork_stops_the_started_device(self, monkeypatch, driver, error):
        # The collector whose fork failed is never signalled; the reader is
        # never forked; the device, started, is stopped once.
        error = error()
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(
            calls, workers, failing=self.COLLECTOR, error=error))
        with pytest.raises(BaseException) as caught:
            monitor.start_workers(self._config(driver), Measuring(calls), q=None)

        assert caught.value is error
        assert calls == ["start", ("start", self.COLLECTOR), "stop"]

    @pytest.mark.parametrize("error", [lambda: OSError(11, "fork failed"), KeyboardInterrupt],
                             ids=["oserror", "interrupt"])
    @pytest.mark.parametrize("driver", REGISTERED_RECORDS)
    def test_a_failed_reader_fork_ends_the_collector_then_stops_the_device(self, monkeypatch,
                                                                         driver, error):
        # The collector loses its first SIGTERM: two tries, each a SIGTERM and
        # a bounded wait; then the device is stopped once.
        error = error()
        calls, workers = [], {}
        monkeypatch.setattr(monitor, "MP_CONTEXT", fake_context(
            calls, workers, failing=self.READER, error=error, lost={self.COLLECTOR: 1}))
        with pytest.raises(BaseException) as caught:
            monitor.start_workers(self._config(driver), Measuring(calls), q=None)

        assert caught.value is error
        released = [("terminate", self.COLLECTOR), ("join", self.COLLECTOR)] * 2
        assert calls == ["start", ("start", self.COLLECTOR), ("start", self.READER), *released,
                         "stop"]
        ended = workers[self.COLLECTOR]
        assert (ended.exitcode, ended.terminates) == (-signal.SIGTERM, 2)
        assert ended.waits == [monitor.HOLD_POLL_S] * 2


# A standalone run of a fake records driver "rec" through monitor.main, in a
# child Python: argv is CALLS, the repository, MODE, "plain" or "legacy", then
# main's own. Each call the parent makes on the unit is a line in CALLS. The
# reader reads a chunk every 20 ms, numbered from 1, and creates READING at
# the third (the chunk is still queued after it); lines() turns chunk n
# into one line, and final_lines() returns two. MODE "read-fails": the fourth
# read raises DeviceInitError, as a port lost mid-run does; "lines-fail":
# lines() raises for the third chunk. PPS/PTP is available: a records run must
# still start no timestamp sender, which would create UNIX_TIME_RAN.
RECORDS_RUN = '''\
import os, sys, time
from contextlib import contextmanager
from types import ModuleType
sys.path.insert(0, sys.argv[2])
import monitor
from drivers import registry
from drivers.base import DeviceInfo, DriverCapabilities
from drivers.errors import DeviceInitError
from drivers.registry import DriverEntry

CALLS, MODE, PLAIN = sys.argv[1], sys.argv[3], sys.argv[4] == "plain"
UNIX_TIME_RAN = os.path.join(os.path.dirname(CALLS), "unix_time_ran")
READING = os.path.join(os.path.dirname(CALLS), "reading")


def note(call):
    with open(CALLS, "a") as f:
        f.write(call + "\\n")


class Device:
    plain_lines = PLAIN

    def __init__(self):
        self.reads = 0

    def power_on(self):
        note("power_on")

    def power_off(self):
        note("power_off")

    def start(self):
        note("start")

    def stop(self):
        note("stop")

    def close(self):
        note("close")

    @contextmanager
    def reader_session(self):
        yield

    def read(self):
        self.reads += 1
        if MODE == "read-fails" and self.reads == 4:
            raise DeviceInitError("the port is gone", driver="rec", model="REC-1")
        if self.reads == 3:
            open(READING, "w").close()
        time.sleep(0.02)
        return self.reads

    def lines(self, chunk):
        if MODE == "lines-fail" and chunk == 3:
            raise RuntimeError("a chunk the device cannot format")
        return [f"{chunk}.000000 ; {chunk}.5"]

    def final_lines(self):
        return ["final one", "final two"]


class Driver:
    name = "rec"
    capabilities = DriverCapabilities(sample_rate_hz=100, modes=(), source_voltage_mv=None,
                                      dut_power_control=False, samples_range=(1, 100))

    def detect(self, settings):
        note("detect")
        return [DeviceInfo(driver="rec", model="REC-1", serial="R1", location="/dev/ttyUSB9")]

    def open(self, info, settings):
        note("open")
        return Device()


adapter = ModuleType("a21_rec_adapter")
adapter.DRIVER = Driver()
sys.modules[adapter.__name__] = adapter
registry.DRIVERS = {**registry.DRIVERS, "rec": DriverEntry(
    adapter=adapter.__name__, package="a21_rec_pkg", extra=None, pipeline="records")}
monitor.UNIX_TIME_AVAILABLE = True
monitor.unix_time = lambda: open(UNIX_TIME_RAN, "w").close()
monitor.main(sys.argv[5:])
'''

FINAL = ["final one", "final two"]
# The parent's calls on the unit in a run, as for any driver.
RUN_CALLS = ["detect", "open", "power_on", "start", "power_off", "stop"]


def chunk_line(n):
    return f"{n}.000000 ; {n}.5"


def bodies(content, terminator):
    """The lines of ``content``, each of which must end with ``terminator``."""
    parts = content.split(terminator)
    assert parts[-1] == "", f"the output does not end with {terminator!r}: {content[-80:]!r}"
    return parts[:-1]


def assert_run_output(content, terminator, chunks=None):
    """Every chunk's line from 1, in order (``chunks`` of them, or at least 2), then FINAL."""
    lines = bodies(content, terminator)
    assert lines[-2:] == FINAL
    produced = lines[:-2]
    if chunks is None:
        assert len(produced) >= 2, produced
    else:
        assert len(produced) == chunks, produced
    assert produced == [chunk_line(n) for n in range(1, len(produced) + 1)]
    if terminator == "\n":
        assert " \n" not in content and "\r" not in content


def _closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def records_run(tmp_path):
    """Start a standalone records run in a child Python; kill what it leaves behind."""
    procs = []

    def start(mode, plain, *argv, source=RECORDS_RUN):
        script = tmp_path / "run.py"
        script.write_text(source)
        with open(tmp_path / "stdout.txt", "wb") as stdout, open(tmp_path / "stderr.txt", "wb") as stderr:
            procs.append(subprocess.Popen(
                [sys.executable, str(script), str(tmp_path / "calls.txt"), str(REPO), mode,
                 "plain" if plain else "legacy", *argv],
                cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                start_new_session=True))
        return procs[-1]

    yield start
    for proc in procs:
        if proc.returncode is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def running(tmp_path):
    """The live processes running this test's script: the run and its workers."""
    script = str(tmp_path / "run.py").encode()
    pids = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                argv = (entry / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue  # ended meanwhile
            if script in argv:
                pids.append(int(entry.name))
    return pids


def calls(tmp_path):
    return (tmp_path / "calls.txt").read_text().split()


class Listener:
    """A TCP peer for --output-addr that reads until the run closes its connection."""

    def __init__(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.received = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    @property
    def address(self):
        host, port = self.server.getsockname()
        return f"{host}:{port}"

    def _serve(self):
        conn, _ = self.server.accept()
        with conn:
            while chunk := conn.recv(65536):
                self.received.append(chunk)

    def text(self):
        self.thread.join(timeout=10)
        self.server.close()
        assert not self.thread.is_alive(), "the run never closed its connection"
        return b"".join(self.received).decode()


class TestEndToEnd:
    """A records run through main(): real workers, the device's lines written as they come."""

    @pytest.mark.parametrize(("output", "plain", "terminator"), [
        ("file", False, " \n"), ("file", True, "\n"),
        ("stdout", False, "\r\n"), ("stdout", True, "\n"),
        ("socket", False, "\n"), ("socket", True, "\n"),
    ], ids=["file-legacy", "file-plain", "stdout-legacy", "stdout-plain", "socket-legacy",
            "socket-plain"])
    def test_a_timed_run(self, records_run, tmp_path, output, plain, terminator):
        listener = Listener() if output == "socket" else None
        target = {"file": ["-f", str(tmp_path / "out.txt")], "stdout": [],
                  "socket": ["--output-addr", listener.address if listener else ""]}[output]
        proc = records_run("normal", plain, "--driver", "rec", "-t", "1", *target)

        assert proc.wait(timeout=20) == 0, (tmp_path / "stderr.txt").read_text()
        content = {"file": lambda: (tmp_path / "out.txt").read_bytes().decode(),
                   "stdout": lambda: (tmp_path / "stdout.txt").read_bytes().decode(),
                   "socket": lambda: listener.text()}[output]()
        assert_run_output(content, terminator)
        assert not (tmp_path / "process.pid").exists()
        assert not (tmp_path / "unix_time_ran").exists()
        assert calls(tmp_path) == RUN_CALLS
        assert running(tmp_path) == []

    @pytest.mark.parametrize(("plain", "terminator"), [(False, " \n"), (True, "\n")],
                             ids=["legacy", "plain"])
    def test_a_run_until_stopped_from_another_shell(self, records_run, tmp_path, plain, terminator):
        out = tmp_path / "out.txt"
        proc = records_run("normal", plain, "--driver", "rec", "-f", str(out))
        pid_file = tmp_path / "process.pid"
        deadline = time.monotonic() + 10
        # The run's process.pid written, and three chunks read.
        while not (pid_file.exists() and pid_file.read_text().endswith("acquisition\n")
                   and (tmp_path / "reading").exists()):
            assert proc.poll() is None, (tmp_path / "stderr.txt").read_text()
            assert time.monotonic() < deadline, "the run never wrote process.pid or read 3 chunks"
            time.sleep(0.02)
        # The control of running(): mid-run it sees the run, its collector and
        # its reader, and no timestamp sender.
        live = running(tmp_path)
        assert proc.pid in live and len(live) == 3, live

        stopped = subprocess.run([sys.executable, str(REPO / "monitor.py"), "--stop"], cwd=tmp_path,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        assert stopped.returncode == 0, stopped.stderr
        assert proc.wait(timeout=20) == 0, (tmp_path / "stderr.txt").read_text()
        assert_run_output(out.read_text(), terminator)
        assert len(bodies(out.read_text(), terminator)) >= 3 + len(FINAL)
        assert not pid_file.exists()
        assert not (tmp_path / "unix_time_ran").exists()
        assert calls(tmp_path) == RUN_CALLS
        assert running(tmp_path) == []

    @pytest.mark.parametrize("duration", [["-t", "30"], []], ids=["timed", "until-stopped"])
    def test_a_device_that_fails_mid_run(self, records_run, tmp_path, duration):
        # The reader's DeviceInitError ends the run; the collector, released
        # with the sentinel, still writes what was read, then the final lines.
        out = tmp_path / "out.txt"
        proc = records_run("read-fails", True, "--driver", "rec", "-f", str(out), *duration)

        assert proc.wait(timeout=20) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert "error[device_init_failed]: rec/REC-1: the port is gone" in stderr.splitlines()
        assert_run_output(out.read_text(), "\n", chunks=3)
        assert not (tmp_path / "process.pid").exists()
        assert calls(tmp_path) == RUN_CALLS
        assert running(tmp_path) == []

    @pytest.mark.parametrize("duration", [["-t", "30"], []], ids=["timed", "until-stopped"])
    def test_a_device_whose_lines_fail(self, records_run, tmp_path, duration):
        # An exception in the device's code ends the collector with status 1:
        # an output end, as any other (ADR 0021, 4).
        proc = records_run("lines-fail", False, "--driver", "rec", "-f", str(tmp_path / "out.txt"),
                           *duration)

        assert proc.wait(timeout=20) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert "the acquisition's output ended (collector exit code 1)" in stderr
        assert not (tmp_path / "process.pid").exists()
        assert not (tmp_path / "unix_time_ran").exists()
        assert calls(tmp_path) == RUN_CALLS
        assert running(tmp_path) == []

    @pytest.mark.parametrize("output", ["file", "socket"])
    def test_an_output_that_cannot_open(self, records_run, tmp_path, output):
        # Status 1 and the output's end, never the "no PPS edge" of ADR 0017.
        if output == "file":
            target = ["-f", str(tmp_path / "missing" / "out.txt")]
        else:
            target = ["--output-addr", f"127.0.0.1:{_closed_port()}"]
        proc = records_run("normal", False, "--driver", "rec", "-t", "30", *target)

        assert proc.wait(timeout=20) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert "the acquisition's output ended (collector exit code 1)" in stderr
        assert "no PPS edge" not in stderr
        assert not (tmp_path / "process.pid").exists()
        assert running(tmp_path) == []


# A standalone run through monitor.main in a child Python, its unit a
# stand-in registered under a real records driver's name: only the entry's
# adapter is swapped, so the registry's own pipeline for that name decides the
# path. argv as RECORDS_RUN's, MODE being the driver's name. The unit's
# start() sets it up for the run, as the MCP39F's writes its accumulation
# interval (ADR 0024 A2): N goes from the 4 it held before to 1, and its starts
# are counted. Each chunk carries what read() saw in the reader (its number,
# N, the starts, the reader's PID); lines() adds what it sees in the
# collector, and final_lines() the same. PPS/PTP is available, as for
# RECORDS_RUN. Each os.fork() the run's process makes (multiprocessing's
# workers) adds a line to FORKS, written by the parent as fork() returns: a
# child terminated before it runs any code still counts. With START_FAILS
# present, start() raises DeviceInitError, as a write of N that gets no
# answer does, and sets nothing up.
INHERITING_RUN = '''\
import dataclasses, os, sys, time
from contextlib import contextmanager
from types import ModuleType
sys.path.insert(0, sys.argv[2])
import monitor
from drivers import registry
from drivers.base import DeviceInfo, DriverCapabilities
from drivers.errors import DeviceInitError

CALLS, NAME = sys.argv[1], sys.argv[3]
UNIX_TIME_RAN = os.path.join(os.path.dirname(CALLS), "unix_time_ran")
FORKS = os.path.join(os.path.dirname(CALLS), "forks")
START_FAILS = os.path.join(os.path.dirname(CALLS), "start_fails")


def note(call):
    with open(CALLS, "a") as f:
        f.write(call + "\\n")


def forked():
    with open(FORKS, "a") as f:
        f.write("fork\\n")


os.register_at_fork(after_in_parent=forked)


def seen(device):
    return f"N={device.accumulation_n} starts={device.starts} pid={os.getpid()}"


class Device:
    plain_lines = True

    def __init__(self):
        self.accumulation_n = 4
        self.starts = 0
        self.reads = 0

    def power_on(self):
        note("power_on")

    def power_off(self):
        note("power_off")

    def start(self):
        note("start")
        if os.path.exists(START_FAILS):
            raise DeviceInitError("the write of N got no answer", driver=NAME, model="STAND-IN")
        self.starts += 1
        self.accumulation_n = 1

    def stop(self):
        note("stop")

    def close(self):
        note("close")

    @contextmanager
    def reader_session(self):
        yield

    def read(self):
        self.reads += 1
        time.sleep(0.02)
        return f"{self.reads} reader {seen(self)}"

    def lines(self, chunk):
        return [f"{chunk} ; collector {seen(self)}"]

    def final_lines(self):
        return [f"final ; collector {seen(self)}"]


class Driver:
    name = NAME
    capabilities = DriverCapabilities(sample_rate_hz=100, modes=(), source_voltage_mv=None,
                                      dut_power_control=False, samples_range=(1, 100))

    def detect(self, settings):
        note("detect")
        return [DeviceInfo(driver=NAME, model="STAND-IN", serial="U1", location="/dev/ttyUSB9")]

    def open(self, info, settings):
        note("open")
        return Device()


adapter = ModuleType("c1_records_adapter")
adapter.DRIVER = Driver()
sys.modules[adapter.__name__] = adapter
registry.DRIVERS = {**registry.DRIVERS,
                    NAME: dataclasses.replace(registry.DRIVERS[NAME], adapter=adapter.__name__)}
monitor.UNIX_TIME_AVAILABLE = True
monitor.unix_time = lambda: open(UNIX_TIME_RAN, "w").close()
monitor.main(sys.argv[5:])
'''

PID = re.compile(r"pid=(\d+)")


class TestTheWorkersInheritTheStart:
    """Real forked workers both see the unit as its start set it up (ADR 0024 A2)."""

    # With -s too: the MCP39F's -s picks the N its start writes (ADR 0024 A1).
    @pytest.mark.parametrize("samples", [[], ["-s", "25"]], ids=["every-value", "s-25"])
    @pytest.mark.parametrize("driver", REGISTERED_RECORDS)
    def test_the_collector_and_the_reader_see_the_started_unit(self, records_run, tmp_path,
                                                               driver, samples):
        out = tmp_path / "out.txt"
        proc = records_run(driver, True, "--driver", driver, "-t", "1", "-f", str(out), *samples,
                           source=INHERITING_RUN)

        assert proc.wait(timeout=20) == 0, (tmp_path / "stderr.txt").read_text()
        *produced, final = bodies(out.read_text(), "\n")
        assert len(produced) >= 2, produced
        reader_pid, collector_pid = PID.findall(produced[0])
        # Each from its own forked worker, neither the run's process.
        assert len({proc.pid, int(reader_pid), int(collector_pid)}) == 3
        # Started once, before either fork: N=1 in both, every line.
        assert produced == [
            f"{n} reader N=1 starts=1 pid={reader_pid} ; collector N=1 starts=1 pid={collector_pid}"
            for n in range(1, len(produced) + 1)]
        assert final == f"final ; collector N=1 starts=1 pid={collector_pid}"
        # The control of FORKS: the run forked its two workers, nothing else.
        assert (tmp_path / "forks").read_text() == "fork\n" * 2
        assert calls(tmp_path) == RUN_CALLS
        assert not (tmp_path / "process.pid").exists()
        assert not (tmp_path / "unix_time_ran").exists()
        assert running(tmp_path) == []

    @pytest.mark.parametrize("driver", REGISTERED_RECORDS)
    def test_a_unit_whose_start_fails_forks_nothing(self, records_run, tmp_path, driver):
        # ADR 0024 A2: a failed start stops the run before any worker starts,
        # device_init_failed and no output line; the unit, never started, is
        # never stopped.
        (tmp_path / "start_fails").touch()
        out = tmp_path / "out.txt"
        proc = records_run(driver, True, "--driver", driver, "-t", "1", "-f", str(out),
                           source=INHERITING_RUN)

        assert proc.wait(timeout=20) == 1
        stderr = (tmp_path / "stderr.txt").read_text()
        assert (f"error[device_init_failed]: {driver}/STAND-IN: the write of N got no answer"
                in stderr.splitlines()), stderr
        recorded = calls(tmp_path)
        assert recorded[:4] == ["detect", "open", "power_on", "start"]
        assert [call for call in recorded if call in ("start", "stop")] == ["start"]
        assert not (tmp_path / "forks").exists()
        assert not out.exists() or out.read_bytes() == b""
        assert not (tmp_path / "process.pid").exists()
        assert not (tmp_path / "unix_time_ran").exists()
        assert running(tmp_path) == []


class TestDriverNeutralOptions:
    """ADR 0023: metadata grants each option, including a misleading driver name."""

    @pytest.mark.parametrize("driver", ["rec", "adecwatts"])
    @pytest.mark.parametrize(("config_file", "channel_selection"), [
        (False, False), (True, False), (False, True), (True, True),
    ])
    def test_capabilities_alone_decide_the_accepted_settings(self, drivers, driver, config_file,
                                                            channel_selection):
        drivers[driver].capabilities = dataclasses.replace(
            MV2_LIKE, config_file=config_file, channel_selection=channel_selection)
        argv = ["--driver", driver, "--format", "rich", "-s", "7"]
        if config_file:
            argv += ["--driver-config", "/srv/node one/meter.toml"]
        if channel_selection:
            argv += ["--channels", "m0.ch1,m2.ch3"]
        config = monitor.process_arguments(argv)
        assert monitor.device_settings(config, drivers[driver]) == DeviceSettings(
            output_format="rich", rows_per_s=7,
            config_path="/srv/node one/meter.toml" if config_file else None,
            channels="m0.ch1,m2.ch3" if channel_selection else None)
        assert drivers[driver].calls == []

    def test_a_samples_driver_takes_the_options_its_flags_grant(self, drivers):
        drivers["scope"].capabilities = dataclasses.replace(
            MEASURE_ONLY, config_file=True, channel_selection=True)
        config = monitor.process_arguments([
            "--driver", "scope", "--driver-config", "/srv/one.toml", "--channels", "A"])
        assert monitor.device_settings(config, drivers["scope"]) == DeviceSettings(
            mode="ampere_meter", config_path="/srv/one.toml", channels="A")

    def test_a_configured_driver_with_another_name_opens_with_its_settings(self, drivers):
        drivers["rec"].capabilities = dataclasses.replace(
            MV2_LIKE, config_file=True, channel_selection=True)
        config = monitor.process_arguments([
            "--driver", "rec", "--driver-config", "/srv/other node/config.toml",
            "--channels", "m0.ch1,m2.ch3", "--format", "rich", "-s", "7"])
        info, device = monitor.open_device(config)
        expected = DeviceSettings(output_format="rich", rows_per_s=7,
                                  config_path="/srv/other node/config.toml",
                                  channels="m0.ch1,m2.ch3")
        assert info == unit("rec", "R1", "REC-1")
        assert device.info == info
        assert drivers["rec"].calls == [("detect", expected), ("open", "R1", expected)]

    @pytest.mark.parametrize("driver", ["rec", "adecwatts"])
    @pytest.mark.parametrize(("option", "value", "other"), [
        ("--driver-config", "x.toml", "--channels"),
        ("--driver-config", "", "--channels"),
        ("--channels", "m0.ch1", "--driver-config"),
        ("--channels", "", "--driver-config"),
    ])
    def test_an_option_without_its_flag_is_refused_alone(self, drivers, runs, capsys, driver,
                                                        option, value, other):
        # Keep the other capability enabled to catch using one flag for both.
        channel_selection = option == "--driver-config"
        config_file = option == "--channels"
        drivers[driver].capabilities = dataclasses.replace(
            MV2_LIKE, config_file=config_file, channel_selection=channel_selection)
        argv = ["--driver", driver, option, value, "--check"]
        if config_file:
            argv += ["--driver-config", "required.toml"]
        code, source, message = failed(argv, capsys)
        assert (code, source) == ("invalid_configuration", driver)
        assert named(option, message)
        assert not named(other, message)
        assert all(item.calls == [] for item in drivers.values())
        assert runs == []

    @pytest.mark.parametrize("value", [None, ""])
    @pytest.mark.parametrize("channel_selection", [False, True])
    def test_configuration_capability_requires_a_nonempty_path(self, drivers, runs, capsys, value,
                                                              channel_selection):
        drivers["rec"].capabilities = dataclasses.replace(
            MV2_LIKE, config_file=True, channel_selection=channel_selection)
        argv = ["--driver", "rec", "--check"]
        if value is not None:
            argv += ["--driver-config", value]
        code, source, message = failed(argv, capsys)
        assert (code, source) == ("invalid_configuration", "rec")
        assert message == "--driver-config is required with --driver rec"
        assert named("--driver-config", message)
        assert not named("--channels", message)
        assert drivers["rec"].calls == []
        assert runs == []

    @pytest.mark.parametrize("option", ["--adecwatts-config", "--adecwatts-channels"])
    def test_the_old_names_are_not_aliases(self, drivers, runs, capsys, tmp_path, option):
        output = tmp_path / "must-not-exist"
        with pytest.raises(SystemExit) as exc:
            monitor.main([option, "value", "-t", "1", "-f", str(output)])
        assert exc.value.code == 2
        assert f"unrecognized arguments: {option} value" in capsys.readouterr().err
        assert all(item.calls == [] for item in drivers.values())
        assert runs == []
        assert not output.exists()

    @pytest.mark.parametrize("option", ["--dr", "--dri", "--driv", "--drive", "--c", "--ch"])
    def test_the_new_abbreviations_are_ambiguous_before_hardware(self, drivers, runs, capsys,
                                                               tmp_path, option):
        output = tmp_path / "must-not-exist"
        with pytest.raises(SystemExit) as exc:
            monitor.main([option, "value", "-t", "1", "-f", str(output)])
        assert exc.value.code == 2
        assert f"ambiguous option: {option}" in capsys.readouterr().err
        assert all(item.calls == [] for item in drivers.values())
        assert runs == []
        assert not output.exists()

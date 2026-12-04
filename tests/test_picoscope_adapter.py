"""The PicoScope adapter: discovery through the helper (S9), acquisition (S12).

The helper process is a fake that starts nothing: each driver function the
adapter hands it returns, or raises, what the test sets. picosdk is hidden from
this process, so the adapter loading the SDK in the parent, rather than in the
helper or the reader, fails the test. The reader's side (``reader_session()``,
``read()``) runs here against the driver's fake SDK, as the reader process loads
the real one; the collector's side (``decode()``) needs numpy. The driver's own
suite covers the SDK calls behind each function; test_picoscope_pipeline.py
drives a whole synthetic acquisition.
"""

import importlib.abc
import pickle
import sys
from array import array

import pytest

import monitor
from drivers import registry, spawn_helper
from drivers.base import DeviceInfo, DeviceSettings
from drivers.errors import DeviceInitError, DriverConfigurationError, UnsupportedModelError
from picoscope_mso import PicoStatusError, Samples, UnitIdentity, device, models, sdk
from picoscope_mso import UnsupportedModelError as UnsupportedVariantError
from picoscope_mso.tests.fake_picosdk import CH_A, FakePicoSDK, FakeUnit, Poll

SERIAL = "13033/0024"
OTHER_SERIAL = "JO123/0042"
MODEL = "PicoScope 2206B MSO"
# The nominal sensor: a 0.025 ohm shunt and a gain of 12 (ADR 0013, question A).
SETTINGS = DeviceSettings(mode="ampere_meter", range_mv=1000, shunt_ohm=0.025, gain=12.0)
# What the transfer function needs on the command line.
TRANSFER = ["--pico-shunt-ohm", "0.025", "--pico-gain", "12"]


def identity(serial=SERIAL, maximum_value=32512):
    return UnitIdentity(serial=serial, variant="2206BMSO", model=models.MODELS["2206BMSO"],
                        maximum_value=maximum_value)


class FakeHelper:
    """Stands in for :func:`drivers.spawn_helper.call`.

    ``results`` maps each driver function to what the call returns, or raises if
    it is an exception; ``calls`` records each call as ``(function, args)``.
    """

    def __init__(self):
        self.results = {sdk.check_loadable: None, device.discover: [], device.identify: identity()}
        self.calls = []

    def __call__(self, function, *args):
        self.calls.append((function, args))
        result = self.results[function]
        if isinstance(result, Exception):
            raise result
        return result


class PicosdkHidden(importlib.abc.MetaPathFinder):
    """Fails every picosdk import the way an uninstalled package does."""

    def find_spec(self, fullname, path, target=None):
        if fullname.partition(".")[0] == "picosdk":
            raise ModuleNotFoundError(f"No module named {fullname!r}", name=fullname)
        return None


@pytest.fixture
def helper(monkeypatch, tmp_path):
    """The fake helper, installed before the adapter is imported anew."""
    fake = FakeHelper()
    monkeypatch.setattr(spawn_helper, "call", fake)
    for name in [name for name in sys.modules
                 if name == "drivers.picoscope_adapter" or name.partition(".")[0] == "picosdk"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [PicosdkHidden(), *sys.meta_path])
    monkeypatch.setattr(monitor, "PID_FILE", str(tmp_path / "process.pid"))
    yield fake
    sys.modules.pop("drivers.picoscope_adapter", None)


@pytest.fixture
def adapter(helper):
    registry.load_driver("picoscope")
    return sys.modules["drivers.picoscope_adapter"]


def unit(adapter, serial=SERIAL, maximum_value=32512):
    return adapter.PicoScopeUnit(driver="picoscope", model="PicoScope 2206B MSO", serial=serial,
                                 location=None, variant="2206BMSO", maximum_value=maximum_value)


def test_importing_the_adapter_checks_in_the_helper_that_the_sdk_loads(helper):
    registry.load_driver("picoscope")

    assert helper.calls == [(sdk.check_loadable, ())]


class TestDetect:
    def test_finds_nothing_without_a_unit(self, adapter, helper):
        assert adapter.DRIVER.detect() == []
        assert helper.calls[1:] == [(device.discover, ())]

    def test_reports_a_unit_with_what_identifying_it_read(self, adapter, helper):
        helper.results[device.discover] = [identity()]

        assert adapter.DRIVER.detect() == [unit(adapter)]

    def test_reports_each_of_two_units(self, adapter, helper):
        helper.results[device.discover] = [identity(), identity(OTHER_SERIAL, maximum_value=100)]

        assert adapter.DRIVER.detect() == [unit(adapter), unit(adapter, OTHER_SERIAL, 100)]

    def test_logs_the_model_and_the_maximum_value(self, adapter, helper, caplog):
        helper.results[device.discover] = [identity()]

        with caplog.at_level("INFO", logger="drivers.picoscope_adapter"):
            adapter.DRIVER.detect()

        assert caplog.messages == [
            f"PicoScope {SERIAL}: PicoScope 2206B MSO (variant 2206BMSO), MaximumValue 32512"]

    @pytest.mark.parametrize("variant", ["9999XMSO", "2206B"], ids=["unknown", "not-an-MSO"])
    def test_an_unsupported_variant_is_unsupported_model(self, adapter, helper, variant):
        helper.results[device.discover] = UnsupportedVariantError(variant, SERIAL)

        with pytest.raises(UnsupportedModelError) as caught:
            adapter.DRIVER.detect()

        error = caught.value
        assert (error.code, error.variant, error.serial) == ("unsupported_model", variant, SERIAL)
        assert str(error) == (f"picoscope: the unit is not a supported PicoScope MSO "
                              f"(variant {variant!r}, serial {SERIAL})")
        assert error.hint == "supported variants: 2206BMSO"

    @pytest.mark.parametrize(("failure", "text"), [
        (PicoStatusError("ps2000aOpenUnit", "PICO_FW_FAIL", SERIAL),
         f"picoscope: ps2000aOpenUnit failed for unit {SERIAL} (PICO_FW_FAIL)"),
        (PicoStatusError("ps2000aEnumerateUnits", "PICO_NOT_RESPONDING"),
         "picoscope: ps2000aEnumerateUnits failed (PICO_NOT_RESPONDING)"),
    ], ids=["open", "enumerate"])
    def test_a_failed_sdk_call_is_device_init_failed(self, adapter, helper, failure, text):
        helper.results[device.discover] = failure

        with pytest.raises(DeviceInitError) as caught:
            adapter.DRIVER.detect()

        assert (caught.value.code, caught.value.status) == ("device_init_failed", failure.status)
        assert str(caught.value) == text


class TestOpen:
    def test_takes_a_detected_unit_as_it_is(self, adapter, helper):
        detected = unit(adapter)

        opened = adapter.DRIVER.open(detected, SETTINGS)

        assert opened.unit is detected
        assert (opened.range_mv, opened.shunt_ohm, opened.gain) == (1000, 0.025, 12.0)
        assert opened.sample_rate_hz == 100_000
        assert helper.calls == [(sdk.check_loadable, ())]

    def test_identifies_a_unit_detect_did_not_report(self, adapter, helper):
        helper.results[device.identify] = identity(maximum_value=100)
        info = DeviceInfo(driver="picoscope", model=MODEL, serial=SERIAL, location=None)

        opened = adapter.DRIVER.open(info, SETTINGS)

        assert opened.unit == unit(adapter, maximum_value=100)
        assert helper.calls[1:] == [(device.identify, (SERIAL,))]

    @pytest.mark.parametrize("range_mv", [10, 3000, 50_000])
    def test_a_range_the_model_lacks_is_invalid_configuration(self, adapter, helper, range_mv):
        settings = DeviceSettings(mode="ampere_meter", range_mv=range_mv, shunt_ohm=0.025, gain=12.0)

        with pytest.raises(DriverConfigurationError) as caught:
            adapter.DRIVER.open(unit(adapter), settings)

        assert (caught.value.code, caught.value.model) == ("invalid_configuration", MODEL)
        assert str(caught.value) == (
            f"picoscope/{MODEL}: no +/-{range_mv} mV range for --pico-range-mv; the model's "
            f"ranges (mV): 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000")
        assert helper.calls == [(sdk.check_loadable, ())]

    def test_the_parent_calls_load_neither_the_sdk_nor_numpy(self, adapter, monkeypatch):
        # picosdk is hidden already; numpy and the converter, which imports it,
        # are made unimportable too.
        monkeypatch.setitem(sys.modules, "numpy", None)
        monkeypatch.delitem(sys.modules, "picoscope_mso.convert", raising=False)
        opened = adapter.DRIVER.open(unit(adapter), SETTINGS)

        for call in (opened.power_on, opened.start, opened.stop, opened.power_off, opened.close):
            call()

        assert "picoscope_mso.convert" not in sys.modules


def fail(argv, capsys):
    """Run main(argv), which must exit with status 1; return its stderr lines."""
    with pytest.raises(SystemExit) as exc:
        monitor.main(argv)
    assert exc.value.code == 1
    out, err = capsys.readouterr()
    assert out == ""
    return err.splitlines()


class TestCheck:
    """``--driver picoscope --check``, through main()."""

    CHECK = ["--driver", "picoscope", *TRANSFER, "--check"]

    def test_prints_the_model_and_serial_of_the_unit(self, helper, capsys):
        helper.results[device.discover] = [identity()]

        monitor.main(self.CHECK)

        assert capsys.readouterr() == (f"ok: picoscope/PicoScope 2206B MSO: serial {SERIAL}\n", "")
        # Detection identified the unit: opening it reads nothing more.
        assert helper.calls == [(sdk.check_loadable, ()), (device.discover, ())]

    def test_without_a_unit(self, helper, capsys):
        assert fail(self.CHECK, capsys) == [
            "error[device_not_found]: picoscope: no unit is connected"]

    def test_with_two_units_and_no_device(self, helper, capsys):
        helper.results[device.discover] = [identity(), identity(OTHER_SERIAL)]

        assert fail(self.CHECK, capsys) == [
            f"error[multiple_devices]: picoscope: several units are connected: "
            f"{SERIAL} (PicoScope 2206B MSO), {OTHER_SERIAL} (PicoScope 2206B MSO)",
            "hint: choose one with --device SERIAL",
        ]

    def test_with_two_units_and_a_device(self, helper, capsys):
        helper.results[device.discover] = [identity(), identity(OTHER_SERIAL)]

        monitor.main([*self.CHECK, "--device", OTHER_SERIAL])

        assert capsys.readouterr().out == f"ok: picoscope/PicoScope 2206B MSO: serial {OTHER_SERIAL}\n"

    def test_with_an_unsupported_unit(self, helper, capsys):
        helper.results[device.discover] = UnsupportedVariantError("2206B", SERIAL)

        assert fail(self.CHECK, capsys) == [
            f"error[unsupported_model]: picoscope: the unit is not a supported PicoScope MSO "
            f"(variant '2206B', serial {SERIAL})",
            "hint: supported variants: 2206BMSO",
        ]

    def test_with_a_unit_that_fails_to_open(self, helper, capsys):
        helper.results[device.discover] = PicoStatusError("ps2000aOpenUnit", "PICO_FW_FAIL", SERIAL)

        assert fail(self.CHECK, capsys) == [
            f"error[device_init_failed]: picoscope: ps2000aOpenUnit failed for unit {SERIAL} "
            f"(PICO_FW_FAIL)"]

    def test_with_a_range_the_model_lacks(self, helper, capsys):
        helper.results[device.discover] = [identity()]

        assert fail([*self.CHECK, "--pico-range-mv", "3000"], capsys) == [
            f"error[invalid_configuration]: picoscope/{MODEL}: no +/-3000 mV range for "
            f"--pico-range-mv; the model's ranges (mV): 20, 50, 100, 200, 500, 1000, 2000, 5000, "
            f"10000, 20000"]


class TestOptions:
    """The --pico-* options (ADR 0013, 2.3), through main()."""

    @pytest.fixture
    def runs(self, helper, monkeypatch):
        """Stand in for the acquisition; return the devices it was handed."""
        helper.results[device.discover] = [identity()]
        devices = []
        monkeypatch.setattr(monitor, "run_acquisition", lambda config, opened: devices.append(opened))
        return devices

    def test_a_run_gets_the_range_and_the_transfer_function(self, runs):
        monitor.main(["--driver", "picoscope", "--pico-range-mv", "5000", "--pico-shunt-ohm",
                      "0.1", "--pico-gain", "2.5", "--no-pps-ptp", "-t", "5"])

        [opened] = runs
        assert (opened.unit.serial, opened.range_mv, opened.shunt_ohm, opened.gain) == (
            SERIAL, 5000, 0.1, 2.5)

    def test_the_range_defaults_to_1000_mv(self, runs):
        monitor.main(["--driver", "picoscope", *TRANSFER, "--no-pps-ptp"])

        assert runs[0].range_mv == 1000

    @pytest.mark.parametrize(("argv", "message"), [
        ([], "--pico-shunt-ohm and --pico-gain are required"),
        (["--pico-gain", "12"], "--pico-shunt-ohm is required"),
        (["--pico-shunt-ohm", "0.025"], "--pico-gain is required"),
    ])
    def test_the_transfer_function_has_no_default(self, helper, runs, capsys, argv, message):
        assert fail(["--driver", "picoscope", *argv, "--pico-range-mv", "1000"], capsys) == [
            f"error[invalid_configuration]: picoscope: {message}: the sensor's transfer function "
            f"has no default"]
        # Refused before detection.
        assert helper.calls == [(sdk.check_loadable, ())]
        assert runs == []

    @pytest.mark.parametrize("value", ["0", "-0.025", "nan", "inf"])
    @pytest.mark.parametrize("option", ["--pico-shunt-ohm", "--pico-gain"])
    def test_the_transfer_function_must_be_positive(self, helper, runs, capsys, option, value):
        argv = ["--driver", "picoscope", *TRANSFER, option, value]

        assert fail(argv, capsys) == [
            f"error[invalid_configuration]: picoscope: {option} must be a positive number, "
            f"got {float(value)}"]
        assert helper.calls == [(sdk.check_loadable, ())]

    def test_the_check_needs_the_transfer_function_too(self, helper, capsys):
        assert fail(["--driver", "picoscope", "--check"], capsys) == [
            "error[invalid_configuration]: picoscope: --pico-shunt-ohm and --pico-gain are "
            "required: the sensor's transfer function has no default"]


@pytest.fixture
def fake_sdk(adapter, monkeypatch):
    """The driver's fake picosdk, loaded in this process as the reader process loads the SDK."""
    fake = FakePicoSDK()
    fake.install(monkeypatch)
    yield fake
    fake.uninstall()


def streamed(adapter, *, range_mv=5000, shunt_ohm=0.025, gain=12.0, maximum_value=32512):
    """The device a run hands the reader and the collector."""
    return adapter.PicoScopeDevice(unit(adapter, maximum_value=maximum_value), range_mv,
                                   shunt_ohm, gain)


class TestReaderSession:
    """``reader_session()`` and ``read()``, in the reader process: the unit is streamed there."""

    def test_streams_the_unit_on_its_range_and_closes_it(self, adapter, fake_sdk):
        scope = FakeUnit(SERIAL, polls=[Poll(576), Poll(0), Poll(4864)],
                         port0_word=lambda k: k & 0xFF)
        fake_sdk.library.units.append(scope)
        opened = streamed(adapter, range_mv=2000)

        with opened.reader_session():
            first, second = opened.read(), opened.read()

        # CH A on +/-2 V: index 7 in the SDK's range enum.
        assert scope.channels[CH_A][:3] == (1, 1, 7)
        assert (len(first.ch_a), len(second.ch_a)) == (576, 4864)
        assert list(second.ch_a[:2]) == [576, 577]
        assert list(second.port0[:2]) == [576 & 0xFF, 577 & 0xFF]
        assert scope.stopped and fake_sdk.library.open_units == {}

    def test_a_read_crosses_to_the_collector_whole(self, adapter, fake_sdk):
        fake_sdk.library.units.append(FakeUnit(SERIAL, polls=[Poll(96)], port0_word=lambda k: 3))
        opened = streamed(adapter)

        with opened.reader_session():
            chunk = opened.read()

        assert pickle.loads(pickle.dumps(chunk)) == chunk

    @pytest.mark.parametrize(("scope", "status", "text"), [
        (FakeUnit(SERIAL, open_status="PICO_FW_FAIL"), "PICO_FW_FAIL",
         f"ps2000aOpenUnit failed for unit {SERIAL}"),
        (FakeUnit(OTHER_SERIAL), "PICO_NOT_FOUND", f"ps2000aOpenUnit failed for unit {SERIAL}"),
        (FakeUnit(SERIAL, channel_status="PICO_INVALID_VOLTAGE_RANGE"),
         "PICO_INVALID_VOLTAGE_RANGE", f"ps2000aSetChannel failed for unit {SERIAL}"),
        (FakeUnit(SERIAL, interval=8000), None,
         f"unit {SERIAL} streams one sample every 8000 ns, not every 10000 ns"),
    ], ids=["open", "unplugged", "configure", "interval"])
    def test_a_failure_to_stream_is_device_init_failed(self, adapter, fake_sdk, scope, status,
                                                       text):
        fake_sdk.library.units.append(scope)
        opened = streamed(adapter)

        with pytest.raises(DeviceInitError) as caught:
            with opened.reader_session():
                pytest.fail("the session started")

        error = caught.value
        assert (error.code, error.model, error.status) == ("device_init_failed", MODEL, status)
        assert str(error) == (f"picoscope/{MODEL}: {text}" if status is None
                              else f"picoscope/{MODEL}: {text} ({status})")
        assert fake_sdk.library.open_units == {}

    def test_an_unsupported_unit_is_unsupported_model(self, adapter, fake_sdk):
        fake_sdk.library.units.append(FakeUnit(SERIAL, variant="2206B"))

        with pytest.raises(UnsupportedModelError) as caught:
            with streamed(adapter).reader_session():
                pytest.fail("the session started")

        assert (caught.value.variant, caught.value.serial) == ("2206B", SERIAL)

    def test_a_failed_poll_mid_run_is_device_init_failed(self, adapter, fake_sdk):
        scope = FakeUnit(SERIAL, polls=[Poll(576), Poll(status="PICO_NOT_RESPONDING")])
        fake_sdk.library.units.append(scope)
        opened = streamed(adapter)

        with pytest.raises(DeviceInitError) as caught:
            with opened.reader_session():
                opened.read()
                opened.read()

        assert str(caught.value) == (
            f"picoscope/{MODEL}: ps2000aGetStreamingLatestValues failed for unit {SERIAL} while "
            f"streaming (PICO_NOT_RESPONDING)")
        assert caught.value.status == "PICO_NOT_RESPONDING"
        # Stopped and closed on the way out.
        assert scope.stopped and fake_sdk.library.open_units == {}


class TestDecode:
    """``decode()``, in the collector process: CH A to microamperes, D0 and D1 out of PORT0."""

    @pytest.fixture(autouse=True)
    def _numpy(self):
        pytest.importorskip("numpy")

    def test_ch_a_volts_over_shunt_times_gain_in_microamperes(self, adapter):
        opened = streamed(adapter, range_mv=1000, shunt_ohm=0.025, gain=12.0)
        counts = [0, 32512, -32512, 3251, 1, -32768]

        current_uA, _, _ = opened.decode(Samples(array("h", counts), array("H", [0] * 6)))

        # Full scale, 32512 counts, is 1 V; 1 V over 0.025 ohm * 12 is 3.33 A.
        expected = [count * 1000 / (1000 * 32512) / (0.025 * 12) * 1e6 for count in counts]
        assert current_uA == pytest.approx(expected, rel=1e-12, abs=1e-9)
        assert current_uA[1] == pytest.approx(3_333_333.333333, rel=1e-12)
        assert all(type(value) is float for value in current_uA)

    def test_the_scale_is_the_unit_maximum_value(self, adapter):
        opened = streamed(adapter, range_mv=5000, shunt_ohm=1.0, gain=1.0, maximum_value=100)

        current_uA, _, _ = opened.decode(Samples(array("h", [100, -50]), array("H", [0, 0])))

        assert current_uA == pytest.approx([5_000_000.0, -2_500_000.0], rel=1e-15)

    def test_d0_and_d1_are_port0_lines_0_and_1(self, adapter):
        words = [0b00, 0b01, 0b10, 0b11, 0xFFFC, 0xFF01]

        _, d0, d1 = streamed(adapter).decode(Samples(array("h", [0] * 6), array("H", words)))

        assert (d0, d1) == ([0, 1, 0, 1, 0, 1], [0, 0, 1, 1, 0, 0])

    def test_each_read_decodes_on_its_own(self, adapter):
        opened = streamed(adapter)
        counts, words = list(range(-50, 50)), [k % 4 for k in range(100)]
        whole = opened.decode(Samples(array("h", counts), array("H", words)))

        parts = [opened.decode(Samples(array("h", counts[i:i + 30]), array("H", words[i:i + 30])))
                 for i in range(0, 100, 30)]

        assert tuple(sum((part[n] for part in parts), []) for n in range(3)) == whole

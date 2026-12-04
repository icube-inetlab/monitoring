"""Unit tests for the command -> monitor.py argv mapping (service/protocol.py)."""

import copy
import dataclasses
import sys

import pytest

from drivers import registry, spawn_helper
from drivers.base import DriverCapabilities
from service.protocol import (
    CAPABILITIES,
    CommandError,
    HoldSettings,
    build_hold_start_argv,
    build_power_only_argv,
    build_start_argv,
    hold_settings,
)

ADDR = ("127.0.0.1", 9001)
# The nominal sensor's transfer function (ADR 0013, question A).
TRANSFER = {"pico_shunt_ohm": 0.025, "pico_gain": 12}
PICOSCOPE = {"driver": "picoscope", **TRANSFER}


class TestDefaults:
    def test_empty_params_use_cli_defaults(self):
        argv = build_start_argv({}, ADDR)
        assert argv == [
            "-m", "ampere_meter",
            "-v", "5000",
            "-s", "100000",
            "--output-addr", "127.0.0.1:9001",
        ]

    def test_time_is_omitted_when_absent(self):
        # No time -> run until 'stop' (no -t in the argv).
        assert "-t" not in build_start_argv({}, ADDR)


class TestMapping:
    def test_full_mapping(self):
        argv = build_start_argv(
            {
                "time": 30,
                "mode": "ampere_meter",
                "voltage": 3300,
                "samples": 1000,
                "pps_ptp": True,
                "debug": True,
                "verbose": True,
            },
            ADDR,
        )
        assert argv == [
            "-t", "30",
            "-m", "ampere_meter",
            "-v", "3300",
            "-s", "1000",
            "-d", "-V",
            "--output-addr", "127.0.0.1:9001",
        ]

    def test_pps_ptp_false_adds_flag(self):
        argv = build_start_argv({"pps_ptp": False}, ADDR)
        assert argv == [
            "-m", "ampere_meter",
            "-v", "5000",
            "-s", "100000",
            "--no-pps-ptp",
            "--output-addr", "127.0.0.1:9001",
        ]

    def test_source_meter_mode_is_passed_through(self):
        assert build_start_argv({"mode": "source_meter"}, ADDR)[:2] == ["-m", "source_meter"]

    def test_debug_alone_maps_to_d(self):
        # -d and -V select different log levels in monitor.py; mapping one to the
        # other is invisible in a test that sets both.
        argv = build_start_argv({"debug": True}, ADDR)
        assert "-d" in argv and "-V" not in argv

    def test_verbose_alone_maps_to_capital_v(self):
        argv = build_start_argv({"verbose": True}, ADDR)
        assert "-V" in argv and "-d" not in argv

    def test_flags_absent_by_default(self):
        argv = build_start_argv({}, ADDR)
        assert "-d" not in argv and "-V" not in argv and "--no-pps-ptp" not in argv


class TestValidation:
    @pytest.mark.parametrize(
        "params",
        [
            {"voltage": 799},
            {"voltage": 5001},
            {"samples": 0},
            {"samples": 100001},
            {"time": 0},
            {"time": -5},
            {"mode": "not_a_mode"},
            {"pps_ptp": "yes"},
            {"voltage": True},   # bool must not pass as an integer
            {"samples": 1000.5},
        ],
    )
    def test_invalid_params_raise(self, params):
        with pytest.raises(CommandError) as exc:
            build_start_argv(params, ADDR)
        assert exc.value.code == "invalid_params"

    def test_non_dict_params_raise(self):
        with pytest.raises(CommandError):
            build_start_argv("not a dict", ADDR)

    @pytest.mark.parametrize("voltage", [800, 5000, 3300])
    def test_voltage_bounds_accepted(self, voltage):
        assert ["-v", str(voltage)] == build_start_argv({"voltage": voltage}, ADDR)[2:4]

    @pytest.mark.parametrize("samples", [1, 100_000])
    def test_samples_bounds_accepted(self, samples):
        # The rejected side (0, 100001) is covered above; without these the
        # comparisons could be tightened to `<`/`>` and nothing would notice.
        assert ["-s", str(samples)] == build_start_argv({"samples": samples}, ADDR)[4:6]

    def test_shortest_time_accepted(self):
        assert build_start_argv({"time": 1}, ADDR)[:2] == ["-t", "1"]


class TestPowerOnly:
    def test_empty_params_use_cli_defaults(self):
        # A hold: acquisitions can run inside it (ADR 0014).
        assert build_power_only_argv({}) == ["--hold", "-m", "ampere_meter", "-v", "5000"]

    def test_mapping(self):
        argv = build_power_only_argv(
            {"mode": "source_meter", "voltage": 3300, "debug": True, "verbose": True}
        )
        assert argv == ["--hold", "-m", "source_meter", "-v", "3300", "-d", "-V"]

    def test_debug_alone_maps_to_d(self):
        assert build_power_only_argv({"debug": True}) == ["--hold", "-m", "ampere_meter", "-v", "5000", "-d"]

    def test_verbose_alone_maps_to_capital_v(self):
        assert build_power_only_argv({"verbose": True}) == ["--hold", "-m", "ampere_meter", "-v", "5000", "-V"]

    def test_never_streams(self):
        # Each acquisition inside the hold brings its own; monitor.py rejects
        # the option under --hold.
        assert "--output-addr" not in build_power_only_argv({})

    @pytest.mark.parametrize("params", [{"time": 30}, {"samples": 1000}, {"pps_ptp": False}])
    def test_acquisition_params_are_rejected(self, params):
        # Ignoring them would leave the DUT powered on a client that asked for a
        # bounded run; monitor.py rejects them under --hold as well.
        with pytest.raises(CommandError) as exc:
            build_power_only_argv(params)
        assert exc.value.code == "invalid_params"

    @pytest.mark.parametrize("params", [{"voltage": 799}, {"mode": "not_a_mode"}, {"voltage": True}])
    def test_invalid_params_raise(self, params):
        with pytest.raises(CommandError) as exc:
            build_power_only_argv(params)
        assert exc.value.code == "invalid_params"

    def test_non_dict_params_raise(self):
        with pytest.raises(CommandError):
            build_power_only_argv("not a dict")


class TestHoldSettings:
    """What a power-only session holds, defaults applied (ADR 0014)."""

    def test_defaults(self):
        assert hold_settings({}) == HoldSettings(driver="ppk2", device=None, mode="ampere_meter",
                                                 voltage=5000)

    def test_given(self):
        assert hold_settings({"driver": "ppk2", "device": "FC637F17", "mode": "source_meter",
                              "voltage": 3300, "debug": True}) == HoldSettings(
            driver="ppk2", device="FC637F17", mode="source_meter", voltage=3300)

    @pytest.mark.parametrize(("params", "message"), [
        ({"voltage": 1}, "'voltage' must be an integer between 800 and 5000 mV"),
        ({"mode": "bogus"}, "'mode' must be one of ['source_meter', 'ampere_meter']"),
        ({"device": ""}, "'device' must be a non-empty string: the unit's serial number"),
        ({"driver": "picoscope"}, "power_only needs a driver that switches DUT power; picoscope does not"),
    ], ids=["voltage", "mode", "device", "driver"])
    def test_checked_as_the_power_only_argv(self, params, message):
        # Its own checks, the argv's: it can be called first, or alone.
        for build in (hold_settings, build_power_only_argv):
            with pytest.raises(CommandError) as exc:
                build(params)
            assert (exc.value.code, exc.value.message) == ("invalid_params", message)


class TestHoldStart:
    """A start during a power-only session: the acquisition's own options only (ADR 0014)."""

    HOLD = HoldSettings(driver="ppk2", device=None, mode="ampere_meter", voltage=3300)

    def build(self, params, serial="FC637F17"):
        return build_hold_start_argv(params, self.HOLD, serial, ADDR)

    def test_the_held_settings_are_not_passed_on(self):
        # The hold owns the unit, the mode and the voltage; it applied them once.
        assert self.build({}) == ["-s", "100000", "--output-addr", "127.0.0.1:9001"]

    def test_the_acquisition_options_are(self):
        assert self.build({"time": 60, "samples": 10000, "pps_ptp": False, "debug": True,
                           "verbose": True}) == [
            "-t", "60", "-s", "10000", "--no-pps-ptp", "-d", "-V", "--output-addr", "127.0.0.1:9001"]

    def test_the_held_values_may_be_given(self):
        # As a client that always sends its panel's settings does.
        assert self.build({"driver": "ppk2", "device": "FC637F17", "mode": "ampere_meter",
                           "voltage": 3300, "samples": 1000}) == self.build({"samples": 1000})

    def test_a_null_device_is_absent(self):
        assert self.build({"device": None}) == self.build({})

    @pytest.mark.parametrize(("params", "message"), [
        ({"voltage": 5000}, "'voltage' is held by the power-only session: 3300"),
        ({"mode": "source_meter"}, "'mode' is held by the power-only session: ampere_meter"),
        ({"device": "E6F6FC62"}, "'device' is held by the power-only session: FC637F17"),
        ({"driver": "picoscope"}, "'driver' is held by the power-only session: ppk2"),
        ({"pico_gain": 12}, "'pico_gain' applies to driver picoscope only"),
        ({"samples": 0}, "'samples' must be an integer between 1 and 100000"),
        ({"time": 0}, "'time' must be a positive integer"),
        ({"pps_ptp": "no"}, "'pps_ptp' must be a boolean"),
    ])
    def test_refused(self, params, message):
        with pytest.raises(CommandError) as exc:
            self.build(params)
        assert (exc.value.code, exc.value.message) == ("invalid_params", message)

    def test_the_device_is_the_unit_the_hold_opened(self):
        # Before the hold reports its unit, the device it was asked for.
        hold = HoldSettings(driver="ppk2", device="FC637F17", mode="ampere_meter", voltage=3300)
        with pytest.raises(CommandError) as exc:
            build_hold_start_argv({"device": "E6F6FC62"}, hold, None, ADDR)
        assert (exc.value.code, exc.value.message) == (
            "invalid_params", "'device' is held by the power-only session: FC637F17")
        assert build_hold_start_argv({"device": "FC637F17"}, hold, None, ADDR)[-2] == "--output-addr"
        assert build_hold_start_argv({"device": "FC637F17"}, hold, None, ADDR) == [
            "-s", "100000", "--output-addr", "127.0.0.1:9001"]

    def test_non_dict_params_raise(self):
        with pytest.raises(CommandError):
            self.build("not a dict")


class TestDriver:
    """The ``driver`` field (ADR 0013, S13): absent means the PPK2, as before."""

    def test_the_ppk2_named_gives_the_argv_of_an_absent_driver(self):
        # Existing clients send no driver; naming the default changes nothing.
        assert build_start_argv({"driver": "ppk2"}, ADDR) == build_start_argv({}, ADDR)
        assert build_power_only_argv({"driver": "ppk2"}) == build_power_only_argv({})
        assert "--driver" not in build_start_argv({"driver": "ppk2", "voltage": 3300}, ADDR)

    def test_picoscope_defaults(self):
        # No -v: the PicoScope does not supply the DUT, and monitor.py refuses one.
        assert build_start_argv(PICOSCOPE, ADDR) == [
            "--driver", "picoscope",
            "-m", "ampere_meter",
            "-s", "100000",
            "--pico-range-mv", "1000",
            "--pico-shunt-ohm", "0.025",
            "--pico-gain", "12",
            "--output-addr", "127.0.0.1:9001",
        ]

    def test_picoscope_full_mapping(self):
        argv = build_start_argv(
            {
                "driver": "picoscope",
                "device": "13033/0024",
                "time": 20,
                "mode": "ampere_meter",
                "samples": 1000,
                "pps_ptp": False,
                "debug": True,
                "pico_range_mv": 5000,
                "pico_shunt_ohm": 1,
                "pico_gain": 1.5,
            },
            ADDR,
        )
        assert argv == [
            "--driver", "picoscope",
            "--device", "13033/0024",
            "-t", "20",
            "-m", "ampere_meter",
            "-s", "1000",
            "--no-pps-ptp",
            "-d",
            "--pico-range-mv", "5000",
            "--pico-shunt-ohm", "1",
            "--pico-gain", "1.5",
            "--output-addr", "127.0.0.1:9001",
        ]

    @pytest.mark.parametrize("value", [0.025, 1e-05, 0.1 + 0.2, 12, 12.0])
    def test_the_transfer_function_reaches_monitor_py_unchanged(self, value):
        # monitor.py parses each option with float(): any rounding on the way
        # would scale every sample.
        argv = build_start_argv({**PICOSCOPE, "pico_shunt_ohm": value, "pico_gain": value}, ADDR)
        for option in ("--pico-shunt-ohm", "--pico-gain"):
            assert float(argv[argv.index(option) + 1]) == value

    @pytest.mark.parametrize("driver", ["PPK2", "", "pico", None, 1, ["ppk2"], {"name": "ppk2"}])
    def test_an_unknown_driver_is_refused(self, driver):
        for build in (lambda p: build_start_argv(p, ADDR), build_power_only_argv):
            with pytest.raises(CommandError) as exc:
                build({"driver": driver})
            assert exc.value.code == "invalid_params"
            assert "'driver' must be one of ['ppk2', 'picoscope', 'adecwatts', 'mcp39f']" in exc.value.message

    @pytest.mark.parametrize("params", [{"voltage": 3300}, {"voltage": 5000}, {"voltage": None}],
                             ids=["3300", "the-ppk2-default", "null"])
    def test_picoscope_refuses_a_voltage(self, params):
        with pytest.raises(CommandError) as exc:
            build_start_argv({**PICOSCOPE, **params}, ADDR)
        assert exc.value.code == "invalid_params"
        assert "does not supply the DUT" in exc.value.message

    def test_picoscope_refuses_source_meter(self):
        with pytest.raises(CommandError) as exc:
            build_start_argv({**PICOSCOPE, "mode": "source_meter"}, ADDR)
        assert exc.value.code == "invalid_params"
        assert "['ampere_meter']" in exc.value.message


class TestPicoParams:
    """``pico_range_mv``, ``pico_shunt_ohm``, ``pico_gain``: monitor.py's --pico-* options."""

    @pytest.mark.parametrize(("params", "named"), [
        ({"pico_range_mv": 1000}, "'pico_range_mv' applies"),
        ({"pico_gain": 12}, "'pico_gain' applies"),
        (TRANSFER, "'pico_shunt_ohm', 'pico_gain' apply"),
    ])
    def test_refused_for_the_ppk2(self, params, named):
        for driver in ({}, {"driver": "ppk2"}):
            with pytest.raises(CommandError) as exc:
                build_start_argv({**driver, **params}, ADDR)
            assert exc.value.code == "invalid_params"
            assert f"{named} to driver picoscope only" in exc.value.message

    @pytest.mark.parametrize(("params", "missing"), [
        ({"pico_gain": 12}, "'pico_shunt_ohm' is"),
        ({"pico_shunt_ohm": 0.025}, "'pico_gain' is"),
        ({}, "'pico_shunt_ohm' and 'pico_gain' are"),
    ])
    def test_the_transfer_function_is_required(self, params, missing):
        # A wrong transfer function would silently scale every sample, so it has
        # no default (ADR 0013, 2.3).
        with pytest.raises(CommandError) as exc:
            build_start_argv({"driver": "picoscope", "pico_range_mv": 1000, **params}, ADDR)
        assert exc.value.code == "invalid_params"
        assert f"{missing} required with driver picoscope" in exc.value.message

    @pytest.mark.parametrize("key", ["pico_shunt_ohm", "pico_gain"])
    @pytest.mark.parametrize("value", [0, -0.025, "0.025", True, None, float("nan"), float("inf"),
                                       [0.025]])
    def test_a_transfer_value_must_be_a_positive_number(self, key, value):
        with pytest.raises(CommandError) as exc:
            build_start_argv({**PICOSCOPE, key: value}, ADDR)
        assert exc.value.code == "invalid_params"
        assert exc.value.message == f"'{key}' must be a positive number"

    @pytest.mark.parametrize("value", [0, -1000, 1000.0, "1000", True, None])
    def test_the_range_must_be_a_positive_integer(self, value):
        # Whether the model has that range is checked by monitor.py, which knows
        # the unit.
        with pytest.raises(CommandError) as exc:
            build_start_argv({**PICOSCOPE, "pico_range_mv": value}, ADDR)
        assert exc.value.code == "invalid_params"
        assert exc.value.message == "'pico_range_mv' must be a positive integer"

    @pytest.mark.parametrize("value", [1, 20, 20000])
    def test_a_positive_range_is_passed_on(self, value):
        argv = build_start_argv({**PICOSCOPE, "pico_range_mv": value}, ADDR)
        assert argv[argv.index("--pico-range-mv") + 1] == str(value)


class TestDevice:
    """``device``: monitor.py's --device, for any driver."""

    def test_passed_on_for_each_driver(self):
        assert build_start_argv({"device": "C4F1A2B3"}, ADDR)[:2] == ["--device", "C4F1A2B3"]
        assert build_start_argv({**PICOSCOPE, "device": "13033/0024"}, ADDR)[:4] == [
            "--driver", "picoscope", "--device", "13033/0024"]
        assert build_power_only_argv({"device": "C4F1A2B3"}) == [
            "--hold", "--device", "C4F1A2B3", "-m", "ampere_meter", "-v", "5000"]

    def test_null_is_absent(self):
        assert build_start_argv({"device": None}, ADDR) == build_start_argv({}, ADDR)

    @pytest.mark.parametrize("device", ["", 42, True, ["C4F1A2B3"]])
    def test_must_be_a_non_empty_string(self, device):
        for build in (lambda p: build_start_argv(p, ADDR), build_power_only_argv):
            with pytest.raises(CommandError) as exc:
                build({"device": device})
            assert exc.value.code == "invalid_params"


class TestPowerOnlyDriver:
    def test_refused_for_the_picoscope(self):
        # It does not switch DUT power (ADR 0013, S13).
        with pytest.raises(CommandError) as exc:
            build_power_only_argv({"driver": "picoscope"})
        assert exc.value.code == "invalid_params"
        assert exc.value.message == ("power_only needs a driver that switches DUT power; "
                                     "picoscope does not")

    @pytest.mark.parametrize("key", ["pico_range_mv", "pico_shunt_ohm", "pico_gain"])
    def test_pico_params_are_rejected(self, key):
        with pytest.raises(CommandError) as exc:
            build_power_only_argv({key: 1})
        assert exc.value.code == "invalid_params"
        assert exc.value.message == f"'{key}' does not apply to power-only mode"


class TestCapabilities:
    """The capabilities the service checks are each adapter's own."""

    @pytest.fixture
    def picoscope_adapter_importable(self, monkeypatch):
        # Importing the PicoScope's adapter checks, in a helper process, that the
        # native SDK loads; skip the check, then drop the module imported this way.
        adapter = registry.DRIVERS["picoscope"].adapter
        monkeypatch.setattr(spawn_helper, "call", lambda function, *args: None)
        monkeypatch.delitem(sys.modules, adapter, raising=False)
        yield
        sys.modules.pop(adapter, None)

    def test_one_per_registered_driver(self):
        assert list(CAPABILITIES) == list(registry.DRIVERS)

    @pytest.mark.usefixtures("picoscope_adapter_importable")
    @pytest.mark.parametrize("driver", list(registry.DRIVERS))
    def test_equal_to_the_adapter(self, driver):
        assert CAPABILITIES[driver] == registry.load_driver(driver).capabilities


# --- Per pipeline (ADR 0021, 6) ---------------------------------------------
#
# Fake records drivers are registered beside the MV2's, in the registry (which
# decides the pipeline) and in CAPABILITIES. Their values are no shipped
# driver's: a check reading a shipped constant instead of the driver's own fails.
RECORDS = "wattrec"            # records, no modes, -s within 10..1000
RECORDS_MODES = "phaserec"     # records, with modes of its own
RECORDS_ANY = "openrec"        # records, no samples_range
SAMPLES_NO_MODES = "flatsamp"  # samples, no modes
RECORDS_RANGE = (10, 1000)

FAKE_DRIVERS = {
    RECORDS: ("records", DriverCapabilities(
        sample_rate_hz=100, modes=(), source_voltage_mv=None, dut_power_control=False,
        samples_range=RECORDS_RANGE)),
    RECORDS_MODES: ("records", DriverCapabilities(
        sample_rate_hz=100, modes=("ampere_meter", "phase_meter"), source_voltage_mv=None,
        dut_power_control=False, samples_range=RECORDS_RANGE)),
    RECORDS_ANY: ("records", DriverCapabilities(
        sample_rate_hz=100, modes=(), source_voltage_mv=None, dut_power_control=False)),
    # RECORDS_ANY's capabilities, rate included: only the registry's pipeline
    # tells the two apart, as ADR 0021, 1 has it.
    SAMPLES_NO_MODES: ("samples", DriverCapabilities(
        sample_rate_hz=100, modes=(), source_voltage_mv=None, dut_power_control=False)),
}
NO_MODES = [RECORDS, RECORDS_ANY, SAMPLES_NO_MODES]
FORMAT_VALUES = "'format' must be one of ['legacy', 'rich']"
OUT = ["--output-addr", "127.0.0.1:9001"]


@pytest.fixture
def fake_drivers(monkeypatch):
    for name, (pipeline, capabilities) in FAKE_DRIVERS.items():
        monkeypatch.setitem(registry.DRIVERS, name, registry.DriverEntry(
            adapter=f"tests.{name}_adapter_never_loaded", package=name, extra=None,
            pipeline=pipeline))
        monkeypatch.setitem(CAPABILITIES, name, capabilities)
    # The fakes are what they claim: the pipeline is the registry's.
    assert [registry.pipeline_of(name) for name in FAKE_DRIVERS] == [
        "records", "records", "records", "samples"]
    assert CAPABILITIES[SAMPLES_NO_MODES] == CAPABILITIES[RECORDS_ANY]


def _refused(params, build=None):
    """The CommandError ``params`` is refused with; ``params`` itself left unchanged."""
    build = build or (lambda p: build_start_argv(p, ADDR))
    given = copy.deepcopy(params)
    with pytest.raises(CommandError) as exc:
        build(params)
    assert params == given
    assert exc.value.code == "invalid_params"
    return exc.value


class TestSamplesDriversUnchanged:
    """A PPK2 or PicoScope argv is byte-identical to before; ``format: legacy`` adds nothing."""

    PPK2_FULL = {"device": "FC637F17", "time": 30, "mode": "source_meter", "voltage": 3300,
                 "samples": 1000, "pps_ptp": False, "debug": True, "verbose": True}
    PICO_FULL = {"driver": "picoscope", "device": "13033/0024", "time": 20, "mode": "ampere_meter",
                 "samples": 1000, "pps_ptp": False, "debug": True, "pico_range_mv": 5000,
                 "pico_shunt_ohm": 1, "pico_gain": 1.5}

    @pytest.mark.parametrize("extra", [{}, {"format": "legacy"}], ids=["absent", "legacy"])
    def test_the_ppk2_default_start(self, extra):
        for driver in ({}, {"driver": "ppk2"}):
            assert build_start_argv({**driver, **extra}, ADDR) == [
                "-m", "ampere_meter", "-v", "5000", "-s", "100000", *OUT]

    @pytest.mark.parametrize("extra", [{}, {"format": "legacy"}], ids=["absent", "legacy"])
    def test_a_full_ppk2_start(self, extra):
        assert build_start_argv({**self.PPK2_FULL, **extra}, ADDR) == [
            "--device", "FC637F17", "-t", "30", "-m", "source_meter", "-v", "3300",
            "-s", "1000", "--no-pps-ptp", "-d", "-V", *OUT]

    @pytest.mark.parametrize("extra", [{}, {"format": "legacy"}], ids=["absent", "legacy"])
    def test_the_picoscope_default_start(self, extra):
        assert build_start_argv({**PICOSCOPE, **extra}, ADDR) == [
            "--driver", "picoscope", "-m", "ampere_meter", "-s", "100000",
            "--pico-range-mv", "1000", "--pico-shunt-ohm", "0.025", "--pico-gain", "12", *OUT]

    @pytest.mark.parametrize("extra", [{}, {"format": "legacy"}], ids=["absent", "legacy"])
    def test_a_full_picoscope_start(self, extra):
        assert build_start_argv({**self.PICO_FULL, **extra}, ADDR) == [
            "--driver", "picoscope", "--device", "13033/0024", "-t", "20", "-m", "ampere_meter",
            "-s", "1000", "--no-pps-ptp", "-d", "--pico-range-mv", "5000",
            "--pico-shunt-ohm", "1", "--pico-gain", "1.5", *OUT]

    @pytest.mark.parametrize("pps_ptp", [{}, {"pps_ptp": True}], ids=["absent", "true"])
    def test_pps_ptp_absent_or_true_adds_nothing(self, pps_ptp):
        assert build_start_argv({**PICOSCOPE, **pps_ptp}, ADDR) == build_start_argv(PICOSCOPE, ADDR)
        assert "--no-pps-ptp" not in build_start_argv({**PICOSCOPE, **pps_ptp}, ADDR)
        assert build_start_argv(pps_ptp, ADDR) == [
            "-m", "ampere_meter", "-v", "5000", "-s", "100000", *OUT]

    @pytest.mark.parametrize("params", [{}, PICOSCOPE], ids=["ppk2", "picoscope"])
    @pytest.mark.parametrize("value", [None, 0, 1, "", "false", "true"])
    def test_a_pps_ptp_that_is_not_a_boolean_is_refused(self, params, value):
        error = _refused({**params, "pps_ptp": value})
        assert error.message == "'pps_ptp' must be a boolean"

    @pytest.mark.parametrize("params", [{}, PICOSCOPE], ids=["ppk2", "picoscope"])
    @pytest.mark.parametrize("value", [True, False, None, "100", 1.0, 0])
    def test_samples_must_be_an_integer_within_1_to_100000(self, params, value):
        error = _refused({**params, "samples": value})
        assert error.message == "'samples' must be an integer between 1 and 100000"

    @pytest.mark.parametrize("samples", [1, 100_000])
    def test_the_picoscope_takes_samples_from_1_to_100000(self, samples):
        argv = build_start_argv({**PICOSCOPE, "samples": samples}, ADDR)
        assert argv[argv.index("-s"):argv.index("-s") + 2] == ["-s", str(samples)]


@pytest.mark.usefixtures("fake_drivers")
class TestRecordsDriverArgv:
    """A records driver's argv, in monitor.py's option order (ADR 0021, 6)."""

    def test_the_default_start_is_its_driver_and_output_only(self):
        # No -m (no modes), no -v (it does not supply the DUT), no -s (every
        # value), no --no-pps-ptp (it takes no PPS/PTP), no --format (legacy).
        assert build_start_argv({"driver": RECORDS}, ADDR) == ["--driver", RECORDS, *OUT]

    def test_a_full_start(self):
        assert build_start_argv({"driver": RECORDS, "device": "MV2-0042", "time": 45,
                                 "samples": 25, "pps_ptp": False, "debug": True, "verbose": True,
                                 "format": "rich"}, ADDR) == [
            "--driver", RECORDS, "--device", "MV2-0042", "-t", "45", "-s", "25", "-d", "-V",
            "--format", "rich", *OUT]

    def test_a_full_start_of_a_records_driver_with_modes(self):
        assert build_start_argv({"driver": RECORDS_MODES, "device": "MV2-0042", "time": 45,
                                 "mode": "phase_meter", "samples": 25, "pps_ptp": False,
                                 "debug": True, "verbose": True, "format": "rich"}, ADDR) == [
            "--driver", RECORDS_MODES, "--device", "MV2-0042", "-t", "45", "-m", "phase_meter",
            "-s", "25", "-d", "-V", "--format", "rich", *OUT]

    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_MODES, RECORDS_ANY])
    @pytest.mark.parametrize("voltage", [5000, 3300, None], ids=["the-ppk2-default", "3300", "null"])
    def test_a_voltage_is_refused(self, driver, voltage):
        # None of them supplies the DUT (source_voltage_mv None): monitor.py refuses -v.
        error = _refused({"driver": driver, "voltage": voltage})
        assert "'voltage'" in error.message
        assert driver in error.message

    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_MODES, RECORDS_ANY])
    @pytest.mark.parametrize("key", ["pico_range_mv", "pico_shunt_ohm", "pico_gain"])
    def test_a_picoscope_param_is_refused(self, driver, key):
        error = _refused({"driver": driver, key: 1})
        assert error.message == f"'{key}' applies to driver picoscope only"


@pytest.mark.usefixtures("fake_drivers")
class TestModePerDriver:
    """``mode``: nothing for a driver without modes, which refuses a given one (ADR 0021, 6)."""

    @pytest.mark.parametrize("driver", NO_MODES)
    def test_no_m_for_a_driver_without_modes(self, driver):
        argv = build_start_argv({"driver": driver}, ADDR)
        assert "-m" not in argv
        assert argv == ["--driver", driver, *(["-s", "100000"] if driver == SAMPLES_NO_MODES
                                              else []), *OUT]

    @pytest.mark.parametrize("driver", NO_MODES)
    @pytest.mark.parametrize("mode", ["ampere_meter", "source_meter", "phase_meter", None, "",
                                      0, False])
    def test_a_given_mode_is_refused_naming_mode_and_the_driver(self, driver, mode):
        error = _refused({"driver": driver, "mode": mode})
        assert "'mode'" in error.message
        assert driver in error.message

    @pytest.mark.parametrize("mode", ["ampere_meter", "phase_meter"])
    def test_a_records_driver_with_modes_takes_one_of_them(self, mode):
        assert build_start_argv({"driver": RECORDS_MODES, "mode": mode}, ADDR) == [
            "--driver", RECORDS_MODES, "-m", mode, *OUT]

    @pytest.mark.parametrize("mode", ["source_meter", "PHASE_METER", None, ""])
    def test_a_records_driver_with_modes_refuses_another(self, mode):
        error = _refused({"driver": RECORDS_MODES, "mode": mode})
        assert "'mode'" in error.message


@pytest.mark.usefixtures("fake_drivers")
class TestSamplesPerPipeline:
    """``samples``: a samples driver's 1..100000 and default; a records driver's own range, only when given."""

    def test_a_samples_driver_defaults_to_100000(self):
        for params in ({}, PICOSCOPE, {"driver": SAMPLES_NO_MODES}):
            argv = build_start_argv(params, ADDR)
            assert argv[argv.index("-s"):argv.index("-s") + 2] == ["-s", "100000"]

    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_MODES, RECORDS_ANY])
    def test_absent_a_records_driver_gets_no_s(self, driver):
        assert "-s" not in build_start_argv({"driver": driver}, ADDR)

    @pytest.mark.parametrize("samples", [10, 11, 100, 101, 999, 1000])
    def test_a_records_driver_takes_one_within_its_range(self, samples):
        assert build_start_argv({"driver": RECORDS, "samples": samples}, ADDR) == [
            "--driver", RECORDS, "-s", str(samples), *OUT]

    @pytest.mark.parametrize("samples", [0, 1, 9, 1001, 100_000, 100_001, -10, 10.0, 25.5, True,
                                         False, None, "25", "", [25]])
    def test_a_records_driver_refuses_one_outside_its_range_or_not_an_integer(self, samples):
        error = _refused({"driver": RECORDS, "samples": samples})
        assert error.message == "'samples' must be an integer between 10 and 1000"

    @pytest.mark.parametrize("samples", [1, 100, 1000, 100_000])
    def test_a_records_driver_without_a_range_takes_1_to_100000(self, samples):
        assert build_start_argv({"driver": RECORDS_ANY, "samples": samples}, ADDR) == [
            "--driver", RECORDS_ANY, "-s", str(samples), *OUT]

    @pytest.mark.parametrize("samples", [0, 100_001, True, None, 50.0])
    def test_a_records_driver_without_a_range_refuses_outside_1_to_100000(self, samples):
        error = _refused({"driver": RECORDS_ANY, "samples": samples})
        assert error.message == "'samples' must be an integer between 1 and 100000"


@pytest.mark.usefixtures("fake_drivers")
class TestPpsPtpPerPipeline:
    """``pps_ptp``: a records driver timestamps its own lines and takes none (ADR 0021, 6)."""

    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_MODES, RECORDS_ANY])
    def test_absent_or_false_adds_nothing_for_a_records_driver(self, driver):
        expected = build_start_argv({"driver": driver}, ADDR)
        assert build_start_argv({"driver": driver, "pps_ptp": False}, ADDR) == expected
        assert "--no-pps-ptp" not in expected

    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_MODES, RECORDS_ANY])
    def test_true_is_refused_for_a_records_driver(self, driver):
        error = _refused({"driver": driver, "pps_ptp": True})
        assert "'pps_ptp'" in error.message
        assert driver in error.message

    @pytest.mark.parametrize("value", [None, 0, 1, "", "false", "true"])
    def test_a_value_that_is_not_a_boolean_is_refused_for_a_records_driver(self, value):
        error = _refused({"driver": RECORDS, "pps_ptp": value})
        assert error.message == "'pps_ptp' must be a boolean"

    def test_a_samples_driver_without_modes_keeps_the_samples_rules(self):
        assert build_start_argv({"driver": SAMPLES_NO_MODES, "pps_ptp": False}, ADDR) == [
            "--driver", SAMPLES_NO_MODES, "-s", "100000", "--no-pps-ptp", *OUT]
        assert build_start_argv({"driver": SAMPLES_NO_MODES, "pps_ptp": True}, ADDR) == [
            "--driver", SAMPLES_NO_MODES, "-s", "100000", *OUT]


@pytest.mark.usefixtures("fake_drivers")
class TestFormat:
    """``format``: absent or legacy adds nothing; rich for records drivers only (ADR 0021, 6)."""

    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_MODES, RECORDS_ANY])
    def test_rich_for_a_records_driver(self, driver):
        argv = build_start_argv({"driver": driver, "format": "rich"}, ADDR)
        assert argv[-4:] == ["--format", "rich", *OUT]
        assert argv.count("--format") == 1

    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_MODES, RECORDS_ANY])
    def test_legacy_adds_nothing_for_a_records_driver(self, driver):
        argv = build_start_argv({"driver": driver, "format": "legacy"}, ADDR)
        assert argv == build_start_argv({"driver": driver}, ADDR)
        assert "--format" not in argv and "legacy" not in argv

    @pytest.mark.parametrize("params", [{}, {"driver": "ppk2"}, PICOSCOPE,
                                        {"driver": SAMPLES_NO_MODES}],
                             ids=["default", "ppk2", "picoscope", "samples-no-modes"])
    def test_rich_is_refused_for_a_samples_driver(self, params):
        error = _refused({**params, "format": "rich"})
        assert "'format'" in error.message

    @pytest.mark.parametrize("params", [{}, PICOSCOPE, {"driver": RECORDS},
                                        {"driver": SAMPLES_NO_MODES}],
                             ids=["ppk2", "picoscope", "records", "samples-no-modes"])
    @pytest.mark.parametrize("value", ["RICH", "Legacy", "json", "csv", "", " rich", None, 1, 0,
                                       True, False, ["rich"]])
    def test_any_other_value_is_refused_for_every_driver(self, params, value):
        error = _refused({**params, "format": value})
        assert error.message == FORMAT_VALUES


class TestHoldStartFormat:
    """A start inside a power-only session: its driver writes legacy lines only (ADR 0021, 6)."""

    HOLD = HoldSettings(driver="ppk2", device=None, mode="ampere_meter", voltage=3300)
    PARAMS = {"time": 60, "samples": 10000, "pps_ptp": False, "debug": True, "verbose": True}

    def build(self, params):
        return build_hold_start_argv(params, self.HOLD, "FC637F17", ADDR)

    @pytest.mark.parametrize("extra", [{}, {"format": "legacy"}], ids=["absent", "legacy"])
    def test_absent_or_legacy_adds_nothing(self, extra):
        assert self.build({**self.PARAMS, **extra}) == [
            "-t", "60", "-s", "10000", "--no-pps-ptp", "-d", "-V", *OUT]
        assert self.build(extra) == ["-s", "100000", *OUT]

    def test_rich_is_refused(self):
        error = _refused({**self.PARAMS, "format": "rich"}, self.build)
        assert "'format'" in error.message

    @pytest.mark.parametrize("value", ["RICH", "json", "", None, 1, 0, False])
    def test_any_other_value_is_refused(self, value):
        error = _refused({"format": value}, self.build)
        assert error.message == FORMAT_VALUES


class TestPowerOnlyFormat:
    @pytest.mark.parametrize("value", ["legacy", "rich", "RICH", "", None, False])
    def test_a_format_is_refused(self, value):
        # A power-only session writes no line; each start inside it brings its own.
        error = _refused({"format": value}, build_power_only_argv)
        assert error.message == "'format' does not apply to power-only mode"

    @pytest.mark.usefixtures("fake_drivers")
    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_MODES])
    def test_a_records_driver_cannot_hold_dut_power(self, driver):
        error = _refused({"driver": driver}, build_power_only_argv)
        assert error.message == (f"power_only needs a driver that switches DUT power; "
                                 f"{driver} does not")


# --- The Adecwatts MV2's start (ADR 0021, 6) ------------------------------------
#
# Its configuration file is the node's: the service passes it from its
# environment (MONITORING_ADECWATTS_CONFIG), apart from the client's params,
# and an adecwatts start is refused without it (docs/service-protocol.md,
# "Selecting the driver" and "The Adecwatts MV2").
NODE_CONFIG = "/etc/monitoring/adecwatts.toml"
ADECWATTS = {"driver": "adecwatts"}
UNCONFIGURED = "MONITORING_ADECWATTS_CONFIG"


def _configured(config=NODE_CONFIG):
    """build_start_argv on a node whose Adecwatts configuration is ``config``."""
    return lambda params: build_start_argv(params, ADDR, {"adecwatts": config})


class TestAdecwattsStart:
    def test_the_example_of_the_protocol_document(self):
        assert build_start_argv({"driver": "adecwatts", "format": "rich",
                                 "channels": "m0.ch1,m1.ch1", "time": 60}, ADDR, {"adecwatts": NODE_CONFIG}) == [
            "--driver", "adecwatts", "-t", "60", "--format", "rich",
            "--driver-config", NODE_CONFIG, "--channels", "m0.ch1,m1.ch1", *OUT]

    def test_the_default_start(self):
        # No -m, -v, -s, --no-pps-ptp nor --format; the node's configuration, then the output.
        assert build_start_argv(ADECWATTS, ADDR, {"adecwatts": NODE_CONFIG}) == [
            "--driver", "adecwatts", "--driver-config", NODE_CONFIG, *OUT]

    def test_a_full_start_in_monitor_py_option_order(self):
        assert build_start_argv({"driver": "adecwatts", "device": "02001109", "time": 45,
                                 "samples": 25, "pps_ptp": False, "debug": True, "verbose": True,
                                 "format": "rich", "channels": "m0.ch1,m1.ch2"},
                                ADDR, {"adecwatts": NODE_CONFIG}) == [
            "--driver", "adecwatts", "--device", "02001109", "-t", "45", "-s", "25", "-d", "-V",
            "--format", "rich", "--driver-config", NODE_CONFIG,
            "--channels", "m0.ch1,m1.ch2", *OUT]

    def test_legacy_adds_no_format(self):
        assert build_start_argv({**ADECWATTS, "format": "legacy", "channels": "m1.ch1"}, ADDR,
                                {"adecwatts": NODE_CONFIG}) == [
            "--driver", "adecwatts", "--driver-config", NODE_CONFIG,
            "--channels", "m1.ch1", *OUT]

    @pytest.mark.parametrize("config", ["/srv/node 2/mv2 bench.toml", "adecwatts.toml"])
    def test_the_configuration_is_passed_on_as_one_argument(self, config):
        assert build_start_argv(ADECWATTS, ADDR, {"adecwatts": config}) == [
            "--driver", "adecwatts", "--driver-config", config, *OUT]

    @pytest.mark.parametrize("params", [
        ADECWATTS, {**ADECWATTS, "channels": "m0.ch1"}, {**ADECWATTS, "format": "rich"},
        {**ADECWATTS, "time": 10, "samples": 10},
        # A path in the params is no configuration (it is the node's).
        {**ADECWATTS, "adecwatts_config": NODE_CONFIG}, {**ADECWATTS, "config": NODE_CONFIG},
        {**ADECWATTS, "driver_config": NODE_CONFIG}, {**ADECWATTS, "config_path": NODE_CONFIG},
    ], ids=["default", "channels", "rich", "timed", "adecwatts_config-param", "config-param",
           "driver_config-param", "config_path-param"])
    def test_refused_on_a_node_without_its_configuration(self, params):
        for build in (lambda p: build_start_argv(p, ADDR), _configured(None)):
            error = _refused(params, build)
            assert UNCONFIGURED in error.message and "adecwatts" in error.message

    @pytest.mark.parametrize("params", [
        {**ADECWATTS, "adecwatts_config": "/tmp/client.toml"},
        {**ADECWATTS, "config": "/tmp/client.toml"},
        {**ADECWATTS, "driver_config": "/tmp/client.toml"},
        {**ADECWATTS, "config_path": "/tmp/client.toml"},
    ], ids=["adecwatts_config", "config", "driver_config", "config_path"])
    def test_a_path_in_the_params_never_reaches_the_argv(self, params):
        argv = build_start_argv(params, ADDR, {"adecwatts": NODE_CONFIG})
        assert argv == ["--driver", "adecwatts", "--driver-config", NODE_CONFIG, *OUT]

    @pytest.mark.parametrize("channels", [
        "m0.ch1", "m0.ch1,m1.ch2", " m0.ch1 , m1.ch2 ", "m12.ch10", "m0.ch1,m1.ch1,m2.ch6",
    ])
    def test_channel_ids_are_passed_on_as_given(self, channels):
        argv = build_start_argv({**ADECWATTS, "channels": channels}, ADDR, {"adecwatts": NODE_CONFIG})
        assert argv == ["--driver", "adecwatts", "--driver-config", NODE_CONFIG,
                        "--channels", channels, *OUT]

    @pytest.mark.parametrize("fmt", [{}, {"format": "rich"}, {"format": "legacy"}],
                             ids=["no-format", "rich", "legacy"])
    @pytest.mark.parametrize("channels", [
        ["m0.ch1"], 1, 1.5, True, {"m0": 1}, "", " ", "m1", "m1.ch", "m1.ch2,", ",m1.ch2",
        "m1.ch2,,m1.ch3", "--foo", "m1.ch2;rm", "M1.CH2", "m1.ch2 m1.ch3", "m.ch2", "m1.c2",
        "x1.ch2", "m1.ch-2",
        # An id behind a dash would reach monitor.py's argv as an option.
        "-m1.ch2", " -m1.ch2", "m0.ch1,-m1.ch2", "m0.ch1, --m1.ch2",
        # Spaces around the ids only, never a comma left without one.
        "m1.ch2, ", " ,m1.ch2",
    ])
    def test_channels_that_are_not_a_list_of_ids_are_refused(self, fmt, channels):
        error = _refused({**ADECWATTS, **fmt, "channels": channels}, _configured())
        assert "'channels'" in error.message
        assert UNCONFIGURED not in error.message

    @pytest.mark.parametrize("params", [{}, {"driver": "ppk2"}, PICOSCOPE],
                             ids=["default", "ppk2", "picoscope"])
    @pytest.mark.parametrize("channels", ["m0.ch1", "", None], ids=["ids", "empty", "null"])
    @pytest.mark.parametrize("config", [None, NODE_CONFIG], ids=["unconfigured", "configured"])
    def test_channels_are_refused_for_another_driver(self, params, channels, config):
        error = _refused({**params, "channels": channels}, _configured(config))
        assert error.message == (f"'channels' does not apply to driver "
                                 f"{params.get('driver', 'ppk2')}: it has no channel selection")

    @pytest.mark.usefixtures("fake_drivers")
    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_ANY])
    def test_channels_are_refused_for_another_records_driver(self, driver):
        error = _refused({"driver": driver, "channels": "m0.ch1"}, _configured())
        assert error.message == (f"'channels' does not apply to driver {driver}: "
                                 "it has no channel selection")

    @pytest.mark.usefixtures("fake_drivers")
    @pytest.mark.parametrize("driver", [RECORDS, RECORDS_ANY])
    def test_another_records_driver_gets_no_configuration(self, driver):
        assert build_start_argv({"driver": driver}, ADDR, {"adecwatts": NODE_CONFIG}) == ["--driver", driver, *OUT]

    @pytest.mark.parametrize("config", [None, NODE_CONFIG, ""], ids=["none", "configured", "empty"])
    def test_the_ppk2_and_picoscope_argv_are_unchanged(self, config):
        build = _configured(config)
        assert build({}) == ["-m", "ampere_meter", "-v", "5000", "-s", "100000", *OUT]
        assert build(TestSamplesDriversUnchanged.PPK2_FULL) == [
            "--device", "FC637F17", "-t", "30", "-m", "source_meter", "-v", "3300",
            "-s", "1000", "--no-pps-ptp", "-d", "-V", *OUT]
        assert build(PICOSCOPE) == [
            "--driver", "picoscope", "-m", "ampere_meter", "-s", "100000",
            "--pico-range-mv", "1000", "--pico-shunt-ohm", "0.025", "--pico-gain", "12", *OUT]
        assert build(TestSamplesDriversUnchanged.PICO_FULL) == [
            "--driver", "picoscope", "--device", "13033/0024", "-t", "20", "-m", "ampere_meter",
            "-s", "1000", "--no-pps-ptp", "-d", "--pico-range-mv", "5000",
            "--pico-shunt-ohm", "1", "--pico-gain", "1.5", *OUT]

    @pytest.mark.parametrize(("params", "named"), [
        ({"mode": "ampere_meter"}, "'mode'"), ({"mode": None}, "'mode'"),
        ({"voltage": 3300}, "'voltage'"), ({"voltage": None}, "'voltage'"),
        ({"pps_ptp": True}, "'pps_ptp'"),
        ({"pico_range_mv": 1000}, "'pico_range_mv' applies to driver picoscope only"),
        ({"pico_shunt_ohm": 0.025}, "'pico_shunt_ohm' applies to driver picoscope only"),
        ({"pico_gain": 12}, "'pico_gain' applies to driver picoscope only"),
    ])
    def test_what_the_mv2_has_not_is_refused(self, params, named):
        error = _refused({**ADECWATTS, **params}, _configured())
        assert named in error.message

    @pytest.mark.parametrize("samples", [0, 101, 100_000, -1, 10.0, True, None, "10", ""])
    def test_samples_outside_1_to_100_are_refused(self, samples):
        error = _refused({**ADECWATTS, "samples": samples}, _configured())
        assert error.message == "'samples' must be an integer between 1 and 100"

    @pytest.mark.parametrize("samples", [1, 100])
    def test_samples_from_1_to_100(self, samples):
        assert build_start_argv({**ADECWATTS, "samples": samples}, ADDR, {"adecwatts": NODE_CONFIG}) == [
            "--driver", "adecwatts", "-s", str(samples), "--driver-config", NODE_CONFIG, *OUT]

    def test_pps_ptp_false_adds_nothing(self):
        assert build_start_argv({**ADECWATTS, "pps_ptp": False}, ADDR, {"adecwatts": NODE_CONFIG}) == \
            build_start_argv(ADECWATTS, ADDR, {"adecwatts": NODE_CONFIG})


class TestChannelsOutsideAStart:
    HOLD = HoldSettings(driver="ppk2", device=None, mode="ampere_meter", voltage=3300)

    @pytest.mark.parametrize("channels", ["m0.ch1", "", None], ids=["ids", "empty", "null"])
    def test_a_start_inside_a_power_only_session_refuses_channels(self, channels):
        error = _refused({"time": 10, "channels": channels},
                         lambda p: build_hold_start_argv(p, self.HOLD, "FC637F17", ADDR))
        assert "'channels'" in error.message

    @pytest.mark.parametrize("channels", ["m0.ch1", "", None], ids=["ids", "empty", "null"])
    def test_power_only_refuses_channels(self, channels):
        error = _refused({"channels": channels}, build_power_only_argv)
        assert error.message == "'channels' does not apply to power-only mode"

    def test_power_only_refuses_the_mv2(self):
        # It switches no DUT power (ADR 0021, 2).
        error = _refused(ADECWATTS, build_power_only_argv)
        assert error.message == "power_only needs a driver that switches DUT power; adecwatts does not"



@pytest.fixture
def configurable_records(monkeypatch):
    """Two future records drivers, independent of the production driver names."""
    for name in ("alpha", "beta"):
        monkeypatch.setitem(registry.DRIVERS, name, registry.DriverEntry(
            adapter=f"tests.{name}_never_loaded", package=name, extra=None, pipeline="records"))
        monkeypatch.setitem(CAPABILITIES, name, DriverCapabilities(
            3, (), None, False, config_file=True, channel_selection=True))


@pytest.mark.usefixtures("configurable_records")
class TestDriverConfigurationMapping:
    PATHS = {"alpha": "/srv/first node/alpha.toml", "beta": "/srv/second/beta.toml"}

    @pytest.mark.parametrize(("config_file", "channel_selection"), [
        (False, False), (True, False), (False, True), (True, True),
    ])
    def test_each_capability_decides_its_own_argv(self, monkeypatch, config_file, channel_selection):
        monkeypatch.setitem(CAPABILITIES, "alpha", dataclasses.replace(
            CAPABILITIES["alpha"], config_file=config_file, channel_selection=channel_selection))
        params = {"driver": "alpha", "format": "rich"}
        if channel_selection:
            params["channels"] = " m0.ch1 , m12.ch10 "
        expected = ["--driver", "alpha", "--format", "rich"]
        if config_file:
            expected += ["--driver-config", "/srv/first node/alpha.toml"]
        if channel_selection:
            expected += ["--channels", " m0.ch1 , m12.ch10 "]
        paths = dict(self.PATHS)
        given = dict(params)
        assert build_start_argv(params, ADDR, paths) == [*expected, *OUT]
        assert paths == self.PATHS
        assert params == given

    @pytest.mark.parametrize(("driver", "path"), [
        ("alpha", "/srv/first node/alpha.toml"), ("beta", "/srv/second/beta.toml"),
    ])
    @pytest.mark.parametrize("client_key", ["config", "adecwatts_config", "driver_config",
                                          "config_path", "driver_configs"])
    def test_each_driver_uses_only_its_nodes_path(self, driver, path, client_key):
        params = {"driver": driver, client_key: "/tmp/client.toml"}
        assert build_start_argv(params, ADDR, self.PATHS) == [
            "--driver", driver, "--driver-config", path, *OUT]

    @pytest.mark.parametrize(("driver", "paths", "variable", "other"), [
        ("alpha", None, "MONITORING_ALPHA_CONFIG", "MONITORING_BETA_CONFIG"),
        ("alpha", {}, "MONITORING_ALPHA_CONFIG", "MONITORING_BETA_CONFIG"),
        ("alpha", {"beta": "b.toml"}, "MONITORING_ALPHA_CONFIG", "MONITORING_BETA_CONFIG"),
        ("alpha", {"adecwatts": "mv2.toml"}, "MONITORING_ALPHA_CONFIG",
         "MONITORING_ADECWATTS_CONFIG"),
        ("alpha", {"alpha": "", "beta": "b.toml"}, "MONITORING_ALPHA_CONFIG", "MONITORING_BETA_CONFIG"),
        ("beta", {"alpha": "a.toml"}, "MONITORING_BETA_CONFIG", "MONITORING_ALPHA_CONFIG"),
        ("beta", {"alpha": "a.toml", "beta": ""}, "MONITORING_BETA_CONFIG", "MONITORING_ALPHA_CONFIG"),
    ])
    def test_unconfigured_never_borrows_another_entry_or_client_path(self, driver, paths, variable,
                                                                   other):
        params = {"driver": driver, "config_path": "client.toml", "driver_config": "client.toml"}
        error = _refused(params, lambda p: build_start_argv(p, ADDR, paths))
        assert variable in error.message
        assert other not in error.message

    def test_missing_configuration_is_checked_before_invalid_channels(self):
        error = _refused({"driver": "alpha", "channels": "--bad"},
                         lambda p: build_start_argv(p, ADDR, {"beta": "b.toml"}))
        assert "MONITORING_ALPHA_CONFIG" in error.message
        assert "'channels'" not in error.message

    def test_a_supported_null_selection_is_omitted(self):
        assert build_start_argv({"driver": "alpha", "channels": None}, ADDR, self.PATHS) == [
            "--driver", "alpha", "--driver-config", "/srv/first node/alpha.toml", *OUT]

    @pytest.mark.parametrize("channels", [None, "", "m0.ch1"])
    def test_selection_without_its_capability_is_refused_even_when_null(self, monkeypatch,
                                                                      channels):
        monkeypatch.setitem(CAPABILITIES, "alpha", dataclasses.replace(
            CAPABILITIES["alpha"], channel_selection=False))
        error = _refused({"driver": "alpha", "channels": channels},
                         lambda p: build_start_argv(p, ADDR, self.PATHS))
        assert error.message == ("'channels' does not apply to driver alpha: "
                                 "it has no channel selection")

    @pytest.mark.parametrize("channels", ["", " ", ["m0.ch1"], True, 1, "m0.ch1,", "m0.ch1,,m1.ch2",
                                          "m0.ch1,--bad", "m0.ch1;rm", "m1.ch-2"])
    def test_another_driver_uses_the_same_channel_grammar(self, channels):
        error = _refused({"driver": "alpha", "channels": channels},
                         lambda p: build_start_argv(p, ADDR, self.PATHS))
        assert "'channels'" in error.message
        assert "MONITORING_ALPHA_CONFIG" not in error.message

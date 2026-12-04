"""MCP39F's public rate, configuration and service boundaries (P5, ADR 0023).

ADR 0024 A1: a run's -s (the service's ``samples``) is 1..50 for every run and
picks the chip's accumulation interval N; without it a run is at N=0, one result
per cycle of 50 Hz mains, 50 per second (the nominal rate).
"""

import pytest

import limits
import monitor
from drivers.base import DEFAULT_OUTPUT_FORMAT, OUTPUT_FORMATS, DeviceSettings, DriverCapabilities
from drivers.errors import DriverConfigurationError
from drivers.registry import DRIVERS, DriverEntry, load_driver, pipeline_of
from mcp39f.averaging import ROWS_PER_S_MAX, check_rows_per_s
from mcp39f.errors import UsageError
from mcp39f.measure import FORMATS
from service.protocol import CAPABILITIES, CommandError, build_power_only_argv, build_start_argv

EXPECTED = DriverCapabilities(
    sample_rate_hz=50, modes=(), source_voltage_mv=None, dut_power_control=False,
    samples_range=(1, 50), config_file=True, channel_selection=True,
)
OUT = ["--output-addr", "127.0.0.1:9017"]
# ADR 0024 A1: every -s of 1..50 is accepted, its bounds and the edges of the N
# ranges it picks from (1-3 -> 4, 4-6 -> 3, 7-12 -> 2, 13-25 -> 1, 26-50 -> 0).
ACCEPTED_RATES = [1, 3, 4, 6, 7, 12, 13, 25, 26, 49, 50]


def test_the_fourth_entry_is_opt_in_and_uses_records():
    assert list(DRIVERS) == ["ppk2", "picoscope", "adecwatts", "mcp39f"]
    assert DRIVERS["mcp39f"] == DriverEntry(
        adapter="drivers.mcp39f_adapter", package="mcp39f", extra="mcp39f", pipeline="records",
    )
    assert pipeline_of("mcp39f") == "records"
    assert load_driver("mcp39f").name == "mcp39f"
    assert load_driver("mcp39f").capabilities == EXPECTED
    assert CAPABILITIES["mcp39f"] == EXPECTED


def test_the_bound_matches_the_driver_without_inventing_a_finer_grid():
    assert limits.MCP39F_SAMPLES_MAX == ROWS_PER_S_MAX == 50
    for value in ACCEPTED_RATES:
        check_rows_per_s(value)
    for value in (0, 51):
        with pytest.raises(UsageError):
            check_rows_per_s(value)
    assert tuple(OUTPUT_FORMATS) == tuple(FORMATS) == ("legacy", "rich")
    assert DEFAULT_OUTPUT_FORMAT == "legacy"


def test_the_nominal_rate_is_one_result_per_line_cycle_and_the_service_follows_the_adapter():
    """ADR 0024 A1: without -s a run is at N=0, a result per 50 Hz cycle; the service's
    table (what it checks a start against) states the adapter's own capabilities."""
    capabilities = load_driver("mcp39f").capabilities
    assert (capabilities.sample_rate_hz, capabilities.samples_range) == (50, (1, 50))
    assert CAPABILITIES["mcp39f"] == capabilities
    assert (CAPABILITIES["mcp39f"].sample_rate_hz, CAPABILITIES["mcp39f"].samples_range) == (
        50, (1, 50))


@pytest.mark.parametrize("rate", [None, *ACCEPTED_RATES])
def test_cli_uses_the_neutral_settings_and_preserves_an_omitted_rate(rate):
    argv = ["--driver", "mcp39f", "--driver-config", "/etc/mcp meter.toml",
            "--channels", "m0.ch2", "--format", "rich"]
    if rate is not None:
        argv += ["-s", str(rate)]
    config = monitor.process_arguments(argv)
    assert config.ppsptp is False
    assert monitor.device_settings(config, load_driver("mcp39f")) == DeviceSettings(
        config_path="/etc/mcp meter.toml", channels="m0.ch2", output_format="rich", rows_per_s=rate,
    )


@pytest.mark.parametrize("extra,reason", [
    ([], "--driver-config is required with --driver mcp39f"),
    (["--driver-config", ""], "--driver-config is required with --driver mcp39f"),
    (["--driver-config", "ok", "-s", "51"],
     "the -s (rows per second) value must be between 1 and 50, got 51"),
    (["--driver-config", "ok", "-m", "ampere_meter"],
     "-m ampere_meter is not supported (supported modes: none)"),
    (["--driver-config", "ok", "-v", "3300"],
     "-v does not apply: the driver does not supply the DUT"),
    (["--driver-config", "ok", "--power-only"],
     "--power-only needs a driver that switches DUT power"),
    (["--driver-config", "ok", "--hold"],
     "--hold needs a driver that switches DUT power"),
    (["--driver-config", "ok", "--pico-gain", "1"],
     "--pico-gain applies to --driver picoscope only"),
])
def test_cli_refuses_unsupported_settings_without_detection(monkeypatch, extra, reason):
    driver = load_driver("mcp39f")
    calls = []
    monkeypatch.setattr(type(driver), "detect", lambda *args: calls.append(args))
    with pytest.raises(DriverConfigurationError) as caught:
        config = monitor.process_arguments(["--driver", "mcp39f", *extra])
        monitor.device_settings(config, driver)
    assert caught.value.code == "invalid_configuration"
    assert caught.value.driver == "mcp39f"
    assert caught.value.message == reason
    assert calls == []


@pytest.mark.parametrize("rate", [None, *ACCEPTED_RATES])
def test_service_uses_only_the_selected_drivers_node_path(rate):
    params = {"driver": "mcp39f", "format": "rich", "channels": "m0.ch2,m0.ch1",
              "driver_config": "client.toml", "config": "client.toml"}
    expected = ["--driver", "mcp39f"]
    if rate is not None:
        params["samples"] = rate
        expected += ["-s", str(rate)]
    expected += ["--format", "rich", "--driver-config", "/etc/mcp meter.toml",
                 "--channels", "m0.ch2,m0.ch1", *OUT]
    configs = {"adecwatts": "/etc/mv2.toml", "mcp39f": "/etc/mcp meter.toml"}
    assert build_start_argv(params, ("127.0.0.1", 9017), configs) == expected
    assert configs == {"adecwatts": "/etc/mv2.toml", "mcp39f": "/etc/mcp meter.toml"}


@pytest.mark.parametrize("configs", [None, {}, {"adecwatts": "/etc/mv2.toml"},
                                     {"adecwatts": "/etc/mv2.toml", "mcp39f": ""}])
def test_an_unconfigured_mcp39f_never_borrows_the_mv2_or_client_path(configs):
    params = {"driver": "mcp39f", "config": "/client/mcp.toml"}
    with pytest.raises(CommandError) as caught:
        build_start_argv(params, ("127.0.0.1", 9017), configs)
    assert caught.value.code == "invalid_params"
    assert caught.value.message == (
        "driver mcp39f is not configured on this node: MONITORING_MCP39F_CONFIG is unset"
    )
    assert params == {"driver": "mcp39f", "config": "/client/mcp.toml"}


@pytest.mark.parametrize("field,value", [
    ("samples", 0), ("samples", 51), ("samples", True), ("samples", 1.0), ("samples", 50.0),
    ("samples", "50"), ("samples", None),
    ("mode", "ampere_meter"), ("voltage", 3300), ("pps_ptp", True),
    ("channels", ""), ("channels", "m0"), ("pico_gain", 1),
])
def test_service_refuses_parameters_it_cannot_honor(field, value):
    params = {"driver": "mcp39f", field: value}
    with pytest.raises(CommandError) as caught:
        build_start_argv(params, ("127.0.0.1", 9017), {"mcp39f": "/etc/mcp.toml"})
    assert caught.value.code == "invalid_params"
    reasons = {
        "samples": "'samples' must be an integer between 1 and 50",
        "mode": "'mode' does not apply to driver mcp39f: it has no measurement modes",
        "voltage": "'voltage' does not apply to driver mcp39f: it does not supply the DUT",
        "pps_ptp": "'pps_ptp' does not apply to driver mcp39f: it timestamps its own lines",
        "channels": "'channels' must list channel ids m<module id>.ch<index>, "
                    'comma-separated (e.g. "m0.ch1,m1.ch2")',
        "pico_gain": "'pico_gain' applies to driver picoscope only",
    }
    assert caught.value.message == reasons[field]
    assert params == {"driver": "mcp39f", field: value}


def test_mcp39f_cannot_start_a_power_hold():
    with pytest.raises(CommandError) as caught:
        build_power_only_argv({"driver": "mcp39f"})
    assert caught.value.code == "invalid_params"
    assert "does not" in caught.value.message
    assert caught.value.message == (
        "power_only needs a driver that switches DUT power; mcp39f does not"
    )

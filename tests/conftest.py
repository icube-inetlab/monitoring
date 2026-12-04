"""Shared pytest configuration.

Tests are organized in opt-in tiers:

* default       : pure-software tests, run anywhere (no PPK2, no GPIO, no Docker).
* ``ppk2``      : require a PPK2 connected over USB; enabled with ``--run-ppk2``.
* ``picoscope`` : require Pico's ps2000a SDK (picosdk and libps2000a), and for most
                  tests a PicoScope 2000A MSO over USB; enabled with
                  ``--run-picoscope``.
* ``adecwatts`` : require an Adecwatts MV2 over USB and ``ADECWATTS_TEST_CONFIG``
                  (the TOML of that MV2); enabled with ``--run-adecwatts``.
* ``mcp39f``   : require an MCP39F meter over USB and ``MCP39F_TEST_CONFIG``
                  (the TOML of that meter); enabled with ``--run-mcp39f``.
* ``rpi4``      : require a CM4 (or CM5) on an IO board with PPS/PTP
                  synchronization; enabled with ``--run-rpi4``.
* ``install``   : require a Docker daemon; builds an image that runs install.sh
                  (environment-setup smoke test); enabled with ``--run-install``.
* ``docker``    : build and test the application Docker image (the service) on the
                  dedicated bench (a CM4 (or CM5) on an IO board + PPK2 + DUT in
                  source mode + Docker); enabled with ``--run-docker``.

Opt-in tiers are skipped by default so the suite stays green on a plain
development machine or CI runner.
"""

import pytest

# Maps a marker name to the command-line flag that enables it.
_OPT_IN_MARKERS = {
    "ppk2": "--run-ppk2",
    "picoscope": "--run-picoscope",
    "adecwatts": "--run-adecwatts",
    "mcp39f": "--run-mcp39f",
    "rpi4": "--run-rpi4",
    "install": "--run-install",
    "docker": "--run-docker",
}


def pytest_addoption(parser):
    parser.addoption(
        "--run-ppk2",
        action="store_true",
        default=False,
        help="run tests that require a PPK2 device connected over USB",
    )
    parser.addoption(
        "--run-picoscope",
        action="store_true",
        default=False,
        help="run tests that require Pico's ps2000a SDK and a PicoScope MSO over USB",
    )
    parser.addoption(
        "--run-adecwatts",
        action="store_true",
        default=False,
        help="run tests that require an Adecwatts MV2 over USB (and ADECWATTS_TEST_CONFIG)",
    )
    parser.addoption(
        "--run-mcp39f",
        action="store_true",
        default=False,
        help="run tests that require an MCP39F meter over USB (and MCP39F_TEST_CONFIG)",
    )
    parser.addoption(
        "--run-rpi4",
        action="store_true",
        default=False,
        help="run tests that require a CM4 (or CM5) on an IO board with PPS/PTP setup",
    )
    parser.addoption(
        "--run-install",
        action="store_true",
        default=False,
        help="run the install.sh test that requires Docker (builds the install image)",
    )
    parser.addoption(
        "--run-docker",
        action="store_true",
        default=False,
        help="build and test the application Docker image; bench only "
             "(a CM4 (or CM5) on an IO board + PPK2 + DUT in source mode + Docker)",
    )


def pytest_collection_modifyitems(config, items):
    for marker, flag in _OPT_IN_MARKERS.items():
        if config.getoption(flag):
            continue
        skip = pytest.mark.skip(reason=f"needs {flag} (opt-in tier '{marker}')")
        for item in items:
            # Markers only, never item.keywords: those also contain the node
            # names, and the driver suites live in directories called ppk2,
            # picoscope_mso, adecwatts and mcp39f.
            if item.get_closest_marker(marker) is not None:
                item.add_marker(skip)

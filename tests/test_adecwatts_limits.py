"""Monitoring's statements of the MV2's rates and formats held equal to the driver's (ADR 0021).

The driver (the ``adecwatts`` submodule) decides how many frames the MV2 sends
per second and how many rows per second ``-s`` may ask for. Monitoring states
them again where it cannot ask the driver: ``limits.ADECWATTS_SAMPLES_MAX``
(the ``-s`` bound ``monitor.py`` and the service's protocol check before any
driver loads; the service imports no adapter) and the adapter's declared
sample rate. A pin bump that changes the driver's values must fail here, not
in a run. The service's restated capabilities are held equal to the
adapter's by ``tests/test_protocol.py::TestCapabilities``.

The driver also decides the line formats it writes (``adecwatts.measure.FORMATS``).
Monitoring states them again in ``drivers.base.OUTPUT_FORMATS`` and
``DEFAULT_OUTPUT_FORMAT``, which back ``monitor.py --format``, the service's
``format`` param and ``service/client_example.py --format`` without loading
the driver: the same formats in the same order, ``--format {legacy,rich}``,
``legacy`` the default (ADR 0021, 1 and 3; README).

Needs the driver importable, as ``tests/test_adecwatts_adapter.py`` does.
"""

import pytest

import limits
from adecwatts.averaging import ROWS_PER_S_MAX, check_rows_per_s
from adecwatts.errors import UsageError
from adecwatts.measure import FORMATS
from adecwatts.protocol.constants import FRAMES_PER_S
from drivers import adecwatts_adapter
from drivers.base import DEFAULT_OUTPUT_FORMAT, OUTPUT_FORMATS
from drivers.registry import load_driver


def test_the_samples_bound_is_the_drivers_rows_per_second_bound():
    assert limits.ADECWATTS_SAMPLES_MAX == ROWS_PER_S_MAX


def test_the_adapters_rate_is_the_drivers_frame_rate():
    assert adecwatts_adapter.SAMPLE_RATE_HZ == FRAMES_PER_S
    assert load_driver("adecwatts").capabilities.sample_rate_hz == FRAMES_PER_S


def test_the_samples_range_is_what_the_driver_accepts():
    # An -s monitor.py lets through reaches the driver's own check
    # (adecwatts.averaging.check_rows_per_s): both ends pass, one beyond
    # either end is refused there too.
    low, high = load_driver("adecwatts").capabilities.samples_range
    assert (low, high) == (1, limits.ADECWATTS_SAMPLES_MAX)
    check_rows_per_s(low)
    check_rows_per_s(high)
    for outside in (low - 1, high + 1):
        with pytest.raises(UsageError):
            check_rows_per_s(outside)


def test_the_line_formats_are_the_drivers_in_its_order():
    # Same values, same order: the order is what --help and the service's
    # refusal list.
    assert tuple(OUTPUT_FORMATS) == tuple(FORMATS)
    # ADR 0021, 3: --format {legacy,rich}.
    assert tuple(OUTPUT_FORMATS) == ("legacy", "rich")


def test_the_default_line_format_is_legacy_one_the_driver_writes():
    # ADR 0021, 1: "--format legacy (the default)".
    assert DEFAULT_OUTPUT_FORMAT == "legacy"
    assert DEFAULT_OUTPUT_FORMAT in OUTPUT_FORMATS
    assert DEFAULT_OUTPUT_FORMAT in FORMATS

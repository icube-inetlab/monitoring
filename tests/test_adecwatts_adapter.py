"""The Adecwatts MV2 adapter (drivers/adecwatts_adapter.py, ADR 0021, 5), its registration and its runs.

Hardware-free in the default tier. The port is a pty standing in for the MV2's
USB serial port (its CP2102):

* in-process, the test plays the device on the pty's master end with frames
  cut from the driver's real captures (``adecwatts/tests/data``). It keeps the
  slave open, as the driver's replay tool does, so the tty outlives each of the
  adapter's opens: an exclusive mode left set by a run would refuse the next
  open. Every in-process test ends by checking that nothing was ever written to
  the port.
* end to end, ``monitor.py`` runs in a child process against
  ``python -m adecwatts.tools.pty_replay``, the driver's replay tool. Every
  child is bounded.

The TOML files are written here from adecwatts/docs/configuration.md, never
with the driver's test helpers, and nothing below reads a constant of the
adapter: the expected values are the ADR's and the driver documents'. The one
exception is the port-lost marker (``TestPortLostMarker``): the object itself
is the interface between the reader and the collector.

The ``adecwatts`` tier (``--run-adecwatts``, ``ADECWATTS_TEST_CONFIG``) runs
``monitor.py`` on the real MV2: ``--check`` and a short rich run, read only.
"""

import enum
import errno
import itertools
import json
import multiprocessing
import os
import pickle
import re
import select
import signal
import stat
import subprocess
import sys
import threading
import time
import tomllib
import tty
import xml.etree.ElementTree as ET
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest

import drivers
import monitor
from adecwatts.errors import PortError, PortLostError, PortNotFoundError
from adecwatts.transport import Chunk, SerialPort
from data_collector.records import data_collector_records
from drivers.adecwatts_adapter import DRIVER, PORT_LOST, Marker
from drivers.base import DeviceInfo, DeviceSettings, DriverCapabilities
from drivers.errors import (
    DeviceInitError,
    DeviceNotFoundError,
    DriverConfigurationError,
    MonitoringDriverError,
)
from drivers.registry import DRIVERS, DriverEntry, load_driver, pipeline_of
from service.protocol import CAPABILITIES

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "adecwatts" / "tests" / "data"
# Master + one 6I (2 blocks, 125-byte frames), 40 frames, ids 2130..2169
# (adecwatts/tests/data/README.md).
T21 = DATA / "t2.1_head40.bin"
# Master + three 6I (4 blocks, 221-byte frames), 190 frames.
K3 = DATA / "bench_k3_lag_20690.bin"
SYNC = b"\xfe\xfd\xfc\xfb"  # adecwatts/docs/protocol.md
MASTER_SN = "02001109"
SIX_I_SNS = ("04001121", "04001122", "04001123")

# What ADR 0021, 2 has the MV2 declare.
MV2_CAPABILITIES = DriverCapabilities(sample_rate_hz=100, modes=(), source_voltage_mv=None,
                                      dut_power_control=False, samples_range=(1, 100),
                                      config_file=True, channel_selection=True)

LEGACY_LINE = re.compile(r"\d{10}\.\d{6} ; -?\d+\.\d{4}")


def frames_of(capture: Path, size: int) -> list[bytes]:
    """The frames of a clean capture (no garbage), each starting with the sync pattern."""
    data = capture.read_bytes()
    assert len(data) % size == 0, capture
    frames = [data[i:i + size] for i in range(0, len(data), size)]
    assert all(frame.startswith(SYNC) for frame in frames), capture
    return frames


T21_FRAMES = frames_of(T21, 125)
assert len(T21_FRAMES) == 40


# --------------------------------------------------------------------------- configuration


def device_toml(port, *, name: str = "bench", sn: str = MASTER_SN, blocks: int = 2) -> str:
    """One ``[[device]]``: the master (m0.ch1 enabled, m0.ch2 disabled), then ``blocks - 1``
    6I modules in ascending serial number, each with m<b>.ch1 and m<b>.ch2 enabled."""
    lines = ["[[device]]", f"name = {json.dumps(name)}", f"serial_number = {json.dumps(sn)}",
             f"port = {json.dumps(str(port))}", "",
             "  [[device.module]]", "  id = 0", f"  serial_number = {json.dumps(sn)}",
             '  kind = "master-tri"', "  channels = [",
             '    { index = 1, name = "monitor A (master)", phase = 1 },',
             '    { index = 2, name = "monitor B (master)", phase = 1, enabled = false },',
             "  ]"]
    for block in range(1, blocks):
        lines += ["", "  [[device.module]]", f"  id = {block}",
                  f"  serial_number = {json.dumps(SIX_I_SNS[block - 1])}", '  kind = "6I"',
                  "  channels = [",
                  f'    {{ index = 1, name = "monitor A (6I {block})" }},',
                  f'    {{ index = 2, name = "monitor B (6I {block})" }},',
                  "  ]"]
    return "\n".join(lines) + "\n"


def write_config(directory: Path, *devices: str, filename: str = "mv2.toml") -> Path:
    path = directory / filename
    path.write_text("\n".join(devices), encoding="utf-8")
    return path


def settings(config, fmt: str = "rich", channels: str | None = None,
             rows: int | None = None) -> DeviceSettings:
    """What monitor.py opens a records driver with (ADR 0021, 3)."""
    return DeviceSettings(config_path=None if config is None else str(config),
                          output_format=fmt, channels=channels, rows_per_s=rows)


def info(port, sn: str = MASTER_SN) -> DeviceInfo:
    return DeviceInfo(driver="adecwatts", model="MV2", serial=sn, location=str(port))


def records(lines: list[str]) -> list[dict]:
    return [json.loads(line) for line in lines]


def t_of(line: str) -> float:
    """A line's time: a rich record's ``t``, or the legacy line's first field."""
    return json.loads(line)["t"] if line.startswith("{") else float(line.split(" ; ")[0])


# How far a time may be from the realtime of the stamp it comes from: the
# microsecond truncation of ``t`` and the jitter of reading the two clocks
# together; far below the 0.3 s and 0.5 s delays the timing tests insert.
STAMP_TOLERANCE_S = 1e-3


def realtime_of(t_mono_ns: int) -> float:
    """The epoch time, in seconds, of a host monotonic stamp (a chunk's ``t_mono_ns``)."""
    # Read realtime then monotonic: the closest pair gives the clocks' offset.
    offset = max(time.time_ns() - time.monotonic_ns() for _ in range(5))
    return (t_mono_ns + offset) / 1e9


# --------------------------------------------------------------------------- the pty


class FakePort:
    """A pty standing in for the MV2's port, reached through ``link`` (as /dev/serial/by-id/...).

    The test plays the device on the master end and keeps the slave open, as
    pty_replay does. ``written()`` returns what the other end wrote to the port.
    """

    def __init__(self, link: Path) -> None:
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)  # no echo: anything read on the master was written by a reader
        os.set_blocking(self.master, False)
        self.tty = os.ttyname(self.slave)
        link.symlink_to(self.tty)
        self.path = str(link)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._written = b""
        self.open = True

    def write(self, data: bytes) -> None:
        """Write ``data`` now, whole."""
        view = memoryview(data)
        deadline = time.monotonic() + 5
        while view:
            try:
                view = view[os.write(self.master, view):]
            except BlockingIOError:
                assert time.monotonic() < deadline, "the pty stayed full"
                time.sleep(0.002)

    def play(self, frames: list[bytes], interval: float = 0.01, loop: bool = True) -> None:
        """Write one frame per ``interval`` in a thread, as the MV2 streams, until pause()."""
        self.pause()
        self._stop = threading.Event()

        def run() -> None:
            while not self._stop.is_set():
                for frame in frames:
                    if self._stop.wait(interval):
                        return
                    self.write(frame)
                if not loop:
                    return

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    def pause(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(10)
            assert not self._thread.is_alive()
            self._thread = None

    def playing(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait_played(self) -> None:
        """Wait for a play(loop=False) to have written every frame."""
        assert self._thread is not None
        self._thread.join(10)
        assert not self._thread.is_alive()
        self._thread = None

    def written(self) -> bytes:
        """Every byte written to the port so far (read from the master end)."""
        while self.open:
            try:
                data = os.read(self.master, 65536)
            except BlockingIOError:
                break
            if not data:
                break
            self._written += data
        return self._written

    def unplug(self) -> None:
        """The device goes away: the master end closes, and with it the port."""
        self.pause()
        self.written()
        self.open = False
        os.close(self.master)
        os.close(self.slave)

    def close(self) -> None:
        if self.open:
            self.unplug()


@contextmanager
def held_by_another_process(path: str):
    """Another process holds the port as an exclusive reader does (flock and TIOCEXCL),
    until the block ends; it then clears the exclusive mode and exits."""
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, os, sys, termios\n"
         "fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOCTTY)\n"
         "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
         "fcntl.ioctl(fd, termios.TIOCEXCL)\n"
         "print('held', flush=True)\n"
         "sys.stdin.read()\n"
         "fcntl.ioctl(fd, termios.TIOCNXCL)\n", path],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert select.select([holder.stdout], [], [], 10)[0], "the holder never held the port"
        assert holder.stdout.readline() == "held\n"
        yield
    finally:
        holder.stdin.close()
        holder.wait(10)
        holder.stdout.close()


def fds_on(path: str) -> int:
    """How many of this process's file descriptors are open on ``path``."""
    count = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}") == path:
                count += 1
        except OSError:
            pass  # the listing's own descriptor, closed meanwhile
    return count


# Root opens a tty in exclusive mode anyway (CAP_SYS_ADMIN; CI may run as
# root), so the exclusive mode is only observable as another user.
OBSERVES_EXCLUSIVE_MODE = os.geteuid() != 0


def exclusive(tty_path: str) -> bool:
    """Whether the tty is in exclusive mode (TIOCEXCL): a plain open, with no flock, gets EBUSY."""
    try:
        fd = os.open(tty_path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as error:
        assert error.errno == errno.EBUSY, error
        return True
    os.close(fd)
    return False


@pytest.fixture
def port(tmp_path):
    fake = FakePort(tmp_path / "mv2-port")
    yield fake
    written = fake.written()
    fake.close()
    # ADR 0021, 5 and adecwatts/docs/architecture.md: the port is only ever read.
    assert written == b"", f"the adapter wrote {written[:40]!r} to the port"


@pytest.fixture
def devices():
    """The devices a test opens, released at its end whatever happened."""
    opened = []
    yield opened
    for device in opened:
        try:
            device.close()
        except Exception:  # noqa: BLE001 - teardown of a port possibly gone
            pass


def open_on(port: FakePort, tmp_path: Path, devices: list, *, fmt: str = "rich",
            channels: str | None = None, rows: int | None = None, blocks: int = 2):
    """Open the device of a one-device configuration naming ``port``, the port playing T21."""
    config = write_config(tmp_path, device_toml(port.path, blocks=blocks))
    port.play(T21_FRAMES)
    device = DRIVER.open(info(port.path), settings(config, fmt, channels, rows))
    devices.append(device)
    return device


def refused(error_class, function, *args):
    with pytest.raises(MonitoringDriverError) as caught:
        function(*args)
    assert type(caught.value) is error_class, caught.value
    assert caught.value.driver == "adecwatts"
    return caught.value


def read_data(device, limit_s: float = 5.0):
    """The first chunk that carries bytes (the port playing)."""
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        chunk = device.read()
        if chunk.data:
            return chunk
    raise AssertionError("no byte came from the port")


def read_until_silent(device, limit_s: float = 5.0) -> list:
    """Read chunks until the first empty one after some data (that empty one included).

    For frames written at once, the port paused: a playing port never falls silent.
    """
    chunks = []
    deadline = time.monotonic() + limit_s
    while time.monotonic() < deadline:
        chunk = device.read()
        chunks.append(chunk)
        if chunk.data == b"" and any(c.data for c in chunks):
            return chunks
    raise AssertionError("the port never fell silent")


# --------------------------------------------------------------------------- registration


class TestRegistration:
    def test_the_registry_entry_is_a_records_driver_after_the_other_two(self):
        assert DRIVERS["adecwatts"] == DriverEntry(adapter="drivers.adecwatts_adapter",
                                                   package="adecwatts", extra="adecwatts",
                                                   pipeline="records")
        assert list(DRIVERS) == ["ppk2", "picoscope", "adecwatts", "mcp39f"]
        assert pipeline_of("adecwatts") == "records"

    def test_load_driver_returns_the_adapter_driver(self):
        assert load_driver("adecwatts") is DRIVER
        assert DRIVER.name == "adecwatts"

    def test_its_capabilities_and_the_service_restating_them(self):
        assert DRIVER.capabilities == MV2_CAPABILITIES
        assert CAPABILITIES["adecwatts"] == MV2_CAPABILITIES

    def test_its_submodule_and_its_extra(self):
        # ADR 0021, 7: the submodule, the extra, the driver's suite collected
        # here, ruff leaving it to its own repository.
        text = (REPO / ".gitmodules").read_text()
        section = text.split('[submodule "adecwatts"]', 1)[1].split("[submodule", 1)[0]
        keys = dict(line.strip().split(" = ", 1) for line in section.splitlines() if " = " in line)
        assert keys == {"path": "adecwatts", "url": "../adecwatts-api-python.git"}
        with open(REPO / "pyproject.toml", "rb") as file:
            project = tomllib.load(file)
        assert project["project"]["optional-dependencies"]["adecwatts"] == ["pyserial>=3.5"]
        assert "adecwatts/tests" in project["tool"]["pytest"]["ini_options"]["testpaths"]
        assert "adecwatts" in project["tool"]["ruff"]["extend-exclude"]
        markers = project["tool"]["pytest"]["ini_options"]["markers"]
        assert [m for m in markers if m.startswith("adecwatts:")], markers


class TestListDriversInstallStates:
    """--list-drivers with the real ``adecwatts`` entry in each install state (as S8's PicoScope).

    The adapter and the driver package are imported anew, then the originals
    restored. The PPK2 adapter is imported first, so hiding pyserial only
    reaches the adecwatts driver; the picoscope line depends on this host.
    """

    @staticmethod
    def _reimported(name):
        return name == "drivers.adecwatts_adapter" or name.partition(".")[0] == "adecwatts"

    @pytest.fixture(autouse=True)
    def _fresh_import(self, monkeypatch):
        load_driver("ppk2")
        if hasattr(drivers, "adecwatts_adapter"):
            monkeypatch.setattr(drivers, "adecwatts_adapter", drivers.adecwatts_adapter)
        for name in [name for name in sys.modules if self._reimported(name)]:
            monkeypatch.delitem(sys.modules, name)
        yield
        for name in [name for name in sys.modules if self._reimported(name)]:
            del sys.modules[name]

    @staticmethod
    def _adecwatts_lines(capsys):
        monitor.main(["--list-drivers"])
        out, err = capsys.readouterr()
        assert err == ""
        lines = out.splitlines()
        heads = [i for i, line in enumerate(lines) if not line.startswith("  ")]
        assert [lines[i].split(":")[0] for i in heads] == [
            "ppk2 (default)", "picoscope", "adecwatts", "mcp39f"]
        assert lines[0] == "ppk2 (default): usable"
        return lines[heads[2]:heads[3]]

    def test_without_the_submodule(self, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "adecwatts", None)
        assert self._adecwatts_lines(capsys) == [
            "adecwatts: not usable: error[driver_not_installed]: adecwatts: driver package "
            "'adecwatts' is missing or not checked out",
            "  hint: git submodule update --init adecwatts",
        ]

    def test_without_pyserial(self, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "serial", None)
        assert self._adecwatts_lines(capsys) == [
            "adecwatts: not usable: error[driver_dependency_missing]: adecwatts: Python module "
            "'serial' is missing",
            "  hint: uv sync --extra adecwatts (plus the extras already in use, e.g. --extra cm4)",
        ]

    def test_with_both(self, capsys):
        assert self._adecwatts_lines(capsys) == ["adecwatts: usable"]
        assert load_driver("adecwatts").capabilities == MV2_CAPABILITIES


# --------------------------------------------------------------------------- detection


class TestDetect:
    def test_every_device_whose_port_exists_in_configuration_order(self, tmp_path, port):
        # The configuration's order is none of its sort keys' (serial number,
        # port, name) nor their reverse.
        usb7, acm0 = tmp_path / "ttyUSB7", tmp_path / "ttyACM0"
        usb7.write_bytes(b"")
        acm0.write_bytes(b"")
        # A by-id link left behind by an unplugged unit: its port does not exist.
        unplugged = tmp_path / "unplugged"
        unplugged.symlink_to(tmp_path / "no-such-tty")
        config = write_config(
            tmp_path,
            device_toml(usb7, name="zeta", sn="02001130"),
            device_toml(tmp_path / "gone", name="lab", sn="02001110"),
            device_toml(port.path, name="alpha", sn="02001109"),
            device_toml(unplugged, name="desk", sn="02001140"),
            device_toml(acm0, name="mid", sn="02001120"))
        assert DRIVER.detect(settings(config)) == [
            DeviceInfo(driver="adecwatts", model="MV2", serial="02001130", location=str(usb7)),
            DeviceInfo(driver="adecwatts", model="MV2", serial="02001109", location=port.path),
            DeviceInfo(driver="adecwatts", model="MV2", serial="02001120", location=str(acm0)),
        ]

    def test_none_when_no_port_exists(self, tmp_path):
        config = write_config(tmp_path, device_toml(tmp_path / "gone"),
                              device_toml(tmp_path / "gone-too", name="lab", sn="02001110"))
        assert DRIVER.detect(settings(config)) == []

    def test_a_missing_file(self, tmp_path):
        missing = tmp_path / "none.toml"
        error = refused(DriverConfigurationError, DRIVER.detect, settings(missing))
        assert error.code == "invalid_configuration"
        assert str(missing) in str(error)

    def test_a_file_that_is_not_toml(self, tmp_path):
        config = tmp_path / "mv2.toml"
        config.write_text('[[device]]\nname = "bench"\nserial_number = \n')
        error = refused(DriverConfigurationError, DRIVER.detect, settings(config))
        assert error.code == "invalid_configuration"
        # A syntax error reports tomllib's line (adecwatts/docs/configuration.md).
        assert "mv2.toml" in str(error) and "line 3" in str(error)

    def test_a_broken_rule_names_its_location(self, tmp_path):
        text = device_toml(tmp_path / "gone").replace('{ index = 1, name = "monitor A (6I 1)" }',
                                                      '{ index = 7, name = "monitor A (6I 1)" }')
        config = write_config(tmp_path, text)
        error = refused(DriverConfigurationError, DRIVER.detect, settings(config))
        assert error.code == "invalid_configuration"
        assert "mv2.toml" in str(error)
        assert "device[0].module[1].channels[0].index" in str(error) and "7" in str(error)

    def test_no_configuration(self):
        error = refused(DriverConfigurationError, DRIVER.detect, settings(None))
        assert error.code == "invalid_configuration"


# --------------------------------------------------------------------------- open


# Selections the configuration or the format refuses (adecwatts/docs/configuration.md,
# "Selection"; -s is 1..100): (format, channels, rows_per_s).
REFUSED_SELECTIONS = {
    "unknown-id": ("rich", "m9.ch1", None),
    "disabled": ("rich", "m0.ch2", None),
    "duplicate": ("rich", "m1.ch1,m1.ch1", None),
    "malformed": ("rich", "m1", None),
    "given-empty": ("rich", "", None),
    "legacy-several-enabled": ("legacy", None, None),
    "legacy-two-given": ("legacy", "m0.ch1,m1.ch1", None),
    "rows-0": ("rich", None, 0),
    "rows-101": ("rich", None, 101),
}


class TestOpen:
    def test_opens_the_device_its_info_names(self, tmp_path, port, devices):
        config = write_config(tmp_path, device_toml(tmp_path / "gone", name="lab", sn="02001110"),
                              device_toml(port.path, name="bench", sn="02001109"))
        port.play(T21_FRAMES)
        device = DRIVER.open(info(port.path, "02001109"), settings(config))
        devices.append(device)
        with device.reader_session():
            read_data(device)
        # And the other one is the other device: its port is missing.
        error = refused(DeviceNotFoundError, DRIVER.open, info(tmp_path / "gone", "02001110"),
                        settings(config))
        assert error.code == "device_not_found"

    def test_the_serial_picks_the_device_and_its_port_the_configurations(self, tmp_path, port,
                                                                          devices):
        # A location that names no port (stale, or another unit's): the
        # configuration's port of the unit with that serial number is opened.
        config = write_config(tmp_path, device_toml(tmp_path / "gone", name="lab", sn="02001110"),
                              device_toml(port.path, name="bench", sn="02001109"))
        port.play(T21_FRAMES)
        device = DRIVER.open(DeviceInfo(driver="adecwatts", model="MV2", serial="02001109",
                                        location=str(tmp_path / "gone")), settings(config))
        devices.append(device)
        with device.reader_session():
            read_data(device)

    @pytest.mark.parametrize(("fmt", "channels", "plain"), [
        ("rich", None, True), ("rich", "m1.ch1", True), ("legacy", "m1.ch1", False),
    ])
    def test_plain_lines_for_rich_only(self, tmp_path, port, devices, fmt, channels, plain):
        device = open_on(port, tmp_path, devices, fmt=fmt, channels=channels)
        assert device.plain_lines is plain

    @pytest.mark.parametrize("rows", [1, 100])
    def test_the_rows_per_second_bounds_are_accepted(self, tmp_path, port, devices, rows):
        device = open_on(port, tmp_path, devices, rows=rows)
        assert device.plain_lines is True

    @pytest.mark.parametrize(("fmt", "channels", "rows"), REFUSED_SELECTIONS.values(),
                             ids=REFUSED_SELECTIONS.keys())
    def test_a_refused_selection_with_its_port_missing(self, tmp_path, fmt, channels, rows):
        # Checked before the port: the error is the selection's, not the port's.
        config = write_config(tmp_path, device_toml(tmp_path / "gone"))
        error = refused(DriverConfigurationError, DRIVER.open, info(tmp_path / "gone"),
                        settings(config, fmt, channels, rows))
        assert error.code == "invalid_configuration"

    @pytest.mark.parametrize(("fmt", "channels", "rows"), REFUSED_SELECTIONS.values(),
                             ids=REFUSED_SELECTIONS.keys())
    def test_a_refused_selection_never_opens_the_port(self, tmp_path, port, devices, fmt,
                                                      channels, rows):
        config = write_config(tmp_path, device_toml(port.path))
        port.play(T21_FRAMES)
        before = fds_on(port.tty)
        error = refused(DriverConfigurationError, DRIVER.open, info(port.path),
                        settings(config, fmt, channels, rows))
        assert error.code == "invalid_configuration"
        assert fds_on(port.tty) == before
        # The port is free: the next run opens it.
        devices.append(DRIVER.open(info(port.path), settings(config)))
        # The control of fds_on(): an open device holds one descriptor on the port.
        assert fds_on(port.tty) == before + 1

    def test_a_missing_port(self, tmp_path):
        gone = tmp_path / "gone"
        config = write_config(tmp_path, device_toml(gone))
        error = refused(DeviceNotFoundError, DRIVER.open, info(gone), settings(config))
        assert error.code == "device_not_found"
        assert str(gone) in str(error)
        # adecwatts/docs/troubleshooting.md: use the by-id path, map it with the
        # same path in Docker.
        assert "by-id" in error.hint and "Docker" in error.hint, error.hint
        # The driver's own report of that port, as monitoring renders it
        # (drivers/errors.py): the model, then the port and the reason, the
        # hint apart, never inside the message.
        with pytest.raises(PortNotFoundError) as driver_error:
            SerialPort(str(gone))
        assert driver_error.value.detail and driver_error.value.hint
        assert (error.driver, error.model) == ("adecwatts", "MV2")
        assert str(error) == f"adecwatts/MV2: {gone}: {driver_error.value.detail}"
        assert error.hint == driver_error.value.hint

    @pytest.mark.parametrize("where", ["regular-file", "directory"])
    def test_a_port_failure_without_a_hint_has_none(self, tmp_path, where):
        # A path that is no serial device: the driver gives no hint, so the
        # error carries None, not "" (the CLI prints a hint line unless None).
        path = tmp_path / "not-a-port"
        if where == "directory":
            path.mkdir()
        else:
            path.write_bytes(b"")
        config = write_config(tmp_path, device_toml(path))
        with pytest.raises(PortError) as driver_error:
            SerialPort(str(path))
        # The control: a port error of no kind of its own, without a hint.
        assert (type(driver_error.value), driver_error.value.hint) == (PortError, "")
        assert driver_error.value.detail
        error = refused(DeviceInitError, DRIVER.open, info(path), settings(config))
        assert error.code == "device_init_failed"
        assert error.hint is None
        assert (error.driver, error.model) == ("adecwatts", "MV2")
        assert str(error) == f"adecwatts/MV2: {path}: {driver_error.value.detail}"

    def test_no_format_given_is_legacy(self, tmp_path, port, devices):
        # Settings naming no line format get the default one, legacy (ADR
        # 0021, 1: "--format legacy (the default)").
        config = write_config(tmp_path, device_toml(port.path))
        port.play(T21_FRAMES)
        # Legacy takes one channel: the configuration's three enabled ones are
        # refused, before the port...
        error = refused(DriverConfigurationError, DRIVER.open, info(port.path),
                        DeviceSettings(config_path=str(config)))
        assert error.code == "invalid_configuration"
        # ...which rich takes (the control).
        rich = DRIVER.open(info(port.path), DeviceSettings(config_path=str(config),
                                                           output_format="rich"))
        devices.append(rich)
        assert rich.plain_lines is True
        rich.close()
        # One channel: legacy lines, one per value (adecwatts/docs/output-formats.md).
        device = DRIVER.open(info(port.path), DeviceSettings(config_path=str(config),
                                                             channels="m1.ch1"))
        devices.append(device)
        assert device.plain_lines is False
        lines, final = run_lines(device, T21_FRAMES, port)
        assert len(lines + final) >= 30
        assert all(LEGACY_LINE.fullmatch(line) for line in lines + final), (lines + final)[:3]

    def test_a_port_without_permission(self, tmp_path, port, monkeypatch):
        config = write_config(tmp_path, device_toml(port.path))
        port.play(T21_FRAMES)
        before = fds_on(port.tty)
        mode = stat.S_IMODE(os.stat(port.tty).st_mode)
        os.chmod(port.tty, 0)
        if os.geteuid() == 0:
            # Root opens a mode-000 node (CI may run as root): refuse it here as
            # the kernel refuses any other user.
            real_open = os.open

            def refusing(path, *args, **kwargs):
                if os.path.realpath(path) == port.tty:
                    raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)
                return real_open(path, *args, **kwargs)

            monkeypatch.setattr(os, "open", refusing)
        try:
            error = refused(DeviceInitError, DRIVER.open, info(port.path), settings(config))
        finally:
            monkeypatch.undo()
            os.chmod(port.tty, mode)
        assert error.code == "device_init_failed"
        assert port.path in str(error)
        assert "dialout" in error.hint and "Docker" in error.hint
        assert fds_on(port.tty) == before

    def test_a_port_this_process_holds(self, tmp_path, port, devices):
        first = open_on(port, tmp_path, devices)
        held = fds_on(port.tty)
        error = refused(DeviceInitError, DRIVER.open, info(port.path),
                        settings(tmp_path / "mv2.toml"))
        assert error.code == "device_init_failed"
        assert "fuser" in error.hint
        assert fds_on(port.tty) == held  # the refused open left no descriptor behind
        first.close()
        devices.append(DRIVER.open(info(port.path), settings(tmp_path / "mv2.toml")))

    def test_a_port_another_process_holds(self, tmp_path, port, devices):
        config = write_config(tmp_path, device_toml(port.path))
        port.play(T21_FRAMES)
        before = fds_on(port.tty)
        with held_by_another_process(port.tty):
            error = refused(DeviceInitError, DRIVER.open, info(port.path), settings(config))
            assert fds_on(port.tty) == before
        assert error.code == "device_init_failed"
        assert "fuser" in error.hint
        devices.append(DRIVER.open(info(port.path), settings(config)))  # released: it opens

    def test_no_frame_then_the_port_is_free_again(self, tmp_path, port, devices):
        config = write_config(tmp_path, device_toml(port.path))
        before = fds_on(port.tty)
        error = refused(DeviceInitError, DRIVER.open, info(port.path), settings(config))
        assert error.code == "device_init_failed"
        assert fds_on(port.tty) == before
        port.play(T21_FRAMES)
        devices.append(DRIVER.open(info(port.path), settings(config)))

    def test_another_block_count_then_the_port_is_free_again(self, tmp_path, port, devices):
        # Three blocks declared, two streamed.
        three = write_config(tmp_path, device_toml(port.path, blocks=3), filename="three.toml")
        port.play(T21_FRAMES)
        before = fds_on(port.tty)
        error = refused(DeviceInitError, DRIVER.open, info(port.path), settings(three))
        assert error.code == "device_init_failed"
        assert "2 blocks" in str(error) and "declares 3" in str(error)
        assert "RJ" in error.hint
        assert fds_on(port.tty) == before
        two = write_config(tmp_path, device_toml(port.path, blocks=2))
        devices.append(DRIVER.open(info(port.path), settings(two)))


# --------------------------------------------------------------------------- parent side


class TestParentSide:
    def test_the_fake_port_sees_a_write(self, tmp_path):
        # The control of the "nothing written" check every in-process test ends with.
        fake = FakePort(tmp_path / "mv2-port")
        try:
            fd = os.open(fake.path, os.O_WRONLY | os.O_NOCTTY)
            try:
                os.write(fd, b"\x01written")
            finally:
                os.close(fd)
            deadline = time.monotonic() + 5
            while fake.written() != b"\x01written":
                assert time.monotonic() < deadline, fake.written()
                time.sleep(0.01)
        finally:
            fake.close()

    def test_power_and_start_touch_nothing(self, tmp_path, port, devices):
        device = open_on(port, tmp_path, devices)
        held = fds_on(port.tty)
        device.power_on()
        device.start()
        device.power_off()
        assert port.written() == b""
        assert fds_on(port.tty) == held
        with device.reader_session():
            read_data(device)

    def test_stop_releases_the_port_for_the_next_run(self, tmp_path, port, devices):
        # The pty's master and slave stay open here: the tty outlives the run.
        device = open_on(port, tmp_path, devices)
        with device.reader_session():
            read_data(device)
        held = fds_on(port.tty)
        if OBSERVES_EXCLUSIVE_MODE:
            assert exclusive(port.tty)  # the control of exclusive()
        device.stop()
        assert fds_on(port.tty) == held - 1
        if OBSERVES_EXCLUSIVE_MODE:
            assert not exclusive(port.tty)  # its exclusive mode cleared with it
        nxt = DRIVER.open(info(port.path), settings(tmp_path / "mv2.toml"))
        devices.append(nxt)
        device.close()  # harmless after stop, and leaves the next run's port alone
        assert fds_on(port.tty) == held
        if OBSERVES_EXCLUSIVE_MODE:
            assert exclusive(port.tty)  # still the next run's alone
        with nxt.reader_session():
            read_data(nxt)

    def test_close_releases_the_port(self, tmp_path, port, devices):
        device = open_on(port, tmp_path, devices)
        held = fds_on(port.tty)
        device.close()
        assert fds_on(port.tty) == held - 1
        if OBSERVES_EXCLUSIVE_MODE:
            assert not exclusive(port.tty)
        devices.append(DRIVER.open(info(port.path), settings(tmp_path / "mv2.toml")))


# --------------------------------------------------------------------------- reader side


class TestReaderSide:
    def test_the_session_drops_what_was_buffered_before_it(self, tmp_path, port, devices):
        config = write_config(tmp_path, device_toml(port.path))
        port.play(T21_FRAMES[:10], loop=False)  # the probe reads some of them
        device = DRIVER.open(info(port.path), settings(config))
        devices.append(device)
        port.wait_played()
        port.write(b"".join(T21_FRAMES[10:20]))  # written between the open and the run
        time.sleep(0.05)
        with device.reader_session():
            port.write(b"".join(T21_FRAMES[20:40]))
            chunks = read_until_silent(device)
        lines = [line for chunk in chunks for line in device.lines(chunk)] + device.final_lines()
        summary = records(lines)[-1]
        assert summary["record"] == "summary"
        assert summary["frames"]["accepted"] == 20

    def test_a_read_returns_a_stamped_chunk_or_an_empty_one_when_silent(self, tmp_path, port,
                                                                        devices):
        device = open_on(port, tmp_path, devices)
        port.pause()
        with device.reader_session():
            port.write(T21_FRAMES[0])
            data = b""
            while len(data) < len(T21_FRAMES[0]):
                before = time.monotonic_ns()
                chunk = device.read()
                after = time.monotonic_ns()
                assert before <= chunk.t_mono_ns <= after
                assert chunk.data, "a read with a frame waiting returned no byte"
                data += chunk.data
            assert data == T21_FRAMES[0]
            before = time.monotonic_ns()
            silent = device.read()
            after = time.monotonic_ns()
        assert silent.data == b""
        assert before <= silent.t_mono_ns <= after
        # The port's 0.1 s timeout, within the contract's 0.5 s (ADR 0021, 2).
        assert 0.08e9 <= after - before < 0.5e9

    def test_a_chunk_is_stamped_when_its_read_returns(self, tmp_path, port, devices):
        # The stamp dates the run and every frame (ADR 0021, 5): it is taken
        # when the read returns (adecwatts/docs/output-formats.md,
        # "Timestamps"), never when the read began to wait, which would date
        # the frames early by that wait.
        device = open_on(port, tmp_path, devices)
        port.pause()
        written = []

        def write_the_frame():
            written.append(time.monotonic_ns())
            port.write(T21_FRAMES[0])

        with device.reader_session():
            # Silent: the read ends on the port's 0.1 s timeout, its stamp too.
            before = time.monotonic_ns()
            silent = device.read()
            # A frame written 50 ms into a read: the chunk bringing it is
            # stamped after it was written.
            writer = threading.Timer(0.05, write_the_frame)
            started = time.monotonic_ns()
            writer.start()
            chunk = read_data(device)
            writer.join(10)
        assert silent.data == b""
        assert silent.t_mono_ns >= before + 80_000_000
        assert len(written) == 1, "the frame was never written"
        assert chunk.data == T21_FRAMES[0][:len(chunk.data)]
        assert started < written[0] <= chunk.t_mono_ns

    @pytest.mark.parametrize(("kind", "hint", "expected_hint"), [
        (PortLostError, "", None),
        (PortNotFoundError, "replug the MV2", "replug the MV2"),
    ], ids=["lost-without-hint", "vanished"])
    def test_a_port_failure_while_reading_is_a_device_init_error(self, tmp_path, port, devices,
                                                                 monkeypatch, kind, hint,
                                                                 expected_hint):
        # ADR 0021, 5: a port lost while reading raises the DeviceInitError,
        # whatever the driver calls the failure: a vanished port too, which
        # at open is a DeviceNotFoundError. Its message and hint as at open.
        device = open_on(port, tmp_path, devices)
        failure = kind(port.path, "read failed: gone", hint)

        def failing_read(self):
            raise failure

        marker, errors = None, []
        with pytest.raises(MonitoringDriverError) as at_the_end:
            with device.reader_session():
                read_data(device)
                monkeypatch.setattr(SerialPort, "read", failing_read)
                marker = device.read()
                try:
                    device.read()
                except MonitoringDriverError as error:
                    errors.append(error)
        assert marker is PORT_LOST
        assert len(errors) == 1
        error = errors[0]
        assert at_the_end.value is error
        assert type(error) is DeviceInitError
        assert (error.code, error.driver, error.model) == ("device_init_failed", "adecwatts", "MV2")
        assert str(error) == f"adecwatts/MV2: {port.path}: read failed: gone"
        assert error.hint == expected_hint

    def _until_lost(self, device):
        """Read until the read that does not return a chunk; that item and the chunks before it."""
        chunks = []
        for _ in range(200):
            item = device.read()
            if not hasattr(item, "data"):
                return item, chunks
            chunks.append(item)
        raise AssertionError("no read reported the lost port")

    @pytest.mark.parametrize("fmt", ["rich", "legacy"])
    def test_a_lost_port_is_reported_once_then_raised(self, tmp_path, port, devices, fmt):
        device = open_on(port, tmp_path, devices, fmt=fmt,
                         channels=None if fmt == "rich" else "m1.ch1")
        marker = read_error = None
        with pytest.raises(DeviceInitError) as caught:
            with device.reader_session():
                chunks = [read_data(device)]
                port.pause()
                port.write(b"".join(T21_FRAMES[:20]))
                chunks += read_until_silent(device)
                port.unplug()
                marker, more = self._until_lost(device)
                chunks += more
                try:
                    device.read()
                except DeviceInitError as error:
                    read_error = error
                    raise  # as out of the reader's loop
        assert marker is not None and read_error is not None, "the read after the marker returned"
        assert caught.value is read_error
        assert caught.value.code == "device_init_failed"
        # The marker and the chunks cross the reader -> collector queue.
        assert pickle.loads(pickle.dumps(marker)) == marker
        lines = [line for chunk in chunks for line in device.lines(pickle.loads(pickle.dumps(chunk)))]
        lines += device.lines(pickle.loads(pickle.dumps(marker)))
        assert device.final_lines() == []
        if fmt == "rich":
            recs = records(lines)
            assert recs[0]["record"] == "run"
            assert [r["record"] for r in recs].count("summary") == 1
            assert recs[-1]["record"] == "summary" and recs[-1]["end_reason"] == "port_lost"
            assert recs[-1]["frames"]["accepted"] >= 20
        else:
            assert len(lines) >= 15 and all(LEGACY_LINE.fullmatch(line) for line in lines), lines[-3:]

    def test_a_lost_port_raises_at_the_session_end_if_the_reads_stop_there(self, tmp_path, port,
                                                                           devices):
        device = open_on(port, tmp_path, devices)
        marker = None
        with pytest.raises(DeviceInitError) as caught:
            with device.reader_session():
                read_data(device)
                port.unplug()
                marker, _ = self._until_lost(device)
        assert marker is not None, "a read raised instead of returning the marker"
        assert caught.value.code == "device_init_failed"
        # The marker is the collector's first item (its chunks never reached
        # it): no chunk dates the run, so the call does (ADR 0021, 5).
        time.sleep(0.3)
        call = time.time()
        recs = records(device.lines(marker))
        assert [r["record"] for r in recs] == ["run", "summary"]
        assert call - 2e-6 <= recs[0]["t"] <= time.time()
        assert recs[-1]["end_reason"] == "port_lost"
        assert device.final_lines() == []

    def test_chunks_pickle(self, tmp_path, port, devices):
        device = open_on(port, tmp_path, devices)
        with device.reader_session():
            chunks = [read_data(device)]
            port.pause()
            port.write(T21_FRAMES[0])
            chunks += read_until_silent(device)
        assert chunks[-1].data == b""
        for chunk in chunks:
            assert pickle.loads(pickle.dumps(chunk)) == chunk


class ListQueue:
    """What the collector's get() returns, in order; an empty one fails the test (a real one blocks)."""

    def __init__(self, items: list) -> None:
        self.items = list(items)

    def get(self):
        assert self.items, "get() on an empty queue: the collector would wait forever"
        return self.items.pop(0)


class TestPortLostMarker:
    """The reader's port-lost marker (ADR 0021, 2 and 5): ``PORT_LOST``, a ``Marker`` Enum member.

    A read returns it once, then raises; through the reader's queue (a fork
    context's, which pickles) it reaches the collector as itself, and only it
    ends the output with ``end_reason`` ``port_lost``: a string equal to its
    value is neither the marker nor a chunk.
    """

    @staticmethod
    def _lose_the_port(port: FakePort, device) -> tuple[list, object]:
        """In the reader session: read the playing port, then 20 frames, then unplug it.

        Returns the chunks read and the first item read that is not a chunk.
        """
        chunks = [read_data(device)]
        port.pause()
        port.write(b"".join(T21_FRAMES[:20]))
        chunks += read_until_silent(device)
        port.unplug()
        for _ in range(200):
            item = device.read()
            if not isinstance(item, Chunk):
                return chunks, item
            chunks.append(item)
        raise AssertionError("no read reported the lost port")

    def test_an_enum_member_that_pickles_to_itself(self):
        assert isinstance(PORT_LOST, enum.Enum)
        assert PORT_LOST is Marker.PORT_LOST
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
            assert pickle.loads(pickle.dumps(PORT_LOST, protocol)) is PORT_LOST

    def test_a_read_returns_it_once_then_raises(self, tmp_path, port, devices):
        device = open_on(port, tmp_path, devices)
        chunks, item, errors = [], None, []
        # The session's end may raise the error again: the reads are the point here.
        with suppress(DeviceInitError), device.reader_session():
            chunks, item = self._lose_the_port(port, device)
            for _ in range(2):
                with pytest.raises(DeviceInitError) as caught:
                    device.read()
                errors.append(caught.value)
        assert item is PORT_LOST
        assert len(chunks) >= 2 and all(isinstance(chunk, Chunk) for chunk in chunks)
        assert sum(len(chunk.data) for chunk in chunks) >= 20 * len(T21_FRAMES[0])
        assert [(error.code, error.driver) for error in errors] == [("device_init_failed", "adecwatts")] * 2

    def test_through_a_fork_queue_it_is_itself_and_ends_the_output_once(self, tmp_path, port,
                                                                       devices):
        device = open_on(port, tmp_path, devices)
        chunks, item = [], None
        with suppress(DeviceInitError), device.reader_session():
            chunks, item = self._lose_the_port(port, device)
        assert item is PORT_LOST
        # Another process queues the reads as the reader does, each with its
        # time (reader/reader.py), on the queue monitor.py uses (a fork context's).
        context = multiprocessing.get_context("fork")
        queue = context.Queue()
        queued = [(chunk, 1_718_450_000.0 + n) for n, chunk in enumerate([*chunks, item])]

        def reader() -> None:
            for entry in queued:
                queue.put(entry)

        sender = context.Process(target=reader)
        sender.start()
        sender.join(10)
        assert sender.exitcode == 0
        queue.put(None)  # monitor.py's sentinel, once the reader has ended

        taken = []

        class Taking:
            def get(self):
                entry = queue.get(timeout=10)
                taken.append(entry)
                return entry

        out = tmp_path / "out.ndjson"
        data_collector_records(str(out), None, device, Taking())
        queue.close()
        queue.join_thread()

        assert taken[-1] is None
        assert [entry[0] for entry in taken[:-2]] == chunks
        assert taken[-2][0] is PORT_LOST
        assert [entry[0] is PORT_LOST for entry in taken[:-1]].count(True) == 1
        content = out.read_bytes().decode()  # read_text() would hide a "\r"
        assert content.endswith("}\n") and " \n" not in content and "\r" not in content
        recs = records(content.splitlines())
        kinds = [r["record"] for r in recs]
        assert kinds[0] == "run" and kinds.count("run") == 1
        assert kinds[-1] == "summary" and kinds.count("summary") == 1
        assert recs[-1]["end_reason"] == "port_lost"
        assert recs[-1]["frames"]["accepted"] >= 20

    def test_a_port_lost_mid_stream_loses_no_value_held_back(self, tmp_path, port, devices):
        # Unplugged mid-stream, with no silence before: the last frame waits
        # for a next sync and the last half-cycles for their 6I values
        # (adecwatts/docs/output-formats.md, "Half-cycles"), so the marker
        # ends the run with values still held. They are out with it: every
        # row the summary counts is in the output, and every value of every
        # accepted frame is emitted, stale or suppressed ("Accounting
        # invariants").
        device = open_on(port, tmp_path, devices)
        port.pause()
        size = 20 * len(T21_FRAMES[0])
        chunks, item = [], None
        with suppress(DeviceInitError), device.reader_session():
            port.write(b"".join(T21_FRAMES[:20]))
            deadline = time.monotonic() + 5
            while sum(len(chunk.data) for chunk in chunks) < size:
                assert time.monotonic() < deadline, "the 20 frames were never read"
                chunks.append(device.read())
                assert chunks[-1].data, "the port fell silent before the 20 frames were read"
            port.unplug()
            for _ in range(200):
                item = device.read()
                if not isinstance(item, Chunk):
                    break
                chunks.append(item)
        assert item is PORT_LOST
        queued = [(chunk, 1_718_450_000.0 + n) for n, chunk in enumerate([*chunks, item])]
        out = tmp_path / "out.ndjson"
        data_collector_records(str(out), None, device, ListQueue([*queued, None]))
        recs = records(out.read_text().splitlines())
        run, summary = recs[0], recs[-1]
        assert (run["record"], summary["record"], summary["end_reason"]) == ("run", "summary",
                                                                            "port_lost")
        assert (summary["frames"]["accepted"], summary["port_silences"]) == (20, 0)
        values = [r for r in recs if r["record"] == "measurement"]
        assert values and len(values) == summary["rows"]
        counted = summary["values"]
        assert (counted["emitted"] + counted["stale"] + sum(counted["suppressed"].values())
                == 20 * len(run["series"]))

    def test_a_string_equal_to_its_value_is_not_the_marker(self, tmp_path, port, devices):
        device = open_on(port, tmp_path, devices)
        port.pause()
        lookalike = pickle.loads(pickle.dumps(str(PORT_LOST.value)))
        assert type(lookalike) is str and lookalike == PORT_LOST.value
        # Nor is it a chunk: lines() fails on it, as on any item it cannot read.
        with pytest.raises(AttributeError):
            device.lines(lookalike)
        # In the collector, a device error: the output closed with nothing in it.
        out = tmp_path / "out.ndjson"
        with pytest.raises(AttributeError):
            data_collector_records(str(out), None, device, ListQueue([(lookalike, 1_718_450_000.0), None]))
        assert out.read_text() == ""
        # The run was not ended: its end is still to come, as a stop's.
        recs = records(device.final_lines())
        assert [r["record"] for r in recs] == ["run", "summary"]
        assert recs[-1]["end_reason"] == "signal"


# --------------------------------------------------------------------------- collector side


def run_lines(device, frames: list[bytes], port: FakePort) -> tuple[list[str], list[str]]:
    """One run over ``frames`` played at the device's pace, as the collector makes it: each
    chunk's lines right after its read, until the port falls silent; then the final lines."""
    port.pause()
    lines = []
    with device.reader_session():
        port.play(frames, loop=False)
        deadline = time.monotonic() + 10
        seen = False
        while True:
            assert time.monotonic() < deadline, "the run never fell silent"
            playing = port.playing()  # before the read: a frame may come after an empty one
            chunk = device.read()
            lines += device.lines(chunk)
            if chunk.data:
                seen = True
            elif seen and not playing:
                break  # every frame played, then read
    return lines, device.final_lines()


class TestCollectorSide:
    def test_the_pipeline_is_the_collectors_built_at_its_first_lines(self, tmp_path, port,
                                                                     devices):
        # Built at the collector's first lines() call, never at the open, and
        # the run dated from that chunk's read (its monotonic stamp), not from
        # the call (ADR 0021, 5): the open, the first read and the first call
        # are each 0.3 s apart.
        device = open_on(port, tmp_path, devices)
        port.pause()
        opened = time.time()
        with device.reader_session():
            time.sleep(0.3)
            port.write(b"".join(T21_FRAMES[:20]))
            chunks = read_until_silent(device)
        assert chunks[0].data
        time.sleep(0.3)
        first_call = time.time()
        first = device.lines(chunks[0])
        run = json.loads(first[0])
        assert run["record"] == "run"
        assert run["t"] == pytest.approx(realtime_of(chunks[0].t_mono_ns), abs=STAMP_TOLERANCE_S)
        assert opened + 0.25 < run["t"] < first_call - 0.25
        rest = [line for chunk in chunks[1:] for line in device.lines(chunk)] + device.final_lines()
        assert [r["record"] for r in records(first + rest)].count("run") == 1

    def test_a_queue_backlog_never_shifts_the_first_segment(self, tmp_path, port, devices):
        # A clean stream at the device's pace, every chunk read before the
        # collector takes the first (a queue backlog of 0.5 s): the times
        # follow the chunks' stamps, not the lines() calls, so no segment is
        # shifted (adecwatts/docs/output-formats.md, "Timestamps"). The run's
        # first read finds the port silent: an empty chunk dates the run.
        device = open_on(port, tmp_path, devices)
        port.pause()
        with device.reader_session():
            chunks = [device.read()]
            port.play(T21_FRAMES, loop=False)
            deadline = time.monotonic() + 10
            playing = True
            while playing or chunks[-1].data:
                assert time.monotonic() < deadline, "the run never fell silent"
                playing = port.playing()  # before the read, as in run_lines()
                chunks.append(device.read())
        assert chunks[0].data == b""
        time.sleep(0.5)
        lines = [line for chunk in chunks for line in device.lines(chunk)]
        final_call = time.time()
        recs = records(lines + device.final_lines())
        run, summary = recs[0], recs[-1]
        assert (run["record"], summary["record"]) == ("run", "summary")
        assert summary["frames"]["accepted"] == 40
        assert run["t"] == pytest.approx(realtime_of(chunks[0].t_mono_ns), abs=STAMP_TOLERANCE_S)
        assert (summary["timing"]["shifted_segments"], summary["timing"]["shifted_ns"]) == (0, 0)
        stamps = [r["t"] for r in recs if r["record"] == "measurement"]
        assert len(stamps) > 40
        # The first value is the first frame's half-cycle (output-formats.md,
        # "Half-cycles"): its time is the read that brought that frame's last
        # byte, the frames written whole from the session's start on.
        sizes = itertools.accumulate(len(chunk.data) for chunk in chunks)
        first_frame_read = next(chunk for chunk, size in zip(chunks, sizes)
                                if size >= len(T21_FRAMES[0]))
        assert stamps[0] == pytest.approx(realtime_of(first_frame_read.t_mono_ns),
                                          abs=STAMP_TOLERANCE_S)
        # A time is a frame's arrival (the lowest of its envelope), within the
        # reads: never the 0.5 s later at which the collector took them.
        last_read = realtime_of(max(chunk.t_mono_ns for chunk in chunks if chunk.data))
        assert run["t"] <= stamps[0] and max(stamps) <= last_read + 0.02, (stamps[-1], last_read)
        # The summary's time is the clock's own reading at the end, not the run's.
        assert final_call - 2e-6 <= summary["t"] <= time.time()

    @staticmethod
    def _first_frame_with_the_first_chunk(device, port, frames):
        """A run whose first chunk carries its first frame whole: one stamp dates both."""
        port.pause()
        with device.reader_session():
            port.write(b"".join(frames))
            chunks = read_until_silent(device)
        assert chunks[0].data.startswith(frames[0])
        return chunks

    def test_a_preempted_clock_reading_neither_skews_nor_shifts_the_run(self, tmp_path, port,
                                                                        devices, monkeypatch):
        # The collector is preempted for 20 ms right after its first realtime
        # read, before the monotonic one: a pair read so is 20 ms off, and the
        # clock must not keep it, or the run and its first segment are dated
        # 20 ms early (adecwatts/docs/output-formats.md, "Timestamps").
        device = open_on(port, tmp_path, devices)
        chunks = self._first_frame_with_the_first_chunk(device, port, T21_FRAMES[:20])
        real_time_ns, calls = time.time_ns, []

        def preempted_time_ns():
            value = real_time_ns()
            calls.append(value)
            if len(calls) == 1:
                time.sleep(0.02)
            return value

        monkeypatch.setattr(time, "time_ns", preempted_time_ns)
        lines = [line for chunk in chunks for line in device.lines(chunk)] + device.final_lines()
        monkeypatch.undo()
        assert len(calls) >= 2, "the clock was not read through time.time_ns"
        recs = records(lines)
        assert recs[-1]["frames"]["accepted"] == 20
        first_read = realtime_of(chunks[0].t_mono_ns)
        assert recs[0]["t"] == pytest.approx(first_read, abs=STAMP_TOLERANCE_S)
        first_value = next(r for r in recs if r["record"] == "measurement")
        assert first_value["t"] == pytest.approx(first_read, abs=STAMP_TOLERANCE_S)
        assert (recs[-1]["timing"]["shifted_segments"], recs[-1]["timing"]["shifted_ns"]) == (0, 0)

    def test_the_collector_dates_the_run_from_the_chunks_stamp_not_its_read_time(self, tmp_path,
                                                                                 port, devices):
        # The records collector takes each chunk with its read time, the system
        # time taken just before the read (reader/reader.py). The run is dated
        # from the chunk's stamp, taken when that read returned (ADR 0021, 5):
        # here each read time is a plausible 50 ms before it (a read that
        # waited for its first byte), and the collector starts 0.3 s on.
        device = open_on(port, tmp_path, devices)
        chunks = self._first_frame_with_the_first_chunk(device, port, T21_FRAMES[:20])
        items = [(chunk, realtime_of(chunk.t_mono_ns) - 0.05) for chunk in chunks]
        time.sleep(0.3)
        out = tmp_path / "out.ndjson"
        data_collector_records(str(out), None, device, ListQueue([*items, None]))
        recs = records(out.read_text().splitlines())
        assert (recs[0]["record"], recs[-1]["record"]) == ("run", "summary")
        assert recs[-1]["frames"]["accepted"] == 20
        first_read = realtime_of(chunks[0].t_mono_ns)
        assert recs[0]["t"] == pytest.approx(first_read, abs=STAMP_TOLERANCE_S)
        first_value = next(r for r in recs if r["record"] == "measurement")
        assert first_value["t"] == pytest.approx(first_read, abs=STAMP_TOLERANCE_S)
        assert (recs[-1]["timing"]["shifted_segments"], recs[-1]["timing"]["shifted_ns"]) == (0, 0)

    def test_the_first_segment_keeps_the_runs_clock_offset(self, tmp_path, port, devices,
                                                           monkeypatch):
        # Two separate readings of the clocks never agree exactly (a few ns, a
        # preemption): here the realtime falls back 1 us at every read. The
        # first segment's anchor keeps the run's offset between the clocks, so
        # the first frame, which shares the run's stamp, is not shifted
        # (in-process, a second reading of its own shifted 12 runs in 100).
        device = open_on(port, tmp_path, devices)
        chunks = self._first_frame_with_the_first_chunk(device, port, T21_FRAMES[:20])
        real_time_ns, calls = time.time_ns, []

        def drifting_time_ns():
            calls.append(None)
            return real_time_ns() - 1000 * len(calls)

        monkeypatch.setattr(time, "time_ns", drifting_time_ns)
        lines = [line for chunk in chunks for line in device.lines(chunk)] + device.final_lines()
        monkeypatch.undo()
        assert len(calls) >= 2, "the clock was not read through time.time_ns"
        summary = records(lines)[-1]
        assert summary["frames"]["accepted"] == 20
        assert (summary["timing"]["shifted_segments"], summary["timing"]["shifted_ns"]) == (0, 0)

    def test_a_later_segment_takes_the_clocks_own_reading(self, tmp_path, port, devices,
                                                          monkeypatch):
        # The host clock is stepped 10 s forward between two segments (a port
        # silence between them): the second segment's anchor is the clock's own
        # reading, so its times carry the step; the first segment's do not.
        device = open_on(port, tmp_path, devices)
        port.pause()
        with device.reader_session():
            port.write(b"".join(T21_FRAMES[:20]))
            before = read_until_silent(device)  # ends with an empty chunk: a silence
            port.write(b"".join(T21_FRAMES[20:]))
            after = read_until_silent(device)
        real_time_ns, step_ns = time.time_ns, [0]
        monkeypatch.setattr(time, "time_ns", lambda: real_time_ns() + step_ns[0])
        lines = [line for chunk in before for line in device.lines(chunk)]
        step_ns[0] = 10 * 10**9
        lines += [line for chunk in after for line in device.lines(chunk)]
        final_call = time.time()
        lines += device.final_lines()
        monkeypatch.undo()
        recs = records(lines)
        values = [r for r in recs if r["record"] == "measurement"]
        assert {r["segment"] for r in values} == {0, 1}
        # A burst's frames are spread at half a device step each: within 0.2 s.
        last_before = realtime_of(max(c.t_mono_ns for c in before if c.data))
        assert max(r["t"] for r in values if r["segment"] == 0) <= last_before + 0.2
        first_after = realtime_of(min(c.t_mono_ns for c in after if c.data))
        last_after = realtime_of(max(c.t_mono_ns for c in after if c.data))
        later = [r["t"] for r in values if r["segment"] == 1]
        assert first_after + 10 - STAMP_TOLERANCE_S <= min(later)
        assert max(later) <= last_after + 10 + 0.2
        assert recs[-1]["t"] >= final_call + 10 - STAMP_TOLERANCE_S
        assert (recs[-1]["timing"]["shifted_segments"], recs[-1]["timing"]["shifted_ns"]) == (0, 0)

    def test_final_lines_alone_build_it_too(self, tmp_path, port, devices):
        # A run that receives no byte still writes its run and summary records.
        device = open_on(port, tmp_path, devices)
        time.sleep(0.3)
        call = time.time()
        recs = records(device.final_lines())
        assert [r["record"] for r in recs] == ["run", "summary"]
        assert call - 2e-6 <= recs[0]["t"] <= time.time()
        assert recs[-1]["end_reason"] == "signal"

    def test_a_rich_run(self, tmp_path, port, devices):
        before = time.time()
        device = open_on(port, tmp_path, devices)
        lines, final = run_lines(device, T21_FRAMES, port)
        after = time.time()
        recs = records(lines + final)
        assert recs[0]["record"] == "run" and recs[0]["format"] == "rich"
        assert recs[0]["rows_per_s"] is None
        assert [r["record"] for r in recs].count("run") == 1
        assert recs[-1]["record"] == "summary" and recs[-1]["end_reason"] == "signal"
        assert [r["record"] for r in recs].count("summary") == 1
        assert final and json.loads(final[-1])["record"] == "summary"
        assert recs[-1]["frames"]["accepted"] == 40
        stamps = [r["t"] for r in recs]
        assert stamps == sorted(stamps)
        assert before - 2e-6 <= stamps[0] and stamps[-1] <= after
        measurements = [r for r in recs if r["record"] == "measurement"]
        assert measurements and all(r["n"] == 1 for r in measurements)

    @pytest.mark.parametrize(("channels", "ids"), [
        (None, ["m0.ch1", "m1.ch1", "m1.ch2"]),
        ("m1.ch2,m0.ch1", ["m0.ch1", "m1.ch2"]),
        ("m1.ch1", ["m1.ch1"]),
    ], ids=["enabled", "given-out-of-order", "one"])
    def test_the_selection_reaches_the_lines(self, tmp_path, port, devices, channels, ids):
        device = open_on(port, tmp_path, devices, channels=channels)
        lines, final = run_lines(device, T21_FRAMES, port)
        recs = records(lines + final)
        run = recs[0]
        assert [c["channel_id"] for c in run["channels"]] == ids
        # The voltage of the phase they use, then each channel, current before power.
        series = ["bench/m0.u1/voltage"] + [f"bench/{i}/{q}" for i in ids for q in ("current", "power")]
        assert [s["series"] for s in run["series"]] == series
        assert {r["series"] for r in recs if r["record"] == "measurement"} == set(series)

    def test_a_legacy_run(self, tmp_path, port, devices):
        before = time.time()
        device = open_on(port, tmp_path, devices, fmt="legacy", channels="m1.ch1")
        lines, final = run_lines(device, T21_FRAMES, port)
        after = time.time()
        produced = lines + final
        # One line per value, no record (adecwatts/docs/output-formats.md, "Legacy").
        assert len(produced) >= 30
        assert all(LEGACY_LINE.fullmatch(line) for line in produced), produced[:3]
        stamps = [t_of(line) for line in produced]
        assert stamps == sorted(stamps)
        assert before - 2e-6 <= stamps[0] and stamps[-1] <= after

    def test_the_rows_per_second(self, tmp_path, port, devices):
        device = open_on(port, tmp_path, devices, rows=10)
        lines, final = run_lines(device, T21_FRAMES, port)
        recs = records(lines + final)
        assert recs[0]["rows_per_s"] == 10
        rows = [r for r in recs if r["record"] == "measurement"]
        assert rows
        # Bucket starts on the 1/10 s grid, values averaged within each.
        assert all(round(r["t"] * 1e6) % 100_000 == 0 for r in rows), [r["t"] for r in rows][:5]
        assert max(r["n"] for r in rows if r["series"].startswith("bench/m1.")) >= 5


# --------------------------------------------------------------------------- end to end


def run_monitor(cwd: Path, *argv: str, timeout: float = 60) -> subprocess.CompletedProcess:
    """``monitor.py ARGV`` in a child, in ``cwd`` (its process.pid's directory), bounded."""
    return subprocess.run([sys.executable, str(REPO / "monitor.py"), *argv], cwd=cwd,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=timeout)


class Replay:
    """``python -m adecwatts.tools.pty_replay CAPTURE --link LINK``: the MV2 on a pty, at its pace."""

    def __init__(self, capture: Path, link: Path, *, loop: bool = True, then: str = "hold") -> None:
        self.argv = [str(capture), "--link", str(link), "--then", then, *(["--loop"] if loop else [])]
        self.link = link
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> "Replay":
        self.proc = subprocess.Popen([sys.executable, "-m", "adecwatts.tools.pty_replay", *self.argv],
                                     cwd=REPO, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        if not select.select([self.proc.stdout], [], [], 10)[0]:
            self.__exit__()
            raise AssertionError("pty_replay printed no pty path within 10 s")
        assert self.proc.stdout.readline().startswith(b"/dev/pts/")
        assert self.link.is_symlink()
        return self

    def __exit__(self, *exc: object) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)
        self.proc.stdout.close()


def mv2(config: Path, *argv: str) -> list[str]:
    return ["--driver", "adecwatts", "--driver-config", str(config), *argv]


def error_lines(stderr: str, code: str) -> list[str]:
    return [line for line in stderr.splitlines() if line.startswith(f"error[{code}]: adecwatts")]


def assert_rich_file(path: Path, end_reason: str, before: float, after: float,
                     rows_per_s: int | None = None) -> list[dict]:
    """One JSON object per line, ended by "\\n" alone, run first, summary last, times in order."""
    content = path.read_bytes().decode()  # read_text() would hide a "\r"
    assert content.endswith("}\n") and " \n" not in content and "\r" not in content
    lines = content.splitlines()
    assert all(line.startswith('{"t":') for line in lines)
    recs = records(lines)
    kinds = [r["record"] for r in recs]
    assert kinds[0] == "run" and kinds.count("run") == 1
    assert kinds[-1] == "summary" and kinds.count("summary") == 1
    assert recs[-1]["end_reason"] == end_reason
    stamps = [r["t"] for r in recs]
    if rows_per_s is None:
        assert stamps == sorted(stamps)
    else:
        # A row's t is its bucket's start (adecwatts/docs/output-formats.md, "-s N"),
        # so the first bucket may start before the run record, by less than 1/N s.
        assert stamps[1:] == sorted(stamps[1:])
        assert stamps[0] - 1 / rows_per_s < min(stamps[1:])
    assert before - 2e-6 <= stamps[0] and max(stamps) <= after
    return recs


def legacy_lines(path: Path, before: float, after: float) -> list[str]:
    """The legacy lines of a file, each ended by " \\n" as a PPK2 run's, times in order."""
    content = path.read_text()
    parts = content.split(" \n")
    assert parts[-1] == "", content[-80:]
    lines = parts[:-1]
    assert lines and all(LEGACY_LINE.fullmatch(line) for line in lines), lines[:3]
    stamps = [t_of(line) for line in lines]
    assert stamps == sorted(stamps)
    assert before - 2e-6 <= stamps[0] and stamps[-1] <= after
    return lines


class TestEndToEnd:
    """``monitor.py --driver adecwatts`` in a child, its port pty_replay's (ADR 0021, 3 and 5)."""

    def test_check_then_two_runs_on_the_same_port(self, tmp_path):
        link = tmp_path / "mv2-port"
        config = write_config(tmp_path, device_toml(link))
        with Replay(T21, link):
            check = run_monitor(tmp_path, *mv2(config, "--format", "rich", "--check"))
            assert check.returncode == 0, check.stderr
            assert check.stdout == f"ok: adecwatts/MV2: serial {MASTER_SN} at {link}\n"

            legacy = tmp_path / "legacy.csv"
            before = time.time()
            first = run_monitor(tmp_path, *mv2(config, "--channels", "m1.ch1", "-t", "1",
                                               "-f", str(legacy)))
            after = time.time()
            assert first.returncode == 0, first.stderr
            legacy_lines(legacy, before, after)

            # The replay tool kept the pty open: the first run released its port.
            rich = tmp_path / "rich.ndjson"
            before = time.time()
            second = run_monitor(tmp_path, *mv2(config, "--format", "rich", "-t", "1",
                                                "-f", str(rich)))
            after = time.time()
            assert second.returncode == 0, second.stderr
            recs = assert_rich_file(rich, "signal", before, after)
            assert recs[0]["driver"] == "adecwatts" and recs[0]["timestamp"]["pps_ptp"] is False
            assert [c["channel_id"] for c in recs[0]["channels"]] == ["m0.ch1", "m1.ch1", "m1.ch2"]
        assert not (tmp_path / "process.pid").exists()

    def test_a_legacy_run_writes_the_channel_selected(self, tmp_path):
        # A 6I channel has a value per half-cycle (about 100 per second), the
        # master's one per four (about 25): the rate tells them apart.
        link = tmp_path / "mv2-port"
        config = write_config(tmp_path, device_toml(link))
        rates = {}
        with Replay(T21, link):
            for channel in ("m0.ch1", "m1.ch1"):
                out = tmp_path / f"{channel}.csv"
                before = time.time()
                run = run_monitor(tmp_path, *mv2(config, "--channels", channel, "-t", "2",
                                                 "-f", str(out)))
                after = time.time()
                assert run.returncode == 0, run.stderr
                stamps = [t_of(line) for line in legacy_lines(out, before, after)]
                rates[channel] = (len(stamps) - 1) / (stamps[-1] - stamps[0])
        # The replay plays 100 frames per second at most (slower on a loaded host);
        # in its 40-frame loop the master payload is fresh 10 times, the 6I values
        # are valid 38 times (the first two of each segment are suppressed).
        assert 10 <= rates["m0.ch1"] <= 30, rates
        assert 40 <= rates["m1.ch1"] <= 110, rates
        assert 3 <= rates["m1.ch1"] / rates["m0.ch1"] <= 5, rates

    def test_rows_per_second(self, tmp_path):
        link = tmp_path / "mv2-port"
        config = write_config(tmp_path, device_toml(link, blocks=4))
        out = tmp_path / "rich.ndjson"
        with Replay(K3, link):
            before = time.time()
            run = run_monitor(tmp_path, *mv2(config, "--format", "rich", "-s", "10", "-t", "3",
                                             "-f", str(out)))
            after = time.time()
        assert run.returncode == 0, run.stderr
        recs = assert_rich_file(out, "signal", before, after, rows_per_s=10)
        assert recs[0]["rows_per_s"] == 10
        rows = [r for r in recs if r["record"] == "measurement"]
        assert all(round(r["t"] * 1e6) % 100_000 == 0 for r in rows)
        for series in ("bench/m1.ch1/current", "bench/m3.ch2/power"):
            stamps = [r["t"] for r in rows if r["series"] == series]
            grid = round((stamps[-1] - stamps[0]) * 10) + 1
            # About 10 rows per second per series: most grid points hold one.
            assert 0.8 * grid <= len(set(stamps)) <= grid, (series, len(set(stamps)), grid)
            assert len(stamps) <= 1.3 * grid
            assert grid >= 15
            # About ten 6I values a bucket (fewer if the replay runs late).
            ns = sorted(r["n"] for r in rows if r["series"] == series)
            assert 4 <= ns[len(ns) // 2] <= 11, ns

    def test_runs_refused_before_any_output(self, tmp_path):
        link = tmp_path / "mv2-port"
        config = write_config(tmp_path, device_toml(link))
        three = write_config(tmp_path, device_toml(link, blocks=3), filename="three.toml")
        gone = write_config(tmp_path, device_toml(tmp_path / "gone"), filename="gone.toml")
        out = tmp_path / "out.csv"
        with Replay(T21, link):
            # Legacy with three enabled channels: the selection, before the port.
            several = run_monitor(tmp_path, *mv2(config, "--check"))
            assert several.returncode == 1
            assert error_lines(several.stderr, "invalid_configuration"), several.stderr
            assert several.stdout == ""

            mismatch = run_monitor(tmp_path, *mv2(three, "--format", "rich", "-t", "1", "-f", str(out)))
            assert mismatch.returncode == 1
            assert error_lines(mismatch.stderr, "device_init_failed"), mismatch.stderr
            hints = [line for line in mismatch.stderr.splitlines() if line.startswith("hint: ")]
            assert len(hints) == 1 and "RJ" in hints[0], mismatch.stderr
            assert not out.exists()

            # A rule the file breaks, named with its location.
            broken = write_config(tmp_path, device_toml(link).replace(
                '{ index = 1, name = "monitor A (6I 1)" }', '{ index = 7, name = "monitor A (6I 1)" }'),
                filename="broken.toml")
            invalid = run_monitor(tmp_path, *mv2(broken, "--format", "rich", "-t", "1", "-f", str(out)))
            assert invalid.returncode == 1
            refusal = error_lines(invalid.stderr, "invalid_configuration")
            assert refusal and "device[0].module[1].channels[0].index" in refusal[0], invalid.stderr
            assert not out.exists()

            # Another process holds the port.
            with held_by_another_process(os.path.realpath(link)):
                busy = run_monitor(tmp_path, *mv2(config, "--format", "rich", "--check"))
            assert busy.returncode == 1
            assert error_lines(busy.stderr, "device_init_failed"), busy.stderr
            hints = [line for line in busy.stderr.splitlines() if line.startswith("hint: ")]
            assert len(hints) == 1 and "fuser" in hints[0], busy.stderr

            # Neither left the port held.
            check = run_monitor(tmp_path, *mv2(config, "--format", "rich", "--check"))
            assert check.returncode == 0, check.stderr

        missing = run_monitor(tmp_path, *mv2(gone, "--format", "rich", "-t", "1", "-f", str(out)))
        assert missing.returncode == 1
        refusal = error_lines(missing.stderr, "device_not_found")
        assert refusal and "no unit is connected" in refusal[0], missing.stderr
        assert not out.exists()
        assert not (tmp_path / "process.pid").exists()

    def test_a_port_error_without_a_hint_prints_no_hint_line(self, tmp_path):
        # A port the driver gives no hint for (a regular file): the whole
        # report is its error line, error[<code>]: <driver>/<model>: <port>:
        # <reason> (drivers/errors.py), and no "hint:" line.
        plain = tmp_path / "not-a-port"
        plain.write_bytes(b"")
        config = write_config(tmp_path, device_toml(plain))
        with pytest.raises(PortError) as driver_error:
            SerialPort(str(plain))
        assert driver_error.value.hint == ""
        check = run_monitor(tmp_path, *mv2(config, "--format", "rich", "--check"))
        assert check.returncode == 1
        assert check.stdout == ""
        assert check.stderr.splitlines() == [
            f"error[device_init_failed]: adecwatts/MV2: {plain}: {driver_error.value.detail}"]

    @pytest.mark.parametrize("fmt", ["rich", "legacy"])
    def test_a_lost_port_ends_the_run(self, tmp_path, fmt):
        # The replay tool plays the capture once, then exits: the port is gone.
        capture = tmp_path / "k3x3.bin"
        capture.write_bytes(K3.read_bytes() * 3)
        link = tmp_path / "mv2-port"
        config = write_config(tmp_path, device_toml(link, blocks=4))
        out = tmp_path / "out.txt"
        options = ["--format", "rich"] if fmt == "rich" else ["--channels", "m1.ch1"]
        with Replay(capture, link, loop=False, then="exit"):
            before = time.time()
            run = run_monitor(tmp_path, *mv2(config, *options, "-t", "30", "-f", str(out)))
            after = time.time()
        assert run.returncode == 1, run.stderr
        assert error_lines(run.stderr, "device_init_failed"), run.stderr
        assert after - before < 25
        if fmt == "rich":
            recs = assert_rich_file(out, "port_lost", before, after)
            assert recs[-1]["frames"]["accepted"] > 100
        else:
            # No summary line: the end report goes to the log.
            assert len(legacy_lines(out, before, after)) > 100
        assert not (tmp_path / "process.pid").exists()


# --------------------------------------------------------------------------- the real MV2


class TestTheTier:
    """tests/conftest.py's ``adecwatts`` tier: off without --run-adecwatts, whatever the environment.

    A child pytest runs this module's MV2 test alone (so only this directory's
    conftest is loaded) with ``ADECWATTS_TEST_CONFIG`` naming a file that does
    not exist: with the flag the test runs and fails at once, opening no port.
    """

    @staticmethod
    def _outcome(tmp_path, *flags):
        report = tmp_path / "report.xml"
        env = {key: value for key, value in os.environ.items()
               if key not in ("CI", "PYTEST_ADDOPTS")}
        env["ADECWATTS_TEST_CONFIG"] = str(tmp_path / "absent.toml")
        child = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", f"--junitxml={report}",
             "tests/test_adecwatts_adapter.py::test_the_real_mv2", *flags],
            cwd=REPO, env=env, capture_output=True, text=True, timeout=120)
        assert report.exists(), child.stdout + child.stderr
        [case] = list(ET.parse(report).iter("testcase"))
        for tag in ("skipped", "failure", "error"):
            element = case.find(tag)
            if element is not None:
                return tag, element.get("message", "")
        return "passed", ""

    def test_skipped_without_the_flag(self, tmp_path):
        assert self._outcome(tmp_path) == ("skipped", "needs --run-adecwatts (opt-in tier 'adecwatts')")

    def test_run_with_the_flag(self, tmp_path):
        outcome, message = self._outcome(tmp_path, "--run-adecwatts")
        assert outcome == "failure", (outcome, message)
        # It ran up to its --check, which refused the configuration it was given.
        assert "error[invalid_configuration]: adecwatts" in message, message
        assert str(tmp_path / "absent.toml") in message, message


@pytest.mark.adecwatts
def test_the_real_mv2(tmp_path):
    """``--check`` and a 3 s rich run on the MV2 of ``ADECWATTS_TEST_CONFIG``; read only."""
    config = os.environ.get("ADECWATTS_TEST_CONFIG")
    if not config:
        pytest.skip("set ADECWATTS_TEST_CONFIG to the TOML of the connected MV2")
    check = run_monitor(tmp_path, *mv2(Path(config), "--format", "rich", "--check"))
    assert check.returncode == 0, check.stderr
    assert re.fullmatch(r"ok: adecwatts/MV2: serial \d+ at \S+\n", check.stdout), check.stdout
    out = tmp_path / "run.ndjson"
    before = time.time()
    run = run_monitor(tmp_path, *mv2(Path(config), "--format", "rich", "-t", "3", "-f", str(out)))
    after = time.time()
    assert run.returncode == 0, run.stderr
    recs = assert_rich_file(out, "signal", before, after)
    # 100 half-cycles per second at 50 Hz, for about 3 s.
    assert 240 <= recs[-1]["frames"]["accepted"] <= 340, recs[-1]["frames"]

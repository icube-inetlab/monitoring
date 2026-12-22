"""MCP39F monitoring adapter over the driver's fake meters (P5, ADR 0023).

Expected configuration, series and values come from the driver documents and
the ADM00706 register image, not from the adapter implementation. All serial
devices below are pseudoterminals; children and waits are bounded.

ADR 0024 with its addenda A1 and A2: a run's -s (1..50) picks the chip's
accumulation interval N (none -> 0; 1-3 -> 4, 4-6 -> 3, 7-12 -> 2, 13-25 -> 1,
26-50 -> 0). ``open()`` and ``monitor.py --check`` only read, and refuse a chip N
outside 0..4. The device's ``start()`` (before the workers fork) writes the run's
N only when the chip holds another: one of five exact frames, then the
configuration read again; any failure there stops the run (``device_init_failed``,
the port released). The run's detection runs at that N, and its restart guard
re-writes it after a chip restart; a chip N outside 0..4 found mid-run ends the
run with an error. Every byte on the wire is cut by the test's own audit
(``wire_requests``), never by the driver's allowlist. The fake meter
(``mcp39f.tools.fake_meter``) sets the chip's starting N with ``--image``; the
driver suite's in-process ``PtyMeter`` (``mcp39f/tests/mcp39f_support.py``)
answers the writes of N with the faults the fake meter has no mode for, shows
each reply, and lets a test change the chip's N mid-run.
"""

import copy
import errno
import importlib
import json
import os
import pickle
import re
import select
import signal
import socket
import subprocess
import sys
import termios
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from drivers.base import DeviceInfo, DeviceSettings
from drivers.errors import (
    DeviceInitError,
    DeviceNotFoundError,
    DriverConfigurationError,
    UnsupportedModelError,
)
from drivers.mcp39f_adapter import PORT_LOST
from drivers.registry import load_driver
from mcp39f.device.polling import Kind, Reading
from mcp39f.errors import PortLostError, PortNotFoundError
from mcp39f.transport import SerialPort

REPO = Path(__file__).resolve().parent.parent
FRAME_A = bytes.fromhex("f00020fbe60800c39e3cc63a3d070000a4060000cf070000f20600001f020000")
FRAME_B = bytes.fromhex("07020000691000000c0f0000")
QUANTITIES = ["current", "power", "reactive_power", "apparent_power", "power_factor"]

# Requests as the datasheet (table 4-2) builds them, never taken from the driver:
# the lone ID probe; reads of the configuration block (10 bytes at 0x00A0, N its
# last two), of frame A (32 bytes at 0x0002) and of frame B (12 bytes at 0x0022).
ID_PROBE = bytes([0x5A])
CONFIGURATION_READ = bytes.fromhex("a5084100a04e0ae6")
FRAME_A_READ = bytes.fromhex("a5084100024e205e")
FRAME_B_READ = bytes.fromhex("a5084100224e0c6a")
# The probe of every open (mcp39f/probe.py): the ID probe, the configuration, frame A.
PROBE = [ID_PROBE, CONFIGURATION_READ, FRAME_A_READ]
# ADR 0024 A1: -s -> the run's N, at each edge of its ranges; None: no -s, N=0.
N_FOR_RATE = [(None, 0), (1, 4), (3, 4), (4, 3), (6, 3), (7, 2), (12, 2), (13, 1), (25, 1),
              (26, 0), (50, 0)]
# The text of the driver's lost-port hint (mcp39f/docs/troubleshooting.md).
HINT_LOST = "unplugged? Replug the board's USB cable and start a new run"


def n_write(n):
    """ADR 0024, "Write policy": the write of N = n, ``A5 0A 41 00 A8 4D 02 0n 00``,
    then its checksum 0xE7 + n."""
    return bytes([0xA5, 0x0A, 0x41, 0x00, 0xA8, 0x4D, 0x02, n, 0x00, 0xE7 + n])


N_WRITES = {n_write(n): n for n in range(5)}


def n_shown(reply):
    """N in a reply to the configuration read: ACK, 13, ten data bytes (N their last
    two, LSB first), checksum."""
    assert len(reply) == 13 and reply[:2] == bytes([0x06, 0x0D]), reply.hex()
    return int.from_bytes(reply[10:12], "little")


def names_value(message, value):
    """Whether ``message`` holds ``value`` as a whole number."""
    return re.search(rf"(?<![0-9]){value}(?![0-9])", message) is not None


def device_toml(port, name="bench", *, second_enabled=True):
    return "\n".join([
        "[[device]]", f"name = {json.dumps(name)}", f"port = {json.dumps(str(port))}",
        'model = "MCP39F511N"', "mains_hz = 50", "channels = [",
        '  {index = 1, name = "monitor B", group = "desk", tags = ["screen"]},',
        '  {index = 2, name = "monitor A", enabled = ' + str(second_enabled).lower() + "},",
        "]", "[device.resolution]", "voltage_v = 0.1", "current_a = 0.0001",
        "power_w = 0.01", "",
    ])


def write_config(directory, *devices):
    config = directory / "mcp39f.toml"
    config.write_text("\n".join(devices), encoding="ascii")
    return config


def settings(config, fmt="rich", channels=None, rows=None):
    return DeviceSettings(config_path=None if config is None else str(config), output_format=fmt,
                          channels=channels, rows_per_s=rows)


def info(port, name="bench"):
    return DeviceInfo(driver="mcp39f", model="MCP39F511N", serial=name, location=str(port))


def read_line(stream, timeout=5):
    assert select.select([stream], [], [], timeout)[0], "child did not report its port"
    line = stream.readline()
    assert line, "child exited before reporting its port"
    return line.strip()


class MeterProcess:
    def __init__(self, directory, id_byte="0x03", accumulation_n=None):
        """``accumulation_n``: the chip's N at start (a u16 at 0x00A8, LSB first);
        None keeps the built-in image's, the factory N=4."""
        self.path = directory / "meter-port"
        self.control = directory / "meter-control"
        self.record = directory / "meter-sent.bin"
        image = []
        if accumulation_n is not None:
            path = directory / "meter-image.json"
            path.write_text(json.dumps({"0x00a8": accumulation_n & 0xFF,
                                        "0x00a9": accumulation_n >> 8}), encoding="ascii")
            image = ["--image", str(path)]
        self.child = subprocess.Popen(
            [sys.executable, "-m", "mcp39f.tools.fake_meter", "--link", str(self.path),
             "--record", str(self.record), "--control", str(self.control), "--id", id_byte,
             *image],
            cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.tty = read_line(self.child.stdout)

    def requests(self):
        """The requests received so far, each audited (``wire_requests``)."""
        return wire_requests(self.record.read_bytes())

    def finish(self):
        if self.child.poll() is None:
            self.child.terminate()
        try:
            _, stderr = self.child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            self.child.kill()
            _, stderr = self.child.communicate(timeout=5)
            pytest.fail(f"fake meter did not stop: {stderr}")
        assert self.child.returncode == 0, stderr
        assert "violations 0" in stderr, stderr
        assert_allowed_writes(self.record.read_bytes())


def wire_requests(data):
    """Cut the actual wire bytes into requests, auditing each without asking the
    driver's allowlist: the lone ID probe, an 8-byte register read, or exactly one
    of the five writes of N (ADR 0024, "Write policy"). Anything else fails."""
    requests = []
    while data:
        if data[0] == 0x5A:
            requests.append(data[:1])
            data = data[1:]
            continue
        assert data[0] == 0xA5, data.hex()
        assert len(data) >= 2, data.hex()
        size = data[1]
        frame, data = data[:size], data[size:]
        assert len(frame) == size, frame.hex()
        if size == 10:
            assert frame in N_WRITES, f"not one of the five writes of N: {frame.hex()}"
        else:
            assert size == 8, frame.hex()
            assert frame[2] == 0x41 and frame[5] == 0x4E
            assert 1 <= frame[6] <= 32
            assert frame[-1] == sum(frame[:-1]) % 256
        requests.append(frame)
    return requests


def assert_allowed_writes(data):
    """Audit the actual wire bytes without asking the driver's allowlist."""
    wire_requests(data)


@pytest.fixture
def meter(tmp_path):
    meter = MeterProcess(tmp_path)
    yield meter
    meter.finish()


@contextmanager
def fake_meter(directory, accumulation_n=None):
    """A fake meter whose chip starts at ``accumulation_n``; audited when it stops."""
    meter = MeterProcess(directory, accumulation_n=accumulation_n)
    try:
        yield meter
    finally:
        meter.finish()


@pytest.fixture
def support(monkeypatch):
    """The driver suite's helpers (mcp39f/tests/mcp39f_support.py): its PtyMeter."""
    monkeypatch.syspath_prepend(str(REPO / "mcp39f" / "tests"))
    return importlib.import_module("mcp39f_support")


def port_fds(meter):
    """This process's descriptors on a PtyMeter's pty, its own slave excluded; an
    unplugged pty shows as "<path> (deleted)"."""
    target = os.path.realpath(meter.path)
    found = []
    for descriptor in Path("/proc/self/fd").iterdir():
        try:
            link = os.readlink(descriptor)
        except OSError:
            continue
        if link in (target, f"{target} (deleted)") and int(descriptor.name) != meter.slave:
            found.append(int(descriptor.name))
    return found


def session_processes(session):
    """The live processes of ``session`` other than its leader (the run's workers)."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == session:
            continue
        try:
            stat = (entry / "stat").read_text()
        except OSError:
            continue
        fields = stat.rsplit(")", 1)[1].split()
        if int(fields[3]) == session and fields[0] != "Z":
            found.append(int(entry.name))
    return found


def records(lines):
    return [json.loads(line) for line in lines]


def n_set_events(output):
    return [(record["n_found"], record["n_set"], record["segment"]) for record in output
            if record["record"] == "event" and record["event"] == "accumulation_n_set"]


def configuration_reads(meter):
    """A PtyMeter's configuration reads, in order: the probe's first."""
    return [request for request in meter.requests if request.raw == CONFIGURATION_READ]


class TestWireAudit:
    def test_the_five_writes_are_the_adrs_frames(self):
        assert [frame.hex() for frame in N_WRITES] == [
            "a50a4100a84d020000e7", "a50a4100a84d020100e8", "a50a4100a84d020200e9",
            "a50a4100a84d020300ea", "a50a4100a84d020400eb",
        ]
        assert all(frame[-1] == sum(frame[:-1]) % 256 for frame in N_WRITES)

    def test_the_audit_admits_the_probe_reads_and_each_write_of_n(self):
        start = [request for n in range(5) for request in (n_write(n), CONFIGURATION_READ)]
        stream = [*PROBE, *start, FRAME_A_READ, CONFIGURATION_READ, FRAME_B_READ]
        assert wire_requests(b"".join(stream)) == stream
        assert_allowed_writes(b"".join(stream))

    @pytest.mark.parametrize("frame", [
        "a50a4100a84d020500ec",  # N = 5
        "a50a4100a84d020001e8",  # N = 256: the high byte
        "a50a4100a04d020000df",  # another register (0x00A0)
        "a50a4100a84d020000e8",  # the write of 0 with a wrong checksum
        "a50b4100a84d03000000e9",  # three data bytes
        "a5094100a84d0100e5",  # one data byte
        "a50453fc",  # save the registers to flash (0x53)
        "a5084100024e20",  # a read cut short
    ], ids=["n5", "n256", "other-register", "checksum", "three-bytes", "one-byte", "flash",
            "short-read"])
    def test_the_audit_refuses_any_other_frame(self, frame):
        with pytest.raises(AssertionError):
            assert_allowed_writes(FRAME_A_READ + bytes.fromhex(frame) + FRAME_A_READ)


@contextmanager
def opened(config, port, *, fmt="rich", channels=None, rows=None):
    device = load_driver("mcp39f").open(info(port), settings(config, fmt, channels, rows))
    try:
        yield device
    finally:
        device.stop()
        device.close()


def descriptors_for(path):
    target = str(Path(path).resolve())
    result = []
    for descriptor in Path("/proc/self/fd").iterdir():
        try:
            if os.readlink(descriptor) == target:
                result.append(descriptor.name)
        except FileNotFoundError:
            pass
    return result


class TestDetection:
    def test_lists_named_devices_with_existing_ports_in_config_order(self, tmp_path, meter):
        other = tmp_path / "other-port"
        other.touch()
        dangling = tmp_path / "dangling"
        dangling.symlink_to(tmp_path / "missing")
        config = write_config(tmp_path, device_toml(other, "zeta"),
                              device_toml(dangling, "gone"), device_toml(meter.path, "alpha"))
        assert load_driver("mcp39f").detect(settings(config)) == [
            info(other, "zeta"), info(meter.path, "alpha"),
        ]
        assert meter.record.read_bytes() == b""

    @pytest.mark.parametrize("variant", ["missing", "syntax", "resolution", "empty"])
    def test_bad_configuration_is_located_without_opening_the_meter(self, tmp_path, meter, variant):
        config = tmp_path / "bad.toml"
        if variant == "syntax":
            config.write_text("[[device]\n", encoding="ascii")
        elif variant == "resolution":
            config.write_text(device_toml(meter.path).replace("power_w = 0.01", "power_w = 10"),
                              encoding="ascii")
        path = None if variant == "empty" else config
        with pytest.raises(DriverConfigurationError) as caught:
            load_driver("mcp39f").detect(settings(path))
        assert caught.value.code == "invalid_configuration"
        if path is not None:
            assert str(config) in str(caught.value)
        if variant == "resolution":
            assert "device[0].resolution.power_w" in str(caught.value)
        assert meter.record.read_bytes() == b""


class TestOpening:
    @pytest.mark.parametrize("fmt,channels,rows", [
        ("rich", "", None), ("rich", "m9.ch1", None), ("rich", "m0.ch3", None),
        ("rich", "m0.ch1,m0.ch1", None), ("rich", "m0", None),
        ("legacy", None, None), ("legacy", "m0.ch1,m0.ch2", None),
        ("rich", None, 0), ("rich", None, 51), ("legacy", "m0.ch1", 51),
    ])
    def test_selection_is_refused_before_any_port_open(self, tmp_path, meter, fmt, channels, rows):
        config = write_config(tmp_path, device_toml(meter.path))
        with pytest.raises(DriverConfigurationError) as caught:
            load_driver("mcp39f").open(info(meter.path), settings(config, fmt, channels, rows))
        assert caught.value.code == "invalid_configuration"
        assert descriptors_for(meter.path) == []
        assert meter.record.read_bytes() == b""

    @pytest.mark.parametrize("rows", [0, 51])
    def test_a_rate_outside_1_to_50_is_refused_before_a_missing_port(self, tmp_path, rows):
        missing = tmp_path / "gone"
        config = write_config(tmp_path, device_toml(missing))
        with pytest.raises(DriverConfigurationError) as caught:
            load_driver("mcp39f").open(info(missing), settings(config, rows=rows))
        assert caught.value.code == "invalid_configuration"
        with pytest.raises(DeviceNotFoundError):  # control: a rate in range reaches the port
            load_driver("mcp39f").open(info(missing), settings(config, rows=50))

    @pytest.mark.parametrize("chip_n,rows", [
        (0, None), (0, 1), (0, 3), (1, 50), (2, 4), (3, 7), (3, 12), (4, None), (4, 6),
        (4, 13), (4, 25), (4, 26), (4, 3),
    ])
    def test_open_probes_without_writing_whatever_the_chips_n_and_the_rate(
            self, tmp_path, chip_n, rows):
        """ADR 0024 A2: open() only reads (a check stays read-only), whether the chip
        holds the N the run's -s picks or another one."""
        with fake_meter(tmp_path, chip_n) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            device = load_driver("mcp39f").open(info(meter.path), settings(config, rows=rows))
            try:
                assert descriptors_for(meter.path)
                assert meter.requests() == PROBE
            finally:
                device.close()
            assert descriptors_for(meter.path) == []
            assert meter.requests() == PROBE

    @pytest.mark.parametrize("rows", [None, 3])
    @pytest.mark.parametrize("chip_n", [5, 255, 256, 0xFFFF])
    def test_a_chip_n_outside_0_to_4_is_refused_at_open_without_a_write(
            self, tmp_path, chip_n, rows):
        """ADR 0024 A2: open() refuses a chip whose N is outside 0..4, as the driver's
        check does, and writes nothing; 256 differs from 0 in its high byte only."""
        with fake_meter(tmp_path, chip_n) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            with pytest.raises(DeviceInitError) as caught:
                load_driver("mcp39f").open(info(meter.path), settings(config, rows=rows))
            assert caught.value.code == "device_init_failed"
            message = caught.value.message
            assert str(meter.path) in message
            assert names_value(message.replace(str(meter.path), ""), chip_n), message
            assert descriptors_for(meter.path) == []
            assert meter.requests() == PROBE

    def test_disabled_selection_is_refused_before_any_port_open(self, tmp_path, meter):
        config = write_config(tmp_path, device_toml(meter.path, second_enabled=False))
        with pytest.raises(DriverConfigurationError):
            load_driver("mcp39f").open(info(meter.path), settings(config, channels="m0.ch2"))
        assert meter.record.read_bytes() == b""

    def test_open_uses_the_named_configs_port_instead_of_the_info_location(self, tmp_path, meter):
        config = write_config(tmp_path, device_toml(tmp_path / "gone", "other"),
                              device_toml(meter.path))
        device = load_driver("mcp39f").open(info(tmp_path / "wrong"), settings(config))
        try:
            assert descriptors_for(meter.path)
            assert device.plain_lines is True
        finally:
            device.close()
        assert descriptors_for(meter.path) == []

    def test_missing_port_is_not_found_and_a_regular_file_is_init_failed(self, tmp_path):
        missing = tmp_path / "gone"
        config = write_config(tmp_path, device_toml(missing))
        with pytest.raises(DeviceNotFoundError) as caught:
            load_driver("mcp39f").open(info(missing), settings(config))
        assert caught.value.code == "device_not_found"
        assert str(missing) in str(caught.value)
        missing.touch()
        with pytest.raises(DeviceInitError) as caught:
            load_driver("mcp39f").open(info(missing), settings(config))
        assert caught.value.code == "device_init_failed"
        assert str(missing) in str(caught.value)

    @pytest.mark.parametrize("failure", [RuntimeError("probe failed"), KeyboardInterrupt()])
    def test_a_probe_failure_closes_the_port_and_preserves_the_exception(
            self, tmp_path, meter, monkeypatch, failure):
        import drivers.mcp39f_adapter as adapter

        config = write_config(tmp_path, device_toml(meter.path))

        def fail_probe(port):
            assert descriptors_for(meter.path)
            raise failure

        monkeypatch.setattr(adapter, "probe", fail_probe)
        with pytest.raises(type(failure)) as caught:
            load_driver("mcp39f").open(info(meter.path), settings(config))
        assert caught.value is failure
        assert descriptors_for(meter.path) == []

    @pytest.mark.parametrize("case", ["silent", "unsupported", "chip-n-5", "interrupt"])
    def test_a_close_failing_after_a_failed_probe_lets_the_first_exception_go_on(
            self, tmp_path, monkeypatch, case):
        """A failed probe, or the open-time refusal of a chip N outside 0..4 (ADR 0024
        A2), releases the port; when that close fails too, the probe's own failure is
        the one that goes on, its code kept (an interrupt by identity)."""
        import drivers.mcp39f_adapter as adapter

        interrupt = KeyboardInterrupt()
        real_close = SerialPort.close
        closes = []

        def failing_close(port):
            real_close(port)
            closes.append(port)
            raise OSError(errno.EIO, "close failed")

        def interrupted(port):
            raise interrupt

        meter = MeterProcess(tmp_path, "0x01" if case == "unsupported" else "0x03",
                             accumulation_n=5 if case == "chip-n-5" else None)
        try:
            config = write_config(tmp_path, device_toml(meter.path))
            if case == "silent":
                meter.control.write_text("silent", encoding="ascii")
            if case == "interrupt":
                monkeypatch.setattr(adapter, "probe", interrupted)
            expected = {"silent": DeviceInitError, "unsupported": UnsupportedModelError,
                        "chip-n-5": DeviceInitError, "interrupt": KeyboardInterrupt}[case]
            monkeypatch.setattr(SerialPort, "close", failing_close)
            try:
                with pytest.raises(expected) as caught:
                    load_driver("mcp39f").open(info(meter.path), settings(config))
            finally:
                monkeypatch.setattr(SerialPort, "close", real_close)
            assert closes, "the port was not released"
            assert descriptors_for(meter.path) == []
            if case == "interrupt":
                assert caught.value is interrupt
            elif case == "unsupported":
                assert (caught.value.code, caught.value.variant) == ("unsupported_model", "0x01")
            else:
                assert caught.value.code == "device_init_failed"
                assert str(meter.path) in caught.value.message
            if case == "silent":  # the probe's NoAnswerError keeps its mains hint
                assert "is the board's mains input powered?" in caught.value.hint
            if case == "chip-n-5":  # the refusal itself, nothing written
                assert names_value(caught.value.message.replace(str(meter.path), ""), 5)
                assert meter.requests() == PROBE
        finally:
            meter.finish()

    def test_a_silent_chip_reports_the_mains_hint_and_releases_the_port(self, tmp_path, meter):
        config = write_config(tmp_path, device_toml(meter.path))
        meter.control.write_text("silent", encoding="ascii")
        with pytest.raises(DeviceInitError) as caught:
            load_driver("mcp39f").open(info(meter.path), settings(config))
        assert "mains" in str(caught.value)
        assert caught.value.hint is not None
        assert "is the board's mains input powered?" in caught.value.hint
        assert descriptors_for(meter.path) == []

    def test_an_already_open_meter_is_refused_without_disturbing_its_owner(self, tmp_path, meter):
        config = write_config(tmp_path, device_toml(meter.path))
        with opened(config, meter.path) as owner:
            before = descriptors_for(meter.path)
            with pytest.raises(DeviceInitError) as caught:
                load_driver("mcp39f").open(info(meter.path), settings(config))
            assert caught.value.code == "device_init_failed"
            assert str(meter.path) in str(caught.value)
            assert descriptors_for(meter.path) == before
            with owner.reader_session():
                assert owner.read().kind == Kind.BASELINE

    @pytest.mark.parametrize("id_byte", ["0x01", "0x04", "0x77"])
    def test_an_unsupported_chip_keeps_its_code_and_variant(self, tmp_path, id_byte):
        meter = MeterProcess(tmp_path, id_byte)
        config = write_config(tmp_path, device_toml(meter.path))
        try:
            with pytest.raises(UnsupportedModelError) as caught:
                load_driver("mcp39f").open(info(meter.path), settings(config))
            assert caught.value.code == "unsupported_model"
            assert caught.value.variant == id_byte
            assert caught.value.serial == "bench"
            assert descriptors_for(meter.path) == []
        finally:
            meter.finish()


class TestRecords:
    def test_sigalrm_interrupting_drain_ends_the_reader_with_a_signal_summary(
            self, tmp_path, meter, monkeypatch):
        from reader.reader import reader

        class Queue:
            def __init__(self):
                self.items = []

            def put(self, item):
                self.items.append(item)

        config = write_config(tmp_path, device_toml(meter.path))
        queue = Queue()
        real_drain = termios.tcdrain
        drains = []
        previous_handler = signal.getsignal(signal.SIGALRM)
        with opened(config, meter.path) as device:
            before = meter.record.read_bytes()

            def interrupted(fd):
                drains.append(fd)
                if len(drains) == 1:
                    os.kill(os.getpid(), signal.SIGALRM)
                    raise termios.error(errno.EINTR, os.strerror(errno.EINTR))
                real_drain(fd)

            try:
                with monkeypatch.context() as patch:
                    patch.setattr(termios, "tcdrain", interrupted)
                    reader(None, device, queue, False)
            finally:
                signal.signal(signal.SIGALRM, previous_handler)
            assert len(drains) == 2
            assert len(queue.items) == 1
            chunk, _ = queue.items[0]
            assert isinstance(chunk, Reading) and chunk.kind == Kind.BASELINE
            output = [json.loads(line) for line in device.lines(chunk)]
            output += [json.loads(line) for line in device.final_lines()]
            assert output[-1]["record"] == "summary"
            assert output[-1]["end_reason"] == "signal"
            assert output[-1]["polls"] == {
                "total": 1, "valid": 1, "failed": {}, "frame_b_failed": 0,
            }
            assert meter.record.read_bytes()[len(before):] == bytes.fromhex("a5084100024e205e")

    # Seconds from B's request to each part of its reply; None: nothing until the timeout.
    @pytest.mark.parametrize("mode,reason,b_steps,b_seconds", [
        ("nak", "nak", [0.08], 0.08), ("csfail", "checksum_failed", [0.08], 0.08),
        ("short", "bad_reply", [0.08, 0, None], 0.1), ("silent", "timeout", [None], 0.1),
    ])
    def test_frame_b_faults_count_once_and_the_two_request_read_stays_bounded(
            self, tmp_path, monkeypatch, support, mode, reason, b_steps, b_seconds):
        # A complete reply near its own deadline, then a faulty B: both request
        # windows (100 ms each) belong to one adapter read, timed on a scripted clock.
        clock = support.ReplyClock(0, 0, 0.08, 0, *b_steps)  # A: its first byte, the rest
        plan = support.Plan(b={0: mode}, results=lambda index: support.Regs().nth(index))
        with support.PtyMeter(plan=plan) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            with opened(config, meter.path) as device:
                monkeypatch.setattr("mcp39f.transport.time", types.SimpleNamespace(
                    monotonic=clock.monotonic, monotonic_ns=clock.monotonic_ns))
                monkeypatch.setattr("mcp39f.transport.select",
                                    types.SimpleNamespace(select=clock.select))
                with device.reader_session():
                    baseline = device.read()
                    assert baseline.kind == Kind.BASELINE
                    started = clock.now
                    fault = device.read()
                    assert clock.now - started == pytest.approx(0.08 + b_seconds, abs=1e-9)
                    assert len(clock.timeouts) == 4 + len(b_steps)  # no other wait
                    assert fault.kind == Kind.FAULT and fault.fault_frame == "B"
                    assert fault.fault == reason
                output = [json.loads(line) for line in device.lines(baseline)]
                output += [json.loads(line) for line in device.lines(fault)]
                output += [json.loads(line) for line in device.final_lines()]
                assert output[-1]["end_reason"] == "signal"
                assert output[-1]["polls"] == {
                    "total": 2, "valid": 1, "failed": {reason: 1}, "frame_b_failed": 1,
                }
                assert output[-1]["rows"] == 0
                assert not [record for record in output if record["record"] == "measurement"]
                support.wait_for(lambda: meter.n_b >= 1, 15, "the request of frame B")
                assert len([request for request in meter.requests if request.address == 0x0022]) == 1

    @pytest.mark.parametrize("chip_n", [4, 0])
    def test_power_is_a_noop_on_the_wire_and_start_writes_only_a_differing_n(
            self, tmp_path, chip_n):
        """The DUT is mains-powered: power on and off send nothing. Without -s the run is
        at N=0 (ADR 0024 A1): start() writes it to a chip at 4, nothing to a chip at 0."""
        with fake_meter(tmp_path, chip_n) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            with opened(config, meter.path) as device:
                before = meter.record.read_bytes()
                assert before
                device.power_on()
                assert meter.record.read_bytes() == before
                device.start()
                started = before + (n_write(0) + CONFIGURATION_READ if chip_n != 0 else b"")
                assert meter.record.read_bytes() == started
                device.power_off()
                assert meter.record.read_bytes() == started

    def test_the_rich_run_preserves_probe_metadata_and_configured_resolution(self, tmp_path, meter):
        config = write_config(tmp_path, device_toml(meter.path))
        with opened(config, meter.path) as device:
            records = [json.loads(line) for line in
                       device.lines(Reading(Kind.BASELINE, time.monotonic_ns(), FRAME_A))]
            assert len(records) == 1
            run = records[0]
            assert (run["record"], run["driver"], run["device"], run["device_sn"]) == (
                "run", "mcp39f", "bench", "bench",
            )
            assert run["resolution"] == {
                "voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.01,
            }
            assert run["meter"] == {
                "model": "MCP39F511N", "id": 3, "version": "0xfb20", "accumulation_n": 4,
                "system_configuration": "0x1b000000", "event_configuration": "0x10000000",
                "status": "0x00f0", "status_flags": [],
            }
            assert run["timestamp"] == {
                "method": "host-monotonic-first-read", "clock": "host", "pps_ptp": False,
            }

    @pytest.mark.parametrize("end", ["signal", "port_lost"])
    @pytest.mark.parametrize("rate", [1, 3])
    def test_the_requested_rate_reaches_the_drivers_epoch_grid(
            self, tmp_path, meter, monkeypatch, rate, end):
        """Up to the last bucket, still open when the run ends (a stop, the port lost)."""
        class Clock:
            def anchor(self):
                return 1_800_000_000_000_000_000, 10_000_000_000

        monkeypatch.setattr("mcp39f.pipeline.SystemClock", Clock)
        config = write_config(tmp_path, device_toml(meter.path))
        with opened(config, meter.path, channels="m0.ch1", rows=rate) as device:
            stamp = 1_000_000_000
            lines = device.lines(Reading(Kind.BASELINE, stamp, FRAME_A))
            for kind, offset in (
                (Kind.RESULT, 100_000_000), (Kind.IDLE, 200_000_000),
                (Kind.RESULT, 450_000_000), (Kind.IDLE, 600_000_000),
                (Kind.RESULT, 800_000_000),
            ):
                lines += device.lines(Reading(kind, stamp + offset, FRAME_A,
                                              FRAME_B if kind is Kind.RESULT else None))
            lines += device.lines(PORT_LOST) if end == "port_lost" else device.final_lines()
            assert device.final_lines() == []
            assert lines[0].startswith('{"t":1799999991.000000,"v":1,"record":"run",')
            summary = json.loads(lines[-1])
            assert (summary["record"], summary["end_reason"], summary["rows"]) == (
                "summary", end, 7 * rate)
            values = [json.loads(line) for line in lines if json.loads(line)["record"] == "measurement"]
            assert values
            assert all(abs(record["t"] * rate - round(record["t"] * rate)) < 3e-6
                       for record in values)
            assert {record["series"] for record in values} == {
                "bench/m0.u1/voltage", "bench/m0.u1/frequency",
                *[f"bench/m0.ch1/{quantity}" for quantity in QUANTITIES],
            }
            expected_times = ([1_799_999_991.0] if rate == 1 else
                              [1_799_999_991.0, 1_799_999_991.333333, 1_799_999_991.666666])
            assert [record["t"] for record in values] == [
                stamp for stamp in expected_times for _ in range(7)
            ]
            assert {record["n"] for record in values} == ({3} if rate == 1 else {1})

    def test_idle_and_results_cross_pickle_and_keep_the_read_timestamp(
            self, tmp_path, meter, monkeypatch):
        config = write_config(tmp_path, device_toml(meter.path))
        with opened(config, meter.path) as device:
            device.power_on()
            device.start()
            with device.reader_session():
                before = time.monotonic_ns()
                baseline = device.read()
                assert baseline.kind == Kind.BASELINE
                assert pickle.loads(pickle.dumps(baseline)) == baseline
                idle = device.read()
                assert idle.kind == Kind.IDLE
                # One tick of the 10 ms grid of N=0 after the first poll, however late that was.
                assert 10_000_000 <= idle.t_mono_ns - before < 400_000_000
                deadline = time.monotonic() + 3
                reading = idle
                while reading.kind != Kind.UNCHANGED and time.monotonic() < deadline:
                    reading = device.read()
                assert reading.kind == Kind.UNCHANGED
                assert pickle.loads(pickle.dumps(reading)) == reading

            class Clock:  # collector backlog (250 ms) must not become measurement latency
                def anchor(self):
                    return 1_800_000_000_000_000_000, reading.t_mono_ns + 250_000_000

            monkeypatch.setattr("mcp39f.pipeline.SystemClock", Clock)
            output = [json.loads(line) for line in device.lines(baseline)]
            output += [json.loads(line) for line in device.lines(reading)]
            output += [json.loads(line) for line in device.final_lines()]
            assert output[0]["record"] == "run"
            assert output[-1]["record"] == "summary"
            assert output[-1]["end_reason"] == "signal"
            values = [record for record in output if record["record"] == "measurement"]
            assert len(values) == 12
            assert [record["series"] for record in values] == [
                "bench/m0.u1/voltage", "bench/m0.u1/frequency",
                *[f"bench/m0.ch{channel}/{quantity}" for channel in (1, 2)
                  for quantity in QUANTITIES],
            ]
            assert {record["seq"] for record in values} == {0}
            assert {record["segment"] for record in values} == {0}
            assert all(record["flags"] == ["UNCHANGED"] for record in values)
            assert {record["t"] for record in values} == {1_799_999_999.75}
            assert values[0]["value"] == 227.8
            assert values[1]["value"] == 49.92
            assert values[2]["value"] == 0.1853
            assert values[7]["value"] == 0.17
            assert device.final_lines() == []
            device.power_off()
        assert descriptors_for(meter.path) == []

    @pytest.mark.parametrize("kind", ["nak", "csfail", "garbage", "silent"])
    def test_communication_faults_are_readings_not_a_lost_port(self, tmp_path, meter, kind):
        config = write_config(tmp_path, device_toml(meter.path))
        with opened(config, meter.path) as device:
            with device.reader_session():
                first = device.read()
                assert first.kind == Kind.BASELINE
                meter.control.write_text(kind, encoding="ascii")
                started = time.monotonic()
                fault = device.read()
                assert time.monotonic() - started < 0.4
                assert fault.kind == Kind.FAULT
                output = [json.loads(line) for line in device.lines(first)]
                output += [json.loads(line) for line in device.lines(fault)]
            output += [json.loads(line) for line in device.final_lines()]
            assert output[-1]["end_reason"] == "signal"
            reason = {"nak": "nak", "csfail": "checksum_failed", "garbage": "bad_reply",
                      "silent": "timeout"}[kind]
            assert output[-1]["polls"] == {
                "total": 2, "valid": 1, "failed": {reason: 1}, "frame_b_failed": 0,
            }

    @pytest.mark.parametrize("error_type", [PortLostError, PortNotFoundError])
    def test_lost_port_marker_pickles_then_reader_raises_and_collector_finishes_once(
            self, tmp_path, meter, monkeypatch, error_type):
        import drivers.mcp39f_adapter as adapter

        config = write_config(tmp_path, device_toml(meter.path))
        with opened(config, meter.path) as device:
            reached_exit = False
            with pytest.raises(DeviceInitError) as exit_error:
                with device.reader_session():
                    first = device.read()
                    assert first.kind == Kind.BASELINE
                    device.lines(first)

                    def fail_poll(poller):
                        raise error_type(str(meter.path), "gone in reader", "replug hint")

                    monkeypatch.setattr(adapter.Poller, "poll", fail_poll)
                    marker = device.read()
                    assert pickle.loads(pickle.dumps(marker)) is marker
                    output = [json.loads(line) for line in device.lines(marker)]
                    assert output[-1]["record"] == "summary"
                    assert output[-1]["end_reason"] == "port_lost"
                    assert sum(record["record"] == "summary" for record in output) == 1
                    assert device.final_lines() == []
                    for _ in range(2):
                        with pytest.raises(DeviceInitError) as caught:
                            device.read()
                        assert caught.value.code == "device_init_failed"
                        assert "gone in reader" in str(caught.value)
                        assert caught.value.hint == "replug hint"
                    reached_exit = True
            assert reached_exit, "the port failure was raised before its marker was consumed"
            assert exit_error.value.code == "device_init_failed"
            # The session's exit reports the run's failure itself (a stop right after the
            # marker leaves the reader's loop without a read that raises it).
            assert (exit_error.value.message, exit_error.value.hint) == (
                caught.value.message, caught.value.hint)

    def test_legacy_is_one_selected_channel_and_cleanup_allows_the_next_run(self, tmp_path, meter):
        config = write_config(tmp_path, device_toml(meter.path))
        with opened(config, meter.path, fmt="legacy", channels="m0.ch2") as device:
            assert device.plain_lines is False
            stamp = time.monotonic_ns()
            assert device.lines(Reading(Kind.BASELINE, stamp, FRAME_A)) == []
            output = device.lines(Reading(Kind.RESULT, stamp + 20_000_000, FRAME_A, FRAME_B))
            assert len(output) == 1
            assert re.fullmatch(r"\d{10}\.\d{6} ; 170\.0000", output[0])
            assert device.final_lines() == []
            device.stop()
            device.close()
            device.close()
        assert descriptors_for(meter.path) == []
        with opened(config, meter.path):
            assert descriptors_for(meter.path)


def first_output(device):
    """The lines of the run's first reading, and the whole output once the run ends."""
    with device.reader_session():
        first = device.read()
    assert isinstance(first, Reading) and first.kind == Kind.BASELINE
    head = records(device.lines(first))
    return head, head + records(device.final_lines())


def read_until(device, output, predicate, what, timeout=5):
    """Read and format until ``predicate(reading, its records)`` holds; a marker ends the
    wait and is returned. Bounded."""
    deadline = time.monotonic() + timeout
    while True:
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        chunk = device.read()
        if not isinstance(chunk, Reading):
            return chunk
        lines = records(device.lines(chunk))
        output += lines
        if predicate(chunk, lines):
            return chunk


def unchanged_readings(count):
    """A ``read_until`` predicate: true at the ``count``-th UNCHANGED reading."""
    seen = []

    def predicate(chunk, _lines):
        seen.append(chunk.kind == Kind.UNCHANGED)
        return sum(seen) >= count

    return predicate


class TestRunStart:
    """ADR 0024 A1/A2: start() sets the N the run's -s picks, writing only when the
    chip holds another; the run record and the run's first reading tell it."""

    @pytest.mark.parametrize("rows,n", N_FOR_RATE)
    def test_start_writes_the_n_its_rate_picks_once_then_reads_it_back(self, tmp_path, rows, n):
        chip_n = (n + 1) % 5  # another N, a different one for each run N
        with fake_meter(tmp_path, chip_n) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            with opened(config, meter.path, rows=rows) as device:
                assert meter.requests() == PROBE
                device.start()
                # One write of the run's N, the configuration read back, nothing else.
                assert meter.requests() == [*PROBE, n_write(n), CONFIGURATION_READ]
                head, output = first_output(device)
            assert head[0]["record"] == "run"
            assert head[0]["meter"]["accumulation_n"] == n
            if rows is None:  # carried by the run's first reading
                assert [record["record"] for record in head] == ["run", "event"]
            assert n_set_events(output) == [(chip_n, n, 0)]
            assert output[-1]["record"] == "summary"
            assert output[-1]["events"]["accumulation_n_set"] == 1
            # A second run on the same chip finds the run's N there: nothing written.
            with opened(config, meter.path, rows=rows) as device:
                before = meter.requests()
                assert before[-3:] == PROBE
                device.start()
                assert meter.requests() == before
                head, output = first_output(device)
            assert head[0]["meter"]["accumulation_n"] == n
            assert n_set_events(output) == []
            assert "accumulation_n_set" not in output[-1]["events"]

    @pytest.mark.parametrize("rows,n", N_FOR_RATE)
    def test_start_sends_nothing_when_the_chip_holds_the_runs_n(self, tmp_path, rows, n):
        with fake_meter(tmp_path, n) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            with opened(config, meter.path, rows=rows) as device:
                device.start()
                assert meter.requests() == PROBE
                head, output = first_output(device)
            assert head[0]["meter"]["accumulation_n"] == n
            if rows is None:
                assert [record["record"] for record in head] == ["run"]
            assert n_set_events(output) == []
            assert output[-1]["record"] == "summary"
            assert "accumulation_n_set" not in output[-1]["events"]

    @pytest.mark.parametrize("chip_n,rows,n", [(4, None, 0), (0, 3, 4)],
                             ids=["chip4-run0", "chip0-run4"])
    def test_a_steady_run_finds_its_own_n_at_every_guard_read(
            self, tmp_path, support, chip_n, rows, n):
        """The detection runs at the N the start wrote, not the one the probe read: with
        a steady input every UNCHANGED reading's N read finds the run's N, so nothing is
        written after the start's write, through several UNCHANGED deadlines."""
        readings = []
        with support.PtyMeter(support.make_image(accumulation_n=chip_n)) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            with opened(config, meter.path, rows=rows) as device:
                device.start()
                with device.reader_session():
                    deadline = time.monotonic() + 1.5
                    while time.monotonic() < deadline:
                        readings.append(device.read())
                output = [record for reading in readings
                          for record in records(device.lines(reading))]
                output += records(device.final_lines())
        requests = wire_requests(bytes(meter.received))
        assert requests[:5] == [*PROBE, n_write(n), CONFIGURATION_READ]
        assert [request for request in requests[5:] if request in N_WRITES] == []
        assert meter.writes() == [bytes([n, 0])]
        reads = configuration_reads(meter)
        guard = reads[2:]  # after the probe's and the read-back
        assert len(guard) >= 2, "fewer than two UNCHANGED deadlines: the test proves nothing"
        assert [n_shown(request.reply) for request in reads[1:]] == [n] * (len(reads) - 1)
        assert meter.accumulation_n() == n
        assert all(isinstance(reading, Reading) for reading in readings)
        assert sum(reading.kind == Kind.UNCHANGED for reading in readings) >= 2
        assert not [reading for reading in readings if reading.kind == Kind.RESULT]
        assert output[0]["meter"]["accumulation_n"] == n
        assert n_set_events(output) == [(chip_n, n, 0)]
        assert output[-1]["results"]["changed"] == 0

    def test_the_starts_event_rides_a_first_poll_that_fails_and_only_that_one(
            self, tmp_path, support):
        """ADR 0024 A1: the run start's write is carried by the run's first reading,
        whatever it is: here a failed poll (frame A unanswered), then a second failed
        poll that must not carry it again; the run then answers at the N set."""
        readings = []
        plan = support.Plan(a={1: "silent", 2: "silent"})  # 0 is the probe's frame A
        with support.PtyMeter(support.make_image(accumulation_n=4), plan=plan) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            with opened(config, meter.path) as device:
                device.start()
                with device.reader_session():
                    deadline = time.monotonic() + 5
                    while not any(r.kind == Kind.BASELINE for r in readings):
                        assert time.monotonic() < deadline, "no answer after the two faults"
                        readings.append(device.read())
                head = records(device.lines(readings[0]))
                output = head + [record for reading in readings[1:]
                                 for record in records(device.lines(reading))]
                output += records(device.final_lines())
        assert [(r.kind, r.fault) for r in readings[:2]] == [(Kind.FAULT, "timeout")] * 2
        assert [r.n_set for r in readings] == [(4, 0)] + [None] * (len(readings) - 1)
        assert head[0]["record"] == "run" and head[0]["meter"]["accumulation_n"] == 0
        assert n_set_events(head) == [(4, 0, 0)]
        assert n_set_events(output) == [(4, 0, 0)]
        assert output[-1]["record"] == "summary"
        assert output[-1]["events"]["accumulation_n_set"] == 1
        assert output[-1]["polls"]["failed"] == {"timeout": 2}
        assert meter.writes() == [bytes([0, 0])]
        assert [n_shown(request.reply) for request in configuration_reads(meter)][1:] == [0] * (
            len(configuration_reads(meter)) - 1)

    # (Plan of the pty meter, -s, requests after the probe, what the message names)
    START_FAILURES = {
        "write-nak": ({"w": {0: "nak"}}, None, [n_write(0)], "got 15 (nak)"),
        "write-csfail": ({"w": {0: "csfail"}}, None, [n_write(0)], "got 51 (checksum_failed)"),
        "write-garbage": ({"w": {0: "garbage"}}, None, [n_write(0)], "got ff (bad_reply)"),
        "write-silent": ({"w": {0: "silent"}}, None, [n_write(0)], "got no answer"),
        "write-nak-s6": ({"w": {0: "nak"}}, 6, [n_write(3)], "parameter 3 got 15 (nak)"),
        "readback-timeout": ({"conf": {1: "silent"}}, None, [n_write(0), CONFIGURATION_READ],
                             "(timeout)"),
        "readback-csfail": ({"conf": {1: "csfail"}}, None, [n_write(0), CONFIGURATION_READ],
                            "(checksum_failed)"),
        "readback-old-n": ({"w": {0: "ignored"}}, None, [n_write(0), CONFIGURATION_READ],
                           "the chip holds 4"),
        "readback-other-n": ({"conf_n": {1: 2}}, None, [n_write(0), CONFIGURATION_READ],
                             "the chip holds 2"),
        "readback-high-byte": ({"conf_n": {1: 0x0100}}, None, [n_write(0), CONFIGURATION_READ],
                               "the chip holds 256"),
        "port-gone": ({"w": {0: "unplug"}}, None, [n_write(0)], "request failed"),
    }

    @pytest.mark.parametrize("case", list(START_FAILURES))
    def test_a_failed_start_is_device_init_failed_releases_the_port_and_sends_nothing_more(
            self, tmp_path, support, case):
        plan, rows, after, named = copy.deepcopy(self.START_FAILURES[case])
        with support.PtyMeter(support.make_image(accumulation_n=4),
                              plan=support.Plan(**plan)) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            device = load_driver("mcp39f").open(info(meter.path), settings(config, rows=rows))
            assert port_fds(meter)
            with pytest.raises(DeviceInitError) as caught:
                device.start()
            assert caught.value.code == "device_init_failed"
            assert str(meter.path) in caught.value.message
            assert named in caught.value.message
            if case == "port-gone":
                assert caught.value.hint == HINT_LOST
            else:  # mapped as open's probe failures: the mains hint is a silent ID probe's only
                assert caught.value.hint is None
            assert port_fds(meter) == []
            time.sleep(0.05)
            assert wire_requests(bytes(meter.received)) == [*PROBE, *after]
            device.stop()  # safe after a failed start
            device.close()
            device.close()
            assert wire_requests(bytes(meter.received)) == [*PROBE, *after]

    def test_a_missing_port_at_the_start_is_device_not_found(self, tmp_path, support, monkeypatch):
        """ADR 0024 A2: a failed start is device_init_failed, a missing port
        device_not_found (injected: the transport reports a vanished tty as lost)."""
        def gone(port, n):
            raise PortNotFoundError(port.path, "cannot open: No such file or directory",
                                    "check the port path")

        with support.PtyMeter(support.make_image(accumulation_n=4)) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            device = load_driver("mcp39f").open(info(meter.path), settings(config))
            monkeypatch.setattr(SerialPort, "write_accumulation_n", gone)
            with pytest.raises(DeviceNotFoundError) as caught:
                device.start()
            assert caught.value.code == "device_not_found"
            assert caught.value.message == (
                f"{meter.path}: cannot open: No such file or directory")
            assert caught.value.hint == "check the port path"
            assert port_fds(meter) == []
            device.close()
            assert wire_requests(bytes(meter.received)) == PROBE

    @pytest.mark.parametrize("sent", [False, True], ids=["before-the-frame", "after-the-frame"])
    def test_a_keyboard_interrupt_in_the_write_propagates_and_releases_the_port(
            self, tmp_path, support, monkeypatch, sent):
        error = KeyboardInterrupt()
        real = SerialPort.write_accumulation_n

        def interrupted(port, n):
            if sent:
                real(port, n)
            raise error

        with support.PtyMeter(support.make_image(accumulation_n=4)) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            device = load_driver("mcp39f").open(info(meter.path), settings(config))
            monkeypatch.setattr(SerialPort, "write_accumulation_n", interrupted)
            with pytest.raises(KeyboardInterrupt) as caught:
                device.start()
            monkeypatch.setattr(SerialPort, "write_accumulation_n", real)
            assert caught.value is error
            assert port_fds(meter) == []
            device.stop()
            device.close()
            time.sleep(0.05)
            expected = [*PROBE, n_write(0)] if sent else PROBE
            assert wire_requests(bytes(meter.received)) == expected

    @pytest.mark.parametrize("failure", ["write-nak", "interrupt"])
    def test_a_close_failing_after_a_failed_start_lets_the_first_exception_go_on(
            self, tmp_path, support, monkeypatch, failure):
        """A failed start releases the port; when that close fails too, the start's own
        failure is the one that goes on (the first exception; an interrupt by identity)."""
        error = KeyboardInterrupt()
        real_close = SerialPort.close
        closes = []

        def failing_close(port):
            real_close(port)
            closes.append(port)
            raise OSError(errno.EIO, "close failed")

        def interrupted(port, n):
            raise error

        plan = support.Plan(w={0: "nak"}) if failure == "write-nak" else support.Plan()
        with support.PtyMeter(support.make_image(accumulation_n=4), plan=plan) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            device = load_driver("mcp39f").open(info(meter.path), settings(config))
            if failure == "interrupt":
                monkeypatch.setattr(SerialPort, "write_accumulation_n", interrupted)
            monkeypatch.setattr(SerialPort, "close", failing_close)
            try:
                with pytest.raises((DeviceInitError, KeyboardInterrupt)) as caught:
                    device.start()
            finally:
                monkeypatch.setattr(SerialPort, "close", real_close)
            assert closes, "the port was not released"
            if failure == "interrupt":
                assert caught.value is error
            else:
                assert isinstance(caught.value, DeviceInitError)
                assert caught.value.code == "device_init_failed"
                assert "got 15 (nak)" in caught.value.message
            assert port_fds(meter) == []
            device.close()


class TestRunGuard:
    """ADR 0024 A1/A2 mid-run: the restart guard re-writes the run's N after a chip
    restart; a chip N outside 0..4 ends the run with an error, as a lost port does."""

    @pytest.mark.parametrize("new_n", [5, 255, 256])
    def test_a_chip_n_outside_0_to_4_mid_run_ends_it_with_one_error_summary(
            self, tmp_path, support, new_n):
        with support.PtyMeter(support.make_image(accumulation_n=0)) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            with opened(config, meter.path) as device:
                device.start()
                output = []
                reached_exit = False
                with pytest.raises(DeviceInitError) as exit_error:
                    with device.reader_session():
                        read_until(device, output, unchanged_readings(2), "2 UNCHANGED")
                        rows_before = [r for r in output if r["record"] == "measurement"]
                        assert rows_before
                        meter.image[0xA8:0xAA] = new_n.to_bytes(2, "little")  # a chip restart
                        marker = read_until(device, output, lambda *_: False, "the marker")
                        assert not isinstance(marker, Reading)
                        assert pickle.loads(pickle.dumps(marker)) is marker
                        sent = len(meter.requests)
                        ending = records(device.lines(marker))
                        assert ending[-1]["record"] == "summary"
                        assert ending[-1]["end_reason"] == "error"
                        output += ending
                        assert sum(record["record"] == "summary" for record in output) == 1
                        rows = [record for record in output if record["record"] == "measurement"]
                        assert rows[:len(rows_before)] == rows_before
                        assert output[-1]["rows"] == len(rows)
                        assert device.final_lines() == []
                        for _ in range(2):
                            with pytest.raises(DeviceInitError) as caught:
                                device.read()
                            assert caught.value.code == "device_init_failed"
                            message = caught.value.message
                            assert str(meter.path) in message
                            assert names_value(message.replace(str(meter.path), ""), new_n)
                        time.sleep(0.05)
                        assert len(meter.requests) == sent  # nothing polled after the error
                        reached_exit = True
                assert reached_exit, "the error was raised before its marker was consumed"
                assert exit_error.value.code == "device_init_failed"
                # The session's exit reports the run's failure itself, as read() does.
                assert (exit_error.value.message, exit_error.value.hint) == (
                    caught.value.message, caught.value.hint)
        assert meter.writes() == []  # never written, at the start or after
        assert n_shown(configuration_reads(meter)[-1].reply) == new_n
        assert meter.requests[-1].raw == CONFIGURATION_READ

    def test_a_chip_back_at_4_mid_run_gets_the_runs_n_again_and_the_run_goes_on(
            self, tmp_path, support):
        with support.PtyMeter(support.make_image(accumulation_n=0)) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            with opened(config, meter.path) as device:
                device.start()
                output = []
                with device.reader_session():
                    read_until(device, output, unchanged_readings(2), "2 UNCHANGED")
                    assert meter.writes() == []
                    meter.image[0xA8:0xAA] = (4).to_bytes(2, "little")  # a restart reloads 4
                    rewrite = read_until(device, output, lambda _, lines: n_set_events(lines),
                                         "the re-write")
                    assert isinstance(rewrite, Reading)
                    rewritten = len(output)
                    again = read_until(device, output, unchanged_readings(2), "UNCHANGED again")
                    assert isinstance(again, Reading)
                output += records(device.final_lines())
        assert meter.writes() == [bytes([0, 0])]
        assert meter.accumulation_n() == 0
        requests = wire_requests(bytes(meter.received))
        k = requests.index(n_write(0))
        assert requests[k - 2:k + 2] == [FRAME_A_READ, CONFIGURATION_READ, n_write(0),
                                         CONFIGURATION_READ]
        reads = configuration_reads(meter)
        assert 4 in [n_shown(request.reply) for request in reads]
        (event,) = n_set_events(output)
        assert event[:2] == (4, 0)
        before = [r["segment"] for r in output[:rewritten] if r["record"] == "measurement"]
        later = [r for r in output[rewritten:] if r["record"] == "measurement"]
        assert before and later
        assert event[2] > max(before)
        assert all(r["segment"] >= event[2] for r in later)
        assert output[-1]["record"] == "summary" and output[-1]["end_reason"] == "signal"
        assert output[-1]["events"]["accumulation_n_set"] == 1


def monitor_command(config, *options):
    return [sys.executable, str(REPO / "monitor.py"), "--driver", "mcp39f",
            "--driver-config", str(config), *options]


def run_monitor(directory, config, *options, timeout=30):
    """``monitor.py`` in a session of its own, bounded: (exit code, stdout, stderr, the
    session id, which its workers keep)."""
    child = subprocess.Popen(monitor_command(config, *options), cwd=directory,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             start_new_session=True)
    try:
        stdout, stderr = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.communicate(timeout=5)
        pytest.fail("monitor.py did not end")
    return child.returncode, stdout, stderr, child.pid


def error_lines(stderr):
    return [line for line in stderr.splitlines() if line.startswith("error[")]


class TestMonitorEndToEnd:
    @pytest.mark.parametrize("fmt,channels", [("legacy", "m0.ch2"), ("rich", "m0.ch1,m0.ch2")])
    def test_a_timed_file_run_emits_its_format_and_removes_the_pid(self, tmp_path, meter, fmt, channels):
        config = write_config(tmp_path, device_toml(meter.path))
        output = tmp_path / "records.txt"
        result = subprocess.run(
            monitor_command(config, "--format", fmt, "--channels", channels, "-t", "1",
                            "-f", str(output)), cwd=tmp_path, capture_output=True, text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        lines = output.read_text().splitlines()
        assert lines
        if fmt == "legacy":
            assert all(re.fullmatch(r"\d{10}\.\d{6} ; 170\.0000 ", line) for line in lines)
        else:
            records = [json.loads(line) for line in lines]
            assert records[0]["record"] == "run"
            assert records[0]["meter"]["id"] == 3
            assert records[0]["resolution"] == {
                "voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.01,
            }
            measurements = [record for record in records if record["record"] == "measurement"]
            assert measurements, "rich output ended without any measurement"
            assert {record["series"] for record in measurements} == {
                "bench/m0.u1/voltage", "bench/m0.u1/frequency",
                *[f"bench/m0.ch{channel}/{quantity}" for channel in (1, 2)
                  for quantity in QUANTITIES],
            }
            assert all(line.endswith("}") for line in lines)
            assert records[-1]["record"] == "summary"
            assert records[-1]["end_reason"] == "signal"
            assert records[-1]["rows"] == len([r for r in records if r["record"] == "measurement"])
            assert sum(r["record"] == "summary" for r in records) == 1
        assert not (tmp_path / "process.pid").exists()

    def test_check_releases_the_named_device_without_a_run(self, tmp_path, meter):
        config = write_config(tmp_path, device_toml(meter.path))
        result = subprocess.run(
            monitor_command(config, "--format", "rich", "--device", "bench", "--check"),
            cwd=tmp_path, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == f"ok: mcp39f/MCP39F511N: serial bench at {meter.path}\n"
        assert not (tmp_path / "process.pid").exists()

    @pytest.mark.parametrize("chip_n,rate", [
        (4, None), (4, "30"), (0, "3"), (2, None), (4, "3"), (1, "50"),
    ])
    def test_check_only_reads_whatever_the_chips_n_and_the_rate(self, tmp_path, chip_n, rate):
        """ADR 0024 A1/A2: --check opens the unit and stays read-only, even when the
        run its -s describes would write another N."""
        with fake_meter(tmp_path, chip_n) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            rate_option = [] if rate is None else ["-s", rate]
            result = subprocess.run(
                monitor_command(config, "--format", "rich", "--device", "bench", "--check",
                                *rate_option),
                cwd=tmp_path, capture_output=True, text=True, timeout=15,
            )
            assert result.returncode == 0, result.stderr
            assert result.stdout == f"ok: mcp39f/MCP39F511N: serial bench at {meter.path}\n"
            assert meter.requests() == PROBE
        assert not (tmp_path / "process.pid").exists()

    @pytest.mark.parametrize("mode", ["check", "run"])
    @pytest.mark.parametrize("chip_n", [5, 255, 256])
    def test_a_chip_n_outside_0_to_4_fails_the_check_and_the_run_without_a_write(
            self, tmp_path, chip_n, mode):
        output = tmp_path / "records.ndjson"
        options = ["--check"] if mode == "check" else ["-t", "5", "-f", str(output)]
        with fake_meter(tmp_path, chip_n) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            code, stdout, stderr, session = run_monitor(tmp_path, config, "--format", "rich",
                                                        *options)
            assert code == 1, stdout + stderr
            (error,) = error_lines(stderr)
            assert error.startswith("error[device_init_failed]: mcp39f")
            assert str(meter.path) in error
            assert names_value(error.split(str(meter.path), 1)[1], chip_n), error
            assert "ok:" not in stdout
            assert meter.requests() == PROBE
        assert session_processes(session) == []
        assert not (tmp_path / "process.pid").exists()
        assert not output.exists() or output.read_text() == ""

    @pytest.mark.parametrize("mode", ["check", "run"])
    @pytest.mark.parametrize("rate", ["0", "51"])
    def test_a_rate_outside_1_to_50_is_refused_before_a_byte(self, tmp_path, meter, rate, mode):
        output = tmp_path / "records.ndjson"
        options = ["--check"] if mode == "check" else ["-t", "5", "-f", str(output)]
        config = write_config(tmp_path, device_toml(meter.path))
        result = subprocess.run(
            monitor_command(config, "--format", "rich", "-s", rate, *options),
            cwd=tmp_path, capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 1, result.stdout + result.stderr
        if rate == "51":
            assert error_lines(result.stderr) == [
                "error[invalid_configuration]: mcp39f: the -s (rows per second) value must be "
                "between 1 and 50, got 51"
            ]
        assert meter.record.read_bytes() == b""
        assert not (tmp_path / "process.pid").exists()
        assert not output.exists() or output.read_text() == ""

    @pytest.mark.parametrize("chip_n,rate,n", [
        (4, None, 0), (0, "3", 4), (0, None, 0), (3, "6", 3),
    ], ids=["chip4-run0", "chip0-s3", "chip0-run0", "chip3-s6"])
    def test_a_run_sets_its_n_before_the_workers_fork_and_keeps_it(
            self, tmp_path, support, chip_n, rate, n):
        """ADR 0024 A2: start() runs before the collector and the reader fork, so the
        run record (the collector's) shows the N in force and the detection (the
        reader's) runs at it: its guard reads find that N and write nothing more."""
        output = tmp_path / "records.ndjson"
        rate_option = [] if rate is None else ["-s", rate]
        with support.PtyMeter(support.make_image(accumulation_n=chip_n)) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            code, stdout, stderr, session = run_monitor(
                tmp_path, config, "--format", "rich", "-t", "2", "-f", str(output), *rate_option)
            assert code == 0, stdout + stderr
            SerialPort(meter.path).close()  # released: not held exclusively
        assert session_processes(session) == []
        assert not (tmp_path / "process.pid").exists()
        wrote = chip_n != n
        start = [n_write(n), CONFIGURATION_READ] if wrote else []
        requests = wire_requests(bytes(meter.received))
        assert requests[:3 + len(start)] == [*PROBE, *start]
        assert [request for request in requests[3 + len(start):] if request in N_WRITES] == []
        assert meter.accumulation_n() == n
        later = configuration_reads(meter)[1:]  # the read-back, then the guard's reads
        assert len(later) >= (2 if wrote else 1), "no guard read: the test proves nothing"
        assert [n_shown(request.reply) for request in later] == [n] * len(later)
        lines = records(output.read_text().splitlines())
        assert lines[0]["record"] == "run"
        assert lines[0]["meter"]["accumulation_n"] == n
        assert lines[0]["rows_per_s"] == (None if rate is None else int(rate))
        assert [record for record in lines if record["record"] == "measurement"]
        summary = lines[-1]
        assert summary["record"] == "summary"
        assert sum(record["record"] == "summary" for record in lines) == 1
        if wrote:
            assert n_set_events(lines) == [(chip_n, n, 0)]
            if rate is None:  # carried by the run's first reading
                assert (lines[1]["record"], lines[1]["event"]) == ("event", "accumulation_n_set")
            assert summary["events"]["accumulation_n_set"] == 1
        else:
            assert n_set_events(lines) == []
            assert "accumulation_n_set" not in summary["events"]

    @pytest.mark.parametrize("case", ["write-nak", "readback-other-n", "port-gone"])
    def test_a_failed_start_exits_1_with_no_worker_pid_file_or_output_line(
            self, tmp_path, support, case):
        plan, rows, after, named = copy.deepcopy(TestRunStart.START_FAILURES[case])
        assert rows is None
        output = tmp_path / "records.ndjson"
        with support.PtyMeter(support.make_image(accumulation_n=4),
                              plan=support.Plan(**plan)) as meter:
            config = write_config(tmp_path, device_toml(meter.path))
            code, stdout, stderr, session = run_monitor(
                tmp_path, config, "--format", "rich", "-t", "5", "-f", str(output))
            assert code == 1, stdout + stderr
            if not meter.unplugged:  # an unplugged pty is gone with its path
                SerialPort(meter.path).close()  # released: not held exclusively
        assert session_processes(session) == []
        (error,) = error_lines(stderr)
        assert error.startswith("error[device_init_failed]: mcp39f")
        assert str(meter.path) in error and named in error
        if case == "port-gone":  # the driver's hint reaches the user
            assert f"hint: {HINT_LOST}" in stderr.splitlines()
        assert "Traceback" not in stderr
        assert not (tmp_path / "process.pid").exists()
        assert not output.exists() or output.read_text() == ""
        assert wire_requests(bytes(meter.received)) == [*PROBE, *after]

    def test_a_restart_mid_run_is_rewritten_and_an_n_outside_0_to_4_ends_the_run(
            self, tmp_path, support):
        """ADR 0024 A2 through the real workers: the reader's guard re-writes the run's
        N after a restart (the run goes on), then a chip N outside 0..4 ends the output
        with one summary, end_reason error, and monitor.py with device_init_failed."""
        lines = []

        def read_until(stream, predicate, what):
            while True:
                line = stream.readline()
                assert line, f"the output ended before {what}"
                lines.append(json.loads(line))
                if predicate(lines[-1]):
                    return

        with support.PtyMeter(support.make_image(accumulation_n=0)) as meter, \
                socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(10)
            host, port = listener.getsockname()
            config = write_config(tmp_path, device_toml(meter.path))
            child = subprocess.Popen(
                monitor_command(config, "--format", "rich", "--output-addr", f"{host}:{port}"),
                cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True,
            )
            try:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(10)
                    with connection.makefile("rb") as stream:
                        read_until(stream, lambda r: r["record"] == "measurement", "a row")
                        assert len(session_processes(child.pid)) >= 2  # control: workers run
                        meter.image[0xA8:0xAA] = (4).to_bytes(2, "little")  # a restart
                        read_until(stream, lambda r: r["record"] == "event"
                                   and r["event"] == "accumulation_n_set", "the re-write")
                        rewritten = len(lines)
                        read_until(stream, lambda r: r["record"] == "measurement",
                                   "a row after the re-write")
                        meter.image[0xA8:0xAA] = (5).to_bytes(2, "little")
                        lines.extend(json.loads(line) for line in stream)
                stdout, stderr = child.communicate(timeout=15)
            finally:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.communicate(timeout=5)
        assert child.returncode == 1, stdout + stderr
        (error,) = error_lines(stderr)
        assert error.startswith("error[device_init_failed]: mcp39f")
        assert str(meter.path) in error
        assert names_value(error.split(str(meter.path), 1)[1], 5), error
        assert session_processes(child.pid) == []
        assert not (tmp_path / "process.pid").exists()
        assert meter.writes() == [bytes([0, 0])]
        (event,) = n_set_events(lines)
        assert event[:2] == (4, 0) and event[2] >= 1
        assert [r for r in lines[rewritten:] if r["record"] == "measurement"]
        assert lines[-1]["record"] == "summary" and lines[-1]["end_reason"] == "error"
        assert sum(record["record"] == "summary" for record in lines) == 1
        assert lines[-1]["rows"] == sum(record["record"] == "measurement" for record in lines)
        assert lines[-1]["events"]["accumulation_n_set"] == 1

    def test_an_unknown_named_device_is_refused_without_probe(self, tmp_path, meter):
        config = write_config(tmp_path, device_toml(meter.path))
        result = subprocess.run(
            monitor_command(config, "--format", "rich", "--device", "other", "--check"),
            cwd=tmp_path, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 1
        assert "error[device_not_found]" in result.stderr
        assert "other" in result.stderr and "bench" in result.stderr
        assert meter.record.read_bytes() == b""

    @pytest.mark.parametrize("ending", ["stop", "port-lost"])
    def test_a_tcp_run_flushes_and_closes_after_stop_or_port_loss(self, tmp_path, meter, ending):
        config = write_config(tmp_path, device_toml(meter.path))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(5)
            host, port = listener.getsockname()
            child = subprocess.Popen(
                monitor_command(config, "--format", "rich", "--output-addr", f"{host}:{port}"),
                cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(5)
                    with connection.makefile("rb") as stream:
                        records = []
                        while not any(record["record"] == "measurement" for record in records):
                            line = stream.readline()
                            assert line, "run ended before its first measurement"
                            records.append(json.loads(line))
                        if ending == "stop":
                            stopped = subprocess.run(
                                [sys.executable, str(REPO / "monitor.py"), "--stop"], cwd=tmp_path,
                                capture_output=True, text=True, timeout=10,
                            )
                            assert stopped.returncode == 0, stopped.stdout + stopped.stderr
                        else:
                            meter.child.terminate()
                            meter.child.wait(timeout=5)
                        records += [json.loads(line) for line in stream]
                stdout, stderr = child.communicate(timeout=10)
                assert child.returncode == (0 if ending == "stop" else 1), stdout + stderr
                assert records[0]["record"] == "run"
                assert records[-1]["record"] == "summary"
                assert records[-1]["end_reason"] == ("signal" if ending == "stop" else "port_lost")
                assert records[-1]["rows"] == sum(r["record"] == "measurement" for r in records)
                assert sum(r["record"] == "summary" for r in records) == 1
                assert not (tmp_path / "process.pid").exists()
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=5)


class TestInstallationStates:
    @pytest.mark.parametrize("blocked,code,hint", [
        ("mcp39f", "driver_not_installed", "git submodule update --init mcp39f"),
        ("serial", "driver_dependency_missing", "uv sync --extra mcp39f"),
    ])
    def test_real_adapter_load_reports_the_missing_piece(self, blocked, code, hint):
        script = "\n".join([
            "import sys", f"sys.modules[{blocked!r}] = None",
            "from drivers.registry import load_driver",
            "from drivers.errors import MonitoringDriverError",
            "try:", "    load_driver('mcp39f')", "except MonitoringDriverError as error:",
            "    print(error.code)", "    print(error.hint)", "else:", "    raise SystemExit(3)",
        ])
        result = subprocess.run([sys.executable, "-c", script], cwd=REPO, capture_output=True,
                                text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert lines[0] == code
        assert lines[1].startswith(hint)

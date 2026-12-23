"""Unit tests for the PPK2 adapter (drivers/ppk2_adapter.py, ADR 0013 S3, S4): its Driver and Device, and the open path.

Hardware-free: the opened PPK2_API is the fake of ppk2_support.py, which records
the commands it receives. The functions the adapter wraps (detection, open,
calibration, stty) are tested at the end of this module; the decode on real
captured reads is pinned by the golden master (test_golden_master.py).
"""

import io
import json
import logging
import multiprocessing
import os
import signal
import struct
import subprocess
import termios
from types import SimpleNamespace

import pytest
from serial import PortNotOpenError, SerialException, SerialTimeoutException

import monitor
from drivers import ppk2_adapter
from drivers.base import DeviceInfo, DeviceSettings
from drivers.errors import DeviceInitError, DeviceNotFoundError
from drivers.ppk2_adapter import DRIVER, Ppk2Device
from drivers.registry import load_driver
from limits import MODES, VOLTAGE_MAX_MV, VOLTAGE_MIN_MV
from ppk2 import PPK2_API, PPK2ConfigurationError
from ppk2_support import FakeDevice

INFO = DeviceInfo(driver="ppk2", model="PPK2", serial="E6F6FC62", location="/dev/ttyACM0")


class Port:
    """The serial port of a real PPK2_API; answers its n-th metadata request with ``answers[n]``."""

    def __init__(self, answers):
        self.answers = answers
        self.requests = 0
        self.pending = b""

    @property
    def in_waiting(self):
        return len(self.pending)

    def write(self, data):
        if data == b"\x19":  # GET_META_DATA
            self.pending += self.answers[self.requests].encode()
            self.requests += 1

    def read(self, size):
        data, self.pending = self.pending[:size], self.pending[size:]
        return data

    def reset_input_buffer(self):
        self.pending = b""

    def close(self):
        pass


@pytest.fixture
def real_api(monkeypatch):
    """Open a real PPK2_API on a Port with the given metadata answers, its voltage set."""
    def open_api(*answers):
        monkeypatch.setattr("ppk2.ppk2.EfficientSerial", lambda port, **kwargs: Port(answers))
        api = PPK2_API("/dev/ttyACM0")
        api.set_source_voltage(3300)  # without one, no sample decodes
        return api

    return open_api


class TestRegistration:
    def test_load_driver_returns_the_adapter_driver(self):
        # The real registry entry and the real import, PPK2 driver included.
        assert load_driver("ppk2") is DRIVER

    def test_named_as_registered(self):
        assert DRIVER.name == "ppk2"

    def test_capabilities(self):
        # The rate of the ADR 0013 contract, and the bounds the CLI enforces.
        capabilities = DRIVER.capabilities
        assert capabilities.sample_rate_hz == 100_000
        assert capabilities.modes == MODES
        assert capabilities.source_voltage_mv == (VOLTAGE_MIN_MV, VOLTAGE_MAX_MV)
        assert capabilities.dut_power_control is True


class TestDetect:
    def test_reports_every_unit_detect_ppk2_found(self, monkeypatch):
        monkeypatch.setattr(ppk2_adapter, "detect_ppk2",
                            lambda: [("/dev/ttyACM0", "E6F6FC62"), ("/dev/ttyACM1", "0A1B2C3D")])
        assert DRIVER.detect() == [
            INFO, DeviceInfo(driver="ppk2", model="PPK2", serial="0A1B2C3D", location="/dev/ttyACM1"),
        ]

    def test_reports_none_when_none_is_connected(self, monkeypatch):
        monkeypatch.setattr(ppk2_adapter, "detect_ppk2", lambda: [])
        assert DRIVER.detect() == []


class TestOpen:
    @pytest.fixture
    def opened(self, monkeypatch):
        """Make open_ppk2 succeed on a fake device; return (device, units opened)."""
        device = FakeDevice()
        ports = []

        def open_ppk2(port, serial):
            ports.append((port, serial))
            return device, port

        monkeypatch.setattr(ppk2_adapter, "open_ppk2", open_ppk2)
        return device, ports

    def test_opens_the_detected_port_and_serial(self, opened):
        api, ports = opened
        device = DRIVER.open(INFO, DeviceSettings(mode="ampere_meter", source_voltage_mv=3300))
        assert ports == [("/dev/ttyACM0", "E6F6FC62")]
        assert isinstance(device, Ppk2Device) and device.api is api

    @pytest.mark.parametrize("mode, command", [
        ("ampere_meter", "use_ampere_meter"),
        ("source_meter", "use_source_meter"),
    ])
    def test_applies_voltage_then_mode_and_leaves_the_dut_unpowered(self, opened, mode, command):
        # The commands monitor.py sent before S3, in its order; DUT power waits
        # for power_on().
        api, _ = opened
        DRIVER.open(INFO, DeviceSettings(mode=mode, source_voltage_mv=3300))
        assert api.commands == [("set_source_voltage", 3300), (command,)]


# The PPK2's commands as bytes on the wire: the opcode, then its arguments.
CALIBRATION_READ = [b"\x07", b"\x19"]  # AVERAGE_STOP, GET_META_DATA
REGULATOR_SET = b"\x0d"
VOLTAGE_3300 = b"\x0d\x0c\xe4"
VOLTAGE_5000 = b"\x0d\x13\x88"  # the command line's default
SET_POWER_MODE = b"\x11"
AMPERE_METER = b"\x11\x01"
SOURCE_METER = b"\x11\x02"
DUT_ON = b"\x0c\x01"
DUT_OFF = b"\x0c\x00"
START = b"\x06"  # AVERAGE_START
STOP = b"\x07"  # AVERAGE_STOP
RESET = b"\x20"
EVERY_COMMAND = frozenset(bytes([opcode]) for opcode in range(256))
# How a command that fails may release the unit: explicitly, in the teardown's
# order, or by the driver's own reset, which may not have come yet.
RELEASES = ([], [DUT_OFF], [RESET], [DUT_OFF, RESET])

MODE_COMMANDS = [pytest.param("ampere_meter", AMPERE_METER, id="ampere"),
                 pytest.param("source_meter", SOURCE_METER, id="source")]


class RefusingPort(Port):
    """A Port recording every write it is given; it raises ``error`` on the commands in ``refused``.

    A command is refused by its opcode, whatever its arguments, or as a whole.
    """

    def __init__(self, answers, refused, error):
        super().__init__(answers)
        self.refused = refused
        self.error = error
        self.writes = []
        self.closed = False

    def write(self, data):
        self.writes.append(bytes(data))
        if data[:1] in self.refused or data in self.refused:
            raise self.error
        super().write(data)
        return len(data)

    def close(self):
        self.closed = True


@pytest.fixture
def unit(monkeypatch):
    """INFO's PPK2, on the real PPK2_API and open path; ``refused``/``error`` set its ports' failures.

    ``ports`` and ``apis`` list what was opened. Time is simulated.
    """
    unit = SimpleNamespace(refused=frozenset(), error=None, ports=[], apis=[])
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    def open_port(port, **kwargs):
        assert port == INFO.location
        unit.ports.append(RefusingPort(["Calibrated: 0\nR0: 1001.5\nEND\n"], unit.refused, unit.error))
        unit.ports[-1].options = kwargs
        return unit.ports[-1]

    class Api(PPK2_API):
        list_devices = staticmethod(lambda: [(INFO.location, INFO.serial)])

        def __init__(self, port, **kwargs):
            super().__init__(port, **kwargs)
            unit.apis.append(self)

    clock = SimpleNamespace(sleep=sleep, time=lambda: now[0])
    monkeypatch.setattr("ppk2.ppk2.time", clock)
    monkeypatch.setattr(ppk2_adapter, "time", clock)
    monkeypatch.setattr("ppk2.ppk2.EfficientSerial", open_port)
    monkeypatch.setattr(ppk2_adapter, "PPK2_API", Api)
    monkeypatch.setattr(ppk2_adapter, "configure_serial_line", lambda port: None)
    yield unit
    # An api collected during a later test resets its unit: a refusal then would
    # be logged into that test's caplog.
    for port in unit.ports:
        port.refused = frozenset()


class TestConfigurationWrites:
    """A run never measures with the voltage or the mode the PPK2 had before it.

    The PPK2 driver only logs a failed write, so that a teardown goes on: open()
    must report one that hits the configuration, and only there.
    """

    ERRORS = [
        pytest.param(lambda: SerialException("write failed: [Errno 5] Input/output error"), id="io"),
        pytest.param(lambda: SerialTimeoutException("Write timeout"), id="timeout"),
        pytest.param(PortNotOpenError, id="not-open"),
        pytest.param(lambda: OSError(19, "No such device"), id="oserror"),
    ]

    @pytest.mark.parametrize("make_error", ERRORS)
    @pytest.mark.parametrize("mode, mode_command", MODE_COMMANDS)
    @pytest.mark.parametrize("refused", ["voltage", "mode"])
    def test_a_refused_one_fails_the_open(self, unit, refused, mode, mode_command, make_error):
        unit.error = make_error()
        unit.refused = {REGULATOR_SET if refused == "voltage" else SET_POWER_MODE}
        with pytest.raises(DeviceInitError) as exc:
            DRIVER.open(INFO, DeviceSettings(mode=mode, source_voltage_mv=3300))

        assert exc.value.code == "device_init_failed"
        assert (exc.value.driver, exc.value.model) == ("ppk2", "PPK2")
        assert str(unit.error) in exc.value.message
        assert exc.value.__cause__ is unit.error
        # Nothing follows the refused command: neither the mode nor DUT power.
        sent = [VOLTAGE_3300] if refused == "voltage" else [VOLTAGE_3300, mode_command]
        [port] = unit.ports
        assert port.writes == CALIBRATION_READ + sent

    def test_the_message_names_the_configuration(self, unit):
        # Not the DUT power or the measuring, which have messages of their own.
        unit.error = SerialTimeoutException("Write timeout")
        unit.refused = {SET_POWER_MODE}
        with pytest.raises(DeviceInitError) as exc:
            DRIVER.open(INFO, DeviceSettings(mode="ampere_meter", source_voltage_mv=3300))
        assert str(exc.value) == (
            "ppk2/PPK2: could not set the source voltage and the mode: Write timeout")

    @pytest.mark.parametrize("refused", [REGULATOR_SET, SET_POWER_MODE], ids=["voltage", "mode"])
    @pytest.mark.parametrize("gone", [False, True], ids=["port-back", "port-gone"])
    def test_the_driver_still_closes_the_unit_after_a_refused_one(self, unit, refused, gone):
        unit.error = SerialException("write failed: [Errno 5] Input/output error")
        unit.refused = {refused}
        with pytest.raises(DeviceInitError):
            DRIVER.open(INFO, DeviceSettings(mode="ampere_meter", source_voltage_mv=3300))
        [api], [port] = unit.apis, unit.ports
        assert api.ser is port

        port.refused = EVERY_COMMAND if gone else frozenset()
        port.writes.clear()
        api.close()  # a RESET that fails is only logged
        assert port.writes == [RESET]
        assert port.closed

    @pytest.mark.parametrize("mode, mode_command", MODE_COMMANDS)
    def test_accepted_ones_are_the_voltage_then_the_mode(self, unit, mode, mode_command):
        device = DRIVER.open(INFO, DeviceSettings(mode=mode, source_voltage_mv=3300))
        [port] = unit.ports
        assert port.writes == [*CALIBRATION_READ, VOLTAGE_3300, mode_command]
        assert device.api is unit.apis[0]
        assert device.api.ser is port

        port.writes.clear()
        device.power_on()
        device.start()
        assert port.writes == [DUT_ON, b"\x06"]  # AVERAGE_START
        assert not port.closed

    def test_the_port_reports_a_write_the_unit_does_not_take(self, unit):
        # pyserial raises on one only with a write timeout: with none it blocks
        # for good, with 0 it returns the short count, which the driver ignores.
        DRIVER.open(INFO, DeviceSettings(mode="ampere_meter", source_voltage_mv=3300))
        [port] = unit.ports
        assert port.options == {"timeout": 1, "write_timeout": 1, "exclusive": True}

    def test_a_refused_teardown_write_is_only_logged(self, unit, caplog):
        # The port dies once the device is open: every step still runs.
        device = DRIVER.open(INFO, DeviceSettings(mode="ampere_meter", source_voltage_mv=3300))
        [port] = unit.ports
        port.writes.clear()
        port.error = SerialException("write failed: [Errno 5] Input/output error")
        port.refused = EVERY_COMMAND

        device.stop()
        device.power_off()
        device.close()
        assert port.writes == [b"\x07", DUT_OFF, RESET]
        assert port.closed
        assert [(r.levelno, str(port.error) in r.getMessage()) for r in caplog.records] == [
            (logging.ERROR, True)] * 3

    def test_a_refused_stop_before_the_calibration_is_only_logged(self, unit, caplog):
        unit.error = SerialTimeoutException("Write timeout")
        unit.refused = {b"\x07"}
        device = DRIVER.open(INFO, DeviceSettings(mode="ampere_meter", source_voltage_mv=3300))
        [port] = unit.ports
        assert device.api.ser is port
        assert port.writes == [*CALIBRATION_READ, VOLTAGE_3300, AMPERE_METER]
        assert [(r.levelno, "Write timeout" in r.getMessage()) for r in caplog.records] == [
            (logging.ERROR, True)]

    def test_a_refused_calibration_request_is_retried_as_an_unanswered_one(self, unit):
        # Every attempt of every open, then the error of a unit that never answers.
        unit.error = SerialTimeoutException("Write timeout")
        unit.refused = {b"\x19"}
        with pytest.raises(DeviceInitError, match="failed to read the calibration metadata of E6F6FC62"):
            DRIVER.open(INFO, DeviceSettings(mode="ampere_meter", source_voltage_mv=3300))
        assert [port.writes for port in unit.ports] == [CALIBRATION_READ * 5] * 5


class TestConfigurationWritesThroughMain:
    """The same through monitor.main, in each mode that opens the PPK2."""

    ACTIONS = pytest.mark.parametrize("argv", [[], ["--check"], ["--power-only"], ["--hold"]],
                                      ids=["run", "check", "power-only", "hold"])

    @pytest.fixture
    def started(self, monkeypatch, tmp_path):
        """Stand in for what follows the power-on; return the names of the stages reached."""
        started = []
        for stage in ("run_acquisition", "power_dut_until_stopped", "hold_until_ended"):
            monkeypatch.setattr(monitor, stage, lambda *args, stage=stage: started.append(stage))
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        monkeypatch.setattr(monitor, "PID_FILE", str(tmp_path / "process.pid"))
        return started

    @ACTIONS
    @pytest.mark.parametrize("refused, sent", [
        (REGULATOR_SET, [VOLTAGE_5000]),
        (SET_POWER_MODE, [VOLTAGE_5000, AMPERE_METER]),
    ], ids=["voltage", "mode"])
    def test_a_refused_one_ends_the_command(self, unit, started, tmp_path, capsys, caplog, argv,
                                             refused, sent):
        unit.error = SerialException("write failed: [Errno 5] Input/output error")
        unit.refused = {refused}
        with pytest.raises(SystemExit) as exc:
            monitor.main(argv)
        assert exc.value.code == 1

        out, err = capsys.readouterr()
        assert out == ""
        [line] = err.splitlines()
        assert line.startswith("error[device_init_failed]: ppk2/PPK2: ")
        assert "write failed: [Errno 5] Input/output error" in line
        assert caplog.record_tuples == []  # a log record would be a second line on stderr
        assert started == []
        assert not (tmp_path / "process.pid").exists()
        # The driver may already have reset the unit; it never powered the DUT.
        [port] = unit.ports
        assert port.writes[:2 + len(sent)] == CALIBRATION_READ + sent
        assert port.writes[2 + len(sent):] in ([], [RESET])

    @ACTIONS
    def test_accepted_ones_let_the_command_go_on(self, unit, started, argv):
        # The control of the test above: only the refused write ends it.
        monitor.main(argv)
        [port] = unit.ports
        last, stages = {
            "": (DUT_ON, ["run_acquisition"]),
            "--check": (RESET, []),
            "--power-only": (DUT_ON, ["power_dut_until_stopped"]),
            "--hold": (DUT_ON, ["hold_until_ended"]),
        }["".join(argv)]
        assert port.writes == [*CALIBRATION_READ, VOLTAGE_5000, AMPERE_METER, last]
        assert started == stages

    def test_a_refused_power_on_ends_the_command(self, unit, started, tmp_path, capsys, caplog):
        # In each mode: TestPowerOnErrors of test_runtime_selection.py.
        unit.error = SerialException("write failed: [Errno 5] Input/output error")
        unit.refused = {DUT_ON}  # not DUT_OFF, whose refusal would be logged
        with pytest.raises(SystemExit) as exc:
            monitor.main([])
        assert exc.value.code == 1

        out, err = capsys.readouterr()
        assert out == ""
        [line] = err.splitlines()
        assert line.startswith("error[device_init_failed]: ppk2/PPK2: ")
        assert "write failed: [Errno 5] Input/output error" in line
        assert caplog.record_tuples == []  # as for a refused voltage or mode
        assert started == []
        assert not (tmp_path / "process.pid").exists()
        # One try, then nothing but what releases the unit.
        [port] = unit.ports
        sent = [*CALIBRATION_READ, VOLTAGE_5000, AMPERE_METER, DUT_ON]
        assert port.writes[:len(sent)] == sent
        assert port.writes[len(sent):] in RELEASES


class TestPowerOnAndStartWrites:
    """A run never goes on with a DUT the PPK2 did not power, or without its samples.

    Only power_on() and start() report a refused write: what ends a run logs it.
    A START that timed out may still have reached the unit, which would measure
    on with nobody reading: a refused one is followed by one STOP.
    """

    CALLS = pytest.mark.parametrize("method, command", [("power_on", DUT_ON), ("start", START)],
                                    ids=["power-on", "start"])

    @pytest.fixture
    def opened(self, unit):
        """Open INFO's unit; return (device, its port), the port's writes forgotten."""
        device = DRIVER.open(INFO, DeviceSettings(mode="ampere_meter", source_voltage_mv=3300))
        [port] = unit.ports
        port.writes.clear()
        return device, port

    @pytest.mark.parametrize("method, command, message, sent", [
        ("power_on", DUT_ON, "could not power the DUT on", [DUT_ON]),
        ("start", START, "could not start measuring", [START, STOP]),
    ], ids=["power-on", "start"])
    @pytest.mark.parametrize("make_error", [
        lambda: SerialTimeoutException("Write timeout"),
        lambda: OSError(19, "No such device"),
    ], ids=["timeout", "oserror"])
    def test_a_refused_one_raises(self, opened, caplog, method, command, message, sent, make_error):
        device, port = opened
        port.error = make_error()
        port.refused = {command[:1]}
        with pytest.raises(DeviceInitError) as exc:
            getattr(device, method)()

        assert exc.value.code == "device_init_failed"
        assert (exc.value.driver, exc.value.model) == ("ppk2", "PPK2")
        assert exc.value.message == f"{message}: {port.error}"
        assert exc.value.__cause__ is port.error
        assert port.writes == sent
        # Its own port, still open: the unit can be read and released.
        assert device.api.ser is port
        assert not port.closed
        assert caplog.record_tuples == []  # raised, so not logged too

    def test_a_refused_stop_after_a_refused_start_is_only_logged(self, opened, monkeypatch, caplog):
        # The start's error is the one to report, not the stop's.
        device, port = opened
        errors = {START: SerialTimeoutException("Write timeout"),
                  STOP: SerialException("write failed: [Errno 5] Input/output error")}

        def write(data):
            port.writes.append(bytes(data))
            raise errors[data]

        monkeypatch.setattr(port, "write", write)
        with pytest.raises(DeviceInitError) as exc:
            device.start()
        assert exc.value.message == "could not start measuring: Write timeout"
        assert exc.value.__cause__ is errors[START]
        assert port.writes == [START, STOP]
        assert device.api.ser is port
        assert [(r.levelno, str(errors[STOP]) in r.getMessage()) for r in caplog.records] == [
            (logging.ERROR, True)]

    @pytest.mark.parametrize("method, command, refusal", [
        ("power_on", DUT_ON, [DUT_ON]), ("start", START, [START, STOP]),
    ], ids=["power-on", "start"])
    def test_a_refused_one_can_be_tried_again(self, opened, method, command, refusal):
        # A hold's next acquisition starts the same device.
        device, port = opened
        port.error = SerialTimeoutException("Write timeout")
        port.refused = {command[:1]}
        for _ in range(2):
            with pytest.raises(DeviceInitError):
                getattr(device, method)()
        port.refused = frozenset()
        getattr(device, method)()
        assert port.writes == [*refusal, *refusal, command]
        assert device.api.ser is port

    @pytest.mark.parametrize("read_fails", [False, True], ids=["reads-end", "read-fails"])
    def test_a_refused_stop_after_the_reads_is_only_logged(self, opened, caplog, read_fails):
        # The error of a failed read is the one to report, not the stop's.
        read_error = OSError(5, "read failed") if read_fails else None
        device, port = opened
        port.error = SerialException("write failed: [Errno 5] Input/output error")
        port.refused = EVERY_COMMAND
        raised = None
        try:
            with device.reader_session():
                if read_error is not None:
                    raise read_error
        except OSError as error:
            raised = error
        assert raised is read_error
        assert port.writes == [STOP]
        assert [(r.levelno, str(port.error) in r.getMessage()) for r in caplog.records] == [
            (logging.ERROR, True)]

    def test_a_start_without_a_voltage_keeps_the_drivers_error(self, unit):
        api = ppk2_adapter.PPK2_API(INFO.location)
        api.use_ampere_meter()
        [port] = unit.ports
        port.writes.clear()
        with pytest.raises(PPK2ConfigurationError, match="Input voltage not set!"):
            Ppk2Device(api).start()
        assert port.writes == []
        assert api.ser is port

    @CALLS
    @pytest.mark.parametrize("kind", [ValueError, KeyboardInterrupt])
    def test_an_error_that_is_not_the_ports_is_left_as_it_is(self, opened, method, command, kind):
        device, port = opened
        port.error = kind("not a port error")
        port.refused = {command[:1]}
        with pytest.raises(kind) as exc:
            getattr(device, method)()
        assert exc.value is port.error
        assert port.writes == [command]
        assert device.api.ser is port


class TestRefusedStartThroughMain:
    """A start the port refuses, through monitor.main, once the collector is forked.

    The workers are real processes. The reader, never due to start, is a stand-in
    that ends at once, so a run that wrongly goes on ends too.
    """

    @pytest.fixture(autouse=True)
    def _refused_start(self, unit, monkeypatch, tmp_path):
        unit.error = SerialException("write failed: [Errno 5] Input/output error")
        unit.refused = {START}
        monkeypatch.setattr(monitor, "UNIX_TIME_AVAILABLE", True)
        monkeypatch.setattr(monitor, "PID_FILE", str(tmp_path / "process.pid"))
        monkeypatch.setattr(monitor, "read_until_stopped", lambda *args: None)

    def test_it_ends_an_acquisition(self, unit, tmp_path, capsys):
        with pytest.raises(SystemExit) as exc:
            monitor.main(["--no-pps-ptp", "-f", str(tmp_path / "out.csv")])
        assert exc.value.code == 1

        out, err = capsys.readouterr()
        assert out == ""
        [line] = err.splitlines()
        assert line.startswith("error[device_init_failed]: ppk2/PPK2: ")
        assert "write failed: [Errno 5] Input/output error" in line
        assert multiprocessing.active_children() == []
        assert not (tmp_path / "process.pid").exists()
        [port] = unit.ports
        sent = [*CALIBRATION_READ, VOLTAGE_5000, AMPERE_METER, DUT_ON, START, STOP]
        assert port.writes[:len(sent)] == sent
        assert port.writes[len(sent):] in RELEASES

    def test_a_hold_rejects_the_acquisition_and_keeps_the_dut_powered(self, unit, monkeypatch,
                                                                      tmp_path):
        # A start once the hold is ready, another once the first is answered,
        # and only then the end of input, which ends the hold.
        commands_fd, sending_fd = os.pipe()
        sending = os.fdopen(sending_fd, "wb", buffering=0)
        command = {"cmd": "start", "argv": ["--no-pps-ptp", "-f", str(tmp_path / "out.csv")]}
        to_send = [json.dumps(command).encode() + b"\n"] * 2

        class Events(io.StringIO):
            """The hold's events; each one written sends the next command, or ends the input."""

            def write(self, text):
                if to_send:
                    sending.write(to_send.pop())
                else:
                    sending.close()
                return super().write(text)

        events = Events()
        hold_until_ended = monitor.hold_until_ended
        monkeypatch.setattr(monitor, "hold_until_ended",
                            lambda *args: hold_until_ended(*args, commands_fd, events))
        signal.alarm(10)  # ends a hold that leaves a start unanswered
        try:
            monitor.main(["--hold"])
        finally:
            signal.alarm(0)
            sending.close()
            os.close(commands_fd)

        ready, *answers = [json.loads(line) for line in events.getvalue().splitlines()]
        assert ready == {"event": "ready", "serial": INFO.serial}
        assert [(answer["event"], answer["cmd"]) for answer in answers] == [("rejected", "start")] * 2
        for answer in answers:
            assert answer["message"].startswith(
                "the acquisition could not start: error[device_init_failed]: ppk2/PPK2: ")
            assert "write failed: [Errno 5] Input/output error" in answer["message"]
        assert multiprocessing.active_children() == []
        # The DUT is powered off only as the hold ends.
        [port] = unit.ports
        assert port.writes == [*CALIBRATION_READ, VOLTAGE_5000, AMPERE_METER, DUT_ON,
                               START, STOP, START, STOP, DUT_OFF, RESET]


class TestDevice:
    def test_declares_the_rate_of_the_contract(self):
        # What the collector checks; the same value as the driver's capability.
        assert Ppk2Device.sample_rate_hz == DRIVER.capabilities.sample_rate_hz == 100_000

    @pytest.mark.parametrize("method, command", [
        ("power_on", ("toggle_DUT_power", "ON")),
        ("power_off", ("toggle_DUT_power", "OFF")),
        ("start", ("start_measuring",)),
        ("stop", ("stop_measuring",)),
        ("close", ("close",)),
    ])
    def test_each_call_sends_one_command(self, method, command):
        api = FakeDevice()
        getattr(Ppk2Device(api), method)()
        assert api.commands == [command]


class TestReaderSide:
    @pytest.mark.parametrize("in_waiting, resets", [(512, 1), (0, 0)])
    def test_the_session_flushes_stale_input_before_the_first_read(self, in_waiting, resets):
        # Bytes left over from a previous session would be decoded as samples of
        # this one; an empty buffer is left alone.
        api = FakeDevice()
        api.ser.in_waiting = in_waiting
        with Ppk2Device(api).reader_session():
            assert api.ser.resets == resets
        assert api.ser.resets == resets

    def test_the_session_stops_measuring_once_the_reads_end(self):
        # Measuring starts in the parent; the session stops it after the last
        # read, so the PPK2 never samples into a port nobody reads.
        api = FakeDevice()
        with Ppk2Device(api).reader_session():
            assert api.commands == []
        assert api.commands == [("stop_measuring",)]

    def test_the_session_stops_measuring_when_a_read_fails(self):
        api = FakeDevice()
        with pytest.raises(OSError), Ppk2Device(api).reader_session():
            raise OSError(5, "read failed")
        assert api.commands == [("stop_measuring",)]

    def test_read_is_one_serial_read(self):
        assert Ppk2Device(FakeDevice()).read() == b"raw-read"


class DecodingApi:
    """The decode side of a PPK2_API: one sample per byte, the byte as its digital word.

    ``digital_channels`` is the driver's own, so D0/D1 come out of the real bit split.
    """

    digital_channels = PPK2_API.digital_channels

    def __init__(self):
        self.chunks = []

    def get_samples(self, chunk):
        self.chunks.append(chunk)
        return [1000.0 * byte for byte in chunk], list(chunk)


class TestCollectorSide:
    def test_decode_returns_current_then_d0_then_d1(self):
        decoded = Ppk2Device(DecodingApi()).decode(bytes([0b00, 0b01, 0b10, 0b11]))
        assert decoded == ([0.0, 1000.0, 2000.0, 3000.0], [0, 1, 0, 1], [0, 0, 1, 1])

    def test_decode_hands_every_read_to_the_driver_in_order(self):
        # get_samples carries a sample split across reads to the next call, so
        # each read must reach it once, in acquisition order.
        api = DecodingApi()
        device = Ppk2Device(api)
        device.decode(b"\x01")
        device.decode(b"\x02\x03")
        assert api.chunks == [b"\x01", b"\x02\x03"]

    @pytest.mark.parametrize("carried", [0, 1, 2, 3])
    def test_an_empty_read_leaves_the_decoder_as_it_was(self, real_api, caplog, carried):
        # The port gave nothing within its timeout. Decoded as data, it made up
        # a sample and shifted every later one; `carried` bytes of a sample are
        # held back when it comes. The ranges change, so the decoder's spike
        # filter has a state to lose too.
        words = [(k + 1) * 1000 | (k % 5) << 14 | (k % 4) << 24 for k in range(8)]
        data = struct.pack("<8I", *words)
        first, second = data[:16 + carried], data[16 + carried:]
        whole = Ppk2Device(real_api())
        expected = [whole.decode(first), whole.decode(second)]
        assert [len(samples) for samples, _, _ in expected] == [4, 4]

        device = Ppk2Device(real_api())
        with caplog.at_level(logging.DEBUG):
            before = device.decode(first)
            assert caplog.record_tuples == []
            empty = device.decode(b"")
            assert caplog.record_tuples == [
                ("PPK2 USB", logging.WARNING, "the PPK2 sent nothing for 1 s")]
            after = device.decode(second)
        assert empty == ([], [], [])
        assert [before, after] == expected
        assert len(caplog.records) == 1


class TestConfigureSerialLine:
    """The PPK2 streams binary samples, so its tty must leave canonical mode."""

    def test_runs_stty_on_the_port(self, monkeypatch):
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(ppk2_adapter.subprocess, "run", fake_run)
        ppk2_adapter.configure_serial_line("/dev/ttyACM0")
        assert seen["argv"] == ["stty", "-F", "/dev/ttyACM0", "-icanon", "min", "1"]

    def test_a_failure_is_raised_not_swallowed(self, monkeypatch):
        # It used to go through os.system with the status ignored: the run then
        # behaved as if the device were merely slow. open_ppk2 catches OSError
        # and reopens instead.
        def fake_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", "stty: no such device")

        monkeypatch.setattr(ppk2_adapter.subprocess, "run", fake_run)
        with pytest.raises(OSError, match="stty failed"):
            ppk2_adapter.configure_serial_line("/dev/ttyACM9")

    def test_open_ppk2_reopens_when_stty_fails(self, monkeypatch):
        # The whole point of raising: a node that cannot be configured is not a
        # node this run can measure on.
        monkeypatch.setattr(ppk2_adapter.time, "sleep", lambda _: None)
        monkeypatch.setattr(ppk2_adapter, "detect_ppk2", lambda: [("/dev/ttyACM0", "E6F6FC62")])
        monkeypatch.setattr(ppk2_adapter, "read_calibration", lambda d, **kw: True)
        monkeypatch.setattr(ppk2_adapter, "PPK2_API", lambda port, **kw: FakeDevice())

        attempts = {"n": 0}

        def failing(port):
            attempts["n"] += 1
            raise OSError(f"stty failed on {port}")

        monkeypatch.setattr(ppk2_adapter, "configure_serial_line", failing)
        with pytest.raises(DeviceInitError):
            ppk2_adapter.open_ppk2("/dev/ttyACM0", "E6F6FC62", retries=3, delay=0)
        assert attempts["n"] == 3


class TestDetectPpk2:
    @staticmethod
    def _set_list_devices(monkeypatch, side_effect):
        # side_effect: a callable returning the device list for each call.
        monkeypatch.setattr(ppk2_adapter.PPK2_API, "list_devices", staticmethod(side_effect))

    def test_returns_single_device(self, monkeypatch):
        self._set_list_devices(monkeypatch, lambda: [("/dev/ttyACM0", "E6F6FC62")])
        assert ppk2_adapter.detect_ppk2(retries=1, delay=0) == [("/dev/ttyACM0", "E6F6FC62")]

    def test_retries_then_succeeds(self, monkeypatch):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            return [] if calls["n"] < 3 else [("/dev/ttyACM0", "E6F6FC62")]

        self._set_list_devices(monkeypatch, flaky)
        assert ppk2_adapter.detect_ppk2(retries=10, delay=0) == [("/dev/ttyACM0", "E6F6FC62")]
        assert calls["n"] == 3  # rode out two empty enumerations

    def test_no_device_returns_nothing_after_retries(self, monkeypatch):
        calls = {"n": 0}

        def none():
            calls["n"] += 1
            return []

        self._set_list_devices(monkeypatch, none)
        assert ppk2_adapter.detect_ppk2(retries=3, delay=0) == []
        assert calls["n"] == 3  # retried the configured number of times

    def test_returns_every_device_without_retry(self, monkeypatch):
        calls = {"n": 0}

        def two():
            calls["n"] += 1
            return [("/dev/ttyACM0", "AAAA"), ("/dev/ttyACM1", "BBBB")]

        self._set_list_devices(monkeypatch, two)
        assert ppk2_adapter.detect_ppk2(retries=10, delay=0) == [("/dev/ttyACM0", "AAAA"),
                                                                 ("/dev/ttyACM1", "BBBB")]
        assert calls["n"] == 1  # the caller chooses among them; no need to wait

    @pytest.mark.parametrize("units", [
        [("/dev/ttyACM0", "E6F6FC62")],
        [("/dev/ttyACM0", "AAAA"), ("/dev/ttyACM1", "BBBB")],
    ])
    def test_logs_one_found_line_per_unit(self, monkeypatch, caplog, units):
        # A run's log keeps exactly one "Found PPK2" line for its one unit.
        self._set_list_devices(monkeypatch, lambda: units)
        with caplog.at_level(logging.INFO, logger="PPK2 USB"):
            ppk2_adapter.detect_ppk2(retries=1, delay=0)
        assert [(r.name, r.levelno, r.getMessage()) for r in caplog.records] == [
            ("PPK2 USB", logging.INFO, f"Found PPK2 at {port} with serial number {serial}")
            for port, serial in units
        ]


class TestOpenPpk2:
    """Opening is retried, not only detection.

    A PPK2 released moments earlier is still listed while it re-enumerates: the
    stale node either vanishes before the open (ENOENT) or opens and then fails
    every ioctl (EIO). Neither is recoverable on that descriptor. Reachable in
    normal use, since stopping a power-only session returns promptly and a client
    may chain an acquisition straight after it.
    """

    @pytest.fixture(autouse=True)
    def _no_side_effects(self, monkeypatch):
        monkeypatch.setattr(ppk2_adapter.time, "sleep", lambda _: None)
        monkeypatch.setattr(ppk2_adapter, "configure_serial_line", lambda _: None)
        # Calibration is exercised on its own below; here it just reports what
        # the fake device was built to answer.
        monkeypatch.setattr(ppk2_adapter, "read_calibration", lambda d, **kw: d.calibrated)

    @staticmethod
    def _set_detect(monkeypatch, port="/dev/ttyACM0"):
        monkeypatch.setattr(ppk2_adapter, "detect_ppk2", lambda: [(port, "E6F6FC62")])

    def test_retries_while_the_node_is_missing(self, monkeypatch):
        calls = {"n": 0}
        device = FakeDevice()

        def flaky(port, **kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                raise SerialException(2, f"could not open port {port}")
            return device

        self._set_detect(monkeypatch)
        monkeypatch.setattr(ppk2_adapter, "PPK2_API", flaky)
        assert ppk2_adapter.open_ppk2("/dev/ttyACM0", "E6F6FC62", retries=5, delay=0) == (device, "/dev/ttyACM0")
        assert calls["n"] == 3

    def test_reopens_a_ghost_node_that_fails_every_ioctl(self, monkeypatch):
        # The open succeeds but the device answers EIO; retrying on the same
        # descriptor would loop forever, so it must be closed and reopened.
        ghosts = [FakeDevice(calibrated=False), FakeDevice(calibrated=False)]
        good = FakeDevice()
        devices = iter([*ghosts, good])
        self._set_detect(monkeypatch)
        monkeypatch.setattr(ppk2_adapter, "PPK2_API", lambda port, **kw: next(devices))

        assert ppk2_adapter.open_ppk2("/dev/ttyACM0", "E6F6FC62", retries=5, delay=0) == (good, "/dev/ttyACM0")
        assert all(g.ser.closed for g in ghosts), "discarded devices must be released"
        assert not good.ser.closed

    def test_reopens_when_an_ioctl_raises(self, monkeypatch):
        self._set_detect(monkeypatch)
        broken, good = FakeDevice(), FakeDevice()
        devices = iter([broken, good])
        monkeypatch.setattr(ppk2_adapter, "PPK2_API", lambda port, **kw: next(devices))
        calls = {"n": 0}

        def flaky_calibration(device, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise termios.error(5, "Input/output error")
            return True

        monkeypatch.setattr(ppk2_adapter, "read_calibration", flaky_calibration)
        assert ppk2_adapter.open_ppk2("/dev/ttyACM0", "E6F6FC62", retries=5, delay=0) == (good, "/dev/ttyACM0")
        assert calls["n"] == 2
        # The device whose ioctl raised is released, as a ghost is.
        assert broken.ser.closed
        assert not good.ser.closed

    def test_fails_to_initialize_when_the_open_keeps_failing(self, monkeypatch):
        def always_fails(port, **kwargs):
            raise SerialException(2, "could not open port")

        self._set_detect(monkeypatch)
        monkeypatch.setattr(ppk2_adapter, "PPK2_API", always_fails)
        with pytest.raises(DeviceInitError) as exc:
            ppk2_adapter.open_ppk2("/dev/ttyACM0", "E6F6FC62", retries=3, delay=0)
        assert exc.value.code == "device_init_failed"
        assert str(exc.value) == ("ppk2/PPK2: failed to read the calibration metadata of E6F6FC62; "
                                  "aborting to avoid inaccurate measurements")

    def test_never_returns_an_uncalibrated_device(self, monkeypatch):
        # The guarantee that matters: measuring with the default modifiers would
        # silently corrupt every measurement.
        self._set_detect(monkeypatch)
        monkeypatch.setattr(ppk2_adapter, "PPK2_API", lambda port, **kw: FakeDevice(calibrated=False))
        with pytest.raises(DeviceInitError):
            ppk2_adapter.open_ppk2("/dev/ttyACM0", "E6F6FC62", retries=3, delay=0)

    def test_redetects_between_attempts(self, monkeypatch):
        # The device may come back under a different node, so the port is not
        # cached across attempts.
        monkeypatch.setattr(ppk2_adapter, "detect_ppk2", lambda: [("/dev/ttyACM1", "E6F6FC62")])
        seen = []
        device = FakeDevice()

        def flaky(port, **kwargs):
            seen.append(port)
            if len(seen) == 1:
                raise SerialException(2, "could not open port")
            return device

        monkeypatch.setattr(ppk2_adapter, "PPK2_API", flaky)
        assert ppk2_adapter.open_ppk2("/dev/ttyACM0", "E6F6FC62", retries=5, delay=0) == (device, "/dev/ttyACM1")
        assert seen == ["/dev/ttyACM0", "/dev/ttyACM1"]

    def test_redetection_follows_the_serial_among_several_units(self, monkeypatch):
        # --device chose E6F6FC62: a retry must reopen that unit, not another.
        monkeypatch.setattr(ppk2_adapter, "detect_ppk2",
                            lambda: [("/dev/ttyACM0", "OTHER111"), ("/dev/ttyACM3", "E6F6FC62")])
        seen = []
        device = FakeDevice()

        def flaky(port, **kwargs):
            seen.append(port)
            if len(seen) == 1:
                raise SerialException(2, "could not open port")
            return device

        monkeypatch.setattr(ppk2_adapter, "PPK2_API", flaky)
        assert ppk2_adapter.open_ppk2("/dev/ttyACM2", "E6F6FC62", retries=5, delay=0) == (
            device, "/dev/ttyACM3")
        assert seen == ["/dev/ttyACM2", "/dev/ttyACM3"]

    def test_a_unit_gone_from_the_redetection_is_not_found(self, monkeypatch):
        monkeypatch.setattr(ppk2_adapter, "detect_ppk2", lambda: [("/dev/ttyACM0", "OTHER111")])
        opened = []

        def fails(port, **kwargs):
            opened.append(port)
            raise SerialException(2, "could not open port")

        monkeypatch.setattr(ppk2_adapter, "PPK2_API", fails)
        with pytest.raises(DeviceNotFoundError) as exc:
            ppk2_adapter.open_ppk2("/dev/ttyACM2", "E6F6FC62", retries=5, delay=0)
        assert str(exc.value) == "ppk2/PPK2: PPK2 E6F6FC62 is no longer connected"
        assert opened == ["/dev/ttyACM2"]  # the other unit is never opened

    def test_a_first_attempt_that_succeeds_does_not_detect_again(self, monkeypatch):
        # The caller has just detected the unit: detecting again would log a
        # second "Found PPK2" line for one open.
        detections = []

        def detect():
            detections.append("detect")
            return [("/dev/ttyACM0", "E6F6FC62")]

        monkeypatch.setattr(ppk2_adapter, "detect_ppk2", detect)
        device = FakeDevice()
        monkeypatch.setattr(ppk2_adapter, "PPK2_API", lambda port, **kw: device)
        assert ppk2_adapter.open_ppk2("/dev/ttyACM0", "E6F6FC62", retries=5, delay=0) == (device, "/dev/ttyACM0")
        assert detections == []


class TestReadCalibration:
    """The metadata read itself: flush stale bytes, retry, report failure."""

    class Device:
        def __init__(self, calibrated_after):
            self.calibrated_after = calibrated_after
            self.reads = 0
            self.flushes = 0
            self.stops = 0
            self.modifiers = {"Calibrated": None}
            self.events = []

        def stop_measuring(self):
            self.stops += 1
            self.events.append(("stop",))

        def get_modifiers(self):
            self.reads += 1
            self.events.append(("read",))
            if self.reads < self.calibrated_after:
                return None
            self.modifiers["Calibrated"] = "0"
            return True

        @property
        def ser(self):
            device = self

            class Ser:
                def reset_input_buffer(self):
                    device.flushes += 1
                    device.events.append(("flush",))

            return Ser()

    def test_retries_until_the_device_answers(self, monkeypatch):
        device = self.Device(calibrated_after=3)
        monkeypatch.setattr(ppk2_adapter.time, "sleep",
                            lambda seconds: device.events.append(("sleep", seconds)))
        assert ppk2_adapter.read_calibration(device, attempts=5) is True
        assert device.reads == 3
        # Stale bytes from a previous session are flushed before every read.
        assert device.flushes == 3 and device.stops == 3
        # In this order: the stream stops, the bytes still in flight arrive, and
        # only then is the input flushed, so the metadata read sees none of them.
        assert device.events == [("stop",), ("sleep", 0.1), ("flush",), ("read",)] * 3

    def test_reports_failure_after_the_attempts(self, monkeypatch):
        monkeypatch.setattr(ppk2_adapter.time, "sleep", lambda _: None)
        device = self.Device(calibrated_after=99)
        assert ppk2_adapter.read_calibration(device) is False
        assert device.reads == 5

    # Answers of the real unit's form. The malformed one stores its marker, and
    # a first number, before the number that cannot be read.
    GOOD = "Calibrated: 0\nR0: 1001.5\nR1: 101.5\nEND\n"
    MALFORMED = "Calibrated: 0\nR0: 7.5\nR1: 1o1.5\nEND\n"
    UNMARKED = "R0: 1001.5\nR1: 101.5\nEND\n"

    @pytest.mark.parametrize("answers, accepted", [
        ([GOOD], True),
        ([MALFORMED] * 3, False),
        ([MALFORMED, UNMARKED], False),
        ([MALFORMED, GOOD], True),
    ], ids=["good", "malformed", "malformed-then-unmarked", "malformed-then-good"])
    def test_only_a_whole_marked_answer_is_accepted(self, monkeypatch, real_api, answers, accepted):
        # Through the driver's own parser. A malformed answer leaves default
        # numbers in place: accepting it measures with a wrong calibration.
        monkeypatch.setattr(ppk2_adapter.time, "sleep", lambda _: None)
        api = real_api(*answers)
        assert ppk2_adapter.read_calibration(api, attempts=len(answers)) is accepted
        assert api.ser.requests == len(answers)
        if accepted:
            assert api.modifiers["Calibrated"] == "0"
            assert (api.modifiers["R"]["0"], api.modifiers["R"]["1"]) == (1001.5, 101.5)

    # Refused at its last number, every value before it stored.
    MALFORMED_LATE = "Calibrated: 0\nHW: 9\nO0: 40\nR0: 7.5\nGS0: 3\nUG0: 2\nUG4: 1o0\nEND\n"

    @pytest.mark.parametrize("good", ["Calibrated: 0\nR0: 0\nR1: 101.5\nEND\n",
                                      "Calibrated: 0\nR1: 101.5\nEND\n"], ids=["null", "absent"])
    def test_a_good_answer_without_an_r0_measures_with_the_default_one(self, monkeypatch, real_api,
                                                                       good):
        # Whatever refused answers came before it: the same raw samples, all in
        # range 0, decode as on a device that gave only the good answer.
        monkeypatch.setattr(ppk2_adapter.time, "sleep", lambda _: None)
        raw = struct.pack("<3I", 500, 1000, 16000)
        retried = real_api(self.MALFORMED, self.MALFORMED_LATE, good)
        assert ppk2_adapter.read_calibration(retried, attempts=3) is True
        currents, _ = retried.get_samples(raw)

        direct = real_api(good)
        assert ppk2_adapter.read_calibration(direct, attempts=1) is True
        assert len(currents) == 3
        assert currents == direct.get_samples(raw)[0]
        assert retried.modifiers == direct.modifiers
        assert (retried.modifiers["R"]["0"], retried.modifiers["R"]["1"]) == (1031.64, 101.5)

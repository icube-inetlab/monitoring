"""The Nordic PPK2 behind the driver interface (ADR 0013 S3).

Detection lists every PPK2; if the chosen one re-enumerates over USB,
:func:`open_ppk2` follows its serial number to the new port. The parent opens
and calibrates the device, which the reader and the collector inherit through
``fork``.
"""

import copy
import logging
import subprocess
import termios
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace

from serial import SerialException

from drivers.base import DeviceInfo, DeviceSettings, DriverCapabilities
from drivers.errors import DeviceInitError, DeviceNotFoundError
from limits import MODES, VOLTAGE_MAX_MV, VOLTAGE_MIN_MV
from ppk2 import PPK2_API

logger = logging.getLogger("PPK2 USB")

# The registry name of this driver, as its errors report it.
NAME = "ppk2"
# The PPK2 comes in one model; detection reports it under this name.
MODEL = "PPK2"
# Samples per second the PPK2 streams: the rate of the ADR 0013 contract.
SAMPLE_RATE_HZ = 100_000


def configure_serial_line(port: str) -> None:
    """Take the PPK2's tty out of canonical mode (``stty -icanon min 1``).

    The device streams binary sample bytes; in canonical mode the tty layer would
    hold a read until a byte that happens to be a newline shows up in the data.

    Raises:
        OSError: if stty fails. The caller (:func:`open_ppk2`) treats that like
            any other failure to talk to the node and reopens: an unchecked
            failure here used to be invisible, and the run then behaved as if the
            device were merely slow.
    """
    result = subprocess.run(
        ["stty", "-F", port, "-icanon", "min", "1"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit status {result.returncode}"
        raise OSError(f"stty failed on {port}: {detail}")


def detect_ppk2(retries: int = 10, delay: float = 0.3) -> list[tuple[str, str]]:
    """
    Detect the connected PPK2s and return the (port, serial) of each.

    The device re-enumerates over USB after a reset, so it can be briefly
    absent right after a previous run. Retry while no device is seen; return an
    empty list if none appears within the retries. Several devices are returned
    at once, without retrying: choosing among them is the caller's.
    """
    for _ in range(retries):
        ppk2s_connected = PPK2_API.list_devices()
        if ppk2s_connected:
            for ppk2_port, ppk2_serial in ppk2s_connected:
                logger.info(f"Found PPK2 at {ppk2_port} with serial number {ppk2_serial}")
            return ppk2s_connected
        # No device yet: wait for USB re-enumeration and retry.
        time.sleep(delay)
    return []


def _redetect_port(serial: str) -> str:
    """Return the port of PPK2 ``serial``, which may come back under another node.

    Raises:
        DeviceNotFoundError: the unit is no longer connected.
    """
    for ppk2_port, ppk2_serial in detect_ppk2():
        if ppk2_serial == serial:
            return ppk2_port
    raise DeviceNotFoundError(f"PPK2 {serial} is no longer connected", driver=NAME, model=MODEL)


def read_calibration(ppk2_device: PPK2_API, attempts: int = 5) -> bool:
    """Read the calibration metadata; True if the device answered with it.

    The device may still be streaming binary samples from a previous session; a
    failed read would silently leave the default modifiers in place and corrupt
    every current measurement. So flush stale bytes and retry, and let the caller
    abort rather than measure uncalibrated. A malformed answer stores the entries
    before its error: an attempt starts from the defaults and counts only if its
    whole answer parses.
    """
    defaults = {**copy.deepcopy(ppk2_device.modifiers), "Calibrated": None}
    for _ in range(attempts):
        ppk2_device.stop_measuring()
        time.sleep(0.1)
        ppk2_device.ser.reset_input_buffer()
        ppk2_device.modifiers = copy.deepcopy(defaults)
        if ppk2_device.get_modifiers() and ppk2_device.modifiers["Calibrated"] is not None:
            return True
    return False


def open_ppk2(port: str, serial: str, retries: int = 5,
              delay: float = 0.5) -> tuple[PPK2_API, str]:
    """Open and calibrate PPK2 ``serial``, detected at ``port``, riding out USB re-enumeration.

    Detection alone is not enough. A PPK2 released moments earlier re-enumerates,
    and during that window the stale device node is still listed: opening it
    either fails with ENOENT or succeeds on a node that answers every read and
    write with EIO. Neither is recoverable on that file descriptor, so each
    retry re-detects ``serial`` and re-opens from scratch, and only a device that
    returns its calibration is accepted. The first attempt opens ``port``, which
    the caller's detection just reported, so a clean open detects once.

    This is reachable in normal use: stopping a power-only session returns
    promptly (it has no backlog to flush), so a client that chains it with an
    acquisition lands inside the window.

    Raises:
        DeviceNotFoundError: a re-detection no longer finds ``serial``.
        DeviceInitError: no attempt returned the calibration; the run aborts
            rather than measure uncalibrated.
    """
    for attempt in range(retries):
        ppk2_port = port if attempt == 0 else _redetect_port(serial)
        ppk2_device = None
        try:
            ppk2_device = PPK2_API(ppk2_port, timeout=1, write_timeout=1, exclusive=True)
            configure_serial_line(ppk2_port)
            if read_calibration(ppk2_device):
                return ppk2_device, ppk2_port
            logger.warning(f"{ppk2_port} did not return its calibration; reopening")
        except (SerialException, OSError, termios.error) as e:
            # Still re-enumerating: the node is gone (ENOENT) or is a ghost that
            # fails every ioctl (EIO).
            logger.warning(f"Could not talk to {ppk2_port} ({e}); reopening")
        _close_quiet(ppk2_device)
        time.sleep(delay)

    raise DeviceInitError(f"failed to read the calibration metadata of {serial}; "
                          "aborting to avoid inaccurate measurements", driver=NAME, model=MODEL)


def _close_quiet(ppk2_device: PPK2_API | None) -> None:
    """Release a device that could not be brought up; it is already broken."""
    if ppk2_device is None:
        return
    try:
        ppk2_device.ser.close()
    except (SerialException, OSError, termios.error) as e:
        logger.debug(f"Ignoring close error on a device being discarded: {e}")


@contextmanager
def _checked_writes(ppk2_device: PPK2_API, action: str) -> Iterator[None]:
    """Make a command the port refuses raise, as "could not ``action``".

    The driver only logs a failed write, for its teardowns' sake; a run would go
    on without what the command asked for.

    Raises:
        DeviceInitError: a command could not be written.
    """
    port = ppk2_device.ser

    def write(command: bytes) -> None:
        try:
            port.write(command)
        except OSError as error:
            raise DeviceInitError(f"could not {action}: {error}",
                                  driver=NAME, model=MODEL) from error

    # The driver catches OSError alone, so this port's error reaches the caller.
    ppk2_device.ser = SimpleNamespace(write=write)
    try:
        yield
    finally:
        ppk2_device.ser = port


def configure_device(ppk2_device: PPK2_API, settings: DeviceSettings) -> None:
    """Apply the run's source voltage and measurement mode.

    DUT power follows in :meth:`Ppk2Device.power_on`, so the device receives the
    same commands in the same order as when this function also powered it.

    Raises:
        DeviceInitError: a command could not be written.
    """
    with _checked_writes(ppk2_device, "set the source voltage and the mode"):
        ppk2_device.set_source_voltage(settings.source_voltage_mv)
        if settings.mode == "source_meter":
            ppk2_device.use_source_meter()  # set source meter mode
        elif settings.mode == "ampere_meter":
            ppk2_device.use_ampere_meter()  # set ampere meter mode


class Ppk2Device:
    """An open, calibrated PPK2 as a :class:`drivers.base.Device`."""

    sample_rate_hz = SAMPLE_RATE_HZ

    def __init__(self, api: PPK2_API) -> None:
        self.api = api

    def power_on(self) -> None:
        with _checked_writes(self.api, "power the DUT on"):
            self.api.toggle_DUT_power("ON")

    def power_off(self) -> None:
        self.api.toggle_DUT_power("OFF")

    def start(self) -> None:
        try:
            with _checked_writes(self.api, "start measuring"):
                self.api.start_measuring()
        except DeviceInitError:
            # A write that timed out may still reach the unit: inside a hold it
            # would measure on, with nobody reading.
            self.api.stop_measuring()
            raise

    def stop(self) -> None:
        self.api.stop_measuring()

    def close(self) -> None:
        """Reset the PPK2 and release its port."""
        self.api.close()

    @contextmanager
    def reader_session(self) -> Iterator[None]:
        """Flush stale input before the first read; stop measuring after the last.

        Bytes left over from a previous session would be decoded as samples of
        this one. Measuring starts in the parent (:meth:`start`) and stops here,
        error included, as soon as the reads end: inside a hold the port stays
        open, and the next run would start on the samples the PPK2 queued
        meanwhile (ADR 0013, A24).
        """
        if self.api.ser.in_waiting:
            self.api.ser.reset_input_buffer()
        try:
            yield
        finally:
            self.api.stop_measuring()

    def read(self) -> bytes:
        """Return one raw serial read."""
        return self.api.get_data()

    def decode(self, chunk: bytes) -> tuple[list[float], list[int], list[int]]:
        """Decode one read into ``(current_uA, d0, d1)``.

        ``get_samples`` carries a sample split across two reads to the next
        call, so every read must be decoded, in order, by this one device. It
        makes up a sample from an empty read (the port's 1 s timeout): skipped.
        """
        if not chunk:
            logger.warning("the PPK2 sent nothing for 1 s")
            return [], [], []
        samples, raw_digital = self.api.get_samples(chunk)
        # Split the raw digital words into the per-sample D0/D1 channel values.
        d0, d1 = self.api.digital_channels(raw_digital)
        return samples, d0, d1


class Ppk2Driver:
    """The Nordic PPK2, registered as ``ppk2``."""

    name = NAME
    capabilities = DriverCapabilities(
        sample_rate_hz=SAMPLE_RATE_HZ,
        modes=MODES,
        source_voltage_mv=(VOLTAGE_MIN_MV, VOLTAGE_MAX_MV),
        dut_power_control=True,
    )

    def detect(self) -> list[DeviceInfo]:
        """Return every connected PPK2, waiting out a USB re-enumeration (:func:`detect_ppk2`)."""
        return [DeviceInfo(driver=self.name, model=MODEL, serial=serial_number, location=port)
                for port, serial_number in detect_ppk2()]

    def open(self, info: DeviceInfo, settings: DeviceSettings) -> Ppk2Device:
        """Open and calibrate the unit ``info`` names, then apply ``settings``.

        Raises :class:`DeviceInitError` if no attempt returns the calibration or
        a setting cannot be written, and :class:`DeviceNotFoundError` if the unit
        vanishes (:func:`open_ppk2`, :func:`configure_device`).
        """
        ppk2_device, _ = open_ppk2(info.location, info.serial)
        configure_device(ppk2_device, settings)
        return Ppk2Device(ppk2_device)


DRIVER = Ppk2Driver()

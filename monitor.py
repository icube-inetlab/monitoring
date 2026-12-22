"""
monitor.py
Author: Yacine Zemali - ICube laboratory

Power monitoring tool: measures the current a device under test draws through
the selected acquisition driver (--driver, ADR 0013) and labels each
measurement with its time.

An acquisition runs as three cooperating processes: the reader pulls raw chunks
off the device, the collector decodes and writes them out, and (in PPS/PTP mode)
the timestamp sender clocks the current Unix second onto the device's D1 input.
A records driver (ADR 0021) timestamps and formats its own lines: its
collector only writes them out, and no timestamp is sent.
In --hold mode one process keeps the DUT powered and runs such acquisitions on
command (ADR 0014).
"""

import argparse
import json
import logging
import math
import multiprocessing
import os
import select
import signal
import sys
import time
from dataclasses import dataclass
from multiprocessing.connection import Connection, wait
from multiprocessing.queues import Queue
from types import FrameType
from typing import TextIO

from data_collector import data_collector, data_collector_noptp
from data_collector.data_collector import (
    NO_PPS_EXIT_CODE,
    NO_PPS_TIMEOUT_S,
    NO_UNIX_TIME_EXIT_CODE,
    NO_UNIX_TIME_TIMEOUT_S,
    PPK2_SAMPLE_RATE_HZ,
)
from data_collector.records import data_collector_records
from drivers import registry
from drivers.base import (
    DEFAULT_OUTPUT_FORMAT,
    OUTPUT_FORMATS,
    Device,
    DeviceInfo,
    DeviceSettings,
    Driver,
    DriverCapabilities,
    RecordDevice,
    RecordDriver,
)
from drivers.errors import (
    DeviceNotFoundError,
    DriverConfigurationError,
    MonitoringDriverError,
    MultipleDevicesError,
)
from limits import (
    DEFAULT_MODE,
    DEFAULT_SAMPLES,
    DEFAULT_VOLTAGE_MV,
    HOLD_ABORT_SIGNAL,
    HOLD_ACQUISITION_MODE,
    MODES,
    PICO_DEFAULT_RANGE_MV,
    SAMPLES_MAX,
    SAMPLES_MIN,
    VOLTAGE_MAX_MV,
    VOLTAGE_MIN_MV,
)
from reader import reader

try:
    # gpiozero is probed explicitly: the unix_time import no longer pulls it in
    # at module load (GPIO access is deferred), so importing unix_time alone can
    # no longer tell whether this architecture actually supports PPS/PTP.
    import gpiozero  # noqa: F401

    from unix_time.unix_time import unix_time
    UNIX_TIME_AVAILABLE = True
except ImportError:
    UNIX_TIME_AVAILABLE = False

logger = logging.getLogger("Monitor")

# The PID that --stop or --power-off signals (the reader, or the --power-only
# or --hold process), then that process's kind, one per line; while it exists,
# the startup check refuses a second run. --stop ends only an acquisition, and
# --power-off only a process that holds the DUT power (ADR 0020).
PID_FILE = "process.pid"
PID_KIND_ACQUISITION = "acquisition"
PID_KIND_POWER_ONLY = "power_only"
PID_KIND_HOLD = "hold"

# The driver the --pico-* options belong to (ADR 0013, 2.3).
PICOSCOPE_DRIVER = "picoscope"


# Poll interval of the --power-only wait loop: the stop flag is re-checked at
# this rate because a handled signal resumes an interrupted sleep (PEP 475).
POWER_ONLY_POLL_S = 0.2

# --power-only and --hold end on Ctrl-C, SIGTERM, or the SIGALRM --power-off sends.
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)

# A --hold session (ADR 0014): its command loop re-checks its end flag at this
# rate, for the same reason, and repeats a run's stop signal at it (_stop_run).
# HOLD_ABORT_SIGNAL (limits) aborts the acquisition running in it: a signal and
# not a command, because the hold reads no command while it drains an
# acquisition.
HOLD_POLL_S = 0.2
# Largest read of the --hold command stream.
HOLD_COMMAND_READ_BYTES = 4096

# The workers are handed the already-open PPK2 (its serial file descriptor), so
# they must inherit the parent's descriptors: only "fork" does that. Python 3.14
# made "forkserver" the POSIX default, which instead pickles the device and
# leaves the child with a descriptor number owned by something else -- the first
# read then fails with OSError 25 (inappropriate ioctl). Pin the start method
# rather than depend on the interpreter default.
MP_CONTEXT = multiprocessing.get_context("fork")


@dataclass(frozen=True)
class Config:
    """Runtime configuration derived from the command-line arguments."""

    time: int | None
    file: str | None
    # -v and -m as given; None when omitted. They are checked against the
    # selected driver's capabilities, which decide their defaults
    # (device_settings).
    voltage: int | None
    # -s: the samples driver's default when omitted (DEFAULT_SAMPLES); None
    # for a records driver, which then writes every value (ADR 0021).
    samples: int | None
    mode: str | None
    ppsptp: bool
    stop: bool
    power_off: bool
    output_addr: tuple[str, int] | None
    power_only: bool
    # Hold the DUT power and run acquisitions on command (ADR 0014).
    hold: bool
    # The selected driver's registry name, and the serial of the unit to open
    # (None: the only one connected).
    driver: str
    device: str | None
    # Actions that exit without acquiring: list the drivers, or check that the
    # run could start.
    list_drivers: bool
    check: bool
    # --pico-range-mv, --pico-shunt-ohm and --pico-gain as given; None when
    # omitted. Checked against the selected driver in device_settings.
    pico_range_mv: int | None
    pico_shunt_ohm: float | None
    pico_gain: float | None
    # --format, --driver-config and --channels as given; None
    # when omitted. Checked against the selected driver in device_settings.
    output_format: str | None = None
    driver_config: str | None = None
    channels: str | None = None
    # -d and -V. The command line's set the process's logging once; inside a
    # --hold session each acquisition's apply while it runs.
    debug: bool = False
    verbose: bool = False


class HoldCommandError(Exception):
    """A --hold command that cannot be carried out; the hold goes on unchanged."""


class OutputEndedError(Exception):
    """An acquisition's collector failed, or its reader without a driver error (ADR 0014 A3, A7)."""


@dataclass(frozen=True)
class Workers:
    """The processes an acquisition runs on.

    ``unix_time`` is None in --no-pps-ptp mode, where no timestamp is serialized.
    """

    reader: multiprocessing.process.BaseProcess
    collector: multiprocessing.process.BaseProcess
    unix_time: multiprocessing.process.BaseProcess | None
    # Receives the driver error the reader failed with, if it failed with one
    # (read_until_stopped).
    reader_failure: Connection


@dataclass
class HoldRun:
    """The acquisition running inside a --hold session, and how often it was aborted.

    ``output_ended`` is set once the hold has seen its collector end.
    """

    config: Config
    queue: Queue
    workers: Workers
    aborts: int = 0
    output_ended: bool = False


@dataclass
class HoldState:
    """What a --hold session's command loop and signal handler share.

    ``log_level`` is the hold's own root log level, which each acquisition's
    -d or -V lowers while it runs.
    """

    log_level: int
    run: HoldRun | None = None
    ending: bool = False


def _build_parser(add_help: bool = True) -> argparse.ArgumentParser:
    """Declare the command-line interface (no validation happens here).

    Without ``add_help``, -h is an unknown option rather than help printed on
    stdout, which carries a --hold session's events.
    """
    parser = argparse.ArgumentParser(
        description="Monitor the current a device under test draws, through the selected "
                    "acquisition driver (--driver).", add_help=add_help)

    # The actions other than running: at most one per invocation.
    actions = parser.add_mutually_exclusive_group()

    # Argument to stop the running acquisition process
    actions.add_argument("-stop", "--stop", action="store_true",
                         help="Stop the running acquisition. Refuses a --power-only or --hold process, "
                              "which holds the DUT power: --power-off ends it.")

    # Argument to end the process that holds the DUT power (ADR 0020)
    actions.add_argument("--power-off", action="store_true",
                         help="End the running --power-only or --hold process, powering the DUT off "
                              "(a --hold process stops its running acquisition first). Refuses an "
                              "acquisition: --stop ends it.")

    # Argument to specify the monitoring duration (in seconds)
    parser.add_argument("-t", "--time", type=int, default=None,
                        help="Duration of the acquisition in seconds (default: until --stop).")

    # Argument to specify the monitoring mode (source_meter or ampere_meter).
    # Defaults to ampere_meter as a fail-safe: forgetting -m must not make the
    # PPK2 source voltage into an (externally-)powered DUT (see ADR 0007). The
    # default is applied in device_settings, once the driver is known.
    parser.add_argument("-m", "--mode", type=str, choices=list(MODES),
                        default=None,
                        help=f"Specifies the mode of operation (source_meter or ampere_meter, "
                             f"default = {DEFAULT_MODE}). "
                             "source_meter powers the DUT from the PPK2 and must be requested explicitly.")

    # Argument to specify the output file
    parser.add_argument("-f", "--file", type=str,
                        help="Output file for the rows (default: stdout; --output-addr streams them instead).")

    # Argument to set source voltage; its range and default are the driver's
    # (device_settings).
    parser.add_argument("-v", "--voltage", type=int, default=None,
                        help=f"PPK2 only: the source voltage in mV (must be between {VOLTAGE_MIN_MV} "
                             f"and {VOLTAGE_MAX_MV}mV, default = {DEFAULT_VOLTAGE_MV}mV); "
                             "the other drivers refuse it.")

    # Argument to set samples per second; its default depends on the driver's
    # pipeline (process_arguments).
    parser.add_argument("-s", "--samples", type=int, default=None,
                        help=f"Specifies the number of samples per second (must be between "
                             f"{SAMPLES_MIN} and {SAMPLES_MAX}, default = {DEFAULT_SAMPLES}). "
                             "A records driver takes 1 to its own maximum and writes every value "
                             "when it is omitted.")

    # Enable debug mode for detailed logging
    parser.add_argument("-d", "--debug", action="store_true",
                        help="Enable debug mode to display detailed execution logs.")

    # Enable verbose mode for more detailed output
    parser.add_argument("-V", "--verbose", action="store_true",
                        help="Enable verbose mode to provide more detailed output.")

    # PPS/PTP is used by default; this flag disables it. There is no positive
    # form: it would be redundant with the default and would mean changing the
    # historical default behavior (PPS/PTP is the tool's primary mode).
    parser.add_argument("-npps", "--no-pps-ptp", action="store_true",
                        help="Disable the use of PPS and PTP for time synchronization. Use system time for timestamping (continuous timeline anchored on the first read). --samples selects the output rate by averaging consecutive raw samples.")

    # Stream measurements as plain-text lines to a TCP endpoint instead of writing
    # a CSV. Used by the containerized service (service/); the data_collector
    # connects to HOST:PORT and streams the same text it would print. Mutually
    # exclusive with -f/--file.
    parser.add_argument("--output-addr", type=str, default=None,
                        help="Stream measurements as text lines to HOST:PORT (TCP) instead of writing to a file/stdout. Mutually exclusive with -f.")

    # Power the DUT without acquiring: a DUT cabled in ampere-meter mode is only
    # powered while the PPK2 lets current flow, so flashing firmware onto it
    # requires keeping the PPK2 conducting from another shell (see README).
    parser.add_argument("-P", "--power-only", action="store_true",
                        help="Only power the DUT, without acquiring: keep the PPK2 conducting so a DUT cabled in ampere-meter mode stays powered (e.g. to flash firmware from another shell). Runs until Ctrl-C, SIGTERM, or --power-off.")

    # The service's power-only session (ADR 0014): the DUT stays powered while
    # acquisitions start and stop on the JSON commands read from stdin.
    parser.add_argument("--hold", action="store_true",
                        help="Power the DUT, then run acquisitions on the JSON commands read from stdin, "
                             "keeping the DUT powered between them; events are written to stdout "
                             "(service-facing, ADR 0014). Runs until end of input, Ctrl-C, SIGTERM, or --power-off.")

    # The acquisition hardware (ADR 0013). Omitted, it is the PPK2, so every
    # existing command line keeps its meaning. Any name is accepted here: an
    # unregistered one is reported with its error code like any driver failure.
    parser.add_argument("--driver", type=str, default=registry.DEFAULT_DRIVER, metavar="NAME",
                        help=f"Acquisition driver: {', '.join(registry.DRIVERS)} "
                             f"(default = {registry.DEFAULT_DRIVER}).")

    parser.add_argument("--device", type=str, default=None, metavar="SERIAL",
                        help="Serial number of the unit to use when several units of the driver are connected.")

    actions.add_argument("--list-drivers", action="store_true",
                         help="List the registered drivers and whether each can be loaded here, then exit. "
                              "Touches no hardware.")

    actions.add_argument("--check", action="store_true",
                         help="Check the driver, its dependencies, the options, the unit and its "
                              "initialization, then exit without powering the DUT or acquiring.")

    # The PicoScope's CH A and the current sensor in front of it (ADR 0013,
    # 2.3). The transfer function has no default: a wrong one would silently
    # scale every sample. Checked in device_settings, once the driver is known.
    parser.add_argument("--pico-range-mv", type=int, default=None, metavar="MV",
                        help=f"PicoScope CH A input range, +/- mV: one of the unit's model's ranges "
                             f"(default = {PICO_DEFAULT_RANGE_MV}).")
    parser.add_argument("--pico-shunt-ohm", type=float, default=None, metavar="OHM",
                        help="Resistance of the current sensor's shunt, in ohms. Required with "
                             "--driver picoscope.")
    parser.add_argument("--pico-gain", type=float, default=None, metavar="GAIN",
                        help="Gain of the amplifier between the shunt and PicoScope CH A. Required "
                             "with --driver picoscope.")

    # A records driver's output format and capability-controlled driver options
    # (ADRs 0021 and 0023). Checked in device_settings, once the driver is known.
    parser.add_argument("--format", type=str, choices=list(OUTPUT_FORMATS), default=None,
                        dest="output_format",
                        help=f"Line format of a records driver: legacy (\"<t> ; <mA>\", one channel) or "
                             f"rich (one JSON record per line) (default = {DEFAULT_OUTPUT_FORMAT}). "
                             "A samples driver writes legacy lines only.")
    parser.add_argument("--driver-config", type=str, default=None, metavar="PATH",
                        help="The driver's configuration file. Required when the driver needs one.")
    parser.add_argument("--channels", type=str, default=None, metavar="IDS",
                        help="Comma-separated channel ids (m<module>.ch<index>) to acquire "
                             "(default = every enabled channel; legacy needs exactly one).")

    return parser


def _fail(parser: argparse.ArgumentParser, message: str) -> None:
    """Report an invalid invocation and exit. Never returns."""
    logger.error(message)
    parser.print_usage(sys.stderr)
    sys.exit(1)


def _configure_logging(verbose: bool, debug: bool) -> None:
    """Set the root log level from the verbosity flags.

    basicConfig is called at most once, and with the level the flags actually
    ask for. Calling it twice (once per flag) silently kept the first level,
    which made ``-V -d`` quietly drop the debug logs.
    """
    if debug:
        logging.basicConfig(level=logging.DEBUG)
    elif verbose:
        logging.basicConfig(level=logging.INFO)


def _resolve_ppsptp(no_pps_ptp: bool, driver: str) -> bool:
    """Whether PPS/PTP timestamping is used, given the flag, the driver and this machine.

    Never for a records driver, which timestamps its own lines (ADR 0021).
    """
    if registry.is_records(driver):
        logger.info(f"PPS/PTP does not apply to driver {driver}: it timestamps its own lines.")
        return False
    ppsptp = not no_pps_ptp
    if ppsptp and not UNIX_TIME_AVAILABLE:
        logging.warning("Warning: PPS/PTP (unix_time/gpiozero) is not available on this architecture. Forcing --no-pps-ptp mode.")
        ppsptp = False
    return ppsptp


def _resolve_output_addr(parser: argparse.ArgumentParser,
                         args: argparse.Namespace) -> tuple[str, int] | None:
    """Parse the optional TCP output endpoint (service mode).

    Mutually exclusive with -f/--file: the collector has one sink.
    """
    if args.output_addr is None:
        return None
    if args.file is not None:
        _fail(parser, "Error: --output-addr and -f/--file are mutually exclusive.")
    host, sep, port_str = args.output_addr.rpartition(":")
    if not sep or not host:
        _fail(parser, "Error: --output-addr must be HOST:PORT.")
    try:
        return (host, int(port_str))
    except ValueError:
        _fail(parser, "Error: --output-addr port must be an integer.")
    return None  # unreachable: _fail exits


def _resolve_samples(samples: int | None, driver: str) -> int | None:
    """-s as given; omitted, DEFAULT_SAMPLES for a samples driver, None for a records one."""
    if samples is None and not registry.is_records(driver):
        return DEFAULT_SAMPLES
    return samples


def _validate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject out-of-range values and option combinations that acquire nothing.

    A records driver narrows -s to its own range in device_settings.
    """
    if args.samples is not None and not (SAMPLES_MIN <= args.samples <= SAMPLES_MAX):
        _fail(parser, f"Error: The -s (samples per second) value must be between "
                      f"{SAMPLES_MIN} and {SAMPLES_MAX}.")

    if args.power_only and args.hold:
        _fail(parser, "Error: --power-only and --hold are two modes; use one.")

    # --power-only and --hold perform no acquisition themselves: reject the
    # acquisition-only options so a typo cannot silently produce a run with no
    # output. A --hold session's acquisitions bring their own.
    if args.power_only or args.hold:
        mode = "--hold" if args.hold else "--power-only"
        if args.file is not None or args.output_addr is not None:
            _fail(parser, f"Error: {mode} does not acquire; -f/--output-addr cannot be used with it.")
        if args.time is not None:
            _fail(parser, f"Error: {mode} runs until Ctrl-C or --power-off; -t/--time cannot be used with it.")


def process_arguments(argv: list[str] | None = None, *, for_hold: bool = False) -> Config:
    """
    Parses and validates command-line arguments.

    Args:
        argv: argument list to parse; defaults to sys.argv when None.
        for_hold: parse an acquisition's options inside a --hold session: no
            -h, and the hold's logging is left as it is (:func:`_hold_command`
            applies -d and -V for the acquisition's duration).

    Returns:
        Config: the validated runtime configuration.
    """
    parser = _build_parser(add_help=not for_hold)
    args = parser.parse_args(argv)

    if not for_hold:
        # Configure logging first, so the validation errors below are reported
        # at the verbosity the caller asked for.
        _configure_logging(args.verbose, args.debug)
    _validate(parser, args)

    return Config(
        time=args.time,
        file=args.file,
        voltage=args.voltage,
        samples=_resolve_samples(args.samples, args.driver),
        mode=args.mode,
        ppsptp=_resolve_ppsptp(args.no_pps_ptp, args.driver),
        stop=args.stop,
        power_off=args.power_off,
        output_addr=_resolve_output_addr(parser, args),
        power_only=args.power_only,
        hold=args.hold,
        driver=args.driver,
        device=args.device,
        list_drivers=args.list_drivers,
        check=args.check,
        pico_range_mv=args.pico_range_mv,
        pico_shunt_ohm=args.pico_shunt_ohm,
        pico_gain=args.pico_gain,
        output_format=args.output_format,
        driver_config=args.driver_config,
        channels=args.channels,
        debug=args.debug,
        verbose=args.verbose,
    )


def stop_process() -> None:
    """End the running acquisition (--stop): SIGALRM to the reader in the PID file, then exit.

    Refuses, leaving it running, a process that may hold the DUT power: a
    --power-only or --hold process, or one whose kind the file does not record
    (an older monitor.py's). --power-off ends those (ADR 0020).
    """
    if not os.path.exists(PID_FILE):
        logger.error("No process is currently running.")
        sys.exit(1)

    pid, kind = _read_pid_file()
    if kind != PID_KIND_ACQUISITION:
        logger.error(f"No acquisition is running: process {pid} ({kind or 'kind not recorded'}) "
                     "may hold the DUT power; --power-off ends it.")
        sys.exit(1)
    _signal_and_release(pid)


def power_off_process() -> None:
    """End the running --power-only or --hold process (--power-off), powering the DUT off; exit.

    A --hold process stops its running acquisition first. Refuses an
    acquisition, leaving it running: --stop ends it. With no process, nothing
    holds the DUT power, and there is nothing to do (ADR 0020).
    """
    if not os.path.exists(PID_FILE):
        logger.info("No process holds the DUT power.")
        sys.exit(0)

    pid, kind = _read_pid_file()
    if kind == PID_KIND_ACQUISITION:
        logger.error(f"Process {pid} is an acquisition, not a process holding the DUT power; "
                     "--stop ends it.")
        sys.exit(1)
    _signal_and_release(pid)


def _signal_and_release(pid: int) -> None:
    """Send ``pid`` the SIGALRM every mode stops on, remove the PID file and exit."""
    try:
        os.kill(pid, signal.SIGALRM)
        logger.info(f"Process (PID {pid}) stopped.")
    except ProcessLookupError:
        logger.error("The process no longer exists.")
    os.remove(PID_FILE)
    sys.exit(0)


def _write_pid_file(pid: int, kind: str) -> None:
    """Record the PID --stop or --power-off signals, and its process's kind."""
    with open(PID_FILE, "w") as f:
        f.write(f"{pid}\n{kind}\n")


def _read_pid_file() -> tuple[int, str | None]:
    """The PID file's PID, and its process's kind; None when not recorded (an older monitor.py)."""
    with open(PID_FILE, "r") as f:
        fields = f.read().split()
    return int(fields[0]), (fields[1] if len(fields) > 1 else None)


def _remove_pid_file() -> None:
    """Remove the run's PID file, tolerating its absence."""
    try:
        os.remove(PID_FILE)
    except FileNotFoundError:
        pass


def power_dut_until_stopped(device: Device, driver: str) -> None:
    """Keep the PPK2 conducting so the DUT stays powered, without acquiring.

    Used to program a DUT cabled in ampere-meter mode: the PPK2 sits in series
    with the external supply, so the DUT loses power whenever the PPK2 is not
    letting current flow. The DUT-power switch alone controls the current path
    (switched on by the caller, no measuring involved); this function only waits
    for a stop signal -- SIGINT (Ctrl-C), SIGTERM, or SIGALRM (sent by --power-off) -
    then powers the DUT off and cleans up. ``driver`` names the device in the log.
    """
    stop_requested = False

    def stop_handler(signum, stack):
        nonlocal stop_requested
        stop_requested = True

    for sig in STOP_SIGNALS:
        signal.signal(sig, stop_handler)

    # Own PID (single process, no children): lets --power-off end this mode and
    # the startup check reject a concurrent acquisition.
    _write_pid_file(os.getpid(), PID_KIND_POWER_ONLY)

    logger.info("Power-only mode: DUT powered. Press Ctrl-C (or run --power-off) when done.")

    try:
        while not stop_requested:
            time.sleep(POWER_ONLY_POLL_S)
    finally:
        logger.info(f"turning off {driver}...")
        device.power_off()
        _remove_pid_file()
    logger.info("Power-only mode ended; DUT power is off.")


def start_workers(config: Config, device: Device | RecordDevice, q: Queue) -> Workers:
    """Start the acquisition processes, in the order the acquisition needs.

    The collector (and, in PPS/PTP mode, the timestamp sender) is running before
    the device starts measuring, which is before the reader takes its first
    read: the queue must have a consumer before it has a producer. A records
    driver's run (ADR 0021) has no timestamp sender, and its collector writes
    the device's own lines. A records device starts before either worker
    forks: its start may set the unit up for the run (the MCP39F511N's
    accumulation interval, ADR 0024), which both workers must inherit; the
    reader, its only producer, still starts last.

    Both workers inherit ``device`` through ``fork``: the reader reads from it
    and the collector decodes what it read, or, for a records device, takes its
    lines.

    If a step fails, the processes already started are terminated and joined,
    and the device's measuring is stopped if it had started, before the error
    propagates: none outlives the failed start.
    """
    started: list[multiprocessing.process.BaseProcess] = []
    measuring = False
    try:
        unix_time_process = None
        if registry.is_records(config.driver):
            # The device timestamps and formats its own lines.
            collector_target = data_collector_records
            device.start()
            measuring = True
        elif config.ppsptp:
            # Start the UNIX time serialization and transmission process in a
            # separate process.
            unix_time_process = MP_CONTEXT.Process(target=unix_time)
            unix_time_process.start()
            started.append(unix_time_process)
            logger.info(f"UNIX time process started with PID {unix_time_process.pid}")
            collector_target = data_collector
        else:
            # Without PTP the collector stamps on system time instead.
            collector_target = data_collector_noptp

        # A separate process, so decoding never blocks the device read.
        collector = MP_CONTEXT.Process(
            target=collector_target,
            args=(config.file, config.samples, device, q, config.output_addr),
        )
        collector.start()
        started.append(collector)
        logger.info(f"Data collector process started with PID {collector.pid}{_mode_note(config)}")

        # Start measuring where the parent does it (the PPK2); a device streamed
        # from its reader_session() starts there instead (the PicoScope). A
        # samples device then delivers 100 samples per millisecond, the rate of
        # the ADR 0013 contract. A records device has started above.
        if not measuring:
            device.start()
            measuring = True

        # The reader sends back the driver error it fails with, if any.
        reader_failure, failure_end = MP_CONTEXT.Pipe(duplex=False)
        reader_process = MP_CONTEXT.Process(
            target=read_until_stopped, args=(config.time, device, q, config.ppsptp, failure_end)
        )
        reader_process.start()
        # The reader holds the only other end, so the pipe ends when the reader does.
        failure_end.close()
        logger.info(f"Reader process started with PID {reader_process.pid}")
    except BaseException:
        # A started worker left running would block this process's exit:
        # multiprocessing joins its children then. The SIGTERM is repeated
        # until the worker exits: one that reaches it while it is still being
        # forked is lost, as _stop_run's can be, and a step can fail that soon
        # after the collector's fork (a device that fails to start).
        for process in started:
            while process.exitcode is None:
                process.terminate()
                process.join(HOLD_POLL_S)
        if measuring:
            device.stop()
        raise

    return Workers(reader=reader_process, collector=collector, unix_time=unix_time_process,
                   reader_failure=reader_failure)


def read_until_stopped(time_value: int | None, device: Device | RecordDevice, q: Queue,
                       ppsptp: bool, failure: Connection) -> None:
    """The reader process: :func:`reader.reader`, a driver error sent to the parent.

    A device the parent must not touch is opened and streamed here (the
    PicoScope's ``reader_session()``, ADR 0013, 3), so this is where its
    failures happen. The error goes through ``failure`` to the parent, which
    tears the run down and reports it (:func:`run_acquisition`); any other error
    ends this process as before.
    """
    try:
        reader(time_value, device, q, ppsptp)
    except MonitoringDriverError as error:
        failure.send(error)
        sys.exit(1)


def stop_workers(config: Config, device: Device | RecordDevice, q: Queue, workers: Workers,
                 power_off: bool = True) -> None:
    """Wind the acquisition down in order, losing nothing that was measured.

    The reader stops first (on its own alarm or on --stop): the caller has
    waited for it (:func:`_wait_for_reader`) or seen it end (the hold). Then the
    timestamp sender stops, then the device; only then is the collector
    released with the None sentinel, so it drains everything still queued
    before exiting. With ``power_off`` False the DUT stays powered: an
    acquisition inside a --hold session (ADR 0014).
    """
    if workers.unix_time is not None:
        # The reader process stops after the specified time duration, so the
        # UNIX time process can now be safely terminated.
        logger.info(f"waiting for UNIX time process to end (PID = {workers.unix_time.pid})...")
        workers.unix_time.terminate()
        workers.unix_time.join()
        logger.info("UNIX time process finished.")

    try:
        if power_off:
            # Turn off DUT power after monitoring is complete
            logger.info(f"turning off {config.driver}...")
            device.power_off()  # disable DUT power
        device.stop()
    finally:
        # Even when the device fails, the reader has stopped: the collector is
        # still released, and writes out what was measured.
        logger.info(f"waiting for reader process to end (PID = {workers.reader.pid})...")
        _join_reader(workers)
        logger.info("Reader process finished.")

        # Signal the data collector process to stop by sending a None value
        # through the queue; it exits once it has flushed its backlog. One that
        # has ended (its output failed, or an abort killed it) takes none:
        # queued for nobody, the sentinel would start the queue's feeder thread
        # here and leave it blocked on a full pipe.
        if workers.collector.is_alive():
            q.put(None)

        logger.info(f"waiting for data collector process to end (PID = {workers.collector.pid}){_mode_note(config)}...")
        workers.collector.join()
        logger.info(f"Data collector process finished{_mode_note(config)}.")


def _mode_note(config: Config) -> str:
    """Log suffix distinguishing the non-PTP collector from the PPS/PTP one."""
    return "" if config.ppsptp else " (non-PTP mode)"


def run_acquisition(config: Config, device: Device | RecordDevice) -> None:
    """Run one acquisition from start to teardown.

    Raises:
        MonitoringDriverError: the reader failed with it (:func:`read_until_stopped`);
            the run has been torn down and its PID file removed.
        OSError, MonitoringDriverError: the device failed the teardown; the
            workers have been released and the PID file removed.
        OutputEndedError: the collector exited with an error (its output
            failed, or it saw no PPS edge: ADR 0017), or the reader did without
            sending one; the run has been torn down and its PID file removed.
    """
    time.sleep(0.1)  # Short delay to avoid capturing startup noise

    # Queue for inter-process communication
    q = MP_CONTEXT.Queue()
    workers = start_workers(config, device, q)

    # Store the reader's process ID in a file: --stop signals it, and the
    # startup check below refuses a second concurrent run because of it.
    _write_pid_file(workers.reader.pid, PID_KIND_ACQUISITION)

    _wait_for_reader(config, workers)
    try:
        stop_workers(config, device, q, workers)
    except (OSError, MonitoringDriverError):
        # The device failed the teardown (an unplugged PPK2), which released
        # the workers all the same: the run is over, and a PID file left
        # behind would refuse the next one (ADR 0014 A6).
        _remove_pid_file()
        raise

    # Clean up PID file if monitoring was for a fixed time
    if config.time is not None:
        _remove_pid_file()

    failure = _reader_failure(workers)
    if failure is not None:
        _remove_pid_file()
        raise failure
    output_end = _output_end(workers)
    if output_end is not None:
        # Also without -t: the PID file would refuse the next run.
        _remove_pid_file()
        raise OutputEndedError(output_end)


def _wait_for_reader(config: Config, workers: Workers) -> None:
    """Wait for the reader to end, for at most the run's -t; end it if the output ends first.

    A collector that ends under a running reader (its output failed) leaves the
    reader reading for nobody and, once the queue's pipe is full, unable even
    to exit: it is terminated, as inside a hold (:func:`_end_reading`). As
    before, the teardown starts once -t has elapsed, even if the reader is
    still flushing its backlog.
    """
    logger.info(f"waiting for reader process for {config.time} seconds (PID = {workers.reader.pid})...")
    ready = wait([workers.reader.sentinel, workers.collector.sentinel], timeout=config.time)
    if workers.collector.sentinel in ready and workers.reader.exitcode is None:
        _end_reading(workers)


def _join_reader(workers: Workers) -> None:
    """Wait for the reader to exit; end it if the collector ends first (ADR 0014 A6).

    A reader whose last reads fill the queue's pipe exits only once the
    collector has read them: a collector that ends meanwhile (a crash, an
    output that fails mid-run) would leave the reader, and this wait, blocked
    forever. The reader is then ended as :func:`_wait_for_reader` ends it.
    """
    wait([workers.reader.sentinel, workers.collector.sentinel])
    if workers.reader.exitcode is None:
        _end_reading(workers)
    workers.reader.join()


def _output_end(workers: Workers) -> str | None:
    """How the run's output ended if a worker failed; None if both exited normally.

    Both have ended. A collector that ended the run for want of a PPS edge, or
    of a Unix time to anchor the labels, is named as such (ADR 0017 and its
    amendment 1). A reader normally exits with 0, or on the SIGALRM of a stop
    that reaches it before its handler is set.
    """
    code = workers.collector.exitcode
    if code == 0:
        reader_code = workers.reader.exitcode
        if reader_code in (0, -signal.SIGALRM):
            return None
        return f"the acquisition's reader failed (exit code {reader_code})"
    if code == NO_PPS_EXIT_CODE:
        return (f"the acquisition ended: no PPS edge on D0 for {NO_PPS_TIMEOUT_S} s "
                f"(collector exit code {code})")
    if code == NO_UNIX_TIME_EXIT_CODE:
        return (f"the acquisition ended: no on-time Unix time on D1 for "
                f"{NO_UNIX_TIME_TIMEOUT_S} s (collector exit code {code})")
    return f"the acquisition's output ended (collector exit code {code})"


def _reader_failure(workers: Workers) -> MonitoringDriverError | None:
    """Return the driver error the reader sent, None if it sent none; the reader has ended."""
    with workers.reader_failure as failure:
        try:
            return failure.recv()
        except EOFError:
            return None


def hold_until_ended(config: Config, device: Device, serial: str,
                     commands_fd: int = 0, events: TextIO = sys.stdout) -> None:
    """Keep the DUT powered and run acquisitions on command until the hold ends (ADR 0014).

    The service's power-only session. The caller powered the DUT; acquisitions
    only start and stop the device's measuring, so the DUT stays powered across
    them. Commands are JSON lines read from ``commands_fd``:
    ``{"cmd": "start", "argv": [...]}``, an acquisition's options
    (:func:`_hold_run_config`), and ``{"cmd": "stop"}``. Events are JSON lines
    written to ``events``: ``ready`` (with ``serial``), ``started``, ``ended``
    (with ``aborted`` and ``error``) and ``rejected`` (with ``cmd`` and ``message``).

    The hold ends on end of input, SIGINT, SIGTERM or SIGALRM (``--power-off``): a
    running acquisition is stopped as by ``stop``, then the DUT is powered off
    and the unit closed. SIGUSR2 aborts the running acquisition and keeps the
    hold (:func:`_abort_run`).
    """
    holder = os.getpid()
    # A handler for the levels the acquisitions ask for, if the hold's own
    # flags installed none; the hold's level stays as it is.
    logging.basicConfig()
    state = HoldState(log_level=logging.getLogger().level)
    previous = {}

    def on_signal(signum: int, stack: FrameType | None) -> None:
        if os.getpid() != holder:
            # A worker forked from the hold: react as it would without the hold.
            signal.signal(signum, previous[signum])
            os.kill(os.getpid(), signum)
        elif signum == HOLD_ABORT_SIGNAL:
            _abort_run(state.run)
        else:
            state.ending = True

    for sig in (*STOP_SIGNALS, HOLD_ABORT_SIGNAL):
        handler = signal.signal(sig, on_signal)
        previous[sig] = signal.SIG_DFL if handler is None else handler
    try:
        # Own PID: --power-off ends the hold, and the startup check refuses a
        # concurrent run.
        _write_pid_file(holder, PID_KIND_HOLD)
        logger.info("Hold: DUT powered; waiting for acquisition commands.")
        _emit(events, "ready", serial=serial)
        _serve_hold(config, device, commands_fd, events, state)
    finally:
        try:
            if state.run is not None:
                _stop_run(state.run)
                _finish_run(device, state.run, state, events)
        finally:
            logger.info(f"turning off {config.driver}...")
            device.power_off()
            device.close()
            _remove_pid_file()
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    logger.info("Hold ended; DUT power is off.")


def _serve_hold(config: Config, device: Device, commands_fd: int, events: TextIO,
                state: HoldState) -> None:
    """Carry out the hold's commands until it is asked to end or its input ends."""
    pending = b""
    while not state.ending:
        watched = [commands_fd]
        run = state.run
        if run is not None:
            watched.append(run.workers.reader.sentinel)
            if not run.output_ended:
                # Watched until it ends: an ended process's sentinel stays
                # readable, and would turn this loop into a busy one.
                watched.append(run.workers.collector.sentinel)
        readable, _, _ = select.select(watched, [], [], HOLD_POLL_S)
        if run is not None and not run.output_ended and run.workers.collector.sentinel in readable:
            run.output_ended = True
            if not run.aborts and run.workers.reader.exitcode is None:
                # The output ended (the collector failed) under a running
                # reader, which now reads for nobody and, once the queue's pipe
                # is full, could not even exit: end it, and the run with it. An
                # aborted run is left to its abort, which escalates on its own.
                _end_reading(run.workers)
        if run is not None and run.workers.reader.sentinel in readable:
            # The reader ended: stopped, its -t elapsed, aborted, failed, or
            # ended because the output did.
            _finish_run(device, run, state, events)
        if commands_fd in readable:
            chunk = os.read(commands_fd, HOLD_COMMAND_READ_BYTES)
            if not chunk:
                return  # end of input ends the hold
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                if line.strip():
                    _hold_command(line, config, device, events, state)


def _hold_command(line: bytes, hold: Config, device: Device, events: TextIO,
                  state: HoldState) -> None:
    """Carry out one command of a --hold session; one it refuses changes nothing.

    A refusal names the refused command (``cmd``, None if unreadable), so a
    stop refused because its run had just ended is never taken for the refusal
    of a start sent after it.
    """
    name = None
    try:
        try:
            command = json.loads(line)
        except json.JSONDecodeError as error:
            raise HoldCommandError(f"not a JSON command: {error}") from None
        name = command.get("cmd") if isinstance(command, dict) else None
        if name == "start":
            if state.run is not None:
                raise HoldCommandError("an acquisition is already running")
            run = _hold_run_config(hold, command.get("argv"))
            # The run's -d or -V, set before its workers fork so they log at it too.
            logging.getLogger().setLevel(_run_log_level(run, state.log_level))
            try:
                state.run = _start_run(run, device)
            except (OSError, MonitoringDriverError) as error:
                # start_workers released what it had started; the DUT stays powered.
                logging.getLogger().setLevel(state.log_level)
                raise HoldCommandError(f"the acquisition could not start: {_error_text(error)}") from None
            _emit(events, "started")
        elif name == "stop":
            if state.run is None:
                raise HoldCommandError("no acquisition is running")
            _stop_run(state.run)
        else:
            raise HoldCommandError(f"unknown command {name!r}")
    except HoldCommandError as error:
        logger.error(f"hold: {error}")
        _emit(events, "rejected", cmd=name, message=str(error))


def _hold_run_config(hold: Config, argv: object) -> Config:
    """Parse an acquisition's options for a --hold session, as a command line's.

    What the hold owns stays the hold's: the driver, the unit, the mode and the
    voltage, which enters the PPK2's calibration. The run writes to
    --output-addr or -f, since stdout carries the hold's events. Only a hold in
    HOLD_ACQUISITION_MODE runs acquisitions, as the service enforces too.

    Raises:
        HoldCommandError: the options are invalid, or not for a run inside a hold.
    """
    # An omitted -m is the driver's default (device_settings): DEFAULT_MODE,
    # since a driver that switches DUT power has modes.
    mode = hold.mode or DEFAULT_MODE
    if mode != HOLD_ACQUISITION_MODE:
        raise HoldCommandError(f"acquisitions inside a hold need {HOLD_ACQUISITION_MODE}; "
                               f"this hold is in {mode}")
    if not (isinstance(argv, list) and all(isinstance(arg, str) for arg in argv)):
        raise HoldCommandError("'argv' must be a list of strings")
    try:
        run = process_arguments(argv, for_hold=True)
    except SystemExit:
        # Already reported on stderr; a bad command must not end the hold.
        raise HoldCommandError(f"invalid acquisition options: {' '.join(argv)}") from None
    given = [option for option, is_given in (
        ("--driver", run.driver != hold.driver), ("--device", run.device is not None),
        ("-m", run.mode is not None), ("-v", run.voltage is not None),
        ("--pico-range-mv", run.pico_range_mv is not None),
        ("--pico-shunt-ohm", run.pico_shunt_ohm is not None),
        ("--pico-gain", run.pico_gain is not None),
        ("--format", run.output_format is not None),
        ("--driver-config", run.driver_config is not None),
        ("--channels", run.channels is not None),
        ("-P", run.power_only), ("--hold", run.hold), ("--stop", run.stop),
        ("--power-off", run.power_off),
        ("--check", run.check), ("--list-drivers", run.list_drivers)) if is_given]
    if given:
        raise HoldCommandError(f"{', '.join(given)} cannot be given to an acquisition inside a hold")
    if run.file is None and run.output_addr is None:
        raise HoldCommandError("an acquisition inside a hold writes to --output-addr or -f: "
                               "stdout carries the hold's events")
    return run


def _run_log_level(run: Config, hold_level: int) -> int:
    """The root log level while ``run`` runs: the more verbose of its own and the hold's."""
    if run.debug:
        level = logging.DEBUG
    elif run.verbose:
        level = logging.INFO
    else:
        level = logging.WARNING
    return min(level, hold_level)


def _start_run(config: Config, device: Device) -> HoldRun:
    """Start an acquisition inside the hold, as run_acquisition does, powering nothing."""
    time.sleep(0.1)  # Short delay to avoid capturing startup noise
    q = MP_CONTEXT.Queue()
    return HoldRun(config=config, queue=q, workers=start_workers(config, device, q))


def _stop_run(run: HoldRun) -> None:
    """Stop the run's reader by its own stop path, the SIGALRM --stop sends; wait for it.

    The signal is repeated until the reader exits: one that reaches it while it
    is still being forked is lost, since a forked child clears its pending
    signals, and a stop can follow a start that closely.

    A reader whose last reads fill the queue's pipe exits only once the
    collector has read them: if the collector ends first, the reader is ended
    as on any output end (:func:`_end_reading`, ADR 0014 A6), unless an abort
    is ending the run, which escalates on its own.
    """
    reader = run.workers.reader
    while reader.exitcode is None:
        if not run.aborts and run.workers.collector.exitcode is not None:
            _end_reading(run.workers)
            return
        try:
            os.kill(reader.pid, signal.SIGALRM)
        except ProcessLookupError:
            return
        reader.join(HOLD_POLL_S)


def _end_reading(workers: Workers) -> None:
    """Terminate the reader and the timestamp sender of a run whose output ended; wait for the reader.

    The reader's SIGTERM is repeated until it exits: the output can end while
    the reader is still being forked, and a signal that reaches it then is
    lost, as :func:`_stop_run`'s can be.
    """
    if workers.unix_time is not None:
        workers.unix_time.terminate()
    reader = workers.reader
    while reader.exitcode is None:
        reader.terminate()
        reader.join(HOLD_POLL_S)


def _abort_run(run: HoldRun | None) -> None:
    """Terminate the workers of the hold's acquisition: SIGTERM, then SIGKILL on the next abort.

    Runs in the SIGUSR2 handler. The hold survives: the run ends through the
    usual teardown (:func:`_finish_run`), which then finds its workers gone.
    """
    if run is None:
        return
    run.aborts += 1
    for process in (run.workers.reader, run.workers.collector, run.workers.unix_time):
        # Through the Process API, which skips a worker already reaped (the
        # teardown joins them one by one): its PID may belong to another
        # process by now.
        if process is not None:
            if run.aborts == 1:
                process.terminate()
            else:
                process.kill()


def _finish_run(device: Device, run: HoldRun, state: HoldState, events: TextIO) -> None:
    """Tear down ``run``, the hold's acquisition, whose reader ended or was told to; report it.

    A device that fails during the teardown ends the run with that error, and
    the hold goes on: stop_workers released the workers all the same.
    """
    if run.aborts:
        # The abort signalled the collector: once it has ended, the teardown
        # queues no sentinel for it, so no feeder thread is left in the hold.
        run.workers.collector.join()
    teardown_error = None
    try:
        stop_workers(run.config, device, run.queue, run.workers, power_off=False)
    except (OSError, MonitoringDriverError) as error:
        teardown_error = f"the acquisition's teardown failed: {_error_text(error)}"
        logger.error(f"hold: {teardown_error}")
    if run.aborts:
        # A killed worker may have left the queue unusable: never wait on it.
        # One case still leaves its feeder thread blocked here: an abort during
        # the drain, the sentinel already queued for a collector that then
        # stalls and is killed with the pipe full (ADR 0014, addendum).
        run.queue.cancel_join_thread()
        run.queue.close()
    else:
        # Join the queue's feeder thread before the next acquisition forks
        # from this process.
        run.queue.close()
        run.queue.join_thread()
    failure = _reader_failure(run.workers)
    state.run = None
    logging.getLogger().setLevel(state.log_level)
    error = teardown_error
    if not run.aborts:
        error = _output_end(run.workers) or error
    if failure is not None:
        # The reader's failure is the cause; a teardown error follows from it.
        _report_driver_error(failure)
        error = _error_text(failure)
    _emit(events, "ended", aborted=run.aborts > 0, error=error)


def _error_text(error: Exception) -> str:
    """``error`` as a hold event reports it: a driver error with its code."""
    if isinstance(error, MonitoringDriverError):
        return f"error[{error.code}]: {error}"
    return str(error)


def _emit(events: TextIO, event: str, **fields: object) -> None:
    """Write one hold event as a JSON line; a reader that is gone does not stop the hold."""
    try:
        events.write(json.dumps({"event": event, **fields}) + "\n")
        events.flush()
    except OSError as error:
        logger.warning(f"hold event {event!r} not delivered: {error}")


def select_device(driver: str, units: list[DeviceInfo], serial: str | None) -> DeviceInfo:
    """Choose the unit to open among the ``units`` driver ``driver`` detected.

    ``serial`` (--device) names it; without it, exactly one unit must be connected.

    Raises:
        DeviceNotFoundError: no unit is connected, or none with ``serial``.
        MultipleDevicesError: several units are connected and ``serial`` is None.
    """
    candidates = units if serial is None else [unit for unit in units if unit.serial == serial]
    if not candidates:
        message = "no unit is connected" if serial is None else f"no unit with serial {serial} is connected"
        if units:
            connected = ", ".join(f"{unit.serial} ({unit.model})" for unit in units)
            message = f"{message} (connected: {connected})"
        raise DeviceNotFoundError(message, driver=driver)
    if len(candidates) > 1:
        raise MultipleDevicesError("several units are connected", driver=driver, devices=candidates,
                                   hint="choose one with --device SERIAL")
    return candidates[0]


def device_settings(config: Config, driver: Driver | RecordDriver) -> DeviceSettings:
    """Check the options against what ``driver`` can do; return what it opens the unit with.

    Runs before any hardware is touched (ADR 0013, 2.3). A samples driver must
    deliver the contract's sample rate (2.1), which the collector would
    otherwise refuse only once forked. An omitted -m or -v takes its default
    when the driver has that capability (ampere_meter for -m, ADR 0007) and
    stays None otherwise; a given one must be within the driver's capabilities,
    and --power-only and --hold need DUT power control. The --pico-* options
    are the PicoScope's (:func:`_pico_settings`); --format is a records driver's,
    and --driver-config and --channels follow the driver's capability flags
    (:func:`_record_settings`).

    Raises:
        DriverConfigurationError: an option the driver cannot honour.
    """
    capabilities = driver.capabilities

    def invalid(message: str) -> DriverConfigurationError:
        return DriverConfigurationError(message, driver=driver.name)

    records = registry.is_records(driver.name)
    if not records and capabilities.sample_rate_hz != PPK2_SAMPLE_RATE_HZ:
        raise invalid(f"the driver delivers {capabilities.sample_rate_hz} samples per second; "
                      f"the collector needs {PPK2_SAMPLE_RATE_HZ}")

    mode = config.mode
    if mode is None:
        mode = DEFAULT_MODE if DEFAULT_MODE in capabilities.modes else None
    elif mode not in capabilities.modes:
        supported = ", ".join(capabilities.modes) or "none"
        raise invalid(f"-m {mode} is not supported (supported modes: {supported})")

    voltage = config.voltage
    if capabilities.source_voltage_mv is None:
        if voltage is not None:
            raise invalid("-v does not apply: the driver does not supply the DUT")
    else:
        low, high = capabilities.source_voltage_mv
        if voltage is None:
            voltage = DEFAULT_VOLTAGE_MV
        elif not low <= voltage <= high:
            raise invalid(f"the -v (voltage) value must be between {low} and {high} mV, got {voltage}")

    if (config.power_only or config.hold) and not capabilities.dut_power_control:
        mode = "--hold" if config.hold else "--power-only"
        raise invalid(f"{mode} needs a driver that switches DUT power")

    return DeviceSettings(mode=mode, source_voltage_mv=voltage,
                          **_pico_settings(config, driver.name),
                          **_record_settings(config, driver.name, capabilities, records))


def _record_settings(config: Config, driver: str, capabilities: DriverCapabilities,
                     records: bool) -> dict[str, str | int | None]:
    """Check output and capability-controlled options; return DeviceSettings fields.

    A samples driver writes legacy lines only. A records driver's -s must be
    within its ``samples_range``; omitted, it writes every value (ADR 0021).
    The driver's independent ``config_file`` and ``channel_selection`` flags
    decide whether it takes --driver-config and --channels (ADR 0023).

    Raises:
        DriverConfigurationError: an option the driver cannot honour.
    """
    def invalid(message: str) -> DriverConfigurationError:
        return DriverConfigurationError(message, driver=driver)

    if not records and config.output_format == "rich":
        raise invalid("--format rich applies to a records driver only: this driver writes legacy lines")
    if not capabilities.config_file:
        if config.driver_config is not None:
            raise invalid(f"--driver-config does not apply to --driver {driver}: "
                          "it takes no configuration file")
    elif not config.driver_config:
        raise invalid(f"--driver-config is required with --driver {driver}")
    if not capabilities.channel_selection and config.channels is not None:
        raise invalid(f"--channels does not apply to --driver {driver}: "
                      "it has no channel selection")
    bounds = capabilities.samples_range
    if config.samples is not None and bounds is not None:
        low, high = bounds
        if not low <= config.samples <= high:
            raise invalid(f"the -s (rows per second) value must be between {low} and {high}, "
                          f"got {config.samples}")
    settings: dict[str, str | int | None] = {"config_path": config.driver_config,
                                           "channels": config.channels}
    if records:
        settings.update(output_format=config.output_format or DEFAULT_OUTPUT_FORMAT,
                        rows_per_s=config.samples)
    return settings


def _pico_settings(config: Config, driver: str) -> dict[str, int | float]:
    """Check the --pico-* options for ``driver``; return them as DeviceSettings fields.

    They belong to the PicoScope (ADR 0013, 2.3), and any other driver refuses
    them. There, --pico-shunt-ohm and --pico-gain are required, since a wrong
    transfer function would silently scale every sample, and must be positive;
    --pico-range-mv defaults to PICO_DEFAULT_RANGE_MV, and the driver checks it
    against the unit's model when it opens the unit.

    Raises:
        DriverConfigurationError: an option the driver cannot honour.
    """
    def invalid(message: str) -> DriverConfigurationError:
        return DriverConfigurationError(message, driver=driver)

    if driver != PICOSCOPE_DRIVER:
        given = [option for option, value in (("--pico-range-mv", config.pico_range_mv),
                                              ("--pico-shunt-ohm", config.pico_shunt_ohm),
                                              ("--pico-gain", config.pico_gain))
                 if value is not None]
        if given:
            verb = "applies" if len(given) == 1 else "apply"
            raise invalid(f"{', '.join(given)} {verb} to --driver {PICOSCOPE_DRIVER} only")
        return {}

    transfer = {"--pico-shunt-ohm": config.pico_shunt_ohm, "--pico-gain": config.pico_gain}
    missing = [option for option, value in transfer.items() if value is None]
    if missing:
        verb = "is" if len(missing) == 1 else "are"
        raise invalid(f"{' and '.join(missing)} {verb} required: the sensor's transfer function "
                      "has no default")
    for option, value in transfer.items():
        if not (math.isfinite(value) and value > 0):
            raise invalid(f"{option} must be a positive number, got {value}")
    range_mv = PICO_DEFAULT_RANGE_MV if config.pico_range_mv is None else config.pico_range_mv
    return {"range_mv": range_mv, "shunt_ohm": config.pico_shunt_ohm, "gain": config.pico_gain}


def open_device(config: Config) -> tuple[DeviceInfo, Device | RecordDevice]:
    """Load the selected driver, check the options, then detect, choose and open its unit.

    A records driver detects its units from its settings (its configuration
    file, ADR 0021).

    Detection, calibration and the open retries (riding out USB re-enumeration)
    belong to the driver, which aborts rather than measure uncalibrated.

    Raises:
        MonitoringDriverError: the driver cannot be loaded, an option is
            invalid for it, or no unit can be chosen or opened; its ``code``
            says which.
    """
    driver = registry.load_driver(config.driver)
    settings = device_settings(config, driver)
    if registry.is_records(config.driver):
        units = driver.detect(settings)
    else:
        units = driver.detect()
    info = select_device(driver.name, units, config.device)
    return info, driver.open(info, settings)


def _report_driver_error(error: MonitoringDriverError) -> None:
    """Print ``error`` as ``error[<code>]: <driver>[/<model>]: <message>``, its hint below."""
    print(f"error[{error.code}]: {error}", file=sys.stderr)
    if error.hint is not None:
        print(f"hint: {error.hint}", file=sys.stderr)


def list_drivers() -> None:
    """Print each registered driver and whether it can be loaded here.

    Loads every adapter, which is what tells, but touches no hardware.
    """
    for name in registry.DRIVERS:
        label = f"{name} (default)" if name == registry.DEFAULT_DRIVER else name
        try:
            registry.load_driver(name)
        except MonitoringDriverError as error:
            print(f"{label}: not usable: error[{error.code}]: {error}")
            if error.hint is not None:
                print(f"  hint: {error.hint}")
        else:
            print(f"{label}: usable")


def main(argv: list[str] | None = None) -> None:
    config = process_arguments(argv)

    if config.stop:
        stop_process()

    if config.power_off:
        power_off_process()

    if config.list_drivers:
        list_drivers()
        return

    # Ensure no other process is running before starting. --check too: opening
    # the unit would disturb an acquisition in progress.
    if os.path.exists(PID_FILE):
        logger.error(f"A process is already running or previous run crashed (if so, remove {PID_FILE})")
        sys.exit(1)

    try:
        info, device = open_device(config)
    except MonitoringDriverError as error:
        _report_driver_error(error)
        sys.exit(1)

    if config.check:
        # Opened, calibrated and configured: a run would start. Release the
        # unit without powering the DUT.
        device.close()
        where = "" if info.location is None else f" at {info.location}"
        print(f"ok: {info.driver}/{info.model}: serial {info.serial}{where}")
        return

    device.power_on()  # enable DUT power

    if config.power_only:
        # Power the DUT without acquiring (e.g. to flash firmware), then exit.
        power_dut_until_stopped(device, config.driver)
        return

    if config.hold:
        # Keep the DUT powered and run acquisitions on command (ADR 0014).
        hold_until_ended(config, device, info.serial)
        return

    try:
        run_acquisition(config, device)
    except MonitoringDriverError as error:
        _report_driver_error(error)
        sys.exit(1)
    except OutputEndedError as error:
        logger.error(str(error))
        sys.exit(1)


if __name__ == "__main__":
    main()

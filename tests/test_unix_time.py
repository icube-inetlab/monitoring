"""Unit tests for the timestamp sender (unix_time/unix_time.py).

This process is what puts the Unix second on the PPK2's D1 input, so the frame it
clocks out is the other half of the decoder the collector runs. The GPIO is faked
here: what is checked is the frame, the cadence, and the release of the pin on
the SIGTERM that ``monitor.py`` stops this process with.
"""

import importlib
import logging
import os
import signal
import threading

import pytest

from serialize import rs232_deserialize, rs232_serialize
from unix_time.unix_time import (
    TIMESTAMP_DATA_BITS,
    TIMESTAMP_PARITY,
    TIMESTAMP_STOP_BITS,
    TX_BAUD_RATE,
    unix_time,
)

# The package re-exports the function under the module's own name, so
# `unix_time.unix_time` resolves to the function; reach the module explicitly.
unix_time_module = importlib.import_module("unix_time.unix_time")


@pytest.fixture(autouse=True)
def restore_signals():
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGUSR1, signal.SIGTERM)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


class FakeTx:
    """Stand-in for the gpiozero DigitalOutputDevice."""

    def __init__(self):
        self.value = 1
        self.off_calls = 0
        self.closed = False

    def off(self):
        self.off_calls += 1

    def close(self):
        self.closed = True


class FakeClock:
    """Drives the second-aligned loop deterministically.

    Every ``sleep`` advances the clock by exactly what was asked, plus
    ``wake_offsets[i]`` for the i-th one (a late or early wake-up), and the
    ``stop_after``-th one raises the process's SIGTERM instead, which is how
    ``monitor.py`` ends this process.
    """

    def __init__(self, start=1_700_000_000.4, stop_after=2, wake_offsets=None):
        self.now = start
        self.sleeps = []
        self.stop_after = stop_after
        self.wake_offsets = wake_offsets or {}

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        if len(self.sleeps) >= self.stop_after:
            os.kill(os.getpid(), signal.SIGTERM)
        self.now += seconds + self.wake_offsets.get(len(self.sleeps) - 1, 0.0)


@pytest.fixture
def fake_gpio(monkeypatch):
    """Replace the GPIO layer; return the recorder the test inspects."""
    tx = FakeTx()
    record = {"tx": tx, "init": [], "sent": [], "closed": []}

    monkeypatch.setattr(unix_time_module, "rs232_init_gpio",
                        lambda gpio_pin: record["init"].append(gpio_pin) or tx)
    monkeypatch.setattr(unix_time_module, "rs232_send",
                        lambda frame, dev, baud_rate: record["sent"].append((frame, dev, baud_rate)))
    monkeypatch.setattr(unix_time_module, "rs232_close_gpio",
                        lambda dev: record["closed"].append(dev))
    return record


def _frame(second):
    return rs232_serialize(
        second,
        data_bits=TIMESTAMP_DATA_BITS,
        parity=TIMESTAMP_PARITY,
        stop_bits=TIMESTAMP_STOP_BITS,
    )


def _sent_frames(fake_gpio):
    return [frame for frame, _, _ in fake_gpio["sent"]]


def _run(monkeypatch, clock):
    monkeypatch.setattr(unix_time_module, "time", clock)
    with pytest.raises(SystemExit):
        unix_time()


def test_sends_the_serialized_second_on_every_whole_second(monkeypatch, fake_gpio):
    clock = FakeClock(start=1_700_000_000.4, stop_after=2)
    _run(monkeypatch, clock)

    # First sleep lands exactly on the next whole second, and the frame carries
    # that second -- not the fractional time it was scheduled from.
    assert clock.sleeps[0] == pytest.approx(0.6)
    assert len(fake_gpio["sent"]) == 1
    frame, device, baud = fake_gpio["sent"][0]
    assert frame == rs232_serialize(
        1_700_000_001,
        data_bits=TIMESTAMP_DATA_BITS,
        parity=TIMESTAMP_PARITY,
        stop_bits=TIMESTAMP_STOP_BITS,
    )
    assert device is fake_gpio["tx"]
    assert baud == TX_BAUD_RATE


def test_the_frame_is_the_one_the_decoder_expects(monkeypatch, fake_gpio):
    # 35 bits: start + 32 data + even parity + stop. The collector's decoder is
    # framed on exactly that length, so a change here breaks timestamping.
    _run(monkeypatch, FakeClock(stop_after=2))
    frame, _, baud = fake_gpio["sent"][0]
    assert len(frame) == 35
    assert frame[0] == "0" and frame[-1] == "1"
    # The collector keeps its own copy of the frame's parameters
    # (data_collector.py: 110 baud, 32 data bits, even parity, one stop bit):
    # written out here, so that a change on this side alone fails.
    assert rs232_deserialize(frame, data_bits=32, parity="even", stop_bits=1) == 1_700_000_001
    assert baud == 110


def test_initializes_the_tx_pin_once(monkeypatch, fake_gpio):
    # GPIO17 is the pin wired to D1 on every bench (docs/hardware-validation.md).
    _run(monkeypatch, FakeClock(stop_after=2))
    assert fake_gpio["init"] == [17]


def test_sigterm_releases_the_gpio(monkeypatch, fake_gpio):
    # Regression: monitor.py stops this process with Process.terminate(), which
    # runs no atexit hook. Without a handled SIGTERM the pin was never released.
    _run(monkeypatch, FakeClock(stop_after=1))
    assert fake_gpio["closed"] == [fake_gpio["tx"]]


def test_an_interrupt_releases_the_gpio(monkeypatch, fake_gpio):
    # Ctrl-C on monitor.py reaches this process too, as a KeyboardInterrupt:
    # the pin is released as on SIGTERM.
    class InterruptedClock(FakeClock):
        def sleep(self, seconds):
            raise KeyboardInterrupt

    monkeypatch.setattr(unix_time_module, "time", InterruptedClock())
    with pytest.raises(KeyboardInterrupt):
        unix_time()
    assert fake_gpio["closed"] == [fake_gpio["tx"]]
    assert fake_gpio["sent"] == []


def test_no_frame_is_sent_before_the_first_whole_second(monkeypatch, fake_gpio):
    # Stopping during the very first sleep must leave the line untouched.
    _run(monkeypatch, FakeClock(stop_after=1))
    assert fake_gpio["sent"] == []


def test_the_loop_realigns_on_each_second(monkeypatch, fake_gpio):
    clock = FakeClock(start=1_700_000_000.25, stop_after=3)
    _run(monkeypatch, clock)
    # 0.75 s to reach the first whole second, then a full second: the schedule is
    # recomputed from the clock every pass rather than drifting by a fixed step.
    assert clock.sleeps[0] == pytest.approx(0.75)
    assert clock.sleeps[1] == pytest.approx(1.0)


def test_a_stalled_log_write_does_not_delay_the_frames(monkeypatch, fake_gpio, caplog):
    # Regression (ADR 0013 A21): the verbose log line was written between the
    # clock read and the frame, and a write blocked on the host's disk delayed
    # the frame past the next PPS edge. Here the log write blocks until the
    # second frame is out: the frames must not wait for it.
    caplog.set_level(logging.INFO)
    second_frame_sent = threading.Event()
    record_send = unix_time_module.rs232_send

    def send(frame, dev, baud_rate):
        record_send(frame, dev, baud_rate)
        if len(fake_gpio["sent"]) == 2:
            second_frame_sent.set()

    monkeypatch.setattr(unix_time_module, "rs232_send", send)

    class StalledWrite(logging.Handler):
        released_by_the_frame = None

        def emit(self, record):
            if self.released_by_the_frame is None and "UNIX time (OUT)" in record.getMessage():
                self.released_by_the_frame = second_frame_sent.wait(timeout=5)

    stalled = StalledWrite()
    root = logging.getLogger()
    root.addHandler(stalled)
    try:
        _run(monkeypatch, FakeClock(stop_after=3))
    finally:
        root.removeHandler(stalled)

    assert _sent_frames(fake_gpio) == [_frame(1_700_000_001), _frame(1_700_000_002)]
    assert stalled.released_by_the_frame is True


@pytest.mark.parametrize("late, next_sleep, shown", [(0.51, 0.49, "0.510"), (0.6, 0.4, "0.600")])
def test_a_late_wake_up_sends_no_frame_for_its_second(monkeypatch, fake_gpio, caplog,
                                                      late, next_sleep, shown):
    # A frame starting more than 0.5 s after its second (ADR 0013 A21) would
    # end after the next PPS edge: that second gets no frame, and the next one
    # is sent on time.
    clock = FakeClock(start=1_700_000_000.4, stop_after=3, wake_offsets={0: late})
    _run(monkeypatch, clock)

    assert _sent_frames(fake_gpio) == [_frame(1_700_000_002)]
    assert clock.sleeps[1] == pytest.approx(next_sleep)
    assert f"UNIX time (OUT): 1700000001 not sent, {shown} s late" in caplog.text


def test_a_wake_up_within_the_limit_still_sends_its_second(monkeypatch, fake_gpio, caplog):
    # Just under the 0.5 s limit: a lower one would drop seconds that can
    # still end before the next edge.
    _run(monkeypatch, FakeClock(start=1_700_000_000.4, stop_after=2, wake_offsets={0: 0.49}))

    assert _sent_frames(fake_gpio) == [_frame(1_700_000_001)]
    assert "not sent" not in caplog.text


def test_the_frame_carries_the_second_slept_to(monkeypatch, fake_gpio):
    # A wake-up a hair before the whole second (the sleep runs on the monotonic
    # clock) still sends the second it slept to, not the one before.
    _run(monkeypatch, FakeClock(start=1_700_000_000.4, stop_after=2, wake_offsets={0: -1e-6}))

    assert _sent_frames(fake_gpio) == [_frame(1_700_000_001)]


def test_the_frame_is_sent_without_a_self_signal(monkeypatch, fake_gpio):
    # Regression (ADR 0013 A21): the loop signalled its own process with
    # SIGUSR1, which can reach another of its threads (lgpio's), and the frame
    # then waited for the next second. The loop now sends the frame itself.
    default = signal.getsignal(signal.SIGUSR1)
    seen = []
    monkeypatch.setattr(unix_time_module, "rs232_send",
                        lambda frame, dev, baud_rate: seen.append(
                            (signal.getsignal(signal.SIGUSR1), threading.current_thread())))
    _run(monkeypatch, FakeClock(stop_after=2))

    assert seen == [(default, threading.main_thread())]


def test_the_log_records_are_written_out_and_the_logger_restored(monkeypatch, fake_gpio, caplog):
    caplog.set_level(logging.INFO)
    _run(monkeypatch, FakeClock(stop_after=2))

    messages = [r.getMessage() for r in caplog.records if r.name == "Unix_time"]
    assert messages == [
        "Waiting for whole seconds...",
        "UNIX time (OUT): 1700000001",
        "UNIX time process stopped; TX pin released.",
    ]
    assert unix_time_module.logger.handlers == []
    assert unix_time_module.logger.propagate is True

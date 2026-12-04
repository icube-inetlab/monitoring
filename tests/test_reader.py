"""Unit tests for the acquisition reader (reader/reader.py).

The reader is the producer side of the acquisition: it does nothing but pull raw
reads off the device, inside the device's reader session, and push them onto the
collector's queue, and it must stop the moment SIGALRM arrives -- from its own
``-t/--time`` alarm or from ``--stop``. Both are exercised here with a fake
``Device`` and a fake queue; the stop is the real signal path, not a flag. The
PPK2's own session (the stale-input flush) is tested in test_ppk2_adapter.py.
"""

import importlib
import os
import signal
from contextlib import contextmanager

import pytest

from reader import reader


@pytest.fixture(autouse=True)
def restore_sigalrm():
    """The reader installs its own SIGALRM handler; put the old one back."""
    saved = signal.getsignal(signal.SIGALRM)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, saved)


class FakeDevice:
    """The reader's side of a ``Device``: answers `reads` reads, then signals the reader to stop.

    The stop goes through SIGALRM on purpose: that is how both the ``--time``
    alarm and ``--stop`` reach this process, and a flag would not prove the
    handler is wired up. ``events`` records the session's entry and exit around
    the reads; read number ``fail_on`` raises instead.
    """

    def __init__(self, reads=3, fail_on=None):
        self.reads = reads
        self.fail_on = fail_on
        self.calls = 0
        self.events = []

    @contextmanager
    def reader_session(self):
        self.events.append("enter")
        try:
            yield
        finally:
            self.events.append("exit")

    def read(self):
        self.calls += 1
        self.events.append("read")
        if self.calls == self.fail_on:
            raise OSError("device gone")
        if self.calls >= self.reads:
            os.kill(os.getpid(), signal.SIGALRM)
        return b"chunk-%d" % self.calls


class FakeQueue:
    def __init__(self):
        self.items = []

    def put(self, item):
        self.items.append(item)


@pytest.mark.parametrize("ppsptp", [True, False])
def test_each_read_is_paired_with_a_system_timestamp(ppsptp):
    device = FakeDevice(reads=3)
    q = FakeQueue()

    reader(None, device, q, ppsptp=ppsptp)

    assert len(q.items) == 3
    payloads = [item[0] for item in q.items]
    stamps = [item[1] for item in q.items]
    assert payloads == [b"chunk-1", b"chunk-2", b"chunk-3"]
    # The timestamp anchors the non-PTP timeline, and in PPS/PTP mode it judges
    # whether a frame was read on time (ADR 0015), so it must be taken per read
    # and never go backwards.
    assert all(isinstance(t, float) for t in stamps)
    assert stamps == sorted(stamps)


def test_the_time_is_taken_before_the_read(monkeypatch):
    # A frame is on time when the chunk that completes it was read during its
    # second: each read's own time must precede it, as the collector assumes.
    events = []
    device = FakeDevice(reads=3)
    real_read = device.read
    times = iter([1.0, 2.0, 3.0])

    def read():
        events.append("read")
        return real_read()

    def clock():
        events.append("time")
        return next(times)

    monkeypatch.setattr(device, "read", read)
    # The package re-exports the function under the module's name: patch the module.
    monkeypatch.setattr(importlib.import_module("reader.reader"), "time", clock)
    q = FakeQueue()
    reader(None, device, q, ppsptp=True)
    assert events == ["time", "read"] * 3
    assert q.items == [(b"chunk-1", 1.0), (b"chunk-2", 2.0), (b"chunk-3", 3.0)]


def test_stops_on_sigalrm_without_reading_further():
    # The read that fires the alarm is still queued (it happened); the loop must
    # not start another one.
    device = FakeDevice(reads=2)
    q = FakeQueue()

    reader(None, device, q, ppsptp=True)

    assert device.calls == 2
    assert len(q.items) == 2


@pytest.mark.parametrize("ppsptp", [True, False])
def test_every_read_happens_inside_the_reader_session(ppsptp):
    # The session prepares the device before the first read and releases it
    # after the last; a device that opens its unit there (ADR 0013) depends on it.
    device = FakeDevice(reads=3)
    reader(None, device, FakeQueue(), ppsptp=ppsptp)
    assert device.events == ["enter", "read", "read", "read", "exit"]


def test_a_failed_read_still_leaves_the_session():
    # A read error ends the reader, but the device is still torn down first.
    device = FakeDevice(reads=5, fail_on=2)
    q = FakeQueue()
    with pytest.raises(OSError, match="device gone"):
        reader(None, device, q, ppsptp=True)
    assert device.events == ["enter", "read", "read", "exit"]
    assert [item[0] for item in q.items] == [b"chunk-1"]


def test_time_value_arms_an_alarm(monkeypatch):
    armed = []
    monkeypatch.setattr(signal, "alarm", lambda seconds: armed.append(seconds))
    reader(30, FakeDevice(reads=1), FakeQueue(), ppsptp=True)
    assert armed == [30]


def test_no_time_value_leaves_the_alarm_unarmed(monkeypatch):
    armed = []
    monkeypatch.setattr(signal, "alarm", lambda seconds: armed.append(seconds))
    reader(None, FakeDevice(reads=1), FakeQueue(), ppsptp=True)
    # An indefinite run is ended by --stop, which sends SIGALRM from outside.
    assert armed == []

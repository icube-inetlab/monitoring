"""The collector of a records driver (data_collector/records.py, ADR 0021, 4).

A records driver timestamps and formats its own lines; this collector only
moves them out: ``device.lines(chunk)`` for every queued ``(chunk, read_time)``
until the None sentinel, then ``device.final_lines()``, then it closes its
output. The lines come without terminator: the sink adds it, plain ("\\n" in
every sink) when the device's ``plain_lines`` is true, the legacy terminators
otherwise. It has no sample-rate check, and an output that cannot open ends it
with status 1, never 2 (the samples collector's "no PPS edge", ADR 0017).

Hardware-free: a fake device and a list-backed queue, in this process, except
where the exit status or the output of a forked collector is the point
(bounded joins and reads).
"""

import inspect
import logging
import multiprocessing
import socket
import threading
import time

import pytest

from data_collector.data_collector import NO_PPS_EXIT_CODE, data_collector_noptp
from data_collector.records import data_collector_records
from data_collector.sinks import FileSink, TcpTextSink

FINAL = ['{"kind": "summary", "end_reason": "signal"}', "final two"]


def legacy(chunk):
    """The lines of a chunk: one ``"<t> ; <mA>"`` line per chunk."""
    return [f"{chunk}.000000 ; {chunk}.5"]


class RecordDevice:
    """The collector's side of a records device; records its calls in ``calls``.

    ``lines_of`` maps a chunk to its lines; ``fail`` makes lines() raise it for
    that chunk (``fail_at``), or final_lines() raise it when ``fail_at`` is "final".
    """

    def __init__(self, plain_lines=False, lines_of=legacy, final=FINAL, fail=None, fail_at=None,
                 calls=None):
        self.plain_lines = plain_lines
        self.lines_of = lines_of
        self.final = final
        self.fail = fail
        self.fail_at = fail_at
        self.calls = [] if calls is None else calls

    def lines(self, chunk):
        self.calls.append(("lines", chunk))
        if self.fail is not None and chunk == self.fail_at:
            raise self.fail
        return list(self.lines_of(chunk))

    def final_lines(self):
        self.calls.append("final_lines")
        if self.fail is not None and self.fail_at == "final":
            raise self.fail
        return list(self.final)


class Queue:
    """The reader's queue: what get() returns, in order; counts the gets.

    A get() on an empty queue fails the test: the real one would block forever.
    ``on_get(n)`` runs at the n-th get, before it returns.
    """

    def __init__(self, items, on_get=None):
        self.items = list(items)
        self.gets = 0
        self.on_get = on_get

    def get(self):
        assert self.items, "get() on an empty queue: the collector would wait forever"
        self.gets += 1
        if self.on_get is not None:
            self.on_get(self.gets)
        return self.items.pop(0)


def queued(*chunks):
    """The queue items of ``chunks``, each with a read time, then the sentinel."""
    return [(chunk, 1_718_450_000.0 + index) for index, chunk in enumerate(chunks)] + [None]


def text(lines, terminator):
    return "".join(f"{line}{terminator}" for line in lines)


def _closed_port():
    """A local TCP port nothing listens on: a connection to it is refused."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Peer:
    """A TCP peer that reads everything until the sender closes."""

    def __init__(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.address = self.server.getsockname()
        self.received = []
        self.thread = threading.Thread(target=self._serve)
        self.thread.start()

    def _serve(self):
        conn, _ = self.server.accept()
        with conn:
            while chunk := conn.recv(65536):
                self.received.append(chunk)

    def text(self):
        self.thread.join(timeout=5)
        self.server.close()
        assert not self.thread.is_alive(), "the collector never closed its connection"
        return b"".join(self.received).decode()


EOF_WAIT_S = 10.0


def _read_to_its_end(server):
    """Accept the collector's connection on ``server`` and read it until it ends.

    Bounded, and thread-free: fails if the connection is still open EOF_WAIT_S
    after the accept, so a connection left open never hangs the test.
    """
    server.settimeout(EOF_WAIT_S)
    conn, _ = server.accept()
    received = []
    deadline = time.monotonic() + EOF_WAIT_S
    with conn:
        while True:
            conn.settimeout(max(deadline - time.monotonic(), 0.001))
            try:
                data = conn.recv(65536)
            except TimeoutError:
                pytest.fail(f"the connection was still open {EOF_WAIT_S} s on, "
                            f"having sent {b''.join(received).decode()!r}")
            if not data:
                return b"".join(received).decode()
            received.append(data)


class TestOutput:
    """Every chunk's lines in queue order, then the final lines, with the sink's terminator."""

    @pytest.mark.parametrize(("plain", "terminator"), [(False, " \n"), (True, "\n")],
                             ids=["legacy", "plain"])
    def test_a_file(self, tmp_path, plain, terminator):
        path = tmp_path / "out.txt"
        device = RecordDevice(plain_lines=plain)
        data_collector_records(str(path), None, device, Queue(queued(1, 2, 3)))
        # Bytes: read_text() would turn a "\r\n" into "\n".
        assert path.read_bytes().decode() == text([*legacy(1), *legacy(2), *legacy(3), *FINAL],
                                                  terminator)

    @pytest.mark.parametrize(("plain", "terminator"), [(False, "\r\n"), (True, "\n")],
                             ids=["legacy", "plain"])
    def test_stdout(self, capsys, plain, terminator):
        data_collector_records(None, None, RecordDevice(plain_lines=plain), Queue(queued(1, 2)))
        assert capsys.readouterr().out == text([*legacy(1), *legacy(2), *FINAL], terminator)

    @pytest.mark.parametrize("plain", [False, True], ids=["legacy", "plain"])
    def test_a_tcp_peer(self, plain):
        peer = Peer()
        data_collector_records(None, None, RecordDevice(plain_lines=plain), Queue(queued(1, 2)),
                               peer.address)
        assert peer.text() == text([*legacy(1), *legacy(2), *FINAL], "\n")

    def test_the_tcp_address_wins_over_a_file(self, tmp_path):
        peer = Peer()
        path = tmp_path / "out.txt"
        data_collector_records(str(path), None, RecordDevice(), Queue(queued(1)), peer.address)
        assert peer.text() == text([*legacy(1), *FINAL], "\n")
        assert not path.exists()

    def test_several_lines_per_chunk_and_none_for_some(self, tmp_path):
        # A chunk may complete several lines, or none (a half-cycle still held
        # back): an empty result writes nothing.
        path = tmp_path / "out.txt"
        produced = {1: ["a", "b"], 2: [], 3: ["c"], 4: [], 5: ["d", "e", "f"]}
        device = RecordDevice(plain_lines=True, lines_of=produced.__getitem__)
        data_collector_records(str(path), None, device, Queue(queued(1, 2, 3, 4, 5)))
        assert path.read_text() == text(["a", "b", "c", "d", "e", "f", *FINAL], "\n")

    def test_each_chunks_lines_are_out_before_the_next_item_is_taken(self, capsys):
        # The pipeline writes the lines as they come (ADR 0021, 1): a live
        # consumer has a chunk's lines before the next chunk is read, not at
        # the end of the run. What is printed by each get, then by the end:
        printed = []
        produced = {1: ["a", "b"], 2: [], 3: ["c"]}
        q = Queue(queued(1, 2, 3), on_get=lambda n: printed.append(capsys.readouterr().out))
        data_collector_records(None, None, RecordDevice(plain_lines=True, lines_of=produced.__getitem__), q)
        printed.append(capsys.readouterr().out)
        assert printed == ["", "a\nb\n", "", "c\n", text(FINAL, "\n")]

    def test_lines_take_the_chunk_alone(self, tmp_path):
        # The read time stays the pipeline's: the device's lines() gets the
        # chunk exactly as the reader queued it.
        chunks = [object(), object()]
        seen = []

        def lines_of(chunk):
            seen.append(chunk)
            return []

        data_collector_records(str(tmp_path / "out.txt"), None, RecordDevice(lines_of=lines_of),
                               Queue(queued(*chunks)))
        assert len(seen) == 2
        assert all(got is chunk for got, chunk in zip(seen, chunks))

    @pytest.mark.parametrize("samples_per_sec", [None, 1, 100, 100_000])
    def test_samples_per_sec_changes_nothing(self, tmp_path, samples_per_sec):
        # The device applies its own rows per second, set when it was opened.
        path = tmp_path / "out.txt"
        data_collector_records(str(path), samples_per_sec, RecordDevice(), Queue(queued(1, 2)))
        assert path.read_text() == text([*legacy(1), *legacy(2), *FINAL], " \n")


class TestFinalLines:
    def test_written_last_once_after_the_sentinel(self, tmp_path):
        path = tmp_path / "out.txt"
        device = RecordDevice()
        data_collector_records(str(path), None, device, Queue(queued(1, 2, 3)))
        assert device.calls == [("lines", 1), ("lines", 2), ("lines", 3), "final_lines"]
        assert path.read_text().splitlines()[-2:] == [f"{line} " for line in FINAL]

    def test_written_even_when_no_chunk_came(self, tmp_path):
        path = tmp_path / "out.txt"
        device = RecordDevice(plain_lines=True)
        data_collector_records(str(path), None, device, Queue([None]))
        assert device.calls == ["final_lines"]
        assert path.read_text() == text(FINAL, "\n")

    def test_none_writes_nothing_more(self, tmp_path):
        path = tmp_path / "out.txt"
        device = RecordDevice(final=[])
        data_collector_records(str(path), None, device, Queue(queued(1)))
        assert device.calls == [("lines", 1), "final_lines"]
        assert path.read_text() == text(legacy(1), " \n")

    @pytest.mark.parametrize("sink", [FileSink, TcpTextSink])
    def test_the_output_closes_after_the_final_lines(self, tmp_path, monkeypatch, sink):
        events = []
        close = sink.close
        monkeypatch.setattr(sink, "close", lambda self: (events.append("close"), close(self))[1])
        peer = Peer() if sink is TcpTextSink else None
        device = RecordDevice(calls=events)
        data_collector_records(str(tmp_path / "out.txt"), None, device, Queue(queued(1)),
                               None if peer is None else peer.address)
        assert events == [("lines", 1), "final_lines", "close"]
        if peer is not None:
            assert peer.text() == text([*legacy(1), *FINAL], "\n")


class TestQueue:
    def test_items_after_the_sentinel_are_never_consumed(self, tmp_path):
        later = [(9, 1_718_450_009.0), None]
        q = Queue([*queued(1), *later])
        device = RecordDevice()
        data_collector_records(str(tmp_path / "out.txt"), None, device, q)
        assert q.gets == 2
        assert q.items == later
        assert device.calls == [("lines", 1), "final_lines"]


class TestNoRateCheck:
    """A records device may declare any rate, or none (ADR 0021, 2)."""

    @pytest.mark.parametrize("rate", [None, 100, 50_000, 100_000], ids=lambda rate: f"rate-{rate}")
    def test_any_declared_rate_is_accepted(self, tmp_path, rate):
        device = RecordDevice()
        if rate is not None:
            device.sample_rate_hz = rate
        path = tmp_path / "out.txt"
        data_collector_records(str(path), None, device, Queue(queued(1)))
        assert path.read_text() == text([*legacy(1), *FINAL], " \n")

    def test_the_samples_collector_refuses_such_a_device(self, tmp_path):
        # The control: the same declared rate ends a samples collector.
        device = RecordDevice()
        device.sample_rate_hz = 100
        with pytest.raises(SystemExit) as exc:
            data_collector_noptp(str(tmp_path / "out.txt"), 100_000, device, Queue(queued(1)))
        assert exc.value.code == 1


class TestOutputThatCannotOpen:
    """Exit status 1 before the queue is touched; never 2, which means no PPS edge (ADR 0017)."""

    @pytest.mark.parametrize("output", ["file", "socket"])
    def test_exits_with_status_1(self, tmp_path, monkeypatch, output):
        # process.pid is monitor.py's: the run that wrote it removes it.
        monkeypatch.chdir(tmp_path)
        (tmp_path / "process.pid").write_text("4242\nacquisition\n")
        file_value = str(tmp_path / "missing" / "out.txt") if output == "file" else None
        output_addr = ("127.0.0.1", _closed_port()) if output == "socket" else None
        q = Queue(queued(1, 2))
        device = RecordDevice()
        with pytest.raises(SystemExit) as exc:
            data_collector_records(file_value, None, device, q, output_addr)
        assert exc.value.code == 1
        assert exc.value.code != NO_PPS_EXIT_CODE
        assert q.gets == 0
        assert device.calls == []
        assert (tmp_path / "process.pid").read_text() == "4242\nacquisition\n"


class TestDeviceFailure:
    @pytest.mark.parametrize("fail_at", [2, "final"], ids=["lines", "final_lines"])
    def test_the_devices_error_propagates(self, tmp_path, fail_at):
        error = ValueError("a frame the device cannot format")
        device = RecordDevice(fail=error, fail_at=fail_at)
        with pytest.raises(ValueError) as caught:
            data_collector_records(str(tmp_path / "out.txt"), None, device, Queue(queued(1, 2, 3)))
        assert caught.value is error

    def test_a_lines_error_stops_the_consumption(self, tmp_path):
        q = Queue(queued(1, 2, 3))
        device = RecordDevice(fail=ValueError("bad"), fail_at=2)
        with pytest.raises(ValueError):
            data_collector_records(str(tmp_path / "out.txt"), None, device, q)
        assert device.calls == [("lines", 1), ("lines", 2)]
        assert q.gets == 2

    @pytest.mark.parametrize("output", ["file", "tcp"])
    @pytest.mark.parametrize(("fail_at", "calls", "written"), [
        (2, [("lines", 1), ("lines", 2)], legacy(1)),
        ("final", [("lines", 1), ("lines", 2), ("lines", 3), "final_lines"],
         [*legacy(1), *legacy(2), *legacy(3)]),
    ], ids=["lines", "final_lines"])
    def test_the_output_is_closed_before_the_error_propagates(self, tmp_path, monkeypatch, output,
                                                               fail_at, calls, written):
        # The device's error costs none of the lines already written:
        # the collector closes its output once, right after the failing call,
        # and the error still propagates. The device keeps its error, so the
        # error's traceback (the collector's frame, and its output) outlives
        # the call: only the collector's own close can have ended the output.
        events = []
        sink = FileSink if output == "file" else TcpTextSink
        close = sink.close
        monkeypatch.setattr(sink, "close", lambda self: (events.append("close"), close(self))[1])
        error = ValueError("a frame the device cannot format")
        device = RecordDevice(fail=error, fail_at=fail_at, calls=events)
        path = tmp_path / "out.txt"
        with socket.create_server(("127.0.0.1", 0)) as server:
            with pytest.raises(ValueError) as caught:
                data_collector_records(str(path) if output == "file" else None, None, device,
                                       Queue(queued(1, 2, 3)),
                                       server.getsockname() if output == "tcp" else None)
            assert caught.value is error
            assert events == [*calls, "close"]
            if output == "file":
                assert path.read_text() == text(written, " \n")
            else:
                assert _read_to_its_end(server) == text(written, "\n")

    @pytest.mark.parametrize(("where", "calls", "written"), [
        ("lines", [("lines", 1), ("lines", 2)], legacy(1)),
        ("final_lines", [("lines", 1), ("lines", 2), ("lines", 3), "final_lines"],
         [*legacy(1), *legacy(2), *legacy(3)]),
        ("get", [("lines", 1), ("lines", 2)], [*legacy(1), *legacy(2)]),
    ], ids=["lines", "final_lines", "get"])
    def test_an_interrupt_closes_the_output_too(self, tmp_path, monkeypatch, where, calls,
                                                 written):
        # Ctrl-C reaches every process of a run started from a terminal, the
        # collector's included: its KeyboardInterrupt, which is no Exception,
        # lands in the device's code or in the wait for the next chunk. The
        # output is closed once, as on any error, and the interrupt goes on.
        events = []
        close = FileSink.close
        monkeypatch.setattr(FileSink, "close", lambda self: (events.append("close"), close(self))[1])
        interrupt = KeyboardInterrupt()
        fail_at = {"lines": 2, "final_lines": "final"}.get(where)
        device = RecordDevice(fail=None if fail_at is None else interrupt, fail_at=fail_at,
                              calls=events)

        def on_get(n):
            if where == "get" and n == 3:
                raise interrupt

        path = tmp_path / "out.txt"
        with pytest.raises(KeyboardInterrupt) as caught:
            data_collector_records(str(path), None, device, Queue(queued(1, 2, 3), on_get=on_get))
        assert caught.value is interrupt
        assert events == [*calls, "close"]
        assert path.read_text() == text(written, " \n")


class TestPeerGone:
    def test_the_collector_consumes_to_the_sentinel_and_returns(self, caplog):
        # The peer closes after the second chunk, with data unread: the sink
        # drops the lines from then on, and the run goes on to its end.
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        accepted = []

        def on_get(n):
            if n == 1:
                accepted.append(server.accept()[0])
            if n == 3:
                accepted[0].close()
                server.close()

        chunks = list(range(1, 41))
        q = Queue(queued(*chunks), on_get=on_get)
        # Small lines while nobody reads them, so they can never fill the
        # buffers and block the send before the peer closes; large ones after,
        # so the failure surfaces within the run.
        device = RecordDevice(lines_of=lambda chunk: [f"small {chunk}"] if chunk < 3 else ["x" * 65536])
        with caplog.at_level(logging.ERROR, logger="Data collector"):
            data_collector_records(None, None, device, q, server.getsockname())
        # The failure was reached, or this proves nothing.
        assert any("dropping" in record.message for record in caplog.records)
        assert q.items == []
        assert device.calls == [*(("lines", chunk) for chunk in chunks), "final_lines"]


def _fork_collector(file_value, device, items, output_addr=None):
    """Run the collector in a forked process, as monitor.py does; return its exit code."""
    context = multiprocessing.get_context("fork")
    q = context.SimpleQueue()
    for item in items:
        q.put(item)
    process = context.Process(target=data_collector_records,
                              args=(file_value, None, device, q, output_addr))
    process.start()
    process.join(10)
    if process.exitcode is None:
        process.kill()
        process.join()
        pytest.fail("the collector did not end")
    q.close()
    return process.exitcode


class TestForkedExitStatus:
    """What the parent sees (ADR 0021, 4): an exception in the device's code is status 1."""

    def test_a_normal_end_is_status_0(self, tmp_path):
        path = tmp_path / "out.txt"
        assert _fork_collector(str(path), RecordDevice(plain_lines=True), queued(1, 2)) == 0
        assert path.read_text() == text([*legacy(1), *legacy(2), *FINAL], "\n")

    @pytest.mark.parametrize("fail_at", [2, "final"], ids=["lines", "final_lines"])
    def test_a_device_error_is_status_1(self, tmp_path, fail_at):
        device = RecordDevice(fail=RuntimeError("device bug"), fail_at=fail_at)
        assert _fork_collector(str(tmp_path / "out.txt"), device, queued(1, 2, 3)) == 1

    def test_an_output_that_cannot_open_is_status_1(self, tmp_path):
        assert _fork_collector(str(tmp_path / "missing" / "out.txt"), RecordDevice(),
                               queued(1)) == 1


FORK = multiprocessing.get_context("fork")  # monitor.py's MP_CONTEXT
HELD_S = 30.0


class HeldOpenDevice(RecordDevice):
    """A records device whose last call leaves a thread in the collector's process.

    A forked child joins its threads (``threading._shutdown``) before
    ``os._exit`` ends it and the kernel closes what it still held open, so the
    child outlives its collector until ``released`` is set (HELD_S at most): a
    window in which only the collector's own close can have ended its
    connection. The last call is the failing one, or final_lines() in a run
    without failure.
    """

    def __init__(self, released, **kwargs):
        super().__init__(**kwargs)
        self.released = released

    def _hold(self):
        threading.Thread(target=self.released.wait, args=(HELD_S,), daemon=False).start()

    def lines(self, chunk):
        if self.fail is not None and chunk == self.fail_at:
            self._hold()
        return super().lines(chunk)

    def final_lines(self):
        self._hold()
        return super().final_lines()


def _fork_to_a_peer(device, items):
    """Run the collector forked, as monitor.py does, streaming to a local peer.

    Reads the connection to its end (bounded), then releases the device's
    hold and joins the collector (bounded). Returns whether the collector's
    process still ran when its connection ended, its exit code, and what the
    peer received.
    """
    q = FORK.SimpleQueue()
    for item in items:
        q.put(item)
    with socket.create_server(("127.0.0.1", 0)) as server:
        process = FORK.Process(target=data_collector_records,
                               args=(None, None, device, q, server.getsockname()))
        process.start()
        try:
            received = _read_to_its_end(server)
            running = process.exitcode is None
        finally:
            device.released.set()
            process.join(10)
            ended = process.exitcode is not None
            if not ended:
                process.kill()
                process.join()
    q.close()
    if not ended:
        pytest.fail("the collector did not end")
    return running, process.exitcode, received


def _lines_of(chunks):
    return [line for chunk in chunks for line in legacy(chunk)]


class TestForkedDeviceErrorKeepsTheOutput:
    """What a forked collector (monitor.py's) leaves when the device's code raises.

    The child ends through ``os._exit``, which flushes no file: lines still in
    the file's buffer are lost unless the collector closed its output. The
    output here is a few dozen bytes, well under that buffer. The fake device
    keeps its error, so neither the error nor its traceback (the collector's
    frame, and its output) is freed before the child's end; the common
    ``error = X(...); raise error`` makes the same reference cycle, which the
    GC does not collect before ``os._exit``. Every line returned before the
    error is out, with the sink's terminator, and nothing after it; the exit
    status stays 1 (ADR 0021, 4).
    """

    @pytest.mark.parametrize(("plain", "terminator"), [(False, " \n"), (True, "\n")],
                             ids=["legacy", "plain"])
    @pytest.mark.parametrize(("fail_at", "written"), [(3, [1, 2]), ("final", [1, 2, 3, 4])],
                             ids=["lines", "final_lines"])
    def test_a_file_holds_every_line_before_the_error(self, tmp_path, plain, terminator, fail_at,
                                                       written):
        path = tmp_path / "out.txt"
        expected = text(_lines_of(written), terminator)
        # Under any file buffer: only a flush or a close writes it out.
        assert len(expected.encode()) < 1024
        device = RecordDevice(plain_lines=plain, fail=RuntimeError("device bug"), fail_at=fail_at)
        assert _fork_collector(str(path), device, queued(1, 2, 3, 4)) == 1
        assert path.read_text() == expected

    def test_a_file_holds_every_line_before_an_interrupt(self, tmp_path):
        # Ctrl-C in the device's code: a KeyboardInterrupt, which is no
        # Exception, costs no line either.
        path = tmp_path / "out.txt"
        device = RecordDevice(fail=KeyboardInterrupt(), fail_at=3)
        assert _fork_collector(str(path), device, queued(1, 2, 3, 4)) == 1
        assert path.read_text() == text(_lines_of([1, 2]), " \n")

    @pytest.mark.parametrize(("fail_at", "written"), [(3, [1, 2]), ("final", [1, 2, 3, 4])],
                             ids=["lines", "final_lines"])
    def test_a_tcp_peer_gets_every_line_before_the_error_then_the_end(self, fail_at, written):
        device = HeldOpenDevice(FORK.Event(), fail=RuntimeError("device bug"), fail_at=fail_at)
        running, exitcode, received = _fork_to_a_peer(device, queued(1, 2, 3, 4))
        assert received == text(_lines_of(written), "\n")
        assert running, "the connection ended with the collector's process, not by its close"
        assert exitcode == 1

    def test_without_an_error_a_file_holds_every_line_then_the_final_lines(self, tmp_path):
        # The plain file is TestForkedExitStatus's.
        path = tmp_path / "out.txt"
        assert _fork_collector(str(path), RecordDevice(), queued(1, 2, 3, 4)) == 0
        assert path.read_text() == text([*_lines_of([1, 2, 3, 4]), *FINAL], " \n")

    def test_without_an_error_a_tcp_peer_gets_every_line_then_the_final_lines(self):
        running, exitcode, received = _fork_to_a_peer(HeldOpenDevice(FORK.Event()),
                                                      queued(1, 2, 3, 4))
        assert received == text([*_lines_of([1, 2, 3, 4]), *FINAL], "\n")
        assert running, "the connection ended with the collector's process, not by its close"
        assert exitcode == 0


def test_the_records_collector_takes_the_samples_collectors_arguments():
    # monitor.start_workers passes every collector the same tuple.
    noptp = inspect.signature(data_collector_noptp)
    records = inspect.signature(data_collector_records)
    assert list(records.parameters) == list(noptp.parameters)
    assert records.parameters["output_addr"].default is None

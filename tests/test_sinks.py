"""Unit tests for the data-collector output sinks.

The file and stdout sinks must reproduce the historical output byte-for-byte:
- file:   ``"<body> \\n"`` per row (note the space before the newline),
- stdout: ``print(body + "\\r")`` -> ``"<body>\\r\\n"`` per row.
The TCP sink streams the same text, ``\\n``-terminated, without the terminal ``\\r``.
"""

import logging
import socket
import threading

import pytest

from data_collector.sinks import FileSink, StdoutSink, TcpTextSink, make_sink

BODIES = ["1718450000.000010 ; 7.8312", "1718450000.000020 ; 7.8000"]


class TestFileSink:
    def test_byte_identical_file_format(self, tmp_path):
        path = tmp_path / "out.csv"
        sink = FileSink(str(path))
        sink.write_rows(iter(BODIES))
        sink.close()
        # Historical format: each body followed by " \n", whole batch in one write.
        assert path.read_text() == "".join(f"{b} \n" for b in BODIES)

    def test_empty_batch_writes_nothing(self, tmp_path):
        path = tmp_path / "out.csv"
        sink = FileSink(str(path))
        sink.write_rows(iter([]))
        sink.close()
        assert path.read_text() == ""

    def test_successive_batches_append_in_order(self, tmp_path):
        # The collector calls write_rows once per second on the same sink; each
        # batch must extend the file, never rewind or overwrite it.
        path = tmp_path / "out.csv"
        sink = FileSink(str(path))
        sink.write_rows(iter(BODIES))
        sink.write_rows(iter(["1718450001.000010 ; 7.7000"]))
        sink.close()
        assert path.read_text() == (
            "1718450000.000010 ; 7.8312 \n"
            "1718450000.000020 ; 7.8000 \n"
            "1718450001.000010 ; 7.7000 \n"
        )


class TestStdoutSink:
    def test_byte_identical_stdout_format(self, capsys):
        StdoutSink().write_rows(iter(BODIES))
        # print adds "\n"; each line is "<body>\r\n".
        assert capsys.readouterr().out == "".join(f"{b}\r\n" for b in BODIES)


class TestTcpTextSink:
    def test_streams_text_lines(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        host, port = server.getsockname()

        received = []

        def serve():
            conn, _ = server.accept()
            with conn:
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    received.append(chunk)

        t = threading.Thread(target=serve)
        t.start()

        sink = TcpTextSink(host, port)
        sink.write_rows(iter(BODIES))
        sink.close()
        t.join(timeout=5)
        server.close()

        assert b"".join(received).decode() == "".join(f"{b}\n" for b in BODIES)

    def test_send_error_is_swallowed_after_peer_closes(self, caplog):
        # If the consumer/ingest disappears, the sink must not raise (the
        # acquisition keeps running); it drops the data instead.
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        host, port = server.getsockname()

        sink = TcpTextSink(host, port)
        conn, _ = server.accept()
        conn.close()
        server.close()

        # Repeated writes against a closed peer must stay silent (no exception).
        # The first send often still succeeds into the socket buffer, so keep
        # writing until the failure surfaces rather than assuming which one hits.
        with caplog.at_level(logging.ERROR, logger="Data collector"):
            for _ in range(20):
                sink.write_rows(iter(BODIES))
        sink.close()

        # The failure was actually reached -- otherwise the test proves nothing --
        # and it was reported exactly once, however many batches followed: the
        # sink latches instead of logging per second for the rest of the run.
        assert sink._broken is True, "the peer close never produced a send error"
        errors = [r for r in caplog.records if "dropping measurements" in r.message]
        assert len(errors) == 1

    def test_no_further_sends_are_attempted_once_broken(self):
        # Deterministic counterpart to the test above: a socket that always
        # fails. After the first failure the sink must stop touching the socket,
        # not retry (and re-log) on every batch for the rest of the acquisition.
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        sink = TcpTextSink(*server.getsockname())
        conn, _ = server.accept()

        attempts = []

        class FailingSocket:
            def sendall(self, data):
                attempts.append(data)
                raise BrokenPipeError(32, "Broken pipe")

            def close(self):
                pass

        sink._sock = FailingSocket()
        for _ in range(4):
            sink.write_rows(iter(BODIES))
        sink.close()
        conn.close()
        server.close()

        assert len(attempts) == 1
        assert attempts[0] == b"1718450000.000010 ; 7.8312\n1718450000.000020 ; 7.8000\n"

    def test_empty_batch_sends_nothing(self):
        # An empty second must not put a zero-length send on the wire.
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        sink = TcpTextSink(*server.getsockname())
        conn, _ = server.accept()

        attempts = []

        class RecordingSocket:
            def sendall(self, data):
                attempts.append(data)

            def close(self):
                pass

        sink._sock = RecordingSocket()
        sink.write_rows(iter([]))
        sink.close()
        conn.close()
        server.close()

        assert attempts == []


class TestMakeSink:
    def test_file_value_builds_file_sink_at_that_path(self, tmp_path):
        path = tmp_path / "out.csv"
        sink = make_sink(str(path), None)
        assert isinstance(sink, FileSink)
        sink.write_rows(iter(BODIES[:1]))
        sink.close()
        # The requested path is the one written, not merely "a" file sink.
        assert path.read_text() == "1718450000.000010 ; 7.8312 \n"

    def test_no_target_builds_stdout_sink(self):
        assert isinstance(make_sink(None, None), StdoutSink)

    def test_empty_file_value_builds_stdout_sink(self):
        assert isinstance(make_sink("", None), StdoutSink)

    def test_output_addr_builds_tcp_sink(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        host, port = server.getsockname()
        sink = make_sink(None, (host, port))
        assert isinstance(sink, TcpTextSink)
        sink.close()
        server.close()

    def test_output_addr_wins_over_file_value(self, tmp_path):
        # Documented priority. Getting it backwards in service mode would write a
        # CSV inside the container and stream nothing to the connected consumers,
        # which looks exactly like a dead acquisition from the outside.
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        host, port = server.getsockname()
        path = tmp_path / "out.csv"

        sink = make_sink(str(path), (host, port))
        assert isinstance(sink, TcpTextSink)
        sink.close()
        server.close()
        assert not path.exists(), "the file sink must not have been opened as well"


# A records driver's rich lines (ADR 0021, 4): one JSON record per line, which a
# plain sink ends with "\n" alone in every output.
RICH = ['{"t": 1718450000.123456, "kind": "value", "ch": "m1.ch1", "I": 0.5}',
        '{"kind": "summary", "end_reason": "signal"}']


def _tcp_received(plain):
    """What a TCP peer receives from ``make_sink(None, addr, plain)`` given RICH, then closed."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    received = []

    def serve():
        conn, _ = server.accept()
        with conn:
            while chunk := conn.recv(4096):
                received.append(chunk)

    thread = threading.Thread(target=serve)
    thread.start()
    sink = make_sink(None, server.getsockname(), plain=plain)
    assert isinstance(sink, TcpTextSink)
    sink.write_rows(iter(RICH))
    sink.close()
    thread.join(timeout=5)
    server.close()
    assert not thread.is_alive(), "the peer never saw the sink close"
    return b"".join(received).decode()


class TestPlainLines:
    """``plain=True``: "\\n" alone in every sink; ``plain=False`` (the default) the legacy terminators."""

    def test_a_plain_file_sink_ends_each_line_with_a_newline_alone(self, tmp_path):
        path = tmp_path / "out.ndjson"
        sink = FileSink(str(path), plain=True)
        sink.write_rows(iter(RICH))
        sink.write_rows(iter(["{}"]))
        sink.close()
        assert path.read_text() == f"{RICH[0]}\n{RICH[1]}\n{{}}\n"

    def test_the_plain_flag_is_the_file_sinks_second_argument(self, tmp_path):
        path = tmp_path / "out.ndjson"
        sink = FileSink(str(path), True)
        sink.write_rows(iter(RICH))
        sink.close()
        assert path.read_text() == f"{RICH[0]}\n{RICH[1]}\n"

    def test_a_file_sink_not_plain_keeps_the_legacy_terminator(self, tmp_path):
        path = tmp_path / "out.csv"
        sink = FileSink(str(path), plain=False)
        sink.write_rows(iter(BODIES))
        sink.close()
        assert path.read_text() == f"{BODIES[0]} \n{BODIES[1]} \n"

    def test_a_plain_file_sink_writes_nothing_for_an_empty_batch(self, tmp_path):
        path = tmp_path / "out.ndjson"
        sink = FileSink(str(path), plain=True)
        sink.write_rows(iter([]))
        sink.close()
        assert path.read_text() == ""

    def test_a_plain_stdout_sink_prints_each_line_with_a_newline_alone(self, capsys):
        StdoutSink(plain=True).write_rows(iter(RICH))
        assert capsys.readouterr().out == f"{RICH[0]}\n{RICH[1]}\n"

    def test_the_plain_flag_is_the_stdout_sinks_first_argument(self, capsys):
        StdoutSink(True).write_rows(iter(RICH))
        assert capsys.readouterr().out == f"{RICH[0]}\n{RICH[1]}\n"

    def test_a_stdout_sink_not_plain_keeps_the_legacy_terminator(self, capsys):
        StdoutSink(plain=False).write_rows(iter(BODIES))
        assert capsys.readouterr().out == f"{BODIES[0]}\r\n{BODIES[1]}\r\n"

    @pytest.mark.parametrize(("plain", "terminator"), [(True, "\n"), (False, " \n")])
    def test_make_sink_passes_plain_to_the_file_sink(self, tmp_path, plain, terminator):
        path = tmp_path / "out.txt"
        sink = make_sink(str(path), None, plain=plain)
        assert isinstance(sink, FileSink)
        sink.write_rows(iter(RICH))
        sink.close()
        assert path.read_text() == f"{RICH[0]}{terminator}{RICH[1]}{terminator}"

    @pytest.mark.parametrize(("plain", "terminator"), [(True, "\n"), (False, "\r\n")])
    def test_make_sink_passes_plain_to_the_stdout_sink(self, capsys, plain, terminator):
        sink = make_sink(None, None, plain)
        assert isinstance(sink, StdoutSink)
        sink.write_rows(iter(RICH))
        sink.close()
        assert capsys.readouterr().out == f"{RICH[0]}{terminator}{RICH[1]}{terminator}"

    def test_make_sink_is_legacy_by_default(self, tmp_path, capsys):
        path = tmp_path / "out.csv"
        sink = make_sink(str(path), None)
        sink.write_rows(iter(BODIES))
        sink.close()
        make_sink(None, None).write_rows(iter(BODIES))
        assert path.read_text() == f"{BODIES[0]} \n{BODIES[1]} \n"
        assert capsys.readouterr().out == f"{BODIES[0]}\r\n{BODIES[1]}\r\n"

    @pytest.mark.parametrize("plain", [True, False])
    def test_the_tcp_sink_ends_lines_with_a_newline_in_both_modes(self, plain):
        assert _tcp_received(plain) == f"{RICH[0]}\n{RICH[1]}\n"

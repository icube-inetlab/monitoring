"""Unit tests for the data broker (service/broker.py).

Three things are pinned here: the ingest line tracking behind ``status``'s lag
fields, the fan-out's refusal to let one broken consumer take the acquisition
down with it, and the run's row count a consumer reads up to (ADR 0018). A
records driver's rich NDJSON lines go through both (ADR 0021, 6).
"""

import time

import pytest

from service.broker import INGEST_TAIL_MAX_BYTES, DataBroker

# The fragment cap ADR 0021 sets: a rich line stays under 64 KiB.
TAIL_CAP = 65_536


def _t(offset_s: float) -> str:
    """A payload time ``offset_s`` from now, with the 6 decimals the acquisition writes."""
    return f"{time.time() + offset_s:.6f}"


def _legacy(t: str) -> bytes:
    return f"{t} ; 7.8000\n".encode()


def _measurement(t: str) -> bytes:
    """A rich ``measurement`` record, as adecwatts/docs/output-formats.md shows one."""
    return ('{"t":' + t + ',"v":1,"record":"measurement","series":"bench/m1.ch2/current",'
            '"device":"bench","module":1,"kind":"6I","module_sn":"04001121","channel":2,'
            '"name":"monitor B (6I)","phase":1,"quantity":"current","unit":"A",'
            '"value":0.182702,"n":1,"seq":4185,"segment":0,"flags":[]}\n').encode()


def _event(t: str) -> bytes:
    # The detail holds an escaped newline: two bytes, not a line end.
    return ('{"t":' + t + ',"v":1,"record":"event","event":"port_silent","device":"bench",'
            '"segment":1,"detail":"no byte for 0.5 s\\nnext frame starts segment 2"}\n').encode()


def _run(t: str, channels: int = 4) -> bytes:
    """A rich ``run`` record; many channels make it tens of kilobytes long."""
    listed = ",".join(
        '{"channel_id":"m%d.ch%d","module":%d,"channel":%d,"name":"channel %d of module %d",'
        '"phase":%d,"group":"bench","tags":["lab","rack-2"]}'
        % (i // 6 + 1, i % 6 + 1, i // 6 + 1, i % 6 + 1, i % 6 + 1, i // 6 + 1, i % 3 + 1)
        for i in range(channels))
    return ('{"t":' + t + ',"v":1,"record":"run","driver":"adecwatts","driver_version":"0.1.0",'
            '"format":"rich","device":"bench","device_sn":"MV2-0042","mains_hz":50,'
            '"rows_per_s":null,"timestamp":{"method":"envelope","clock":"host","pps_ptp":false},'
            '"channels":[' + listed + ']}\n').encode()


def _summary(t: str) -> bytes:
    return ('{"t":' + t + ',"v":1,"record":"summary","device":"bench","end_reason":"signal",'
            '"frames":{"accepted":412,"missing":0},"rows":1236}\n').encode()


class TestDeliveryLagParsing:
    def test_reads_the_last_complete_line_of_a_chunk(self):
        broker = DataBroker()
        now = int(time.time())
        broker.handle_chunk(
            f"{now - 3}.000000 ; 1.0000\n{now - 2}.000000 ; 2.0000\n".encode()
        )
        assert broker.last_payload_time == pytest.approx(now - 2)

    def test_line_split_across_chunks_is_not_parsed_truncated(self):
        broker = DataBroker()
        now = int(time.time())
        # The second line is cut in the middle of its timestamp. Parsing the
        # fragment on its own would yield a plausible-looking but wrong time.
        broker.handle_chunk(f"{now - 5}.000000 ; 1.0000\n{str(now)[:4]}".encode())
        assert broker.last_payload_time == pytest.approx(now - 5)

        broker.handle_chunk(f"{str(now)[4:]}.000000 ; 2.0000\n".encode())
        assert broker.last_payload_time == pytest.approx(now)

    def test_chunk_without_a_newline_keeps_the_fragment(self):
        broker = DataBroker()
        consumer = _Writer()
        broker.add_consumer(consumer)
        broker.handle_chunk(b"17184")
        assert consumer.written == []  # no line has ended yet
        assert broker.last_payload_time is None
        assert broker._ingest_tail == b"17184"

    def test_fragment_is_bounded(self):
        broker = DataBroker()
        broker.handle_chunk(b"x" * (INGEST_TAIL_MAX_BYTES + 1))
        assert broker._ingest_tail == b""

    @pytest.mark.parametrize("chunk", [
        b"garbage\n",                    # no " ; " separator
        b"not-a-number ; 1.0000\n",      # unparsable timestamp
        b"\n",                           # empty line
    ])
    def test_malformed_lines_are_ignored(self, chunk):
        broker = DataBroker()
        broker.handle_chunk(chunk)
        assert broker.last_payload_time is None

    def test_implausible_timestamps_are_ignored(self):
        broker = DataBroker()
        # Far past (a stale capture replayed) and far future (a mis-parse).
        broker.handle_chunk(b"1718450000.000000 ; 7.8000\n")
        assert broker.last_payload_time is None
        broker.handle_chunk(f"{time.time() + 3600:.6f} ; 7.8000\n".encode())
        assert broker.last_payload_time is None

    def test_reset_forgets_the_previous_session(self):
        broker = DataBroker()
        broker.handle_chunk(f"{time.time():.6f} ; 7.8000\n".encode())
        assert broker.last_payload_at is not None
        broker.reset()
        assert broker.last_payload_time is None
        assert broker.last_payload_at is None
        assert broker._ingest_tail == b""


class _Writer:
    """Minimal StreamWriter stand-in; `fails` makes every write raise."""

    def __init__(self, fails=False):
        self.fails = fails
        self.written = []
        self.closed = False

    def write(self, data):
        if self.fails:
            raise ConnectionResetError("consumer went away")
        self.written.append(data)

    def close(self):
        self.closed = True


class TestFanout:
    def test_every_consumer_receives_the_chunk(self):
        broker = DataBroker()
        a, b = _Writer(), _Writer()
        broker.add_consumer(a)
        broker.add_consumer(b)
        broker.handle_chunk(b"1718450000.000000 ; 7.8000\n")
        assert a.written == b.written == [b"1718450000.000000 ; 7.8000\n"]
        assert broker.consumer_count == 2

    def test_a_broken_consumer_is_dropped_not_propagated(self):
        # The acquisition must survive a consumer dying mid-stream: the whole
        # point of the broker is that the measurement path does not depend on
        # who is listening.
        broker = DataBroker()
        broken, healthy = _Writer(fails=True), _Writer()
        broker.add_consumer(broken)
        broker.add_consumer(healthy)

        broker.handle_chunk(b"1718450000.000000 ; 7.8000\n")

        assert broker.consumer_count == 1
        assert healthy.written == [b"1718450000.000000 ; 7.8000\n"]

    def test_close_consumers_closes_and_forgets_them(self):
        broker = DataBroker()
        writer = _Writer()
        broker.add_consumer(writer)
        broker.close_consumers()
        assert writer.closed
        assert broker.consumer_count == 0


class TestRowCount:
    """The rows a run handed to the consumers: what a consumer reads up to (ADR 0018)."""

    def test_counts_complete_lines_across_chunks(self):
        broker = DataBroker()
        broker.handle_chunk(b"1.0 ; 1.0\n2.0 ; 2.0\n3.0 ; ")
        assert broker.rows == 2
        broker.handle_chunk(b"3.0\n")
        assert broker.rows == 3

    def test_a_line_cut_short_is_not_a_row(self):
        broker = DataBroker()
        broker.handle_chunk(b"1.0 ; 1.0\n2.0 ; 2.")
        assert broker.rows == 1

    def test_a_new_run_counts_from_zero(self):
        broker = DataBroker()
        broker.handle_chunk(b"1.0 ; 1.0\n")
        broker.reset()
        assert broker.rows == 0

    def test_a_new_run_counts_only_its_own_lines(self):
        """The line the first run was cut short in reaches no consumer: it would
        run into the next run's first row on one that stays connected."""
        broker = DataBroker()
        consumer = _Writer()
        broker.add_consumer(consumer)
        broker.handle_chunk(b"1.0 ; 1.0\n2.0 ; 2.0\n3.0 ; 3.")
        assert broker.rows == 2
        assert b"".join(consumer.written) == b"1.0 ; 1.0\n2.0 ; 2.0\n"
        broker.reset()
        consumer.written.clear()
        broker.handle_chunk(b"4.0 ; 4.0\n5.0 ; 5.0\n6.0 ; 6.0\n")
        assert broker.rows == 3
        assert b"".join(consumer.written) == b"4.0 ; 4.0\n5.0 ; 5.0\n6.0 ; 6.0\n"

    def test_an_empty_read_adds_no_row(self):
        broker = DataBroker()
        broker.handle_chunk(b"")
        assert broker.rows == 0

    def test_every_newline_is_a_row_whatever_its_line_holds(self):
        """A row is a complete line, as a consumer counting lines sees it (ADR 0018).

        Blank and unparsable lines too: the count is the stream's newlines, not
        its measurements, or a consumer would read past ``rows`` and wait for
        lines that never come.
        """
        broker = DataBroker()
        broker.handle_chunk(b"\n" b"garbage\n" b"not-a-number ; 1.0000\n" b"\n"
                            b"1718450000.000000 ; 7.8000\n")
        assert broker.rows == 5

    def test_every_split_of_the_stream_counts_each_line_once(self):
        """However the ingest reads cut the stream, a row counts, and reaches the
        consumers, once, when its newline arrives; no part of it does before."""
        stream = b"".join(b"1718450000.%06d ; 7.8000\n" % i for i in range(4))
        line = 27  # bytes per line, its newline included
        assert len(stream) == 4 * line
        for cut in range(len(stream) + 1):
            broker = DataBroker()
            consumer = _Writer()
            broker.add_consumer(consumer)
            broker.handle_chunk(stream[:cut])
            assert broker.rows == cut // line, f"cut at byte {cut}"
            assert b"".join(consumer.written) == stream[:cut // line * line], f"cut at byte {cut}"
            broker.handle_chunk(stream[cut:])
            assert broker.rows == 4, f"cut at byte {cut}"
            assert b"".join(consumer.written) == stream, f"cut at byte {cut}"

    def test_a_stream_read_one_byte_at_a_time_counts_what_the_consumer_received(self):
        lines = [b"1718450000.%06d ; 7.8000\n" % i for i in range(3)]
        stream = b"".join(lines) + b"1718450000.0"
        broker = DataBroker()
        consumer = _Writer()
        broker.add_consumer(consumer)
        for i in range(len(stream)):
            broker.handle_chunk(stream[i:i + 1])
        assert broker.rows == 3
        assert consumer.written == lines  # each whole, and not its unfinished fourth

    def test_a_line_longer_than_the_fragment_cap_counts_once_complete(self):
        # The cap bounds the fragment kept; it must not lose the row.
        broker = DataBroker()
        broker.handle_chunk(b"x" * (INGEST_TAIL_MAX_BYTES + 1))
        assert broker.rows == 0
        broker.handle_chunk(b"x\n")
        assert broker.rows == 1

    @pytest.mark.parametrize("end", ["closed", "abandoned"])
    def test_the_last_line_cut_short_is_not_a_row_when_the_stream_ends(self, end):
        broker = DataBroker()
        ingest = _Writer()
        broker.open_ingest(ingest)
        broker.handle_chunk(b"1.0 ; 1.0\n2.0 ; 2.0\n3.0 ; 3.")
        if end == "closed":
            broker.close_ingest(ingest)
        else:
            broker.abandon_ingest()
        assert broker.ingest_ended.is_set()
        assert broker.rows == 2

    def test_the_count_is_the_runs_whoever_is_connected(self):
        """A consumer that connects mid-run receives fewer lines: the count tells it how many it lacks."""
        broker = DataBroker()
        broker.handle_chunk(b"1.0 ; 1.0\n2.0 ; 2.0\n")
        late = _Writer()
        broker.add_consumer(late)
        broker.handle_chunk(b"3.0 ; 3.0\n")
        assert broker.rows == 3
        assert late.written == [b"3.0 ; 3.0\n"]

    def test_a_dropped_consumer_does_not_change_the_count(self):
        broker = DataBroker()
        broken, healthy = _Writer(fails=True), _Writer()
        broker.add_consumer(broken)
        broker.add_consumer(healthy)
        broker.handle_chunk(b"1.0 ; 1.0\n")
        broker.handle_chunk(b"2.0 ; 2.0\n")
        assert broker.consumer_count == 1
        assert broker.rows == 2
        assert healthy.written == [b"1.0 ; 1.0\n", b"2.0 ; 2.0\n"]


def _after_a_legacy_line(offset_s: float = -30) -> tuple[DataBroker, str, float]:
    """A broker that has recorded one legacy line: its time, and when it was recorded.

    A line that must record nothing then has to leave both as they are, not
    clear them.
    """
    broker = DataBroker()
    earlier = _t(offset_s)
    broker.handle_chunk(_legacy(earlier))
    assert broker.last_payload_time == float(earlier)
    assert broker.last_payload_at is not None
    return broker, earlier, broker.last_payload_at


PRIORS = ["fresh", "after-a-legacy-line"]


def _broker_before(prior: str) -> tuple[DataBroker, float | None, float | None]:
    """A fresh broker, or one that has recorded a legacy line, and the payload
    time and forwarding time a line that records nothing must leave as they are.

    Fresh, both stay None: ``status`` computes the lag from both once the
    forwarding time is set, so setting it alone would break ``status``.
    """
    if prior == "fresh":
        return DataBroker(), None, None
    broker, earlier, recorded_at = _after_a_legacy_line()
    return broker, float(earlier), recorded_at


class TestRichLineParsing:
    """A rich line's time is its leading ``"t"`` (ADR 0021, 6)."""

    def test_a_rich_record_gives_its_t_and_when_it_was_forwarded(self):
        broker = DataBroker()
        t = _t(-2)
        before = time.time()
        broker.handle_chunk(_measurement(t))
        after = time.time()
        assert broker.last_payload_time == float(t)
        assert before <= broker.last_payload_at <= after

    @pytest.mark.parametrize("line", [
        '{"t":<T>,"v":1,"record":"event","event":"port_silent"}',
        '{"t": <T>,"v":1,"record":"event","event":"port_silent"}',
        '{"t": <T>, "v": 1, "record": "event", "event": "port_silent"}',
        '{"t":<T>}',
        '{"t": <T>}',
    ], ids=["comma", "space-comma", "spaced-object", "brace", "space-brace"])
    def test_the_number_after_the_t_key_ended_by_a_comma_or_a_brace(self, line):
        broker, _, _ = _after_a_legacy_line()
        t = _t(-2)
        broker.handle_chunk(line.replace("<T>", t).encode() + b"\n")
        assert broker.last_payload_time == float(t)

    @pytest.mark.parametrize("line", [
        '{"t":"x","v":1}',
        '{"t":}',
        '{"t":,"v":1}',
        '{"t":null,"v":1}',
        '{"t":"<T>","v":1}',     # the number quoted: a string, not a number
        '{"t":<T>x,"v":1}',
        '{"t":<T>',              # no ',' or '}' ends the number
        '{"t": <T>',
        '{"t":',
    ], ids=["string", "empty-brace", "empty-comma", "null", "quoted", "trailing-junk",
            "unended", "space-unended", "prefix-only"])
    @pytest.mark.parametrize("prior", PRIORS)
    def test_a_rich_line_whose_t_does_not_parse_records_nothing(self, line, prior):
        broker, time_before, at_before = _broker_before(prior)
        broker.handle_chunk(line.replace("<T>", _t(-2)).encode() + b"\n")
        assert broker.last_payload_time == time_before
        assert broker.last_payload_at == at_before

    @pytest.mark.parametrize("line", [
        '{"v":1,"t":<T>,"record":"measurement"}',
        '{"record":"run","t":<T>}',
        '{"x":<T>,"v":1}',
        '{"T":<T>}',
    ], ids=["second-key", "last-key", "another-first-key", "capital-t"])
    @pytest.mark.parametrize("prior", PRIORS)
    def test_a_line_whose_first_key_is_not_t_gives_no_time(self, line, prior):
        # Not a rich line, so a legacy one, without the " ; " it would need.
        broker, time_before, at_before = _broker_before(prior)
        broker.handle_chunk(line.replace("<T>", _t(-2)).encode() + b"\n")
        assert broker.last_payload_time == time_before
        assert broker.last_payload_at == at_before

    def test_a_legacy_line_inside_a_rich_string_is_read_through_t(self):
        broker = DataBroker()
        t, quoted = _t(-2), _t(-600)
        line = ('{"t":' + t + ',"v":1,"record":"measurement","series":"bench/m1.ch1/current",'
                '"name":"' + quoted + ' ; 7.8000","value":0.5}\n')
        broker.handle_chunk(line.encode())
        assert broker.last_payload_time == float(t)

    def test_legacy_lines_are_read_as_before(self):
        broker = DataBroker()
        t = _t(-2)
        broker.handle_chunk(_legacy(t))
        assert broker.last_payload_time == float(t)

    # The window is 1 day behind and 60 s ahead of the node clock; the 5 s
    # cases pin both edges, with room for the test's own delay.
    @pytest.mark.parametrize("offset", [-86_400 - 600, -86_400 - 5, -10 * 86_400, 65, 600, 3600],
                             ids=["a-day-and-10-min-behind", "a-day-and-5-s-behind",
                                  "10-days-behind", "65-s-ahead", "10-min-ahead",
                                  "an-hour-ahead"])
    @pytest.mark.parametrize("prior", PRIORS)
    def test_an_implausible_rich_t_records_nothing(self, offset, prior):
        broker, time_before, at_before = _broker_before(prior)
        broker.handle_chunk(_measurement(_t(offset)))
        assert broker.last_payload_time == time_before
        assert broker.last_payload_at == at_before

    @pytest.mark.parametrize("offset", [-86_400 + 600, -86_400 + 5, -3600, 0, 30, 55],
                             ids=["a-day-less-10-min-behind", "a-day-less-5-s-behind",
                                  "an-hour-behind", "now", "30-s-ahead", "55-s-ahead"])
    def test_a_plausible_rich_t_is_recorded(self, offset):
        broker = DataBroker()
        t = _t(offset)
        broker.handle_chunk(_measurement(t))
        assert broker.last_payload_time == float(t)


class TestMixedLines:
    """Only the last complete line of a read is parsed, whichever kind it is."""

    def test_a_rich_line_after_a_legacy_one(self):
        broker = DataBroker()
        first, last = _t(-30), _t(-2)
        broker.handle_chunk(_legacy(first) + _measurement(last))
        assert broker.last_payload_time == float(last)

    def test_a_legacy_line_after_a_rich_one(self):
        broker = DataBroker()
        first, last = _t(-30), _t(-2)
        broker.handle_chunk(_measurement(first) + _legacy(last))
        assert broker.last_payload_time == float(last)

    @pytest.mark.parametrize("cut", ["legacy", "rich"])
    def test_the_fragment_after_the_last_line_waits_for_its_end(self, cut):
        broker = DataBroker()
        first, middle, last = _t(-30), _t(-20), _t(-2)
        tail = _legacy(last) if cut == "legacy" else _measurement(last)
        broker.handle_chunk(_legacy(first) + _measurement(middle) + tail[:12])
        assert broker.last_payload_time == float(middle)
        broker.handle_chunk(tail[12:])
        assert broker.last_payload_time == float(last)

    @pytest.mark.parametrize("last", [
        '{"t":"x","v":1}',
        '{"v":1,"t":<T>}',
        '{"t":<T>',
        "garbage",
    ], ids=["rich-unparsable", "t-not-first", "rich-unended", "garbage"])
    def test_an_unreadable_last_line_records_nothing_from_the_lines_before(self, last):
        broker = DataBroker()
        last_line = last.replace("<T>", _t(-2)).encode() + b"\n"
        broker.handle_chunk(_legacy(_t(-30)) + _measurement(_t(-20)) + last_line)
        assert broker.last_payload_time is None
        assert broker.last_payload_at is None


class TestRichLineAcrossReads:
    """A rich line cut across reads is parsed once whole (ADR 0021, 6)."""

    def test_every_cut_of_a_rich_line_is_joined_before_parsing(self):
        first, second = _t(-30), _t(-2)
        head = _legacy(first)
        stream = head + _event(second)
        for cut in range(len(stream) + 1):
            broker = DataBroker()
            consumer = _Writer()
            broker.add_consumer(consumer)
            broker.handle_chunk(stream[:cut])
            received = b"".join(consumer.written)
            if cut < len(head):
                assert broker.last_payload_time is None, f"cut at byte {cut}"
                assert received == b"", f"cut at byte {cut}"
            elif cut < len(stream):
                assert broker.last_payload_time == float(first), f"cut at byte {cut}"
                assert received == head, f"cut at byte {cut}"
            else:
                assert broker.last_payload_time == float(second), f"cut at byte {cut}"
            broker.handle_chunk(stream[cut:])
            assert b"".join(consumer.written) == stream, f"cut at byte {cut}"
            assert broker.last_payload_time == float(second), f"cut at byte {cut}"
            assert broker.rows == 2, f"cut at byte {cut}"

    def test_a_rich_line_of_tens_of_kilobytes_across_five_reads(self):
        first, second = _t(-30), _t(-2)
        head = _legacy(first)
        record = _run(second, channels=300)
        assert 30_000 < len(record) < TAIL_CAP
        # The first read ends inside the t value; no read in between holds a newline.
        bounds = [0, 9, 10_000, 20_000, 30_000, len(record)]
        reads = [head + record[:9]] + [record[a:b] for a, b in zip(bounds[1:], bounds[2:])]
        broker = DataBroker()
        consumer = _Writer()
        broker.add_consumer(consumer)
        for i, chunk in enumerate(reads[:-1]):
            broker.handle_chunk(chunk)
            assert broker.last_payload_time == float(first), f"read {i}"
            assert broker.rows == 1, f"read {i}"
            assert b"".join(consumer.written) == head, f"read {i}"
        broker.handle_chunk(reads[-1])
        assert broker.last_payload_time == float(second)
        assert broker.rows == 2
        assert b"".join(consumer.written) == head + record

    @pytest.mark.parametrize("cut", [12, 40], ids=["inside-its-t", "after-its-t"])
    def test_a_new_run_drops_the_rich_fragment_the_last_one_ended_on(self, cut):
        # Joined to the new run's first line, a fragment cut after its t would
        # lend that old time to the new run; one cut inside it, no time at all.
        broker = DataBroker()
        stale, first = _t(-30), _t(-2)
        fragment = _measurement(stale)[:cut]
        assert fragment.startswith(b'{"t":') and b"\n" not in fragment
        assert (b"," in fragment) == (cut == 40)  # the t ends only in the longer one
        broker.handle_chunk(fragment)
        broker.reset()
        broker.handle_chunk(_event(first))
        assert broker.last_payload_time == float(first)
        assert broker.rows == 1


def _fragment(t: str, size: int) -> bytes:
    """The start of a rich record, ``size`` bytes long and without its end (``"}\\n``)."""
    start = ('{"t":' + t + ',"v":1,"record":"event","event":"port_silent","detail":"').encode()
    return start + b"x" * (size - len(start))


def _reads(data: bytes, count: int) -> list[bytes]:
    """``data`` cut into ``count`` reads, the last one the shortest."""
    step = len(data) // count + 1
    return [data[i:i + step] for i in range(0, len(data), step)]


class TestIngestTailCap:
    """The incomplete fragment kept across reads: 64 KiB at most (ADR 0021, 6)."""

    def test_the_cap_is_64_kib(self):
        assert INGEST_TAIL_MAX_BYTES == TAIL_CAP

    @pytest.mark.parametrize("count", [1, 3], ids=["one-read", "three-reads"])
    def test_a_fragment_of_65536_bytes_is_kept_and_joined_with_its_end(self, count):
        broker, earlier, _ = _after_a_legacy_line()
        consumer = _Writer()
        broker.add_consumer(consumer)
        t = _t(-2)
        fragment = _fragment(t, TAIL_CAP)
        assert len(fragment) == 65_536
        for chunk in _reads(fragment, count):
            broker.handle_chunk(chunk)
        assert broker.last_payload_time == float(earlier)
        assert consumer.written == []
        broker.handle_chunk(b'"}\n')
        assert broker.last_payload_time == float(t)
        assert broker.rows == 2
        assert b"".join(consumer.written) == fragment + b'"}\n'

    @pytest.mark.parametrize("count", [1, 3], ids=["one-read", "three-reads"])
    def test_a_fragment_of_65537_bytes_is_passed_on_as_it_is(self, count):
        """Not a row of ours: not kept for its end, nor lost."""
        broker, earlier, recorded_at = _after_a_legacy_line()
        consumer = _Writer()
        broker.add_consumer(consumer)
        fragment = _fragment(_t(-2), TAIL_CAP + 1)
        assert len(fragment) == 65_537
        for chunk in _reads(fragment, count):
            broker.handle_chunk(chunk)
        assert b"".join(consumer.written) == fragment
        broker.handle_chunk(b'"}\n')
        assert b"".join(consumer.written) == fragment + b'"}\n'
        # Only the end was left to parse, which carries no time.
        assert broker.last_payload_time == float(earlier)
        assert broker.last_payload_at == recorded_at
        # The cap bounds what is kept only: the line is still a row.
        assert broker.rows == 2


class TestRichRowCount:
    """Every line of a rich run is a row, whatever record it holds (ADR 0021, 6)."""

    def _stream(self) -> bytes:
        return (_run(_t(-9)) + _measurement(_t(-8)) + _measurement(_t(-7))
                + _measurement(_t(-6)) + _event(_t(-5)) + b"\n" + _measurement(_t(-4))
                + _summary(_t(-3)))

    @pytest.mark.parametrize("size", [None, 1, 7, 64], ids=["one-read", "1-byte", "7-bytes",
                                                            "64-bytes"])
    def test_run_measurement_event_summary_and_blank_lines_all_count(self, size):
        stream = self._stream()
        broker = DataBroker()
        consumer = _Writer()
        broker.add_consumer(consumer)
        step = size or len(stream)
        for i in range(0, len(stream), step):
            broker.handle_chunk(stream[i:i + step])
        # 1 run, 4 measurements, 1 event, 1 blank line, 1 summary.
        assert broker.rows == 8
        assert b"".join(consumer.written) == stream

    def test_a_line_without_a_usable_time_still_counts(self):
        broker = DataBroker()
        broker.handle_chunk(
            b'{"t":"x","v":1}\n'
            b'{"t":}\n'
            b'{"v":1,"t":' + _t(-2).encode() + b'}\n'
            + _measurement(_t(-10 * 86_400))
            + b'{"t":' + _t(-2).encode() + b"\n"
        )
        assert broker.rows == 5
        assert broker.last_payload_time is None

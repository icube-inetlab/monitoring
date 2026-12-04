"""Fan-out of the measurement stream, from the acquisition to the consumers.

The acquisition subprocess connects to the service's ingest endpoint and streams
text lines: legacy measurement lines (``"<t> ; <mA>"``), or a records driver's
rich NDJSON records (ADR 0021), each a JSON object whose first key is ``"t"``.
The broker forwards every byte to each connected data consumer and, on the way
past, tracks how far behind the newest line is. Its row count is a count of
lines, whatever they carry: a rich run's ``run``, ``event`` and ``summary``
records included (ADR 0018, as amended by ADR 0021).

It is deliberately its own object: nothing here needs the session lifecycle, and
nothing in the lifecycle needs to know how a consumer is registered. The one
thing the two share is :attr:`DataBroker.last_payload_at`, which the stop path
reads as its proof that the acquisition is still draining.
"""

from __future__ import annotations

import asyncio
import logging
import time

logger = logging.getLogger("service")

# Cap on the buffered fragment of an incomplete ingest line. A legacy line is
# ~28 bytes and a rich record stays under 64 KiB (ADR 0021), so this is only
# ever reached if the peer sends something that is not the expected text stream.
INGEST_TAIL_MAX_BYTES = 65536
# The start of a rich record: a JSON object whose first key is "t", the
# timestamp; one space may follow the colon.
RICH_LINE_PREFIX = b'{"t":'
# A forwarded timestamp this far from the local clock is not a plausible
# measurement time; treat it as a mis-parse and ignore it rather than reporting a
# nonsensical lag. Asymmetric: the acquisition can lag arbitrarily far behind,
# but it can never be meaningfully ahead of the node's own clock.
INGEST_LAG_MAX_S = 86_400.0
INGEST_LEAD_MAX_S = 60.0


class DataBroker:
    """Forward the ingest stream to every consumer, and time its delivery."""

    def __init__(self) -> None:
        self._consumers: set[asyncio.StreamWriter] = set()
        # The acquisition's open ingest connections: a run's stream has ended
        # once none is left (ADR 0018), which sets the event.
        self._ingest: set[asyncio.StreamWriter] = set()
        self.ingest_ended = asyncio.Event()
        self.ingest_ended.set()
        # Payload timestamp of the newest complete line forwarded, when it was
        # forwarded, and the trailing fragment that is not yet a whole line.
        self.last_payload_time: float | None = None
        self.last_payload_at: float | None = None
        self._ingest_tail = b""
        # Complete lines forwarded since the run started: the count a consumer
        # reads up to, to know it has every row (ADR 0018); a rich run's
        # records of every kind count (ADR 0021).
        self.rows = 0

    @property
    def consumer_count(self) -> int:
        return len(self._consumers)

    def reset(self) -> None:
        """Forget the previous session's delivery state.

        Called when a session starts, so the lag of the run that just ended is
        never reported against the new one.
        """
        self.last_payload_time = None
        self.last_payload_at = None
        self._ingest_tail = b""
        self.rows = 0

    def add_consumer(self, writer: asyncio.StreamWriter) -> None:
        self._consumers.add(writer)

    def discard_consumer(self, writer: asyncio.StreamWriter) -> None:
        self._consumers.discard(writer)

    def close_consumers(self) -> None:
        for writer in list(self._consumers):
            writer.close()
        self._consumers.clear()

    @property
    def ingest_open(self) -> bool:
        """True while an acquisition's stream to the service is still open."""
        return bool(self._ingest)

    def open_ingest(self, writer: asyncio.StreamWriter) -> None:
        self._ingest.add(writer)
        self.ingest_ended.clear()

    def close_ingest(self, writer: asyncio.StreamWriter) -> None:
        self._ingest.discard(writer)
        if not self._ingest:
            self.ingest_ended.set()

    def abandon_ingest(self) -> None:
        """Close the ingest streams still open: their run has ended without them."""
        for writer in list(self._ingest):
            writer.close()
        self._ingest.clear()
        self.ingest_ended.set()

    def handle_chunk(self, chunk: bytes) -> None:
        """Forward one ingest read and record what it delivered."""
        self._broadcast(chunk)
        self.rows += chunk.count(b"\n")
        self._note_delivery(chunk)

    def _broadcast(self, data: bytes) -> None:
        for consumer in list(self._consumers):
            try:
                consumer.write(data)
            except (OSError, RuntimeError) as e:
                # Drop a broken consumer; never let it break the acquisition.
                # OSError is the socket giving out; RuntimeError is asyncio
                # refusing a write on a transport that is already closing.
                logger.info("dropping a consumer that could not be written to: %s", e)
                self._consumers.discard(consumer)

    def _note_delivery(self, chunk: bytes) -> None:
        """Record the payload timestamp of the newest complete line forwarded.

        Lets ``status`` report how far behind the acquisition is running. The
        collector can emit slower than real time (its per-sample decode is the
        bottleneck), and the deficit accumulates in the queue between the reader
        and the collector; measuring it here needs nothing from the acquisition
        subprocess, which the service has no channel to.

        Only the last complete line of the chunk is parsed, so the cost does not
        grow with the payload. The trailing fragment is carried over so a line
        split across two reads is never parsed truncated.
        """
        data = self._ingest_tail + chunk if self._ingest_tail else chunk
        end = data.rfind(b"\n")
        if end == -1:
            # No complete line yet. Bound the fragment: a peer sending a stream
            # without newlines must not grow this without limit.
            self._ingest_tail = data if len(data) <= INGEST_TAIL_MAX_BYTES else b""
            return
        # `data` starts on a line boundary, so both slices below are whole lines.
        start = data.rfind(b"\n", 0, end)
        line = data[start + 1:end]
        self._ingest_tail = data[end + 1:]

        payload_time = _payload_time(line)
        if payload_time is None:
            return
        now = time.time()
        # Both PPS/PTP and --no-pps-ptp stamp lines with absolute Unix time, so a
        # plausibility window catches a mis-parse without depending on the mode.
        if not -INGEST_LEAD_MAX_S <= now - payload_time <= INGEST_LAG_MAX_S:
            return
        self.last_payload_time = payload_time
        self.last_payload_at = now


def _payload_time(line: bytes) -> float | None:
    """The timestamp a line carries; None if it carries none that parses.

    A rich record's is its leading ``"t"`` value (ADR 0021), a legacy line's
    the field before ``" ; "``.
    """
    if line.startswith(RICH_LINE_PREFIX):
        rest = line[len(RICH_LINE_PREFIX):]
        if rest.startswith(b" "):
            rest = rest[1:]
        ends = [index for index in (rest.find(b","), rest.find(b"}")) if index != -1]
        if not ends:
            return None
        field = rest[:min(ends)]
    else:
        field, separator, _ = line.partition(b" ; ")
        if not separator:
            return None
    try:
        return float(field)
    except ValueError:
        return None

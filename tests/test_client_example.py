"""The example client: its ``start`` params, mapped by the real protocol (ADR 0013,
S13), its reading of a whole run behind a slow link (ADR 0018), and, run in a
child Python against the real service (``demo_support``), what it reports at
the run's end, its Ctrl-C, and its runs inside a power-only session (ADR 0014)."""

import asyncio
import re
import socket
import time

import pytest

from demo_support import (
    FAST,
    OLDER_THAN_ADR_0018,
    ROW,
    Node,
    argv_shown,
    assert_ampere_meter_only,
    until,
)
from drivers import registry
from drivers.base import OUTPUT_FORMATS
from drivers.registry import DriverEntry
from limits import MODES
from service import client_example, server
from service.client_example import parse_addr, parse_args, start_params
from service.protocol import CommandError, build_start_argv
from service_support import (
    BURST_MONITOR,
    FAILING_HOLD,
    FAKE_HOLD,
    FAKE_MONITOR,
    LAGGING_MONITOR,
    REFUSING_HOLD,
    make_service,
)

INGEST = ("127.0.0.1", 40000)
BURST_ROWS = 2000


def argv_for(client_argv: list[str]) -> list[str]:
    return build_start_argv(start_params(parse_args(client_argv)), INGEST)


@pytest.mark.parametrize("client_argv", [
    [], ["--time", "10", "--voltage", "3300", "--samples", "100"],
    ["--mode", "source_meter", "--no-pps-ptp"],
], ids=["defaults", "timed", "source-no-pps"])
def test_a_ppk2_start_maps_as_before_the_driver_options(client_argv):
    # Before the driver options the client always sent its 5000 mV default; it
    # now leaves an omitted voltage to the service, whose default is the same.
    args = parse_args(client_argv)
    before = {"mode": args.mode, "voltage": 5000 if args.voltage is None else args.voltage,
              "samples": args.samples, "pps_ptp": not args.no_pps_ptp}
    if args.time is not None:
        before["time"] = args.time
    assert argv_for(client_argv) == build_start_argv(before, INGEST)


def test_omitted_options_are_not_sent():
    assert start_params(parse_args([])) == {"mode": "ampere_meter", "samples": 100000,
                                            "pps_ptp": True}


def test_a_picoscope_start_sends_the_driver_and_its_transfer_function():
    client_argv = ["--driver", "picoscope", "--device", "13033/0024", "--pico-range-mv", "5000",
                   "--pico-shunt-ohm", "0.025", "--pico-gain", "12", "--time", "10",
                   "--samples", "1000"]
    assert start_params(parse_args(client_argv)) == {
        "mode": "ampere_meter", "samples": 1000, "pps_ptp": True, "time": 10,
        "driver": "picoscope", "device": "13033/0024", "pico_range_mv": 5000,
        "pico_shunt_ohm": 0.025, "pico_gain": 12.0,
    }
    assert argv_for(client_argv) == [
        "--driver", "picoscope", "--device", "13033/0024", "-t", "10", "-m", "ampere_meter",
        "-s", "1000", "--pico-range-mv", "5000", "--pico-shunt-ohm", "0.025",
        "--pico-gain", "12.0", "--output-addr", "127.0.0.1:40000",
    ]


def test_a_picoscope_start_with_a_voltage_is_refused_by_the_service():
    # The client passes what it is given; the service checks it against the driver.
    with pytest.raises(CommandError, match="'voltage' does not apply"):
        argv_for(["--driver", "picoscope", "--voltage", "3300", "--pico-shunt-ohm", "1",
                  "--pico-gain", "1"])


# --- A records driver's start (ADR 0021): no mode, samples and pps_ptp only when asked ---

NODE_CONFIG = "/etc/monitoring/adecwatts.toml"


@pytest.fixture
def fake_drivers(monkeypatch):
    """A records driver and a samples one beside the real three, as the registry has them."""
    for name, pipeline in (("openrec", "records"), ("flatsamp", "samples")):
        monkeypatch.setitem(registry.DRIVERS, name, DriverEntry(
            adapter=f"tests.{name}_adapter_never_loaded", package=name, extra=None,
            pipeline=pipeline))
    assert registry.pipeline_of("openrec") == "records"


def test_the_driver_choices_are_the_registrys(fake_drivers, capsys):
    for name in ["ppk2", "picoscope", "adecwatts", "openrec", "flatsamp"]:
        assert parse_args(["--driver", name]).driver == name
    with pytest.raises(SystemExit) as exc:
        parse_args(["--driver", "ppk3"])
    assert exc.value.code == 2
    assert "ppk3" in capsys.readouterr().err


@pytest.mark.parametrize("driver", ["adecwatts", "openrec"])
@pytest.mark.parametrize(("client_argv", "params"), [
    ([], {}),
    # It has no mode: none is sent, even when asked.
    (["--mode", "source_meter"], {}),
    (["--mode", "ampere_meter"], {}),
    # Every value without samples; samples only off the client's default.
    (["--samples", "100000"], {}),
    (["--samples", "10"], {"samples": 10}),
    (["--samples", "1"], {"samples": 1}),
    (["--samples", "100"], {"samples": 100}),
    (["--samples", "99999"], {"samples": 99999}),
    # No PPS/PTP: pps_ptp only with --no-pps-ptp, then false.
    (["--no-pps-ptp"], {"pps_ptp": False}),
    (["--format", "rich"], {"format": "rich"}),
    (["--format", "legacy"], {"format": "legacy"}),
    (["--channels", "m0.ch1,m1.ch1"], {"channels": "m0.ch1,m1.ch1"}),
    (["--channels", ""], {"channels": ""}),
], ids=["defaults", "mode-source", "mode-ampere", "samples-default", "samples-10", "samples-1",
        "samples-100", "samples-99999", "no-pps-ptp", "rich", "legacy", "channels",
        "channels-empty"])
def test_a_records_driver_start(fake_drivers, driver, client_argv, params):
    assert start_params(parse_args(["--driver", driver, *client_argv])) == {"driver": driver,
                                                                           **params}


def test_a_full_adecwatts_start_through_the_protocol():
    client_argv = ["--driver", "adecwatts", "--device", "02001109", "--format", "rich",
                   "--channels", "m0.ch1,m1.ch1", "--time", "10", "--samples", "25",
                   "--no-pps-ptp", "--mode", "source_meter"]
    assert start_params(parse_args(client_argv)) == {
        "driver": "adecwatts", "device": "02001109", "format": "rich",
        "channels": "m0.ch1,m1.ch1", "time": 10, "samples": 25, "pps_ptp": False}
    assert build_start_argv(start_params(parse_args(client_argv)), INGEST, {"adecwatts": NODE_CONFIG}) == [
        "--driver", "adecwatts", "--device", "02001109", "-t", "10", "-s", "25",
        "--format", "rich", "--driver-config", NODE_CONFIG,
        "--channels", "m0.ch1,m1.ch1", "--output-addr", "127.0.0.1:40000"]
    # The default start of the protocol document's example is accepted as sent.
    assert build_start_argv(start_params(parse_args(["--driver", "adecwatts"])), INGEST,
                            {"adecwatts": NODE_CONFIG}) == [
        "--driver", "adecwatts", "--driver-config", NODE_CONFIG, "--output-addr", "127.0.0.1:40000"]


@pytest.mark.parametrize("driver", [[], ["--driver", "ppk2"], ["--driver", "picoscope"],
                                    ["--driver", "flatsamp"]],
                         ids=["none", "ppk2", "picoscope", "samples-fake"])
@pytest.mark.parametrize(("client_argv", "params"), [
    ([], {"mode": "ampere_meter", "samples": 100000, "pps_ptp": True}),
    (["--mode", "source_meter", "--samples", "100000", "--no-pps-ptp"],
     {"mode": "source_meter", "samples": 100000, "pps_ptp": False}),
    (["--samples", "10"], {"mode": "ampere_meter", "samples": 10, "pps_ptp": True}),
    # Sent as given; the service refuses what the driver does not take.
    (["--format", "legacy"], {"mode": "ampere_meter", "samples": 100000, "pps_ptp": True,
                              "format": "legacy"}),
    (["--channels", "m0.ch1"], {"mode": "ampere_meter", "samples": 100000,
                                          "pps_ptp": True, "channels": "m0.ch1"}),
    (["--channels", ""], {"mode": "ampere_meter", "samples": 100000,
                           "pps_ptp": True, "channels": ""}),
], ids=["defaults", "all-given", "samples", "format", "channels", "channels-empty"])
def test_a_samples_driver_start_sends_mode_samples_and_pps_ptp_as_before(fake_drivers, driver,
                                                                         client_argv, params):
    expected = {**params, **({"driver": driver[1]} if driver else {})}
    assert start_params(parse_args([*driver, *client_argv])) == expected


def test_channels_given_for_the_ppk2_are_refused_by_the_service():
    with pytest.raises(CommandError, match="'channels' does not apply to driver ppk2: it has no channel selection"):
        argv_for(["--channels", "m0.ch1"])


@pytest.mark.parametrize("value", ["json", "RICH", ""])
def test_the_format_is_legacy_or_rich(value, capsys):
    with pytest.raises(SystemExit) as exc:
        parse_args(["--driver", "adecwatts", "--format", value])
    assert exc.value.code == 2
    capsys.readouterr()


# --- One source for the choices: limits.MODES and drivers.base.OUTPUT_FORMATS ---

def shown_help(capsys) -> str:
    """The client's --help, its whitespace collapsed so wrapping cannot matter."""
    with pytest.raises(SystemExit) as exc:
        parse_args(["--help"])
    assert exc.value.code == 0
    return " ".join(capsys.readouterr().out.split())


def listed_choices(option: str, text: str) -> set[str]:
    """Every ``{a,b}`` list --help shows after ``option`` (usage and options)."""
    return set(re.findall(re.escape(option) + r" \{([^}]*)\}", text))


def refused(argv: list[str], option: str, capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        parse_args(argv)
    assert exc.value.code == 2
    assert f"argument {option}: invalid choice" in capsys.readouterr().err


def test_the_mode_choices_are_the_limits_modes(capsys):
    # Exactly limits.MODES, in its order: what monitor.py -m and the service take.
    text = shown_help(capsys)
    assert listed_choices("--mode", text) == {",".join(MODES)}
    # ADR 0007: -m {source_meter, ampere_meter}, whatever limits.MODES holds.
    assert listed_choices("--mode", text) == {"source_meter,ampere_meter"}
    for mode in MODES:
        assert parse_args(["--mode", mode]).mode == mode
    for value in ["phase_meter", "AMPERE_METER", "ampere", "source_meter ", ""]:
        refused(["--mode", value], "--mode", capsys)


def test_the_format_choices_are_the_output_formats(capsys):
    # Exactly drivers.base.OUTPUT_FORMATS, in its order: what monitor.py
    # --format and the service's format take (ADR 0021).
    text = shown_help(capsys)
    assert listed_choices("--format", text) == {",".join(OUTPUT_FORMATS)}
    # ADR 0021, 3: --format {legacy,rich}, whatever OUTPUT_FORMATS holds.
    assert listed_choices("--format", text) == {"legacy,rich"}
    # The default it names is the service's, legacy (ADR 0021, 1).
    assert "Line format of a records driver (default: the service's, legacy)." in text
    for output_format in OUTPUT_FORMATS:
        args = parse_args(["--driver", "adecwatts", "--format", output_format])
        assert args.format == output_format
    for value in ["ndjson", "Legacy", "rich "]:
        refused(["--driver", "adecwatts", "--format", value], "--format", capsys)


def test_the_records_rules_follow_the_registry_not_the_name(fake_drivers, monkeypatch):
    # An adecwatts entry turned samples gets the samples params: the pipeline decides.
    monkeypatch.setitem(registry.DRIVERS, "adecwatts", DriverEntry(
        adapter="drivers.adecwatts_adapter", package="adecwatts", extra="adecwatts",
        pipeline="samples"))
    assert start_params(parse_args(["--driver", "adecwatts"])) == {
        "driver": "adecwatts", "mode": "ampere_meter", "samples": 100000, "pps_ptp": True}


def slow_link(upstream: tuple[str, int], piece: int = 16384, pause: float = 0.7,
              pieces: int | None = None):
    """A data-endpoint proxy slower than the run, as R3's SSH tunnel was (ADR 0013 A17).

    It forwards ``piece`` bytes, then pauses longer than the client's read
    timeout; after ``pieces`` pieces, if given, it forwards nothing more.
    """
    async def handle(reader, writer):
        up_reader, up_writer = await asyncio.open_connection(*upstream)
        sent = 0
        try:
            while data := await up_reader.read(piece):
                if pieces is None or sent < pieces:
                    writer.write(data)
                    await writer.drain()
                    sent += 1
                await asyncio.sleep(pause)
        except ConnectionError:
            pass
        finally:
            up_writer.close()
            writer.close()
    return handle


def run_client_behind(tmp_path, link_options: dict) -> int:
    """Run the client for one BURST_MONITOR run, its data through a slow link; its exit code."""
    async def scenario():
        service = make_service(tmp_path, BURST_MONITOR, "burst_monitor.py")
        await service.start_servers()
        proxy = await asyncio.start_server(slow_link(service.data_addr, **link_options),
                                           "127.0.0.1", 0)
        try:
            host, port = service.control_addr
            return await asyncio.to_thread(client_example.main, [
                "--control-addr", f"{host}:{port}",
                "--data-addr", f"127.0.0.1:{proxy.sockets[0].getsockname()[1]}",
                "--time", "1"])
        finally:
            proxy.close()
            await service.aclose()

    return asyncio.run(scenario())


def test_the_client_prints_every_row_behind_a_slow_link(tmp_path, capsys):
    """The run is over long before its rows reach the client; it reads them all (ADR 0018)."""
    assert run_client_behind(tmp_path, {}) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"1718450000.{i:06d} ; 7.8000" for i in range(BURST_ROWS)]


@pytest.mark.parametrize(("value", "addr"), [
    ("[::1]:9000", ("::1", 9000)),
    ("[fe80::1%eth0]:9000", ("fe80::1%eth0", 9000)),
    ("127.0.0.1:9000", ("127.0.0.1", 9000)),
    (":9000", ("", 9000)),
    ("node", ("node", 9001)),
    ("::1:9000", ("::1", 9000)),  # unbracketed: the last group is the port
])
def test_parse_addr(value, addr):
    assert parse_addr(value, 9001) == addr


def _ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return False
    return True


@pytest.mark.skipif(not _ipv6_loopback(), reason="no IPv6 loopback on this machine")
def test_the_client_reads_a_run_over_ipv6(tmp_path, capsys):
    """The service bound to a bracketed address, the client given one: a whole run."""
    async def scenario():
        service = make_service(tmp_path, BURST_MONITOR, "burst_monitor.py")
        service.control_addr = server.parse_addr("[::1]:0", "127.0.0.1", 9000)
        service.data_addr = server.parse_addr("[::1]:0", "127.0.0.1", 9001)
        try:
            await service.start_servers()
            return await asyncio.to_thread(client_example.main, [
                "--control-addr", f"[::1]:{service.control_addr[1]}",
                "--data-addr", f"[::1]:{service.data_addr[1]}", "--time", "1"])
        finally:
            await service.aclose()

    assert asyncio.run(scenario()) == 0
    assert capsys.readouterr().out.splitlines() == rows(BURST_ROWS)


def test_the_client_says_how_many_rows_never_arrived(tmp_path, capsys, monkeypatch):
    """A link that stops delivering: the client gives up and names the gap (ADR 0018)."""
    monkeypatch.setattr(client_example, "TAIL_TIMEOUT_S", 1.0)
    assert run_client_behind(tmp_path, {"pieces": 1}) == 1
    captured = capsys.readouterr()
    printed = len(captured.out.splitlines())
    assert 0 < printed < BURST_ROWS
    assert f"{BURST_ROWS - printed} of {BURST_ROWS} rows" in captured.err


def test_the_tail_timeout_runs_from_the_last_row(tmp_path, capsys, monkeypatch):
    """"after 30 s without a row" (README): a tail that outlasts the timeout, its rows
    still coming, is read whole; the timeout is not the tail's whole length."""
    monkeypatch.setattr(client_example, "TAIL_TIMEOUT_S", 2.0)
    monkeypatch.setattr(client_example, "READ_TIMEOUT_S", 0.1)
    monkeypatch.setattr(client_example, "POLL_INTERVAL_S", 0.1)
    began = time.monotonic()
    # Nine pieces of the 54 kB run, 0.5 s apart: the tail lasts about 4 s.
    assert run_client_behind(tmp_path, {"piece": 6000, "pause": 0.5}) == 0
    assert time.monotonic() - began > 3.0  # the tail did outlast the timeout
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [f"1718450000.{i:06d} ; 7.8000" for i in range(BURST_ROWS)]
    assert captured.err.splitlines()[-1].endswith(f": {BURST_ROWS} rows, all received")


# ----- the client in a process of its own, against the real service ---------------
#
# Its control connection goes through demo_support's recorder, so each test
# checks the commands it actually sent; its Ctrl-C is a real SIGINT.

# Five rows, then, once the test creates the file "burst", 100 more at once and
# the end of the run: rows that reach the client while it waits for a reply.
GATED_MONITOR = '''\
import os, socket, sys, time

addr = None
args = sys.argv[1:]
for i, a in enumerate(args):
    if a == "--output-addr":
        addr = args[i + 1]
host, port = addr.rsplit(":", 1)

with open("process.pid", "w") as f:
    f.write(str(os.getpid()))

s = socket.create_connection((host, int(port)))
for i in range(5):
    s.sendall(("1718450000.%06d ; 7.8000\\n" % i).encode())
deadline = time.time() + 30
while not os.path.exists("burst") and time.time() < deadline:
    time.sleep(0.02)
s.sendall("".join("1718450000.%06d ; 7.8000\\n" % i for i in range(5, 105)).encode())
s.close()
'''


def rows(count: int, first: int = 0) -> list[str]:
    """The stand-ins' rows ``first`` to ``first + count - 1``, as the client prints them."""
    return [f"1718450000.{i:06d} ; 7.8000" for i in range(first, first + count)]


def run_id(node: Node) -> str:
    """The session id the service gave the client's one ``start``."""
    (start,) = node.proxy.sent("start")
    assert start.upstream["status"] == "ok", start.upstream
    return start.upstream["session_id"]


def client(node: Node, *argv: str, settings: dict | None = None):
    return node.demo("client_example", "--control-addr", node.control, "--data-addr", node.data,
                     *argv, settings=settings)


def test_the_shipped_tail_timeout_is_30_s():
    """ADR 0018, decision 3: 30 s without a row before the rest counts as lost.

    The tests below set less, in the client's process.
    """
    assert client_example.TAIL_TIMEOUT_S == 30.0


def test_a_complete_run_is_reported_all_received(tmp_path):
    async def scenario():
        async with Node(tmp_path, BURST_MONITOR, "burst_monitor.py", link=True) as node:
            demo = await client(node, "--time", "1")
            assert await demo.finish() == 0
            assert demo.out == rows(BURST_ROWS)  # stdout: the rows, verbatim, nothing else
            session = run_id(node)
            # stderr: its progress, the README's two lines, nothing else.
            started, done = demo.err
            assert argv_shown(started, f"# started session {session} (argv: ",
                              ")") == node.proxy.sent("start")[0].reply["argv"]
            assert done == f"# session {session}: {BURST_ROWS} rows, all received"
            # Its data connection reached the service before its start (README,
            # "Getting every row"): no early row can be missed.
            assert (node.link.accepted, node.unconnected_starts) == (1, [])
            assert node.proxy.sent("start")[0].command["params"] == {
                "mode": "ampere_meter", "samples": 100000, "pps_ptp": True, "time": 1}
            assert [e.action for e in node.proxy.sent() if e.action != "status"] == ["start"]
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


def test_the_incomplete_line_names_the_missing_rows_and_the_session(tmp_path):
    """The link stops delivering: the exact gap, and exit 1 (ADR 0018)."""
    async def scenario():
        async with Node(tmp_path, BURST_MONITOR, "burst_monitor.py") as node:
            link = await asyncio.start_server(slow_link(node.service.data_addr, pieces=1),
                                              "127.0.0.1", 0)
            try:
                demo = await node.demo(
                    "client_example", "--control-addr", node.control,
                    "--data-addr", f"127.0.0.1:{link.sockets[0].getsockname()[1]}",
                    "--time", "1", settings={**FAST, "service.client_example.TAIL_TIMEOUT_S": 1.0})
                assert await demo.finish() == 1
            finally:
                link.close()
            printed = len(demo.out)
            assert 0 < printed < BURST_ROWS
            assert demo.out == rows(printed)
            assert (f"# incomplete: {BURST_ROWS - printed} of {BURST_ROWS} rows of session "
                    f"{run_id(node)} never arrived") in demo.err

    asyncio.run(scenario())


@pytest.mark.parametrize("source", [REFUSING_HOLD, FAILING_HOLD], ids=["refused", "failed"])
def test_a_run_that_sends_no_row_is_reported_as_such(tmp_path, source):
    """A start the power-only session refuses, or a run that fails, counts 0 rows: exit 0.

    ADR 0018, amendment 1: such a run ends as any other, with ``rows`` 0.
    """
    async def scenario():
        async with Node(tmp_path, source, "fake_hold.py") as node:
            hold = await node.power_only()
            demo = await client(node, "--time", "1")
            assert await demo.finish() == 0
            session = run_id(node)
            assert demo.out == []
            assert (f"# session {session}: 0 rows: the run sent none "
                    "(the service's log says why)") in demo.err
            status = await node.status()
            assert (status["state"], status["session_id"]) == ("powering", hold)
            assert status["last_run"] == {"session_id": session, "rows": 0}
            assert node.hold_log() == ["start"]  # it reached the session, and nothing more
            assert not node.proxy.sent("stop")
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


def test_a_node_older_than_adr_0018_gives_no_count(tmp_path):
    """No ``rows``, no ``last_run``: the rows received, and that the node gives no count."""
    async def scenario():
        async with Node(tmp_path, BURST_MONITOR, "burst_monitor.py",
                        strip=OLDER_THAN_ADR_0018) as node:
            demo = await client(node, "--time", "1")
            assert await demo.finish() == 0
            assert demo.out == rows(BURST_ROWS)
            assert (f"# session {run_id(node)}: {BURST_ROWS} rows received; the node gives "
                    "no count (older than ADR 0018)") in demo.err
            # It learnt the run's end from the state; the stand-in node never told it a count.
            statuses = node.proxy.sent("status")
            assert statuses and all("last_run" not in e.reply for e in statuses)

    asyncio.run(scenario())


def test_on_a_node_older_than_adr_0018_it_stops_at_the_first_quiet_moment(tmp_path):
    """No count to wait for: once the run is over it stops reading at the first quiet
    moment (docs/service-protocol.md, "Knowing you have every row";
    ``RunReader._read_until_quiet``), not after the tail timeout, 600 s here. With a
    count it reads on until every row has arrived (README, "Getting every row")."""
    async def scenario():
        async with Node(tmp_path, BURST_MONITOR, "burst_monitor.py",
                        strip=OLDER_THAN_ADR_0018) as node:
            demo = await client(node, "--time", "1",
                                settings={**FAST, "service.client_example.TAIL_TIMEOUT_S": 600.0})
            assert await demo.finish(timeout=30) == 0
            assert demo.out == rows(BURST_ROWS)
            assert demo.err[-1] == (f"# session {run_id(node)}: {BURST_ROWS} rows received; "
                                    "the node gives no count (older than ADR 0018)")

    asyncio.run(scenario())


def test_on_a_node_older_than_adr_0018_it_reads_on_until_the_socket_is_quiet(tmp_path):
    """Rows that reach it while it learns the run is over are still read and printed.

    Without a count, ``docs/service-protocol.md`` ("Knowing you have every
    row"): "a consumer then has nothing better than reading until the socket
    stays quiet"; ADR 0018, decision 3: on such a node the client keeps its old
    rule, which stopped "at its first 0.5 s gap in the data once the run is no
    longer running". Here the run's last 100 rows reach the client's socket
    while its ``status`` is on its way, and the reply says the run is over.
    """
    async def scenario():
        async with Node(tmp_path, GATED_MONITOR, "gated_monitor.py",
                        strip=OLDER_THAN_ADR_0018) as node:
            demo = await client(node)
            await demo.wait_out(5)

            async def end_the_run_first(exchange):
                if exchange.action != "status" or (tmp_path / "burst").exists():
                    return
                (tmp_path / "burst").touch()
                # Idle: every row has been handed to the client's data connection.
                await node.wait_status(lambda s: s["state"] == "idle")
            node.proxy.before = end_the_run_first

            assert await demo.finish() == 0
            assert demo.out == rows(105)
            assert (f"# session {run_id(node)}: 105 rows received; the node gives "
                    "no count (older than ADR 0018)") in demo.err

    asyncio.run(scenario())


@pytest.mark.parametrize("unread", [False, True], ids=["reading", "reply-unread"])
def test_ctrl_c_stops_the_run_through_a_connection_of_its_own(tmp_path, unread):
    """Ctrl-C: ``stop`` on a new connection, then the stop reply's ``rows`` read: exit 0.

    reply-unread: the Ctrl-C comes while a ``status`` reply is still on its
    way on the client's connection; it reaches the client after the Ctrl-C,
    and must not be read as the stop's reply.
    """
    async def scenario():
        async with Node(tmp_path, FAKE_MONITOR) as node:
            demo = await client(node)
            await demo.wait_out(5)
            if unread:
                node.proxy.withhold = lambda e: (e.action == "status"
                                                 and e.conn == node.proxy.conn_of("start"))
                await until(lambda: node.proxy.held is not None, "a status reply held back")
            demo.interrupt()
            await until(lambda: node.proxy.sent("stop"), "the client's stop")
            node.proxy.release()
            assert await demo.finish() == 0

            session = run_id(node)
            (stop,) = node.proxy.sent("stop")
            assert stop.conn != node.proxy.conn_of("start")
            assert stop.upstream == {"status": "ok", "stop": "graceful", "rows": 5}
            assert demo.out == rows(5)
            assert f"# session {session}: 5 rows, all received" in demo.err
            status = await node.status()
            assert (status["state"], status["last_run"]) == (
                "idle", {"session_id": session, "rows": 5})

    asyncio.run(scenario())


def test_ctrl_c_on_a_node_older_than_adr_0018(tmp_path):
    """The stop reply has no ``rows``: the rows received, no count, exit 0."""
    async def scenario():
        async with Node(tmp_path, FAKE_MONITOR, strip=OLDER_THAN_ADR_0018) as node:
            demo = await client(node)
            await demo.wait_out(5)
            demo.interrupt()
            assert await demo.finish() == 0
            assert len(node.proxy.sent("stop")) == 1
            assert demo.out == rows(5)
            assert (f"# session {run_id(node)}: 5 rows received; the node gives no count "
                    "(older than ADR 0018)") in demo.err

    asyncio.run(scenario())


def test_a_ctrl_c_as_the_run_ends_by_itself_still_reads_to_its_count(tmp_path):
    """The run has ended on its own, the client not told yet: its stop gets ``not_running``.

    docs/service-protocol.md, "Knowing you have every row", rule 2: the run is
    over once ``status`` is no longer ``running`` with ``last_run`` the run's;
    the client reads to that count, a count it has, not the "no count" of a
    node older than ADR 0018. The ``status`` reply that says the run is over is
    held back, and the Ctrl-C comes meanwhile. The stop, after the end, changes
    nothing.
    """
    async def scenario():
        async with Node(tmp_path, BURST_MONITOR, "burst_monitor.py") as node:
            node.proxy.withhold = lambda e: (e.action == "status"
                                             and e.conn == node.proxy.conn_of("start")
                                             and e.upstream["state"] != "running")
            demo = await client(node, "--time", "1")
            await until(lambda: node.proxy.held is not None, "the end of the run held back")
            demo.interrupt()
            await until(lambda: node.proxy.sent("stop"), "the client's stop")
            node.proxy.release()
            assert await demo.finish() == 0

            session = run_id(node)
            (stop,) = node.proxy.sent("stop")
            assert stop.conn != node.proxy.conn_of("start")
            assert stop.upstream["code"] == "not_running"
            assert demo.out == rows(BURST_ROWS)
            assert demo.err[-1] == f"# session {session}: {BURST_ROWS} rows, all received"
            status = await node.status()
            assert (status["state"], status["last_run"]) == (
                "idle", {"session_id": session, "rows": BURST_ROWS})

    asyncio.run(scenario())


def test_after_ctrl_c_it_reads_on_to_the_stop_rows(tmp_path):
    """Behind a link slower than the run the stop's reply comes before the run's last
    rows: the client reads on until the reply's ``rows`` have arrived (ADR 0018), not
    to the first quiet moment, the link pausing longer than its read timeout."""
    async def scenario():
        async with Node(tmp_path, LAGGING_MONITOR, pace=(27, 0.3)) as node:
            demo = await client(node)
            at_reply: list[int] = []

            async def note_the_rows_printed(exchange):
                if exchange.action == "stop":
                    at_reply.append(len(demo.out))
            node.proxy.after = note_the_rows_printed

            await demo.wait_out(2)
            demo.interrupt()
            assert await demo.finish() == 0

            (stop,) = node.proxy.sent("stop")
            assert stop.conn != node.proxy.conn_of("start")
            assert stop.upstream["stop"] == "graceful"
            count = stop.upstream["rows"]
            assert at_reply[0] < count - 3  # rows still on their way at the reply
            assert len(demo.out) == count
            assert all(re.fullmatch(ROW, line) for line in demo.out)
            assert demo.err[-1] == f"# session {run_id(node)}: {count} rows, all received"

    asyncio.run(scenario())


def test_a_run_started_while_powering_ends_inside_the_session(tmp_path):
    """Its start runs inside the power-only session, which it leaves powering (ADR 0014)."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            hold = await node.power_only({"voltage": 3300})
            demo = await client(node, "--time", "1")
            assert await demo.finish() == 0

            session = run_id(node)
            status = await node.status()
            assert (status["state"], status["session_id"]) == ("powering", hold)
            assert status["hold"]["session_id"] == hold  # the session, untouched
            count = status["last_run"]["rows"]
            assert status["last_run"]["session_id"] == session and count > 0
            assert len(demo.out) == count
            assert all(re.fullmatch(ROW, line) for line in demo.out)
            assert f"# session {session}: {count} rows, all received" in demo.err
            assert node.hold_log() == ["start"]  # no stop reached the session
            assert [e.action for e in node.proxy.sent() if e.action != "status"] == ["start"]
            assert_ampere_meter_only(node.proxy)

    asyncio.run(scenario())


def test_ctrl_c_inside_a_power_only_session_ends_only_the_run(tmp_path):
    """Its stop ends the run (``graceful``), the session goes on powering the DUT."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            hold = await node.power_only()
            demo = await client(node)
            await demo.wait_out(3)
            demo.interrupt()
            assert await demo.finish() == 0

            (stop,) = node.proxy.sent("stop")
            assert stop.conn != node.proxy.conn_of("start")
            assert stop.upstream["stop"] == "graceful"
            count = stop.upstream["rows"]
            assert len(demo.out) == count
            assert f"# session {run_id(node)}: {count} rows, all received" in demo.err
            status = await node.status()
            assert (status["state"], status["session_id"]) == ("powering", hold)
            assert node.hold_log() == ["start", "stop"]  # the run's stop; the session lives
            assert [e.action for e in node.proxy.sent() if e.action != "status"] == [
                "start", "stop"]  # never a power_off
            assert await node.cmd("power_off") == {"status": "ok", "stop": "powered_off"}

    asyncio.run(scenario())


def test_a_ctrl_c_as_a_run_inside_the_session_ends_by_itself_keeps_the_dut_powered(tmp_path):
    """The race of ADR 0020: the run ends by itself, the client not told yet, and its
    Ctrl-C's ``stop`` arrives after the end: ``not_running``, so the session keeps
    powering the DUT; the client reads to ``last_run``'s count, exit 0."""
    async def scenario():
        async with Node(tmp_path, FAKE_HOLD, "fake_hold.py") as node:
            hold = await node.power_only()
            node.proxy.withhold = lambda e: (e.action == "status"
                                             and e.conn == node.proxy.conn_of("start")
                                             and e.upstream["state"] != "running")
            demo = await client(node, "--time", "1")
            await until(lambda: node.proxy.held is not None, "the end of the run held back")
            demo.interrupt()
            await until(lambda: node.proxy.sent("stop"), "the client's stop")
            node.proxy.release()
            assert await demo.finish() == 0

            session = run_id(node)
            (stop,) = node.proxy.sent("stop")
            assert stop.conn != node.proxy.conn_of("start")
            assert (stop.upstream["status"], stop.upstream["code"]) == ("error", "not_running")
            status = await node.status()
            assert (status["state"], status["session_id"], status["hold"]["session_id"]) == (
                "powering", hold, hold)
            count = status["last_run"]["rows"]
            assert status["last_run"]["session_id"] == session and count > 0
            assert len(demo.out) == count
            assert all(re.fullmatch(ROW, line) for line in demo.out)
            # stderr: the README's two lines, nothing about the refused stop.
            started, done = demo.err
            assert argv_shown(started, f"# started session {session} (argv: ",
                              ")") == node.proxy.sent("start")[0].reply["argv"]
            assert done == f"# session {session}: {count} rows, all received"
            assert node.hold_log() == ["start"]  # nothing more reached the session
            assert [e.action for e in node.proxy.sent() if e.action != "status"] == [
                "start", "stop"]  # never a power_off
            assert await node.cmd("power_off") == {"status": "ok", "stop": "powered_off"}

    asyncio.run(scenario())


def test_a_refused_start_leaves_the_run_in_progress_alone(tmp_path):
    """``start failed``, exit 1, nothing else sent; the other client's run goes on whole."""
    async def scenario():
        async with Node(tmp_path, FAKE_MONITOR) as node:
            data = await node.consumer()
            other = await node.cmd("start", {})
            for _ in range(5):
                await asyncio.wait_for(data.readline(), timeout=5)

            demo = await client(node, "--time", "1")
            assert await demo.finish() == 1
            assert demo.out == []
            failed = [line for line in demo.err if line.startswith("start failed: ")]
            assert len(failed) == 1 and "already_running" in failed[0]
            assert [e.action for e in node.proxy.sent()] == ["start"]
            (start,) = node.proxy.sent("start")
            assert demo.err == [f"start failed: {start.reply}"]  # the whole reply, and only it

            status = await node.status()
            assert (status["state"], status["session_id"]) == ("running", other["session_id"])
            assert status["last_run"] is None
            assert await node.cmd("stop") == {"status": "ok", "stop": "graceful", "rows": 5}
            assert (await node.status())["last_run"] == {"session_id": other["session_id"],
                                                         "rows": 5}

    asyncio.run(scenario())



def test_the_old_channel_option_is_not_a_client_alias(capsys):
    with pytest.raises(SystemExit) as exc:
        parse_args(["--adecwatts-channels", "m0.ch1"])
    assert exc.value.code == 2
    assert "unrecognized arguments: --adecwatts-channels m0.ch1" in capsys.readouterr().err

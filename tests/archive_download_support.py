"""The installers' archive download (install.sh, install-docker.sh): a curl stub and a
loopback HTTP peer, shared by ``test_install_sh.py`` and ``test_install_docker_sh.py``.

An http(s) ARCHIVE is announced on stdout (``[INFO] Downloading the archive
<url>...``), then fetched with curl ``--fail --location --proto-redir =http,https
--silent --show-error --retry 3 --connect-timeout 10 --max-time 600 --retry-max-time 900``
and no other option, the body into a file
of the installer's temporary directory, the final status asked with
``--write-out '%{http_code}'``, the URL last. Success needs curl's exit 0 AND a
final 2xx; any other outcome exits 1 with
``[ERROR] Archive <reason> (URL: <url>, HTTP: <status>, curl exit: <rc>).``
(``no HTTP response`` for a status of 000 or none) and nothing after it runs.

:func:`write_curl_stub` puts a ``curl`` on a PATH directory that logs each call
(its argv as a JSON line), then either acts as a real curl would for a scripted
outcome (the body into the ``--output`` file when given, the ``--write-out``
status on stdout, curl's one ``--show-error`` line on stderr, its exit status) or
forwards the call to the host's real curl, for a loopback peer (:func:`serve`).
"""

import json
import shutil
import socket
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TRANSIENT = "transient download failure; retry count or time budget exhausted"
FAILURE = "download failure"
NOT_2XX = "download failure: expected final HTTP 2xx"
NO_RESPONSE = "no HTTP response"
# The statuses curl --retry treats as transient.
TRANSIENT_STATUSES = ("408", "429", "500", "502", "503", "504")
# A URL nothing is served at: a scripted curl never contacts it.
SCRIPTED_URL = "https://127.0.0.1:9/m.tar.gz"
# The one line curl --show-error prints for a failure (the stub's).
CURL_ERROR_PREFIX = "curl: ("


#: Scripted outcomes that must fail: (id, curl's exit, the --write-out status
#: (None: nothing printed), a body in the output file, the reason, the status shown).
#: A body where one may be on disk (a body before a reset or a timeout, a 3xx's
#: own body), and in the cases the spec names (a 2xx with exit 22): never unpacked.
FAILURES = [
    *[(f"exit-22-{s}", 22, s, False, TRANSIENT, s) for s in TRANSIENT_STATUSES],
    *[(f"exit-22-{s}", 22, s, False, FAILURE, s) for s in ("404", "407", "409", "501", "505")],
    ("exit-22-2xx", 22, "200", True, FAILURE, "200"),
    ("exit-28-000", 28, "000", False, TRANSIENT, NO_RESPONSE),
    ("exit-28-2xx-partial", 28, "200", True, TRANSIENT, "200"),
    ("exit-28-503", 28, "503", False, TRANSIENT, "503"),
    ("exit-28-no-status", 28, None, False, TRANSIENT, NO_RESPONSE),
    ("exit-56-2xx", 56, "200", True, FAILURE, "200"),
    # A transient status, then another failure: not retried until exhaustion.
    ("exit-56-503", 56, "503", False, FAILURE, "503"),
    ("exit-6-000", 6, "000", False, FAILURE, NO_RESPONSE),
    ("exit-7-no-status", 7, None, False, FAILURE, NO_RESPONSE),
    ("exit-35-000", 35, "000", False, FAILURE, NO_RESPONSE),
    ("exit-2-no-status", 2, None, False, FAILURE, NO_RESPONSE),
    *[(f"exit-0-{s}", 0, s, False, TRANSIENT, s) for s in TRANSIENT_STATUSES],
    *[(f"exit-0-{s}", 0, s, False, NOT_2XX, s) for s in ("404", "407", "409", "501", "505")],
    ("exit-0-300", 0, "300", True, NOT_2XX, "300"),
    ("exit-0-302", 0, "302", True, NOT_2XX, "302"),
    ("exit-0-304", 0, "304", False, NOT_2XX, "304"),
    ("exit-0-199", 0, "199", True, NOT_2XX, "199"),
    ("exit-0-000", 0, "000", False, NOT_2XX, NO_RESPONSE),
    ("exit-0-no-status", 0, None, True, NOT_2XX, NO_RESPONSE),
]
FAILURE_IDS = [case[0] for case in FAILURES]
#: Final statuses that succeed with curl's exit 0 (the whole 2xx class).
SUCCESSES = ["200", "201", "203", "206", "299"]


# The line the curl stub writes to file descriptor 3 when it is open: a caller
# that runs ``exec 3>&1`` first sees where in stdout curl ran.
CURL_RAN = "== curl ran"
# A shell statement making the stub's line land in the installer's stdout.
CURL_RAN_TO_STDOUT = "exec 3>&1"


def announcement(url: str) -> str:
    """The stdout line each installer prints before the download."""
    return f"[INFO] Downloading the archive {url}..."


def assert_announced_before_curl(stdout: str, url: str) -> None:
    """``stdout`` (with :data:`CURL_RAN_TO_STDOUT` run first) holds the announcement once,
    before the one curl call."""
    lines = stdout.splitlines()
    assert lines.count(announcement(url)) == 1, stdout
    assert lines.count(CURL_RAN) == 1, stdout
    assert lines.index(announcement(url)) < lines.index(CURL_RAN), stdout


def expected_error(reason: str, url: str, http: str, rc: int) -> str:
    """The installers' one diagnostic line; ``http`` as shown (a status or NO_RESPONSE)."""
    return f"[ERROR] Archive {reason} (URL: {url}, HTTP: {http}, curl exit: {rc})."


def installer_lines(stderr: str) -> list[str]:
    """``stderr``'s lines but the one curl itself prints (``curl: (<rc>) ...``)."""
    return [line for line in stderr.splitlines() if not line.startswith(CURL_ERROR_PREFIX)]


_STUB = r'''import json, os, pathlib, subprocess, sys
args = sys.argv[1:]
with open(LOG, "a") as log:
    log.write(json.dumps(args) + "\n")
try:
    os.write(3, MARK.encode())
except OSError:
    pass
if CALLS_LOG:
    with open(CALLS_LOG, "a") as log:
        log.write(" ".join(["curl", *args]) + "\n")
if REAL_CURL:
    sys.exit(subprocess.run([REAL_CURL, *args], timeout=30).returncode)


def value(*names):
    for name in names:
        if name in args:
            return args[args.index(name) + 1]
    return None


output = value("-o", "--output")
if BODY is not None and output is not None:
    pathlib.Path(output).write_bytes(pathlib.Path(BODY).read_bytes())
write_out = value("-w", "--write-out")
if write_out is not None and HTTP is not None:
    sys.stdout.write(write_out.replace("%{http_code}", HTTP))
if EXIT:
    sys.stderr.write(f"curl: ({EXIT}) scripted failure\n")
sys.exit(EXIT)
'''


def write_curl_stub(bin_dir: Path, log: Path, *, rc: int = 0, http: str | None = None,
                    body: Path | None = None, real: bool = False,
                    calls_log: Path | None = None) -> None:
    """A ``curl`` in ``bin_dir`` logging each call's argv to ``log`` (JSON lines), and
    as ``curl <args>`` to ``calls_log`` when given.

    ``real``: the host's curl runs the call. Else a scripted outcome: ``body``'s
    bytes into the ``--output`` file (none: no file written), ``http`` printed for
    ``%{http_code}`` when ``--write-out`` asks for it (None: nothing printed, as a
    curl that never got that far), exit ``rc`` with curl's one error line when it
    is not 0.
    """
    real_curl = shutil.which("curl") if real else None
    if real:
        assert real_curl is not None, "real curl required for the loopback download checks"
    bin_dir.mkdir(parents=True, exist_ok=True)
    head = "\n".join([
        f"LOG = {str(log)!r}",
        f"CALLS_LOG = {str(calls_log) if calls_log else ''!r}",
        f"REAL_CURL = {real_curl or ''!r}",
        f"BODY = {str(body) if body else None!r}",
        f"HTTP = {http!r}",
        f"EXIT = {rc!r}",
        f"MARK = {CURL_RAN + chr(10)!r}",
    ])
    stub = bin_dir / "curl"
    stub.write_text(f"#!{sys.executable}\n{head}\n{_STUB}")
    stub.chmod(0o755)


def curl_calls(log: Path) -> list[list[str]]:
    """Each logged curl call's argv, in order."""
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def option(args: list[str], *names: str) -> str:
    """The value following the first of ``names`` in ``args`` (it must be there)."""
    for name in names:
        if name in args:
            return args[args.index(name) + 1]
    raise AssertionError(f"none of {names} in {args}")


# curl's short spelling of the policy's options.
_LONG = {"-f": "--fail", "-L": "--location", "-s": "--silent", "-S": "--show-error",
         "-o": "--output", "-w": "--write-out", "-m": "--max-time"}
# The policy's options without a value, and those with one (--output's checked apart).
_FLAGS = ("--fail", "--location", "--silent", "--show-error")
_VALUES = {"--proto-redir": "=http,https", "--retry": "3", "--connect-timeout": "10",
           "--max-time": "600", "--retry-max-time": "900", "--write-out": "%{http_code}"}


def assert_bounded_download(args: list[str], url: str) -> Path:
    """The installers' curl policy on ``args``, and nothing else (no -k, no
    --retry-all-errors, no -v, ...); returns the ``--output`` file."""
    assert args[-1] == url, args
    assert "--fail" in args or "-f" in args, args
    assert "--location" in args or "-L" in args, args
    # A redirect may lead to http or https only (an FTP hop's 226 is no 2xx).
    assert option(args, "--proto-redir") == "=http,https", args
    for name, expected in (("--retry", "3"), ("--connect-timeout", "10"),
                           ("--max-time", "600"), ("--retry-max-time", "900")):
        assert option(args, name) == expected, (name, args)
    assert option(args, "--write-out", "-w") == "%{http_code}", args
    # The whole call, each option once: the flags, the values, the output, the URL.
    flags: list[str] = []
    values: dict[str, list[str]] = {}
    rest = [_LONG.get(arg, arg) for arg in args[:-1]]
    while rest:
        name = rest.pop(0)
        if name in _VALUES or name == "--output":
            assert rest, (name, args)
            values.setdefault(name, []).append(rest.pop(0))
        else:
            flags.append(name)
    assert sorted(flags) == sorted(_FLAGS), args
    output = values.pop("--output")
    assert len(output) == 1, args
    assert values == {name: [value] for name, value in _VALUES.items()}, args
    return Path(output[0])


@contextmanager
def serve(sequence: list[tuple[int, dict[str, str], bytes]]) -> Iterator[tuple[str, list[str]]]:
    """A loopback HTTP peer: the n-th GET gets ``sequence[n]`` (the last one repeated);
    yields its ``http://127.0.0.1:<port>`` base and the paths requested. Each
    connection closed; shutdown bounded."""
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            status, headers, body = sequence[min(len(requests), len(sequence)) - 1]
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@contextmanager
def closed_port() -> Iterator[int]:
    """A loopback port nothing listens on: bound, so that no other process takes it."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]

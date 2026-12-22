"""Bounded, root-safe testptp acquisition checks, with no external network."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from signal_support import terminal_signals

INSTALL = Path(__file__).resolve().parents[1] / "install.sh"
SOURCE_URL = "https://raw.githubusercontent.com/torvalds/linux/{}/tools/testing/selftests/ptp/testptp.c"
SOURCE = b"/* isolated test source */\nint main(void) { return 0; }\n"


@contextmanager
def responses(sequence):
    """Serve only loopback requests; close every connection and bound shutdown."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            status, headers, body = sequence[min(len(requests) - 1, len(sequence) - 1)]
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, str(value))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/testptp.c", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.fixture
def fetch(tmp_path):
    """Sourced isolated installer, command recorders and an existing helper."""
    script = tmp_path / "install.sh"
    shutil.copy2(INSTALL, script)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    target = tmp_path / "installed helper"
    target.mkdir()
    (target / "testptp").write_bytes(b"previous helper\n")
    (target / "testptp").chmod(0o751)
    work = tmp_path / "temporary downloads"
    work.mkdir()
    events = tmp_path / "events.jsonl"
    curl = shutil.which("curl")
    assert curl is not None, "real curl required for bounded loopback retry checks"
    stub = r'''import json, os, pathlib, subprocess, sys, time
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["EVENTS"], "a") as log:
    log.write(json.dumps([name, args]) + "\n")
if name == "curl":
    if os.environ.get("SIGNAL_DOWNLOAD"):
        os.kill(os.getppid(), int(os.environ["SIGNAL_DOWNLOAD"]))
    if os.environ.get("CTRL_C_DOWNLOAD"):
        # A terminal's Ctrl-C: SIGINT to the whole foreground group, which is the
        # test's own bash session (never pytest's), this download included: it
        # dies of it, as curl does. Still alive afterwards: SIGINT was ignored.
        if pathlib.Path(f"/proc/{os.getpgrp()}/comm").read_text().strip() != "bash":
            sys.exit(97)
        os.killpg(os.getpgrp(), 2)
        time.sleep(5)
        sys.exit(98)
    code = os.environ.get("CURL_EXIT")
    if code is not None:
        output = args[args.index("-o") + 1] if "-o" in args else args[args.index("--output") + 1]
        pathlib.Path(output).write_bytes(os.environ.get("CURL_BODY", "").encode())
        sys.stdout.write(os.environ.get("CURL_HTTP", "000"))
        sys.exit(int(code))
    url = os.environ["LOOPBACK"]
    args = [url if arg.startswith("https://raw.githubusercontent.com/") else arg for arg in args]
    # Preserve shipped retry settings in the log; bound only the test server's
    # long Retry-After case, so the default suite never waits 180 seconds.
    if os.environ.get("BOUND_RETRY"):
        for option in ("--retry-max-time", "--max-time"):
            if option in args:
                args[args.index(option) + 1] = "5"
    returncode = subprocess.run([os.environ["REAL_CURL"], *args], timeout=30).returncode
    # Curl 8.14.1 (Debian 13) exits 0 after printing error 22 when it gives up
    # retrying; emulate it on any curl, only where a test asks.
    if os.environ.get("EXIT_22_AS_0") and returncode == 22:
        returncode = 0
    sys.exit(returncode)
if name == "gcc":
    if os.environ.get("GCC_EXIT"):
        sys.exit(int(os.environ["GCC_EXIT"]))
    source = next(pathlib.Path(arg) for arg in args if arg.endswith(".c"))
    assert source.read_bytes() == b"/* isolated test source */\nint main(void) { return 0; }\n"
    # -c, -S or -E: gcc exits 0 too, what it writes is no program.
    built = b"no program\n" if {"-c", "-S", "-E"} & set(args) else b"new helper\n"
    pathlib.Path(args[args.index("-o") + 1]).write_bytes(built)
    sys.exit(0)
if name == "mktemp":
    stage = "download" if "-d" in args else "publication"
    if os.environ.get("MKTEMP_FAIL") == stage:
        sys.exit(45)
if os.environ.get("COMMAND_FAIL") == name:
    sys.exit(44)
if name == "mv" and os.environ.get("MV_EXIT"):
    sys.exit(int(os.environ["MV_EXIT"]))
sys.exit(subprocess.run(["/usr/bin/" + name, *args], timeout=5).returncode)
'''
    for name in ("curl", "gcc", "mv", "install", "cp", "chmod", "mkdir", "mktemp"):
        path = bin_dir / name
        path.write_text(f"#!{sys.executable}\n{stub}")
        path.chmod(0o755)

    def run(*, server=None, ref=None, **environment):
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "EVENTS": str(events),
               "REAL_CURL": curl, "TMPDIR": str(work), **environment}
        if server:
            env["LOOPBACK"] = server
        if ref is not None:
            env["TESTPTP_REF"] = ref
        body = "\n".join([
            f"source {shlex.quote(str(script))}",
            f"TESTPTP_DIR={shlex.quote(str(target))}",
            # The helper must preserve both the caller's directory and EXIT trap.
            f"trap 'printf caller-cleanup >> {shlex.quote(str(tmp_path / 'caller-trap'))}' EXIT",
            'before="$PWD"',
            'rc=0; install_testptp || rc=$?',
            '[ "$PWD" = "$before" ] || exit 91',
            f'[ ! -e {shlex.quote(str(tmp_path / "caller-trap"))} ] || exit 92',
            'exit "$rc"',
        ])
        # As a user's shell starts it: the signal tests' SIGINT must reach the
        # traps even when the test runner ignores it (signal_support.py). Its own
        # session: a Ctrl-C to its group reaches it, never pytest.
        result = subprocess.run(["bash", "-c", body], cwd=tmp_path, env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=45, preexec_fn=terminal_signals,
                                start_new_session=True)
        calls = [json.loads(line) for line in events.read_text().splitlines()] if events.exists() else []
        assert (tmp_path / "caller-trap").read_text() == "caller-cleanup"
        assert list(work.iterdir()) == [], "download temporaries survived helper exit"
        assert sorted(path.name for path in target.iterdir()) == ["testptp"]
        return result, calls, target / "testptp"

    return run


def curl_args(calls):
    return next(args for name, args in calls if name == "curl")


def assert_policy(args):
    for option, value in (("--retry", "3"), ("--connect-timeout", "10"),
                          ("--max-time", "60"), ("--retry-max-time", "180")):
        assert args[args.index(option) + 1] == value
    assert "--fail" in args or "-f" in args or "--fail-with-body" in args
    assert "--retry-all-errors" not in args
    assert "--retry-delay" not in args, "curl must honor the server's Retry-After"


def assert_failure(result, calls, target, *, status, code, ref="master"):
    assert result.returncode != 0, result.stdout + result.stderr
    assert target.read_bytes() == b"previous helper\n"
    assert target.stat().st_mode & 0o777 == 0o751
    assert not any(name == "gcc" for name, _ in calls)
    text = result.stdout + result.stderr
    assert SOURCE_URL.format(ref) in text
    assert ref in text
    assert re.search(rf"curl exit(?: code)?[ :=]+{code}\b", text), text
    assert status in text
    assert_policy(curl_args(calls))


@pytest.mark.parametrize("ref", [None, "v6.1", "maintainer/test-ref"])
def test_success_preserves_reference_and_replaces_only_after_compilation(fetch, ref):
    with responses([(200, {}, SOURCE)]) as (url, requests):
        result, calls, target = fetch(server=url, ref=ref)
    assert result.returncode == 0, result.stdout + result.stderr
    assert requests == ["/testptp.c"]
    assert SOURCE_URL.format(ref or "master") in curl_args(calls)
    assert_policy(curl_args(calls))
    assert target.read_bytes() == b"new helper\n"
    assert target.stat().st_mode & 0o777 == 0o755
    names = [name for name, _ in calls]
    assert names.index("curl") < names.index("gcc") < names.index("mv")
    rename = next(args for name, args in calls if name == "mv")
    assert Path(rename[-2]).parent == target.parent
    assert Path(rename[-1]) == target


@pytest.mark.parametrize("status", [429, 503])
def test_real_curl_recovers_from_transient_http_failure(fetch, status):
    with responses([(status, {"Retry-After": "0"}, b"temporarily unavailable"),
                    (200, {}, SOURCE)]) as (url, requests):
        result, calls, target = fetch(server=url)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(requests) == 2
    assert target.read_bytes() == b"new helper\n"
    assert_policy(curl_args(calls))


def test_real_curl_exhausts_three_retries_and_preserves_helper(fetch):
    with responses([(503, {"Retry-After": "0"}, b"busy")]) as (url, requests):
        result, calls, target = fetch(server=url)
    assert requests == ["/testptp.c"] * 4
    assert_failure(result, calls, target, status="503", code=22)
    diagnostic, = [line for line in result.stderr.splitlines()
                   if line.startswith("[ERROR] testptp ")]
    assert diagnostic.startswith(
        "[ERROR] testptp transient download failure; retry count or time budget exhausted (")


TRANSIENT = "[ERROR] testptp transient download failure; retry count or time budget exhausted ("
NOT_2XX = "[ERROR] testptp download failure: expected final HTTP 2xx ("


def only_diagnostic(result):
    diagnostic, = [line for line in result.stderr.splitlines()
                   if line.startswith("[ERROR] testptp ")]
    return diagnostic


def assert_diagnostic_names(diagnostic, *, ref, http, code):
    """The ERROR line itself, not the INFO line before it, names every fact."""
    assert f"ref: {ref}," in diagnostic, diagnostic
    assert f"URL: {SOURCE_URL.format(ref)}," in diagnostic, diagnostic
    assert f"HTTP: {http}," in diagnostic, diagnostic
    assert f"curl exit: {code})" in diagnostic, diagnostic


def test_long_retry_after_is_bounded_without_ignoring_server_policy(fetch, tmp_path):
    with responses([(503, {"Retry-After": "3600"}, b"busy")]) as (url, requests):
        result, calls, target = fetch(server=url, BOUND_RETRY="1")
        assert requests == ["/testptp.c"]
        # curl versions differ on the exit code once they give up retrying a
        # Retry-After beyond the budget (22 on some, 0 on others): ask the same
        # real curl the same request, as the stub forwarded it.
        probe = [url if arg.startswith("https://raw.githubusercontent.com/") else arg
                 for arg in curl_args(calls)]
        for option in ("--retry-max-time", "--max-time"):
            probe[probe.index(option) + 1] = "5"
        probe[probe.index("--output") + 1] = str(tmp_path / "probe.c")
        expected = subprocess.run([shutil.which("curl"), *probe], capture_output=True,
                                  text=True, timeout=30)
        assert requests == ["/testptp.c"] * 2, "the probe must be one request too"
    assert expected.stdout == "503", expected.stdout + expected.stderr
    # The two known behaviors (curl 8.5.0: 22, curl 8.14.1: 0); anything else
    # means the probe failed on its own (bad option, timeout), not on the 503.
    assert expected.returncode in (0, 22), expected.stderr
    assert_failure(result, calls, target, status="503", code=expected.returncode)
    diagnostic = only_diagnostic(result)
    assert diagnostic.startswith(TRANSIENT), result.stderr
    assert_diagnostic_names(diagnostic, ref="master", http="503", code=expected.returncode)


def test_real_curl_giving_up_with_exit_0_is_still_transient(fetch):
    """Curl 8.14's exit 0 after error 22 on a real 503 response, on any curl."""
    with responses([(503, {"Retry-After": "3600"}, b"busy")]) as (url, requests):
        result, calls, target = fetch(server=url, BOUND_RETRY="1", EXIT_22_AS_0="1")
    assert requests == ["/testptp.c"]
    assert_failure(result, calls, target, status="503", code=0)
    diagnostic = only_diagnostic(result)
    assert diagnostic.startswith(TRANSIENT), diagnostic
    assert_diagnostic_names(diagnostic, ref="master", http="503", code=0)


def test_permanent_http_error_is_not_retried(fetch):
    with responses([(404, {}, b"not C source")]) as (url, requests):
        result, calls, target = fetch(server=url)
    assert requests == ["/testptp.c"]
    assert_failure(result, calls, target, status="404", code=22)
    assert "exhaust" not in (result.stdout + result.stderr).lower()


@pytest.mark.parametrize("code", [6, 7, 28, 35, 60])
def test_transport_failure_is_diagnosed_before_compiler(fetch, code):
    result, calls, target = fetch(CURL_EXIT=str(code), CURL_HTTP="000", CURL_BODY="partial")
    assert_failure(result, calls, target, status="no HTTP response", code=code)


@pytest.mark.parametrize(("status", "body", "code"), [
    ("302", "redirect without Location", 0), ("204", "", 0),
    ("200", "", 0), ("200", "partial", 18), ("503", "partial", 22),
])
def test_non_2xx_empty_and_partial_downloads_never_reach_gcc(fetch, status, body, code):
    result, calls, target = fetch(CURL_EXIT=str(code), CURL_HTTP=status, CURL_BODY=body)
    assert_failure(result, calls, target, status=status, code=code)


@pytest.mark.parametrize("failure", [{"GCC_EXIT": "42"}, {"MV_EXIT": "43"},
                                    {"COMMAND_FAIL": "cp"}, {"COMMAND_FAIL": "chmod"}])
def test_build_or_replacement_failure_retains_previous_helper(fetch, failure):
    with responses([(200, {}, SOURCE)]) as (url, _):
        result, calls, target = fetch(server=url, **failure)
    assert result.returncode != 0
    assert target.read_bytes() == b"previous helper\n"
    assert target.stat().st_mode & 0o777 == 0o751
    assert any(name == "gcc" for name, _ in calls)
    if "GCC_EXIT" in failure:
        assert "compil" in (result.stdout + result.stderr).lower()
        assert not any(name == "mv" for name, _ in calls)


@pytest.mark.parametrize("failure", [{"MKTEMP_FAIL": "download"},
                                    {"MKTEMP_FAIL": "publication"},
                                    {"COMMAND_FAIL": "mkdir"}])
def test_staging_failure_cleans_temporaries_and_preserves_helper(fetch, failure):
    """Refusing either staging directory must never truncate the old helper."""
    with responses([(200, {}, SOURCE)]) as (url, requests):
        result, calls, target = fetch(server=url, **failure)
    assert result.returncode != 0
    assert target.read_bytes() == b"previous helper\n"
    assert target.stat().st_mode & 0o777 == 0o751
    assert not any(name == "mv" for name, _ in calls)
    assert requests == ([] if failure.get("MKTEMP_FAIL") == "download" else ["/testptp.c"])


def test_redirect_is_followed_and_only_final_success_is_compiled(fetch):
    with responses([(302, {"Location": "/final.c"}, b"redirect body, not C"),
                    (200, {}, SOURCE)]) as (url, requests):
        result, calls, target = fetch(server=url)
    assert result.returncode == 0, result.stdout + result.stderr
    assert requests == ["/testptp.c", "/final.c"]
    assert target.read_bytes() == b"new helper\n"
    assert [name for name, _ in calls].count("gcc") == 1


@pytest.mark.parametrize("status", ["199", "201", "299", "300"])
def test_final_http_status_checks_entire_2xx_range(fetch, status):
    result, calls, target = fetch(CURL_EXIT="0", CURL_HTTP=status, CURL_BODY=SOURCE.decode())
    if status in ("201", "299"):
        assert result.returncode == 0, result.stdout + result.stderr
        assert target.read_bytes() == b"new helper\n"
        assert [name for name, _ in calls].count("gcc") == 1
    else:
        assert_failure(result, calls, target, status=status, code=0)


TRANSIENT_STATUSES = ["408", "429", "500", "502", "503", "504"]


@pytest.mark.parametrize("code", ["0", "22"])
@pytest.mark.parametrize("status", TRANSIENT_STATUSES)
def test_transient_final_status_is_transient_whatever_curl_exit(fetch, status, code):
    """Some curl versions exit 0 after a --fail error they stop retrying."""
    ref = "maintainer/transient-check"
    result, calls, target = fetch(ref=ref, CURL_EXIT=code, CURL_HTTP=status,
                                 CURL_BODY=SOURCE.decode())
    assert_failure(result, calls, target, status=status, code=code, ref=ref)
    diagnostic = only_diagnostic(result)
    assert diagnostic.startswith(TRANSIENT), diagnostic
    assert f"HTTP: {status}," in diagnostic
    assert f"curl exit: {code})" in diagnostic
    assert_diagnostic_names(diagnostic, ref=ref, http=status, code=code)


# Neighbors of the six transient statuses (407/409, 501/505) and other classes.
@pytest.mark.parametrize("status", ["301", "400", "403", "404", "407", "409", "501", "505",
                                    "522"])
def test_other_non_2xx_with_curl_exit_0_is_a_plain_download_failure(fetch, status):
    ref = "v6.1"
    result, calls, target = fetch(ref=ref, CURL_EXIT="0", CURL_HTTP=status,
                                 CURL_BODY=SOURCE.decode())
    assert_failure(result, calls, target, status=status, code=0, ref=ref)
    diagnostic = only_diagnostic(result)
    assert diagnostic.startswith(NOT_2XX), diagnostic
    assert f"HTTP: {status}," in diagnostic
    assert "curl exit: 0)" in diagnostic
    assert "exhaust" not in (result.stdout + result.stderr).lower()
    assert_diagnostic_names(diagnostic, ref=ref, http=status, code=0)


@pytest.mark.parametrize("written", ["000", ""])
def test_curl_exit_0_without_http_response_is_not_transient(fetch, written):
    """No final status at all is a non-2xx, never a retry exhaustion."""
    ref = "v6.1"
    result, calls, target = fetch(ref=ref, CURL_EXIT="0", CURL_HTTP=written,
                                 CURL_BODY=SOURCE.decode())
    assert_failure(result, calls, target, status="no HTTP response", code=0, ref=ref)
    diagnostic = only_diagnostic(result)
    assert diagnostic.startswith(NOT_2XX), diagnostic
    assert "exhaust" not in (result.stdout + result.stderr).lower()
    assert_diagnostic_names(diagnostic, ref=ref, http="no HTTP response", code=0)


def test_curl_exit_0_with_200_and_body_still_installs(fetch):
    result, calls, target = fetch(CURL_EXIT="0", CURL_HTTP="200", CURL_BODY=SOURCE.decode())
    assert result.returncode == 0, result.stdout + result.stderr
    assert target.read_bytes() == b"new helper\n"
    assert target.stat().st_mode & 0o777 == 0o755
    assert [name for name, _ in calls].count("gcc") == 1
    assert "[ERROR]" not in result.stdout + result.stderr


@pytest.mark.parametrize(("signum", "exit_code"), [(2, 130), (15, 143)])
def test_signal_during_download_cleans_up_and_preserves_callers_trap(fetch, signum, exit_code):
    result, calls, target = fetch(CURL_EXIT="0", CURL_HTTP="200", CURL_BODY=SOURCE.decode(),
                                 SIGNAL_DOWNLOAD=str(signum))
    assert result.returncode == exit_code, result.stdout + result.stderr
    assert target.read_bytes() == b"previous helper\n"
    assert target.stat().st_mode & 0o777 == 0o751
    assert not any(name in ("gcc", "mv") for name, _ in calls)


def test_ctrl_c_during_download_exits_130_to_the_caller(fetch):
    # A real Ctrl-C reaches the caller, the helper and its download alike, and
    # the download dies of it. The helper still exits 130, and its caller gets
    # that status: without the helper's own SIGINT trap, bash's Ctrl-C rule
    # (a child dead of SIGINT) would end the caller too, before its next line.
    result, calls, target = fetch(CTRL_C_DOWNLOAD="1")
    assert result.returncode == 130, result.stdout + result.stderr
    assert target.read_bytes() == b"previous helper\n"
    assert target.stat().st_mode & 0o777 == 0o751
    assert [name for name, _ in calls].count("curl") == 1
    assert not any(name in ("gcc", "mv") for name, _ in calls)


@pytest.mark.parametrize("status", ["522", "524"])
def test_client_dependent_http_errors_do_not_claim_retry_exhaustion(fetch, status):
    """Clients differ on retrying these statuses; diagnostics must not invent retries."""
    ref = "maintainer/exhaustion-check"
    result, calls, target = fetch(ref=ref, CURL_EXIT="22", CURL_HTTP=status,
                                 CURL_BODY="upstream error")
    assert_failure(result, calls, target, status=status, code=22, ref=ref)
    diagnostic, = [line for line in result.stderr.splitlines()
                   if line.startswith("[ERROR] testptp ")]
    assert diagnostic.split(" (ref:", 1)[0] == "[ERROR] testptp download failure"

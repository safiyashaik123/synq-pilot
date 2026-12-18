"""How the container starts and stops: the Dockerfile's own CMD is run for real and sent SIGTERM,
the signal a hosting platform sends first. (POSIX only: Windows has no SIGTERM for a child process.)"""
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from tests.test_container_config import arguments

ROOT = Path(__file__).resolve().parent.parent
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM handling is POSIX-specific")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cmd_argv(graceful=None):
    (cmd,) = arguments("CMD")
    argv = json.loads(cmd)
    if graceful is not None:
        argv[2] = re.sub(r"--timeout-graceful-shutdown \d+", "--timeout-graceful-shutdown %d" % graceful, argv[2])
    return argv


def test_the_dockerfile_bounds_the_graceful_shutdown():
    command = cmd_argv()[2]
    assert command.startswith("exec uvicorn app.main:app") and "--host 0.0.0.0" in command and "${PORT:-8000}" in command
    assert re.search(r"--timeout-graceful-shutdown 20\b", command)
    assert 5 <= int(re.search(r"--timeout-graceful-shutdown (\d+)", command).group(1)) <= 30   # under a platform's kill timer


def start(db_url, graceful=None):
    port = free_port()
    bin_dir = str(Path(sys.executable).parent)
    env = {"PATH": bin_dir + os.pathsep + os.environ["PATH"], "PORT": str(port), "DATABASE_URL": db_url,
           "SYNQ_ENV_FILE": str(ROOT / "no-such.env"), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.Popen(cmd_argv(graceful), cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    base = "http://127.0.0.1:%d" % port
    for _ in range(200):
        try:
            if httpx.get(base + "/health", timeout=1).status_code == 200:
                return proc, port, base
        except httpx.TransportError:
            time.sleep(0.1)
    proc.kill()
    pytest.fail("the server did not come up:\n" + proc.communicate()[0])


@posix_only
def test_sigterm_stops_an_idle_server_quickly_cleanly_and_with_exit_code_0(db_url):
    proc, port, base = start(db_url)
    assert httpx.get(base + "/ready").json() == {"status": "ready"}        # the pool really holds a connection
    started = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    output, _ = proc.communicate(timeout=30)
    # uvicorn finishes its shutdown and then re-raises the signal, so the status is 0 or "killed by SIGTERM" (-15)
    assert proc.returncode in (0, -signal.SIGTERM) and time.monotonic() - started < 10
    assert "Application shutdown complete" in output and "Finished server process" in output
    assert "Traceback" not in output and "Logging error" not in output
    assert "postgresql://" not in output and db_url not in output


@posix_only
def test_the_signal_reaches_uvicorn_because_exec_replaces_the_shell(db_url):
    if not Path("/proc").exists():
        pytest.skip("needs /proc")
    proc, port, base = start(db_url)
    try:
        cmdline = Path("/proc/%d/cmdline" % proc.pid).read_bytes().split(b"\0")
        assert b"uvicorn" in b" ".join(cmdline) and b"sh" != Path(cmdline[0].decode()).name.encode()
    finally:
        proc.terminate()
        proc.communicate(timeout=30)


@posix_only
def test_a_request_that_never_finishes_cannot_block_shutdown_beyond_the_limit(db_url, clean_db, tokens):
    """A client that sends the headers of a POST and then stalls. Without a limit uvicorn would wait for it forever.
    (The test shortens the Dockerfile's 20 seconds to 2; the Dockerfile test above pins the real value.)"""
    proc, port, base = start(db_url, graceful=2)
    stalled = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        stalled.sendall(("POST /events HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\n"
                         "Content-Type: application/json\r\nContent-Length: 5000\r\n\r\n{\"event_id\":" % tokens["alder_feed"]).encode())
        time.sleep(0.5)
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=30)
        elapsed = time.monotonic() - started
    finally:
        stalled.close()
        if proc.poll() is None:
            proc.kill()
    assert elapsed < 10, "shutdown took %.1fs" % elapsed
    assert "Finished server process" in output and "Logging error" not in output
    assert tokens["alder_feed"] not in output


@posix_only
def test_stopping_the_server_leaves_the_database_consistent(db_url, clean_db, tokens):
    """An event posted just before the stop is either fully stored or not at all, and shows up exactly once."""
    proc, port, base = start(db_url)
    event = {"event_id": "stop-1", "document_id": "stop-doc", "revision": 1, "operation": "upsert",
             "supplier": "Kite Bearings", "visibility": "operations", "excerpt": "Payment terms: net 30 days."}
    posted = httpx.post(base + "/events", json=event, headers={"Authorization": "Bearer " + tokens["alder_feed"]})
    assert posted.status_code == 201
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=30)
    import psycopg
    with psycopg.connect(db_url, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM events WHERE event_id = 'stop-1'").fetchone()[0] == 1
        assert conn.execute("SELECT current_revision FROM documents WHERE document_id = 'stop-doc'").fetchone()[0] == 1


@posix_only
def test_every_access_log_line_is_written_without_a_logging_error_and_secrets_are_cleaned(db_url, clean_db, tokens):
    """Regression: the redaction filter used to empty the log record's arguments, which made uvicorn's own
    access-log formatter fail ("--- Logging error ---") for EVERY request."""
    proc, port, base = start(db_url)
    try:
        httpx.get(base + "/health")
        httpx.get(base + "/ready")
        httpx.post(base + "/answers", json={"supplier": "x", "question": "What are the payment terms?"}, headers={"Authorization": "Bearer " + tokens["alder_finance_reader"]})
        httpx.get(base + "/nope?token=synq_ABCDEFGHIJKLMNOPQRSTUVWX")     # a secret-shaped value in the request line
    finally:
        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=30)
    assert "Logging error" not in output and "Traceback" not in output and "ValueError" not in output
    assert output.count('"GET /health HTTP/1.1" 200') >= 1 and output.count('"POST /answers HTTP/1.1" 200') == 1
    assert "synq_ABCDEFGHIJKLMNOPQRSTUVWX" not in output and "[redacted-token]" in output and '404' in output
    assert tokens["alder_finance_reader"] not in output

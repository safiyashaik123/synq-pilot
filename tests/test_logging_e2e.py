"""End to end: start a REAL server whose database is unreachable, make real requests, and read
the server's REAL log output. The configured URL contains a planted fake password; it must
not appear anywhere in the logs or in the responses. No database is needed (that is the point)."""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
FAKE_PW = "FAKEPW-planted-7c1d9e"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def broken_database_server(tmp_path):
    dead_db_port, port = _free_port(), _free_port()  # nothing listens on dead_db_port
    env = {**os.environ,
           "SYNQ_ENV_FILE": str(tmp_path / "missing.env"), "PYTHONPATH": str(ROOT),
           "DATABASE_URL": "postgresql://appuser:%s@127.0.0.1:%d/nodb" % (FAKE_PW, dead_db_port),
           "POOL_TIMEOUT_SECONDS": "1"}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                             "--port", str(port)], cwd=ROOT, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    base = "http://127.0.0.1:%d" % port
    for _ in range(100):
        try:
            httpx.get(base + "/anything", timeout=1)
            break
        except httpx.TransportError:
            time.sleep(0.1)
    else:
        proc.kill()
        output, _ = proc.communicate(timeout=5)
        pytest.fail("the test server did not start.\nServer output:\n" + output)
    yield base, proc
    if proc.poll() is None:
        proc.terminate()


def test_unreachable_database_leaks_nothing_in_logs_or_responses(broken_database_server):
    base, proc = broken_database_server
    bodies = []
    for _ in range(2):
        response = httpx.post(base + "/events", json={}, headers={"Authorization": "Bearer synq_" + "x" * 40}, timeout=20)
        assert response.status_code == 503 and response.headers["retry-after"] == "1"
        assert response.json() == {"error": {"code": "database_unavailable", "message":
                                             "The service is temporarily unavailable. Retrying the same request is safe."}}
        bodies.append(response.text)
    time.sleep(0.5)
    proc.terminate()
    output, _ = proc.communicate(timeout=15)

    assert FAKE_PW not in output and not any(FAKE_PW in b for b in bodies)
    assert "postgresql://" not in output
    assert "synq_" + "x" * 40 not in output and "Bearer synq_" not in output
    assert 'connection to server at "[redacted]"' in output   # the pool DID log it, and it was scrubbed
    assert "database unavailable: PoolTimeout" in output       # our own line: class and code only
    assert "database: 127.0.0.1:" in output or "database: localhost:" in output  # start-up line shows the safe form

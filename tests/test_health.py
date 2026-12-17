"""GET /health (liveness) and GET /ready (readiness)."""
import time

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from migrate import apply_pending, load_migrations

FAKE_PW = "FAKEPW-health-3b7e"


def test_health_needs_no_token_and_returns_a_fixed_body(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["cache-control"] == "no-store"


def test_ready_needs_no_token_and_reads_the_database(client):
    response = client.get("/ready")
    assert response.status_code == 200 and response.json() == {"status": "ready"}
    assert response.headers["cache-control"] == "no-store"


def test_health_endpoints_accept_get_only(client):
    for path in ("/health", "/ready"):
        assert client.post(path, json={}).status_code == 405
        assert client.delete(path).status_code == 405


def test_every_other_endpoint_still_requires_a_token(client):
    assert client.post("/events", json={}).status_code == 401
    assert client.post("/answers", json={}).status_code == 401
    assert client.get("/docs").status_code == 404 and client.get("/openapi.json").status_code == 404


def test_health_bodies_contain_nothing_sensitive(client, tokens):
    text = client.get("/health").text + client.get("/ready").text
    assert set(text) <= set('{"status":"okready"}')  # only the two fixed words
    for token in tokens.values():
        assert token not in text


def test_ready_reflects_whether_the_database_is_migrated(db_url, fresh_database):
    """An empty database is reachable but NOT ready; after the migrations it is."""
    url = fresh_database()
    with TestClient(create_app(url), raise_server_exceptions=False) as client:
        assert client.get("/health").json() == {"status": "ok"}          # alive either way
        assert client.get("/ready").status_code == 503
        assert client.get("/ready").json() == {"status": "unavailable"}
        with psycopg.connect(url, autocommit=True) as conn:
            assert apply_pending(conn, load_migrations()) == 0
        assert client.get("/ready").json() == {"status": "ready"}


def test_unreachable_database_health_stays_up_and_ready_fails_fast_and_silently():
    url = "postgresql://appuser:%s@127.0.0.1:1/nodb" % FAKE_PW  # port 1: nothing listens
    with TestClient(create_app(url, pool_timeout=5), raise_server_exceptions=False) as client:
        assert client.get("/health").json() == {"status": "ok"}          # liveness ignores the database
        started = time.monotonic()
        response = client.get("/ready")
        elapsed = time.monotonic() - started
    assert response.status_code == 503 and response.json() == {"status": "unavailable"}
    assert elapsed < 4, "readiness waited for the whole pool timeout (%.1fs)" % elapsed  # 2s limit, not 5s
    assert FAKE_PW not in response.text and "127.0.0.1" not in response.text


def test_ready_failure_logs_only_the_error_class(caplog):
    url = "postgresql://appuser:%s@127.0.0.1:1/nodb" % FAKE_PW
    with caplog.at_level("WARNING", logger="synq.api"):
        with TestClient(create_app(url, pool_timeout=5), raise_server_exceptions=False) as client:
            client.get("/ready")
    messages = [r.getMessage() for r in caplog.records if r.name == "synq.api"]
    assert any(m.startswith("readiness check failed: PoolTimeout") for m in messages)
    assert not any(FAKE_PW in m or "127.0.0.1" in m for m in messages)

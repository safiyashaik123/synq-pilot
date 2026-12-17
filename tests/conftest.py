"""Shared test fixtures.

Everything marked 'integration' talks to a REAL PostgreSQL database named by
TEST_DATABASE_URL. That database is wiped and rebuilt at the start of a test session,
so it must be a throwaway database, never your dev database. Safety rails
(see check_test_database_safety in scripts/common.py):
  * its name must end in "_test"
  * it must not be the same database as DATABASE_URL or DATABASE_URL_DIRECT
    (a pooled and a direct URL of one Neon database count as the same), nor share their name
  * a remote host is refused unless ALLOW_REMOTE_TEST_DATABASE=1 is also set
Tests that do not request the database (tests/test_unit.py) run without any setup:
    python -m pytest -m "not integration"
"""
import os
import secrets
import socket
import threading
import time

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.main import create_app
from migrate import apply_pending, load_migrations
from scripts.common import ROSTER, ConfigError, check_test_database_safety, hash_token, load_env_file


def pytest_collection_modifyitems(items):
    for item in items:
        if "db_url" in item.fixturenames:
            item.add_marker(pytest.mark.integration)


def _database_name(url):
    return conninfo_to_dict(url).get("dbname", "")


def _ensure_database_exists(url, dbname):
    try:
        psycopg.connect(url, connect_timeout=5).close()
        return
    except psycopg.OperationalError as exc:
        if "does not exist" not in str(exc):
            raise
    with psycopg.connect(make_conninfo(url, dbname="postgres"), autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))


@pytest.fixture(scope="session")
def db_url():
    """A freshly migrated throwaway PostgreSQL database."""
    load_env_file()
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("TEST_DATABASE_URL is not set. Add it to .env (see .env.example); "
                    "it must point at a throwaway database whose name ends in _test.", pytrace=False)
    try:  # the suite WIPES this database, so be strict about what it is
        check_test_database_safety(
            url,
            {"DATABASE_URL": os.environ.get("DATABASE_URL"),
             "DATABASE_URL_DIRECT": os.environ.get("DATABASE_URL_DIRECT")},
            allow_remote=os.environ.get("ALLOW_REMOTE_TEST_DATABASE") == "1")
    except ConfigError as exc:
        pytest.fail("Refusing to run: %s" % exc, pytrace=False)
    name = _database_name(url)
    _ensure_database_exists(url, name)
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        assert apply_pending(conn, load_migrations()) == 0, "migrations failed on the test database"
    return url


@pytest.fixture(scope="session")
def tokens(db_url):
    """identity label -> plaintext token, for six credentials created just for this session.
    Only hashes go into the database, exactly as in production."""
    issued = {}
    with psycopg.connect(db_url, autocommit=True) as conn:
        companies = dict(conn.execute("SELECT slug, id FROM companies").fetchall())
        for slug, identity, role in ROSTER:
            token = "test_" + secrets.token_urlsafe(24)
            conn.execute(
                "INSERT INTO api_credentials (company_id, identity, role, key_hash) VALUES (%s, %s, %s, %s)",
                (companies[slug], identity, role, hash_token(token)))
            issued[identity] = token
    return issued


@pytest.fixture
def db(db_url):
    """A plain autocommit connection for looking at what is REALLY in the database."""
    with psycopg.connect(db_url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def clean_db(db_url):
    with psycopg.connect(db_url, autocommit=True) as conn:
        conn.execute("TRUNCATE events, documents RESTART IDENTITY")
    yield


@pytest.fixture(scope="session")
def session_client(db_url):
    # raise_server_exceptions=False: behave like a real HTTP client (see the 500 response)
    # instead of having the server's exception re-raised inside the test.
    with TestClient(create_app(db_url), raise_server_exceptions=False) as client:  # 'with' opens the pool
        yield client


@pytest.fixture
def client(session_client, clean_db, tokens):
    return session_client


@pytest.fixture
def extra_credential(db_url, tokens):
    """Factory: create an additional credential; removed again after the test."""
    created = []

    def make(company_slug, identity, role, revoked=False):
        token = "test_" + secrets.token_urlsafe(24)
        with psycopg.connect(db_url, autocommit=True) as conn:
            company_id = conn.execute("SELECT id FROM companies WHERE slug = %s", (company_slug,)).fetchone()[0]
            key_hash = hash_token(token)
            conn.execute(
                "INSERT INTO api_credentials (company_id, identity, role, key_hash, revoked_at) "
                "VALUES (%s, %s, %s, %s, CASE WHEN %s THEN now() END)",
                (company_id, identity, role, key_hash, revoked))
        created.append(key_hash)
        return token

    yield make
    with psycopg.connect(db_url, autocommit=True) as conn:
        for key_hash in created:
            conn.execute("DELETE FROM api_credentials WHERE key_hash = %s", (key_hash,))


@pytest.fixture
def fresh_database(db_url):
    """Factory for a brand-new EMPTY database on the same server (no tables, no migrations),
    dropped after the test. Skips the test if the database user may not create databases."""
    created = []
    admin_url = make_conninfo(db_url, dbname="postgres")

    def make():
        name = "synq_fresh_%s_test" % secrets.token_hex(4)
        try:
            with psycopg.connect(admin_url, autocommit=True) as admin:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        except psycopg.errors.InsufficientPrivilege:
            pytest.skip("this database user may not create databases")
        created.append(name)
        return make_conninfo(db_url, dbname=name)

    yield make
    with psycopg.connect(admin_url, autocommit=True) as admin:
        for name in created:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
def live_url(db_url):
    """A real uvicorn server on a real TCP port, for the concurrency tests: genuine HTTP,
    genuine threads, genuine PostgreSQL connections."""
    import uvicorn

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(db_url, pool_max_size=10), host="127.0.0.1",
                                           port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.1)
    else:
        pytest.fail("test server did not start")
    yield "http://127.0.0.1:%d" % port
    server.should_exit = True
    thread.join(timeout=10)

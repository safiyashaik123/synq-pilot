"""Database-URL safety checks: pooled/direct, SSL, local/remote, and the test-database guard.
No database needed."""
import pytest

from scripts.common import (ConfigError, check_not_pooled, check_remote_ssl, check_test_database_safety,
                            describe_url, get_direct_database_url, is_local_host, is_neon_host,
                            is_pooled_host, parse_url, target_key)

PW = "FAKEPW-9f8e7d6c"
POOLED = "ep-cool-darkness-123456-pooler.c-2.us-east-2.aws.neon.tech"
DIRECT = "ep-cool-darkness-123456.c-2.us-east-2.aws.neon.tech"


def neon(host, db="neondb", extra="sslmode=require&channel_binding=require"):
    return "postgresql://neondb_owner:%s@%s/%s?%s" % (PW, host, db, extra)


def local(db, port=5432):
    return "postgresql://postgres:%s@localhost:%d/%s" % (PW, port, db)


@pytest.mark.parametrize("host,expected", [("localhost", True), ("LOCALHOST", True), ("127.0.0.1", True),
                                           ("::1", True), ("", True), ("/var/run/postgresql", True),
                                           (DIRECT, False), ("db.example.com", False), ("10.0.0.5", False)])
def test_is_local_host(host, expected):
    assert is_local_host(host) is expected


@pytest.mark.parametrize("host,expected", [(POOLED, True), (DIRECT, False), ("db.example.com", False),
                                           ("pooler.example.com", False),   # '-pooler' must be in the FIRST label
                                           ("ep-x-pooler.region.aws.neon.tech", True)])
def test_is_pooled_host(host, expected):
    assert is_pooled_host(host) is expected


def test_is_neon_host():
    assert is_neon_host(DIRECT) and not is_neon_host("db.example.com")


def test_describe_url_shows_local_targets_in_full_but_never_a_remote_host_or_password():
    assert describe_url(local("synq_dev", 5433)) == "localhost:5433/synq_dev as postgres"
    pooled, direct = describe_url(neon(POOLED)), describe_url(neon(DIRECT))
    assert pooled == "remote host (pooled):5432/neondb as neondb_owner"
    assert direct == "remote host (direct):5432/neondb as neondb_owner"
    for shown in (pooled, direct):
        assert PW not in shown and "ep-" not in shown and "neon.tech" not in shown
    assert describe_url("not a url at all") == "(unparseable database URL)"


def test_check_not_pooled():
    check_not_pooled(parse_url(neon(DIRECT), "X"), "X")
    check_not_pooled(parse_url(local("d"), "X"), "X")
    with pytest.raises(ConfigError) as caught:
        check_not_pooled(parse_url(neon(POOLED), "DATABASE_URL_DIRECT"), "DATABASE_URL_DIRECT")
    message = str(caught.value)
    assert "pooled" in message and "DATABASE_URL_DIRECT" in message
    assert POOLED not in message and PW not in message


def test_check_remote_ssl_never_echoes_the_url():
    check_remote_ssl(parse_url(neon(DIRECT), "X"), "X")
    with pytest.raises(ConfigError) as caught:
        check_remote_ssl(parse_url(neon(DIRECT, extra="sslmode=prefer"), "X"), "X")
    assert PW not in str(caught.value) and DIRECT not in str(caught.value)


def test_parse_url_error_does_not_echo_the_input():
    with pytest.raises(ConfigError) as caught:
        parse_url("garbage %s" % PW, "DATABASE_URL")
    assert PW not in str(caught.value) and "DATABASE_URL" in str(caught.value)


# ------------------------------------------------------------------ same database?

def test_pooled_and_direct_urls_of_one_database_have_the_same_key():
    assert target_key(neon(POOLED)) == target_key(neon(DIRECT))
    assert target_key(neon(POOLED)) != target_key(neon(DIRECT, db="other"))
    assert target_key(neon(POOLED)) != target_key(neon("ep-other-999-pooler.c-2.us-east-2.aws.neon.tech"))


def test_local_spellings_have_the_same_key_but_ports_and_names_matter():
    assert target_key(local("a")) == target_key("postgresql://u@127.0.0.1:5432/a")
    assert target_key(local("a")) != target_key(local("a", 5433))
    assert target_key(local("a")) != target_key(local("b"))


# ------------------------------------------------------------------ the test-database guard

def refused(test_url, others, allow_remote=False):
    with pytest.raises(ConfigError) as caught:
        check_test_database_safety(test_url, others, allow_remote)
    message = str(caught.value)
    assert PW not in message and "neon.tech" not in message and "\n" not in message
    return message


def test_a_proper_throwaway_database_is_accepted():
    check_test_database_safety(local("synq_test"), {"DATABASE_URL": local("synq_dev"),
                                                   "DATABASE_URL_DIRECT": local("synq_dev"), "X": None})


def test_name_must_end_in_test():
    assert "ends in '_test'" in refused(local("synq_dev2"), {})
    assert "ends in '_test'" in refused(local("test_synq"), {})


def test_refuses_the_same_database_as_database_url():
    assert "DATABASE_URL" in refused(local("synq_test"), {"DATABASE_URL": local("synq_test")})


def test_refuses_the_same_database_as_database_url_direct():
    message = refused(local("synq_test"), {"DATABASE_URL": local("synq_dev"),
                                           "DATABASE_URL_DIRECT": local("synq_test")})
    assert "DATABASE_URL_DIRECT" in message


def test_refuses_the_pooled_twin_of_a_remote_database():
    message = refused(neon(DIRECT, db="app_test"), {"DATABASE_URL": neon(POOLED, db="app_test")}, allow_remote=True)
    assert "same database as DATABASE_URL" in message


def test_refuses_the_same_database_name_even_on_another_host():
    assert "same database name" in refused(local("shared_test"), {"DATABASE_URL": neon(POOLED, db="shared_test")})


def test_remote_test_database_needs_an_explicit_opt_in():
    url = neon(DIRECT, db="app_test")
    assert "ALLOW_REMOTE_TEST_DATABASE" in refused(url, {})
    check_test_database_safety(url, {"DATABASE_URL": neon(DIRECT, db="app")}, allow_remote=True)


def test_unparseable_test_url_is_refused_without_echo():
    refused("nonsense %s" % PW, {})


# ------------------------------------------------------------------ the DIRECT url used by scripts

@pytest.fixture
def direct_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SYNQ_ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.delenv("DATABASE_URL_DIRECT", raising=False)
    return monkeypatch


def test_direct_url_must_be_set(direct_env):
    with pytest.raises(SystemExit) as caught:
        get_direct_database_url()
    assert "DATABASE_URL_DIRECT is not set" in str(caught.value)


def test_direct_url_accepts_local_and_remote_direct(direct_env):
    direct_env.setenv("DATABASE_URL_DIRECT", local("synq_dev"))
    assert get_direct_database_url() == local("synq_dev")
    direct_env.setenv("DATABASE_URL_DIRECT", neon(DIRECT))
    assert get_direct_database_url() == neon(DIRECT)


def test_direct_url_refuses_a_pooled_connection(direct_env):
    direct_env.setenv("DATABASE_URL_DIRECT", neon(POOLED))
    with pytest.raises(SystemExit) as caught:
        get_direct_database_url()
    message = str(caught.value)
    assert "pooled" in message and PW not in message and POOLED not in message


def test_direct_url_refuses_a_remote_database_without_ssl(direct_env):
    direct_env.setenv("DATABASE_URL_DIRECT", neon(DIRECT, extra="connect_timeout=5"))
    with pytest.raises(SystemExit) as caught:
        get_direct_database_url()
    assert "sslmode=require" in str(caught.value) and PW not in str(caught.value)

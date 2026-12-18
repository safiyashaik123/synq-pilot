"""Stage 5: Neon-specific configuration and safety cases (all offline: nothing here connects to Neon;
hosts that must not resolve end in .invalid)."""
import os
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

import app.database as database
import app.main as main_module
from app.config import build_settings, load_settings
from scripts.common import (ConfigError, check_app_and_direct, clean_url, connect_timeout_kwargs, first_host,
                            is_neon_host, is_pooled_host, parse_url, redact_text, safe_text, target_fingerprint)

ROOT = Path(__file__).resolve().parent.parent
PW = "FAKEPW-st5-9f3a"
REGION = "ap-southeast-1.aws.neon.tech"
POOLED = "postgresql://neondb_owner:%s@ep-cool-sun-a1b2c3d4-pooler.%s/neondb?sslmode=require&channel_binding=require" % (PW, REGION)
DIRECT = "postgresql://neondb_owner:%s@ep-cool-sun-a1b2c3d4.%s/neondb?sslmode=require&channel_binding=require" % (PW, REGION)
OTHER_DB = DIRECT.replace("a1b2c3d4", "zzzzzzzz")
LOCAL = "postgresql://postgres:pw@localhost:5432/synq_dev"
LOCAL2 = "postgresql://postgres:pw@localhost:5432/synq_other"


def leak_free(text):
    return PW not in text and "ep-cool" not in text and "neon.tech" not in text and "a1b2c3d4" not in text


# ================================================================== Neon URL shapes

@pytest.mark.parametrize("url, pooled", [
    (POOLED, True), (DIRECT, False),
    (DIRECT.replace("postgresql://", "postgres://"), False),
    (POOLED.replace("&channel_binding=require", ""), True),
])
def test_neon_connection_strings_are_understood(url, pooled):
    info = parse_url(url, "X")
    host = first_host(info)
    assert is_neon_host(host) and is_pooled_host(host) is pooled
    assert info["sslmode"] == "require" and info["dbname"] == "neondb" and info["user"] == "neondb_owner"
    assert host.endswith("ap-southeast-1.aws.neon.tech")


@pytest.mark.parametrize("host, expected", [
    ("ep-cool-sun-a1b2c3d4-pooler.ap-southeast-1.aws.neon.tech", True),
    ("ep-cool-sun-a1b2c3d4.ap-southeast-1.aws.neon.tech", False),
    ("ep-pooler-sun-a1b2c3d4.ap-southeast-1.aws.neon.tech", False),   # the word inside a name is not the suffix
    ("ep-cool-pooler-sun.ap-southeast-1.aws.neon.tech", False),
    ("db-pooler.example.com", True),
    ("localhost", False),
])
def test_pooled_means_the_name_ends_in_pooler(host, expected):
    assert is_pooled_host(host) is expected


# ================================================================== pasted strings

@pytest.mark.parametrize("pasted", [
    "  %s  " % DIRECT, "%s\n" % DIRECT, "'%s'" % DIRECT, '"%s"' % DIRECT, " '%s' \n" % DIRECT, "\t%s\r\n" % DIRECT])
def test_whitespace_and_quotes_around_a_url_are_removed(pasted):
    assert clean_url(pasted) == DIRECT
    assert build_settings(pasted, allow_direct_neon=True).database_url == DIRECT


def test_a_trailing_newline_no_longer_looks_like_a_missing_ssl_setting():
    # before: sslmode became "require\n" and the message wrongly said "does not require SSL"
    assert build_settings(POOLED + "\n").database_url == POOLED


@pytest.mark.parametrize("pasted", ["psql '%s'" % DIRECT, "psql %s" % DIRECT, "DATABASE_URL=%s" % DIRECT, "not a url at all"])
def test_a_pasted_psql_command_gets_a_helpful_message_that_does_not_echo_it(pasted):
    with pytest.raises(ConfigError) as excinfo:
        build_settings(pasted)
    message = str(excinfo.value)
    assert "Paste only the URL" in message and "postgresql://" in message and "psql" in message
    assert leak_free(message) and "\n" not in message


# ================================================================== the app must use the pooled string

def test_a_direct_neon_string_is_refused_for_the_app_by_default():
    with pytest.raises(ConfigError) as excinfo:
        build_settings(DIRECT)
    message = str(excinfo.value)
    assert "POOLED" in message and "ALLOW_DIRECT_NEON=1" in message and "DATABASE_URL_DIRECT" in message
    assert leak_free(message) and "\n" not in message


def test_a_pooled_neon_string_is_accepted_for_the_app():
    assert build_settings(POOLED).database_url == POOLED


def test_the_direct_refusal_can_be_overridden_explicitly():
    assert build_settings(DIRECT, allow_direct_neon=True).database_url == DIRECT


def test_the_direct_rule_applies_to_neon_only():
    other = "postgresql://u:pw@db.example.com/app?sslmode=require"
    assert build_settings(other).database_url == other
    assert build_settings(LOCAL).database_url == LOCAL


def test_the_direct_refusal_does_not_replace_the_ssl_check():
    with pytest.raises(ConfigError, match="SSL"):
        build_settings(POOLED.split("?")[0], allow_direct_neon=True)


@pytest.fixture
def env(monkeypatch):
    """A private copy of the environment (restored afterwards), with the database variables removed."""
    clean = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SYSTEMROOT", "TEMP", "TMP")}
    clean["SYNQ_ENV_FILE"] = str(ROOT / "no-such.env")
    monkeypatch.setattr(os, "environ", clean)
    return clean


@pytest.mark.parametrize("value, allowed", [("1", True), (" 1 ", True), ("0", False), ("", False), ("true", False), ("yes", False)])
def test_only_allow_direct_neon_equal_to_1_overrides(env, value, allowed):
    env["DATABASE_URL"] = DIRECT
    env["ALLOW_DIRECT_NEON"] = value
    if allowed:
        assert load_settings().database_url == DIRECT
    else:
        with pytest.raises(ConfigError, match="ALLOW_DIRECT_NEON"):
            load_settings()


def test_start_up_with_a_direct_neon_string_ends_with_one_clear_line(env):
    env["DATABASE_URL"] = DIRECT
    with pytest.raises(SystemExit) as excinfo:
        main_module.__getattr__("app")
    message = str(excinfo.value)
    assert message.startswith("Configuration error: DATABASE_URL is a direct Neon connection")
    assert leak_free(message) and "\n" not in message


def test_the_server_command_exits_with_that_line_and_no_traceback():
    environment = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SYSTEMROOT")}
    environment.update(DATABASE_URL=DIRECT, SYNQ_ENV_FILE=str(ROOT / "no-such.env"))
    done = subprocess.run([sys.executable, "-m", "uvicorn", "app.main:app", "--port", "1"], cwd=ROOT, env=environment,
                          capture_output=True, text=True, timeout=60)
    output = done.stdout + done.stderr
    assert done.returncode == 1 and "Configuration error: DATABASE_URL is a direct Neon connection" in output
    assert "Traceback" not in output and leak_free(output)


def test_a_deliberate_direct_connection_starts_and_logs_a_warning(monkeypatch, caplog):
    class FakePool:
        def close(self):
            pass
    monkeypatch.setattr(main_module, "open_pool", lambda settings: FakePool())
    from fastapi.testclient import TestClient
    with caplog.at_level("WARNING"):
        with TestClient(main_module.create_app(DIRECT, allow_direct_neon=True)) as client:
            assert client.get("/health").json() == {"status": "ok"}
    text = caplog.text
    assert "direct Neon connection" in text and "ALLOW_DIRECT_NEON=1" in text and leak_free(text)


def test_a_pooled_string_logs_no_direct_warning(monkeypatch, caplog):
    class FakePool:
        def close(self):
            pass
    monkeypatch.setattr(main_module, "open_pool", lambda settings: FakePool())
    from fastapi.testclient import TestClient
    with caplog.at_level("INFO"):
        with TestClient(main_module.create_app(POOLED)) as client:
            client.get("/health")
    assert "direct Neon" not in caplog.text and "remote host (pooled):5432/neondb as neondb_owner" in caplog.text
    assert leak_free(caplog.text)


# ================================================================== connect timeout

def test_a_connect_timeout_is_added_when_none_is_configured(env):
    assert connect_timeout_kwargs(POOLED) == {"connect_timeout": 10}
    assert connect_timeout_kwargs(LOCAL) == {"connect_timeout": 10}


@pytest.mark.parametrize("configured", ["3", "30", "0"])
def test_an_explicit_connect_timeout_in_the_url_is_kept(env, configured):
    assert connect_timeout_kwargs(POOLED + "&connect_timeout=" + configured) == {}


def test_the_libpq_environment_variable_is_kept_too(env):
    env["PGCONNECT_TIMEOUT"] = "25"
    assert connect_timeout_kwargs(POOLED) == {}


def test_an_unparseable_url_adds_nothing(env):
    assert connect_timeout_kwargs("not a url") == {}


class CapturingPool:
    created = []
    check_connection = staticmethod(lambda conn: None)   # app.database passes ConnectionPool.check_connection

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        CapturingPool.created.append(self)

    def open(self):
        pass


@pytest.mark.parametrize("url, expected", [(POOLED, {"connect_timeout": 10}), (POOLED + "&connect_timeout=4", {})])
def test_the_pool_connects_with_the_timeout_unless_the_url_sets_its_own(monkeypatch, env, url, expected):
    monkeypatch.setattr(database, "ConnectionPool", CapturingPool)
    CapturingPool.created.clear()
    database.open_pool(build_settings(url))
    kwargs = CapturingPool.created[0].kwargs["kwargs"]
    assert kwargs["autocommit"] is True and kwargs["prepare_threshold"] is None   # nothing else changed
    assert {k: v for k, v in kwargs.items() if k == "connect_timeout"} == expected


def test_a_real_connection_carries_the_timeout(db_url):
    kwargs = connect_timeout_kwargs(db_url)
    if not kwargs:
        pytest.skip("this environment configures its own connect timeout")
    with psycopg.connect(db_url, **kwargs) as conn:
        assert conn.info.get_parameters().get("connect_timeout") == "10"


def run_script_in_process(monkeypatch, env, script, args):
    """Run a script's main() with psycopg.connect replaced by a function that records its
    arguments and fails like an unreachable database. Returns (exit code, recorded kwargs)."""
    import importlib
    module = importlib.import_module(script)
    seen = []

    def fake_connect(*a, **kw):
        seen.append(kw)
        raise psycopg.OperationalError("connection failed")

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    monkeypatch.setattr(sys, "argv", [script + ".py", *args])
    return module.main(), seen


@pytest.mark.parametrize("script, args", [("migrate", []), ("seed_credentials", []), ("verify_stage1", [])])
def test_every_script_connects_with_the_timeout(monkeypatch, env, tmp_path, capsys, script, args):
    env["DATABASE_URL_DIRECT"] = LOCAL
    code, seen = run_script_in_process(monkeypatch, env, script, args)
    assert seen and all(kw.get("connect_timeout") == 10 and kw.get("autocommit") is True for kw in seen)
    assert code != 0


def test_every_script_keeps_an_explicit_timeout(monkeypatch, env, capsys):
    env["DATABASE_URL_DIRECT"] = LOCAL + "?connect_timeout=3"
    code, seen = run_script_in_process(monkeypatch, env, "migrate", [])
    assert seen and all("connect_timeout" not in kw for kw in seen)


# ================================================================== DATABASE_URL and DATABASE_URL_DIRECT must agree

@pytest.mark.parametrize("app, direct", [
    (POOLED, DIRECT),                    # the normal Neon pair: same database, two doors
    (None, DIRECT),                      # app URL not configured: not our business
    ("", DIRECT),
    (LOCAL, LOCAL),
    (LOCAL, LOCAL2),                     # two LOCAL databases may differ
    (LOCAL, "postgresql://postgres:pw@127.0.0.1:5432/synq_dev"),
])
def test_matching_or_unconfigured_urls_pass(app, direct):
    env_map = {} if app is None else {"DATABASE_URL": app}
    assert check_app_and_direct(direct, modifying=True, environ=env_map) == (False, "")


@pytest.mark.parametrize("app, direct", [
    (POOLED, OTHER_DB),                                     # another Neon endpoint
    (POOLED, DIRECT.replace("/neondb", "/otherdb")),        # another database on the same endpoint
    (LOCAL, DIRECT),                                        # stale local DATABASE_URL, Neon direct
    (POOLED, LOCAL),                                        # the other way round
])
def test_different_databases_stop_a_changing_script_with_a_safe_message(app, direct):
    stop, text = check_app_and_direct(direct, modifying=True, environ={"DATABASE_URL": app})
    assert stop is True and "DIFFERENT databases" in text and "Nothing was changed" in text
    assert "target id %s" % target_fingerprint(app) in text and "target id %s" % target_fingerprint(direct) in text
    assert "SYNQ_ENV_FILE" in text and leak_free(text) and "postgresql://" not in text


def test_a_read_only_script_only_gets_a_warning():
    stop, text = check_app_and_direct(DIRECT, modifying=False, environ={"DATABASE_URL": OTHER_DB})
    assert stop is False and text.startswith("Warning: DATABASE_URL and DATABASE_URL_DIRECT point at DIFFERENT")


def test_an_unusable_app_url_is_a_warning_not_a_block():
    stop, text = check_app_and_direct(DIRECT, modifying=True, environ={"DATABASE_URL": "psql 'broken'"})
    assert stop is False and "not a valid connection string" in text and "broken" not in text


def run_real(script, *args, direct=None, app=None):
    environment = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL_DIRECT", "DATABASE_URL", "TEST_DATABASE_URL")}
    environment["SYNQ_ENV_FILE"] = str(ROOT / "no-such.env")
    if direct:
        environment["DATABASE_URL_DIRECT"] = direct
    if app:
        environment["DATABASE_URL"] = app
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / script), *args], cwd=ROOT, env=environment,
                      capture_output=True, text=True, timeout=120, input="neondb\n")
    return done.returncode, done.stdout + done.stderr


def unreachable(url):
    return url.replace("neon.tech", "invalid")   # passes every check, then cannot connect


def test_migrate_refuses_when_the_two_urls_differ_and_never_connects():
    code, output = run_real("migrate.py", "--confirm-remote", direct=unreachable(DIRECT), app=unreachable(OTHER_DB.replace("DIRECT", "")))
    assert code == 2 and "DIFFERENT databases" in output and "Nothing was changed" in output
    assert "Could not connect" not in output and leak_free(output)


def test_migrate_goes_ahead_when_the_urls_are_the_pooled_and_direct_twins():
    code, output = run_real("migrate.py", "--confirm-remote", direct=unreachable(DIRECT), app=unreachable(POOLED))
    assert "DIFFERENT" not in output and code == 2 and "Could not connect" in output and leak_free(output)


def test_migrate_status_warns_but_continues_when_the_urls_differ():
    code, output = run_real("migrate.py", "--status", direct=unreachable(DIRECT), app=unreachable(OTHER_DB))
    assert "Warning: DATABASE_URL and DATABASE_URL_DIRECT point at DIFFERENT" in output and "Could not connect" in output
    assert leak_free(output)


def test_migrate_is_not_blocked_when_the_app_url_is_not_configured():
    code, output = run_real("migrate.py", "--confirm-remote", direct=unreachable(DIRECT))
    assert "DIFFERENT" not in output and "Could not connect" in output


def test_the_confirm_remote_flag_does_not_bypass_the_pair_check():
    code, output = run_real("migrate.py", "--confirm-remote", direct=unreachable(DIRECT), app=unreachable(OTHER_DB))
    assert code == 2 and "DIFFERENT databases" in output


def test_the_pair_check_comes_before_the_remote_confirmation_and_changes_nothing():
    code, output = run_real("migrate.py", direct=unreachable(DIRECT), app=unreachable(OTHER_DB))   # no --confirm-remote
    assert code == 2 and "DIFFERENT databases" in output and "Could not connect" not in output


def test_seed_refuses_when_the_two_urls_differ_and_writes_no_file(tmp_path):
    target = tmp_path / "creds.json"
    code, output = run_real("seed_credentials.py", "--output", str(target), "--confirm-remote",
                            direct=unreachable(DIRECT), app=unreachable(OTHER_DB))
    assert code == 2 and "DIFFERENT databases" in output and "Could not connect" not in output
    assert not target.exists() and leak_free(output)


def test_seed_goes_ahead_for_the_pooled_and_direct_twins(tmp_path):
    target = tmp_path / "creds.json"
    code, output = run_real("seed_credentials.py", "--output", str(target), "--confirm-remote",
                            direct=unreachable(DIRECT), app=unreachable(POOLED))
    assert "DIFFERENT" not in output and "Could not connect" in output and not target.exists()


def test_a_local_pair_with_two_different_databases_is_not_blocked(tmp_path):
    code, output = run_real("seed_credentials.py", "--output", str(tmp_path / "c.json"),
                            direct="postgresql://postgres@127.0.0.1:1/zz_one", app="postgresql://postgres@127.0.0.1:1/zz_two")
    assert "DIFFERENT" not in output and "Could not connect" in output


def test_verify_only_warns(tmp_path):
    code, output = run_real("verify_stage1.py", direct=unreachable(DIRECT), app=unreachable(OTHER_DB))
    assert "Warning: DATABASE_URL and DATABASE_URL_DIRECT point at DIFFERENT" in output and "Could not connect" in output


# ================================================================== redaction of Neon error text

NEON_ERRORS = [
    'connection failed: connection to server at "10.20.30.40", port 5432 failed: FATAL: password authentication failed for user "neondb_owner"',
    'could not translate host name "ep-cool-sun-a1b2c3d4-pooler.%s" to address: Name or service not known' % REGION,
    'connection failed: connection to server at "ep-cool-sun-a1b2c3d4-pooler.%s" (10.1.2.3), port 5432 failed: timeout expired' % REGION,
    "ERROR: endpoint ep-cool-sun-a1b2c3d4 is suspended, retry in a moment",
    "The endpoint ID ep-cool-sun-a1b2c3d4-pooler is not valid",
    "FATAL: Couldn't connect to compute node ep-cool-sun-a1b2c3d4",
    "failed with %s" % POOLED,
    "conninfo: host=ep-cool-sun-a1b2c3d4.%s password=%s sslmode=require" % (REGION, PW),
]


@pytest.mark.parametrize("message", NEON_ERRORS)
def test_realistic_neon_errors_lose_every_identifying_detail(message):
    cleaned = redact_text(message)
    assert PW not in cleaned and "a1b2c3d4" not in cleaned and "neon.tech" not in cleaned and "10." not in cleaned


def test_endpoint_ids_are_redacted_but_ordinary_words_are_not():
    text = "keep-alive; sleep-mode; step-by-step; deep-dive; ep-1 is short; ep-cool-sun-a1b2c3d4-pooler"
    cleaned = redact_text(text)
    assert cleaned == "keep-alive; sleep-mode; step-by-step; deep-dive; ep-1 is short; [redacted-endpoint]"


def test_a_real_connection_failure_text_is_clean_after_safe_text(env):
    env["DATABASE_URL"] = POOLED.replace("neon.tech", "invalid")
    url = env["DATABASE_URL"]
    with pytest.raises(psycopg.OperationalError) as excinfo:
        psycopg.connect(url, **connect_timeout_kwargs(url))
    cleaned = safe_text(excinfo.value)
    assert PW not in cleaned and "ep-cool" not in cleaned and "invalid" not in cleaned.replace("[redacted", "")


def test_api_responses_for_a_dead_pooled_database_are_fixed_and_clean(env):
    from fastapi.testclient import TestClient
    dead = POOLED.replace("neon.tech", "invalid")   # a Neon-shaped but unresolvable host
    with TestClient(main_module.create_app(dead, pool_timeout=0.5), raise_server_exceptions=False) as client:
        ready = client.get("/ready")
        answer = client.post("/answers", json={"supplier": "x"}, headers={"Authorization": "Bearer synq_x"})
        event = client.post("/events", json={}, headers={"Authorization": "Bearer synq_x"})
    assert ready.status_code == 503 and ready.json() == {"status": "unavailable"}
    for response in (answer, event):
        assert response.status_code == 503 and response.json()["error"]["code"] == "database_unavailable"
    for response in (ready, answer, event):
        assert leak_free(response.text) and "invalid" not in response.text and "pooler" not in response.text


# ================================================================== the redaction filter must not break other formatters

def test_the_filter_leaves_a_clean_record_completely_untouched():
    import logging
    from app.logging_config import RedactingFilter
    record = logging.LogRecord("uvicorn.access", logging.INFO, "f", 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/health", "1.1", 200), None)
    assert RedactingFilter(secrets=set()).filter(record) is True
    assert record.args == ("127.0.0.1:5000", "GET", "/health", "1.1", 200)       # still five values, still a number


def test_the_filter_cleans_each_access_log_argument_and_keeps_five_of_them():
    import logging
    from app.logging_config import RedactingFilter
    record = logging.LogRecord("uvicorn.access", logging.INFO, "f", 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/x?t=synq_ABCDEFGHIJKLMNOPQRSTUVWX", "1.1", 404), None)
    RedactingFilter(secrets=set()).filter(record)
    assert len(record.args) == 5 and record.args[4] == 404
    assert "synq_ABCDEF" not in record.getMessage() and "[redacted-token]" in record.getMessage()


def test_uvicorns_own_access_formatter_works_after_the_filter():
    import logging
    from uvicorn.logging import AccessFormatter
    from app.logging_config import RedactingFilter
    formatter = AccessFormatter('%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False)
    for path in ("/health", "/x?t=synq_ABCDEFGHIJKLMNOPQRSTUVWX"):
        record = logging.LogRecord("uvicorn.access", logging.INFO, "f", 1, '%s - "%s %s HTTP/%s" %d',
                                   ("127.0.0.1:5000", "GET", path, "1.1", 200), None)
        RedactingFilter(secrets=set()).filter(record)
        line = formatter.format(record)          # used to raise "not enough values to unpack"
        assert "GET" in line and "200" in line and "synq_ABCDEF" not in line


def test_other_records_are_still_cleaned_as_before():
    import logging
    from app.logging_config import RedactingFilter
    record = logging.LogRecord("psycopg.pool", logging.WARNING, "f", 1, "failed: %s", (POOLED,), None)
    RedactingFilter(secrets={PW}).filter(record)
    assert record.args == () and PW not in record.getMessage() and "neon.tech" not in record.getMessage()

"""Start-up configuration: bad settings must give ONE clear line, never a stack trace and
never the value that was wrong. No database needed."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import build_settings, load_settings
from app.main import create_app
from scripts.common import ConfigError

ROOT = Path(__file__).resolve().parent.parent
FAKE_PW = "FAKEPW-9f8e7d6c"
GOOD_URL = "postgresql://appuser:%s@127.0.0.1:5432/appdb" % FAKE_PW


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """No real .env and none of our settings leak into these tests."""
    monkeypatch.setenv("SYNQ_ENV_FILE", str(tmp_path / "does-not-exist.env"))
    for name in ("DATABASE_URL", "POOL_MAX_SIZE", "POOL_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)


def refused(call, *args):
    with pytest.raises(ConfigError) as caught:
        call(*args)
    message = str(caught.value)
    assert "\n" not in message          # one line
    assert FAKE_PW not in message       # never the value
    return message


def test_missing_database_url():
    assert "DATABASE_URL is not set" in refused(load_settings)


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_blank_database_url(value, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", value)
    assert "DATABASE_URL is not set" in refused(load_settings)


def test_malformed_database_url_is_reported_without_echoing_it(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "this is %s not a url" % FAKE_PW)
    assert "not a valid PostgreSQL connection string" in refused(load_settings)


@pytest.mark.parametrize("mode", ["", "&sslmode=disable", "&sslmode=prefer", "&sslmode=allow"])
def test_remote_database_must_require_ssl(mode):
    url = "postgresql://u:%s@db.example.com:5432/x?application_name=a%s" % (FAKE_PW, mode)
    message = refused(build_settings, url)
    assert "sslmode=require" in message and "db.example.com" not in message


@pytest.mark.parametrize("mode", ["require", "verify-ca", "verify-full"])
def test_remote_database_with_ssl_is_accepted(mode):
    assert build_settings("postgresql://u:pw@db.example.com/x?sslmode=%s" % mode).database_url


def test_local_database_does_not_need_ssl():
    assert build_settings(GOOD_URL).pool_max_size == 10


@pytest.mark.parametrize("value", ["abc", "0", "-1", "51", "1.5", "", "  ", "1e1", "١٢", "10 20"])
def test_bad_pool_size_is_one_clear_line(value, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", GOOD_URL)
    monkeypatch.setenv("POOL_MAX_SIZE", value)
    assert refused(load_settings) == "POOL_MAX_SIZE must be a whole number between 1 and 50."


@pytest.mark.parametrize("value,expected", [("1", 1), ("10", 10), ("50", 50), (" 7 ", 7)])
def test_good_pool_size(value, expected, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", GOOD_URL)
    monkeypatch.setenv("POOL_MAX_SIZE", value)
    assert load_settings().pool_max_size == expected


@pytest.mark.parametrize("value", ["abc", "0", "0.1", "61", "nan", "inf", "-1", ""])
def test_bad_pool_timeout_is_one_clear_line(value, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", GOOD_URL)
    monkeypatch.setenv("POOL_TIMEOUT_SECONDS", value)
    assert "POOL_TIMEOUT_SECONDS must be a number of seconds" in refused(load_settings)


@pytest.mark.parametrize("value,expected", [("0.5", 0.5), ("10", 10.0), ("60", 60.0)])
def test_good_pool_timeout(value, expected, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", GOOD_URL)
    monkeypatch.setenv("POOL_TIMEOUT_SECONDS", value)
    assert load_settings().pool_timeout == expected


def test_explicit_values_are_validated_too():
    refused(build_settings, GOOD_URL, 0)
    refused(build_settings, GOOD_URL, 10, 0)


def test_create_app_validates_immediately_but_importing_does_not_need_settings():
    refused(create_app)  # no DATABASE_URL: raises at creation, before any server starts


def _run(code_or_args, extra_env=None, remove=()):
    env = {k: v for k, v in os.environ.items() if k not in remove}
    env.update({"SYNQ_ENV_FILE": str(ROOT / "no-such.env"), "PYTHONPATH": str(ROOT)})
    env.update(extra_env or {})
    return subprocess.run([sys.executable] + code_or_args, cwd=ROOT, env=env, capture_output=True,
                          text=True, timeout=60)


def test_importing_the_module_needs_no_environment_variables():
    result = _run(["-c", "import app.main; print('imported')"],
                  remove=("DATABASE_URL", "POOL_MAX_SIZE", "DATABASE_URL_DIRECT"))
    assert result.returncode == 0 and "imported" in result.stdout


@pytest.mark.parametrize("env,expected", [
    ({}, "Configuration error: DATABASE_URL is not set"),
    ({"DATABASE_URL": GOOD_URL, "POOL_MAX_SIZE": "abc"},
     "Configuration error: POOL_MAX_SIZE must be a whole number between 1 and 50."),
    ({"DATABASE_URL": "postgresql://u:%s@db.example.com/x" % FAKE_PW},
     "Configuration error: DATABASE_URL points at a remote database but does not require SSL"),
])
def test_server_start_with_bad_configuration_prints_one_line_and_exits(env, expected):
    result = _run(["-m", "uvicorn", "app.main:app", "--port", "0"], env,
                  remove=("DATABASE_URL", "POOL_MAX_SIZE", "POOL_TIMEOUT_SECONDS"))
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert expected in output
    assert "Traceback" not in output
    assert FAKE_PW not in output and "db.example.com" not in output
    assert len([line for line in output.splitlines() if line.strip()]) == 1

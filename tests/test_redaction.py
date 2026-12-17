"""Log and message redaction. No database needed."""
import io
import logging

import pytest

from app.logging_config import RedactingFilter, configure_logging
from scripts.common import configured_secrets, redact_text

PW = "FAKEPW-9f8e7d6c"
NEON_HOST = "ep-cool-darkness-123456-pooler.c-2.us-east-2.aws.neon.tech"


def test_database_urls_are_removed():
    text = "failed: postgresql://neondb_owner:%s@%s/neondb?sslmode=require&channel_binding=require" % (PW, NEON_HOST)
    out = redact_text(text)
    assert PW not in out and NEON_HOST not in out and "neondb_owner" not in out
    assert "postgresql://[redacted]" in out
    assert "POSTGRES://u:p@h/d" not in redact_text("see POSTGRES://u:p@h/d now")  # case-insensitive


def test_libpq_connection_errors_lose_the_server_but_keep_the_reason():
    text = ('connection failed: connection to server at "%s" (10.1.2.3), port 5432 failed: '
            'FATAL:  password authentication failed for user "neondb_owner"' % NEON_HOST)
    out = redact_text(text)
    assert NEON_HOST not in out and "10.1.2.3" not in out
    assert 'connection to server at "[redacted]"' in out
    assert "port 5432 failed" in out and "password authentication failed" in out  # still debuggable


def test_bare_neon_host_names_are_removed_even_when_not_configured():
    assert "ep-" not in redact_text("resolving %s ..." % NEON_HOST)


@pytest.mark.parametrize("text", ["host=h user=u password=hunter2secret dbname=d",
                                  "host=h password='two words' dbname=d",
                                  'host=h PASSWORD="two words" dbname=d'])
def test_conninfo_style_passwords_are_removed(text):
    out = redact_text(text)
    assert "hunter2secret" not in out and "two words" not in out and "password=[redacted]" in out.lower()


def test_bearer_tokens_and_synq_tokens_are_removed():
    token = "synq_" + "A1b2C3d4" * 5
    out = redact_text("Authorization: Bearer %s and again %s" % (token, token))
    assert token not in out and "Bearer [redacted]" in out
    assert "synq_" not in redact_text("oops %s" % token)


def test_explicit_secrets_are_replaced_longest_first_and_short_ones_ignored():
    out = redact_text("value=abcdefgh and abcd and x", secrets=["abcd", "abcdefgh", "x"])
    assert out == "value=[redacted] and [redacted] and x"  # 'x' is too short to be replaced safely


def test_ordinary_log_text_is_unchanged():
    for text in ("unique-constraint race on attempt 2; re-running the transaction",
                 "database error: UniqueViolation sqlstate=23505",
                 "starting; database: localhost:5432/synq_dev as postgres; pool size: 10"):
        assert redact_text(text) == text


def test_configured_secrets_collects_decoded_and_encoded_passwords_and_remote_hosts(monkeypatch):
    for name in ("DATABASE_URL", "DATABASE_URL_DIRECT", "TEST_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p%%40ss%%3Aw0rd@%s/db?sslmode=require" % NEON_HOST)
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://postgres:localpw1234@localhost:5432/x_test")
    secrets = configured_secrets()
    assert {"p@ss:w0rd", "p%40ss%3Aw0rd", NEON_HOST, "localpw1234"} <= secrets
    assert "localhost" not in secrets  # local host names are not secret and are useful in logs
    assert "p@ss:w0rd" not in redact_text("leaked p@ss:w0rd and p%40ss%3Aw0rd", secrets)


def _logger_with_filter(secrets):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    handler.addFilter(RedactingFilter(secrets))
    logger = logging.getLogger("redaction-test-%d" % id(stream))
    logger.handlers, logger.propagate = [handler], False
    logger.setLevel(logging.DEBUG)
    return logger, stream


def test_filter_scrubs_messages_formatted_arguments_and_tracebacks():
    logger, stream = _logger_with_filter({PW})
    logger.error("pool said: %s", "could not connect to postgresql://u:%s@%s/db" % (PW, NEON_HOST))
    logger.warning("plain secret %s", PW)
    try:
        raise RuntimeError("boom with %s inside" % PW)
    except RuntimeError:
        logger.exception("request failed")
    out = stream.getvalue()
    assert PW not in out and NEON_HOST not in out
    assert "Traceback" in out and "RuntimeError" in out and "request failed" in out  # structure kept


def test_filter_survives_a_broken_format_string():
    logger, stream = _logger_with_filter(set())
    logger.error("needs two args: %s %s", "only-one")
    assert "needs two args" in stream.getvalue()


def test_configure_logging_attaches_the_filter_once_to_the_servers_handlers():
    server_logger = logging.getLogger("uvicorn.error")
    handler = logging.StreamHandler(io.StringIO())
    server_logger.addHandler(handler)
    root_level = logging.getLogger().level
    try:
        configure_logging()
        configure_logging()  # a second call must not stack up filters
        assert sum(isinstance(f, RedactingFilter) for f in handler.filters) == 1
        assert any(isinstance(f, RedactingFilter) for h in logging.getLogger().handlers for f in h.filters)
    finally:
        server_logger.removeHandler(handler)
        logging.getLogger().setLevel(root_level)
        for h in logging.getLogger().handlers:
            h.filters = [f for f in h.filters if not isinstance(f, RedactingFilter)]

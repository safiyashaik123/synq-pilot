"""Logging with a safety net: every log line is scrubbed before it is written.

Our own code never logs secrets. But libraries do log things we do not control: the
connection pool prints the database host when it cannot connect, and an exception
traceback can quote a connection string. RedactingFilter removes database URLs,
passwords, server host names and tokens from EVERY message and traceback, so that even
a surprising log line cannot leak them.
"""
import logging
import traceback

from scripts.common import configured_secrets, redact_text

LOG_FORMAT = "%(levelname)s:     %(name)s: %(message)s"
LOGGERS_WITH_OWN_HANDLERS = ("", "uvicorn", "uvicorn.error", "uvicorn.access")


class RedactingFilter(logging.Filter):
    def __init__(self, secrets=None):
        super().__init__()
        self._secrets = configured_secrets() if secrets is None else set(secrets)

    def filter(self, record):
        broken = False
        try:
            message = record.getMessage()
        except Exception:  # a broken format string must not break logging
            message, broken = str(record.msg), True
        cleaned = redact_text(message, self._secrets)
        if broken:
            record.msg, record.args = cleaned, ()   # log the raw text instead of failing
        elif cleaned != message:
            if record.name == "uvicorn.access" and isinstance(record.args, tuple):
                # uvicorn's access formatter unpicks FIVE arguments (client, method, path, version,
                # status), so the arguments must stay a tuple of the same length: clean each one.
                record.args = tuple(redact_text(a, self._secrets) if isinstance(a, str) else a for a in record.args)
            else:
                record.msg = cleaned
                record.args = ()
        # A message that needed no cleaning is left exactly as it is (msg and args untouched), so
        # every library's own formatter keeps working.
        if record.exc_info and not record.exc_text:
            text = "".join(traceback.format_exception(*record.exc_info)).rstrip()
            record.exc_text = redact_text(text, self._secrets)  # Formatter reuses exc_text
        elif record.exc_text:
            record.exc_text = redact_text(record.exc_text, self._secrets)
        return True


def configure_logging():
    """Call once at start-up, AFTER the settings (and .env) were loaded."""
    redactor = RedactingFilter()
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    for name in LOGGERS_WITH_OWN_HANDLERS:
        for handler in logging.getLogger(name).handlers:
            if not any(isinstance(f, RedactingFilter) for f in handler.filters):
                handler.addFilter(redactor)

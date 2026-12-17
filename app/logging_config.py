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
        if record.name == "uvicorn.access" and isinstance(record.args, tuple):
            # Uvicorn's AccessFormatter requires its original argument structure.
            # Redact string values without changing the tuple's shape or types.
            record.msg = redact_text(str(record.msg), self._secrets)
            record.args = tuple(
                redact_text(arg, self._secrets) if isinstance(arg, str) else arg
                for arg in record.args
            )
        else:
            try:
                message = record.getMessage()
            except Exception:
                message = str(record.msg)
            record.msg = redact_text(message, self._secrets)
            record.args = ()

        if record.exc_info and not record.exc_text:
            text = "".join(traceback.format_exception(*record.exc_info)).rstrip()
            record.exc_text = redact_text(text, self._secrets)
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

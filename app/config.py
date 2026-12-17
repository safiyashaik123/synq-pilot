"""Application settings, read once at start-up and validated.

Every problem becomes a ConfigError with ONE safe sentence (never the value that was wrong),
so a mistake in an environment variable gives a single readable line instead of a stack trace.
"""
import os
from dataclasses import dataclass

from scripts.common import (ConfigError, check_remote_ssl, load_env_file, parse_url)

DEFAULT_POOL_MAX_SIZE = 10
POOL_MAX_SIZE_LIMIT = 50       # far above what a free Neon/Render pilot can use
DEFAULT_POOL_TIMEOUT = 10.0    # seconds a request waits for a free database connection
POOL_TIMEOUT_LIMIT = 60.0


@dataclass(frozen=True)
class Settings:
    database_url: str
    pool_max_size: int
    pool_timeout: float


def _whole_number(name, raw, low, high):
    text = str(raw).strip()
    if not text.isascii() or not text.isdigit() or not low <= int(text) <= high:
        raise ConfigError("%s must be a whole number between %d and %d." % (name, low, high))
    return int(text)


def _seconds(name, raw, low, high):
    try:
        value = float(str(raw).strip())
    except ValueError:
        value = float("nan")
    if not low <= value <= high:  # also False for nan
        raise ConfigError("%s must be a number of seconds between %g and %g." % (name, low, high))
    return value


def build_settings(database_url, pool_max_size=None, pool_timeout=None):
    """Validate explicit values (used by the tests and by load_settings)."""
    if not (database_url or "").strip():
        raise ConfigError("DATABASE_URL is not set. Copy .env.example to .env and fill it in "
                          "(or set the DATABASE_URL environment variable).")
    check_remote_ssl(parse_url(database_url, "DATABASE_URL"), "DATABASE_URL")
    size = DEFAULT_POOL_MAX_SIZE if pool_max_size is None else pool_max_size
    timeout = DEFAULT_POOL_TIMEOUT if pool_timeout is None else pool_timeout
    return Settings(
        database_url=database_url,
        pool_max_size=_whole_number("POOL_MAX_SIZE", size, 1, POOL_MAX_SIZE_LIMIT),
        pool_timeout=_seconds("POOL_TIMEOUT_SECONDS", timeout, 0.5, POOL_TIMEOUT_LIMIT),
    )


def load_settings():
    """Read the settings from the environment (and the .env file, if there is one)."""
    load_env_file()
    return build_settings(
        os.environ.get("DATABASE_URL", ""),
        os.environ.get("POOL_MAX_SIZE"),
        os.environ.get("POOL_TIMEOUT_SECONDS"),
    )

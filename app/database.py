"""Database connection layer: one small connection pool, plain psycopg 3.

Why these settings:
  * autocommit=True  -> psycopg never opens a hidden transaction. Every transaction in
    this app is started explicitly with `with conn.transaction():` so you can see
    exactly where BEGIN and COMMIT happen.
  * prepare_threshold=None -> never use server-side prepared statements. PgBouncer in
    transaction mode (Neon's pooled endpoint) can hand a different server connection
    to each transaction, which breaks prepared statements.
  * check=ConnectionPool.check_connection -> a connection that went stale while idle
    (Neon suspends idle computes) is detected and replaced before it is handed out.
Migrations are NOT run here; scripts/migrate.py is the only thing that changes the schema.
"""
import logging
import os

from psycopg_pool import ConnectionPool

from scripts.common import load_env_file

log = logging.getLogger("synq.db")


def get_database_url():
    load_env_file()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set. Copy .env.example to .env and fill it in.")
    return url


def open_pool(database_url, max_size=None):
    if max_size is None:
        max_size = int(os.environ.get("POOL_MAX_SIZE", "10"))
    pool = ConnectionPool(
        conninfo=database_url,
        min_size=1,
        max_size=max_size,
        timeout=10,  # seconds a request waits for a free connection before we answer 503
        kwargs={"autocommit": True, "prepare_threshold": None},
        check=ConnectionPool.check_connection,
        open=False,
        name="synq-app",
    )
    pool.open()  # connects in the background; requests get a 503 until a connection exists
    return pool


def describe_db_error(exc):
    """What is safe to log about a database error: its class and SQLSTATE code.
    NOT str(exc): messages for check violations contain the whole failing row,
    which includes document excerpts."""
    return "%s sqlstate=%s" % (type(exc).__name__, getattr(exc, "sqlstate", None))

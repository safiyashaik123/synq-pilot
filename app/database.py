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
  * timeout -> how long a request waits for a free connection before we answer 503.
  * connect_timeout (10 s unless the URL or PGCONNECT_TIMEOUT sets one) -> a connection attempt
    that hangs (network trouble, a database that is waking up) gives up instead of waiting forever.
Migrations are NOT run here; scripts/migrate.py is the only thing that changes the schema.
"""
from psycopg_pool import ConnectionPool

from scripts.common import connect_timeout_kwargs


def open_pool(settings):
    pool = ConnectionPool(
        conninfo=settings.database_url,
        min_size=1,
        max_size=settings.pool_max_size,
        timeout=settings.pool_timeout,
        kwargs={"autocommit": True, "prepare_threshold": None, **connect_timeout_kwargs(settings.database_url)},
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

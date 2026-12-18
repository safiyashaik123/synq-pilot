"""Apply the numbered SQL files in migrations/ to the database.

    python scripts\\migrate.py            apply every pending migration
    python scripts\\migrate.py --status   show what is applied / pending (changes nothing)
    python scripts\\migrate.py --confirm-remote   needed to change a REMOTE database (for example Neon)

Rules this runner enforces:
  * Each migration runs in ITS OWN transaction, and the row in schema_migrations is
    written in that SAME transaction. So a migration is recorded as applied only if
    all of its SQL succeeded; if anything fails, both are rolled back.
  * A transaction-scoped advisory lock stops two runners from migrating at once.
  * A migration file that was edited after being applied is refused (checksum).
  * If DATABASE_URL (the app) is also set and points at a DIFFERENT database, it refuses to change
    anything (with --status it only warns).
  * Changing a REMOTE database needs --confirm-remote (the target is shown first; at a keyboard you
    also type the database name). --status never needs it, because it changes nothing.
  * It uses DATABASE_URL_DIRECT and REFUSES a pooled connection (host name containing
    '-pooler'), because Neon says migrations belong on the direct connection.
"""
import argparse
import hashlib
import re
import sys

import psycopg

from common import (MIGRATIONS_DIR, check_app_and_direct, connect_timeout_kwargs, describe_url,
                    get_direct_database_url, require_remote_confirmation, safe_text)

MIGRATION_LOCK_KEY = 7270001  # any constant; only the migration runner uses it
NAME_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")

BOOTSTRAP_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    text        PRIMARY KEY,
    filename   text        NOT NULL,
    checksum   text        NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


def load_migrations():
    """Read migrations/*.sql in order. Returns a list of dicts."""
    migrations = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        match = NAME_RE.match(path.name)
        if not match:
            raise SystemExit("Bad migration file name: %s (expected 0001_some_name.sql)" % path.name)
        sql = path.read_text(encoding="utf-8")
        # Normalise line endings first so Windows CRLF vs Git LF gives the same checksum.
        checksum = hashlib.sha256(sql.replace("\r\n", "\n").encode("utf-8")).hexdigest()
        migrations.append({"version": match.group(1), "filename": path.name, "sql": sql, "checksum": checksum})
    for index, migration in enumerate(migrations, start=1):
        if migration["version"] != "%04d" % index:
            raise SystemExit(
                "Migration numbers must be consecutive starting at 0001; "
                "found %s where %04d was expected." % (migration["filename"], index)
            )
    return migrations


def read_applied(conn, create_table):
    """Return {version: (filename, checksum)} of migrations already applied."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_KEY,))
        if create_table:
            conn.execute(BOOTSTRAP_SQL)
        elif conn.execute("SELECT to_regclass('schema_migrations')").fetchone()[0] is None:
            return {}
        rows = conn.execute("SELECT version, filename, checksum FROM schema_migrations").fetchall()
    return {version: (filename, checksum) for version, filename, checksum in rows}


def check_history(migrations, applied):
    by_version = {m["version"]: m for m in migrations}
    for version, (filename, checksum) in sorted(applied.items()):
        if version not in by_version:
            raise SystemExit("The database has migration %s that is not in the migrations folder." % filename)
        if by_version[version]["checksum"] != checksum:
            raise SystemExit(
                "Migration %s was changed after it was applied. Never edit an applied migration; "
                "add a new numbered file instead." % filename
            )


def apply_pending(conn, migrations):
    applied = read_applied(conn, create_table=True)
    check_history(migrations, applied)
    pending = [m for m in migrations if m["version"] not in applied]
    if not pending:
        print("Nothing to do: all %d migrations are already applied." % len(migrations))
        return 0
    done = 0
    for migration in pending:
        try:
            with conn.transaction():  # BEGIN ... COMMIT (or ROLLBACK if anything raises)
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_KEY,))
                already = conn.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = %s", (migration["version"],)
                ).fetchone()
                if already:  # another runner got there first
                    print("skipped %s (applied by another runner)" % migration["filename"])
                    continue
                conn.execute(migration["sql"])
                conn.execute(
                    "INSERT INTO schema_migrations (version, filename, checksum) VALUES (%s, %s, %s)",
                    (migration["version"], migration["filename"], migration["checksum"]),
                )
        except psycopg.Error as exc:
            reason = safe_text(exc.diag.message_primary or str(exc))
            print("FAILED  %s\n  reason: %s\n  The transaction was rolled back; "
                  "nothing from this migration was kept or recorded." % (migration["filename"], reason))
            return 1
        print("applied %s" % migration["filename"])
        done += 1
    print("Done: %d migration(s) applied." % done)
    return 0


def show_status(conn, migrations):
    applied = read_applied(conn, create_table=False)
    check_history(migrations, applied)
    for migration in migrations:
        state = "applied" if migration["version"] in applied else "PENDING"
        print("%-8s %s" % (state, migration["filename"]))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--status", action="store_true", help="show applied/pending migrations and change nothing")
    parser.add_argument("--confirm-remote", action="store_true",
                        help="allow changes to a REMOTE database (shows the target first)")
    args = parser.parse_args()

    url = get_direct_database_url()
    migrations = load_migrations()
    print("Database: %s" % describe_url(url))
    stop, note = check_app_and_direct(url, modifying=not args.status)
    if note:
        print(note)
    if stop:
        return 2
    if not args.status:
        problem = require_remote_confirmation(url, "apply migrations to", args.confirm_remote,
                                              interactive=sys.stdin.isatty())
        if problem:
            print(problem)
            return 2
    try:
        # autocommit=True means psycopg does not open hidden transactions;
        # we start and end every transaction ourselves with conn.transaction().
        with psycopg.connect(url, autocommit=True, **connect_timeout_kwargs(url)) as conn:
            return show_status(conn, migrations) if args.status else apply_pending(conn, migrations)
    except psycopg.OperationalError as exc:
        print("Could not connect to the database: %s" % safe_text(str(exc).strip().splitlines()[-1]))
        return 2


if __name__ == "__main__":
    sys.exit(main())

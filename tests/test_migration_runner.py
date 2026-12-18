"""The migration runner (scripts/migrate.py) on a real PostgreSQL: ordering, checksums, rollback,
read-only status and several runners at the same time. Each test uses its own empty database and a
temporary migrations folder, so the real migration files are never touched."""
import contextlib
import hashlib
import io
import os
import subprocess
import sys
import threading
from pathlib import Path

import psycopg
import pytest

import migrate

ROOT = Path(__file__).resolve().parent.parent

# The real migrations are history. If one of these files changes, an already-migrated database
# (Neon!) will refuse to migrate any further, so a change must fail loudly HERE first.
PINNED_CHECKSUMS = {
    "0001_companies_and_credentials.sql": "04130fcffcd1b72101328c7cd68bb43d7866bd4be60893d5ec56c9050a72e909",
    "0002_events_and_documents.sql": "0caff43bdcb94508f964f9a6567ba8e8b9783ee4f390329f9fc7223de02ecfbd",
    "0003_seed_companies.sql": "584c4a0c3a44093489e97d3af7e5a1ad6d8f65117fd0b754f7be668357327b80",
}


def test_the_real_migration_files_are_unchanged():
    files = sorted(p.name for p in (ROOT / "migrations").glob("*.sql"))
    assert files == sorted(PINNED_CHECKSUMS)
    for name, expected in PINNED_CHECKSUMS.items():
        text = (ROOT / "migrations" / name).read_bytes().replace(b"\r\n", b"\n")
        assert hashlib.sha256(text).hexdigest() == expected, name + " was edited: add a new numbered migration instead"


def test_the_real_migrations_load_in_order_with_those_checksums():
    loaded = migrate.load_migrations()
    assert [m["filename"] for m in loaded] == sorted(PINNED_CHECKSUMS)
    assert [m["version"] for m in loaded] == ["0001", "0002", "0003"]
    assert {m["filename"]: m["checksum"] for m in loaded} == PINNED_CHECKSUMS


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A temporary migrations folder that the runner reads instead of the real one."""
    path = tmp_path / "migrations"
    path.mkdir()
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", path)
    return path


GOOD = {
    "0001_first.sql": "CREATE TABLE t1 (id int PRIMARY KEY);",
    "0002_second.sql": "CREATE TABLE t2 (id int PRIMARY KEY); INSERT INTO t2 VALUES (1);",
    "0003_third.sql": "CREATE TABLE t3 (id int PRIMARY KEY);",
}


def write(folder, files):
    for name, sql in files.items():
        (folder / name).write_text(sql, encoding="utf-8", newline="\n")


@pytest.fixture
def conn(fresh_database):
    url = fresh_database()
    with psycopg.connect(url, autocommit=True) as connection:
        connection.test_url = url
        yield connection


def tables(conn):
    return {r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'")}


def applied(conn):
    return [r[0] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]


# ------------------------------------------------------------------ ordering and names

def test_a_gap_in_the_numbering_is_refused(folder):
    write(folder, {"0001_a.sql": "SELECT 1;", "0003_c.sql": "SELECT 1;"})
    with pytest.raises(SystemExit, match="consecutive.*0003_c.sql where 0002 was expected"):
        migrate.load_migrations()


def test_a_duplicate_number_is_refused(folder):
    write(folder, {"0001_a.sql": "SELECT 1;", "0002_b.sql": "SELECT 1;", "0002_c.sql": "SELECT 1;"})
    with pytest.raises(SystemExit, match="consecutive"):
        migrate.load_migrations()


def test_numbering_must_start_at_0001(folder):
    write(folder, {"0002_b.sql": "SELECT 1;"})
    with pytest.raises(SystemExit, match="0002_b.sql where 0001 was expected"):
        migrate.load_migrations()


@pytest.mark.parametrize("name", ["1_short.sql", "0001-dash.sql", "0001_Upper.sql", "00001_x.sql", "0001.sql", "x_0001.sql"])
def test_a_badly_named_sql_file_is_refused(folder, name):
    write(folder, {name: "SELECT 1;"})
    with pytest.raises(SystemExit, match="Bad migration file name"):
        migrate.load_migrations()


def test_files_that_are_not_dot_sql_are_ignored(folder):
    """Documented behaviour: only *.sql files are migrations (a README may live in the folder)."""
    write(folder, {"0001_a.sql": "SELECT 1;", "README.txt": "notes", "0002_b.sqlx": "SELECT 1;"})
    assert [m["filename"] for m in migrate.load_migrations()] == ["0001_a.sql"]


def test_files_apply_in_numeric_order_whatever_order_they_were_written(folder, conn):
    write(folder, dict(reversed(list(GOOD.items()))))
    assert migrate.apply_pending(conn, migrate.load_migrations()) == 0
    assert applied(conn) == ["0001", "0002", "0003"]
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY applied_at, version").fetchall()
    assert [r[0] for r in rows] == ["0001", "0002", "0003"]


# ------------------------------------------------------------------ idempotency

def test_a_second_run_changes_nothing(folder, conn, capsys):
    write(folder, GOOD)
    assert migrate.apply_pending(conn, migrate.load_migrations()) == 0
    before = conn.execute("SELECT version, checksum, applied_at, xmin::text FROM schema_migrations ORDER BY version").fetchall()
    capsys.readouterr()
    assert migrate.apply_pending(conn, migrate.load_migrations()) == 0
    assert "Nothing to do: all 3 migrations are already applied." in capsys.readouterr().out
    after = conn.execute("SELECT version, checksum, applied_at, xmin::text FROM schema_migrations ORDER BY version").fetchall()
    assert before == after


def test_a_new_migration_is_applied_on_top_of_the_old_ones(folder, conn, capsys):
    write(folder, {k: v for k, v in GOOD.items() if k < "0003"})
    migrate.apply_pending(conn, migrate.load_migrations())
    write(folder, {"0003_third.sql": GOOD["0003_third.sql"]})
    capsys.readouterr()
    assert migrate.apply_pending(conn, migrate.load_migrations()) == 0
    out = capsys.readouterr().out
    assert "applied 0003_third.sql" in out and "0001" not in out and applied(conn) == ["0001", "0002", "0003"]


def test_line_endings_do_not_change_the_checksum(folder):
    (folder / "0001_a.sql").write_bytes(b"CREATE TABLE a (id int);\nSELECT 1;\n")
    lf = migrate.load_migrations()[0]["checksum"]
    (folder / "0001_a.sql").write_bytes(b"CREATE TABLE a (id int);\r\nSELECT 1;\r\n")
    assert migrate.load_migrations()[0]["checksum"] == lf


# ------------------------------------------------------------------ history checks

def test_an_edited_applied_migration_is_refused_and_nothing_changes(folder, conn):
    write(folder, GOOD)
    migrate.apply_pending(conn, migrate.load_migrations())
    write(folder, {"0002_second.sql": GOOD["0002_second.sql"] + " -- edited"})
    with pytest.raises(SystemExit, match="0002_second.sql was changed after it was applied"):
        migrate.apply_pending(conn, migrate.load_migrations())
    with pytest.raises(SystemExit, match="was changed after it was applied"):
        migrate.show_status(conn, migrate.load_migrations())
    assert applied(conn) == ["0001", "0002", "0003"]


def test_a_migration_the_folder_does_not_have_is_refused(folder, conn):
    write(folder, GOOD)
    migrate.apply_pending(conn, migrate.load_migrations())
    (folder / "0003_third.sql").unlink()
    with pytest.raises(SystemExit, match="0003_third.sql that is not in the migrations folder"):
        migrate.apply_pending(conn, migrate.load_migrations())


def test_a_refused_history_applies_no_new_migration(folder, conn):
    write(folder, {"0001_first.sql": GOOD["0001_first.sql"]})
    migrate.apply_pending(conn, migrate.load_migrations())
    write(folder, {"0001_first.sql": "CREATE TABLE t1 (id int PRIMARY KEY, extra int);", "0002_second.sql": GOOD["0002_second.sql"]})
    with pytest.raises(SystemExit):
        migrate.apply_pending(conn, migrate.load_migrations())
    assert "t2" not in tables(conn)


# ------------------------------------------------------------------ rollback

def test_a_failing_migration_is_rolled_back_completely_and_later_ones_do_not_run(folder, conn, capsys):
    write(folder, {
        "0001_first.sql": GOOD["0001_first.sql"],
        "0002_broken.sql": "CREATE TABLE half_done (id int); INSERT INTO half_done VALUES ('not a number');",
        "0003_third.sql": GOOD["0003_third.sql"],
    })
    assert migrate.apply_pending(conn, migrate.load_migrations()) == 1
    out = capsys.readouterr().out
    assert "applied 0001_first.sql" in out and "FAILED  0002_broken.sql" in out and "rolled back" in out
    assert applied(conn) == ["0001"]                      # 0002 is not recorded
    assert "half_done" not in tables(conn)                 # the CREATE TABLE before the error was undone
    assert "t3" not in tables(conn)                        # and 0003 never ran
    # fixing the file is the way forward: the same version applies cleanly afterwards
    write(folder, {"0002_broken.sql": "CREATE TABLE half_done (id int);"})
    assert migrate.apply_pending(conn, migrate.load_migrations()) == 0
    assert applied(conn) == ["0001", "0002", "0003"]


def test_a_failure_message_never_contains_a_secret(folder, conn, capsys, monkeypatch):
    secret_url = "postgresql://u:FAKEPW-mig-1a2b@ep-cool-sun-a1b2c3d4.ap-southeast-1.aws.neon.tech/neondb?sslmode=require"
    monkeypatch.setenv("DATABASE_URL_DIRECT", secret_url)
    write(folder, {"0001_bad.sql": "SELECT 'ep-cool-sun-a1b2c3d4' || 'x'::int;"})   # the error quotes text
    migrate.apply_pending(conn, migrate.load_migrations())
    out = capsys.readouterr().out
    assert "FAILED" in out and "FAKEPW-mig-1a2b" not in out and "neon.tech" not in out


# ------------------------------------------------------------------ status is read-only

def run_migrate(url, *args):
    environment = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "DATABASE_URL_DIRECT", "TEST_DATABASE_URL")}
    environment.update(SYNQ_ENV_FILE=str(ROOT / "no-such.env"), DATABASE_URL_DIRECT=url)
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "migrate.py"), *args], cwd=ROOT, env=environment,
                          capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    return done.returncode, done.stdout + done.stderr


def test_status_on_an_empty_database_creates_nothing(conn):
    code, out = run_migrate(conn.test_url, "--status")
    assert code == 0 and out.count("PENDING") == 3 and "applied " not in out.replace("applied_at", "")
    assert tables(conn) == set()                                               # not even schema_migrations
    assert conn.execute("SELECT to_regclass('schema_migrations')").fetchone()[0] is None


def test_status_on_a_migrated_database_writes_nothing(conn):
    assert run_migrate(conn.test_url)[0] == 0
    snapshot = "SELECT version, checksum, applied_at, xmin::text, ctid::text FROM schema_migrations ORDER BY version"
    before = conn.execute(snapshot).fetchall()
    xid_before = conn.execute("SELECT pg_current_xact_id_if_assigned()").fetchone()
    code, out = run_migrate(conn.test_url, "--status")
    assert code == 0 and out.count("applied ") == 3 and "PENDING" not in out
    assert conn.execute(snapshot).fetchall() == before
    assert xid_before == (None,)


def test_status_stays_read_only_for_a_user_who_cannot_write(fresh_database):
    """The strongest proof that --status never writes: a role that has no write rights can still run it."""
    url = fresh_database()
    assert run_migrate(url)[0] == 0
    admin = psycopg.conninfo.conninfo_to_dict(url)
    with psycopg.connect(url, autocommit=True) as c:
        c.execute("CREATE ROLE status_reader_%s LOGIN PASSWORD 'readonly-pw'" % os.getpid())
        role = "status_reader_%s" % os.getpid()
        try:
            c.execute("GRANT CONNECT ON DATABASE %s TO %s" % (admin["dbname"], role))
            c.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO %s" % role)
            read_only_url = psycopg.conninfo.make_conninfo(url, user=role, password="readonly-pw")
            code, out = run_migrate(read_only_url, "--status")
            assert code == 0 and out.count("applied ") == 3
        finally:
            c.execute("REASSIGN OWNED BY %s TO CURRENT_USER" % role)
            c.execute("DROP OWNED BY %s" % role)
            c.execute("DROP ROLE %s" % role)


# ------------------------------------------------------------------ several runners at once

def test_runners_started_together_apply_every_migration_exactly_once(folder, fresh_database):
    write(folder, {
        "0001_slow.sql": "CREATE TABLE t1 (id int PRIMARY KEY); SELECT pg_sleep(0.4);",
        "0002_second.sql": GOOD["0002_second.sql"],
        "0003_third.sql": GOOD["0003_third.sql"],
    })
    url = fresh_database()
    runners = 6
    barrier = threading.Barrier(runners)
    results, errors = [], []

    def runner():
        try:
            with psycopg.connect(url, autocommit=True) as c:
                barrier.wait(timeout=30)
                results.append(migrate.apply_pending(c, migrate.load_migrations()))
        except BaseException as exc:   # noqa: BLE001 - report any failure from the thread
            errors.append(repr(exc))

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        threads = [threading.Thread(target=runner) for _ in range(runners)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
    out = buffer.getvalue()
    assert not errors and results == [0] * runners
    for name in ("0001_slow.sql", "0002_second.sql", "0003_third.sql"):
        assert out.count("applied " + name) == 1, out        # exactly one runner did each migration
    with psycopg.connect(url, autocommit=True) as c:
        assert [r[0] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version")] == ["0001", "0002", "0003"]
        assert c.execute("SELECT count(*) FROM t2").fetchone()[0] == 1                 # 0002's INSERT ran once


def test_two_real_processes_started_together_agree(fresh_database):
    url = fresh_database()
    processes = []
    for _ in range(3):
        environment = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "DATABASE_URL_DIRECT", "TEST_DATABASE_URL")}
        environment.update(SYNQ_ENV_FILE=str(ROOT / "no-such.env"), DATABASE_URL_DIRECT=url)
        processes.append(subprocess.Popen([sys.executable, str(ROOT / "scripts" / "migrate.py")], cwd=ROOT, env=environment,
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, stdin=subprocess.DEVNULL))
    outputs = [p.communicate(timeout=120)[0] for p in processes]
    assert [p.returncode for p in processes] == [0, 0, 0]
    combined = "\n".join(outputs)
    for name in sorted(PINNED_CHECKSUMS):
        assert combined.count("applied " + name) == 1, combined
    with psycopg.connect(url, autocommit=True) as c:
        assert [r[0] for r in c.execute("SELECT version FROM schema_migrations ORDER BY version")] == ["0001", "0002", "0003"]
        assert c.execute("SELECT count(*) FROM companies").fetchone()[0] >= 2

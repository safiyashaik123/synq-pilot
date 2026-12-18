"""Verify Stage 1: migrations applied, schema present, constraints really enforce
the rules, and the six credentials exist (hashed) with the right company and role.

    python scripts\\verify_stage1.py                         local database, default credentials file
    python scripts\\verify_stage1.py --credentials FILE      compare the tokens in FILE with the database
    python scripts\\verify_stage1.py --read-only             skip the constraint experiments

Normally the constraint experiments run inside a transaction that is ALWAYS rolled back, so
no test rows are left behind. Against a REMOTE database (Neon) the script switches to
read-only automatically and writes nothing at all. Exit code 0 = everything passed.
"""
import argparse
import json
import sys
from pathlib import Path

import psycopg
from psycopg import errors
from psycopg.types.json import Jsonb

from common import (CREDENTIALS_FILE, ROSTER, check_app_and_direct, connect_timeout_kwargs, describe_url,
                    get_direct_database_url, hash_token,
                    is_local_url, safe_text)
from migrate import load_migrations

EXPECTED_TABLES = {"schema_migrations", "companies", "api_credentials", "events", "documents"}

EXPECTED_CONSTRAINTS = {
    "companies_pkey", "companies_slug_key", "companies_slug_format_chk", "companies_name_not_blank_chk",
    "api_credentials_pkey", "api_credentials_company_fk", "api_credentials_key_hash_key",
    "api_credentials_identity_not_blank_chk", "api_credentials_role_chk", "api_credentials_key_hash_len_chk",
    "events_pkey", "events_company_fk", "events_company_event_key", "events_event_id_not_blank_chk",
    "events_document_id_not_blank_chk", "events_revision_positive_chk", "events_operation_chk",
    "events_outcome_chk", "events_payload_matches_columns_chk", "events_business_is_object_chk",
    "documents_pkey", "documents_company_fk", "documents_document_id_not_blank_chk",
    "documents_revision_positive_chk", "documents_visibility_chk", "documents_state_shape_chk",
}

EXPECTED_INDEXES = {
    "api_credentials_active_identity_uq", "events_canonical_revision_uq", "documents_supplier_lookup_idx",
}

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    line = "%s  %s" % ("PASS" if ok else "FAIL", name)
    if not ok and detail:
        line += "   <-- " + detail
    print(line)


def expect_violation(conn, label, exc_type, constraint, sql, params=()):
    """The statement MUST fail with this error type AND this exact constraint/index name.
    It runs in a savepoint so the surrounding test transaction survives."""
    try:
        with conn.transaction():
            conn.execute(sql, params)
    except exc_type as exc:
        got = exc.diag.constraint_name
        check(label, got == constraint, "failed on %r instead of %r" % (got, constraint))
    except psycopg.Error as exc:
        check(label, False, "wrong error: %s" % type(exc).__name__)
    else:
        check(label, False, "the database ACCEPTED an invalid row")


def expect_ok(conn, label, sql, params=()):
    try:
        with conn.transaction():
            conn.execute(sql, params)
    except psycopg.Error as exc:
        check(label, False, "rejected: %s" % (exc.diag.message_primary or exc))
    else:
        check(label, True)


EVENT_SQL = (
    "INSERT INTO events (company_id, event_id, document_id, revision, operation, payload, business, outcome) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
)


def event_row(company_id, event_id, document_id, revision, outcome="applied", operation="upsert", revision_value=None):
    payload = {"event_id": event_id, "document_id": document_id, "revision": revision, "operation": operation}
    return (company_id, event_id, document_id, revision if revision_value is None else revision_value,
            operation, Jsonb(payload), Jsonb({"operation": operation}), outcome)


DOC_SQL = (
    "INSERT INTO documents (company_id, document_id, current_revision, withdrawn, supplier, visibility, excerpt) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)


def check_structure(conn, migrations):
    print("\n-- Structure")
    applied = {r[0]: r[1] for r in conn.execute("SELECT version, checksum FROM schema_migrations")}
    ok = all(applied.get(m["version"]) == m["checksum"] for m in migrations) and len(applied) == len(migrations)
    check("all %d migrations recorded, checksums match the files" % len(migrations), ok)

    tables = {r[0] for r in conn.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'")}
    check("tables exist: " + ", ".join(sorted(EXPECTED_TABLES)), EXPECTED_TABLES <= tables,
          "missing: %s" % sorted(EXPECTED_TABLES - tables))

    constraints = {r[0] for r in conn.execute("SELECT conname FROM pg_constraint WHERE connamespace = 'public'::regnamespace")}
    check("all %d named constraints exist" % len(EXPECTED_CONSTRAINTS), EXPECTED_CONSTRAINTS <= constraints,
          "missing: %s" % sorted(EXPECTED_CONSTRAINTS - constraints))

    indexes = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")}
    check("all %d custom indexes exist" % len(EXPECTED_INDEXES), EXPECTED_INDEXES <= indexes,
          "missing: %s" % sorted(EXPECTED_INDEXES - indexes))

    columns = {r[0] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'api_credentials'")}
    suspicious = {c for c in columns if any(w in c for w in ("token", "secret", "password", "plain"))}
    check("api_credentials has no plaintext-looking column (only key_hash)", not suspicious, str(suspicious))


def check_constraints_behave(conn):
    print("\n-- Constraints really enforce the rules (everything below is rolled back)")
    ids = dict(conn.execute("SELECT slug, id FROM companies").fetchall())
    a, b = ids["alder"], ids["birch"]

    # events
    expect_violation(conn, "events: revision 0 rejected", errors.CheckViolation,
                     "events_revision_positive_chk", EVENT_SQL, event_row(a, "t-1", "d-1", 0))
    expect_violation(conn, "events: unknown outcome rejected", errors.CheckViolation,
                     "events_outcome_chk", EVENT_SQL, event_row(a, "t-1", "d-1", 1, outcome="bogus"))
    expect_violation(conn, "events: unknown operation rejected", errors.CheckViolation,
                     "events_operation_chk", EVENT_SQL, event_row(a, "t-1", "d-1", 1, operation="delete"))
    expect_violation(conn, "events: blank event_id rejected", errors.CheckViolation,
                     "events_event_id_not_blank_chk", EVENT_SQL, event_row(a, "  ", "d-1", 1))
    expect_violation(conn, "events: payload that disagrees with columns rejected", errors.CheckViolation,
                     "events_payload_matches_columns_chk",
                     EVENT_SQL, (a, "t-1", "d-1", 1, "upsert", Jsonb({"event_id": "OTHER", "document_id": "d-1"}),
                                 Jsonb({"operation": "upsert"}), "applied"))
    expect_violation(conn, "events: unknown company rejected", errors.ForeignKeyViolation,
                     "events_company_fk", EVENT_SQL, event_row(999999, "t-1", "d-1", 1))

    # Seed one canonical event inside the test transaction, then try to break the rules.
    conn.execute(EVENT_SQL, event_row(a, "t-1", "d-1", 5))
    expect_violation(conn, "events: same event_id twice in one company rejected", errors.UniqueViolation,
                     "events_company_event_key", EVENT_SQL, event_row(a, "t-1", "d-9", 1))
    expect_ok(conn, "events: same event_id + document + revision in a DIFFERENT company allowed (Alder/Birch evt-001)",
              EVENT_SQL, event_row(b, "t-1", "d-1", 5))
    expect_violation(conn, "events: second CANONICAL event for same document+revision rejected",
                     errors.UniqueViolation, "events_canonical_revision_uq",
                     EVENT_SQL, event_row(a, "t-2", "d-1", 5, outcome="stale"))
    expect_ok(conn, "events: a duplicate_revision event for that revision is allowed",
              EVENT_SQL, event_row(a, "t-3", "d-1", 5, outcome="duplicate_revision"))
    expect_ok(conn, "events: and so is a second duplicate_revision event",
              EVENT_SQL, event_row(a, "t-4", "d-1", 5, outcome="duplicate_revision"))

    # documents
    expect_violation(conn, "documents: live document without excerpt rejected", errors.CheckViolation,
                     "documents_state_shape_chk", DOC_SQL, (a, "d-1", 1, False, "Kite Bearings", "operations", None))
    expect_violation(conn, "documents: withdrawn document that still has content rejected", errors.CheckViolation,
                     "documents_state_shape_chk", DOC_SQL, (a, "d-1", 1, True, "Kite Bearings", None, None))
    expect_violation(conn, "documents: visibility outside operations/finance rejected", errors.CheckViolation,
                     "documents_visibility_chk", DOC_SQL, (a, "d-1", 1, False, "Kite Bearings", "public", "x"))
    expect_violation(conn, "documents: revision 0 rejected", errors.CheckViolation,
                     "documents_revision_positive_chk", DOC_SQL, (a, "d-1", 0, False, "Kite Bearings", "operations", "x"))
    expect_ok(conn, "documents: valid live document accepted",
              DOC_SQL, (a, "d-1", 1, False, "Kite Bearings", "operations", "Payment terms: net 30 days."))
    expect_ok(conn, "documents: valid withdrawn tombstone accepted (no content)",
              DOC_SQL, (a, "d-2", 4, True, None, None, None))
    expect_violation(conn, "documents: second row for the same company+document rejected", errors.UniqueViolation,
                     "documents_pkey", DOC_SQL, (a, "d-1", 2, False, "Kite Bearings", "finance", "y"))
    expect_ok(conn, "documents: same document_id in a DIFFERENT company allowed",
              DOC_SQL, (b, "d-1", 1, False, "Kite Bearings", "operations", "Payment terms: net 90 days."))

    # credentials
    good_hash = b"\x01" * 32
    cred_sql = "INSERT INTO api_credentials (company_id, identity, role, key_hash) VALUES (%s, %s, %s, %s)"
    expect_violation(conn, "credentials: unknown role rejected", errors.CheckViolation,
                     "api_credentials_role_chk", cred_sql, (a, "x_one", "admin", good_hash))
    expect_violation(conn, "credentials: hash that is not 32 bytes rejected", errors.CheckViolation,
                     "api_credentials_key_hash_len_chk", cred_sql, (a, "x_one", "feed", b"short"))
    expect_violation(conn, "credentials: unknown company rejected", errors.ForeignKeyViolation,
                     "api_credentials_company_fk", cred_sql, (999999, "x_one", "feed", good_hash))
    expect_ok(conn, "credentials: valid row accepted", cred_sql, (a, "x_one", "feed", good_hash))
    expect_violation(conn, "credentials: same token hash twice rejected", errors.UniqueViolation,
                     "api_credentials_key_hash_key", cred_sql, (b, "x_two", "feed", good_hash))
    expect_violation(conn, "credentials: second ACTIVE credential for same identity rejected",
                     errors.UniqueViolation, "api_credentials_active_identity_uq",
                     cred_sql, (a, "x_one", "feed", b"\x02" * 32))


def check_credentials(conn, credentials_path, explicit):
    print("\n-- Credentials")
    companies = {r[0]: r[1] for r in conn.execute("SELECT slug, name FROM companies")}
    check("companies are exactly alder and birch", set(companies) == {"alder", "birch"}, str(sorted(companies)))

    rows = conn.execute(
        "SELECT k.identity, c.slug, k.role, octet_length(k.key_hash), k.key_hash "
        "FROM api_credentials k JOIN companies c ON c.id = k.company_id WHERE k.revoked_at IS NULL"
    ).fetchall()
    check("exactly 6 active credentials", len(rows) == 6, "found %d (run seed_credentials.py?)" % len(rows))
    by_identity = {r[0]: r for r in rows}
    for slug, identity, role in ROSTER:
        row = by_identity.get(identity)
        ok = row is not None and row[1] == slug and row[2] == role and row[3] == 32
        check("%-22s -> company=%s role=%s, 32-byte hash" % (identity, slug, role), ok, "missing or wrong mapping")

    if credentials_path is None:
        print("SKIP  no credentials file to compare (pass --credentials FILE to check the tokens against the database)")
    elif not credentials_path.exists():
        if explicit:  # you named a file and it is not there: that is a failure
            check("credentials file %s exists" % credentials_path.name, False, "not found")
        else:
            print("SKIP  %s not found (fine if you saved the tokens elsewhere)" % credentials_path.name)
    else:
        try:
            saved = json.loads(credentials_path.read_text(encoding="utf-8"))
            ok = all(identity in by_identity and by_identity[identity][4] == hash_token(info["token"])
                     for identity, info in saved.items()) and len(saved) == 6
        except (ValueError, KeyError, TypeError):
            ok = False
        check("%s tokens hash to the values stored in the database" % credentials_path.name, ok,
              "file does not match; run seed_credentials.py --rotate")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--credentials", type=Path, help="credentials file to compare with the database")
    parser.add_argument("--read-only", action="store_true", help="do not run the constraint experiments")
    args = parser.parse_args()

    url = get_direct_database_url()
    remote = not is_local_url(url)
    read_only = args.read_only or remote
    # The default credentials file belongs to the LOCAL database, so it is never compared with a remote one.
    credentials_path = args.credentials or (None if remote else CREDENTIALS_FILE)
    migrations = load_migrations()
    print("Database: %s" % describe_url(url))
    _, note = check_app_and_direct(url, modifying=False)  # only a warning: this script changes nothing remote
    if note:
        print(note)
    print("Mode:     %s" % ("read-only (nothing is written)" if read_only else "full (experiments are rolled back)"))
    try:
        with psycopg.connect(url, autocommit=True, **connect_timeout_kwargs(url)) as conn:
            print("Server:   PostgreSQL %s" % conn.execute("SHOW server_version").fetchone()[0])
            if conn.execute("SELECT to_regclass('schema_migrations')").fetchone()[0] is None:
                print("schema_migrations table not found. Run  python scripts\\migrate.py  first.")
                return 1
            check_structure(conn, migrations)
            check_credentials(conn, credentials_path, explicit=args.credentials is not None)
            if not read_only:
                # force_rollback=True: the experiments below can never leave data behind.
                with conn.transaction(force_rollback=True):
                    check_constraints_behave(conn)
    except psycopg.OperationalError as exc:
        print("Could not connect to the database: %s" % safe_text(str(exc).strip().splitlines()[-1]))
        return 2
    failed = results.count(False)
    print("\n%d passed, %d failed" % (len(results) - failed, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

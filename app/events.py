"""POST /events: recording one feed event, atomically and safely under concurrency.

The whole decision happens in ONE database transaction:

    BEGIN
      1. take a transaction-scoped advisory lock for (company, document)
      2. same event_id already stored?   identical payload -> retry   /  different -> 409
      3. same document+revision stored?  same business fields -> duplicate_revision  /  different -> 409
      4. compare with the document's current revision -> applied (update document) or stale
      5. insert the event row
    COMMIT   (any exception => ROLLBACK, so the event row and the document change live or die together)

Why the advisory lock: two requests for the same document must not interleave. The very
first event for a document has no row to lock yet, so a row lock is not enough; the
advisory lock works even when nothing exists. It is "xact" scoped: PostgreSQL releases it
automatically at COMMIT/ROLLBACK, and it needs no session state, so it is safe behind
PgBouncer transaction pooling (Neon's pooled endpoint).

Why READ COMMITTED matters: each statement after the lock sees everything the previous
lock holder committed. (Under REPEATABLE READ the snapshot would be taken too early.)
"""
import logging
from dataclasses import dataclass
from typing import Optional

import psycopg
from psycopg.types.json import Jsonb

from app.errors import ApiError

log = logging.getLogger("synq.events")

MAX_ATTEMPTS = 3  # bounded retry of the whole transaction after a unique-constraint race


@dataclass(frozen=True)
class EventResult:
    status: str  # applied | stale | retry | duplicate_revision
    original_status: Optional[str] = None  # only for retry: what the first delivery produced


def record_event(pool, company_id, event, payload):
    """Run the transaction, re-running it (at most MAX_ATTEMPTS times) if a unique
    constraint fires. That can only happen when two requests carrying the SAME event_id
    but DIFFERENT documents race: they hold different document locks, so the database's
    UNIQUE (company_id, event_id) decides the winner. The loser's transaction is rolled
    back completely; re-running it sees the winner's committed row and answers
    retry or 409 correctly."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with pool.connection() as conn:
                with conn.transaction():  # BEGIN ... COMMIT, or ROLLBACK if anything raises
                    return _record_in_transaction(conn, company_id, event, payload)
        except psycopg.errors.UniqueViolation:
            if attempt == MAX_ATTEMPTS:
                raise
            log.info("unique-constraint race on attempt %d; re-running the transaction", attempt)


def _record_in_transaction(conn, company_id, event, payload):
    # 1. Serialize everything that touches this (company, document).
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        ("doc:%d:%s" % (company_id, event.document_id),),
    )

    # 2. Event-ID idempotency. dict == dict ignores JSON key order.
    row = conn.execute(
        "SELECT payload, outcome FROM events WHERE company_id = %s AND event_id = %s",
        (company_id, event.event_id),
    ).fetchone()
    if row is not None:
        stored_payload, stored_outcome = row
        if stored_payload == payload:
            return EventResult("retry", original_status=stored_outcome)
        raise ApiError(409, "event_id_conflict",
                       "This event_id was already used with different contents.")

    business = event.business_fields()

    # 3. Revision deduplication. Looks at the CANONICAL event (applied or stale) for this
    #    revision, so a conflict is caught even when that revision is already stale.
    row = conn.execute(
        "SELECT business FROM events "
        "WHERE company_id = %s AND document_id = %s AND revision = %s AND outcome <> 'duplicate_revision'",
        (company_id, event.document_id, event.revision),
    ).fetchone()
    if row is not None:
        if row[0] == business:
            _insert_event(conn, company_id, event, payload, business, "duplicate_revision")
            return EventResult("duplicate_revision")  # document state is deliberately untouched
        raise ApiError(409, "revision_conflict",
                       "This document revision was already received with different contents.")

    # 4. Ordering. (A revision EQUAL to the current one cannot reach this point: that revision
    #    has a canonical event, so step 3 already handled it.)
    row = conn.execute(
        "SELECT current_revision FROM documents WHERE company_id = %s AND document_id = %s",
        (company_id, event.document_id),
    ).fetchone()
    if row is None or event.revision > row[0]:
        _apply_to_document(conn, company_id, event)
        outcome = "applied"
    else:
        outcome = "stale"  # recorded below, but the document is not touched

    # 5. The event row. Same transaction as the document change in step 4.
    _insert_event(conn, company_id, event, payload, business, outcome)
    return EventResult(outcome)


# The WHERE clause is a second safety net: even if the locking above were ever wrong,
# the database itself refuses to move a document to a LOWER or EQUAL revision.
UPSERT_DOCUMENT_SQL = """
INSERT INTO documents (company_id, document_id, current_revision, withdrawn, supplier, visibility, excerpt)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (company_id, document_id) DO UPDATE
SET current_revision = EXCLUDED.current_revision,
    withdrawn        = EXCLUDED.withdrawn,
    supplier         = EXCLUDED.supplier,
    visibility       = EXCLUDED.visibility,
    excerpt          = EXCLUDED.excerpt,
    updated_at       = now()
WHERE documents.current_revision < EXCLUDED.current_revision
"""


def _apply_to_document(conn, company_id, event):
    if event.operation == "withdraw":
        # Tombstone: remember the revision, keep no content (the table CHECK requires this).
        values = (company_id, event.document_id, event.revision, True, None, None, None)
    else:
        values = (company_id, event.document_id, event.revision, False,
                  event.supplier, event.visibility, event.excerpt)
    cursor = conn.execute(UPSERT_DOCUMENT_SQL, values)
    if cursor.rowcount != 1:
        # Never expected. Raising rolls the transaction back instead of recording a lie.
        raise RuntimeError("document state was not updated")


def _insert_event(conn, company_id, event, payload, business, outcome):
    conn.execute(
        "INSERT INTO events (company_id, event_id, document_id, revision, operation, payload, business, outcome) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (company_id, event.event_id, event.document_id, event.revision, event.operation,
         Jsonb(payload), Jsonb(business), outcome),
    )

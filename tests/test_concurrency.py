"""Concurrency tests: a REAL uvicorn server, REAL threads, REAL PostgreSQL connections.

Every request is sent over genuine HTTP from its own thread, and a barrier releases them all
at the same instant. Afterwards the DATABASE is inspected (not just the responses) to prove
that the event log and the current document state agree.
No mocks and no in-memory stand-ins are used anywhere in this file.
"""
import random
import threading
from collections import Counter

import httpx
import pytest

from helpers import auth, count, document_row, event_rows, upsert, withdraw


def launch(live_url, token, bodies, timeout=60):
    """POST every body at the same moment, each from its own thread and connection.
    Returns [(http_status, outcome)] in the order of `bodies`."""
    barrier = threading.Barrier(len(bodies))
    results = [None] * len(bodies)

    def worker(index, body):
        with httpx.Client(base_url=live_url, timeout=timeout) as http:
            barrier.wait()  # all threads are released together
            response = http.post("/events", json=body, headers=auth(token))
        data = response.json()
        results[index] = (response.status_code, data["status"] if response.is_success else data["error"]["code"])

    threads = [threading.Thread(target=worker, args=(i, b)) for i, b in enumerate(bodies)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert None not in results, "a worker thread crashed"
    return results


@pytest.fixture
def live(live_url, clean_db, tokens):
    return live_url


def show(title, results):
    print("\n[%s] statuses: %s" % (title, dict(Counter(results))))


# ------------------------------------------------------------------------------------------

def test_same_event_id_same_payload_20_at_once(live, tokens, db):
    results = launch(live, tokens["alder_feed"], [upsert("e1", "d1", 1)] * 20)
    show("same id, same payload x20", results)
    assert Counter(results) == {(201, "applied"): 1, (200, "retry"): 19}
    assert event_rows(db, "alder") == [("e1", "d1", 1, "applied")]
    assert document_row(db, "alder", "d1")[0] == 1


def test_same_event_id_different_payloads_20_at_once(live, tokens, db):
    bodies = [upsert("e1", "d1", 1, excerpt="Payment terms: net %d days." % (10 + i)) for i in range(20)]
    results = launch(live, tokens["alder_feed"], bodies)
    show("same id, 20 different payloads", results)
    assert Counter(results) == {(201, "applied"): 1, (409, "event_id_conflict"): 19}
    assert count(db, "events") == 1
    winner = [i for i, r in enumerate(results) if r == (201, "applied")][0]
    assert document_row(db, "alder", "d1")[4] == bodies[winner]["excerpt"]  # state matches the ONE accepted event


def test_same_event_id_for_different_documents_at_once(live, tokens, db):
    """Different documents take different advisory locks, so only UNIQUE(company, event_id) and the
    bounded re-run protect this case: exactly one document may win the event_id."""
    bodies = [upsert("shared-id", "doc-%d" % i, 1) for i in range(12)]
    results = launch(live, tokens["alder_feed"], bodies)
    show("same id, 12 documents", results)
    assert Counter(results) == {(201, "applied"): 1, (409, "event_id_conflict"): 11}
    assert count(db, "events") == 1 and count(db, "documents") == 1  # no orphan document from a loser


def test_same_document_and_revision_with_different_event_ids_same_fields(live, tokens, db):
    bodies = [upsert("e%d" % i, "d1", 1) for i in range(20)]
    results = launch(live, tokens["alder_feed"], bodies)
    show("same doc+rev, same fields, 20 ids", results)
    assert Counter(results) == {(201, "applied"): 1, (200, "duplicate_revision"): 19}
    outcomes = [row[3] for row in event_rows(db, "alder", "d1")]
    assert Counter(outcomes) == {"applied": 1, "duplicate_revision": 19}
    assert document_row(db, "alder", "d1")[0] == 1


def test_same_document_and_revision_with_different_fields_exactly_one_wins(live, tokens, db):
    bodies = [upsert("e%d" % i, "d1", 1, excerpt="Payment terms: net %d days." % (10 + i)) for i in range(20)]
    results = launch(live, tokens["alder_feed"], bodies)
    show("same doc+rev, different fields", results)
    assert Counter(results) == {(201, "applied"): 1, (409, "revision_conflict"): 19}
    assert count(db, "events") == 1
    winner = [i for i, r in enumerate(results) if r == (201, "applied")][0]
    assert document_row(db, "alder", "d1")[4] == bodies[winner]["excerpt"]


def test_revisions_arriving_out_of_order_keep_the_highest(live, tokens, db):
    revisions = list(range(1, 31))
    random.Random(7).shuffle(revisions)
    bodies = [upsert("e%d" % r, "d1", r, excerpt="Payment terms: net %d days." % r) for r in revisions]
    results = launch(live, tokens["alder_feed"], bodies)
    show("30 revisions shuffled", results)

    assert all(status in ((201, "applied"), (200, "stale")) for status in results)
    assert document_row(db, "alder", "d1")[0] == 30                       # highest revision won
    assert document_row(db, "alder", "d1")[4] == "Payment terms: net 30 days."
    rows = event_rows(db, "alder", "d1")                                   # every event was logged once
    assert sorted(r[2] for r in rows) == list(range(1, 31))  # all 30 logged exactly once
    # Event log consistent with state: 'applied' revisions strictly increase in commit order,
    # and every 'stale' event is below the revision that was current when it committed.
    applied = [r[2] for r in rows if r[3] == "applied"]
    assert applied == sorted(applied) and len(set(applied)) == len(applied) and applied[-1] == 30
    # a stale event is never recorded ABOVE the applied revision that preceded it
    high_water = 0
    for _event_id, _doc, revision, outcome in rows:
        if outcome == "applied":
            assert revision > high_water
            high_water = revision
        else:
            assert outcome == "stale" and revision < high_water


def test_concurrent_withdrawal_and_older_upserts_never_resurrect_the_document(live, tokens, db):
    """Withdraw at revision 10 races against upserts at revisions 1..9: whatever the interleaving,
    the document must end withdrawn at revision 10."""
    bodies = [withdraw("w10", "d1", 10)] + [upsert("u%d" % r, "d1", r) for r in range(1, 10)]
    random.Random(3).shuffle(bodies)
    results = launch(live, tokens["alder_feed"], bodies)
    show("withdraw r10 vs upserts r1-9", results)
    assert document_row(db, "alder", "d1") == (10, True, None, None, None)
    assert Counter(r[1] for r in results)["applied"] >= 1
    assert all(status in ((201, "applied"), (200, "stale")) for status in results)
    assert len(event_rows(db, "alder", "d1")) == 10


def test_concurrent_withdrawal_and_higher_upsert_highest_revision_wins(live, tokens, db):
    results = launch(live, tokens["alder_feed"], [withdraw("w", "d1", 5), upsert("u", "d1", 6)])
    show("withdraw r5 vs upsert r6", results)
    assert document_row(db, "alder", "d1") == (6, False, "Kite Bearings", "operations", "Payment terms: net 30 days.")
    outcomes = {row[0]: row[3] for row in event_rows(db, "alder", "d1")}
    assert outcomes["u"] == "applied" and outcomes["w"] in ("applied", "stale")


def test_concurrent_companies_do_not_interfere(live, tokens, db):
    """Same event ids and document ids, hammered at both companies at once."""
    barrier = threading.Barrier(20)
    results = {}

    def worker(company, i):
        body = upsert("evt-%d" % (i % 5), "terms-01", 1,
                      excerpt="Payment terms: net %d days." % (30 if company == "alder" else 90))
        with httpx.Client(base_url=live, timeout=60) as http:
            barrier.wait()
            results[(company, i)] = http.post("/events", json=body, headers=auth(tokens[company + "_feed"])).status_code

    threads = [threading.Thread(target=worker, args=(c, i)) for i in range(10) for c in ("alder", "birch")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(code in (200, 201, 409) for code in results.values())
    assert document_row(db, "alder", "terms-01")[4].endswith("30 days.")
    assert document_row(db, "birch", "terms-01")[4].endswith("90 days.")
    for company in ("alder", "birch"):
        assert [r[3] for r in event_rows(db, company)].count("applied") == 1


def test_database_state_is_consistent_after_a_mixed_burst(live, tokens, db):
    """A noisy mix of every kind of request; then the invariants that must ALWAYS hold."""
    rng = random.Random(11)
    bodies = []
    for n in range(60):
        doc = "doc-%d" % rng.randint(1, 4)
        revision = rng.randint(1, 8)
        if rng.random() < 0.2:
            bodies.append(withdraw("e%d" % n, doc, revision))
        else:
            bodies.append(upsert("e%d" % n, doc, revision, excerpt="Payment terms: net %d days." % rng.choice([30, 45])))
    results = launch(live, tokens["alder_feed"], bodies)
    show("mixed burst x60", results)
    assert all(code in (200, 201, 409) for code, _ in results)

    # invariant 1: documents.current_revision == the highest revision among events that were APPLIED or STALE
    rows = db.execute(
        "SELECT d.document_id, d.current_revision, max(e.revision) "
        "FROM documents d JOIN events e USING (company_id, document_id) "
        "WHERE e.outcome <> 'duplicate_revision' GROUP BY 1, 2").fetchall()
    assert rows and all(current == highest for _doc, current, highest in rows)
    # invariant 2: exactly one canonical event per (document, revision)
    dupes = db.execute(
        "SELECT count(*) FROM (SELECT 1 FROM events WHERE outcome <> 'duplicate_revision' "
        "GROUP BY company_id, document_id, revision HAVING count(*) > 1) t").fetchone()[0]
    assert dupes == 0
    # invariant 3: the document's content equals the content of its highest canonical event
    for doc, in db.execute("SELECT document_id FROM documents").fetchall():
        state = document_row(db, "alder", doc)
        payload = db.execute(
            "SELECT payload FROM events WHERE document_id = %s AND revision = %s AND outcome = 'applied'",
            (doc, state[0])).fetchone()[0]
        assert (payload["operation"] == "withdraw") == state[1]
        if not state[1]:
            assert payload["excerpt"] == state[4]
    # invariant 4: every request that returned applied/stale/duplicate_revision is in the log
    # exactly once; 409s and retries add nothing. (All event_ids in this burst are distinct.)
    logged = sum(1 for _, status in results if status in ("applied", "stale", "duplicate_revision"))
    assert count(db, "events") == logged
    assert Counter(r[3] for r in event_rows(db, "alder")) == Counter(
        status for _, status in results if status in ("applied", "stale", "duplicate_revision"))

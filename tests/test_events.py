"""POST /events rules, one behaviour per test. Real PostgreSQL; final state is inspected in the DB."""
import json

from helpers import auth, count, document_row, event_rows, outcome, send_event, upsert, withdraw

OPS = "Payment terms: net 30 days."


def test_valid_upsert_is_applied_and_stored(client, tokens, db):
    response = send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))
    assert response.status_code == 201
    assert response.json() == {"status": "applied", "event_id": "e1", "document_id": "d1", "revision": 1}
    assert document_row(db, "alder", "d1") == (1, False, "Kite Bearings", "operations", OPS)
    assert event_rows(db, "alder") == [("e1", "d1", 1, "applied")]


def test_valid_withdrawal_leaves_a_tombstone_without_content(client, tokens, db):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))
    assert outcome(send_event(client, tokens["alder_feed"], withdraw("e2", "d1", 2))) == (201, "applied")
    assert document_row(db, "alder", "d1") == (2, True, None, None, None)


def test_withdrawal_as_first_event_creates_a_tombstone(client, tokens, db):
    assert outcome(send_event(client, tokens["alder_feed"], withdraw("e1", "d1", 4))) == (201, "applied")
    assert document_row(db, "alder", "d1") == (4, True, None, None, None)


def test_retry_same_event_same_payload(client, tokens, db):
    body = upsert("e1", "d1", 1)
    send_event(client, tokens["alder_feed"], body)
    again = send_event(client, tokens["alder_feed"], body)
    assert again.status_code == 200
    assert again.json() == {"status": "retry", "event_id": "e1", "document_id": "d1", "revision": 1,
                            "original_status": "applied"}
    assert count(db, "events") == 1  # nothing was reapplied or re-recorded


def test_retry_ignores_json_key_order(client, tokens, db):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))
    reordered = json.dumps(dict(reversed(list(upsert("e1", "d1", 1).items()))))
    response = client.post("/events", content=reordered,
                           headers={**auth(tokens["alder_feed"]), "Content-Type": "application/json"})
    assert outcome(response) == (200, "retry")


def test_retry_of_a_stale_event_reports_its_original_status(client, tokens):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 3))
    stale = upsert("e2", "d1", 2)
    assert outcome(send_event(client, tokens["alder_feed"], stale)) == (200, "stale")
    again = send_event(client, tokens["alder_feed"], stale)
    assert outcome(again) == (200, "retry") and again.json()["original_status"] == "stale"


def test_same_event_id_with_changed_payload_is_409_and_changes_nothing(client, tokens, db):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))
    for changed in (upsert("e1", "d1", 1, excerpt="Payment terms: net 99 days."),
                    upsert("e1", "d1", 2),
                    upsert("e1", "other-doc", 1)):
        assert outcome(send_event(client, tokens["alder_feed"], changed)) == (409, "event_id_conflict")
    assert document_row(db, "alder", "d1") == (1, False, "Kite Bearings", "operations", OPS)
    assert document_row(db, "alder", "other-doc") is None
    assert count(db, "events") == 1


def test_same_event_id_in_different_companies_is_independent(client, tokens, db):
    a = send_event(client, tokens["alder_feed"], upsert("evt-001", "terms-01", 1, excerpt="Payment terms: net 30 days."))
    b = send_event(client, tokens["birch_feed"], upsert("evt-001", "terms-01", 1, excerpt="Payment terms: net 90 days."))
    assert (outcome(a), outcome(b)) == ((201, "applied"), (201, "applied"))
    assert document_row(db, "alder", "terms-01")[4].endswith("30 days.")
    assert document_row(db, "birch", "terms-01")[4].endswith("90 days.")


def test_same_revision_same_business_fields_is_duplicate_revision(client, tokens, db):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))
    response = send_event(client, tokens["alder_feed"], upsert("e2", "d1", 1))
    assert outcome(response) == (200, "duplicate_revision")
    assert event_rows(db, "alder") == [("e1", "d1", 1, "applied"), ("e2", "d1", 1, "duplicate_revision")]
    assert document_row(db, "alder", "d1")[0] == 1
    # and a retry of the duplicate is a retry
    assert outcome(send_event(client, tokens["alder_feed"], upsert("e2", "d1", 1))) == (200, "retry")


def test_same_revision_different_business_fields_is_409(client, tokens, db):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))
    for different in (upsert("e2", "d1", 1, excerpt="Payment terms: net 45 days."),
                      upsert("e3", "d1", 1, supplier="Someone Else"),
                      upsert("e4", "d1", 1, visibility="finance"),
                      withdraw("e5", "d1", 1)):
        assert outcome(send_event(client, tokens["alder_feed"], different)) == (409, "revision_conflict")
    assert event_rows(db, "alder") == [("e1", "d1", 1, "applied")]  # a 409 records nothing


def test_revision_conflict_is_detected_even_when_that_revision_is_already_stale(client, tokens, db):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 3))
    assert outcome(send_event(client, tokens["alder_feed"], upsert("e2", "d1", 2))) == (200, "stale")
    # revision 2 is stale, but a different version of revision 2 must still be refused
    clash = upsert("e3", "d1", 2, excerpt="Payment terms: net 61 days.")
    assert outcome(send_event(client, tokens["alder_feed"], clash)) == (409, "revision_conflict")
    # and the same content under a new ID at the stale revision is a duplicate_revision
    assert outcome(send_event(client, tokens["alder_feed"], upsert("e4", "d1", 2))) == (200, "duplicate_revision")
    assert document_row(db, "alder", "d1")[0] == 3


def test_older_revision_is_stale_and_leaves_state_alone(client, tokens, db):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 3, excerpt="Payment terms: net 45 days."))
    response = send_event(client, tokens["alder_feed"], upsert("e2", "d1", 2, excerpt="Payment terms: net 60 days."))
    assert outcome(response) == (200, "stale")
    assert document_row(db, "alder", "d1")[0] == 3 and document_row(db, "alder", "d1")[4].endswith("45 days.")
    assert ("e2", "d1", 2, "stale") in event_rows(db, "alder")


def test_higher_revision_replaces_current_state(client, tokens, db):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))
    new = upsert("e2", "d1", 5, supplier="Kite Bearings", visibility="finance", excerpt="Payment terms: net 45 days.")
    assert outcome(send_event(client, tokens["alder_feed"], new)) == (201, "applied")
    assert document_row(db, "alder", "d1") == (5, False, "Kite Bearings", "finance", "Payment terms: net 45 days.")


def test_higher_revision_withdrawal_then_stale_update_stays_withdrawn(client, tokens, db):
    """The brief's headline case, exactly as in the fixture (terms-03)."""
    results = [outcome(send_event(client, tokens["alder_feed"], withdraw("evt-006", "terms-03", 4))),
               outcome(send_event(client, tokens["alder_feed"], upsert("evt-007", "terms-03", 3, supplier="Finch Metals")))]
    assert results == [(201, "applied"), (200, "stale")]
    assert document_row(db, "alder", "terms-03") == (4, True, None, None, None)
    assert event_rows(db, "alder", "terms-03") == [("evt-006", "terms-03", 4, "applied"), ("evt-007", "terms-03", 3, "stale")]


def test_higher_upsert_restores_a_withdrawn_document(client, tokens, db):
    send_event(client, tokens["alder_feed"], withdraw("e1", "d1", 4))
    assert outcome(send_event(client, tokens["alder_feed"], upsert("e2", "d1", 5))) == (201, "applied")
    assert document_row(db, "alder", "d1") == (5, False, "Kite Bearings", "operations", OPS)


def test_a_withdrawn_document_can_be_withdrawn_again_only_by_a_higher_revision(client, tokens, db):
    send_event(client, tokens["alder_feed"], withdraw("e1", "d1", 4))
    assert outcome(send_event(client, tokens["alder_feed"], withdraw("e2", "d1", 4))) == (200, "duplicate_revision")
    assert outcome(send_event(client, tokens["alder_feed"], withdraw("e3", "d1", 2))) == (200, "stale")
    assert document_row(db, "alder", "d1")[0] == 4


def test_malformed_input_is_4xx_and_changes_nothing(client, tokens, db):
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))
    before = (count(db, "events"), document_row(db, "alder", "d1"))
    headers = {**auth(tokens["alder_feed"]), "Content-Type": "application/json"}
    bad_bodies = [b"{not json", b"[]", b'"text"', b"null", b"", b'{"a":1,"a":2}', b"NaN",
                  json.dumps({**upsert("e2", "d1", 2), "revision": True}).encode(),
                  json.dumps({**upsert("e2", "d1", 2), "revision": 2.0}).encode(),
                  json.dumps({**upsert("e2", "d1", 2), "visibility": "public"}).encode(),
                  json.dumps({**upsert("e2", "d1", 2), "extra": "x"}).encode(),
                  json.dumps({**withdraw("e2", "d1", 2), "supplier": "Kite Bearings"}).encode(),
                  json.dumps({**upsert("e2", "d1", 2), "excerpt": "a\u0000b"}).encode()]
    for body in bad_bodies:
        response = client.post("/events", content=body, headers=headers)
        assert 400 <= response.status_code < 500, body
    assert (count(db, "events"), document_row(db, "alder", "d1")) == before


def test_error_responses_never_echo_the_excerpt(client, tokens):
    secret = "TOP-SECRET-CONTRACT-TEXT"
    send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1, excerpt=secret))
    for body in (upsert("e1", "d1", 1, excerpt=secret + " changed"),          # 409
                 {**upsert("e2", "d1", 2, excerpt=secret), "revision": "x"}):  # 422
        response = send_event(client, tokens["alder_feed"], body)
        assert response.status_code in (409, 422) and secret not in response.text


def test_failed_database_write_rolls_back_the_event_row(client, tokens, db, monkeypatch):
    """Atomicity: if the document update fails, the event row must not survive."""
    from app import events

    def boom(*args, **kwargs):
        raise RuntimeError("simulated failure after the event was decided")

    monkeypatch.setattr(events, "_apply_to_document", boom)
    response = send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))
    assert response.status_code == 500 and response.json()["error"]["code"] == "internal_error"
    assert count(db, "events") == 0 and count(db, "documents") == 0
    monkeypatch.undo()
    # a retry of the very same request now succeeds cleanly
    assert outcome(send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1))) == (201, "applied")


def test_the_fixture_sequence_end_state(client, tokens, db):
    """Replay the 12 fixture lines through the API and check the final database."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    feeds = {"alder_feed": tokens["alder_feed"], "birch_feed": tokens["birch_feed"]}
    got = []
    for line in (root / "events.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        got.append(outcome(send_event(client, feeds[record["feed"]], record["event"])))
    assert got == [(201, "applied"), (201, "applied"), (201, "applied"), (200, "stale"), (200, "retry"),
                   (200, "duplicate_revision"), (201, "applied"), (201, "applied"), (200, "stale"),
                   (201, "applied"), (201, "applied"), (409, "revision_conflict")]
    assert document_row(db, "alder", "terms-01")[:2] == (3, False)
    assert document_row(db, "alder", "terms-03") == (4, True, None, None, None)
    assert count(db, "events") == 10  # 12 requests minus the 409 (never recorded) minus the retry (not re-recorded)
    assert [r[3] for r in event_rows(db, "alder")].count("duplicate_revision") == 1

"""POST /answers: scoping, visibility, evidence. Real PostgreSQL; data is created through /events."""
import json
from pathlib import Path

import pytest

from helpers import ask, auth, send_event, upsert, withdraw

NO_EVIDENCE = {"status": "insufficient_evidence", "citations": []}


def feed(client, tokens, company, *events):
    for event in events:
        assert send_event(client, tokens[company + "_feed"], event).status_code in (200, 201)


def cite(document_id, revision, days):
    return {"document_id": document_id, "revision": revision, "evidence": "Payment terms: net %d days." % days}


def test_answered_with_exact_citation(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "terms-01", 1, excerpt="Alder purchase schedule.\nPayment terms: net 30 days."))
    response = ask(client, tokens["alder_ops_reader"], "Kite Bearings")
    assert response.status_code == 200
    assert response.json() == {"status": "answered", "net_days": 30, "citations": [cite("terms-01", 1, 30)]}


@pytest.mark.parametrize("question", ["What are the payment terms?", "what are the payment terms?",
                                      "  WHAT ARE THE PAYMENT TERMS?  ", "\nWhat are the payment terms?\t"])
def test_question_matching_ignores_case_and_surrounding_whitespace(client, tokens, question):
    feed(client, tokens, "alder", upsert("e1", "d1", 1))
    assert ask(client, tokens["alder_ops_reader"], "Kite Bearings", question).json()["status"] == "answered"


def test_unsupported_question_is_a_documented_422(client, tokens):
    response = ask(client, tokens["alder_ops_reader"], "Kite Bearings", "What is the delivery date?")
    assert response.status_code == 422 and response.json()["error"]["code"] == "unsupported_question"


@pytest.mark.parametrize("supplier", ["kite bearings", "KITE BEARINGS", "  Kite Bearings  ", "\tkItE bEaRiNgS\n"])
def test_supplier_matching_ignores_case_and_surrounding_whitespace(client, tokens, supplier):
    feed(client, tokens, "alder", upsert("e1", "d1", 1))
    assert ask(client, tokens["alder_ops_reader"], supplier).json()["status"] == "answered"


@pytest.mark.parametrize("supplier", ["Kite", "Kite Bearing", "Bearings", "Kite Bearings Ltd", "Kite  Bearings", "K%", "Kite_Bearings", ".*"])
def test_supplier_matching_is_exact_not_substring_or_pattern(client, tokens, supplier):
    feed(client, tokens, "alder", upsert("e1", "d1", 1))
    assert ask(client, tokens["alder_finance_reader"], supplier).json() == NO_EVIDENCE


def test_supplier_stored_with_odd_case_and_spaces_still_matches(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "d1", 1, supplier="  KITE bearings "))
    assert ask(client, tokens["alder_ops_reader"], "kite BEARINGS").json()["status"] == "answered"


def test_operations_sees_only_operations_documents_finance_sees_both(client, tokens):
    feed(client, tokens, "alder",
         upsert("e1", "d-ops", 1, visibility="operations", excerpt="Payment terms: net 30 days."),
         upsert("e2", "d-fin", 1, visibility="finance", excerpt="Payment terms: net 45 days."))
    ops = ask(client, tokens["alder_ops_reader"], "Kite Bearings").json()
    fin = ask(client, tokens["alder_finance_reader"], "Kite Bearings").json()
    assert ops == {"status": "answered", "net_days": 30, "citations": [cite("d-ops", 1, 30)]}
    assert fin["status"] == "conflicting_evidence"
    assert fin["citations"] == [cite("d-fin", 1, 45), cite("d-ops", 1, 30)]


def test_no_fallback_to_an_older_accessible_revision(client, tokens):
    """Latest revision is finance-only; an older ops revision exists. Ops must get NOTHING."""
    feed(client, tokens, "alder",
         upsert("e1", "d1", 1, visibility="operations", excerpt="Payment terms: net 30 days."),
         upsert("e2", "d1", 2, visibility="finance", excerpt="Payment terms: net 45 days."))
    assert ask(client, tokens["alder_ops_reader"], "Kite Bearings").json() == NO_EVIDENCE
    fin = ask(client, tokens["alder_finance_reader"], "Kite Bearings").json()
    assert fin == {"status": "answered", "net_days": 45, "citations": [cite("d1", 2, 45)]}


def test_stale_finance_event_does_not_hide_the_current_ops_revision(client, tokens):
    feed(client, tokens, "alder",
         upsert("e1", "d1", 5, visibility="operations", excerpt="Payment terms: net 30 days."),
         upsert("e2", "d1", 2, visibility="finance", excerpt="Payment terms: net 45 days."))  # stale
    assert ask(client, tokens["alder_ops_reader"], "Kite Bearings").json()["net_days"] == 30


def test_withdrawn_documents_never_contribute_evidence(client, tokens):
    feed(client, tokens, "alder",
         upsert("e1", "d1", 1), withdraw("e2", "d1", 2))
    for who in ("alder_ops_reader", "alder_finance_reader"):
        assert ask(client, tokens[who], "Kite Bearings").json() == NO_EVIDENCE
    # a later, higher upsert brings it back
    feed(client, tokens, "alder", upsert("e3", "d1", 3, excerpt="Payment terms: net 15 days."))
    assert ask(client, tokens["alder_ops_reader"], "Kite Bearings").json()["net_days"] == 15


def test_withdrawal_hides_older_revisions_and_late_arrivals(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "d1", 1), upsert("e2", "d1", 2), withdraw("e3", "d1", 3))
    # a delayed upsert below the tombstone is recorded as stale and must not bring anything back
    assert send_event(client, tokens["alder_feed"], upsert("e4", "d1", 2, excerpt="Payment terms: net 99 days.")).status_code == 409
    assert send_event(client, tokens["alder_feed"], upsert("e5", "d1", 1)).status_code == 200  # duplicate of r1
    for who in ("alder_ops_reader", "alder_finance_reader"):
        assert ask(client, tokens[who], "Kite Bearings").json() == NO_EVIDENCE


def test_no_valid_evidence_line(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "terms-04", 1, supplier="Cedar Components",
         excerpt="A review was requested 10 days ago. Payment terms will be confirmed later."))
    assert ask(client, tokens["alder_finance_reader"], "Cedar Components").json() == NO_EVIDENCE


def test_matching_terms_across_documents_are_answered_with_all_citations(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "d1", 1), upsert("e2", "d2", 1, visibility="finance"))
    assert ask(client, tokens["alder_finance_reader"], "Kite Bearings").json() == {
        "status": "answered", "net_days": 30, "citations": [cite("d1", 1, 30), cite("d2", 1, 30)]}


def test_conflicting_terms_choose_no_value(client, tokens):
    feed(client, tokens, "alder",
         upsert("e1", "terms-01", 3, visibility="finance", excerpt="Payment terms: net 45 days."),
         upsert("e2", "terms-02", 1, excerpt="Payment terms: net 30 days."))
    body = ask(client, tokens["alder_finance_reader"], "Kite Bearings").json()
    assert body == {"status": "conflicting_evidence", "citations": [cite("terms-01", 3, 45), cite("terms-02", 1, 30)]}
    assert "net_days" not in body


def test_conflict_inside_one_excerpt(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "d1", 1,
         excerpt="Payment terms: net 30 days.\nPayment terms: net 60 days."))
    assert ask(client, tokens["alder_ops_reader"], "Kite Bearings").json()["status"] == "conflicting_evidence"


def test_a_newer_revision_only_replaces_its_own_document(client, tokens):
    feed(client, tokens, "alder",
         upsert("e1", "d1", 1, excerpt="Payment terms: net 30 days."),
         upsert("e2", "d2", 1, excerpt="Payment terms: net 30 days."),
         upsert("e3", "d1", 2, excerpt="Payment terms: net 60 days."))
    body = ask(client, tokens["alder_ops_reader"], "Kite Bearings").json()
    assert body["status"] == "conflicting_evidence"
    assert body["citations"] == [cite("d1", 2, 60), cite("d2", 1, 30)]  # d1 r1 is gone; d2 untouched


def test_changing_a_documents_supplier_moves_it_away_from_the_old_supplier(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "d1", 1, supplier="Kite Bearings"),
         upsert("e2", "d1", 2, supplier="Finch Metals"))
    assert ask(client, tokens["alder_ops_reader"], "Kite Bearings").json() == NO_EVIDENCE
    assert ask(client, tokens["alder_ops_reader"], "Finch Metals").json()["status"] == "answered"


def test_no_cross_company_leakage(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "terms-01", 1, excerpt="Payment terms: net 30 days."))
    feed(client, tokens, "birch", upsert("e1", "terms-01", 1, excerpt="Payment terms: net 90 days."),
         upsert("e2", "birch-only", 1, supplier="Birch Only Ltd", excerpt="Payment terms: net 10 days."))
    assert ask(client, tokens["alder_finance_reader"], "Kite Bearings").json()["net_days"] == 30
    assert ask(client, tokens["birch_finance_reader"], "Kite Bearings").json()["net_days"] == 90
    assert ask(client, tokens["alder_finance_reader"], "Birch Only Ltd").json() == NO_EVIDENCE
    assert ask(client, tokens["alder_finance_reader"], "Kite Bearings").text.count("90") == 0


def test_unknown_and_inaccessible_suppliers_look_identical(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "d1", 1, supplier="Wren Plastics", visibility="finance",
                                         excerpt="Payment terms: net 75 days."))
    inaccessible = ask(client, tokens["alder_ops_reader"], "Wren Plastics")
    unknown = ask(client, tokens["alder_ops_reader"], "No Such Supplier")
    other_company = ask(client, tokens["birch_finance_reader"], "Wren Plastics")
    for response in (inaccessible, unknown, other_company):
        assert (response.status_code, response.json()) == (200, NO_EVIDENCE)
    assert inaccessible.content == unknown.content == other_company.content  # byte-identical


def test_cited_line_is_exact_and_nothing_else_from_the_excerpt_is_returned(client, tokens):
    feed(client, tokens, "alder", upsert("e1", "d1", 1,
         excerpt="Confidential preamble: do not share.\nPayment terms: net 30 days.\nTrailing secret note."))
    response = ask(client, tokens["alder_ops_reader"], "Kite Bearings")
    assert response.json()["citations"] == [cite("d1", 1, 30)]
    assert "preamble" not in response.text and "secret" not in response.text


def test_answers_input_validation(client, tokens):
    h = auth(tokens["alder_ops_reader"])
    for body in ({}, {"supplier": "Kite"}, {"question": "What are the payment terms?"},
                 {"supplier": "Kite", "question": "What are the payment terms?", "company": "birch"},
                 {"supplier": "  ", "question": "What are the payment terms?"}, []):
        assert client.post("/answers", json=body, headers=h).status_code == 422


def test_fixture_expected_answer_table(client, tokens):
    """The nine expected answers from the brief, against the real fixture."""
    root = Path(__file__).resolve().parent.parent
    for line in (root / "events.jsonl").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        send_event(client, tokens[record["feed"]], record["event"])
    table = [
        ("alder_finance_reader", "Kite Bearings", "conflicting_evidence", None),
        ("alder_ops_reader", "Kite Bearings", "answered", 30),
        ("birch_ops_reader", "Kite Bearings", "answered", 90),
        ("birch_finance_reader", "Kite Bearings", "answered", 90),
        ("alder_finance_reader", "Finch Metals", "insufficient_evidence", None),
        ("alder_ops_reader", "Finch Metals", "insufficient_evidence", None),
        ("alder_finance_reader", "Cedar Components", "insufficient_evidence", None),
        ("alder_finance_reader", "Wren Plastics", "answered", 75),
        ("alder_ops_reader", "Wren Plastics", "insufficient_evidence", None),
    ]
    for who, supplier, status, days in table:
        body = ask(client, tokens[who], supplier).json()
        assert (body["status"], body.get("net_days")) == (status, days), (who, supplier)
    conflict = ask(client, tokens["alder_finance_reader"], "Kite Bearings").json()["citations"]
    assert conflict == [cite("terms-01", 3, 45), cite("terms-02", 1, 30)]
    assert ask(client, tokens["alder_ops_reader"], "Kite Bearings").json()["citations"] == [cite("terms-02", 1, 30)]

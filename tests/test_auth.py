"""Authentication and role checks. Real PostgreSQL (credentials live in the database)."""
import pytest

from helpers import ask, auth, count, document_row, send_event, upsert


def test_missing_token_is_401_on_both_endpoints(client):
    for path in ("/events", "/answers"):
        response = client.post(path, json={})
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthorized"
        assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("header", ["Bearer nope", "Bearer ", "Bearer", "Basic abc", "abc", ""])
def test_invalid_or_malformed_authorization_header_is_401(client, header):
    response = client.post("/events", json=upsert("e1", "d1", 1), headers={"Authorization": header})
    assert response.status_code == 401


def test_revoked_token_is_401(client, extra_credential):
    token = extra_credential("alder", "alder_revoked_feed", "feed", revoked=True)
    assert send_event(client, token, upsert("e1", "d1", 1)).status_code == 401


def test_unauthenticated_request_is_401_before_the_body_is_looked_at(client):
    response = client.post("/events", content=b"{not json", headers={"Content-Type": "application/json"})
    assert response.status_code == 401


def test_feed_token_cannot_ask_answers(client, tokens):
    response = ask(client, tokens["alder_feed"], "Kite Bearings")
    assert response.status_code == 403 and response.json()["error"]["code"] == "forbidden"


@pytest.mark.parametrize("identity", ["alder_ops_reader", "alder_finance_reader", "birch_ops_reader", "birch_finance_reader"])
def test_reader_tokens_cannot_ingest_events(client, tokens, db, identity):
    response = send_event(client, tokens[identity], upsert("e1", "d1", 1))
    assert response.status_code == 403
    assert count(db, "events") == 0 and count(db, "documents") == 0  # nothing was written


def test_forbidden_wins_over_validation_errors(client, tokens):
    assert client.post("/events", json={"garbage": 1}, headers=auth(tokens["alder_ops_reader"])).status_code == 403


def test_company_comes_from_the_credential_not_the_body(client, tokens, db):
    # A body naming another company is rejected outright...
    body = {**upsert("e1", "d1", 1), "company": "birch"}
    assert send_event(client, tokens["alder_feed"], body).status_code == 422
    # ...and a normal event lands in the company that owns the credential.
    assert send_event(client, tokens["alder_feed"], upsert("e1", "d1", 1)).status_code == 201
    assert document_row(db, "alder", "d1") is not None
    assert document_row(db, "birch", "d1") is None


def test_endpoints_do_not_expose_docs_or_openapi(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_error_shape_is_consistent(client):
    for response in (client.get("/nothing"), client.post("/events", json={})):
        body = response.json()
        assert set(body) == {"error"} and {"code", "message"} <= set(body["error"])

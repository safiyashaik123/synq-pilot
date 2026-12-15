"""Small helpers shared by the test files."""


def auth(token):
    return {"Authorization": "Bearer " + token}


def upsert(event_id, document_id, revision, supplier="Kite Bearings", visibility="operations",
           excerpt="Payment terms: net 30 days."):
    return {"event_id": event_id, "document_id": document_id, "revision": revision, "operation": "upsert",
            "supplier": supplier, "visibility": visibility, "excerpt": excerpt}


def withdraw(event_id, document_id, revision):
    return {"event_id": event_id, "document_id": document_id, "revision": revision, "operation": "withdraw"}


def send_event(client, token, body):
    return client.post("/events", json=body, headers=auth(token))


def ask(client, token, supplier, question="What are the payment terms?"):
    return client.post("/answers", json={"supplier": supplier, "question": question}, headers=auth(token))


def outcome(response):
    """(HTTP status, machine-readable outcome) of any API response."""
    body = response.json()
    return response.status_code, body["status"] if response.is_success else body["error"]["code"]


def document_row(db, company, document_id):
    """(current_revision, withdrawn, supplier, visibility, excerpt) or None."""
    return db.execute(
        "SELECT d.current_revision, d.withdrawn, d.supplier, d.visibility, d.excerpt "
        "FROM documents d JOIN companies c ON c.id = d.company_id WHERE c.slug = %s AND d.document_id = %s",
        (company, document_id)).fetchone()


def event_rows(db, company, document_id=None):
    """[(event_id, document_id, revision, outcome)] in commit order."""
    query = ("SELECT e.event_id, e.document_id, e.revision, e.outcome FROM events e "
             "JOIN companies c ON c.id = e.company_id WHERE c.slug = %s")
    params = [company]
    if document_id is not None:
        query += " AND e.document_id = %s"
        params.append(document_id)
    return db.execute(query + " ORDER BY e.id", params).fetchall()


def count(db, table):
    return db.execute("SELECT count(*) FROM " + table).fetchone()[0]

"""POST /answers: "What are the payment terms?" for one supplier, with evidence.

Deterministic, no model. The order of operations is the whole point:

  1. Load the LATEST state of every live document of this company that matches the supplier.
     (The documents table only ever holds the latest revision, and withdrawn documents are
     excluded here. So there is no older revision to fall back to, by construction.)
  2. THEN drop the documents this reader's role may not see.
  3. Pull exact 'Payment terms: net N days.' lines out of what is left.

Because step 2 happens after step 1, a finance-only latest revision hides its document from
an operations reader completely. Its older operations revision is not consulted.
"""
import re

# The line must match in full: exact wording, capitalisation, spacing and final full stop.
# [0-9] (not \d) so that only ASCII digits count. Leading zeros are allowed ("net 030 days."
# means 30); the value must be greater than zero.
TERMS_LINE = re.compile(r"Payment terms: net ([0-9]+) days\.")

VISIBLE_TO = {
    "operations": frozenset({"operations"}),
    "finance": frozenset({"operations", "finance"}),
}

# lower(btrim(...)) on BOTH sides, so the comparison uses the same function on each side and
# matches the index created in migration 0002 (documents_supplier_lookup_idx).
LATEST_DOCUMENTS_SQL = """
SELECT document_id, current_revision, visibility, excerpt
FROM documents
WHERE company_id = %s
  AND NOT withdrawn
  AND lower(btrim(supplier)) = lower(btrim(%s::text))
"""


def extract_terms(excerpt):
    """Return [(exact_line, net_days)] for every valid payment-terms line in the excerpt.
    Lines are split on \\n only (a trailing \\r is ignored), so the cited line is exactly
    what is stored."""
    found = []
    for line in excerpt.split("\n"):
        if line.endswith("\r"):
            line = line[:-1]
        match = TERMS_LINE.fullmatch(line)
        if match is None:
            continue
        try:
            net_days = int(match.group(1))
        except ValueError:  # a absurdly long run of digits; treat as not a valid term
            continue
        if net_days > 0:
            found.append((line, net_days))
    return found


def answer_payment_terms(pool, company_id, role, supplier):
    with pool.connection() as conn:  # one SELECT: a single consistent snapshot
        latest = conn.execute(LATEST_DOCUMENTS_SQL, (company_id, supplier)).fetchall()

    allowed = VISIBLE_TO[role]
    visible = sorted((doc for doc in latest if doc[2] in allowed), key=lambda doc: doc[0])

    citations = []
    values = set()
    for document_id, revision, _visibility, excerpt in visible:
        for line, net_days in extract_terms(excerpt):
            citations.append({"document_id": document_id, "revision": revision, "evidence": line})
            values.add(net_days)

    # "Supplier unknown", "only inaccessible documents" and "no valid line" all end up
    # here with the identical response, so the answer reveals nothing about hidden documents.
    if not citations:
        return {"status": "insufficient_evidence", "citations": []}
    if len(values) == 1:
        return {"status": "answered", "net_days": values.pop(), "citations": citations}
    return {"status": "conflicting_evidence", "citations": citations}  # no value is chosen

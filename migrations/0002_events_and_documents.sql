-- 0002_events_and_documents.sql
-- The feed log (events) and the current state of each document (documents).
-- Every row carries company_id, so two companies can reuse the same event IDs,
-- document IDs and supplier names without ever touching each other's rows.

-- events: append-only log. One row per accepted event, whatever its outcome.
CREATE TABLE events (
    id          bigint      GENERATED ALWAYS AS IDENTITY,   -- order in which events were committed
    company_id  integer     NOT NULL,
    event_id    text        NOT NULL,
    document_id text        NOT NULL,
    revision    bigint      NOT NULL,
    operation   text        NOT NULL,
    payload     jsonb       NOT NULL,   -- the full event as received (used to tell a retry from a conflict)
    business    jsonb       NOT NULL,   -- only operation/supplier/visibility/excerpt (used for revision conflicts)
    outcome     text        NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT events_pkey PRIMARY KEY (id),
    CONSTRAINT events_company_fk FOREIGN KEY (company_id) REFERENCES companies (id),
    -- event_id is unique WITHIN a company, not globally.
    CONSTRAINT events_company_event_key UNIQUE (company_id, event_id),
    CONSTRAINT events_event_id_not_blank_chk CHECK (btrim(event_id) <> ''),
    CONSTRAINT events_document_id_not_blank_chk CHECK (btrim(document_id) <> ''),
    CONSTRAINT events_revision_positive_chk CHECK (revision > 0),
    CONSTRAINT events_operation_chk CHECK (operation IN ('upsert', 'withdraw')),
    CONSTRAINT events_outcome_chk CHECK (outcome IN ('applied', 'stale', 'duplicate_revision')),
    -- the stored columns must agree with the stored payload
    CONSTRAINT events_payload_matches_columns_chk
        CHECK (payload ->> 'event_id' = event_id AND payload ->> 'document_id' = document_id),
    CONSTRAINT events_business_is_object_chk CHECK (jsonb_typeof(business) = 'object')
);

-- The database itself guarantees: for each (company, document, revision) there is
-- exactly ONE "canonical" event (outcome applied or stale). A later event with the
-- same revision and the same business fields is stored as 'duplicate_revision'
-- and is excluded from this index, so those rows may repeat. Different business
-- fields at the same revision is a conflict (HTTP 409) and is never stored.
CREATE UNIQUE INDEX events_canonical_revision_uq
    ON events (company_id, document_id, revision)
    WHERE outcome <> 'duplicate_revision';

-- documents: the CURRENT state only (latest revision wins). Because older
-- revisions are not stored here, /answers cannot accidentally fall back to one.
CREATE TABLE documents (
    company_id       integer     NOT NULL,
    document_id      text        NOT NULL,
    current_revision bigint      NOT NULL,
    withdrawn        boolean     NOT NULL,   -- true = tombstone: blocks delayed lower revisions
    supplier         text,
    visibility       text,
    excerpt          text,
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT documents_pkey PRIMARY KEY (company_id, document_id),
    CONSTRAINT documents_company_fk FOREIGN KEY (company_id) REFERENCES companies (id),
    CONSTRAINT documents_document_id_not_blank_chk CHECK (btrim(document_id) <> ''),
    CONSTRAINT documents_revision_positive_chk CHECK (current_revision > 0),
    CONSTRAINT documents_visibility_chk CHECK (visibility IS NULL OR visibility IN ('operations', 'finance')),
    -- A withdrawn document keeps NO content; a live document must have all of it.
    CONSTRAINT documents_state_shape_chk CHECK (
        (withdrawn
            AND supplier IS NULL AND visibility IS NULL AND excerpt IS NULL)
        OR
        (NOT withdrawn
            AND supplier   IS NOT NULL AND btrim(supplier) <> ''
            AND visibility IS NOT NULL
            AND excerpt    IS NOT NULL AND btrim(excerpt)  <> '')
    )
);

-- Supports the /answers lookup: "this company, this supplier (trimmed,
-- case-insensitive), live documents only".
CREATE INDEX documents_supplier_lookup_idx
    ON documents (company_id, lower(btrim(supplier)))
    WHERE NOT withdrawn;

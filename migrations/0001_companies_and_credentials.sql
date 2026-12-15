-- 0001_companies_and_credentials.sql
-- Who the callers are. Do NOT add BEGIN/COMMIT here: the migration runner wraps
-- every file in its own transaction.

CREATE TABLE companies (
    id   integer GENERATED ALWAYS AS IDENTITY,
    slug text    NOT NULL,
    name text    NOT NULL,
    CONSTRAINT companies_pkey PRIMARY KEY (id),
    CONSTRAINT companies_slug_key UNIQUE (slug),
    CONSTRAINT companies_slug_format_chk CHECK (slug ~ '^[a-z][a-z0-9_]*$'),
    CONSTRAINT companies_name_not_blank_chk CHECK (btrim(name) <> '')
);

-- One row per API credential. The plaintext token is never stored: only its
-- SHA-256 hash (always exactly 32 bytes). The company and role live HERE, on the
-- server, so a request can never choose its own company.
CREATE TABLE api_credentials (
    id         integer     GENERATED ALWAYS AS IDENTITY,
    company_id integer     NOT NULL,
    identity   text        NOT NULL,
    role       text        NOT NULL,
    key_hash   bytea       NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    CONSTRAINT api_credentials_pkey PRIMARY KEY (id),
    CONSTRAINT api_credentials_company_fk FOREIGN KEY (company_id) REFERENCES companies (id),
    CONSTRAINT api_credentials_key_hash_key UNIQUE (key_hash),
    CONSTRAINT api_credentials_identity_not_blank_chk CHECK (btrim(identity) <> ''),
    CONSTRAINT api_credentials_role_chk CHECK (role IN ('feed', 'operations', 'finance')),
    CONSTRAINT api_credentials_key_hash_len_chk CHECK (octet_length(key_hash) = 32)
);

-- At most one ACTIVE credential per identity per company. Revoked rows are kept
-- for history and do not count (that is what the WHERE clause does).
CREATE UNIQUE INDEX api_credentials_active_identity_uq
    ON api_credentials (company_id, identity)
    WHERE revoked_at IS NULL;

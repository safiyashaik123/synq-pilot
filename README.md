# Synq procurement pilot: payment terms with evidence

A small Python service for a manufacturer's procurement team. It ingests a messy document feed
(duplicates, out-of-order revisions, withdrawals, two companies sharing IDs, Finance-only
documents) and answers **"What are the payment terms?"** with the exact source line, or says
plainly that it cannot answer.

Status: Stages 1 and 2 (database, API, tests, fixture replay). Docker, Neon deployment, the
operations note and the video script come in later stages and are not in this README yet.

## Architecture

```
events.jsonl --> scripts/replay_fixture.py --HTTP--> app/main.py (FastAPI, sync endpoints)
                                                       |-- auth.py     bearer token -> sha256 -> api_credentials row -> (company, role)
                                                       |-- schemas.py  strict validation, sanitized errors
                                                       |-- events.py   POST /events: ONE transaction per request
                                                       |-- answers.py  POST /answers: latest revision first, then visibility
                                                       `-- database.py small psycopg pool (autocommit, no prepared statements)
PostgreSQL: companies, api_credentials, events (append-only log), documents (current state only)
```

`migrations/*.sql` are applied only by `scripts/migrate.py`, never at app start-up.

## Setup (Windows PowerShell)

```powershell
cd C:\dev\synq-pilot
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

# databases: one for development, one throwaway for tests
& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -c "CREATE DATABASE synq_dev;" -c "CREATE DATABASE synq_test;"

Copy-Item .env.example .env
notepad .env          # fill in the password on all three URL lines

python scripts\migrate.py
python scripts\seed_credentials.py      # prints six tokens once and saves .demo-credentials.json (git-ignored)
python scripts\verify_stage1.py         # expect: 39 passed, 0 failed
```

## Run the API and replay the fixture

```powershell
# terminal 1
uvicorn app.main:app --host 127.0.0.1 --port 8000

# terminal 2 (fresh database => 12 lines checked against the expected outcomes)
python scripts\replay_fixture.py --base-url http://127.0.0.1:8000
```

Expected on a fresh database (the 409 on the last line is intentional):

```
line  1  alder_feed  evt-001  -> 201 applied
line  2  birch_feed  evt-001  -> 201 applied
line  3  alder_feed  evt-002  -> 201 applied
line  4  alder_feed  evt-003  -> 200 stale
line  5  alder_feed  evt-002  -> 200 retry (original: applied)
line  6  alder_feed  evt-004  -> 200 duplicate_revision
line  7  alder_feed  evt-005  -> 201 applied
line  8  alder_feed  evt-006  -> 201 applied
line  9  alder_feed  evt-007  -> 200 stale
line 10  alder_feed  evt-008  -> 201 applied
line 11  alder_feed  evt-009  -> 201 applied
line 12  alder_feed  evt-010  -> 409 revision_conflict
```

Re-running it is safe: every earlier event comes back as `retry`, and line 12 is a 409 again.
For a clean run, empty the tables: `TRUNCATE events, documents RESTART IDENTITY;`.

## API

All endpoints need `Authorization: Bearer <token>`. Replace the placeholders below with a real
token from your own `.demo-credentials.json`; never paste real tokens into documents or chat.

```powershell
$h = @{ Authorization = "Bearer <FEED_TOKEN>" }
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/events -Headers $h -ContentType "application/json" `
  -Body '{"event_id":"e1","document_id":"d1","revision":1,"operation":"upsert","supplier":"Kite Bearings","visibility":"operations","excerpt":"Payment terms: net 30 days."}'

$r = @{ Authorization = "Bearer <READER_TOKEN>" }
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/answers -Headers $r -ContentType "application/json" `
  -Body '{"supplier":"Kite Bearings","question":"What are the payment terms?"}'
```

### POST /events (feed credential only)

Body: `event_id`, `document_id`, `revision` (positive integer), `operation` (`upsert`|`withdraw`);
on upsert also `supplier`, `visibility` (`operations`|`finance`), `excerpt`; on withdraw those three
must be omitted. Unknown fields (including any `company`) are rejected.

| Outcome | HTTP | Meaning |
|---|---|---|
| `applied` | 201 | Higher revision; document state updated |
| `stale` | 200 | Older revision; recorded, state untouched |
| `retry` | 200 | Same event_id and same contents; nothing reapplied (`original_status` shows the first result) |
| `duplicate_revision` | 200 | New event_id, same document, revision and business fields; recorded, state untouched |
| `event_id_conflict` | 409 | Same event_id, different contents |
| `revision_conflict` | 409 | Same document and revision, different business fields (also when that revision is stale) |

### POST /answers (operations or finance credential)

`{"supplier": "...", "question": "What are the payment terms?"}`. Results: `answered` (with
`net_days` and `citations`), `insufficient_evidence`, or `conflicting_evidence` (citations, no value).
Each citation is `{document_id, revision, evidence}` where `evidence` is the exact stored line.
Any other question is **422 `unsupported_question`**.

### Errors

Always `{"error": {"code", "message", "details"?}}` with fixed messages. 400 invalid JSON, 401 missing/unknown/revoked
token, 403 wrong role, 409 conflicts, 413 body over 1 MB, 422 validation, 503 database unavailable
(retrying the same request is safe), 500 anything unexpected. No stack traces, SQL, or submitted values.

## Tests

```powershell
python -m pytest -m "not integration"     # 106 fast tests, no database needed (validation, evidence extraction)
python -m pytest -m integration           # the 83 tests that use a real PostgreSQL
python -m pytest                          # everything: 189 tests (the 83 integration tests need TEST_DATABASE_URL, a real PostgreSQL)
python -m pytest tests\test_concurrency.py -s    # concurrency only, prints the real status counts
```

The integration tests use a **real PostgreSQL**; the concurrency tests also use a **real uvicorn
server and real threads/connections**. `TEST_DATABASE_URL` must name a database ending in `_test`
that differs from `DATABASE_URL`; the suite refuses to run otherwise because it wipes that database.

## Design decisions (and why)

- **One transaction per event, guarded by a transaction-scoped advisory lock on (company, document).**
  The first event for a document has no row to lock, so a row lock is not enough. `pg_advisory_xact_lock`
  is released automatically at COMMIT/ROLLBACK and needs no session state, so it is safe behind PgBouncer
  transaction pooling (Neon's pooled endpoint). Relies on the default READ COMMITTED isolation.
- **Database as a second line of defence.** `UNIQUE (company_id, event_id)`, a partial unique index allowing
  one canonical event per (company, document, revision), CHECK constraints on document shape, and
  `WHERE current_revision < new` on the document update. If the locking were ever wrong, the database refuses.
- **Bounded re-run (3 attempts) on a unique violation.** Needed for one case only: the same event_id for two
  different documents takes two different locks, so the UNIQUE constraint decides the winner; re-running the loser
  makes it answer `retry` or 409 instead of a 500.
- **`documents` stores only the latest revision.** Older revisions cannot be returned by accident.
  `/answers` still applies "latest first, visibility second" explicitly.
- **Withdrawal = tombstone row with no content**, so a delayed lower revision is `stale` and cannot revive it.
- **Same event_id, different documents is a 409,** since event_id is unique per company.
- **Strict validation:** booleans, floats and strings are not integers; duplicate JSON keys, NaN, NUL characters
  and unknown fields are rejected; validation errors never echo submitted values.
- **Evidence line must match in full:** `Payment terms: net N days.` Exact case and spacing, ASCII digits,
  N > 0. Leading zeros are accepted (`030` means 30).
- **Sync endpoints, plain SQL, tiny pool.** Easy to follow and no event-loop pitfalls on Windows.
- **No `/docs` or `/openapi.json`:** every endpoint is behind a token.

## Security notes

- Only SHA-256 hashes of tokens are stored. Tokens are printed once at seeding.
- Company and role come from the credential row, never from the request.
- Logs contain only error class names and SQLSTATE codes: no bodies, headers, tokens, excerpts or SQL.
- `.env` and `.demo-credentials.json` are git-ignored. Rotate with `python scripts\seed_credentials.py --rotate`.

## Known limitations

- No rate limiting, token expiry, or audit trail of reads.
- `/answers` supports exactly one question, by design.
- The Alder-finance and Alder-operations answers for the same supplier can differ (finance sees a conflict,
  operations sees 30 days). That follows the visibility rules and leaks nothing, but is worth explaining to users.
- Deployment (Docker, Neon, smoke check, migration rehearsal) and the operations note are not written yet.

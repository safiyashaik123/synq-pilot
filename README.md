# Synq procurement pilot: payment terms with evidence

A small Python service for a manufacturer's procurement team. It ingests a messy document feed
(duplicates, out-of-order revisions, withdrawals, two companies sharing IDs, Finance-only
documents) and answers **"What are the payment terms?"** with the exact source line, or says
plainly that it cannot answer.

## Status: what is done and what is not

| | State |
|---|---|
| API, database, migrations, fixture replay, tests | Done. Tested locally on PostgreSQL 16 (Python 3.11, 3.12 and 3.13) |
| Container files (`Dockerfile`, `.dockerignore`) | Written and checked by tests. **The image has not been built yet**: no Docker daemon was available |
| Tested against Neon | **Not yet** |
| Deployed to Render | **Not yet** |

The deployment sections below are instructions for steps that have not been performed.

## Architecture

```
events.jsonl --> scripts/replay_fixture.py --HTTP--> app/main.py (FastAPI, sync endpoints)
                                                       |-- config.py          validated settings, one-line errors
                                                       |-- logging_config.py  scrubs secrets from every log line
                                                       |-- auth.py            bearer token -> sha256 -> api_credentials row -> (company, role)
                                                       |-- schemas.py         strict validation, sanitized errors
                                                       |-- events.py          POST /events: ONE transaction per request
                                                       |-- answers.py         POST /answers: latest revision first, then visibility
                                                       `-- database.py        small psycopg pool (autocommit, no prepared statements)
PostgreSQL: companies, api_credentials, events (append-only log), documents (current state only)
```

`migrations/*.sql` are applied only by `scripts/migrate.py`, never at app start-up.

## Setup (Windows PowerShell)

```powershell
cd C:\dev\synq-pilot
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt     # app + tests + replay script (production uses requirements.txt only)

# one database for development, one throwaway database for tests
& "C:\Program Files\PostgreSQL\18\bin\psql.exe" -U postgres -c "CREATE DATABASE synq_dev;" -c "CREATE DATABASE synq_test;"

Copy-Item .env.example .env
notepad .env                    # fill in the password on all three URL lines

python scripts\migrate.py       # apply the migrations
python scripts\seed_credentials.py        # creates six credentials; tokens go to .demo-credentials.json (git-ignored)
python scripts\verify_stage1.py           # expect: 0 failed
```

## Configuration

Read from environment variables; for local work a `.env` file (git-ignored) supplies them. A real
environment variable always wins over the file. `SYNQ_ENV_FILE` names a different file to read
(for example a git-ignored `.env.neon`).

| Variable | Used by | Meaning |
|---|---|---|
| `DATABASE_URL` | the web app | Connection string. On Neon: the **pooled** string (host contains `-pooler`) |
| `DATABASE_URL_DIRECT` | migrate, seed, verify | Connection string. On Neon: the **direct** string. A `-pooler` host is **refused** |
| `TEST_DATABASE_URL` | tests only | A throwaway database whose name ends in `_test` (it is wiped) |
| `POOL_MAX_SIZE` | the web app | Optional, 1 to 50, default 10 |
| `POOL_TIMEOUT_SECONDS` | the web app | Optional, 0.5 to 60, default 10 |
| `PORT` | the container | Port to listen on (hosting platforms set it), default 8000 |
| `SYNQ_ENV_FILE` | everything | Optional: read this file instead of `.env` |
| `ALLOW_DIRECT_NEON` | the web app | Set to `1` (exactly) only to let the app run on a **direct** Neon string on purpose. Without it the app refuses to start, see below |
| `ALLOW_REMOTE_TEST_DATABASE` | tests only | Set to `1` only if the tests should wipe a **remote** database |

A remote database URL must contain `sslmode=require` (Neon's own strings do; `channel_binding=require` is passed through
unchanged). Every connection attempt gives up after **10 seconds** unless the URL sets its own `connect_timeout` (or the
`PGCONNECT_TIMEOUT` variable is set). Paste **only the URL**: surrounding spaces, a trailing newline and one pair of
quotes are removed, but a `psql '...'` command is rejected with a hint (without echoing it). A mistake in any setting
stops the server with one line, for example `Configuration error: POOL_MAX_SIZE must be a whole number
between 1 and 50.`, never a stack trace and never the value that was wrong.

### Pooled or direct connection?

- **The running app uses the pooled connection** (Neon's PgBouncer in transaction mode): many web requests
  share few database connections. The app is written for it: every transaction uses only
  transaction-scoped features (`pg_advisory_xact_lock`, `BEGIN ... COMMIT`), never session state, and prepared
  statements are switched off.
- **Migrations and admin scripts use the direct connection**, as Neon recommends. The scripts refuse a
  pooled host, so the wrong string cannot be used by accident.
- **The app refuses a direct Neon string** in `DATABASE_URL` (a Neon host without `-pooler`): it stops at start-up with one
  line. `ALLOW_DIRECT_NEON=1` overrides this on purpose (the app then logs a warning). Hosts that are not Neon are not affected.
- **The two URLs must be the same database.** If `DATABASE_URL` is also set, `migrate.py` and `seed_credentials.py`
  refuse to change anything when it points at a different database than `DATABASE_URL_DIRECT` (and at least one is
  remote). The pooled and the direct string of one Neon database count as the same. `migrate.py --status` and
  `verify_stage1.py` only warn. Nothing is checked when `DATABASE_URL` is not set. This catches an old variable left in
  your shell, because a real environment variable beats the `.env` file.
- Neon scales idle databases to zero. The pool tests each connection before handing it out and replaces a
  stale one, so the first request after an idle period is slower but succeeds.

## Scripts and their safety rules

```powershell
python scripts\migrate.py [--status] [--confirm-remote]
python scripts\seed_credentials.py [--output FILE] [--rotate] [--show-tokens] [--confirm-remote]
python scripts\verify_stage1.py [--credentials FILE] [--read-only]
python scripts\replay_fixture.py --base-url http://127.0.0.1:8000 [--credentials FILE]
python scripts\check_config.py [--expect local|remote]
python scripts\smoke_check.py --base-url https://<service>.onrender.com --credentials FILE   # or --public-only
```

- `migrate.py`: each migration runs in its own transaction together with the record that it was applied; a
  failure rolls both back. Editing an applied migration is refused (checksum).
- `seed_credentials.py`: only SHA-256 hashes go into the database. Tokens are written to a file (owner-only
  permissions where supported) and **are not printed** unless you pass `--show-tokens`. A **remote** database
  requires `--output`. Inside the project the file must be called `.demo-credentials*.json` (git-ignored); any
  name works outside the project folder. An existing file is never replaced unless you pass `--rotate`.
- `verify_stage1.py`: against a **remote** database it automatically runs read-only and never compares with
  your local credentials file.
- **`--confirm-remote`** (`migrate.py` and `seed_credentials.py`): changing a **remote** database is refused unless you
  pass this flag. Either way the script first prints the target: kind of host (pooled or direct), database, user and
  a short *target id* (a hash of host, port and database, so the same database always shows the same id and the host
  name is never printed). Without the flag nothing is changed and it never connects. At a keyboard you must also type
  the database name. A local database needs no flag, and neither does `migrate.py --status` (it changes nothing). The
  flag does not bypass the pooled-host and SSL refusals. If the target is not the one you meant, check for an old
  `DATABASE_URL_DIRECT` in your shell (real environment variables win over the `.env` file) and which `SYNQ_ENV_FILE`
  is set.
- `check_config.py`: **never connects to anything.** It reads the selected `.env` file and your shell and prints only
  masked facts: for `DATABASE_URL`, `DATABASE_URL_DIRECT` and `TEST_DATABASE_URL` whether each is local, pooled or
  direct, the database and user names, a short *target id*, whether SSL is acceptable, and **where each value comes
  from** (the file, or your shell, which wins and is flagged when it differs from the file). It reports a pooled
  string in the wrong place, a direct Neon string for the app, URLs that point at different databases, and a missing
  `sslmode`. `--expect remote` (or `local`) fails unless both URLs are of that kind. Exit code 0 means no problems.
  Run it before every `migrate.py` or `seed_credentials.py`.
- `smoke_check.py`: checks a **deployed** service from outside and only reads. It prints PASS/FAIL and HTTP statuses,
  never tokens or response bodies: `/health` 200 (it waits for a sleeping free instance), `/ready` 200 (retried while
  the database wakes), no or unknown token on `/answers` and `/events` gives 401, a reader token on `/events` and the
  feed token on `/answers` give 403 (the `/events` checks send an empty `{}` body, so nothing can be stored), and the
  operations and finance readers each get a 200 `/answers` with a valid status. `--public-only` skips the checks that
  need tokens. It needs `httpx`, so run it on your computer (`requirements-dev.txt`), not inside the container.
- Every database message these scripts print is scrubbed, and a remote host is shown only as
  `remote host (pooled)` or `remote host (direct)`.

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

Re-running is safe: every earlier event comes back as `retry`, and line 12 is a 409 again.
For a clean run, empty the tables: `TRUNCATE events, documents RESTART IDENTITY;`.

## Health endpoints (no token needed)

| Endpoint | Meaning | Response |
|---|---|---|
| `GET /health` | The process is up. Never touches the database | `200 {"status":"ok"}` |
| `GET /ready` | Can serve: reads the database, so it also fails if the migrations were never applied. Gives up after 2 seconds | `200 {"status":"ready"}` or `503 {"status":"unavailable"}` |

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
Invoke-RestMethod http://127.0.0.1:8000/ready
```

Both bodies are fixed, so they reveal nothing. When `/ready` fails, the server log shows only the error class
and code (for example `readiness check failed: UndefinedTable sqlstate=42P01` means "not migrated").
Every other endpoint needs a token; `/docs` and `/openapi.json` are switched off.

## API

All other endpoints need `Authorization: Bearer <token>`. Replace the placeholders below with a real token from
your own credentials file; never paste real tokens into documents or chat.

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
python -m pytest -m "not integration"     # 401 tests, no database needed
python -m pytest -m integration           # 125 tests on a real PostgreSQL (needs TEST_DATABASE_URL)
python -m pytest                          # everything: 526 tests
python -m pytest tests\test_concurrency.py -s    # prints the real status counts of the race tests
```

The integration tests use a **real PostgreSQL**; the concurrency tests also use a **real uvicorn server and real
threads and connections**. Some tests start the real scripts and a real server as separate processes.

The suite **wipes** `TEST_DATABASE_URL`, so it refuses to run unless that database: ends in `_test`; is not the
same database as `DATABASE_URL` or `DATABASE_URL_DIRECT` (a pooled and a direct URL of one Neon database count as the
same) and does not share their name; and is on a local host (unless `ALLOW_REMOTE_TEST_DATABASE=1`). Some tests create
and drop their own empty databases; the database user needs the CREATEDB right for those (they skip otherwise).

## Container

The `Dockerfile` builds a production image: Python 3.11, non-root user, runtime requirements only, `app/`, `scripts/`
and `migrations/` copied in (never `.env`, credentials, tests or `.git`), one worker, port from `$PORT`, a `/health`
healthcheck, and `--timeout-graceful-shutdown 20`: on SIGTERM (the platform's stop signal) uvicorn, which is the main
process because of `exec`, stops taking new requests, lets running ones finish for at most 20 seconds, closes the pool and
exits. A request cut off by a later SIGKILL loses nothing: every database change is one transaction. It contains no secret; `DATABASE_URL` is supplied when the container runs. Migrations are **not** run on
start-up.

**This image has not been built yet.** The tests check the Dockerfile statically and run the exact folder layout
and start command it describes, but only a real `docker build` proves the build works. With Docker Desktop installed:

```powershell
docker build -t synq-pilot .

# run it against your local PostgreSQL (inside the container, "localhost" is the container itself)
docker run --rm -p 8000:8000 -e DATABASE_URL="postgresql://postgres:<PASSWORD>@host.docker.internal:5432/synq_dev" synq-pilot

# apply migrations from the same image (a separate, deliberate step)
docker run --rm -e DATABASE_URL_DIRECT="postgresql://postgres:<PASSWORD>@host.docker.internal:5432/synq_dev" synq-pilot python scripts/migrate.py
```

Type the password yourself; do not save these commands with the password in them.

## Deploying to Neon and Render (planned, not yet performed)

The steps below have **not** been run. Render's free tier is chosen because it needs no card and builds from a
Dockerfile in its cloud, so Docker Desktop is not required. It sleeps after about 15 idle minutes and takes about a
minute to wake: open `/health` before any demo. Whether a free instance may use the **Docker** language is not
confirmed; check the option when creating the service.

1. **Neon project.** Create a free project. In the dashboard's *Connect* dialog copy the **pooled** and the **direct**
   connection strings (the pooled one has `-pooler` in its host). Never paste them into chat, a README or a screenshot.
2. **Keep Neon strings out of `.env`.** Create a git-ignored `.env.neon` with `DATABASE_URL_DIRECT=` (direct string)
   and `DATABASE_URL=` (pooled string), each the bare URL. Then in PowerShell, from a clean shell:
   `Remove-Item Env:DATABASE_URL, Env:DATABASE_URL_DIRECT, Env:TEST_DATABASE_URL -ErrorAction SilentlyContinue`,
   `$env:SYNQ_ENV_FILE = ".env.neon"`, and **`python scripts\check_config.py --expect remote`**: it must say "no problems
   found", show `remote host (pooled)` and `remote host (direct)` with the **same target id**, and show both values as
   coming from the file. Run `Remove-Item Env:SYNQ_ENV_FILE` to go back to local work (and before running `pytest`).
3. **Migration rehearsal on a disposable branch.** Create the branch **before** the production branch is migrated, so it
   starts empty (a Neon branch copies its parent's data and roles, but gets its own host, so its target id differs from
   production's). Put the branch's direct string in `.env.neon` (and its pooled one, or remove `DATABASE_URL` for the
   rehearsal), run `check_config.py` again, then:
   `python scripts\migrate.py --status`, `python scripts\migrate.py --confirm-remote`, the same again (second run says
   nothing to do), `python scripts\verify_stage1.py` (read-only automatically). Delete the branch afterwards.
   Before each run read the printed `Target:` line (it must say `remote host (direct)`). Start from a clean shell:
   `Remove-Item Env:DATABASE_URL, Env:DATABASE_URL_DIRECT, Env:TEST_DATABASE_URL -ErrorAction SilentlyContinue`.
4. **Real database.** Put the production branch's strings in `.env.neon`, run `python scripts\check_config.py --expect remote`,
   check the target id is **not** the rehearsal branch's, then run `python scripts\migrate.py --confirm-remote`, then
   `python scripts\seed_credentials.py --output .demo-credentials.neon.json --confirm-remote`.
5. **Render web service.** Connect the private Git repository, choose the Docker language, instance type Free, health
   check path `/health`. Add one environment variable, `DATABASE_URL`, with the **pooled** string. No other secret is
   needed: the service stores only token hashes.
6. **Check it.** `Invoke-RestMethod https://<service>.onrender.com/health`, then `/ready` (this proves it can read Neon),
   then
   `python scripts\replay_fixture.py --base-url https://<service>.onrender.com --credentials .demo-credentials.neon.json`,
   then `python scripts\smoke_check.py --base-url https://<service>.onrender.com --credentials .demo-credentials.neon.json`.

### Stopping a bad release without losing data

The service keeps no data of its own: every ingested event is in Neon. To stop a bad release, redeploy the previous
version in Render (its *Rollback* option) or suspend the service; both leave the database untouched, and feed senders
simply retry (retries are safe). Migrations only ever add; never edit an applied migration. If a migration itself is
wrong, fix it with a new numbered file.

## Design decisions (and why)

- **One transaction per event, guarded by a transaction-scoped advisory lock on (company, document).**
  The first event for a document has no row to lock, so a row lock is not enough. `pg_advisory_xact_lock`
  is released automatically at COMMIT/ROLLBACK and needs no session state, so it is safe behind PgBouncer
  transaction pooling. It relies on the default READ COMMITTED isolation.
- **Database as a second line of defence.** `UNIQUE (company_id, event_id)`, a partial unique index allowing
  one canonical event per (company, document, revision), CHECK constraints on document shape, and
  `WHERE current_revision < new` on the document update. If the locking were ever wrong, the database refuses.
- **Bounded re-run (3 attempts) on a unique violation.** Needed for one case only: the same event_id for two
  different documents takes two different locks, so the UNIQUE constraint decides the winner; re-running the loser
  makes it answer `retry` or 409 instead of a 500.
- **`documents` stores only the latest revision.** Older revisions cannot be returned by accident.
  `/answers` still applies "latest first, visibility second" explicitly.
- **Withdrawal = tombstone row with no content**, so a delayed lower revision is `stale` and cannot revive it.
- **Strict validation:** booleans, floats and strings are not integers; duplicate JSON keys, NaN, NUL characters
  and unknown fields are rejected; validation errors never echo submitted values.
- **Evidence line must match in full:** `Payment terms: net N days.` Exact case and spacing, ASCII digits,
  N > 0. Leading zeros are accepted (`030` means 30).
- **Liveness and readiness are separate**, so a database outage cannot make the platform restart a healthy app,
  and a deployment on an unmigrated database is visible at once.
- **Sync endpoints, plain SQL, tiny pool.** Easy to follow and no event-loop pitfalls on Windows.

## Security notes

- Only SHA-256 hashes of tokens are stored. Tokens are not printed by default.
- Company and role come from the credential row, never from the request.
- Every log line and printed database message is scrubbed of database URLs, passwords, server host names and
  tokens. Our own code logs only error class names and SQLSTATE codes: no bodies, headers, excerpts or SQL.
- `.env`, `.env.*` (except `.env.example`) and `.demo-credentials*` are git-ignored and excluded from the container.
- Remote databases require SSL; migrations and scripts refuse a pooled connection; the test suite refuses any
  database that could be a real one.

## Known limitations

- No rate limiting, token expiry, or audit trail of reads.
- `/answers` supports exactly one question, by design.
- The Alder finance and operations answers for the same supplier can differ (finance sees a conflict,
  operations sees 30 days). That follows the visibility rules and leaks nothing, but is worth explaining to users.
- Neon facts that are **not** verified here and need checking in Neon's and Render's current documentation: free-tier limits,
  how long an idle compute stays awake, connection limits of the pooled endpoint, which Postgres versions are offered
  (the tests ran on PostgreSQL 16), whether Render's free tier offers the Singapore region and the Docker language, and how
  long Render waits between SIGTERM and SIGKILL (the 20-second graceful limit assumes at least that long).
- `sslmode=require` encrypts but does not verify the server certificate. `sslmode=verify-full&sslrootcert=system` is
  accepted by the app and scripts (the bundled libpq supports it); try it on the rehearsal branch before relying on it.
- A migration file that does not end in `.sql` (for example `0004_x.SQL` on Linux) is ignored by the runner, not refused.
- Not yet done: the Docker image build, any Neon test, any Render deployment, the operations note, and running
  `smoke_check.py` against a real deployment (it is tested only against local servers and stand-ins).
- `smoke_check.py` does not test deployed concurrency; the concurrency tests run against a local server.

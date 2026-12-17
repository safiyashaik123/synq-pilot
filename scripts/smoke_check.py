"""Smoke-check a DEPLOYED service from outside. It reads only: it never writes an event.

    python scripts\\smoke_check.py --base-url https://<service>.onrender.com --credentials .demo-credentials.neon.json
    python scripts\\smoke_check.py --base-url https://<service>.onrender.com --public-only

Checks (each prints PASS or FAIL with the HTTP status; nothing else from the responses):
  1. GET  /health                      -> 200   (waits for a sleeping free instance to wake up)
  2. GET  /ready                       -> 200   (the service can read the database; retried a few times,
                                                because a database that was asleep needs a moment)
  3. POST /answers, no token           -> 401
  4. POST /answers, a made-up token    -> 401
  5. POST /events,  no token           -> 401
  6. POST /events,  a reader token     -> 403   (sent with an EMPTY body, so nothing could be stored)
  7. POST /answers, the feed token     -> 403
  8. POST /answers, operations reader  -> 200 with a valid status
  9. POST /answers, finance reader     -> 200 with a valid status

Checks 6 to 9 need --credentials (the file written by seed_credentials.py); --public-only skips them.
Tokens, response bodies, excerpts and citations are NEVER printed. Exit code: 0 all passed,
1 a check failed, 2 the service or the credentials file could not be used.
"""
import argparse
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
import httpx

VALID_ANSWER_STATUSES = {"answered", "insufficient_evidence", "conflicting_evidence"}
QUESTION = "What are the payment terms?"
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print("%s  %-52s %s" % ("PASS" if ok else "FAIL", name, detail))


def status_of(response, expected):
    return "HTTP %d%s" % (response.status_code, "" if response.status_code == expected else " (expected %d)" % expected)


def wait_for(client, path, expected, attempts, pause):
    """GET path until it gives `expected`. Returns the last response (or raises httpx.RequestError)."""
    response = None
    for attempt in range(attempts):
        try:
            response = client.get(path)
        except httpx.RequestError:
            if attempt == attempts - 1:
                raise
        else:
            if response.status_code == expected:
                return response
        if attempt < attempts - 1:
            time.sleep(pause)
    return response


def body_status(response):
    try:
        value = response.json().get("status")
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def load_tokens(path, company):
    """role -> token for one company. Raises SystemExit with a safe sentence on any problem."""
    if not path.exists():
        raise SystemExit("Credentials file %s not found. Create it with seed_credentials.py --output ..." % path.name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        tokens = {}
        for info in data.values():
            if info["company"] == company:
                tokens[info["role"]] = info["token"]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SystemExit("Credentials file %s is not in the expected format." % path.name)
    missing = {"feed", "operations", "finance"} - set(tokens)
    if missing:
        raise SystemExit("Credentials file %s has no %s credential for company %r."
                         % (path.name, "/".join(sorted(missing)), company))
    return tokens


def bearer(token):
    return {"Authorization": "Bearer " + token}


def run_checks(client, tokens, supplier, ready_attempts, ready_pause, wake_attempts):
    health = wait_for(client, "/health", 200, wake_attempts, 5)
    check("GET /health is 200 and says ok", health.status_code == 200 and body_status(health) == "ok",
          status_of(health, 200))
    if health.status_code != 200:
        return
    ready = wait_for(client, "/ready", 200, ready_attempts, ready_pause)
    check("GET /ready is 200 (the service can read the database)",
          ready.status_code == 200 and body_status(ready) == "ready", status_of(ready, 200))

    question = {"supplier": supplier, "question": QUESTION}
    r = client.post("/answers", json=question)
    check("POST /answers without a token is 401", r.status_code == 401, status_of(r, 401))
    r = client.post("/answers", json=question, headers=bearer("not-a-real-token"))
    check("POST /answers with an unknown token is 401", r.status_code == 401, status_of(r, 401))
    r = client.post("/events", json={})
    check("POST /events without a token is 401", r.status_code == 401, status_of(r, 401))

    if tokens is None:
        print("SKIP  role and answer checks (--public-only)")
        return
    # An empty body: authentication is decided before the body is read, so a correct service
    # answers 403, and even a broken one could not store anything from {}.
    r = client.post("/events", json={}, headers=bearer(tokens["operations"]))
    check("POST /events with an operations reader token is 403", r.status_code == 403, status_of(r, 403))
    r = client.post("/events", json={}, headers=bearer(tokens["finance"]))
    check("POST /events with a finance reader token is 403", r.status_code == 403, status_of(r, 403))
    r = client.post("/answers", json=question, headers=bearer(tokens["feed"]))
    check("POST /answers with the feed token is 403", r.status_code == 403, status_of(r, 403))
    for role in ("operations", "finance"):
        r = client.post("/answers", json=question, headers=bearer(tokens[role]))
        answer = body_status(r)
        ok = r.status_code == 200 and answer in VALID_ANSWER_STATUSES
        detail = status_of(r, 200) + (", status=%s" % answer if answer in VALID_ANSWER_STATUSES else "")
        check("POST /answers as the %s reader is 200 with a valid status" % role, ok, detail)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", required=True, help="for example https://<service>.onrender.com")
    parser.add_argument("--credentials", type=Path, help="credentials file written by seed_credentials.py")
    parser.add_argument("--public-only", action="store_true", help="only the checks that need no token")
    parser.add_argument("--company", default="alder", help="whose credentials to use (default: alder)")
    parser.add_argument("--supplier", default="Kite Bearings", help="supplier name for the /answers check")
    parser.add_argument("--ready-attempts", type=int, default=4, help="tries for /ready (default 4, 5 s apart)")
    parser.add_argument("--wake-attempts", type=int, default=12, help="tries for /health while a free instance wakes (5 s apart)")
    args = parser.parse_args(argv)
    results.clear()

    if not args.public_only and args.credentials is None:
        print("Give --credentials FILE, or --public-only to skip the checks that need a token.")
        return 2
    tokens = None
    try:
        if not args.public_only:
            tokens = load_tokens(args.credentials, args.company)
    except SystemExit as exc:
        print(exc)
        return 2

    safe_host = urlsplit(args.base_url).hostname or "invalid URL"
    print("Smoke check of %s (statuses only; tokens are never shown)\n" % safe_host)
    try:
        with httpx.Client(base_url=args.base_url.rstrip("/"), timeout=30) as client:
            run_checks(client, tokens, args.supplier, max(1, args.ready_attempts), 5, max(1, args.wake_attempts))
    except httpx.RequestError as exc:
        print("Could not reach the service (%s). Is the URL right, and is the instance awake?" % type(exc).__name__)
        return 2
    failed = results.count(False)
    print("\n%d passed, %d failed" % (len(results) - failed, failed))
    return 1 if failed or not results else 0


if __name__ == "__main__":
    sys.exit(main())

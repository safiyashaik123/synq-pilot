"""Replay events.jsonl against a running API, one line per request, in file order.

    python scripts\\replay_fixture.py --base-url http://127.0.0.1:8000

Each fixture line looks like {"feed": "alder_feed", "event": {...}}. The "feed" label picks
the credential from .demo-credentials.json; ONLY the "event" object is sent as the body.

The script prints event IDs, HTTP codes and machine-readable outcomes. It never prints
tokens or excerpts. It keeps going after HTTP errors (the last Alder event is MEANT to be a
409) and exits non-zero only if something differs from what the fixture should produce.

Expected results are checked for the original 12-line fixture:
  fresh database  -> the first run
  re-run          -> every earlier event is a 'retry'; the conflicting one is a 409 again
"""
import argparse
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent

# (HTTP status, outcome) per fixture line, derived from the brief and checked against the data.
EXPECTED_FRESH = [
    (201, "applied"),             # 1  alder evt-001 terms-01 r1
    (201, "applied"),             # 2  birch evt-001 terms-01 r1 (same ids, other company)
    (201, "applied"),             # 3  alder evt-002 terms-01 r3
    (200, "stale"),               # 4  alder evt-003 terms-01 r2 (older than r3)
    (200, "retry"),               # 5  alder evt-002 again, identical
    (200, "duplicate_revision"),  # 6  alder evt-004 terms-01 r2, same business fields as evt-003
    (201, "applied"),             # 7  alder evt-005 terms-02 r1
    (201, "applied"),             # 8  alder evt-006 terms-03 r4 withdraw (tombstone)
    (200, "stale"),               # 9  alder evt-007 terms-03 r3 (below the tombstone)
    (201, "applied"),             # 10 alder evt-008 terms-04 r1
    (201, "applied"),             # 11 alder evt-009 terms-05 r2
    (409, "revision_conflict"),   # 12 alder evt-010 terms-01 r2 with different content
]
EXPECTED_RERUN = [(200, "retry")] * 11 + [(409, "revision_conflict")]


def load_tokens(path):
    if not path.exists():
        raise SystemExit("%s not found. Run:  python scripts\\seed_credentials.py" % path.name)
    data = json.loads(path.read_text(encoding="utf-8"))
    return {identity: info["token"] for identity, info in data.items()}


def load_fixture(path):
    records = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.strip():
            record = json.loads(line)
            records.append((number, record["feed"], record["event"]))
    return records


def outcome_of(response):
    """The machine-readable outcome: 'status' on success, the error code otherwise."""
    try:
        body = response.json()
    except ValueError:
        return "non_json_response"
    if response.is_success:
        return body.get("status", "?")
    return body.get("error", {}).get("code", "?")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--fixture", type=Path, default=ROOT / "events.jsonl")
    parser.add_argument("--credentials", type=Path, default=ROOT / ".demo-credentials.json")
    parser.add_argument("--expect", choices=["auto", "fresh", "rerun", "none"], default="auto",
                        help="what to compare against (auto: decided by the first response)")
    args = parser.parse_args()

    tokens = load_tokens(args.credentials)
    records = load_fixture(args.fixture)
    print("Replaying %d events from %s to %s (tokens are not shown)\n" % (len(records), args.fixture.name, args.base_url))

    results = []
    with httpx.Client(base_url=args.base_url, timeout=30) as client:
        for number, feed, event in records:
            token = tokens.get(feed)
            if token is None:
                print("line %2d  %-11s no credential named %r in %s" % (number, feed, feed, args.credentials.name))
                results.append((number, None, "no_credential"))
                continue
            try:
                response = client.post("/events", json=event, headers={"Authorization": "Bearer " + token})
            except httpx.RequestError as exc:
                print("line %2d  %-11s %-8s could not reach the server (%s). Is the API running?"
                      % (number, feed, event.get("event_id"), type(exc).__name__))
                return 2
            outcome = outcome_of(response)
            extra = ""
            if response.is_success and response.json().get("original_status"):
                extra = " (original: %s)" % response.json()["original_status"]
            print("line %2d  %-11s %-8s -> %d %s%s" % (number, feed, event.get("event_id"), response.status_code, outcome, extra))
            results.append((number, response.status_code, outcome))

    expected = None
    mode = args.expect
    if mode == "auto":
        mode = "rerun" if results and results[0][2] == "retry" else "fresh"
    if len(results) == 12 and mode != "none":
        expected = EXPECTED_FRESH if mode == "fresh" else EXPECTED_RERUN

    if expected is None:
        print("\nDone: %d events replayed (no expectation check)." % len(results))
        return 0

    bad = [(n, got, want) for (n, status, outcome), want in zip(results, expected)
           for got in [(status, outcome)] if got != want]
    print("\nChecked against the %s expectations: %d as expected, %d unexpected." % (mode, len(results) - len(bad), len(bad)))
    for number, got, want in bad:
        print("  UNEXPECTED line %d: got %s, expected %s" % (number, got, want))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

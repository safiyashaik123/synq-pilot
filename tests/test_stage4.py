"""Stage 4 additions: .gitattributes (line endings), --confirm-remote, and scripts/smoke_check.py."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

import smoke_check
from scripts.common import (ROSTER, describe_target, require_remote_confirmation, target_fingerprint)

ROOT = Path(__file__).resolve().parent.parent
FAKE_PW = "FAKEPW-stage4-77c1"
REMOTE = "postgresql://neondb_owner:%s@ep-quiet-wind-12345.c-2.us-east-2.aws.neon.tech/neondb?sslmode=require" % FAKE_PW
REMOTE_POOLED = REMOTE.replace("ep-quiet-wind-12345", "ep-quiet-wind-12345-pooler")
LOCAL = "postgresql://postgres:pw@localhost:5432/synq_dev"


def leak_free(text):
    return FAKE_PW not in text and "ep-quiet-wind" not in text and "neon.tech" not in text


# ================================================================== .gitattributes

def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


def test_gitattributes_forces_lf_for_the_files_that_break_on_crlf():
    text = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    lines = {" ".join(line.split()) for line in text.splitlines() if line.strip() and not line.startswith("#")}
    assert "* text=auto eol=lf" in lines
    for rule in ("Dockerfile text eol=lf", "*.py text eol=lf", "*.sql text eol=lf", ".dockerignore text eol=lf"):
        assert rule in lines, rule


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_windows_style_checkout_still_gives_lf_files(tmp_path):
    """The real Git behaviour: core.autocrlf=true (the Git for Windows default) normally writes
    CRLF on checkout. With our .gitattributes it must not. The control repo (no .gitattributes)
    proves the test would notice the problem."""
    def checkout_bytes(with_attributes):
        repo = tmp_path / ("with" if with_attributes else "without")
        repo.mkdir()
        _git("init", "-q", cwd=repo)
        _git("config", "core.autocrlf", "true", cwd=repo)
        _git("config", "user.email", "t@example.invalid", cwd=repo)
        _git("config", "user.name", "t", cwd=repo)
        if with_attributes:
            shutil.copy(ROOT / ".gitattributes", repo / ".gitattributes")
        (repo / "Dockerfile").write_bytes(b"FROM python:3.11-slim\r\nRUN useradd --uid 10001 app\r\n")
        (repo / "tool.py").write_bytes(b"print('x')\r\n")
        _git("add", "-A", cwd=repo)
        _git("commit", "-q", "-m", "x", cwd=repo)
        (repo / "Dockerfile").unlink()
        (repo / "tool.py").unlink()
        _git("checkout", "--", "Dockerfile", "tool.py", cwd=repo)
        return (repo / "Dockerfile").read_bytes() + (repo / "tool.py").read_bytes()

    assert b"\r" in checkout_bytes(with_attributes=False)      # the problem exists without the file
    assert b"\r" not in checkout_bytes(with_attributes=True)   # and is gone with it


def test_no_project_text_file_contains_crlf():
    names = ["Dockerfile", ".dockerignore", ".gitignore", ".gitattributes", ".env.example", "README.md",
             "requirements.txt", "requirements-dev.txt", "pytest.ini", "events.jsonl"]
    paths = [ROOT / n for n in names]
    for folder in ("app", "scripts", "migrations", "tests"):
        paths += [p for p in (ROOT / folder).rglob("*") if p.suffix in (".py", ".sql")]
    assert len(paths) > 30
    bad = [p.name for p in paths if p.exists() and b"\r" in p.read_bytes()]
    assert not bad, bad


# ================================================================== confirmation helper

def test_fingerprint_is_short_stable_and_hides_the_host():
    fp = target_fingerprint(REMOTE)
    assert len(fp) == 8 and int(fp, 16) >= 0
    assert fp == target_fingerprint(REMOTE)
    assert "ep-" not in fp and "neon" not in fp


def test_fingerprint_matches_for_pooled_and_direct_twins_and_differs_otherwise():
    assert target_fingerprint(REMOTE) == target_fingerprint(REMOTE_POOLED)
    assert target_fingerprint(REMOTE) != target_fingerprint(REMOTE.replace("/neondb", "/other"))
    assert target_fingerprint(REMOTE) != target_fingerprint(REMOTE.replace("quiet-wind", "loud-wind"))
    assert target_fingerprint(REMOTE) != target_fingerprint(LOCAL)


def test_describe_target_is_safe_and_names_the_database_and_user():
    text = describe_target(REMOTE)
    assert "remote host (direct)" in text and "database 'neondb'" in text and "user 'neondb_owner'" in text
    assert "target id " + target_fingerprint(REMOTE) in text
    assert leak_free(text)
    assert "remote host (pooled)" in describe_target(REMOTE_POOLED)
    assert describe_target(LOCAL).startswith("local,")


def test_a_local_database_needs_no_confirmation_and_never_prompts():
    def boom(prompt):
        raise AssertionError("must not prompt")
    assert require_remote_confirmation(LOCAL, "change", confirmed=False, interactive=True, ask=boom) is None


def test_a_remote_database_without_the_flag_is_refused_and_the_target_is_shown(capsys):
    problem = require_remote_confirmation(REMOTE, "apply migrations to", confirmed=False)
    assert problem and "--confirm-remote" in problem and "Nothing was changed" in problem
    assert "remote host (direct)" in problem and "neondb" in problem and "target id" in problem
    assert leak_free(problem)


def test_the_flag_alone_is_enough_without_a_keyboard_and_the_target_is_printed(capsys):
    assert require_remote_confirmation(REMOTE, "change", confirmed=True, interactive=False) is None
    out = capsys.readouterr().out
    assert "Target: remote host (direct)" in out and leak_free(out)


def test_at_a_keyboard_the_database_name_must_be_typed():
    asked = []
    def wrong(prompt):
        asked.append(prompt)
        return "synq_dev"
    problem = require_remote_confirmation(REMOTE, "change", confirmed=True, interactive=True, ask=wrong)
    assert problem and "did not match" in problem and "(neondb)" in asked[0]
    assert leak_free(problem + asked[0])
    assert require_remote_confirmation(REMOTE, "change", confirmed=True, interactive=True,
                                       ask=lambda prompt: " neondb ") is None


def test_the_prompt_is_not_reached_without_the_flag():
    def boom(prompt):
        raise AssertionError("must not prompt before --confirm-remote")
    assert require_remote_confirmation(REMOTE, "change", confirmed=False, interactive=True, ask=boom)


# ================================================================== the scripts (real processes)

def run(script, *args, url=None):
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL_DIRECT", "DATABASE_URL", "TEST_DATABASE_URL")}
    env["SYNQ_ENV_FILE"] = str(ROOT / "no-such.env")
    if url:
        env["DATABASE_URL_DIRECT"] = url
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / script), *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120, input="")
    return done.returncode, done.stdout + done.stderr


UNREACHABLE = REMOTE.replace("neon.tech", "invalid")  # passes every check, then cannot connect


def test_migrate_to_a_remote_database_is_refused_without_the_flag_and_never_connects():
    code, output = run("migrate.py", url=UNREACHABLE)
    assert code == 2 and "--confirm-remote" in output and "Target: remote host (direct)" in output
    assert "Could not connect" not in output  # it stopped BEFORE trying to connect
    assert FAKE_PW not in output and "ep-quiet-wind" not in output


def test_migrate_to_a_remote_database_goes_ahead_with_the_flag():
    code, output = run("migrate.py", "--confirm-remote", url=UNREACHABLE)
    assert "Target: remote host (direct)" in output
    assert code == 2 and "Could not connect" in output
    assert FAKE_PW not in output and "ep-quiet-wind" not in output


def test_migrate_status_is_read_only_so_it_needs_no_flag():
    code, output = run("migrate.py", "--status", url=UNREACHABLE)
    assert "Could not connect" in output and "--confirm-remote" not in output


def test_the_flag_does_not_bypass_the_pooled_or_ssl_refusals():
    code, output = run("migrate.py", "--confirm-remote", url=REMOTE_POOLED)
    assert code != 0 and "pooled" in output and "Database:" not in output
    code, output = run("migrate.py", "--confirm-remote", url=REMOTE.replace("?sslmode=require", ""))
    assert code != 0 and "sslmode=require" in output


def test_a_local_migration_needs_no_flag(fresh_database):
    code, output = run("migrate.py", url=fresh_database())
    assert code == 0 and "applied 0001" in output and "--confirm-remote" not in output


def test_seed_to_a_remote_database_is_refused_without_the_flag(tmp_path):
    target = tmp_path / "creds.json"
    code, output = run("seed_credentials.py", "--output", str(target), url=UNREACHABLE)
    assert code == 2 and "--confirm-remote" in output and "Target: remote host (direct)" in output
    assert "Could not connect" not in output and not target.exists()
    assert FAKE_PW not in output and "ep-quiet-wind" not in output


def test_seed_to_a_remote_database_goes_ahead_with_the_flag(tmp_path):
    target = tmp_path / "creds.json"
    code, output = run("seed_credentials.py", "--output", str(target), "--confirm-remote", url=UNREACHABLE)
    assert code == 2 and "Could not connect" in output and not target.exists()
    assert FAKE_PW not in output and "ep-quiet-wind" not in output


def test_seed_still_requires_output_for_a_remote_database_before_anything_else():
    code, output = run("seed_credentials.py", "--confirm-remote", url=UNREACHABLE)
    assert code == 2 and "--output" in output and "Could not connect" not in output


def test_a_local_seed_needs_no_flag(fresh_database, tmp_path):
    url = fresh_database()
    assert run("migrate.py", url=url)[0] == 0
    code, output = run("seed_credentials.py", "--output", str(tmp_path / "c.json"), url=url)
    assert code == 0 and "Created 6 credentials" in output and "--confirm-remote" not in output


# ================================================================== smoke_check

SECRET_TOKENS = {"feed": "synq_FEEDTOKEN_aaaaaaaaaaaaaaaaaaaa", "operations": "synq_OPSTOKEN_bbbbbbbbbbbbbbbbbbbb",
                 "finance": "synq_FINTOKEN_cccccccccccccccccccc"}


def make_creds(path, company="alder", tokens=None):
    tokens = tokens or SECRET_TOKENS
    data = {"%s_%s" % (company, role): {"company": company, "role": role, "token": tok} for role, tok in tokens.items()}
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def good_service(calls):
    """A stand-in with the CORRECT behaviour. Records every request it receives."""
    role_of = {"Bearer " + t: r for r, t in SECRET_TOKENS.items()}

    def handler(request):
        calls.append((request.method, request.url.path, request.content))
        path, auth = request.url.path, request.headers.get("authorization")
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/ready":
            return httpx.Response(200, json={"status": "ready"})
        role = role_of.get(auth)
        if role is None:
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})
        if path == "/events":
            return httpx.Response(403 if role != "feed" else 422, json={"error": {"code": "x"}})
        if path == "/answers":
            if role == "feed":
                return httpx.Response(403, json={"error": {"code": "forbidden"}})
            return httpx.Response(200, json={"status": "answered", "net_days": 30,
                                             "citations": [{"evidence": "Payment terms: net 30 days."}]})
        return httpx.Response(404, json={})
    return handler


def run_with(handler, tokens=SECRET_TOKENS, ready_attempts=3, wake_attempts=1):
    smoke_check.results.clear()
    with httpx.Client(base_url="http://svc.invalid", transport=httpx.MockTransport(handler)) as client:
        smoke_check.run_checks(client, tokens, "Kite Bearings", ready_attempts, 0, wake_attempts)
    return list(smoke_check.results)


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch):
    monkeypatch.setattr(smoke_check.time, "sleep", lambda s: None)


def test_smoke_all_pass_against_a_correct_service_and_never_writes(capsys):
    calls = []
    assert run_with(good_service(calls)) == [True] * 10
    out = capsys.readouterr().out
    assert out.count("PASS") == 10 and "FAIL" not in out
    assert {m for m, _, _ in calls} <= {"GET", "POST"}
    posts_to_events = [body for m, p, body in calls if m == "POST" and p == "/events"]
    assert posts_to_events and all(json.loads(b) == {} for b in posts_to_events)  # nothing it sends could store an event


def test_smoke_output_has_statuses_only_never_tokens_or_bodies(capsys):
    run_with(good_service([]))
    out = capsys.readouterr().out
    for token in SECRET_TOKENS.values():
        assert token not in out and token[:12] not in out
    assert "Payment terms" not in out and "citations" not in out and "net_days" not in out and "Bearer" not in out
    assert "HTTP 200" in out and "HTTP 401" in out and "HTTP 403" in out and "status=answered" in out


@pytest.mark.parametrize("broken, expected_failing", [
    ("answers_open", "POST /answers without a token is 401"),
    ("events_open", "POST /events without a token is 401"),
    ("reader_can_ingest", "POST /events with an operations reader token is 403"),
    ("feed_can_read", "POST /answers with the feed token is 403"),
    ("unknown_token_accepted", "POST /answers with an unknown token is 401"),
])
def test_smoke_detects_each_security_regression(capsys, broken, expected_failing):
    good = good_service([])

    def handler(request):
        path, auth = request.url.path, request.headers.get("authorization")
        known = auth in {"Bearer " + t for t in SECRET_TOKENS.values()}
        ops = auth == "Bearer " + SECRET_TOKENS["operations"]
        feed = auth == "Bearer " + SECRET_TOKENS["feed"]
        if broken == "answers_open" and path == "/answers" and auth is None:
            return httpx.Response(200, json={"status": "answered"})
        if broken == "events_open" and path == "/events" and auth is None:
            return httpx.Response(201, json={"status": "applied"})
        if broken == "reader_can_ingest" and path == "/events" and ops:
            return httpx.Response(201, json={"status": "applied"})
        if broken == "feed_can_read" and path == "/answers" and feed:
            return httpx.Response(200, json={"status": "answered"})
        if broken == "unknown_token_accepted" and path == "/answers" and auth and not known:
            return httpx.Response(200, json={"status": "answered"})
        return good(request)

    results = run_with(handler)
    out = capsys.readouterr().out
    assert results.count(False) == 1
    assert [l for l in out.splitlines() if l.startswith("FAIL")][0].split("  ")[1].strip() == expected_failing


def test_smoke_fails_an_answer_with_an_invalid_status(capsys):
    good = good_service([])
    handler = lambda r: (httpx.Response(200, json={"status": "maybe"})
                         if r.url.path == "/answers" and r.headers.get("authorization") == "Bearer " + SECRET_TOKENS["finance"]
                         else good(r))
    assert run_with(handler).count(False) == 1


def test_smoke_retries_ready_while_the_database_wakes_up():
    good, state = good_service([]), {"ready_calls": 0}

    def handler(request):
        if request.url.path == "/ready":
            state["ready_calls"] += 1
            if state["ready_calls"] < 3:
                return httpx.Response(503, json={"status": "unavailable"})
        return good(request)

    assert run_with(handler, ready_attempts=4) == [True] * 10 and state["ready_calls"] == 3


def test_smoke_reports_a_database_that_never_becomes_ready(capsys):
    good = good_service([])
    handler = lambda r: httpx.Response(503, json={"status": "unavailable"}) if r.url.path == "/ready" else good(r)
    assert run_with(handler, ready_attempts=3).count(False) == 1
    assert "HTTP 503 (expected 200)" in capsys.readouterr().out


def test_smoke_waits_for_a_sleeping_instance_on_health():
    good, state = good_service([]), {"n": 0}

    def handler(request):
        if request.url.path == "/health":
            state["n"] += 1
            if state["n"] < 3:
                return httpx.Response(502, text="waking up")
        return good(request)

    assert run_with(handler, wake_attempts=5) == [True] * 10


def test_smoke_stops_after_a_failed_health_check():
    results = run_with(lambda r: httpx.Response(502, text="bad gateway"), wake_attempts=2)
    assert results == [False]


def test_smoke_public_only_skips_the_token_checks(capsys):
    assert run_with(good_service([]), tokens=None) == [True] * 5
    assert "SKIP" in capsys.readouterr().out


# -- the command line (main) --

def test_main_needs_credentials_or_public_only(capsys):
    assert smoke_check.main(["--base-url", "http://x.invalid"]) == 2
    assert "--credentials" in capsys.readouterr().out


def test_main_missing_credentials_file_is_exit_2(tmp_path, capsys):
    assert smoke_check.main(["--base-url", "http://x.invalid", "--credentials", str(tmp_path / "nope.json")]) == 2
    assert "not found" in capsys.readouterr().out


def test_main_wrong_format_credentials_is_exit_2_without_echoing_contents(tmp_path, capsys):
    bad = tmp_path / "c.json"
    bad.write_text(json.dumps({"x": {"token": "synq_LEAKME_zzzzzzzzzzzzzzzz"}}), encoding="utf-8")
    assert smoke_check.main(["--base-url", "http://x.invalid", "--credentials", str(bad)]) == 2
    out = capsys.readouterr().out
    assert "not in the expected format" in out and "LEAKME" not in out


def test_main_credentials_without_all_three_roles_is_exit_2(tmp_path, capsys):
    path = make_creds(tmp_path / "c.json", tokens={"feed": SECRET_TOKENS["feed"]})
    assert smoke_check.main(["--base-url", "http://x.invalid", "--credentials", str(path)]) == 2
    out = capsys.readouterr().out
    assert "finance/operations" in out and SECRET_TOKENS["feed"] not in out


def test_main_unreachable_service_is_exit_2(tmp_path, capsys):
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # nothing listens here once the socket is closed
    path = make_creds(tmp_path / "c.json")
    code = smoke_check.main(["--base-url", "http://127.0.0.1:%d" % port, "--credentials", str(path), "--wake-attempts", "1"])
    out = capsys.readouterr().out
    assert code == 2 and "Could not reach the service" in out
    for token in SECRET_TOKENS.values():
        assert token not in out


def test_main_against_the_real_application_over_real_http(live_url, clean_db, tokens, tmp_path, capsys):
    """The real FastAPI app on a real port with a real database: the checks must pass, and
    /answers must report a real 'answered' status after a document has been ingested."""
    creds = tmp_path / "c.json"
    data = {ident: {"company": slug, "role": role, "token": tokens[ident]} for slug, ident, role in ROSTER}
    creds.write_text(json.dumps(data), encoding="utf-8")

    code = smoke_check.main(["--base-url", live_url, "--credentials", str(creds)])
    out = capsys.readouterr().out
    assert code == 0 and "10 passed, 0 failed" in out and "status=insufficient_evidence" in out

    event = {"event_id": "s-1", "document_id": "s-doc", "revision": 1, "operation": "upsert",
             "supplier": "Kite Bearings", "visibility": "operations", "excerpt": "Payment terms: net 30 days."}
    posted = httpx.post(live_url + "/events", json=event, headers={"Authorization": "Bearer " + tokens["alder_feed"]})
    assert posted.status_code == 201
    assert smoke_check.main(["--base-url", live_url, "--credentials", str(creds)]) == 0
    out = capsys.readouterr().out
    assert "status=answered" in out and "net 30" not in out
    for token in tokens.values():
        assert token not in out

    assert smoke_check.main(["--base-url", live_url, "--public-only"]) == 0
    assert "5 passed, 0 failed" in capsys.readouterr().out

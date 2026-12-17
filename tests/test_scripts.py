"""The command-line scripts: migrate, seed_credentials, verify_stage1.

Each test runs the REAL script as a separate process (exactly as you run it in PowerShell)
and looks at its exit code, its output and the files and database rows it left behind.
Tests that need a database use a throwaway empty one created just for that test.
"""
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from scripts.common import ROSTER, hash_token

ROOT = Path(__file__).resolve().parent.parent
FAKE_PW = "FAKEPW-scripts-5d2a"
REMOTE_DIRECT = "postgresql://neondb_owner:%s@ep-test-12345.c-2.us-east-2.aws.neon.tech/neondb?sslmode=require" % FAKE_PW
REMOTE_POOLED = REMOTE_DIRECT.replace("ep-test-12345", "ep-test-12345-pooler")
REMOTE_NO_SSL = "postgresql://neondb_owner:%s@ep-test-12345.c-2.us-east-2.aws.neon.tech/neondb" % FAKE_PW



def run(script, *args, url=None, cwd=ROOT, root=ROOT):
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in (
            "DATABASE_URL_DIRECT",
            "DATABASE_URL",
            "TEST_DATABASE_URL"
        )
    }
    env["SYNQ_ENV_FILE"] = str(ROOT / "no-such.env")

    if url:
        env["DATABASE_URL_DIRECT"] = url

    result = subprocess.run(
        [sys.executable, str(root / "scripts" / script), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        input=""
    )

    return result.returncode, result.stdout + result.stderr


def assert_no_leak(output):
    assert FAKE_PW not in output and "ep-test-12345" not in output and "neon.tech" not in output


# ------------------------------------------------------------------ migrate: refuses unsafe targets

@pytest.mark.parametrize("args", [[], ["--status"]])
def test_migrate_refuses_a_pooled_connection(args):
    code, output = run("migrate.py", *args, url=REMOTE_POOLED)
    assert code != 0 and "pooled" in output and "direct connection string" in output
    assert "Database:" not in output  # it stopped before doing anything
    assert_no_leak(output)


def test_migrate_refuses_a_remote_database_without_ssl():
    code, output = run("migrate.py", url=REMOTE_NO_SSL)
    assert code != 0 and "sslmode=require" in output
    assert_no_leak(output)


def test_migrate_needs_a_direct_url():
    code, output = run("migrate.py")
    assert code != 0 and "DATABASE_URL_DIRECT is not set" in output


def test_migrate_shows_a_remote_target_only_in_masked_form(fresh_database):
    """Connect to nothing real: a remote direct URL passes the checks, the script prints the
    masked target, then fails to connect. Neither line may reveal the host or password."""
    code, output = run("migrate.py", "--confirm-remote", url=REMOTE_DIRECT.replace("neon.tech", "invalid"))
    assert "Database: remote host (direct):5432/neondb as neondb_owner" in output
    assert code == 2 and "Could not connect" in output
    assert FAKE_PW not in output and "ep-test-12345" not in output


def test_migrate_applies_on_a_fresh_database_and_is_repeatable(fresh_database):
    url = fresh_database()
    code, output = run("migrate.py", url=url)
    assert code == 0 and "Done: 3 migration(s) applied." in output
    code, output = run("migrate.py", url=url)
    assert code == 0 and "Nothing to do" in output
    code, output = run("migrate.py", "--status", url=url)
    assert code == 0 and output.count("applied ") == 3 and "PENDING" not in output


# ------------------------------------------------------------------ seed_credentials

def test_seed_to_a_remote_database_requires_output():
    code, output = run("seed_credentials.py", url=REMOTE_DIRECT)
    assert code == 2 and "--output FILE is required" in output
    assert "Database: remote host (direct)" in output
    assert_no_leak(output)


def test_seed_refuses_a_pooled_connection():
    code, output = run("seed_credentials.py", "--output", ".demo-credentials.neon.json", url=REMOTE_POOLED)
    assert code != 0 and "pooled" in output
    assert_no_leak(output)


@pytest.mark.parametrize("name", ["tokens.json", "neon.txt", "notes.json"])
def test_seed_refuses_output_names_that_git_would_not_ignore_inside_the_project(name):
    code, output = run("seed_credentials.py", "--output", str(ROOT / name), url=REMOTE_DIRECT)
    assert code == 2 and ".demo-credentials" in output
    assert not (ROOT / name).exists()


def test_seed_accepts_a_git_ignored_name_inside_the_project_or_any_name_outside(tmp_path):
    # both pass the file-name rule; they then stop only because the (fake, local-looking) database is unreachable
    dead = "postgresql://u:pw@127.0.0.1:1/x"
    for path in (ROOT / ".demo-credentials.neon.json", tmp_path / "anything.json"):
        code, output = run("seed_credentials.py", "--output", str(path), url=dead)
        assert code == 2 and "Could not connect" in output and not path.exists()


@pytest.fixture
def migrated(fresh_database):
    url = fresh_database()
    assert run("migrate.py", url=url)[0] == 0
    return url


def active_hashes(url):
    with psycopg.connect(url, autocommit=True) as conn:
        return dict(conn.execute("SELECT identity, key_hash FROM api_credentials WHERE revoked_at IS NULL").fetchall())


def test_seed_writes_the_chosen_file_hides_tokens_and_stores_only_hashes(migrated, tmp_path):
    out = tmp_path / "creds.json"
    code, output = run("seed_credentials.py", "--output", str(out), url=migrated)
    assert code == 0 and "Created 6 credentials" in output
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert set(saved) == {identity for _, identity, _ in ROSTER}
    for info in saved.values():
        assert info["token"] not in output                       # tokens are NOT printed by default
    assert output.count("(hidden)") == 6
    hashes = active_hashes(migrated)
    assert all(hashes[identity] == hash_token(info["token"]) for identity, info in saved.items())
    if os.name == "posix":
        assert stat.S_IMODE(out.stat().st_mode) == 0o600          # owner-only file
    assert not (tmp_path / "creds.json.tmp").exists()             # no temp file left behind


def test_seed_default_file_is_not_touched_when_another_output_is_chosen(migrated, tmp_path):
    default = ROOT / ".demo-credentials.json"
    before = default.read_bytes() if default.exists() else None
    run("seed_credentials.py", "--output", str(tmp_path / "other.json"), url=migrated)
    assert (default.read_bytes() if default.exists() else None) == before


def test_seed_is_idempotent_and_does_not_rewrite_the_file(migrated, tmp_path):
    out = tmp_path / "creds.json"
    run("seed_credentials.py", "--output", str(out), url=migrated)
    content = out.read_bytes()
    code, output = run("seed_credentials.py", "--output", str(out), url=migrated)
    assert code == 0 and "Nothing changed" in output and out.read_bytes() == content


def test_seed_never_overwrites_an_existing_file_without_rotate(migrated, tmp_path):
    out = tmp_path / "creds.json"
    out.write_text("PRECIOUS", encoding="utf-8")
    code, output = run("seed_credentials.py", "--output", str(out), url=migrated)
    assert code == 2 and "already exists" in output
    assert out.read_text(encoding="utf-8") == "PRECIOUS"
    assert active_hashes(migrated) == {}                           # and it created NO credentials either


def test_seed_rotate_replaces_tokens_and_show_tokens_prints_them(migrated, tmp_path):
    out = tmp_path / "creds.json"
    run("seed_credentials.py", "--output", str(out), url=migrated)
    old = json.loads(out.read_text(encoding="utf-8"))
    code, output = run("seed_credentials.py", "--output", str(out), "--rotate", "--show-tokens", url=migrated)
    new = json.loads(out.read_text(encoding="utf-8"))
    assert code == 0
    assert all(new[i]["token"] != old[i]["token"] and new[i]["token"] in output for i in new)
    hashes = active_hashes(migrated)
    assert all(hashes[i] == hash_token(new[i]["token"]) for i in new)
    with psycopg.connect(migrated, autocommit=True) as conn:       # the old ones are revoked, not deleted
        assert conn.execute("SELECT count(*) FILTER (WHERE revoked_at IS NULL), count(*) FILTER (WHERE revoked_at IS NOT NULL) "
                            "FROM api_credentials").fetchone() == (6, 6)


def test_seed_before_migrating_says_so_and_changes_nothing(fresh_database, tmp_path):
    url = fresh_database()  # empty database
    code, output = run("seed_credentials.py", "--output", str(tmp_path / "c.json"), url=url)
    assert code != 0 and not (tmp_path / "c.json").exists()


# ------------------------------------------------------------------ verify_stage1

@pytest.fixture
def seeded(migrated, tmp_path):
    out = tmp_path / "creds.json"
    assert run("seed_credentials.py", "--output", str(out), url=migrated)[0] == 0
    return migrated, out


def test_verify_full_mode_runs_the_experiments_and_passes(seeded):
    url, out = seeded
    code, output = run("verify_stage1.py", "--credentials", str(out), url=url)
    assert code == 0 and "Mode:     full" in output and "Constraints really enforce the rules" in output
    assert "creds.json tokens hash to the values stored in the database" in output
    assert "0 failed" in output
    with psycopg.connect(url, autocommit=True) as conn:            # and the experiments left nothing behind
        assert conn.execute("SELECT (SELECT count(*) FROM events) + (SELECT count(*) FROM documents)").fetchone()[0] == 0


def test_verify_read_only_skips_the_experiments(seeded):
    url, out = seeded
    code, output = run("verify_stage1.py", "--read-only", "--credentials", str(out), url=url)
    assert code == 0 and "Mode:     read-only" in output
    assert "Constraints really enforce the rules" not in output and "0 failed" in output


def test_verify_detects_a_credentials_file_that_does_not_match(seeded, tmp_path):
    url, out = seeded
    wrong = json.loads(out.read_text(encoding="utf-8"))
    wrong["alder_feed"]["token"] = "synq_" + "z" * 43
    bad = tmp_path / "wrong.json"
    bad.write_text(json.dumps(wrong), encoding="utf-8")
    code, output = run("verify_stage1.py", "--read-only", "--credentials", str(bad), url=url)
    assert code == 1 and "FAIL  wrong.json tokens hash" in output


def test_verify_fails_when_an_explicitly_named_credentials_file_is_missing(seeded, tmp_path):
    url, _ = seeded
    code, output = run("verify_stage1.py", "--read-only", "--credentials", str(tmp_path / "nope.json"), url=url)
    assert code == 1 and "FAIL  credentials file nope.json exists" in output


def test_verify_does_not_claim_a_missing_default_file_exists(seeded, tmp_path):
    """With no --credentials, a LOCAL database uses the project's default credentials file. If that
    file is absent the script must SKIP it, never print a PASS for it. To make 'absent' certain,
    run a copy of the scripts inside an empty project folder."""
    url, _ = seeded
    project = tmp_path / "project"
    shutil.copytree(ROOT / "scripts", project / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(ROOT / "migrations", project / "migrations")
    assert not (project / ".demo-credentials.json").exists()
    code, output = run("verify_stage1.py", "--read-only", url=url, root=project)
    assert code == 0 and "SKIP  .demo-credentials.json not found" in output
    assert "tokens hash to the values" not in output and "credentials file" not in output


def test_verify_against_a_remote_target_never_writes_and_never_uses_the_local_file():
    code, output = run("verify_stage1.py", url=REMOTE_DIRECT.replace("neon.tech", "invalid"))
    assert "Mode:     read-only" in output  # forced, although --read-only was not passed
    assert "Database: remote host (direct)" in output
    assert_no_leak(output)


def test_verify_refuses_a_pooled_connection():
    code, output = run("verify_stage1.py", url=REMOTE_POOLED)
    assert code != 0 and "pooled" in output
    assert_no_leak(output)

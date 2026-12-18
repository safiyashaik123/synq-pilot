"""scripts/check_config.py: offline, and only ever prints masked facts."""
import os
import socket
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

import check_config

ROOT = Path(__file__).resolve().parent.parent
PW = "FAKEPW-chk-4d2e"
REGION = "ap-southeast-1.aws.neon.tech"
POOLED = "postgresql://neondb_owner:%s@ep-cool-sun-a1b2c3d4-pooler.%s/neondb?sslmode=require&channel_binding=require" % (PW, REGION)
DIRECT = POOLED.replace("-pooler", "")
OTHER = DIRECT.replace("a1b2c3d4", "zzzzzzzz")
LOCAL = "postgresql://postgres:pw@localhost:5432/synq_dev"


def leak_free(text):
    return PW not in text and "ep-cool" not in text and "neon.tech" not in text and "a1b2c3d4" not in text and "zzzzzzzz" not in text


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    """Run check_config.main() against a private environment and a private .env file."""
    base = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "SYSTEMROOT", "TEMP", "TMP")}
    clean = dict(base)
    monkeypatch.setattr(os, "environ", clean)

    def run(file_lines=None, shell=None, args=()):
        clean.clear()                      # main() copies the file into the environment: start every run fresh
        clean.update(base)
        path = tmp_path / ".env.neon"
        if file_lines is not None:
            path.write_text("\n".join(file_lines) + "\n", encoding="utf-8")
        clean["SYNQ_ENV_FILE"] = str(path)
        clean.update(shell or {})
        return check_config.main(list(args))
    return run


def test_a_correct_neon_pair_has_no_problems_and_shows_only_safe_facts(cfg, capsys):
    code = cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=" + DIRECT])
    out = capsys.readouterr().out
    assert code == 0 and "Result: no problems found" in out
    assert "remote host (pooled), database 'neondb', user 'neondb_owner'" in out
    assert "remote host (direct), database 'neondb', user 'neondb_owner'" in out
    assert "yes: both have target id" in out and "SSL: sslmode=require (encrypted)" in out
    assert "Configuration file: .env.neon (found)" in out and "Nothing below connects to a database" in out
    assert leak_free(out) and "postgresql://" not in out and str(ROOT) not in out


def test_the_same_database_gives_the_same_target_id_for_both_urls(cfg, capsys):
    cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=" + DIRECT])
    ids = [line.split("target id ")[1].split()[0].rstrip(",") for line in capsys.readouterr().out.splitlines()
           if "target id" in line and "database '" in line]
    assert len(ids) == 2 and ids[0] == ids[1] and len(ids[0]) == 8


def test_nothing_set_is_a_problem(cfg, capsys):
    assert cfg() == 1
    out = capsys.readouterr().out
    assert "NOT FOUND" in out and "DATABASE_URL is not set." in out and "DATABASE_URL_DIRECT is not set." in out


def test_a_pooled_string_in_the_direct_slot_is_a_problem(cfg, capsys):
    assert cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=" + POOLED]) == 1
    out = capsys.readouterr().out
    assert "PROBLEM: DATABASE_URL_DIRECT is a pooled connection" in out and leak_free(out)


def test_a_direct_string_in_the_app_slot_is_a_problem_unless_allowed(cfg, capsys):
    assert cfg(["DATABASE_URL=" + DIRECT, "DATABASE_URL_DIRECT=" + DIRECT]) == 1
    assert "PROBLEM: DATABASE_URL is a direct Neon string" in capsys.readouterr().out
    assert cfg(["DATABASE_URL=" + DIRECT, "DATABASE_URL_DIRECT=" + DIRECT, "ALLOW_DIRECT_NEON=1"]) == 0
    assert "allowed only because ALLOW_DIRECT_NEON=1" in capsys.readouterr().out


def test_different_databases_are_a_problem_that_names_both_ids(cfg, capsys):
    assert cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=" + OTHER]) == 1
    out = capsys.readouterr().out
    assert "point at different databases" in out and "will refuse to run" in out and leak_free(out)


def test_a_missing_sslmode_is_a_problem(cfg, capsys):
    assert cfg(["DATABASE_URL=" + POOLED.split("?")[0], "DATABASE_URL_DIRECT=" + DIRECT]) == 1
    out = capsys.readouterr().out
    assert "does not require SSL" in out and leak_free(out)


def test_pasted_whitespace_and_quotes_are_accepted(cfg, capsys):
    assert cfg(["DATABASE_URL=\"  %s  \"" % POOLED, "DATABASE_URL_DIRECT='%s'" % DIRECT]) == 0


def test_a_psql_command_is_reported_without_being_echoed(cfg, capsys):
    assert cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=psql '%s'" % DIRECT]) == 1
    out = capsys.readouterr().out
    assert "Paste only the URL" in out and leak_free(out)


def test_expect_remote_and_local(cfg, capsys):
    assert cfg(["DATABASE_URL=" + LOCAL, "DATABASE_URL_DIRECT=" + LOCAL], args=["--expect", "remote"]) == 1
    assert "is local but --expect remote was given" in capsys.readouterr().out
    assert cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=" + DIRECT], args=["--expect", "local"]) == 1
    assert "remote host (pooled) but --expect local was given" in capsys.readouterr().out
    assert cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=" + DIRECT], args=["--expect", "remote"]) == 0
    assert cfg(["DATABASE_URL=" + LOCAL, "DATABASE_URL_DIRECT=" + LOCAL], args=["--expect", "local"]) == 0


def test_a_stale_shell_variable_is_reported_as_overriding_the_file(cfg, capsys):
    """The scenario this script exists for: .env.neon says Neon, but an old shell variable says local."""
    assert cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=" + DIRECT], shell={"DATABASE_URL_DIRECT": LOCAL}) == 1
    out = capsys.readouterr().out
    assert "your shell environment (it DIFFERS from the file, and the shell wins)" in out
    assert "different databases" in out


def test_a_shell_variable_equal_to_the_file_is_just_a_shell_variable(cfg, capsys):
    cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=" + DIRECT], shell={"DATABASE_URL_DIRECT": DIRECT})
    out = capsys.readouterr().out
    assert "[your shell environment]" in out and "DIFFERS" not in out and "[the file]" in out


def test_two_different_local_databases_are_only_a_warning(cfg, capsys):
    assert cfg(["DATABASE_URL=" + LOCAL, "DATABASE_URL_DIRECT=" + LOCAL.replace("synq_dev", "synq_other")]) == 0
    assert "warning: the two LOCAL URLs point at different databases" in capsys.readouterr().out


def test_the_test_database_url_is_judged_but_not_required(cfg, capsys):
    base = ["DATABASE_URL=" + LOCAL, "DATABASE_URL_DIRECT=" + LOCAL]
    assert cfg(base) == 0 and "only the test suite needs it" in capsys.readouterr().out
    assert cfg(base + ["TEST_DATABASE_URL=" + LOCAL.replace("synq_dev", "synq_test")]) == 0
    assert "OK: the test suite would accept it" in capsys.readouterr().out
    assert cfg(base + ["TEST_DATABASE_URL=" + LOCAL]) == 0     # a warning, not a problem
    assert "would REFUSE TEST_DATABASE_URL" in capsys.readouterr().out


def test_the_optional_settings_and_the_timeout_are_shown(cfg, capsys):
    cfg(["DATABASE_URL=" + LOCAL, "DATABASE_URL_DIRECT=" + LOCAL, "POOL_MAX_SIZE=7"])
    out = capsys.readouterr().out
    assert "POOL_MAX_SIZE: 7  [the file]" in out and "connection time limit: 10 s" in out


def test_it_never_connects_to_anything(cfg, monkeypatch, capsys):
    def boom(*a, **k):
        raise AssertionError("check_config must not open a connection")
    monkeypatch.setattr(psycopg, "connect", boom)
    monkeypatch.setattr(psycopg.Connection, "connect", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    assert cfg(["DATABASE_URL=" + POOLED, "DATABASE_URL_DIRECT=" + DIRECT, "TEST_DATABASE_URL=" + LOCAL.replace("synq_dev", "x_test")]) == 0


def test_its_source_has_no_way_to_connect():
    source = (ROOT / "scripts" / "check_config.py").read_text(encoding="utf-8")
    assert "import psycopg" not in source and "from psycopg" not in source
    assert ".connect(" not in source and "socket" not in source and "requests" not in source and "httpx" not in source


def test_as_a_real_process_it_prints_only_masked_facts_and_sets_the_exit_code(tmp_path):
    env_file = tmp_path / ".env.neon"
    env_file.write_text("DATABASE_URL=%s\nDATABASE_URL_DIRECT=%s\n" % (POOLED, DIRECT), encoding="utf-8")
    environment = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "DATABASE_URL_DIRECT", "TEST_DATABASE_URL")}
    environment["SYNQ_ENV_FILE"] = str(env_file)
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_config.py"), "--expect", "remote"], cwd=ROOT,
                          env=environment, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "Result: no problems found" in done.stdout and leak_free(done.stdout + done.stderr)
    env_file.write_text("DATABASE_URL=%s\nDATABASE_URL_DIRECT=%s\n" % (POOLED, OTHER), encoding="utf-8")
    done = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_config.py")], cwd=ROOT, env=environment,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and leak_free(done.stdout + done.stderr)

"""Checks on the repository itself (no database needed): what git ignores, and which
dependencies ship to production."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _requirement_names(path):
    names = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line and not line.startswith("-"):
            names.add(line.split("==")[0].split("[")[0].lower())
    return names


def test_runtime_requirements_do_not_contain_test_tools():
    runtime = _requirement_names(ROOT / "requirements.txt")
    assert {"fastapi", "uvicorn", "pydantic", "psycopg", "psycopg-pool"} <= runtime
    assert not runtime & {"pytest", "httpx"}


def test_dev_requirements_include_runtime_and_test_tools():
    text = (ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    assert "-r requirements.txt" in text
    assert {"pytest", "httpx"} <= _requirement_names(ROOT / "requirements-dev.txt")


def test_every_requirement_is_pinned_to_an_exact_version():
    for name in ("requirements.txt", "requirements-dev.txt"):
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            line = line.split("#")[0].strip()
            if line and not line.startswith("-"):
                assert "==" in line, "%s: %r is not pinned" % (name, line)


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
@pytest.mark.parametrize("path,ignored", [
    (".env", True), (".env.neon", True), (".env.production", True), (".env.local", True),
    (".env.example", False),                       # the template MUST be committed
    (".demo-credentials.json", True), (".demo-credentials.neon.json", True),
    (".demo-credentials.json.bak", True), (".demo-credentials.json.tmp", True),
    ("neon-credentials.json", True), ("prod_credentials.json", True),
    (".venv/lib/x.py", True), ("app/__pycache__/x.pyc", True), (".pytest_cache/x", True),
    ("app/main.py", False), ("requirements.txt", False), ("README.md", False), ("events.jsonl", False),
])
def test_gitignore_rules(tmp_path, path, ignored):
    shutil.copy(ROOT / ".gitignore", tmp_path / ".gitignore")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    result = subprocess.run(["git", "-C", str(tmp_path), "check-ignore", "-q", "--no-index", path])
    assert (result.returncode == 0) is ignored, path

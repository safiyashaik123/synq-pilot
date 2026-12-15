"""Shared helpers for the Stage 1 scripts (migrate, seed_credentials, verify_stage1).

Nothing in here ever prints a password or a token.
"""
import hashlib
import os
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = ROOT / "migrations"
ENV_FILE = ROOT / ".env"
CREDENTIALS_FILE = ROOT / ".demo-credentials.json"

# The six demo identities: (company slug, identity label, role).
# "alder_feed" and "birch_feed" are the labels used in events.jsonl.
ROSTER = (
    ("alder", "alder_feed", "feed"),
    ("alder", "alder_ops_reader", "operations"),
    ("alder", "alder_finance_reader", "finance"),
    ("birch", "birch_feed", "feed"),
    ("birch", "birch_ops_reader", "operations"),
    ("birch", "birch_finance_reader", "finance"),
)


def _read_text(path):
    """Read a small text file. Windows PowerShell 5.1 can write UTF-16 when you use
    '>' redirection, so accept that as well as normal UTF-8 (with or without BOM)."""
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def load_env_file(path=ENV_FILE):
    """Minimal .env reader: KEY=VALUE lines, '#' comments. Real environment
    variables win over the file."""
    if not path.exists():
        return
    for raw in _read_text(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def get_direct_database_url():
    load_env_file()
    url = os.environ.get("DATABASE_URL_DIRECT")
    if not url:
        raise SystemExit(
            "DATABASE_URL_DIRECT is not set.\n"
            "Create .env from the template:  Copy-Item .env.example .env   then edit it."
        )
    return url


def describe_url(url):
    """Human-readable target WITHOUT the password."""
    try:
        info = conninfo_to_dict(url)
    except Exception:
        return "(unparseable database URL)"
    return "{}:{}/{} as {}".format(
        info.get("host", "?"), info.get("port", "5432"), info.get("dbname", "?"), info.get("user", "?")
    )


def hash_token(token):
    """SHA-256 of the token (32 raw bytes). Tokens are long random strings, so a
    plain fast hash is appropriate (unlike low-entropy passwords)."""
    return hashlib.sha256(token.encode("utf-8")).digest()

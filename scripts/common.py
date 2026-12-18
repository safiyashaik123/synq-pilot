"""Shared helpers for the app and the scripts (migrate, seed_credentials, verify_stage1).

Rules for this file:
  * Nothing here ever prints a password or a token.
  * Every ConfigError message is a fixed sentence that is SAFE TO PRINT: it names the
    setting that is wrong (for example DATABASE_URL) but never contains its value.
"""
import hashlib
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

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


class ConfigError(Exception):
    """A configuration problem. str(error) is always safe to show to a person."""


# ------------------------------------------------------------------ the .env file

def _read_text(path):
    """Read a small text file. Windows PowerShell 5.1 can write UTF-16 when you use
    '>' redirection, so accept that as well as normal UTF-8 (with or without BOM)."""
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def env_file_path():
    """The .env file to read. SYNQ_ENV_FILE overrides the default (the tests use this to
    point at a file that does not exist, so no real .env leaks into a test)."""
    override = os.environ.get("SYNQ_ENV_FILE")
    return Path(override) if override else ENV_FILE


def read_env_file(path=None):
    """The KEY=VALUE pairs of a .env file as a dict ('#' comments and blank lines skipped,
    one pair of surrounding quotes removed). A missing file gives an empty dict."""
    path = path or env_file_path()
    values = {}
    if not path.exists():
        return values
    for raw in _read_text(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def load_env_file(path=None):
    """Minimal .env reader. Real environment variables win over the file."""
    for key, value in read_env_file(path).items():
        os.environ.setdefault(key, value)


# ------------------------------------------------------------------ database URLs

LOCAL_HOSTS = {"", "localhost", "127.0.0.1", "::1"}
SSL_MODES_THAT_ENCRYPT = {"require", "verify-ca", "verify-full"}


DEFAULT_CONNECT_TIMEOUT = 10  # seconds to wait for a database connection to be made


def clean_url(value):
    """A pasted connection string without the usual accidents: surrounding spaces or a
    newline (a hosting dashboard keeps them) and one pair of surrounding quotes."""
    text = (value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def parse_url(url, name):
    """Parse a connection string, or raise a ConfigError that does NOT echo the string."""
    try:
        return conninfo_to_dict(clean_url(url))
    except Exception:
        raise ConfigError("%s is not a valid PostgreSQL connection string. Paste only the URL itself, "
                          "starting with postgresql:// (no 'psql', no quotes, no spaces)." % name)


def connect_timeout_kwargs(url):
    """Keyword arguments that give a connection attempt a time limit, unless the person
    already chose one (in the URL, or with the PGCONNECT_TIMEOUT environment variable)."""
    if os.environ.get("PGCONNECT_TIMEOUT"):
        return {}
    try:
        info = conninfo_to_dict(clean_url(url))
    except Exception:
        return {}
    return {} if "connect_timeout" in info else {"connect_timeout": DEFAULT_CONNECT_TIMEOUT}


def first_host(info):
    return (info.get("host") or info.get("hostaddr") or "").split(",")[0].strip()


def is_local_host(host):
    """localhost, loopback and Unix sockets count as local. Everything else is remote."""
    return host.lower() in LOCAL_HOSTS or host.startswith("/")


def is_local_url(url):
    return is_local_host(first_host(parse_url(url, "the database URL")))


def is_pooled_host(host):
    """Neon's pooled endpoint name ends in '-pooler' (ep-name-123456-pooler.region.aws.neon.tech)."""
    return host.split(".")[0].lower().endswith("-pooler")


def is_neon_host(host):
    return host.lower().endswith(".neon.tech")


def check_remote_ssl(info, name):
    """A remote database must be reached over an encrypted connection."""
    if not is_local_host(first_host(info)) and info.get("sslmode") not in SSL_MODES_THAT_ENCRYPT:
        raise ConfigError("%s points at a remote database but does not require SSL. "
                          "Add sslmode=require to the connection string." % name)


def check_not_pooled(info, name):
    if is_pooled_host(first_host(info)):
        raise ConfigError("%s is a pooled connection (its host name contains '-pooler'). "
                          "Migrations and admin scripts must use the direct connection string." % name)


def describe_url(url):
    """Human-readable target WITHOUT the password and WITHOUT a remote host name."""
    try:
        info = conninfo_to_dict(url)
    except Exception:
        return "(unparseable database URL)"
    host = first_host(info)
    if is_local_host(host):
        shown = host or "local socket"
    else:
        shown = "remote host (%s)" % ("pooled" if is_pooled_host(host) else "direct")
    return "{}:{}/{} as {}".format(shown, info.get("port", "5432"),
                                   info.get("dbname") or info.get("user", "?"), info.get("user", "?"))


def get_direct_database_url():
    """The DIRECT (non-pooled) connection used by migrations, seeding and verification."""
    load_env_file()
    url = clean_url(os.environ.get("DATABASE_URL_DIRECT", ""))
    if not url:
        raise SystemExit(
            "DATABASE_URL_DIRECT is not set.\n"
            "Create .env from the template:  Copy-Item .env.example .env   then edit it."
        )
    try:
        info = parse_url(url, "DATABASE_URL_DIRECT")
        check_remote_ssl(info, "DATABASE_URL_DIRECT")
        check_not_pooled(info, "DATABASE_URL_DIRECT")
    except ConfigError as exc:
        raise SystemExit("Configuration error: %s" % exc)
    return url


def target_key(url, name="the database URL"):
    """Identify WHICH database a URL points at: (host, port, database). A pooled and a
    direct URL of the same Neon database give the same key."""
    info = parse_url(url, name)
    host = first_host(info).lower()
    if is_local_host(host):
        host = "local"
    else:
        label, _, rest = host.partition(".")
        host = re.sub(r"-pooler$", "", label) + "." + rest
    return host, str(info.get("port") or "5432"), info.get("dbname") or info.get("user") or ""


def check_app_and_direct(direct_url, modifying, environ=None):
    """Compare DATABASE_URL (what the app uses) with DATABASE_URL_DIRECT (what a script is about
    to use). Returns (stop, text): text (possibly empty) is to be printed; stop=True means the
    script must end without changing anything.

    Only a mismatch is a problem, and only when at least one of the two is REMOTE: that is the
    "migrated one database, the app uses another" mistake (or a stale variable in your shell).
    Nothing is checked when DATABASE_URL is not set, and two local databases may differ.
    A script that changes nothing (modifying=False) gets a warning instead of a stop."""
    environ = os.environ if environ is None else environ
    app_url = clean_url(environ.get("DATABASE_URL", ""))
    if not app_url:
        return False, ""
    try:
        app_local = is_local_url(app_url)
        direct_local = is_local_url(direct_url)
        same = target_key(app_url, "DATABASE_URL") == target_key(direct_url, "DATABASE_URL_DIRECT")
    except ConfigError:
        return False, ("Warning: DATABASE_URL is set but is not a valid connection string, "
                       "so it was not compared with DATABASE_URL_DIRECT.")
    if same or (app_local and direct_local):
        return False, ""
    text = ("DATABASE_URL and DATABASE_URL_DIRECT point at DIFFERENT databases:\n"
            "  DATABASE_URL        -> %s\n  DATABASE_URL_DIRECT -> %s\n"
            "The app and the migrations must use the same database. Check for an old DATABASE_URL in this "
            "shell (a real environment variable beats the .env file) and which SYNQ_ENV_FILE is selected."
            % (describe_target(app_url), describe_target(direct_url)))
    if modifying:
        return True, text + "\nNothing was changed."
    return False, "Warning: " + text


def check_test_database_safety(test_url, other_urls, allow_remote=False):
    """The test suite WIPES its database, so refuse anything that could be a real one.
    other_urls maps a setting name (DATABASE_URL, ...) to its URL, or None if unset."""
    info = parse_url(test_url, "TEST_DATABASE_URL")
    dbname = info.get("dbname") or ""
    if not dbname.endswith("_test"):
        raise ConfigError("TEST_DATABASE_URL must name a database whose name ends in '_test'.")
    if not is_local_host(first_host(info)) and not allow_remote:
        raise ConfigError("TEST_DATABASE_URL points at a remote host. The tests wipe their database, "
                          "so a remote one needs ALLOW_REMOTE_TEST_DATABASE=1 as well.")
    test_key = target_key(test_url, "TEST_DATABASE_URL")
    for name, url in other_urls.items():
        if not url:
            continue
        other_key = target_key(url, name)
        if other_key == test_key:
            raise ConfigError("TEST_DATABASE_URL points at the same database as %s." % name)
        if other_key[2] == test_key[2]:
            raise ConfigError("TEST_DATABASE_URL has the same database name as %s." % name)


# ------------------------------------------------------------------ confirming a remote target

def target_fingerprint(url):
    """A short, non-secret ID of WHICH database a URL points at (host, port, database).
    The host name itself is never shown, but the ID lets you see that two runs target the
    same database, and that a different URL is a different one. A pooled and a direct URL of
    the same Neon database give the same ID."""
    return hashlib.sha256("|".join(target_key(url)).encode("utf-8")).hexdigest()[:8]


def describe_target(url):
    """One safe line for a confirmation: kind of host, database, user and the target ID."""
    info = parse_url(url, "the database URL")
    host = first_host(info)
    kind = "local" if is_local_host(host) else "remote host (%s)" % ("pooled" if is_pooled_host(host) else "direct")
    return "%s, database '%s', user '%s', target id %s" % (
        kind, info.get("dbname") or info.get("user") or "?", info.get("user") or "?", target_fingerprint(url))


def require_remote_confirmation(url, action, confirmed, interactive=False, ask=input):
    """Guard for anything that CHANGES a database. A local database needs no confirmation.
    A remote one needs --confirm-remote, and (when a person is at the keyboard) typing the
    database name as well. Returns None if the action may go ahead, otherwise a sentence to
    print; in that case nothing has been changed."""
    if is_local_url(url):
        return None
    info = parse_url(url, "the database URL")
    dbname = info.get("dbname") or info.get("user") or ""
    banner = "Target: %s" % describe_target(url)
    if not confirmed:
        return ("%s\nThis would %s a REMOTE database. Nothing was changed.\n"
                "If this is the database you mean, run the same command again with --confirm-remote.\n"
                "If it is not, check that no old DATABASE_URL_DIRECT is set in this shell "
                "and which SYNQ_ENV_FILE is selected." % (banner, action))
    print(banner)
    if interactive:
        answer = ask("Type the database name (%s) to continue: " % dbname)
        if answer.strip() != dbname:
            return "The name did not match. Nothing was changed."
    return None


# ------------------------------------------------------------------ redaction

URL_RE = re.compile(r"postgres(?:ql)?://[^\s'\"<>]+", re.I)
PASSWORD_PAIR_RE = re.compile(r"(?i)\b(password|sslpassword)\s*=\s*('[^']*'|\"[^\"]*\"|\S+)")
SERVER_RE = re.compile(r'connection to server at "[^"]*"(?: \([^)]*\))?')
NEON_HOST_RE = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.neon\.tech\b", re.I)
NEON_ENDPOINT_RE = re.compile(r"\bep-[a-z0-9]+(?:-[a-z0-9]+)+\b", re.I)  # ep-cool-sun-a1b2c3d4[-pooler]
BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
TOKEN_RE = re.compile(r"\bsynq_[A-Za-z0-9_-]{16,}")
URL_ENV_VARS = ("DATABASE_URL", "DATABASE_URL_DIRECT", "TEST_DATABASE_URL")
MIN_SECRET_LENGTH = 4  # shorter strings would corrupt ordinary words if replaced everywhere


def configured_secrets():
    """Passwords, raw URLs and remote host names found in the configured database URLs."""
    found = set()
    for name in URL_ENV_VARS:
        url = clean_url(os.environ.get(name, ""))
        if not url:
            continue
        found.add(url)
        try:
            info = conninfo_to_dict(url)
            found.add(info.get("password") or "")
            host = first_host(info)
            if host and not is_local_host(host):
                found.add(host)
            found.add(urlsplit(url).password or "")  # the percent-encoded spelling
        except Exception:
            continue
    return {s for s in found if len(s) >= MIN_SECRET_LENGTH}


def redact_text(text, secrets=()):
    """Remove database URLs, passwords, server host names and tokens from a piece of text."""
    text = str(text)
    text = URL_RE.sub("postgresql://[redacted]", text)
    text = PASSWORD_PAIR_RE.sub(r"\1=[redacted]", text)
    text = SERVER_RE.sub('connection to server at "[redacted]"', text)
    text = NEON_HOST_RE.sub("[redacted-host]", text)
    text = NEON_ENDPOINT_RE.sub("[redacted-endpoint]", text)
    text = BEARER_RE.sub("Bearer [redacted]", text)
    text = TOKEN_RE.sub("[redacted-token]", text)
    for secret in sorted(set(secrets), key=len, reverse=True):
        if len(secret) >= MIN_SECRET_LENGTH:
            text = text.replace(secret, "[redacted]")
    return text


def safe_text(text):
    """redact_text() with the secrets from the current environment. Use this for anything a
    script prints that came from a library (database error messages, for example)."""
    return redact_text(text, configured_secrets())


def hash_token(token):
    """SHA-256 of the token (32 raw bytes). Tokens are long random strings, so a
    plain fast hash is appropriate (unlike low-entropy passwords)."""
    return hashlib.sha256(token.encode("utf-8")).digest()

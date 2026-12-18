"""Check your database configuration WITHOUT connecting to anything.

    python scripts\\check_config.py                       # reads .env (or the file named by SYNQ_ENV_FILE)
    python scripts\\check_config.py --expect remote       # also fail unless both URLs are REMOTE (Neon)
    python scripts\\check_config.py --expect local        # ... or unless both are local

It never opens a network connection. It prints only safe facts: which kind of host each URL
is (pooled, direct or local), the database and user names, a short target id (the same database
gives the same id, and the host name itself is never shown), whether SSL is acceptable, and
where each value comes from (your shell or the file). It never prints a password, a host name or
a URL. Exit code: 0 = no problems found, 1 = at least one problem, 2 = bad usage.

Why it exists: run it before migrate.py / seed_credentials.py / the app, so that a stale variable in
your shell, a pooled string in the wrong place, or a URL that points at a different database is
caught while nothing has been touched.
"""
import argparse
import os
import sys

from common import (ConfigError, DEFAULT_CONNECT_TIMEOUT, check_not_pooled, check_remote_ssl, check_test_database_safety,
                    clean_url, env_file_path, first_host, is_local_host, is_neon_host, is_pooled_host, parse_url,
                    read_env_file, target_fingerprint, target_key)

URL_NAMES = ("DATABASE_URL", "DATABASE_URL_DIRECT", "TEST_DATABASE_URL")
OPTIONAL = ("POOL_MAX_SIZE", "POOL_TIMEOUT_SECONDS", "ALLOW_DIRECT_NEON", "ALLOW_REMOTE_TEST_DATABASE", "PGCONNECT_TIMEOUT")


class Report:
    def __init__(self):
        self.problems = []
        self.warnings = []

    def say(self, text):
        print(text)

    def problem(self, text):
        self.problems.append(text)
        print("  PROBLEM: %s" % text)

    def warn(self, text):
        self.warnings.append(text)
        print("  warning: %s" % text)


def source_of(name, shell_before, file_values):
    """Where the value came from, as safe words. Values are never printed."""
    if name in shell_before:
        if name in file_values and clean_url(file_values[name]) != clean_url(shell_before[name]):
            return "your shell environment (it DIFFERS from the file, and the shell wins)"
        return "your shell environment"
    return "the file" if name in file_values else "not set"


def kind_of(url):
    info = parse_url(url, "the URL")
    host = first_host(info)
    if is_local_host(host):
        return "local"
    return "remote host (%s)" % ("pooled" if is_pooled_host(host) else "direct")


def describe(url):
    info = parse_url(url, "the URL")
    return "%s, database '%s', user '%s', target id %s" % (
        kind_of(url), info.get("dbname") or info.get("user") or "?", info.get("user") or "?", target_fingerprint(url))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--expect", choices=("local", "remote"),
                        help="fail unless DATABASE_URL and DATABASE_URL_DIRECT are both local, or both remote")
    args = parser.parse_args(argv)

    shell_before = dict(os.environ)       # what your shell had BEFORE the file is read
    path = env_file_path()
    file_values = read_env_file(path)
    for key, value in file_values.items():
        os.environ.setdefault(key, value)

    report = Report()
    print("Configuration file: %s (%s)" % (path.name, "found" if path.exists() else "NOT FOUND, using the shell only"))
    print("Nothing below connects to a database.\n")

    urls = {}
    for name in URL_NAMES:
        raw = clean_url(os.environ.get(name, ""))
        print("%s  [%s]" % (name, source_of(name, shell_before, file_values)))
        if not raw:
            if name == "TEST_DATABASE_URL":
                print("  not set (only the test suite needs it)")
            else:
                report.problem("%s is not set." % name)
            continue
        try:
            info = parse_url(raw, name)
        except ConfigError as exc:
            report.problem(str(exc))
            continue
        urls[name] = raw
        print("  %s" % describe(raw))
        try:
            check_remote_ssl(info, name)
            if not is_local_host(first_host(info)):
                print("  SSL: sslmode=%s (encrypted)" % info.get("sslmode"))
        except ConfigError as exc:
            report.problem(str(exc))
        if "connect_timeout" in info:
            print("  connect_timeout: set in the URL (kept)")

    app, direct = urls.get("DATABASE_URL"), urls.get("DATABASE_URL_DIRECT")
    allow_direct = os.environ.get("ALLOW_DIRECT_NEON", "").strip() == "1"
    print("\nRoles")
    if app:
        host = first_host(parse_url(app, "DATABASE_URL"))
        if is_neon_host(host) and not is_pooled_host(host):
            if allow_direct:
                report.warn("DATABASE_URL is a direct Neon string; allowed only because ALLOW_DIRECT_NEON=1.")
            else:
                report.problem("DATABASE_URL is a direct Neon string. The app needs the POOLED one "
                               "(host with '-pooler'), or ALLOW_DIRECT_NEON=1.")
        else:
            print("  DATABASE_URL (the app): OK")
    if direct:
        try:
            check_not_pooled(parse_url(direct, "DATABASE_URL_DIRECT"), "DATABASE_URL_DIRECT")
            print("  DATABASE_URL_DIRECT (migrations and scripts): OK, not a pooled host")
        except ConfigError as exc:
            report.problem(str(exc))

    print("\nSame database?")
    if app and direct:
        same = target_key(app, "DATABASE_URL") == target_key(direct, "DATABASE_URL_DIRECT")
        both_local = kind_of(app) == "local" and kind_of(direct) == "local"
        if same:
            print("  yes: both have target id %s" % target_fingerprint(app))
        elif both_local:
            report.warn("the two LOCAL URLs point at different databases (allowed, but is that intended?).")
        else:
            report.problem("DATABASE_URL (target id %s) and DATABASE_URL_DIRECT (target id %s) point at different "
                           "databases. migrate.py and seed_credentials.py will refuse to run."
                           % (target_fingerprint(app), target_fingerprint(direct)))
    else:
        print("  not compared (a URL is missing or invalid)")

    if args.expect:
        for name in ("DATABASE_URL", "DATABASE_URL_DIRECT"):
            if name in urls and (kind_of(urls[name]) == "local") != (args.expect == "local"):
                report.problem("%s is %s but --expect %s was given." % (name, kind_of(urls[name]), args.expect))

    test_url = urls.get("TEST_DATABASE_URL")
    if test_url:
        print("\nTest-database safety (the tests WIPE this database)")
        try:
            check_test_database_safety(test_url, {n: urls.get(n) for n in ("DATABASE_URL", "DATABASE_URL_DIRECT")},
                                       allow_remote=os.environ.get("ALLOW_REMOTE_TEST_DATABASE") == "1")
            print("  OK: the test suite would accept it")
        except ConfigError as exc:
            report.warn("the test suite would REFUSE TEST_DATABASE_URL: %s" % exc)

    print("\nOptional settings")
    for name in OPTIONAL:
        if os.environ.get(name):
            print("  %s: %s  [%s]" % (name, os.environ[name].strip()[:12], source_of(name, shell_before, file_values)))
    print("  connection time limit: %d s unless the URL or PGCONNECT_TIMEOUT sets one" % DEFAULT_CONNECT_TIMEOUT)

    print()
    if report.problems:
        print("Result: %d problem(s), %d warning(s). Fix the problems before running anything." %
              (len(report.problems), len(report.warnings)))
        return 1
    print("Result: no problems found (%d warning(s))." % len(report.warnings))
    return 0


if __name__ == "__main__":
    sys.exit(main())

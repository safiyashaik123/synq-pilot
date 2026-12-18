"""Create the six demo credentials.

    python scripts\\seed_credentials.py                       local database -> .demo-credentials.json
    python scripts\\seed_credentials.py --output FILE         save the tokens in FILE instead
    python scripts\\seed_credentials.py --rotate              revoke the current credentials, issue new ones
    python scripts\\seed_credentials.py --show-tokens         ALSO print the tokens (they are hidden by default)

What is stored where:
  * database:  only the SHA-256 hash of each token (never the token itself)
  * output file: the tokens, so the replay script can use them later. The file is created
    with owner-only permissions where the system supports it.
  * console:   NO tokens, unless you pass --show-tokens.

Safety rules (each one protects something you cannot easily undo):
  * A REMOTE database (for example Neon) requires --output. The default file belongs to your
    local database; writing a Neon token set over it would break your local replay.
  * The output file must be called .demo-credentials*.json (those names are git-ignored)
    or live outside the project folder, so tokens cannot be committed by accident.
  * An existing output file is never replaced unless you pass --rotate.
  * If DATABASE_URL (the app) is also set and points at a DIFFERENT database, it refuses.
  * Changing a REMOTE database needs --confirm-remote (the target is shown first; at a keyboard you
    also type the database name).
"""
import argparse
import os
import secrets
import sys
import json
from pathlib import Path

import psycopg

from common import (CREDENTIALS_FILE, ROOT, ROSTER, check_app_and_direct, connect_timeout_kwargs, describe_url,
                    get_direct_database_url, hash_token, is_local_url, require_remote_confirmation, safe_text)

SEED_LOCK_KEY = 7270002


def check_output_path(path):
    """Return an error sentence if this path is not an acceptable place for tokens, else None."""
    resolved = path.resolve()
    inside_project = ROOT in resolved.parents
    if inside_project and not resolved.name.startswith(".demo-credentials"):
        return ("The output file inside the project must be named .demo-credentials<something>.json "
                "(git ignores those names), or be placed outside the project folder.")
    if resolved.is_dir():
        return "The output path is a folder; give a file name."
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rotate", action="store_true", help="revoke existing credentials and issue new ones")
    parser.add_argument("--output", type=Path, help="file that receives the tokens (required for a remote database)")
    parser.add_argument("--confirm-remote", action="store_true",
                        help="allow changes to a REMOTE database (shows the target first)")
    parser.add_argument("--show-tokens", action="store_true", help="also print the tokens on screen, once")
    args = parser.parse_args()

    url = get_direct_database_url()
    print("Database: %s" % describe_url(url))

    if args.output is None:
        if not is_local_url(url):
            print("This is a remote database, so --output FILE is required (the default file belongs to your "
                  "local database). Example:  --output .demo-credentials.neon.json")
            return 2
        output = CREDENTIALS_FILE
    else:
        output = args.output
    problem = check_output_path(output)
    if problem:
        print(problem)
        return 2

    stop, note = check_app_and_direct(url, modifying=True)
    if note:
        print(note)
    if stop:
        return 2
    problem = require_remote_confirmation(url, "create credentials in", args.confirm_remote,
                                          interactive=sys.stdin.isatty())
    if problem:
        print(problem)
        return 2

    tmp_path = output.with_name(output.name + ".tmp")
    issued = {}
    try:
        with psycopg.connect(url, autocommit=True, **connect_timeout_kwargs(url)) as conn:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (SEED_LOCK_KEY,))
                companies = dict(conn.execute("SELECT slug, id FROM companies").fetchall())
                missing = {slug for slug, _, _ in ROSTER} - set(companies)
                if missing:
                    print("Companies missing (%s). Run  python scripts\\migrate.py  first." % ", ".join(sorted(missing)))
                    return 1

                active = conn.execute("SELECT count(*) FROM api_credentials WHERE revoked_at IS NULL").fetchone()[0]
                if active and not args.rotate:
                    print("%d active credential(s) already exist. Nothing changed. "
                          "Use --rotate to replace them with new tokens." % active)
                    return 0
                if output.exists() and not args.rotate:
                    print("%s already exists and would be overwritten. Nothing changed. Choose another --output, "
                          "delete the file yourself, or pass --rotate." % output.name)
                    return 2
                if active:
                    conn.execute("UPDATE api_credentials SET revoked_at = now() WHERE revoked_at IS NULL")

                for slug, identity, role in ROSTER:
                    token = "synq_" + secrets.token_urlsafe(32)  # 256 bits of randomness
                    conn.execute(
                        "INSERT INTO api_credentials (company_id, identity, role, key_hash) VALUES (%s, %s, %s, %s)",
                        (companies[slug], identity, role, hash_token(token)),
                    )
                    issued[identity] = {"company": slug, "role": role, "token": token}

                # Written inside the transaction so a failed commit cannot leave a
                # credentials file that does not match the database.
                tmp_path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path.write_text(json.dumps(issued, indent=2), encoding="utf-8")
                try:
                    os.chmod(tmp_path, 0o600)  # owner only (a no-op for most purposes on Windows)
                except OSError:
                    pass
        os.replace(tmp_path, output)  # transaction committed; publish the file
    except psycopg.OperationalError as exc:
        print("Could not connect to the database: %s" % safe_text(str(exc).strip().splitlines()[-1]))
        return 2
    except psycopg.Error as exc:
        print("Database error: %s" % safe_text(exc.diag.message_primary or str(exc)))
        return 1
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    print("\nCreated %d credentials (only their hashes are in the database)." % len(issued))
    for identity, info in issued.items():
        shown = info["token"] if args.show_tokens else "(hidden)"
        print("%-22s %-10s %s" % (identity, info["role"], shown))
    print("\nThe tokens were saved to %s. Do not share, commit or screenshot that file." % output.name)
    if not args.show_tokens:
        print("They are not printed on screen; re-run with --rotate --show-tokens if you need to see them once.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

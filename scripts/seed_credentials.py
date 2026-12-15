"""Create the six demo credentials.

    python scripts\\seed_credentials.py             create them (does nothing if they already exist)
    python scripts\\seed_credentials.py --rotate    revoke the current ones and issue new tokens

What is stored where:
  * database:  only the SHA-256 hash of each token (never the token itself)
  * console:   each plaintext token is printed ONCE, right after the database commit
  * .demo-credentials.json (git-ignored): a local copy so the replay script can use the
    tokens later. Delete it whenever you like; just run --rotate to get new ones.
"""
import argparse
import json
import os
import secrets
import sys

import psycopg

from common import CREDENTIALS_FILE, ROSTER, describe_url, get_direct_database_url, hash_token

SEED_LOCK_KEY = 7270002


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rotate", action="store_true", help="revoke existing credentials and issue new ones")
    args = parser.parse_args()

    url = get_direct_database_url()
    print("Database: %s" % describe_url(url))
    tmp_path = CREDENTIALS_FILE.with_name(CREDENTIALS_FILE.name + ".tmp")
    issued = {}

    try:
        with psycopg.connect(url, autocommit=True) as conn:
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
                tmp_path.write_text(json.dumps(issued, indent=2), encoding="utf-8")
        os.replace(tmp_path, CREDENTIALS_FILE)  # transaction committed; publish the file
    except psycopg.Error as exc:
        print("Database error: %s" % (exc.diag.message_primary or str(exc)))
        return 1
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    print("\nCreated %d credentials. Copy them now if you need them: they are shown only this once.\n" % len(issued))
    for identity, info in issued.items():
        print("%-22s %-10s %s" % (identity, info["role"], info["token"]))
    print("\nA local copy was saved to %s (git-ignored). Do not share or screenshot it." % CREDENTIALS_FILE.name)
    return 0


if __name__ == "__main__":
    sys.exit(main())

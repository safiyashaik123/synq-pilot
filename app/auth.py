"""Bearer-token authentication and role checks.

The token is hashed (SHA-256) and looked up in api_credentials. The company and role
come from that database row. They are never read from the request body or headers.
"""
from dataclasses import dataclass

from fastapi import Depends, Request

from app.errors import ApiError
from scripts.common import hash_token


@dataclass(frozen=True)
class Principal:
    credential_id: int
    company_id: int
    company_slug: str
    identity: str
    role: str


LOOKUP_SQL = """
SELECT k.id, k.company_id, c.slug, k.identity, k.role
FROM api_credentials k
JOIN companies c ON c.id = k.company_id
WHERE k.key_hash = %s AND k.revoked_at IS NULL
"""


def _unauthorized():
    return ApiError(401, "unauthorized", "A valid bearer token is required.",
                    headers={"WWW-Authenticate": "Bearer"})


def get_pool(request: Request):
    return request.app.state.pool


def _token_from_header(request):
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized()
    return token


def authenticate(request: Request) -> Principal:
    token = _token_from_header(request)
    with get_pool(request).connection() as conn:
        row = conn.execute(LOOKUP_SQL, (hash_token(token),)).fetchone()
    if row is None:  # unknown token and revoked token look identical to the caller
        raise _unauthorized()
    return Principal(*row)


def require_roles(*allowed):
    """Build a FastAPI dependency: authenticate first (401), then check the role (403)."""

    def dependency(request: Request) -> Principal:
        principal = authenticate(request)
        if principal.role not in allowed:
            raise ApiError(403, "forbidden", "This credential's role is not allowed to use this endpoint.")
        return principal

    return Depends(dependency)


feed_only = require_roles("feed")
reader_only = require_roles("operations", "finance")

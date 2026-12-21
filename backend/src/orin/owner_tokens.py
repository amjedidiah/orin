"""Owner access tokens: named keys that let a script, CLI or app act as the owner.

The browser proves it is the owner with a session cookie. Clients that can't hold a cookie
send `Authorization: Bearer <token>` instead. Only a hash of each token is stored, so a token
is shown once, when it is made. ORIN_OWNER_TOKEN itself is never accepted this way: it only
opens a browser session.
"""

import secrets
from datetime import UTC, datetime, timedelta

from orin.db import OwnerToken, Store
from orin.mcp_server import hash_token

OWNER_TOKEN_PREFIX = "orin_owner_"

# Recording every request would write to the database on each call; a minute is close enough.
TOUCH_INTERVAL = timedelta(minutes=1)


def new_owner_token() -> str:
    return OWNER_TOKEN_PREFIX + secrets.token_urlsafe(32)


def owner_token_id() -> str:
    return f"owner-{secrets.token_hex(4)}"


def bearer(authorization: str | None) -> str | None:
    if authorization is None:
        return None
    scheme, _, credentials = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return credentials.strip() or None


async def owner_token_for(store: Store, token: str) -> OwnerToken | None:
    """The live owner token this bearer value belongs to, recording that it was used."""
    if not token.startswith(OWNER_TOKEN_PREFIX):
        return None
    found = await store.owner_token_by_hash(hash_token(token))
    if found is None:
        return None
    last_used = datetime.fromisoformat(found.last_used_at) if found.last_used_at else None
    if last_used is None or datetime.now(UTC) - last_used >= TOUCH_INTERVAL:
        await store.touch_owner_token(found.id, found.last_used_at)
    return found

"""How much Orin trusts an agent, and the limits an outside agent works under.

An own agent is one the owner runs (Claude Code, Codex, Cursor): it is trusted like the owner,
as before. An outside agent is run by someone else, whether it connects over MCP or Orin calls
it over A2A. Everything it writes is held until the owner accepts it, it reads only what the
owner shares, its token expires, and it is held to a call rate and a monthly spending cap.
Spending is what agents report about their own steps; Orin can't see a vendor's bill.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

from orin.db import OUTSIDE_TRUST, SHARE_KEYS

# What a new outside agent gets until the owner changes it.
OUTSIDE_TOKEN_DAYS = 30
OUTSIDE_CALLS_PER_MINUTE = 30
OUTSIDE_MONTHLY_CAP_USD = 10.0
MAX_TOKEN_DAYS = 365
# The tool error an outside agent gets for something the owner hasn't shared.
NOT_SHARED = "The owner hasn't shared their {what} with you."
WHAT = {
    "memory": "memory",
    "profile": "profile",
    "conversations": "conversations",
    "vault": "synced notes",
}
assert set(WHAT) == set(SHARE_KEYS)


def not_shared(what: str) -> str:
    return NOT_SHARED.format(what=WHAT[what])


def expiry(days: int, at: datetime) -> str:
    return (at + timedelta(days=days)).isoformat()


def outside_defaults(at: datetime, token: bool) -> dict[str, Any]:
    """The limits a new outside agent starts with; `token` when it has one (MCP)."""
    defaults: dict[str, Any] = {
        "trust": OUTSIDE_TRUST,
        "sharing": [],
        "rate_per_minute": OUTSIDE_CALLS_PER_MINUTE,
        "monthly_cap_usd": OUTSIDE_MONTHLY_CAP_USD,
    }
    if token:
        defaults["expires_at"] = expiry(OUTSIDE_TOKEN_DAYS, at)
    return defaults


def expired(expires_at: str | None, at: datetime) -> bool:
    return expires_at is not None and datetime.fromisoformat(expires_at) <= at


def month_window(at: datetime) -> tuple[datetime, datetime]:
    """The calendar month (UTC) `at` falls in: its first moment and the next month's."""
    at = at.astimezone(UTC)
    start = at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    following = (start + timedelta(days=32)).replace(day=1)
    return start, following

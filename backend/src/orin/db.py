"""Storage: the append-only event log, what is derived from it, images and connected agents.

Two backends with one interface: SQLite for local development and tests, Postgres (Neon)
when `DATABASE_URL` is set, e.g. on Vercel where there is no persistent disk. Both
prepare their schema on first use, so nothing depends on app startup hooks.
"""

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import aiosqlite
import asyncpg

from orin.crypto import PLAIN, Cipher, Unreadable
from orin.privacy import HEALTH, NOT_SENSITIVE, health_category, withheld
from orin.semantic import Embedder, EmbeddingError, vector_literal

log = logging.getLogger(__name__)

# Columns added after their table first shipped. `CREATE TABLE IF NOT EXISTS` leaves an
# existing table alone, so each store adds these where they are missing.
ADDED_COLUMNS = (
    ("agents", "limited_until", "TEXT"),
    ("agents", "limited_reason", "TEXT"),
    ("agents", "pending_cursor", "BIGINT"),
    ("agents", "pending_at", "TEXT"),
    ("handoffs", "assignment", "INTEGER NOT NULL DEFAULT 1"),
    # A privacy category such as "health", and whether the owner shared that fact anyway.
    ("facts", "category", "TEXT"),
    ("facts", "shared", "INTEGER NOT NULL DEFAULT 0"),
    # What kind of work an agent takes (coder, researcher, ops); None takes any.
    ("agents", "role", "TEXT"),
    # The role a handoff was routed for, its limits (JSON), and what it has used so far.
    ("handoffs", "role", "TEXT"),
    ("handoffs", "limits", "TEXT"),
    ("handoffs", "deadline", "TEXT"),
    ("handoffs", "steps", "INTEGER NOT NULL DEFAULT 0"),
    ("handoffs", "cost_usd", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
    ("handoffs", "timeouts", "INTEGER NOT NULL DEFAULT 0"),
    # The structured completion (summary, files changed, commands run, limitations), as JSON.
    ("handoffs", "outcome", "TEXT"),
    # The plan an agent sent for the owner's approval, and the decision (JSON).
    ("handoffs", "approval", "TEXT"),
    # How Orin reaches an agent: "mcp" (it connects with its token) or "a2a" (Orin calls the
    # endpoint its Agent Card names). An A2A agent keeps the card the owner accepted, as JSON,
    # with where it came from, when it was last read and whether its signature checked out.
    ("agents", "kind", "TEXT NOT NULL DEFAULT 'mcp'"),
    ("agents", "card_url", "TEXT"),
    ("agents", "endpoint", "TEXT"),
    ("agents", "provider", "TEXT"),
    ("agents", "description", "TEXT"),
    ("agents", "card", "TEXT"),
    ("agents", "card_sha256", "TEXT"),
    ("agents", "card_checked_at", "TEXT"),
    ("agents", "card_signed", "TEXT"),
    # The owner's note on how the agent works, shown on the board; the router never reads it.
    ("agents", "style", "TEXT"),
    # "own" (the owner runs it, today's behaviour) or "outside" (someone else does). An outside
    # agent's writes are held for review, it gets only what `sharing` names, its token expires,
    # and it may make `rate_per_minute` calls a minute and spend `monthly_cap_usd` a month.
    ("agents", "trust", "TEXT NOT NULL DEFAULT 'own'"),
    ("agents", "expires_at", "TEXT"),
    ("agents", "sharing", "TEXT"),
    ("agents", "rate_per_minute", "INTEGER"),
    ("agents", "monthly_cap_usd", "DOUBLE PRECISION"),
    # Written by an outside agent and not yet accepted by the owner: kept from every model and
    # agent. A conversation the owner kept private is 2 and stays out for good.
    ("facts", "held", "INTEGER NOT NULL DEFAULT 0"),
    ("conversations", "held", "INTEGER NOT NULL DEFAULT 0"),
    # What each progress step cost, so spending adds up per agent, not per handoff.
    ("handoff_progress", "cost_usd", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
    # When the owner last set the credential an A2A agent's card asks for (the credential
    # itself is sealed in `kv`); None while there is none.
    ("agents", "credential_at", "TEXT"),
    # A handoff sent to an A2A agent: the remote task and context ids, what Orin knows of the
    # remote task (JSON: agent, assignment, state, question, push token hash, ...), and 1 while
    # that task may still be running, so a moved or finished handoff's task gets cancelled.
    ("handoffs", "remote_task_id", "TEXT"),
    ("handoffs", "remote_context_id", "TEXT"),
    ("handoffs", "remote", "TEXT"),
    ("handoffs", "remote_open", "INTEGER NOT NULL DEFAULT 0"),
    # The owner's view of finished work: "good" or "poor", an optional note, and when.
    ("handoffs", "rating", "TEXT"),
    ("handoffs", "rating_note", "TEXT"),
    ("handoffs", "rated_at", "TEXT"),
    # What answering an outside agent's question over A2A cost, counted against its monthly cap.
    ("conversations", "cost_usd", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
    # Which of the row's text columns are sealed (a bit per column in SEALED_COLUMNS order).
    *(
        (table, "sealed", "INTEGER NOT NULL DEFAULT 0")
        for table in (
            "conversations",
            "facts",
            "profile",
            "events",
            "vault_chunks",
            "handoffs",
            "handoff_progress",
            "kv",
        )
    ),
)

# Whether facts.category exists yet; when it doesn't, the schema adds it and the facts saved
# before it get their category.
FACTS_HAVE_CATEGORY = (
    "SELECT EXISTS (SELECT 1 FROM information_schema.columns"
    " WHERE table_schema = current_schema() AND table_name = 'facts'"
    " AND column_name = 'category')"
)


def health_fact_ids(rows: Iterable[Any], cipher: Cipher = PLAIN) -> list[str]:
    """Ids of the (id, text, sealed) rows whose text reads as health. Checked here, not in
    SQL, so it matches what `health_category` tags on new facts, and sealed text can be opened."""
    ids = []
    for row in rows:
        try:
            text = cipher.open(row[1], bool((row[2] or 0) & _bit("facts", "text")))
        except Unreadable:
            continue  # sealed with a key Orin doesn't have: leave it untagged
        if health_category(text):
            ids.append(row[0])
    return ids


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    cursor INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    source TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    prompt TEXT NOT NULL,
    response TEXT NOT NULL,
    route TEXT NOT NULL,
    steps TEXT NOT NULL,
    event_cursor INTEGER NOT NULL REFERENCES events(cursor),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    name TEXT PRIMARY KEY,
    data BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS facts (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    source_event_cursors TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS summaries (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    from_cursor INTEGER NOT NULL,
    to_cursor INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rate_limits (
    key TEXT PRIMARY KEY,
    hits INTEGER NOT NULL,
    reset_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL,
    strengths TEXT NOT NULL,
    subscribed INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    last_read_cursor INTEGER NOT NULL DEFAULT 0,
    last_write_at TEXT,
    last_seen_at TEXT,
    limited_until TEXT,
    limited_reason TEXT,
    pending_cursor BIGINT,
    pending_at TEXT
);
CREATE TABLE IF NOT EXISTS owner_tokens (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS handoffs (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    task TEXT NOT NULL,
    context_refs TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    result_event_cursor INTEGER REFERENCES events(cursor),
    created_at TEXT NOT NULL,
    picked_up_at TEXT,
    done_at TEXT,
    assignment INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS handoffs_agent_status ON handoffs (agent_id, status);
CREATE TABLE IF NOT EXISTS handoff_progress (
    event_cursor INTEGER PRIMARY KEY REFERENCES events(cursor),
    handoff_id TEXT NOT NULL REFERENCES handoffs(id),
    agent_id TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS handoff_progress_handoff ON handoff_progress (handoff_id, event_cursor);
CREATE TABLE IF NOT EXISTS vault_files (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vault_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL REFERENCES vault_files(path) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS vault_chunks_path ON vault_chunks (path);
"""

POSTGRES_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS events (
    cursor BIGSERIAL PRIMARY KEY,
    type TEXT NOT NULL,
    source TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    prompt TEXT NOT NULL,
    response TEXT NOT NULL,
    route TEXT NOT NULL,
    steps TEXT NOT NULL,
    event_cursor BIGINT NOT NULL REFERENCES events(cursor),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    name TEXT PRIMARY KEY,
    data BYTEA NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS profile (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS facts (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    source_event_cursors TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS summaries (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    from_cursor BIGINT NOT NULL,
    to_cursor BIGINT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rate_limits (
    key TEXT PRIMARY KEY,
    hits INTEGER NOT NULL,
    reset_at DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL,
    strengths TEXT NOT NULL,
    subscribed BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    last_read_cursor BIGINT NOT NULL DEFAULT 0,
    last_write_at TEXT,
    last_seen_at TEXT,
    limited_until TEXT,
    limited_reason TEXT,
    pending_cursor BIGINT,
    pending_at TEXT
);
CREATE TABLE IF NOT EXISTS owner_tokens (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS handoffs (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id),
    task TEXT NOT NULL,
    context_refs TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    result_event_cursor BIGINT REFERENCES events(cursor),
    created_at TEXT NOT NULL,
    picked_up_at TEXT,
    done_at TEXT,
    assignment INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS handoffs_agent_status ON handoffs (agent_id, status);
CREATE TABLE IF NOT EXISTS handoff_progress (
    event_cursor BIGINT PRIMARY KEY REFERENCES events(cursor),
    handoff_id TEXT NOT NULL REFERENCES handoffs(id),
    agent_id TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS handoff_progress_handoff ON handoff_progress (handoff_id, event_cursor);
CREATE TABLE IF NOT EXISTS vault_files (
    path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vault_chunks (
    id BIGSERIAL PRIMARY KEY,
    path TEXT NOT NULL REFERENCES vault_files(path) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS vault_chunks_path ON vault_chunks (path);
"""
    + "".join(
        # ALTER TABLE locks the table even when the column exists, so a cold start could block
        # (or deadlock with) live requests: alter only when the column is missing.
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM information_schema.columns"
        f" WHERE table_schema = current_schema() AND table_name = '{table}'"
        f" AND column_name = '{column}') THEN"
        f" ALTER TABLE {table} ADD COLUMN {column} {sql_type}; END IF; END $$;\n"
        for table, column, sql_type in ADDED_COLUMNS
    )
    + (
        # Agents reached over A2A are always someone else's. Matches no row once done, so a cold
        # start locks nothing.
        "UPDATE agents SET trust = 'outside' WHERE kind = 'a2a' AND trust <> 'outside';\n"
    )
)


@dataclass(frozen=True)
class Conversation:
    id: str
    number: int
    source: str
    prompt: str
    response: str
    route: dict[str, Any]
    steps: list[dict[str, Any]]
    created_at: str
    # 1: an outside agent's, held for the owner's review; 2: kept private by the owner.
    held: int = 0


def now() -> str:
    return datetime.now(UTC).isoformat()


def _conversation(row: Any, cipher: Cipher = PLAIN) -> Conversation:
    """`row` is an aiosqlite.Row or an asyncpg.Record; both support row["column"]."""
    return Conversation(
        id=row["id"],
        number=row["event_cursor"],
        source=row["source"],
        prompt=_open(cipher, row, "conversations", "prompt"),
        response=_open(cipher, row, "conversations", "response"),
        route=json.loads(_open(cipher, row, "conversations", "route")),
        steps=json.loads(_open(cipher, row, "conversations", "steps")),
        created_at=row["created_at"],
        held=int(row["held"]),
    )


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    scopes: list[str]
    strengths: list[str]
    subscribed: bool
    created_at: str
    revoked_at: str | None
    last_read_cursor: int
    last_write_at: str | None
    last_seen_at: str | None
    limited_until: str | None = None
    limited_reason: str | None = None
    # The end of the last `whats_new` page sent and not yet acknowledged, and when it was sent.
    pending_cursor: int | None = None
    pending_at: str | None = None
    role: str | None = None
    kind: str = "mcp"
    card_url: str | None = None
    endpoint: str | None = None
    provider: str | None = None
    description: str | None = None
    # The accepted Agent Card as JSON; its text is the publisher's, never the owner's.
    card: str | None = None
    card_sha256: str | None = None
    card_checked_at: str | None = None
    # "valid", "invalid" or "unsigned", as of the last check.
    card_signed: str | None = None
    style: str | None = None
    trust: str = "own"
    expires_at: str | None = None
    # What an outside agent may read: any of SHARE_KEYS. Own agents read everything.
    sharing: list[str] = field(default_factory=list)
    rate_per_minute: int | None = None
    monthly_cap_usd: float | None = None
    credential_at: str | None = None

    @property
    def outside(self) -> bool:
        return self.trust == OUTSIDE_TRUST

    def shares(self, what: str) -> bool:
        """Whether the agent may read `what` (one of SHARE_KEYS)."""
        return not self.outside or what in self.sharing


# The owner runs the agent (today's behaviour), or someone else does.
OWN_TRUST = "own"
OUTSIDE_TRUST = "outside"
# What the owner can share with an outside agent: remembered facts (when it reads memory and
# with its handoffs), the profile, recent conversations, and synced vault text.
SHARE_KEYS = ("memory", "profile", "conversations", "vault")
# A held fact or conversation, and a conversation the owner kept private.
HELD = 1
KEPT_PRIVATE = 2
# Event types for held writes; no feed, search or index reads them.
HELD_NOTE = "held_note"
HELD_CONVERSATION = "held_conversation"


# How Orin reaches an agent: it connects to Orin's MCP hub, or Orin calls it over A2A.
MCP_AGENT = "mcp"
A2A_AGENT = "a2a"


@dataclass(frozen=True)
class CardRecord:
    """An Agent Card the owner accepted, as stored on its agent."""

    card_url: str
    endpoint: str
    provider: str | None
    description: str | None
    card: str
    card_sha256: str
    card_checked_at: str
    card_signed: str


# The agent columns `update_agent` may change; values are written as given.
AGENT_FIELDS = frozenset(
    {
        "name",
        "style",
        "card_url",
        "endpoint",
        "provider",
        "description",
        "card",
        "card_sha256",
        "card_checked_at",
        "card_signed",
        "trust",
        "expires_at",
        "sharing",
        "rate_per_minute",
        "monthly_cap_usd",
        "credential_at",
    }
)


@dataclass(frozen=True)
class Handoff:
    id: str
    agent_id: str
    task: str
    context_refs: list[str]
    reason: str
    status: str
    result_event_cursor: int | None
    created_at: str
    picked_up_at: str | None
    done_at: str | None
    # Goes up each time the handoff is given to an agent. A run quotes the number it was given,
    # so a run that was moved off can't write into a later assignment, even of the same agent.
    assignment: int = 1
    role: str | None = None
    # timeout_minutes, max_steps, max_cost_usd, actions and setup, as set by the role.
    limits: dict[str, Any] = field(default_factory=dict)
    # When the current assignment runs out (ISO, UTC); None for no timeout or no agent.
    deadline: str | None = None
    steps: int = 0
    cost_usd: float = 0.0
    timeouts: int = 0
    outcome: dict[str, Any] | None = None
    # state (pending, approved, rejected), summary, files, commands, breaches, note.
    approval: dict[str, Any] | None = None
    # Sent to an A2A agent: the remote task, and what Orin knows of it (see `orin.remote`).
    remote_task_id: str | None = None
    remote_context_id: str | None = None
    remote: dict[str, Any] | None = None
    # The owner's rating of finished work ("good" or "poor"), their note, and when.
    rating: str | None = None
    rating_note: str | None = None
    rated_at: str | None = None


@dataclass(frozen=True)
class ProgressNote:
    """A step an agent finished on a handoff, kept so another agent can take over."""

    cursor: int
    handoff_id: str
    agent_id: str
    note: str
    created_at: str


@dataclass(frozen=True)
class Fact:
    id: str
    kind: str
    text: str
    source: str
    updated_at: str
    category: str | None = None
    shared: bool = False
    # Written by an outside agent and waiting for the owner: kept from models and agents.
    held: bool = False

    @property
    def withheld(self) -> bool:
        """Kept from models and agents: a health fact the owner hasn't shared."""
        return withheld(self.category, self.shared)


@dataclass(frozen=True)
class LoggedEvent:
    """One row of the event log, as the owner's activity views read it."""

    cursor: int
    type: str
    source: str
    payload: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class FeedItem:
    """One event an agent can read: a conversation (prompt + response) or a remembered note."""

    cursor: int
    kind: str
    source: str
    created_at: str
    body: dict[str, Any]


# Handoffs an agent still has to finish.
ACTIVE_HANDOFF = ("open", "picked_up")
# No agent was available when it last needed one; the next dispatch assigns it.
WAITING = "waiting"
# The agent sent its plan and waits for the owner to approve or reject it.
AWAITING_APPROVAL = "awaiting_approval"
# An outside agent asked a question over A2A and waits for the owner's answer.
AWAITING_INPUT = "awaiting_input"
UNFINISHED_HANDOFF = (*ACTIVE_HANDOFF, WAITING, AWAITING_APPROVAL, AWAITING_INPUT)
# Taken back from an agent: it ran past its timeout twice, or past its step or cost limit.
TIMED_OUT = "timed_out"
OVER_BUDGET = "over_budget"
# An outside agent reported it failed or refused the task; or it cancelled it.
FAILED = "failed"
CANCELLED = "cancelled"
# Finished work the owner can rate: an agent ended it, or Orin took it back from one.
RATEABLE = ("done", FAILED, TIMED_OUT, OVER_BUDGET)
# Logged when a handoff leaves an agent that had it (moved on, or back to waiting); its
# source is that agent, so its record and activity find it.
HANDOFF_MOVED = "handoff_moved"


def moved_event(
    to: str | None, why: str, timed_out: bool
) -> Callable[[Handoff], tuple[str, str, dict[str, Any]] | None]:
    """The `handoff_moved` event for a handoff leaving the agent that had it; none for one
    that was only waiting (no agent was working on it)."""

    def event(before: Handoff) -> tuple[str, str, dict[str, Any]] | None:
        if before.status == WAITING:
            return None
        payload = {
            "handoff_id": before.id,
            "from": before.agent_id,
            "to": to,
            "why": why,
            "timed_out": timed_out,
        }
        return HANDOFF_MOVED, before.agent_id, payload

    return event


def deadline_for(limits: dict[str, Any], start: datetime | None = None) -> str | None:
    """When an assignment that starts now runs out, under these limits."""
    minutes = limits.get("timeout_minutes")
    if not minutes:
        return None
    return ((start or datetime.now(UTC)) + timedelta(minutes=minutes)).isoformat()


def _agent(row: Any) -> Agent:
    return Agent(
        id=row["id"],
        name=row["name"],
        scopes=row["scopes"].split(),
        strengths=json.loads(row["strengths"]),
        subscribed=bool(row["subscribed"]),
        created_at=row["created_at"],
        revoked_at=row["revoked_at"],
        last_read_cursor=int(row["last_read_cursor"]),
        last_write_at=row["last_write_at"],
        last_seen_at=row["last_seen_at"],
        limited_until=row["limited_until"],
        limited_reason=row["limited_reason"],
        pending_cursor=row["pending_cursor"],
        pending_at=row["pending_at"],
        role=row["role"],
        kind=row["kind"],
        card_url=row["card_url"],
        endpoint=row["endpoint"],
        provider=row["provider"],
        description=row["description"],
        card=row["card"],
        card_sha256=row["card_sha256"],
        card_checked_at=row["card_checked_at"],
        card_signed=row["card_signed"],
        style=row["style"],
        trust=row["trust"],
        expires_at=row["expires_at"],
        sharing=json.loads(row["sharing"]) if row["sharing"] else [],
        rate_per_minute=row["rate_per_minute"],
        monthly_cap_usd=row["monthly_cap_usd"],
        credential_at=row["credential_at"],
    )


def _card_fields(card: CardRecord | None) -> dict[str, Any]:
    """A card's columns, in a fixed order, for an INSERT."""
    return asdict(card) if card is not None else {}


def _agent_changes(changes: dict[str, Any]) -> dict[str, Any]:
    unknown = set(changes) - AGENT_FIELDS
    if unknown:
        raise ValueError(f"not an agent field Orin changes: {', '.join(sorted(unknown))}")
    changed = dict(changes)
    if "sharing" in changed:
        changed["sharing"] = json.dumps(sorted(changed["sharing"]))
    return changed


@dataclass(frozen=True)
class OwnerToken:
    """A named key that lets a script or app act as the owner, as the session cookie does."""

    id: str
    name: str
    created_at: str
    last_used_at: str | None
    revoked_at: str | None


def _owner_token(row: Any) -> OwnerToken:
    return OwnerToken(
        id=row["id"],
        name=row["name"],
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        revoked_at=row["revoked_at"],
    )


def _handoff(row: Any, cipher: Cipher = PLAIN) -> Handoff:
    outcome = _open(cipher, row, "handoffs", "outcome")
    approval = _open(cipher, row, "handoffs", "approval")
    remote = _open(cipher, row, "handoffs", "remote")
    return Handoff(
        id=row["id"],
        agent_id=row["agent_id"],
        task=_open(cipher, row, "handoffs", "task"),
        context_refs=json.loads(row["context_refs"]),
        reason=_open(cipher, row, "handoffs", "reason"),
        status=row["status"],
        result_event_cursor=row["result_event_cursor"],
        created_at=row["created_at"],
        picked_up_at=row["picked_up_at"],
        done_at=row["done_at"],
        assignment=row["assignment"],
        role=row["role"],
        limits=json.loads(row["limits"]) if row["limits"] else {},
        deadline=row["deadline"],
        steps=int(row["steps"]),
        cost_usd=float(row["cost_usd"]),
        timeouts=int(row["timeouts"]),
        outcome=json.loads(outcome) if outcome else None,
        approval=json.loads(approval) if approval else None,
        remote_task_id=row["remote_task_id"],
        remote_context_id=row["remote_context_id"],
        remote=json.loads(remote) if remote else None,
        rating=row["rating"],
        rating_note=_open(cipher, row, "handoffs", "rating_note") or None,
        rated_at=row["rated_at"],
    )


def _logged(row: Any, cipher: Cipher = PLAIN) -> LoggedEvent:
    try:
        payload = json.loads(_open(cipher, row, "events", "payload"))
    except Unreadable:
        payload = {}  # sealed with a key Orin doesn't have: the row still counts
    return LoggedEvent(int(row["cursor"]), row["type"], row["source"], payload, row["created_at"])


def _progress(row: Any, cipher: Cipher = PLAIN) -> ProgressNote:
    return ProgressNote(
        row["event_cursor"],
        row["handoff_id"],
        row["agent_id"],
        _open(cipher, row, "handoff_progress", "note"),
        row["created_at"],
    )


def _fact(row: Any, cipher: Cipher = PLAIN) -> Fact:
    return Fact(
        row["id"],
        row["kind"],
        _open(cipher, row, "facts", "text"),
        row["source"],
        row["updated_at"],
        row["category"],
        bool(row["shared"]),
        bool(row["held"]),
    )


def _feed_item(row: Any, cipher: Cipher = PLAIN) -> FeedItem:
    """A row of `events` left-joined to `conversations` (prompt, response may be NULL)."""
    if row["type"] == "note":
        payload = json.loads(_open(cipher, row, "events", "payload"))
        body: dict[str, Any]
        if "forgets" in payload:
            # The owner deleted this fact: drop every note that named it.
            body = {"forgets": payload["forgets"]}
        else:
            body = {"note": payload["text"]}
            if payload.get("fact"):
                # A later note with the same fact replaces this one.
                body["fact"] = payload["fact"]
            if payload.get("replaces"):
                # A correction: the notes at these cursors are gone and this text replaces them.
                body["replaces"] = payload["replaces"]
    else:
        body = {
            "prompt": _open(cipher, row, "conversations", "prompt", flags="c_sealed") or "",
            "response": _open(cipher, row, "conversations", "response", flags="c_sealed") or "",
        }
    return FeedItem(row["cursor"], row["type"], row["source"], row["created_at"], body)


@dataclass(frozen=True)
class VaultFile:
    """A text file synced from one of the owner's allowed folders, by its vault path."""

    path: str
    sha256: str
    updated_at: str


def _vault_item(row: Any, cipher: Cipher = PLAIN) -> FeedItem:
    body = {"path": row["path"], "text": _open(cipher, row, "vault_chunks", "text")}
    return FeedItem(0, "vault", "vault", row["updated_at"], body)


def _item_key(item: FeedItem) -> str:
    return json.dumps([item.kind, item.cursor, item.body], sort_keys=True)


def interleave(*lists: list[FeedItem], limit: int) -> list[FeedItem]:
    """Take from each list in turn, skipping repeats, so no one source crowds out the rest."""
    seen: set[str] = set()
    merged: list[FeedItem] = []
    for row in range(max((len(items) for items in lists), default=0)):
        for items in lists:
            if row < len(items) and (key := _item_key(items[row])) not in seen:
                seen.add(key)
                merged.append(items[row])
    return merged[:limit]


def fold(text: object) -> object:
    """Unicode case folding for SQLite search (`Æther` matches `æther`); non-text passes."""
    return text.casefold() if isinstance(text, str) else text


def placeholders(count: int) -> str:
    """`?, ?, …` for a SQLite IN list."""
    return ", ".join("?" * count)


def like_pattern(query: str) -> str:
    """A LIKE pattern matching `query` literally (escape character: backslash)."""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def handoff_route(handoff: Handoff) -> dict[str, Any]:
    """The route stored with a finished handoff, in the same shape as a routed reply."""
    target = f"agent:{handoff.agent_id}"
    return {
        "target": target,
        "reason": handoff.reason,
        "alternatives": [],
        "steps": [{"target": target, "instruction": handoff.task}],
        "routed_by": "handoff",
    }


# Agent token scopes: read the shared memory; write to it and work on handoffs.
READ_SCOPE = "read"
WRITE_SCOPE = "write"

# Event types `whats_new` delivers, and the advisory lock their Postgres writers share.
FEED_TYPES = ("conversation", "note")
FEED_LOCK = 0x6F72696E  # "orin"

# The settings in `kv` that hold the owner's own words (scheduled-job prompts and their latest
# replies, reminders, the master CV and its proposal, the job search's applications with
# their drafts and postings): sealed like memory. Every other `kv` value is a marker or setting.
PRIVATE_KV_KEYS = ("jobs", "reminders", "cv", "cv:proposal", "applications")
PRIVATE_KV_WHERE = (
    "(key IN ('jobs', 'reminders', 'cv', 'cv:proposal', 'applications')"
    " OR key LIKE 'job:%:last' OR key LIKE 'application:%' OR key LIKE 'a2a-task:%')"
)


def private_kv(key: str) -> bool:
    return (
        key in PRIVATE_KV_KEYS
        or (key.startswith("job:") and key.endswith(":last"))
        or key.startswith("application:")
        or key.startswith("a2a-task:")
    )


# What a key seals: each table's row key, its text columns and which rows (see
# `orin.crypto.Cipher`). Each table's `sealed` column says which of these columns hold sealed
# text: bit 0 for the first column, bit 1 for the second, and so on.
SEALED_COLUMNS: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    ("conversations", "id", ("prompt", "response", "route", "steps"), ""),
    ("facts", "id", ("text",), ""),
    ("profile", "key", ("value",), ""),
    ("events", "cursor", ("payload",), ""),
    ("vault_chunks", "id", ("text",), ""),
    ("handoffs", "id", ("task", "reason", "outcome", "approval", "remote", "rating_note"), ""),
    ("handoff_progress", "event_cursor", ("note",), ""),
    ("kv", "key", ("value",), PRIVATE_KV_WHERE),
)
_SEALED = {table: columns for table, _key, columns, _where in SEALED_COLUMNS}


def _bit(table: str, column: str) -> int:
    return 1 << _SEALED[table].index(column)


def _mask(cipher: Cipher, table: str, *columns: str) -> int:
    """The `sealed` bits for `columns` (all of the table's, if none) written by `cipher`."""
    if not cipher.on:
        return 0
    return sum(_bit(table, column) for column in columns or _SEALED[table])


def _set_bits(cipher: Cipher, table: str, *columns: str) -> str:
    """SQL that sets `sealed` for `columns` as `cipher` writes them, keeping the other bits."""
    bits = sum(_bit(table, column) for column in columns)
    return f"sealed = (sealed & ~{bits}) | {_mask(cipher, table, *columns)}"


def _open(
    cipher: Cipher, row: Any, table: str, column: str, key: str | None = None, flags: str = "sealed"
) -> Any:
    """Column `column` of `table` as text, read from `row[key]` with its bits in `row[flags]`."""
    value = row[key or column]
    if value is None:
        return None
    return cipher.open(value, bool((row[flags] or 0) & _bit(table, column)))


def _kv_stored(cipher: Cipher, key: str, value: str) -> tuple[str, int]:
    """A `kv` value as stored, with its `sealed` bits: private settings are sealed."""
    if private_kv(key):
        return cipher.seal(value), _mask(cipher, "kv")
    return value, 0


def _resealed(
    cipher: Cipher, table: str, row: Any, columns: tuple[str, ...]
) -> tuple[list[Any], int] | None:
    """The row's `columns` sealed with the current key, and their `sealed` bits; None when
    the row already is."""
    flags = row["sealed"] or 0
    values = [
        row[c] if row[c] is None else cipher.reseal(row[c], bool(flags & _bit(table, c)))
        for c in columns
    ]
    sealed = _mask(cipher, table)
    if values == [row[c] for c in columns] and flags == sealed:
        return None
    return values, sealed


FEED_SELECT = (
    "SELECT e.cursor, e.type, e.source, e.payload, e.sealed, e.created_at, c.prompt,"
    " c.response, c.sealed AS c_sealed"
    " FROM events e LEFT JOIN conversations c ON c.event_cursor = e.cursor"
)


class Store(Protocol):
    # Seals memory and conversation text, when ORIN_ENCRYPTION_KEY is set.
    cipher: Cipher

    async def init(self) -> None: ...

    async def reseal(self) -> int:
        """Seal every memory and conversation text with the current key: plain text written
        before a key was set, and text an older key sealed. Returns how many rows changed."""
        ...

    async def compact(self) -> None:
        """Rewrite the database's storage so text a reseal replaced no longer lingers in it
        (run with every writer stopped, after `reseal`)."""
        ...

    async def save_conversation(
        self,
        conversation_id: str,
        prompt: str,
        response: str,
        route: dict[str, Any],
        steps: list[dict[str, Any]],
        source: str = "orin",
        held: bool = False,
    ) -> int:
        """Append a `conversation` event and the prompt-history row derived from it. A held
        one (an outside agent's) stays out of every feed, search and context until accepted."""
        ...

    async def recent_conversations(
        self, limit: int, source: str | None = None
    ) -> list[Conversation]:
        """Most recent first, optionally only those from one source; never held ones."""
        ...

    async def held_conversations(self, limit: int) -> list[Conversation]:
        """Conversations waiting for the owner's review, newest first."""
        ...

    async def accept_conversation(self, conversation_id: str) -> Conversation | None:
        """Share a held conversation: it joins the feed at a new cursor, so agents that
        already read past its old place still see it. None unless it is held."""
        ...

    async def keep_conversation_private(self, conversation_id: str) -> bool:
        """Keep a held conversation out of every model and agent for good; it stays in the
        owner's history. False unless it is held."""
        ...

    async def held_count(self) -> int:
        """How many facts and conversations wait for the owner's review."""
        ...

    async def save_image(self, name: str, data: bytes) -> None: ...

    async def load_image(self, name: str) -> bytes | None: ...

    async def kv_get(self, key: str) -> str | None:
        """A small setting or marker (a chat's voice choice, a delivered reminder, ...)."""
        ...

    async def kv_set(self, key: str, value: str) -> None: ...

    async def kv_claim(self, key: str, value: str) -> bool:
        """Set `key` only if it is unset; True for the one caller that set it. Makes work run
        once even when a webhook or cron call arrives twice."""
        ...

    async def kv_delete(self, key: str) -> None: ...

    async def kv_swap(self, key: str, expected: str | None, value: str) -> bool:
        """Set `key` to `value` only if it still holds `expected` (None: is still unset). True
        if it was set, so a read-change-write can't overwrite a change made meanwhile."""
        ...

    async def hit_rate_limit(self, key: str, limit: int, window_seconds: int) -> bool:
        """Count one hit against `key`; False once it passes `limit` within the window."""
        ...

    async def create_owner_token(self, token_id: str, name: str, token_hash: str) -> OwnerToken: ...

    async def owner_token_by_hash(self, token_hash: str) -> OwnerToken | None:
        """The token with this hash, if it exists and isn't revoked."""
        ...

    async def list_owner_tokens(self) -> list[OwnerToken]: ...

    async def revoke_owner_token(self, token_id: str) -> bool:
        """True if the token existed and wasn't already revoked."""
        ...

    async def touch_owner_token(self, token_id: str, previous: str | None) -> None:
        """Record a use, unless the token was revoked or another request already recorded one.

        `previous` is the `last_used_at` the caller read; the write only lands if it still holds.
        """
        ...

    async def create_agent(
        self,
        agent_id: str,
        name: str,
        token_hash: str,
        scopes: list[str],
        strengths: list[str],
        kind: str = MCP_AGENT,
        card: CardRecord | None = None,
    ) -> Agent:
        """A new agent; an A2A agent comes with the card the owner accepted."""
        ...

    async def agent(self, agent_id: str) -> Agent | None: ...

    async def agent_by_token_hash(self, token_hash: str) -> Agent | None: ...

    async def list_agents(self) -> list[Agent]: ...

    async def revoke_agent(self, agent_id: str) -> bool:
        """True if the agent existed and wasn't already revoked."""
        ...

    async def update_agent_strengths(self, agent_id: str, strengths: list[str]) -> bool:
        """What the router reads to decide when a task suits this agent; False if unknown."""
        ...

    async def set_agent_role(self, agent_id: str, role: str | None) -> bool:
        """The kind of work the agent takes (None: any); False if unknown."""
        ...

    async def update_agent(self, agent_id: str, changes: dict[str, Any]) -> bool:
        """Set the agent's columns in `changes` (only those in AGENT_FIELDS); False if
        unknown."""
        ...

    async def touch_agent(
        self, agent_id: str, read_cursor: int | None = None, wrote: bool = False
    ) -> None:
        """Record a call: last seen always, the read cursor (never moves back), the write time."""
        ...

    async def set_pending(self, agent_id: str, cursor: int | None) -> None:
        """Record the end of a `whats_new` page just sent (None: nothing outstanding)."""
        ...

    async def promote_pending(
        self,
        agent_id: str,
        upto: int | None = None,
        sent_before: str | None = None,
        pending: int | None = None,
    ) -> None:
        """Acknowledge the sent page: the saved position moves to its end (or to `upto`, if
        lower) and never back. With `sent_before`, only a page sent before then; with
        `pending`, only that page. Otherwise nothing changes."""
        ...

    async def append_event(self, type: str, source: str, payload: dict[str, Any]) -> int: ...

    async def add_note(
        self, source: str, text: str, kind: str = "note", held: bool = False
    ) -> tuple[int, Fact]:
        """A `note` event plus the `facts` row derived from it; returns the event cursor and
        the fact. The note names its fact, so agents can tell later notes about it apart. A
        held note (an outside agent's) reaches nothing until the owner accepts it."""
        ...

    async def accept_fact(self, fact_id: str) -> Fact | None:
        """Share a held fact: its note joins the feed at a new cursor. None unless held."""
        ...

    async def profile(self) -> dict[str, str]: ...

    async def replace_profile(self, profile: dict[str, str]) -> None:
        """The profile becomes exactly `profile`; keys left out are removed."""
        ...

    async def live_facts(
        self, limit: int, after: tuple[str, str] | None = None, held: bool = False
    ) -> list[Fact]:
        """Facts of every kind that aren't deleted, most recently updated first. `after` is the
        (updated_at, id) of the last fact of the previous page. With `held`, only the facts
        waiting for the owner's review; otherwise none of them."""
        ...

    async def matching_facts(self, words: Sequence[str], limit: int) -> list[Fact]:
        """Live facts containing any of `words` (case-insensitive), most recently updated
        first, however old they are."""
        ...

    async def fact(self, fact_id: str) -> Fact | None:
        """A fact that isn't deleted."""
        ...

    async def fact_by_cursor(self, cursor: int) -> Fact | None:
        """The live fact derived from the note at `cursor`."""
        ...

    async def set_fact_privacy(
        self, fact_id: str, category: str | None, shared: bool
    ) -> Fact | None:
        """Tag a fact (e.g. as health) and say whether models and agents may see it anyway.
        No category is kept as NOT_SENSITIVE, so the owner's choice outlasts later edits."""
        ...

    async def update_fact(self, fact_id: str, text: str, source: str) -> Fact | None:
        """New text for a live fact, now from `source`. Its old notes give way to one new note
        at a new cursor (naming the fact and the cursors it replaces), so agents that already
        read the old text see the correction in their feed."""
        ...

    async def delete_fact(self, fact_id: str, source: str) -> bool:
        """Clear a fact and remove the notes it came from, so no agent can read it back. A
        text-free note at a new cursor says the fact is forgotten."""
        ...

    async def facts(self, kind: str, limit: int) -> list[Fact]:
        """Live (not deleted) facts of one kind, most recently updated first."""
        ...

    async def feed_after(self, cursor: int, exclude_source: str, limit: int) -> list[FeedItem]:
        """Conversations and notes after `cursor`, oldest first, none from `exclude_source`."""
        ...

    async def search_memory(self, query: str, limit: int) -> list[FeedItem]:
        """Notes, conversations and synced vault text about `query`: those containing it
        (case-insensitive), mixed with the closest in meaning where the store can search by
        meaning (Postgres with pgvector and an embeddings API)."""
        ...

    async def related_facts(self, query: str, limit: int) -> list[Fact] | None:
        """Live facts closest in meaning to `query`; None where meaning search is off."""
        ...

    async def vault_files(self) -> list[VaultFile]: ...

    async def put_vault_file(self, path: str, sha256: str, chunks: list[str]) -> None:
        """Add a synced file, or replace its text if the path is already there."""
        ...

    async def remove_vault_files(self, paths: Sequence[str]) -> int:
        """Forget these synced files and their text; returns how many were there."""
        ...

    async def set_agent_limit(self, agent_id: str, until: str | None, reason: str | None) -> bool:
        """Mark the agent at its usage limit until `until` (None clears it); False if unknown."""
        ...

    async def create_handoff(
        self,
        handoff_id: str,
        agent_id: str,
        task: str,
        reason: str,
        context_refs: list[str],
        status: str = "open",
        role: str | None = None,
        limits: dict[str, Any] | None = None,
    ) -> Handoff:
        """A new handoff; an open one's deadline starts now, under `limits`."""
        ...

    async def handoff(self, handoff_id: str) -> Handoff | None: ...

    async def list_handoffs(
        self,
        statuses: Sequence[str] | None,
        limit: int,
        oldest_first: bool = False,
        offset: int = 0,
    ) -> list[Handoff]:
        """Newest first (or oldest first), optionally only those in `statuses`, skipping the
        first `offset`."""
        ...

    async def assign_handoff(
        self,
        handoff_id: str,
        agent_id: str | None,
        reason: str,
        expect_statuses: Sequence[str] = UNFINISHED_HANDOFF,
        expect_agent: str | None = None,
        expect_assignment: int | None = None,
        timed_out: bool = False,
        adopt: tuple[str, dict[str, Any]] | None = None,
    ) -> Handoff | None:
        """Give the handoff to `agent_id` (open again, with a fresh deadline), or with None
        leave it waiting for any agent. Logs a `handoff_assigned` event. None, changing nothing,
        unless the handoff is still in one of `expect_statuses` and, if given, still with
        `expect_agent` in `expect_assignment` (so a decision made on a stale read never
        applies). `timed_out` counts the move as one caused by a timeout. `adopt` gives a
        handoff with no role the new agent's role and limits."""
        ...

    async def take_back_handoff(
        self,
        handoff_id: str,
        status: str,
        reason: str,
        expect_assignment: int,
        statuses: Sequence[str] = ACTIVE_HANDOFF,
    ) -> Handoff | None:
        """End a handoff in `statuses` as `status` (timed out, over budget, failed, cancelled)
        and invalidate its assignment, so the agent's late calls are refused; None if it moved
        meanwhile."""
        ...

    async def rate_handoff(self, handoff_id: str, rating: str, note: str | None) -> Handoff | None:
        """Keep the owner's rating of finished work (see RATEABLE), replacing an earlier one;
        None if the handoff is unknown or not finished."""
        ...

    async def agent_handoffs(self, agent_id: str, since: str) -> list[Handoff]:
        """The handoffs last held by the agent that were created since `since`, oldest first."""
        ...

    async def events_since(self, types: Sequence[str], since: str) -> list[LoggedEvent]:
        """Logged events of `types` since `since` (ISO), oldest first (at most 10,000)."""
        ...

    async def events_page(
        self, source: str, also_types: Sequence[str], before: int | None, limit: int
    ) -> list[LoggedEvent]:
        """Up to `limit` events, newest first, before cursor `before`: those from `source`,
        and those of `also_types` from anyone (the caller filters them)."""
        ...

    async def start_remote(
        self,
        handoff_id: str,
        agent_id: str,
        assignment: int,
        task_id: str,
        context_id: str | None,
        remote: dict[str, Any],
    ) -> Handoff | None:
        """Record that the open handoff (with `agent_id`, in `assignment`) was sent to its A2A
        agent as `task_id`, and mark it picked up. None if it changed meanwhile."""
        ...

    async def save_remote(self, handoff_id: str, remote: dict[str, Any], still_open: bool) -> None:
        """Keep what Orin knows of the handoff's remote task; `still_open` false once that task
        has ended or been cancelled."""
        ...

    async def open_remote_handoffs(self, limit: int) -> list[Handoff]:
        """Handoffs whose remote task may still be running, oldest first."""
        ...

    async def hold_for_input(
        self, handoff_id: str, assignment: int, remote: dict[str, Any]
    ) -> Handoff | None:
        """Hold the picked-up handoff (in `assignment`) until the owner answers its agent's
        question (in `remote`); its deadline stops. None if it isn't picked up there."""
        ...

    async def resume_remote(
        self, handoff_id: str, assignment: int, remote: dict[str, Any]
    ) -> Handoff | None:
        """Give a handoff held for input back to its agent, picked up with a fresh deadline.
        None unless it is still held in `assignment`."""
        ...

    async def overdue_handoffs(self, at: str, limit: int) -> list[Handoff]:
        """Active handoffs whose deadline is before `at`, oldest deadline first."""
        ...

    async def hold_for_approval(
        self, agent_id: str, handoff_id: str, assignment: int, approval: dict[str, Any]
    ) -> Handoff | None:
        """Hold the agent's active handoff (in `assignment`) for the owner's approval of the
        plan in `approval`; its deadline stops. None if it isn't the agent's active handoff."""
        ...

    async def decide_approval(
        self, handoff_id: str, approval: dict[str, Any], expect_assignment: int
    ) -> Handoff | None:
        """Record the owner's decision on a held handoff and give it back to its agent, picked
        up with a fresh deadline. None unless it is still held in `expect_assignment`."""
        ...

    async def cancel_handoff(self, handoff_id: str) -> Handoff | None:
        """Cancel an unfinished handoff; None if it is already finished or unknown."""
        ...

    async def add_handoff_progress(
        self,
        agent_id: str,
        handoff_id: str,
        note: str,
        assignment: int | None = None,
        cost_usd: float = 0.0,
    ) -> int | None:
        """Record a finished step on the agent's active handoff (in `assignment`, if given),
        counting it and its cost against the handoff's limits; None if it isn't theirs."""
        ...

    async def agent_spend(self, agent_id: str, since: str) -> float:
        """What the agent spent since `since` (ISO): what it reported for its handoffs' steps,
        plus what Orin's answers to its A2A questions cost."""
        ...

    async def charge_conversation(self, conversation_id: str, cost_usd: float) -> None:
        """Record what producing a saved conversation cost (an A2A answer to an outside agent)."""
        ...

    async def handoff_result(self, handoff_id: str) -> str | None:
        """What the agent reported when it finished the handoff; None until then."""
        ...

    async def handoff_progress(self, handoff_id: str) -> list[ProgressNote]:
        """Every agent's progress notes on the handoff, oldest first."""
        ...

    async def active_handoffs(self, agent_id: str) -> list[Handoff]:
        """The agent's open and picked-up handoffs, oldest first."""
        ...

    async def handoffs_of(self, agent_id: str, statuses: Sequence[str]) -> list[Handoff]:
        """The agent's handoffs in `statuses`, oldest first."""
        ...

    async def take_handoffs(self, agent_id: str) -> list[Handoff]:
        """Mark the agent's open handoffs picked up; returns every active one, as of that same
        change."""
        ...

    async def complete_handoff(
        self,
        agent_id: str,
        handoff_id: str,
        result: str,
        assignment: int | None = None,
        outcome: dict[str, Any] | None = None,
        held: bool = False,
        statuses: Sequence[str] = ACTIVE_HANDOFF,
    ) -> Handoff | None:
        """Finish a handoff of this agent in `statuses` (in `assignment`, if given); the result
        joins the prompt history (held for review, if `held`) and `outcome` is kept on it."""
        ...


class SQLiteStore:
    def __init__(self, path: Path, cipher: Cipher = PLAIN) -> None:
        self.path = path
        self.cipher = cipher
        self._ready = False

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        if not self._ready:
            await self.init()
        async with aiosqlite.connect(self.path) as db:
            await db.execute("PRAGMA foreign_keys = ON")
            # SQLite's LIKE ignores case only for ASCII; search folds both sides with this.
            await db.create_function("orin_fold", 1, fold, deterministic=True)
            # Search opens sealed text inside the query; text it can't open matches nothing.
            await db.create_function("orin_open", 2, self._sql_open, deterministic=True)
            yield db

    async def reseal(self) -> int:
        changed = 0
        for table, key, columns, where in SEALED_COLUMNS:
            async with self._connect() as db:
                db.row_factory = aiosqlite.Row
                await db.execute("BEGIN IMMEDIATE")
                rows = await db.execute_fetchall(
                    f"SELECT {key}, {', '.join(columns)}, sealed FROM {table}"
                    + (f" WHERE {where}" if where else "")
                )
                for row in rows:
                    update = _resealed(self.cipher, table, row, columns)
                    if update is None:
                        continue
                    values, sealed = update
                    sets = ", ".join(f"{c} = ?" for c in columns)
                    await db.execute(
                        f"UPDATE {table} SET {sets}, sealed = ? WHERE {key} = ?",
                        (*values, sealed, row[key]),
                    )
                    changed += 1
                await db.commit()
        return changed

    async def compact(self) -> None:
        """Rewrite the database file so text from before a reseal is gone from it: freed pages
        are zeroed and dropped, and the write-ahead log is emptied."""
        async with aiosqlite.connect(self.path) as db:
            await db.execute_fetchall("PRAGMA secure_delete = ON")
            await db.execute_fetchall("PRAGMA wal_checkpoint(TRUNCATE)")
            await db.execute("VACUUM")
            await db.execute_fetchall("PRAGMA wal_checkpoint(TRUNCATE)")

    def _sql_open(self, value: object, sealed: object) -> object:
        if not isinstance(value, str):
            return value
        try:
            return self.cipher.open(value, bool(sealed))
        except Unreadable:
            return ""

    async def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path) as db:
            await db.executescript(SQLITE_SCHEMA)
            # Hold the write lock from inspection to ALTER, so a concurrent first start sees
            # the columns this one adds instead of adding them again.
            await db.execute("BEGIN IMMEDIATE")
            added: set[tuple[str, str]] = set()
            for table, column, sql_type in ADDED_COLUMNS:
                existing = await db.execute_fetchall(f"PRAGMA table_info({table})")
                if column not in {row[1] for row in existing}:
                    await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
                    added.add((table, column))
            # Agents reached over A2A are always someone else's.
            await db.execute(
                "UPDATE agents SET trust = ? WHERE kind = ? AND trust <> ?",
                (OUTSIDE_TRUST, A2A_AGENT, OUTSIDE_TRUST),
            )
            if ("facts", "category") in added:
                rows = await db.execute_fetchall(
                    "SELECT id, text, sealed FROM facts WHERE deleted = 0 AND category IS NULL"
                )
                await db.executemany(
                    "UPDATE facts SET category = ? WHERE id = ?",
                    [(HEALTH, fact_id) for fact_id in health_fact_ids(rows, self.cipher)],
                )
            await db.commit()
        self._ready = True

    async def save_conversation(
        self,
        conversation_id: str,
        prompt: str,
        response: str,
        route: dict[str, Any],
        steps: list[dict[str, Any]],
        source: str = "orin",
        held: bool = False,
    ) -> int:
        async with self._connect() as db:
            event_cursor = await self._insert_conversation(
                db, conversation_id, prompt, response, route, steps, source, held
            )
            await db.commit()
        return event_cursor

    async def _insert_event(
        self,
        db: aiosqlite.Connection,
        type: str,
        source: str,
        payload: dict[str, Any],
        created_at: str | None = None,
    ) -> int:
        cursor = await db.execute(
            "INSERT INTO events (type, source, payload, sealed, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                type,
                source,
                self.cipher.seal(json.dumps(payload)),
                _mask(self.cipher, "events"),
                created_at or now(),
            ),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    async def _insert_conversation(
        self,
        db: aiosqlite.Connection,
        conversation_id: str,
        prompt: str,
        response: str,
        route: dict[str, Any],
        steps: list[dict[str, Any]],
        source: str,
        held: bool = False,
    ) -> int:
        created_at = now()
        payload = {"conversation_id": conversation_id, "route": route, "steps": steps}
        kind = HELD_CONVERSATION if held else "conversation"
        event_cursor = await self._insert_event(db, kind, source, payload, created_at)
        await db.execute(
            "INSERT INTO conversations (id, source, prompt, response, route, steps, sealed,"
            " event_cursor, created_at, held) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                conversation_id,
                source,
                self.cipher.seal(prompt),
                self.cipher.seal(response),
                self.cipher.seal(json.dumps(route)),
                self.cipher.seal(json.dumps(steps)),
                _mask(self.cipher, "conversations"),
                event_cursor,
                created_at,
                HELD if held else 0,
            ),
        )
        return event_cursor

    async def _fetch(self, sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            return list(await db.execute_fetchall(sql, params))

    async def recent_conversations(
        self, limit: int, source: str | None = None
    ) -> list[Conversation]:
        rows = await self._fetch(
            "SELECT * FROM conversations WHERE held = 0 AND (? IS NULL OR source = ?)"
            " ORDER BY event_cursor DESC LIMIT ?",
            (source, source, limit),
        )
        return [_conversation(row, self.cipher) for row in rows]

    async def held_conversations(self, limit: int) -> list[Conversation]:
        rows = await self._fetch(
            "SELECT * FROM conversations WHERE held = ? ORDER BY event_cursor DESC LIMIT ?",
            (HELD, limit),
        )
        return [_conversation(row, self.cipher) for row in rows]

    async def accept_conversation(self, conversation_id: str) -> Conversation | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            rows = list(
                await db.execute_fetchall(
                    "SELECT * FROM conversations WHERE id = ? AND held = ?",
                    (conversation_id, HELD),
                )
            )
            if not rows:
                await db.rollback()
                return None
            held = _conversation(rows[0], self.cipher)
            payload = {"conversation_id": held.id, "route": held.route, "steps": held.steps}
            cursor = await self._insert_event(db, "conversation", held.source, payload)
            await db.execute(
                "UPDATE conversations SET event_cursor = ?, held = 0 WHERE id = ?",
                (cursor, conversation_id),
            )
            await db.execute(
                "UPDATE handoffs SET result_event_cursor = ? WHERE result_event_cursor = ?",
                (cursor, held.number),
            )
            await db.execute("DELETE FROM events WHERE cursor = ?", (held.number,))
            rows = list(
                await db.execute_fetchall(
                    "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
                )
            )
            await db.commit()
        return _conversation(rows[0], self.cipher)

    async def keep_conversation_private(self, conversation_id: str) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE conversations SET held = ? WHERE id = ? AND held = ?",
                (KEPT_PRIVATE, conversation_id, HELD),
            )
            await db.commit()
        return cursor.rowcount == 1

    async def held_count(self) -> int:
        rows = await self._fetch(
            "SELECT (SELECT COUNT(*) FROM facts WHERE held = 1 AND deleted = 0)"
            " + (SELECT COUNT(*) FROM conversations WHERE held = 1) AS n"
        )
        return int(rows[0]["n"])

    async def save_image(self, name: str, data: bytes) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO images (name, data, created_at) VALUES (?, ?, ?)",
                (name, data, now()),
            )
            await db.commit()

    async def load_image(self, name: str) -> bytes | None:
        async with self._connect() as db:
            rows = list(
                await db.execute_fetchall("SELECT data FROM images WHERE name = ?", (name,))
            )
        return bytes(rows[0][0]) if rows else None

    async def kv_get(self, key: str) -> str | None:
        rows = await self._fetch("SELECT value, sealed FROM kv WHERE key = ?", (key,))
        return _open(self.cipher, rows[0], "kv", "value") if rows else None

    async def kv_set(self, key: str, value: str) -> None:
        stored, sealed = _kv_stored(self.cipher, key, value)
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO kv (key, value, sealed, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value,"
                " sealed = excluded.sealed, updated_at = excluded.updated_at",
                (key, stored, sealed, now()),
            )
            await db.commit()

    async def kv_claim(self, key: str, value: str) -> bool:
        stored, sealed = _kv_stored(self.cipher, key, value)
        async with self._connect() as db:
            cursor = await db.execute(
                "INSERT INTO kv (key, value, sealed, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (key) DO NOTHING",
                (key, stored, sealed, now()),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def kv_delete(self, key: str) -> None:
        async with self._connect() as db:
            await db.execute("DELETE FROM kv WHERE key = ?", (key,))
            await db.commit()

    async def kv_swap(self, key: str, expected: str | None, value: str) -> bool:
        if expected is None:
            return await self.kv_claim(key, value)
        stored, sealed = _kv_stored(self.cipher, key, value)
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            # A sealed value reads differently each time it is sealed, so compare the text.
            await db.execute("BEGIN IMMEDIATE")
            rows = list(
                await db.execute_fetchall("SELECT value, sealed FROM kv WHERE key = ?", (key,))
            )
            if not rows or _open(self.cipher, rows[0], "kv", "value") != expected:
                await db.rollback()
                return False
            await db.execute(
                "UPDATE kv SET value = ?, sealed = ?, updated_at = ? WHERE key = ?",
                (stored, sealed, now(), key),
            )
            await db.commit()
            return True

    async def hit_rate_limit(self, key: str, limit: int, window_seconds: int) -> bool:
        current = time.time()
        async with self._connect() as db:
            await db.execute("DELETE FROM rate_limits WHERE reset_at <= ?", (current,))
            cursor = await db.execute(
                "INSERT INTO rate_limits (key, hits, reset_at) VALUES (?, 1, ?)"
                " ON CONFLICT (key) DO UPDATE SET hits = rate_limits.hits + 1 RETURNING hits",
                (key, current + window_seconds),
            )
            row = await cursor.fetchone()
            await cursor.close()
            await db.commit()
        assert row is not None
        return row[0] <= limit

    async def create_owner_token(self, token_id: str, name: str, token_hash: str) -> OwnerToken:
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO owner_tokens (id, name, token_hash, created_at) VALUES (?, ?, ?, ?)",
                (token_id, name, token_hash, now()),
            )
            await db.commit()
        rows = await self._fetch("SELECT * FROM owner_tokens WHERE id = ?", (token_id,))
        return _owner_token(rows[0])

    async def owner_token_by_hash(self, token_hash: str) -> OwnerToken | None:
        rows = await self._fetch(
            "SELECT * FROM owner_tokens WHERE token_hash = ? AND revoked_at IS NULL", (token_hash,)
        )
        return _owner_token(rows[0]) if rows else None

    async def list_owner_tokens(self) -> list[OwnerToken]:
        rows = await self._fetch("SELECT * FROM owner_tokens ORDER BY created_at")
        return [_owner_token(row) for row in rows]

    async def revoke_owner_token(self, token_id: str) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE owner_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now(), token_id),
            )
            await db.commit()
        return cursor.rowcount == 1

    async def touch_owner_token(self, token_id: str, previous: str | None) -> None:
        async with self._connect() as db:
            await db.execute(
                "UPDATE owner_tokens SET last_used_at = ?"
                " WHERE id = ? AND revoked_at IS NULL AND last_used_at IS ?",
                (now(), token_id, previous),
            )
            await db.commit()

    async def create_agent(
        self,
        agent_id: str,
        name: str,
        token_hash: str,
        scopes: list[str],
        strengths: list[str],
        kind: str = MCP_AGENT,
        card: CardRecord | None = None,
    ) -> Agent:
        fields = _card_fields(card)
        columns = ", ".join(fields)
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO agents (id, name, token_hash, scopes, strengths, created_at, kind"
                f"{', ' if fields else ''}{columns})"
                f" VALUES ({placeholders(7 + len(fields))})",
                (
                    agent_id,
                    name,
                    token_hash,
                    " ".join(scopes),
                    json.dumps(strengths),
                    now(),
                    kind,
                    *fields.values(),
                ),
            )
            await db.commit()
        agent = await self.agent(agent_id)
        assert agent is not None
        return agent

    async def agent(self, agent_id: str) -> Agent | None:
        rows = await self._fetch("SELECT * FROM agents WHERE id = ?", (agent_id,))
        return _agent(rows[0]) if rows else None

    async def agent_by_token_hash(self, token_hash: str) -> Agent | None:
        rows = await self._fetch("SELECT * FROM agents WHERE token_hash = ?", (token_hash,))
        return _agent(rows[0]) if rows else None

    async def list_agents(self) -> list[Agent]:
        return [
            _agent(row) for row in await self._fetch("SELECT * FROM agents ORDER BY created_at")
        ]

    async def update_agent_strengths(self, agent_id: str, strengths: list[str]) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE agents SET strengths = ? WHERE id = ?", (json.dumps(strengths), agent_id)
            )
            await db.commit()
        return cursor.rowcount == 1

    async def set_agent_role(self, agent_id: str, role: str | None) -> bool:
        async with self._connect() as db:
            cursor = await db.execute("UPDATE agents SET role = ? WHERE id = ?", (role, agent_id))
            await db.commit()
        return cursor.rowcount == 1

    async def update_agent(self, agent_id: str, changes: dict[str, Any]) -> bool:
        columns = _agent_changes(changes)
        if not columns:
            return await self.agent(agent_id) is not None
        sets = ", ".join(f"{column} = ?" for column in columns)
        async with self._connect() as db:
            cursor = await db.execute(
                f"UPDATE agents SET {sets} WHERE id = ?", (*columns.values(), agent_id)
            )
            await db.commit()
        return cursor.rowcount == 1

    async def revoke_agent(self, agent_id: str) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE agents SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now(), agent_id),
            )
            await db.commit()
        return cursor.rowcount == 1

    async def touch_agent(
        self, agent_id: str, read_cursor: int | None = None, wrote: bool = False
    ) -> None:
        stamp = now()
        async with self._connect() as db:
            await db.execute(
                "UPDATE agents SET last_seen_at = ?,"
                " last_read_cursor = MAX(last_read_cursor, COALESCE(?, 0)),"
                " last_write_at = CASE WHEN ? THEN ? ELSE last_write_at END"
                " WHERE id = ?",
                (stamp, read_cursor, wrote, stamp, agent_id),
            )
            await db.commit()

    async def set_pending(self, agent_id: str, cursor: int | None) -> None:
        async with self._connect() as db:
            await db.execute(
                "UPDATE agents SET pending_cursor = ?, pending_at = ? WHERE id = ?",
                (cursor, now() if cursor is not None else None, agent_id),
            )
            await db.commit()

    async def promote_pending(
        self,
        agent_id: str,
        upto: int | None = None,
        sent_before: str | None = None,
        pending: int | None = None,
    ) -> None:
        async with self._connect() as db:
            await db.execute(
                "UPDATE agents SET last_read_cursor = MAX(last_read_cursor,"
                " MIN(pending_cursor, COALESCE(?, pending_cursor))),"
                " pending_cursor = NULL, pending_at = NULL"
                " WHERE id = ? AND pending_cursor IS NOT NULL"
                " AND (? IS NULL OR pending_at < ?) AND (? IS NULL OR pending_cursor = ?)",
                (upto, agent_id, sent_before, sent_before, pending, pending),
            )
            await db.commit()

    async def append_event(self, type: str, source: str, payload: dict[str, Any]) -> int:
        async with self._connect() as db:
            cursor = await self._insert_event(db, type, source, payload)
            await db.commit()
        return cursor

    async def add_note(
        self, source: str, text: str, kind: str = "note", held: bool = False
    ) -> tuple[int, Fact]:
        fact = Fact(uuid.uuid4().hex, kind, text, source, now(), health_category(text), held=held)
        event = HELD_NOTE if held else "note"
        async with self._connect() as db:
            cursor = await self._insert_event(db, event, source, {"text": text, "fact": fact.id})
            await db.execute(
                "INSERT INTO facts (id, kind, text, sealed, source, source_event_cursors,"
                " updated_at, category, held) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fact.id,
                    kind,
                    self.cipher.seal(text),
                    _mask(self.cipher, "facts"),
                    source,
                    json.dumps([cursor]),
                    fact.updated_at,
                    fact.category,
                    int(held),
                ),
            )
            await db.commit()
        return cursor, fact

    async def accept_fact(self, fact_id: str) -> Fact | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            rows = list(
                await db.execute_fetchall(
                    "SELECT * FROM facts WHERE id = ? AND deleted = 0 AND held = 1", (fact_id,)
                )
            )
            if not rows:
                await db.rollback()
                return None
            fact = _fact(rows[0], self.cipher)
            await db.executemany(
                "DELETE FROM events WHERE cursor = ? AND type = ?",
                [(int(c), HELD_NOTE) for c in json.loads(rows[0]["source_event_cursors"])],
            )
            cursor = await self._insert_event(
                db, "note", fact.source, {"text": fact.text, "fact": fact_id}
            )
            rows = list(
                await db.execute_fetchall(
                    "UPDATE facts SET held = 0, source_event_cursors = ?, updated_at = ?"
                    " WHERE id = ? RETURNING *",
                    (json.dumps([cursor]), now(), fact_id),
                )
            )
            await db.commit()
        return _fact(rows[0], self.cipher)

    async def profile(self) -> dict[str, str]:
        rows = await self._fetch("SELECT key, value, sealed FROM profile ORDER BY key")
        return {row["key"]: _open(self.cipher, row, "profile", "value") for row in rows}

    async def replace_profile(self, profile: dict[str, str]) -> None:
        stamp = now()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("DELETE FROM profile")
            await db.executemany(
                "INSERT INTO profile (key, value, sealed, updated_at) VALUES (?, ?, ?, ?)",
                [
                    (key, self.cipher.seal(value), _mask(self.cipher, "profile"), stamp)
                    for key, value in profile.items()
                ],
            )
            await db.commit()

    async def live_facts(
        self, limit: int, after: tuple[str, str] | None = None, held: bool = False
    ) -> list[Fact]:
        stamp, last_id = after or ("", "")
        rows = await self._fetch(
            "SELECT * FROM facts WHERE deleted = 0 AND held = ?"
            " AND (? = '' OR updated_at < ? OR (updated_at = ? AND id > ?))"
            " ORDER BY updated_at DESC, id LIMIT ?",
            (int(held), stamp, stamp, stamp, last_id, limit),
        )
        return [_fact(row, self.cipher) for row in rows]

    async def matching_facts(self, words: Sequence[str], limit: int) -> list[Fact]:
        if not words:
            return []
        match = " OR ".join(
            ["orin_fold(orin_open(text, sealed & 1)) LIKE ? ESCAPE '\\'"] * len(words)
        )
        rows = await self._fetch(
            f"SELECT * FROM facts WHERE deleted = 0 AND held = 0 AND ({match})"
            " ORDER BY updated_at DESC, id LIMIT ?",
            (*(like_pattern(word.casefold()) for word in words), limit),
        )
        return [_fact(row, self.cipher) for row in rows]

    async def fact(self, fact_id: str) -> Fact | None:
        rows = await self._fetch("SELECT * FROM facts WHERE id = ? AND deleted = 0", (fact_id,))
        return _fact(rows[0], self.cipher) if rows else None

    async def fact_by_cursor(self, cursor: int) -> Fact | None:
        rows = await self._fetch(
            "SELECT facts.* FROM facts, json_each(facts.source_event_cursors) AS c"
            " WHERE c.value = ? AND facts.deleted = 0 AND facts.held = 0",
            (cursor,),
        )
        return _fact(rows[0], self.cipher) if rows else None

    async def _fact_cursors(
        self, db: aiosqlite.Connection, fact_id: str
    ) -> tuple[list[int], bool] | None:
        """The fact's note cursors, and whether it is held."""
        rows = list(
            await db.execute_fetchall(
                "SELECT source_event_cursors, held FROM facts WHERE id = ? AND deleted = 0",
                (fact_id,),
            )
        )
        return ([int(c) for c in json.loads(rows[0][0])], bool(rows[0][1])) if rows else None

    async def set_fact_privacy(
        self, fact_id: str, category: str | None, shared: bool
    ) -> Fact | None:
        async with self._connect() as db:
            await db.execute(
                "UPDATE facts SET category = ?, shared = ? WHERE id = ? AND deleted = 0",
                (category or NOT_SENSITIVE, int(shared), fact_id),
            )
            await db.commit()
        return await self.fact(fact_id)

    async def update_fact(self, fact_id: str, text: str, source: str) -> Fact | None:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            found = await self._fact_cursors(db, fact_id)
            if found is None:
                await db.rollback()
                return None
            cursors, held = found
            await db.executemany(
                "DELETE FROM events WHERE cursor = ? AND type IN ('note', ?)",
                [(c, HELD_NOTE) for c in cursors],
            )
            # A held fact stays held, whoever edits it, until the owner accepts it.
            note = await self._insert_event(
                db,
                HELD_NOTE if held else "note",
                source,
                {"text": text, "fact": fact_id, "replaces": cursors},
            )
            db.row_factory = aiosqlite.Row
            # A fact that now reads as health becomes one; the owner's own choice otherwise stays.
            rows = list(
                await db.execute_fetchall(
                    "UPDATE facts SET text = ?, sealed = ?, source = ?, source_event_cursors = ?,"
                    " updated_at = ?, category = COALESCE(category, ?) WHERE id = ? RETURNING *",
                    (
                        self.cipher.seal(text),
                        _mask(self.cipher, "facts"),
                        source,
                        json.dumps([note]),
                        now(),
                        health_category(text),
                        fact_id,
                    ),
                )
            )
            await db.commit()
        return _fact(rows[0], self.cipher)

    async def delete_fact(self, fact_id: str, source: str) -> bool:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            found = await self._fact_cursors(db, fact_id)
            if found is None:
                await db.rollback()
                return False
            cursors, held = found
            await db.execute(
                "UPDATE facts SET deleted = 1, text = '', sealed = 0, updated_at = ? WHERE id = ?",
                (now(), fact_id),
            )
            await db.executemany(
                "DELETE FROM events WHERE cursor = ? AND type IN ('note', ?)",
                [(c, HELD_NOTE) for c in cursors],
            )
            if not held:  # no agent ever read a held fact, so none needs telling it's gone
                await self._insert_event(db, "note", source, {"forgets": fact_id})
            await db.commit()
        return True

    async def facts(self, kind: str, limit: int) -> list[Fact]:
        rows = await self._fetch(
            "SELECT * FROM facts WHERE kind = ? AND deleted = 0 AND held = 0"
            " ORDER BY updated_at DESC LIMIT ?",
            (kind, limit),
        )
        return [_fact(row, self.cipher) for row in rows]

    async def feed_after(self, cursor: int, exclude_source: str, limit: int) -> list[FeedItem]:
        rows = await self._fetch(
            f"{FEED_SELECT} WHERE e.cursor > ? AND e.type IN ('conversation', 'note')"
            " AND e.source != ? ORDER BY e.cursor LIMIT ?",
            (cursor, exclude_source, limit),
        )
        return [_feed_item(row, self.cipher) for row in rows]

    async def search_memory(self, query: str, limit: int) -> list[FeedItem]:
        pattern = like_pattern(query.casefold())
        rows = await self._fetch(
            f"{FEED_SELECT} WHERE (e.type = 'note' AND e.cursor IN ("
            "  SELECT value FROM facts, json_each(facts.source_event_cursors)"
            "  WHERE facts.deleted = 0 AND facts.held = 0"
            "  AND orin_fold(orin_open(facts.text, facts.sealed & 1)) LIKE ? ESCAPE '\\'))"
            " OR (e.type = 'conversation'"
            "  AND (orin_fold(orin_open(c.prompt, c.sealed & 1)) LIKE ? ESCAPE '\\'"
            "   OR orin_fold(orin_open(c.response, c.sealed & 2)) LIKE ? ESCAPE '\\'))"
            " ORDER BY e.cursor DESC LIMIT ?",
            (pattern, pattern, pattern, limit),
        )
        vault = await self._fetch(
            "SELECT v.path, v.text, v.sealed, f.updated_at FROM vault_chunks v"
            " JOIN vault_files f ON f.path = v.path"
            " WHERE orin_fold(orin_open(v.text, v.sealed & 1)) LIKE ? ESCAPE '\\'"
            " ORDER BY f.updated_at DESC, v.path, v.position LIMIT ?",
            (pattern, limit),
        )
        return interleave(
            [_feed_item(row, self.cipher) for row in rows],
            [_vault_item(row, self.cipher) for row in vault],
            limit=limit,
        )

    async def related_facts(self, query: str, limit: int) -> list[Fact] | None:
        return None  # SQLite has no vector search; callers fall back to word overlap.

    async def vault_files(self) -> list[VaultFile]:
        rows = await self._fetch("SELECT * FROM vault_files ORDER BY path")
        return [VaultFile(row["path"], row["sha256"], row["updated_at"]) for row in rows]

    async def put_vault_file(self, path: str, sha256: str, chunks: list[str]) -> None:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("DELETE FROM vault_files WHERE path = ?", (path,))
            await db.execute(
                "INSERT INTO vault_files (path, sha256, updated_at) VALUES (?, ?, ?)",
                (path, sha256, now()),
            )
            await db.executemany(
                "INSERT INTO vault_chunks (path, position, text, sealed) VALUES (?, ?, ?, ?)",
                [
                    (path, n, self.cipher.seal(text), _mask(self.cipher, "vault_chunks"))
                    for n, text in enumerate(chunks)
                ],
            )
            await db.commit()

    async def remove_vault_files(self, paths: Sequence[str]) -> int:
        removed = 0
        async with self._connect() as db:
            for path in paths:
                cursor = await db.execute("DELETE FROM vault_files WHERE path = ?", (path,))
                removed += cursor.rowcount
            await db.commit()
        return removed

    async def set_agent_limit(self, agent_id: str, until: str | None, reason: str | None) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE agents SET limited_until = ?, limited_reason = ? WHERE id = ?",
                (until, reason if until else None, agent_id),
            )
            await db.commit()
        return cursor.rowcount == 1

    async def create_handoff(
        self,
        handoff_id: str,
        agent_id: str,
        task: str,
        reason: str,
        context_refs: list[str],
        status: str = "open",
        role: str | None = None,
        limits: dict[str, Any] | None = None,
    ) -> Handoff:
        limits = limits or {}
        deadline = deadline_for(limits) if status == "open" else None
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO handoffs (id, agent_id, task, context_refs, reason, sealed, status,"
                " created_at, role, limits, deadline) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    handoff_id,
                    agent_id,
                    self.cipher.seal(task),
                    json.dumps(context_refs),
                    self.cipher.seal(reason),
                    _mask(self.cipher, "handoffs", "task", "reason"),
                    status,
                    now(),
                    role,
                    json.dumps(limits),
                    deadline,
                ),
            )
            await self._insert_event(
                db,
                "handoff_created",
                "orin",
                {"handoff_id": handoff_id, "to": agent_id, "status": status},
            )
            await db.commit()
        handoff = await self.handoff(handoff_id)
        assert handoff is not None
        return handoff

    async def handoff(self, handoff_id: str) -> Handoff | None:
        rows = await self._fetch("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))
        return _handoff(rows[0], self.cipher) if rows else None

    async def list_handoffs(
        self,
        statuses: Sequence[str] | None,
        limit: int,
        oldest_first: bool = False,
        offset: int = 0,
    ) -> list[Handoff]:
        where, params = "", ()
        if statuses is not None:
            where = f"WHERE status IN ({placeholders(len(statuses))})"
            params = tuple(statuses)
        order = "created_at, id" if oldest_first else "created_at DESC, id"
        rows = await self._fetch(
            f"SELECT * FROM handoffs {where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def _change_unfinished(
        self,
        handoff_id: str,
        set_sql: str | Callable[[Handoff], tuple[str, tuple[Any, ...]]],
        params: tuple[Any, ...],
        event: dict[str, Any],
        statuses: Sequence[str] = UNFINISHED_HANDOFF,
        expect_agent: str | None = None,
        expect_assignment: int | None = None,
        also: Callable[[Handoff], tuple[str, str, dict[str, Any]] | None] | None = None,
    ) -> Handoff | None:
        """Apply `set_sql` to the handoff if it is in `statuses` (and with `expect_agent`, if
        given), and log `event` with its previous agent, plus the (type, source, payload)
        event `also` gives for the handoff as it was. Returns the changed row."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            # Take the write lock before reading, so the state checked and logged is current.
            await db.execute("BEGIN IMMEDIATE")
            in_statuses = placeholders(len(statuses))
            rows = list(
                await db.execute_fetchall(
                    f"SELECT * FROM handoffs WHERE id = ? AND status IN ({in_statuses})"
                    " AND (? IS NULL OR agent_id = ?) AND (? IS NULL OR assignment = ?)",
                    (
                        handoff_id,
                        *statuses,
                        expect_agent,
                        expect_agent,
                        expect_assignment,
                        expect_assignment,
                    ),
                )
            )
            if not rows:
                await db.rollback()
                return None
            before = _handoff(rows[0], self.cipher)
            if callable(set_sql):
                set_sql, params = set_sql(before)
            await db.execute(f"UPDATE handoffs SET {set_sql} WHERE id = ?", (*params, handoff_id))
            await self._insert_event(
                db,
                event.pop("type"),
                "orin",
                {"handoff_id": handoff_id, "from": before.agent_id, **event},
            )
            if also is not None and (extra := also(before)) is not None:
                await self._insert_event(db, *extra)
            # Read the result under the same lock, so it is the state this change produced.
            rows = list(
                await db.execute_fetchall("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))
            )
            await db.commit()
        return _handoff(rows[0], self.cipher)

    async def assign_handoff(
        self,
        handoff_id: str,
        agent_id: str | None,
        reason: str,
        expect_statuses: Sequence[str] = UNFINISHED_HANDOFF,
        expect_agent: str | None = None,
        expect_assignment: int | None = None,
        timed_out: bool = False,
        adopt: tuple[str, dict[str, Any]] | None = None,
    ) -> Handoff | None:
        counted = ", timeouts = timeouts + 1" if timed_out else ""

        def change(before: Handoff) -> tuple[str, tuple[Any, ...]]:
            if agent_id is None:
                return (
                    f"status = ?, picked_up_at = NULL, deadline = NULL, approval = NULL{counted}",
                    (WAITING,),
                )
            # A plan was approved for the last agent; the next one sends its own.
            if adopt is not None and before.role is None:
                role, limits = adopt
                return (
                    f"agent_id = ?, status = 'open', picked_up_at = NULL, deadline = ?,"
                    f" approval = NULL, role = ?, limits = ?, assignment = assignment + 1{counted}",
                    (agent_id, deadline_for(limits), role, json.dumps(limits)),
                )
            return (
                f"agent_id = ?, status = 'open', picked_up_at = NULL, deadline = ?,"
                f" approval = NULL, assignment = assignment + 1{counted}",
                (agent_id, deadline_for(before.limits)),
            )

        event = {"type": "handoff_assigned", "to": agent_id, "reason": reason}
        return await self._change_unfinished(
            handoff_id,
            change,
            (),
            event,
            expect_statuses,
            expect_agent,
            expect_assignment,
            also=moved_event(agent_id, reason, timed_out),
        )

    async def take_back_handoff(
        self,
        handoff_id: str,
        status: str,
        reason: str,
        expect_assignment: int,
        statuses: Sequence[str] = ACTIVE_HANDOFF,
    ) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id,
            "status = ?, done_at = ?, deadline = NULL, assignment = assignment + 1",
            (status, now()),
            {"type": "handoff_taken_back", "status": status, "reason": reason},
            statuses,
            expect_assignment=expect_assignment,
        )

    async def rate_handoff(self, handoff_id: str, rating: str, note: str | None) -> Handoff | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            rows = list(
                await db.execute_fetchall(
                    "SELECT * FROM handoffs WHERE id = ?"
                    f" AND status IN ({placeholders(len(RATEABLE))})",
                    (handoff_id, *RATEABLE),
                )
            )
            if not rows:
                await db.rollback()
                return None
            before = _handoff(rows[0], self.cipher)
            await db.execute(
                "UPDATE handoffs SET rating = ?, rating_note = ?, rated_at = ?,"
                f" {_set_bits(self.cipher, 'handoffs', 'rating_note')} WHERE id = ?",
                (rating, self.cipher.seal(note) if note else None, now(), handoff_id),
            )
            await self._insert_event(
                db,
                "handoff_rated",
                "owner",
                {"handoff_id": handoff_id, "agent": before.agent_id, "rating": rating},
            )
            rows = list(
                await db.execute_fetchall("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))
            )
            await db.commit()
        return _handoff(rows[0], self.cipher)

    async def agent_handoffs(self, agent_id: str, since: str) -> list[Handoff]:
        rows = await self._fetch(
            "SELECT * FROM handoffs WHERE agent_id = ? AND created_at >= ? ORDER BY created_at",
            (agent_id, since),
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def events_since(self, types: Sequence[str], since: str) -> list[LoggedEvent]:
        rows = await self._fetch(
            f"SELECT * FROM events WHERE type IN ({placeholders(len(types))})"
            " AND created_at >= ? ORDER BY cursor LIMIT 10000",
            (*types, since),
        )
        return [_logged(row, self.cipher) for row in rows]

    async def events_page(
        self, source: str, also_types: Sequence[str], before: int | None, limit: int
    ) -> list[LoggedEvent]:
        rows = await self._fetch(
            f"SELECT * FROM events WHERE (source = ? OR type IN ({placeholders(len(also_types))}))"
            " AND (? IS NULL OR cursor < ?) ORDER BY cursor DESC LIMIT ?",
            (source, *also_types, before, before, limit),
        )
        return [_logged(row, self.cipher) for row in rows]

    async def start_remote(
        self,
        handoff_id: str,
        agent_id: str,
        assignment: int,
        task_id: str,
        context_id: str | None,
        remote: dict[str, Any],
    ) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id,
            "status = 'picked_up', picked_up_at = ?, remote_task_id = ?, remote_context_id = ?,"
            f" remote = ?, remote_open = 1, {_set_bits(self.cipher, 'handoffs', 'remote')}",
            (now(), task_id, context_id, self.cipher.seal(json.dumps(remote))),
            {"type": "handoff_sent", "to": agent_id},
            ("open",),
            expect_agent=agent_id,
            expect_assignment=assignment,
        )

    async def save_remote(self, handoff_id: str, remote: dict[str, Any], still_open: bool) -> None:
        async with self._connect() as db:
            await db.execute(
                "UPDATE handoffs SET remote = ?, remote_open = ?,"
                f" {_set_bits(self.cipher, 'handoffs', 'remote')} WHERE id = ?",
                (self.cipher.seal(json.dumps(remote)), int(still_open), handoff_id),
            )
            await db.commit()

    async def open_remote_handoffs(self, limit: int) -> list[Handoff]:
        rows = await self._fetch(
            "SELECT * FROM handoffs WHERE remote_open = 1 ORDER BY created_at LIMIT ?", (limit,)
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def hold_for_input(
        self, handoff_id: str, assignment: int, remote: dict[str, Any]
    ) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id,
            "status = ?, remote = ?, deadline = NULL,"
            f" {_set_bits(self.cipher, 'handoffs', 'remote')}",
            (AWAITING_INPUT, self.cipher.seal(json.dumps(remote))),
            {"type": "handoff_held", "reason": "waiting for the owner's answer"},
            ("picked_up",),
            expect_assignment=assignment,
        )

    async def resume_remote(
        self, handoff_id: str, assignment: int, remote: dict[str, Any]
    ) -> Handoff | None:
        def change(before: Handoff) -> tuple[str, tuple[Any, ...]]:
            return (
                "status = 'picked_up', remote = ?, deadline = ?,"
                f" {_set_bits(self.cipher, 'handoffs', 'remote')}",
                (self.cipher.seal(json.dumps(remote)), deadline_for(before.limits)),
            )

        return await self._change_unfinished(
            handoff_id,
            change,
            (),
            {"type": "handoff_resumed"},
            (AWAITING_INPUT,),
            expect_assignment=assignment,
        )

    async def cancel_handoff(self, handoff_id: str) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id, "status = 'cancelled', done_at = ?", (now(),), {"type": "handoff_cancelled"}
        )

    async def hold_for_approval(
        self, agent_id: str, handoff_id: str, assignment: int, approval: dict[str, Any]
    ) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id,
            "status = ?, approval = ?, deadline = NULL,"
            f" {_set_bits(self.cipher, 'handoffs', 'approval')}",
            (AWAITING_APPROVAL, self.cipher.seal(json.dumps(approval))),
            {"type": "handoff_held", "reason": "waiting for the owner's approval"},
            ACTIVE_HANDOFF,
            expect_agent=agent_id,
            expect_assignment=assignment,
        )

    async def decide_approval(
        self, handoff_id: str, approval: dict[str, Any], expect_assignment: int
    ) -> Handoff | None:
        def change(before: Handoff) -> tuple[str, tuple[Any, ...]]:
            return (
                "status = 'picked_up', approval = ?, deadline = ?,"
                f" {_set_bits(self.cipher, 'handoffs', 'approval')}",
                (self.cipher.seal(json.dumps(approval)), deadline_for(before.limits)),
            )

        return await self._change_unfinished(
            handoff_id,
            change,
            (),
            {"type": "handoff_decided", "decision": approval.get("state")},
            (AWAITING_APPROVAL,),
            expect_assignment=expect_assignment,
        )

    async def overdue_handoffs(self, at: str, limit: int) -> list[Handoff]:
        rows = await self._fetch(
            "SELECT * FROM handoffs WHERE status IN (?, ?) AND deadline IS NOT NULL"
            " AND deadline < ? ORDER BY deadline LIMIT ?",
            (*ACTIVE_HANDOFF, at, limit),
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def add_handoff_progress(
        self,
        agent_id: str,
        handoff_id: str,
        note: str,
        assignment: int | None = None,
        cost_usd: float = 0.0,
    ) -> int | None:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            rows = list(
                await db.execute_fetchall(
                    "SELECT 1 FROM handoffs WHERE id = ? AND agent_id = ? AND status IN (?, ?)"
                    " AND (? IS NULL OR assignment = ?)",
                    (handoff_id, agent_id, *ACTIVE_HANDOFF, assignment, assignment),
                )
            )
            if not rows:
                await db.rollback()
                return None
            created_at = now()
            cursor = await self._insert_event(
                db,
                "handoff_progress",
                agent_id,
                {"handoff_id": handoff_id, "note": note},
                created_at,
            )
            await db.execute(
                "INSERT INTO handoff_progress"
                " (event_cursor, handoff_id, agent_id, note, sealed, created_at, cost_usd)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    cursor,
                    handoff_id,
                    agent_id,
                    self.cipher.seal(note),
                    _mask(self.cipher, "handoff_progress"),
                    created_at,
                    cost_usd,
                ),
            )
            await db.execute(
                "UPDATE handoffs SET steps = steps + 1, cost_usd = cost_usd + ? WHERE id = ?",
                (cost_usd, handoff_id),
            )
            await db.commit()
        return cursor

    async def agent_spend(self, agent_id: str, since: str) -> float:
        rows = await self._fetch(
            "SELECT (SELECT COALESCE(SUM(cost_usd), 0) FROM handoff_progress"
            " WHERE agent_id = ? AND created_at >= ?) + (SELECT COALESCE(SUM(cost_usd), 0)"
            " FROM conversations WHERE source = ? AND created_at >= ?) AS spent",
            (agent_id, since, agent_id, since),
        )
        return float(rows[0]["spent"])

    async def charge_conversation(self, conversation_id: str, cost_usd: float) -> None:
        async with self._connect() as db:
            await db.execute(
                "UPDATE conversations SET cost_usd = ? WHERE id = ?", (cost_usd, conversation_id)
            )
            await db.commit()

    async def handoff_result(self, handoff_id: str) -> str | None:
        rows = await self._fetch(
            "SELECT c.response, c.sealed FROM handoffs h JOIN conversations c"
            " ON c.event_cursor = h.result_event_cursor WHERE h.id = ?",
            (handoff_id,),
        )
        return _open(self.cipher, rows[0], "conversations", "response") if rows else None

    async def handoff_progress(self, handoff_id: str) -> list[ProgressNote]:
        rows = await self._fetch(
            "SELECT * FROM handoff_progress WHERE handoff_id = ? ORDER BY event_cursor",
            (handoff_id,),
        )
        return [_progress(row, self.cipher) for row in rows]

    async def active_handoffs(self, agent_id: str) -> list[Handoff]:
        return await self.handoffs_of(agent_id, ACTIVE_HANDOFF)

    async def handoffs_of(self, agent_id: str, statuses: Sequence[str]) -> list[Handoff]:
        marks = ", ".join("?" for _ in statuses)
        rows = await self._fetch(
            f"SELECT * FROM handoffs WHERE agent_id = ? AND status IN ({marks})"
            " ORDER BY created_at",
            (agent_id, *statuses),
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def take_handoffs(self, agent_id: str) -> list[Handoff]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                "UPDATE handoffs SET status = 'picked_up', picked_up_at = ?"
                " WHERE agent_id = ? AND status = 'open'",
                (now(), agent_id),
            )
            # Read under the same lock: a handoff assigned after this pickup isn't returned
            # as open; the next call picks it up.
            rows = list(
                await db.execute_fetchall(
                    "SELECT * FROM handoffs WHERE agent_id = ? AND status = 'picked_up'"
                    " ORDER BY created_at",
                    (agent_id,),
                )
            )
            await db.commit()
        return [_handoff(row, self.cipher) for row in rows]

    async def complete_handoff(
        self,
        agent_id: str,
        handoff_id: str,
        result: str,
        assignment: int | None = None,
        outcome: dict[str, Any] | None = None,
        held: bool = False,
        statuses: Sequence[str] = ACTIVE_HANDOFF,
    ) -> Handoff | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            # Claim it first: the guarded UPDATE takes SQLite's write lock, so a concurrent
            # completion waits, then finds the handoff already done and changes nothing.
            claimed = await db.execute(
                "UPDATE handoffs SET status = 'done', done_at = ?"
                f" WHERE id = ? AND agent_id = ? AND status IN ({placeholders(len(statuses))})"
                " AND (? IS NULL OR assignment = ?)",
                (now(), handoff_id, agent_id, *statuses, assignment, assignment),
            )
            if claimed.rowcount != 1:
                await db.rollback()
                return None
            rows = list(
                await db.execute_fetchall("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))
            )
            handoff = _handoff(rows[0], self.cipher)
            event_cursor = await self._insert_conversation(
                db,
                uuid.uuid4().hex,
                handoff.task,
                result,
                handoff_route(handoff),
                [],
                agent_id,
                held,
            )
            await db.execute(
                "UPDATE handoffs SET result_event_cursor = ?, outcome = ?, deadline = NULL,"
                f" {_set_bits(self.cipher, 'handoffs', 'outcome')} WHERE id = ?",
                (
                    event_cursor,
                    self.cipher.seal(json.dumps(outcome)) if outcome else None,
                    handoff_id,
                ),
            )
            await db.commit()
            rows = list(
                await db.execute_fetchall("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))
            )
        return _handoff(rows[0], self.cipher)


VECTOR_SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS embeddings (
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    model TEXT NOT NULL,
    digest TEXT NOT NULL,
    embedding vector NOT NULL,
    PRIMARY KEY (kind, ref, model)
);
"""

# What meaning search covers, with the text each vector is made from. A row whose digest no
# longer matches its text (an edited fact) counts as missing and is embedded again.
PENDING_EMBEDDINGS = """
SELECT t.kind, t.ref, t.text, t.first, t.second, t.first_sealed, t.second_sealed FROM (
    SELECT 'fact' AS kind, f.id AS ref, f.text AS text, f.text AS first, NULL AS second,
        f.sealed & 1 <> 0 AS first_sealed, FALSE AS second_sealed
    FROM facts f
    -- A withheld health fact never goes to the embeddings provider.
    -- Nor does a fact an outside agent wrote, until the owner accepts it.
    WHERE NOT f.deleted AND f.held = 0 AND (f.category IS DISTINCT FROM 'health' OR f.shared = 1)
    UNION ALL
    SELECT 'conversation', c.event_cursor::text, c.prompt || E'\\n\\n' || c.response,
        c.prompt, c.response, c.sealed & 1 <> 0, c.sealed & 2 <> 0
    FROM conversations c
    WHERE c.held = 0
    UNION ALL
    SELECT 'vault', v.id::text, v.text, v.text, NULL, v.sealed & 1 <> 0, FALSE
    FROM vault_chunks v
) AS t
WHERE t.text <> '' AND NOT EXISTS (
    SELECT 1 FROM embeddings e
    WHERE e.kind = t.kind AND e.ref = t.ref AND e.model = $1 AND e.digest = md5(t.text)
) AND t.kind || ':' || t.ref || ':' || md5(t.text) <> ALL($3::text[])
LIMIT $2
"""
# Embedded per search at most, so a large backlog fills in over a few searches.
PENDING_LIMIT = 64
# Where each kind's text lives. A vector is written only while that text is still there
# unchanged, and the row is locked meanwhile, so a fact or file forgotten while the embeddings
# request was in flight doesn't get its vector back.
_VECTOR_SOURCES = {
    "fact": ("facts t", "t.id = $2::text AND NOT t.deleted AND md5(t.text) = md5($4::text)"),
    "conversation": (
        "conversations t",
        "t.event_cursor = $2::text::bigint"
        " AND md5(t.prompt || E'\\n\\n' || t.response) = md5($4::text)",
    ),
    "vault": ("vault_chunks t", "t.id = $2::text::bigint AND md5(t.text) = md5($4::text)"),
}
UPSERT_VECTOR = {
    kind: "INSERT INTO embeddings (kind, ref, model, digest, embedding)"
    f" SELECT $1::text, $2::text, $3::text, md5($4::text), $5::text::vector FROM {source}"
    f" WHERE {match} FOR SHARE"
    " ON CONFLICT (kind, ref, model)"
    " DO UPDATE SET digest = EXCLUDED.digest, embedding = EXCLUDED.embedding"
    for kind, (source, match) in _VECTOR_SOURCES.items()
}
# Meaning search is optional, so it gets a short budget, and filling in new vectors a part of
# it, before word matches are used on their own.
MEANING_SECONDS = 5.0
INDEX_SECONDS = 2.0
# Why meaning search can't run right now; word matches are used instead.
MEANING_FAILURES = (EmbeddingError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError)


def _md5(text: str) -> str:
    """Postgres's md5() of the same text."""
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


class PostgresStore:
    def __init__(
        self,
        dsn: str,
        server_settings: dict[str, str] | None = None,
        embedder: Embedder | None = None,
        cipher: Cipher = PLAIN,
    ) -> None:
        self.dsn = dsn
        self.server_settings = server_settings
        self.embedder = embedder
        self.cipher = cipher
        self._vectors = False
        # "kind:ref:digest" of text the embeddings API refused, skipped until a restart.
        self._unembeddable: set[str] = set()
        self._pool: asyncpg.Pool | None = None
        self._lock = asyncio.Lock()

    async def _get_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    pool = await asyncpg.create_pool(
                        self.dsn,
                        min_size=0,
                        max_size=5,
                        # Neon's pooled endpoint runs PgBouncer, which can't share
                        # prepared statements across server connections.
                        statement_cache_size=0,
                        server_settings=self.server_settings,
                    )
                    try:
                        async with pool.acquire() as connection:
                            tagged = await connection.fetchval(FACTS_HAVE_CATEGORY)
                            await connection.execute(POSTGRES_SCHEMA)
                            self._vectors = await self._enable_vectors(connection)
                            if not tagged:
                                await self._tag_health_facts(connection)
                    except BaseException:
                        # Don't leak a pool per request while the schema keeps failing.
                        await pool.close()
                        raise
                    self._pool = pool
        return self._pool

    async def init(self) -> None:
        await self._get_pool()

    async def _tag_health_facts(self, connection: Any) -> None:
        """Facts saved before categories existed get one, as new facts do."""
        async with connection.transaction():
            rows = await connection.fetch(
                "SELECT id, text, sealed FROM facts WHERE NOT deleted AND category IS NULL"
            )
            ids = health_fact_ids(rows, self.cipher)
            if ids:
                await connection.execute(
                    "UPDATE facts SET category = $1 WHERE id = ANY($2::text[])", HEALTH, ids
                )
                await self._drop_embeddings(connection, "fact", ids)

    async def _enable_vectors(self, connection: Any) -> bool:
        """Meaning search needs an embeddings API and pgvector; without either, words only."""
        if self.embedder is None:
            return False
        try:
            async with connection.transaction():
                await connection.execute(VECTOR_SCHEMA)
        except asyncpg.PostgresError as error:
            log.warning("meaning search is off, pgvector isn't available: %s", error)
            return False
        return True

    @staticmethod
    async def _drop_embeddings(connection: Any, kind: str, refs: list[str]) -> None:
        """Forgotten text must not live on as a vector, even with meaning search now off."""
        if refs and await connection.fetchval("SELECT to_regclass('embeddings') IS NOT NULL"):
            await connection.execute(
                "DELETE FROM embeddings WHERE kind = $1 AND ref = ANY($2::text[])", kind, refs
            )

    async def _index_pending(self, pool: asyncpg.Pool, embedder: Embedder) -> None:
        pending = await pool.fetch(
            PENDING_EMBEDDINGS, embedder.model, PENDING_LIMIT, sorted(self._unembeddable)
        )
        # The digest is of the stored (maybe sealed) text; the vector is of the text itself.
        rows, texts = [], []
        for row in pending:
            try:
                parts = [
                    self.cipher.open(part, sealed)
                    for part, sealed in (
                        (row["first"], row["first_sealed"]),
                        (row["second"], row["second_sealed"]),
                    )
                    if part is not None
                ]
            except Unreadable:
                continue  # sealed with a key Orin doesn't have: nothing to embed
            rows.append(row)
            texts.append("\n\n".join(parts))
        if not rows:
            return
        indexed: list[tuple[Any, list[float]]] = []
        try:
            vectors = await embedder.embed(texts)
            indexed = list(zip(rows, vectors, strict=True))
        except EmbeddingError as error:
            if len(rows) == 1:
                raise
            # Find the inputs the API refuses, so they don't hold back the rest.
            refused: list[Any] = []
            for row, text in zip(rows, texts, strict=True):
                try:
                    [vector] = await embedder.embed([text])
                    indexed.append((row, vector))
                except EmbeddingError:
                    refused.append(row)
            if not indexed:
                raise error  # nothing went through: the API is down, not one input
            self._unembeddable |= {
                f"{row['kind']}:{row['ref']}:{_md5(row['text'])}" for row in refused
            }
            log.warning("embeddings API refused %d item(s); skipping them", len(refused))
        for kind, sql in UPSERT_VECTOR.items():
            args = [
                (kind, row["ref"], embedder.model, row["text"], vector_literal(vector))
                for row, vector in indexed
                if row["kind"] == kind
            ]
            if args:
                await pool.executemany(sql, args)

    async def _nearest(self, query: str, kinds: list[str], limit: int) -> list[tuple[str, str]]:
        """(kind, ref) of the closest embedded items, nearest first. Raises one of
        MEANING_FAILURES when meaning search can't run right now."""
        assert self.embedder is not None
        pool = await self._get_pool()
        try:
            async with asyncio.timeout(INDEX_SECONDS):
                await self._index_pending(pool, self.embedder)
        except MEANING_FAILURES as error:
            # What's already indexed can still answer the query.
            log.warning("couldn't index new text for meaning search: %s", error)
        [vector] = await self.embedder.embed([query])
        rows = await pool.fetch(
            "SELECT kind, ref FROM embeddings WHERE model = $1 AND kind = ANY($2::text[])"
            " ORDER BY embedding <=> $3::vector LIMIT $4",
            self.embedder.model,
            kinds,
            vector_literal(vector),
            limit,
        )
        return [(row["kind"], row["ref"]) for row in rows]

    async def _meaning_search(self, query: str, limit: int) -> list[FeedItem]:
        hits = await self._nearest(query, ["fact", "conversation", "vault"], limit)
        pool = await self._get_pool()
        fact_ids = [ref for kind, ref in hits if kind == "fact"]
        fact_rows = await pool.fetch(
            "SELECT id, source_event_cursors FROM facts WHERE id = ANY($1::text[]) AND NOT deleted",
            fact_ids,
        )
        fact_cursor = {row["id"]: json.loads(row["source_event_cursors"])[-1] for row in fact_rows}
        cursors = [int(ref) for kind, ref in hits if kind == "conversation"]
        events = await pool.fetch(
            f"{FEED_SELECT} WHERE e.cursor = ANY($1::bigint[])"
            " AND e.type IN ('conversation', 'note')",
            cursors + list(fact_cursor.values()),
        )
        by_cursor = {row["cursor"]: _feed_item(row, self.cipher) for row in events}
        chunk_ids = [int(ref) for kind, ref in hits if kind == "vault"]
        chunks = await pool.fetch(
            "SELECT v.id, v.path, v.text, v.sealed, f.updated_at FROM vault_chunks v"
            " JOIN vault_files f ON f.path = v.path WHERE v.id = ANY($1::bigint[])",
            chunk_ids,
        )
        by_chunk = {str(row["id"]): _vault_item(row, self.cipher) for row in chunks}
        found: list[FeedItem] = []
        for kind, ref in hits:
            if kind == "fact" and ref in fact_cursor:
                item = by_cursor.get(fact_cursor[ref])
            elif kind == "conversation":
                item = by_cursor.get(int(ref))
            else:
                item = by_chunk.get(ref)
            if item is not None:
                found.append(item)
        return found

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def save_conversation(
        self,
        conversation_id: str,
        prompt: str,
        response: str,
        route: dict[str, Any],
        steps: list[dict[str, Any]],
        source: str = "orin",
        held: bool = False,
    ) -> int:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            return await self._insert_conversation(
                connection, conversation_id, prompt, response, route, steps, source, held
            )

    async def _insert_event(
        self,
        connection: Any,
        type: str,
        source: str,
        payload: dict[str, Any],
        created_at: str | None = None,
    ) -> int:
        if type in FEED_TYPES:
            # Feed writers take turns until commit, so feed cursors become visible in order: a
            # reader never sees cursor 42 while 41 is still uncommitted, and so never skips it.
            await connection.execute("SELECT pg_advisory_xact_lock($1)", FEED_LOCK)
        cursor = await connection.fetchval(
            "INSERT INTO events (type, source, payload, sealed, created_at)"
            " VALUES ($1, $2, $3, $4, $5) RETURNING cursor",
            type,
            source,
            self.cipher.seal(json.dumps(payload)),
            _mask(self.cipher, "events"),
            created_at or now(),
        )
        return int(cursor)

    async def _insert_conversation(
        self,
        connection: Any,
        conversation_id: str,
        prompt: str,
        response: str,
        route: dict[str, Any],
        steps: list[dict[str, Any]],
        source: str,
        held: bool = False,
    ) -> int:
        created_at = now()
        payload = {"conversation_id": conversation_id, "route": route, "steps": steps}
        kind = HELD_CONVERSATION if held else "conversation"
        event_cursor = await self._insert_event(connection, kind, source, payload, created_at)
        await connection.execute(
            "INSERT INTO conversations (id, source, prompt, response, route, steps, sealed,"
            " event_cursor, created_at, held) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)",
            conversation_id,
            source,
            self.cipher.seal(prompt),
            self.cipher.seal(response),
            self.cipher.seal(json.dumps(route)),
            self.cipher.seal(json.dumps(steps)),
            _mask(self.cipher, "conversations"),
            event_cursor,
            created_at,
            HELD if held else 0,
        )
        return event_cursor

    async def recent_conversations(
        self, limit: int, source: str | None = None
    ) -> list[Conversation]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM conversations WHERE held = 0 AND ($2::text IS NULL OR source = $2)"
            " ORDER BY event_cursor DESC LIMIT $1",
            limit,
            source,
        )
        return [_conversation(row, self.cipher) for row in rows]

    async def held_conversations(self, limit: int) -> list[Conversation]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM conversations WHERE held = $1 ORDER BY event_cursor DESC LIMIT $2",
            HELD,
            limit,
        )
        return [_conversation(row, self.cipher) for row in rows]

    async def accept_conversation(self, conversation_id: str) -> Conversation | None:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT * FROM conversations WHERE id = $1 AND held = $2 FOR UPDATE",
                conversation_id,
                HELD,
            )
            if row is None:
                return None
            held = _conversation(row, self.cipher)
            payload = {"conversation_id": held.id, "route": held.route, "steps": held.steps}
            cursor = await self._insert_event(connection, "conversation", held.source, payload)
            done = await connection.fetchrow(
                "UPDATE conversations SET event_cursor = $1, held = 0 WHERE id = $2 RETURNING *",
                cursor,
                conversation_id,
            )
            await connection.execute(
                "UPDATE handoffs SET result_event_cursor = $1 WHERE result_event_cursor = $2",
                cursor,
                held.number,
            )
            await connection.execute("DELETE FROM events WHERE cursor = $1", held.number)
        return _conversation(done, self.cipher)

    async def keep_conversation_private(self, conversation_id: str) -> bool:
        pool = await self._get_pool()
        status = await pool.execute(
            "UPDATE conversations SET held = $1 WHERE id = $2 AND held = $3",
            KEPT_PRIVATE,
            conversation_id,
            HELD,
        )
        return status == "UPDATE 1"

    async def held_count(self) -> int:
        pool = await self._get_pool()
        return int(
            await pool.fetchval(
                "SELECT (SELECT COUNT(*) FROM facts WHERE held = 1 AND NOT deleted)"
                " + (SELECT COUNT(*) FROM conversations WHERE held = 1)"
            )
        )

    async def save_image(self, name: str, data: bytes) -> None:
        pool = await self._get_pool()
        await pool.execute(
            "INSERT INTO images (name, data, created_at) VALUES ($1, $2, $3)", name, data, now()
        )

    async def load_image(self, name: str) -> bytes | None:
        pool = await self._get_pool()
        data = await pool.fetchval("SELECT data FROM images WHERE name = $1", name)
        return bytes(data) if data is not None else None

    async def kv_get(self, key: str) -> str | None:
        pool = await self._get_pool()
        row = await pool.fetchrow("SELECT value, sealed FROM kv WHERE key = $1", key)
        return _open(self.cipher, row, "kv", "value") if row else None

    async def kv_set(self, key: str, value: str) -> None:
        stored, sealed = _kv_stored(self.cipher, key, value)
        pool = await self._get_pool()
        await pool.execute(
            "INSERT INTO kv (key, value, sealed, updated_at) VALUES ($1, $2, $3, $4)"
            " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value,"
            " sealed = EXCLUDED.sealed, updated_at = EXCLUDED.updated_at",
            key,
            stored,
            sealed,
            now(),
        )

    async def kv_claim(self, key: str, value: str) -> bool:
        stored, sealed = _kv_stored(self.cipher, key, value)
        pool = await self._get_pool()
        status = await pool.execute(
            "INSERT INTO kv (key, value, sealed, updated_at) VALUES ($1, $2, $3, $4)"
            " ON CONFLICT (key) DO NOTHING",
            key,
            stored,
            sealed,
            now(),
        )
        return status == "INSERT 0 1"

    async def kv_delete(self, key: str) -> None:
        pool = await self._get_pool()
        await pool.execute("DELETE FROM kv WHERE key = $1", key)

    async def kv_swap(self, key: str, expected: str | None, value: str) -> bool:
        if expected is None:
            return await self.kv_claim(key, value)
        stored, sealed = _kv_stored(self.cipher, key, value)
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            # A sealed value reads differently each time it is sealed, so compare the text.
            row = await connection.fetchrow(
                "SELECT value, sealed FROM kv WHERE key = $1 FOR UPDATE", key
            )
            if row is None or _open(self.cipher, row, "kv", "value") != expected:
                return False
            await connection.execute(
                "UPDATE kv SET value = $1, sealed = $2, updated_at = $3 WHERE key = $4",
                stored,
                sealed,
                now(),
                key,
            )
        return True

    async def hit_rate_limit(self, key: str, limit: int, window_seconds: int) -> bool:
        current = time.time()
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            await connection.execute("DELETE FROM rate_limits WHERE reset_at <= $1", current)
            hits = await connection.fetchval(
                "INSERT INTO rate_limits (key, hits, reset_at) VALUES ($1, 1, $2)"
                " ON CONFLICT (key) DO UPDATE SET hits = rate_limits.hits + 1 RETURNING hits",
                key,
                current + window_seconds,
            )
        return hits <= limit

    async def create_owner_token(self, token_id: str, name: str, token_hash: str) -> OwnerToken:
        pool = await self._get_pool()
        row = await pool.fetchrow(
            "INSERT INTO owner_tokens (id, name, token_hash, created_at)"
            " VALUES ($1, $2, $3, $4) RETURNING *",
            token_id,
            name,
            token_hash,
            now(),
        )
        return _owner_token(row)

    async def owner_token_by_hash(self, token_hash: str) -> OwnerToken | None:
        pool = await self._get_pool()
        row = await pool.fetchrow(
            "SELECT * FROM owner_tokens WHERE token_hash = $1 AND revoked_at IS NULL", token_hash
        )
        return _owner_token(row) if row else None

    async def list_owner_tokens(self) -> list[OwnerToken]:
        pool = await self._get_pool()
        rows = await pool.fetch("SELECT * FROM owner_tokens ORDER BY created_at")
        return [_owner_token(row) for row in rows]

    async def revoke_owner_token(self, token_id: str) -> bool:
        pool = await self._get_pool()
        status = await pool.execute(
            "UPDATE owner_tokens SET revoked_at = $1 WHERE id = $2 AND revoked_at IS NULL",
            now(),
            token_id,
        )
        return status == "UPDATE 1"

    async def touch_owner_token(self, token_id: str, previous: str | None) -> None:
        pool = await self._get_pool()
        await pool.execute(
            "UPDATE owner_tokens SET last_used_at = $1"
            " WHERE id = $2 AND revoked_at IS NULL AND last_used_at IS NOT DISTINCT FROM $3",
            now(),
            token_id,
            previous,
        )

    async def create_agent(
        self,
        agent_id: str,
        name: str,
        token_hash: str,
        scopes: list[str],
        strengths: list[str],
        kind: str = MCP_AGENT,
        card: CardRecord | None = None,
    ) -> Agent:
        fields = _card_fields(card)
        columns = "".join(f", {column}" for column in fields)
        values = ", ".join(f"${n}" for n in range(1, 8 + len(fields)))
        pool = await self._get_pool()
        row = await pool.fetchrow(
            "INSERT INTO agents (id, name, token_hash, scopes, strengths, created_at, kind"
            f"{columns}) VALUES ({values}) RETURNING *",
            agent_id,
            name,
            token_hash,
            " ".join(scopes),
            json.dumps(strengths),
            now(),
            kind,
            *fields.values(),
        )
        return _agent(row)

    async def agent(self, agent_id: str) -> Agent | None:
        pool = await self._get_pool()
        row = await pool.fetchrow("SELECT * FROM agents WHERE id = $1", agent_id)
        return _agent(row) if row else None

    async def agent_by_token_hash(self, token_hash: str) -> Agent | None:
        pool = await self._get_pool()
        row = await pool.fetchrow("SELECT * FROM agents WHERE token_hash = $1", token_hash)
        return _agent(row) if row else None

    async def list_agents(self) -> list[Agent]:
        pool = await self._get_pool()
        return [_agent(row) for row in await pool.fetch("SELECT * FROM agents ORDER BY created_at")]

    async def update_agent_strengths(self, agent_id: str, strengths: list[str]) -> bool:
        pool = await self._get_pool()
        status = await pool.execute(
            "UPDATE agents SET strengths = $1 WHERE id = $2", json.dumps(strengths), agent_id
        )
        return status == "UPDATE 1"

    async def set_agent_role(self, agent_id: str, role: str | None) -> bool:
        pool = await self._get_pool()
        status = await pool.execute("UPDATE agents SET role = $1 WHERE id = $2", role, agent_id)
        return status == "UPDATE 1"

    async def update_agent(self, agent_id: str, changes: dict[str, Any]) -> bool:
        columns = _agent_changes(changes)
        if not columns:
            return await self.agent(agent_id) is not None
        sets = ", ".join(f"{column} = ${n}" for n, column in enumerate(columns, start=1))
        pool = await self._get_pool()
        status = await pool.execute(
            f"UPDATE agents SET {sets} WHERE id = ${len(columns) + 1}",
            *columns.values(),
            agent_id,
        )
        return status == "UPDATE 1"

    async def revoke_agent(self, agent_id: str) -> bool:
        pool = await self._get_pool()
        status = await pool.execute(
            "UPDATE agents SET revoked_at = $1 WHERE id = $2 AND revoked_at IS NULL",
            now(),
            agent_id,
        )
        return status == "UPDATE 1"

    async def touch_agent(
        self, agent_id: str, read_cursor: int | None = None, wrote: bool = False
    ) -> None:
        stamp = now()
        pool = await self._get_pool()
        await pool.execute(
            "UPDATE agents SET last_seen_at = $1,"
            " last_read_cursor = GREATEST(last_read_cursor, COALESCE($2::bigint, 0)),"
            " last_write_at = CASE WHEN $3 THEN $1 ELSE last_write_at END"
            " WHERE id = $4",
            stamp,
            read_cursor,
            wrote,
            agent_id,
        )

    async def set_pending(self, agent_id: str, cursor: int | None) -> None:
        pool = await self._get_pool()
        await pool.execute(
            "UPDATE agents SET pending_cursor = $1, pending_at = $2 WHERE id = $3",
            cursor,
            now() if cursor is not None else None,
            agent_id,
        )

    async def promote_pending(
        self,
        agent_id: str,
        upto: int | None = None,
        sent_before: str | None = None,
        pending: int | None = None,
    ) -> None:
        pool = await self._get_pool()
        await pool.execute(
            "UPDATE agents SET last_read_cursor = GREATEST(last_read_cursor,"
            " LEAST(pending_cursor, COALESCE($1::bigint, pending_cursor))),"
            " pending_cursor = NULL, pending_at = NULL"
            " WHERE id = $2 AND pending_cursor IS NOT NULL"
            " AND ($3::text IS NULL OR pending_at < $3)"
            " AND ($4::bigint IS NULL OR pending_cursor = $4)",
            upto,
            agent_id,
            sent_before,
            pending,
        )

    async def append_event(self, type: str, source: str, payload: dict[str, Any]) -> int:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            return await self._insert_event(connection, type, source, payload)

    async def add_note(
        self, source: str, text: str, kind: str = "note", held: bool = False
    ) -> tuple[int, Fact]:
        fact = Fact(uuid.uuid4().hex, kind, text, source, now(), health_category(text), held=held)
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            cursor = await self._insert_event(
                connection, HELD_NOTE if held else "note", source, {"text": text, "fact": fact.id}
            )
            await connection.execute(
                "INSERT INTO facts (id, kind, text, source, source_event_cursors, updated_at,"
                " category, sealed, held) VALUES ($1, $6, $2, $3, $4, $5, $7, $8, $9)",
                fact.id,
                self.cipher.seal(text),
                source,
                json.dumps([cursor]),
                fact.updated_at,
                kind,
                health_category(text),
                _mask(self.cipher, "facts"),
                int(held),
            )
        return cursor, fact

    async def accept_fact(self, fact_id: str) -> Fact | None:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT * FROM facts WHERE id = $1 AND NOT deleted AND held = 1 FOR UPDATE",
                fact_id,
            )
            if row is None:
                return None
            fact = _fact(row, self.cipher)
            await connection.execute(
                "DELETE FROM events WHERE cursor = ANY($1::bigint[]) AND type = $2",
                [int(c) for c in json.loads(row["source_event_cursors"])],
                HELD_NOTE,
            )
            cursor = await self._insert_event(
                connection, "note", fact.source, {"text": fact.text, "fact": fact_id}
            )
            done = await connection.fetchrow(
                "UPDATE facts SET held = 0, source_event_cursors = $1, updated_at = $2"
                " WHERE id = $3 RETURNING *",
                json.dumps([cursor]),
                now(),
                fact_id,
            )
        return _fact(done, self.cipher)

    async def profile(self) -> dict[str, str]:
        pool = await self._get_pool()
        rows = await pool.fetch("SELECT key, value, sealed FROM profile ORDER BY key")
        return {row["key"]: _open(self.cipher, row, "profile", "value") for row in rows}

    async def replace_profile(self, profile: dict[str, str]) -> None:
        stamp = now()
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            await connection.execute("LOCK TABLE profile IN EXCLUSIVE MODE")
            await connection.execute("DELETE FROM profile")
            await connection.executemany(
                "INSERT INTO profile (key, value, sealed, updated_at) VALUES ($1, $2, $3, $4)",
                [
                    (key, self.cipher.seal(value), _mask(self.cipher, "profile"), stamp)
                    for key, value in profile.items()
                ],
            )

    async def live_facts(
        self, limit: int, after: tuple[str, str] | None = None, held: bool = False
    ) -> list[Fact]:
        stamp, last_id = after or ("", "")
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM facts WHERE NOT deleted AND held = $4"
            " AND ($1 = '' OR updated_at < $1 OR (updated_at = $1 AND id > $2))"
            " ORDER BY updated_at DESC, id LIMIT $3",
            stamp,
            last_id,
            limit,
            int(held),
        )
        return [_fact(row, self.cipher) for row in rows]

    async def matching_facts(self, words: Sequence[str], limit: int) -> list[Fact]:
        if not words:
            return []
        pool = await self._get_pool()
        if self.cipher.can_read_sealed:
            # Sealed text can't be matched in SQL, so it is opened and matched here, as in
            # _sealed_word_search.
            needles = [word.casefold() for word in words]
            found: list[Fact] = []
            for row in await pool.fetch(
                "SELECT * FROM facts WHERE NOT deleted AND held = 0 ORDER BY updated_at DESC, id"
            ):
                try:
                    fact = _fact(row, self.cipher)
                except Unreadable:
                    continue
                if any(needle in fact.text.casefold() for needle in needles):
                    found.append(fact)
                    if len(found) == limit:
                        break
            return found
        # No key at all: only plain text can match. LIKE's default escape is the backslash.
        rows = await pool.fetch(
            "SELECT * FROM facts WHERE NOT deleted AND held = 0 AND sealed & 1 = 0"
            " AND text ILIKE ANY($1::text[]) ORDER BY updated_at DESC, id LIMIT $2",
            [like_pattern(word) for word in words],
            limit,
        )
        return [_fact(row, self.cipher) for row in rows]

    async def fact(self, fact_id: str) -> Fact | None:
        pool = await self._get_pool()
        row = await pool.fetchrow("SELECT * FROM facts WHERE id = $1 AND NOT deleted", fact_id)
        return _fact(row, self.cipher) if row else None

    async def fact_by_cursor(self, cursor: int) -> Fact | None:
        pool = await self._get_pool()
        row = await pool.fetchrow(
            "SELECT * FROM facts WHERE source_event_cursors::jsonb @> to_jsonb($1::bigint)"
            " AND NOT deleted AND held = 0",
            cursor,
        )
        return _fact(row, self.cipher) if row else None

    @staticmethod
    async def _fact_cursors(connection: Any, fact_id: str) -> tuple[list[int], bool] | None:
        """The fact's note cursors, and whether it is held."""
        row = await connection.fetchrow(
            "SELECT source_event_cursors, held FROM facts WHERE id = $1 AND NOT deleted FOR UPDATE",
            fact_id,
        )
        if row is None:
            return None
        return [int(c) for c in json.loads(row["source_event_cursors"])], bool(row["held"])

    async def set_fact_privacy(
        self, fact_id: str, category: str | None, shared: bool
    ) -> Fact | None:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "UPDATE facts SET category = $1, shared = $2 WHERE id = $3 AND NOT deleted"
                " RETURNING *",
                category or NOT_SENSITIVE,
                int(shared),
                fact_id,
            )
            if row is not None and withheld(category, shared) and self.embedder is not None:
                await self._drop_embeddings(connection, "fact", [fact_id])
        return _fact(row, self.cipher) if row else None

    async def update_fact(self, fact_id: str, text: str, source: str) -> Fact | None:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            found = await self._fact_cursors(connection, fact_id)
            if found is None:
                return None
            cursors, held = found
            await connection.execute(
                "DELETE FROM events WHERE cursor = ANY($1::bigint[]) AND type IN ('note', $2)",
                cursors,
                HELD_NOTE,
            )
            # A held fact stays held, whoever edits it, until the owner accepts it.
            note = await self._insert_event(
                connection,
                HELD_NOTE if held else "note",
                source,
                {"text": text, "fact": fact_id, "replaces": cursors},
            )
            # The old wording's vector would still be found until the next search re-embeds it.
            await self._drop_embeddings(connection, "fact", [fact_id])
            row = await connection.fetchrow(
                "UPDATE facts SET text = $1, source = $5, source_event_cursors = $2,"
                " updated_at = $3, category = COALESCE(category, $6), sealed = $7"
                " WHERE id = $4 RETURNING *",
                self.cipher.seal(text),
                json.dumps([note]),
                now(),
                fact_id,
                source,
                health_category(text),
                _mask(self.cipher, "facts"),
            )
        return _fact(row, self.cipher)

    async def delete_fact(self, fact_id: str, source: str) -> bool:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            found = await self._fact_cursors(connection, fact_id)
            if found is None:
                return False
            cursors, held = found
            await connection.execute(
                "UPDATE facts SET deleted = TRUE, text = '', sealed = 0, updated_at = $1"
                " WHERE id = $2",
                now(),
                fact_id,
            )
            await self._drop_embeddings(connection, "fact", [fact_id])
            await connection.execute(
                "DELETE FROM events WHERE cursor = ANY($1::bigint[]) AND type IN ('note', $2)",
                cursors,
                HELD_NOTE,
            )
            if not held:  # no agent ever read a held fact, so none needs telling it's gone
                await self._insert_event(connection, "note", source, {"forgets": fact_id})
        return True

    async def facts(self, kind: str, limit: int) -> list[Fact]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM facts WHERE kind = $1 AND NOT deleted AND held = 0"
            " ORDER BY updated_at DESC LIMIT $2",
            kind,
            limit,
        )
        return [_fact(row, self.cipher) for row in rows]

    async def feed_after(self, cursor: int, exclude_source: str, limit: int) -> list[FeedItem]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            f"{FEED_SELECT} WHERE e.cursor > $1 AND e.type IN ('conversation', 'note')"
            " AND e.source != $2 ORDER BY e.cursor LIMIT $3",
            cursor,
            exclude_source,
            limit,
        )
        return [_feed_item(row, self.cipher) for row in rows]

    async def reseal(self) -> int:
        pool = await self._get_pool()
        changed = 0
        for table, key, columns, where in SEALED_COLUMNS:
            async with pool.acquire() as connection, connection.transaction():
                await connection.execute(f"LOCK TABLE {table} IN EXCLUSIVE MODE")
                rows = await connection.fetch(
                    f"SELECT {key}, {', '.join(columns)}, sealed FROM {table}"
                    + (f" WHERE {where}" if where else "")
                )
                for row in rows:
                    update = _resealed(self.cipher, table, row, columns)
                    if update is None:
                        continue
                    values, sealed = update
                    sets = ", ".join(f"{c} = ${n}" for n, c in enumerate(columns, 1))
                    await connection.execute(
                        f"UPDATE {table} SET {sets}, sealed = ${len(columns) + 1}"
                        f" WHERE {key} = ${len(columns) + 2}",
                        *values,
                        sealed,
                        row[key],
                    )
                    changed += 1
        return changed

    async def compact(self) -> None:
        """Rewrite each sealed table into new files, so the row versions a reseal replaced
        (still holding the old text until vacuumed) are gone from the database's files, then
        ask for a checkpoint so the write-ahead log can move past them."""
        pool = await self._get_pool()
        for table, *_ in SEALED_COLUMNS:
            await pool.execute(f"VACUUM (FULL, ANALYZE) {table}")
        try:
            await pool.execute("CHECKPOINT")
        except asyncpg.PostgresError as error:  # it needs superuser or pg_checkpoint
            log.warning("CHECKPOINT after sealing didn't run: %s", error)

    async def _sealed_word_search(self, query: str, limit: int) -> list[FeedItem]:
        """Sealed text can't be matched in SQL, so it is opened and matched here. That reads
        every row, which is fine for one person's memory."""
        needle = query.casefold()

        def has(row: Any, table: str, column: str) -> bool:
            try:
                value = _open(self.cipher, row, table, column)
            except Unreadable:
                return False
            return value is not None and needle in value.casefold()

        pool = await self._get_pool()
        facts = await pool.fetch(
            "SELECT text, sealed, source_event_cursors FROM facts WHERE NOT deleted AND held = 0"
        )
        cursors = {
            int(cursor)
            for row in facts
            if has(row, "facts", "text")
            for cursor in json.loads(row["source_event_cursors"])
        }
        conversations = await pool.fetch(
            "SELECT event_cursor, prompt, response, sealed FROM conversations"
        )
        cursors |= {
            row["event_cursor"]
            for row in conversations
            if has(row, "conversations", "prompt") or has(row, "conversations", "response")
        }
        rows = await pool.fetch(
            f"{FEED_SELECT} WHERE e.cursor = ANY($1::bigint[])"
            " AND e.type IN ('conversation', 'note') ORDER BY e.cursor DESC LIMIT $2",
            sorted(cursors),
            limit,
        )
        chunks = await pool.fetch(
            "SELECT v.path, v.text, v.sealed, f.updated_at FROM vault_chunks v"
            " JOIN vault_files f ON f.path = v.path"
            " ORDER BY f.updated_at DESC, v.path, v.position"
        )
        vault = [row for row in chunks if has(row, "vault_chunks", "text")][:limit]
        return interleave(
            [_feed_item(row, self.cipher) for row in rows],
            [_vault_item(row, self.cipher) for row in vault],
            limit=limit,
        )

    async def _word_search(self, query: str, limit: int) -> list[FeedItem]:
        # With any key that opens sealed text, current or old, match the opened text.
        if self.cipher.can_read_sealed:
            return await self._sealed_word_search(query, limit)
        # No key at all: only plain text can match; sealed text stays unreadable.
        pool = await self._get_pool()
        rows = await pool.fetch(
            f"{FEED_SELECT} WHERE (e.type = 'note' AND e.cursor IN ("
            "  SELECT value::bigint FROM facts,"
            "  jsonb_array_elements_text(facts.source_event_cursors::jsonb) AS value"
            "  WHERE NOT facts.deleted AND facts.held = 0 AND facts.sealed & 1 = 0"
            "  AND facts.text ILIKE $1 ESCAPE '\\'))"
            " OR (e.type = 'conversation' AND c.sealed = 0"
            "  AND (c.prompt ILIKE $1 ESCAPE '\\' OR c.response ILIKE $1 ESCAPE '\\'))"
            " ORDER BY e.cursor DESC LIMIT $2",
            like_pattern(query),
            limit,
        )
        vault = await pool.fetch(
            "SELECT v.path, v.text, v.sealed, f.updated_at FROM vault_chunks v"
            " JOIN vault_files f ON f.path = v.path"
            " WHERE v.sealed & 1 = 0 AND v.text ILIKE $1 ESCAPE '\\'"
            " ORDER BY f.updated_at DESC, v.path, v.position LIMIT $2",
            like_pattern(query),
            limit,
        )
        return interleave(
            [_feed_item(row, self.cipher) for row in rows],
            [_vault_item(row, self.cipher) for row in vault],
            limit=limit,
        )

    async def search_memory(self, query: str, limit: int) -> list[FeedItem]:
        words = await self._word_search(query, limit)
        await self._get_pool()
        if not self._vectors:
            return words
        try:
            async with asyncio.timeout(MEANING_SECONDS):
                meaning = await self._meaning_search(query, limit)
        except MEANING_FAILURES as error:
            log.warning("meaning search failed, using word matches: %s", error)
            return words
        return interleave(words, meaning, limit=limit)

    async def related_facts(self, query: str, limit: int) -> list[Fact] | None:
        await self._get_pool()
        if not self._vectors:
            return None
        try:
            async with asyncio.timeout(MEANING_SECONDS):
                hits = await self._nearest(query, ["fact"], limit)
        except MEANING_FAILURES as error:
            log.warning("meaning search failed, using word overlap: %s", error)
            return None
        pool = await self._get_pool()
        ids = [ref for _, ref in hits]
        rows = await pool.fetch(
            "SELECT * FROM facts WHERE id = ANY($1::text[]) AND NOT deleted AND held = 0", ids
        )
        by_id = {row["id"]: _fact(row, self.cipher) for row in rows}
        return [by_id[ref] for ref in ids if ref in by_id]

    async def vault_files(self) -> list[VaultFile]:
        pool = await self._get_pool()
        rows = await pool.fetch("SELECT * FROM vault_files ORDER BY path")
        return [VaultFile(row["path"], row["sha256"], row["updated_at"]) for row in rows]

    async def put_vault_file(self, path: str, sha256: str, chunks: list[str]) -> None:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            # Locked, so a vector being written for these chunks finishes before it's dropped.
            old = await connection.fetch(
                "SELECT id FROM vault_chunks WHERE path = $1 FOR UPDATE", path
            )
            await self._drop_embeddings(connection, "vault", [str(row["id"]) for row in old])
            await connection.execute("DELETE FROM vault_files WHERE path = $1", path)
            await connection.execute(
                "INSERT INTO vault_files (path, sha256, updated_at) VALUES ($1, $2, $3)",
                path,
                sha256,
                now(),
            )
            await connection.executemany(
                "INSERT INTO vault_chunks (path, position, text, sealed) VALUES ($1, $2, $3, $4)",
                [
                    (path, n, self.cipher.seal(text), _mask(self.cipher, "vault_chunks"))
                    for n, text in enumerate(chunks)
                ],
            )

    async def remove_vault_files(self, paths: Sequence[str]) -> int:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            old = await connection.fetch(
                "SELECT id FROM vault_chunks WHERE path = ANY($1::text[]) FOR UPDATE", list(paths)
            )
            await self._drop_embeddings(connection, "vault", [str(row["id"]) for row in old])
            status = await connection.execute(
                "DELETE FROM vault_files WHERE path = ANY($1::text[])", list(paths)
            )
        return int(status.split()[-1])

    async def set_agent_limit(self, agent_id: str, until: str | None, reason: str | None) -> bool:
        pool = await self._get_pool()
        status = await pool.execute(
            "UPDATE agents SET limited_until = $1, limited_reason = $2 WHERE id = $3",
            until,
            reason if until else None,
            agent_id,
        )
        return status == "UPDATE 1"

    async def create_handoff(
        self,
        handoff_id: str,
        agent_id: str,
        task: str,
        reason: str,
        context_refs: list[str],
        status: str = "open",
        role: str | None = None,
        limits: dict[str, Any] | None = None,
    ) -> Handoff:
        limits = limits or {}
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "INSERT INTO handoffs (id, agent_id, task, context_refs, reason, sealed, status,"
                " created_at, role, limits, deadline)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) RETURNING *",
                handoff_id,
                agent_id,
                self.cipher.seal(task),
                json.dumps(context_refs),
                self.cipher.seal(reason),
                _mask(self.cipher, "handoffs", "task", "reason"),
                status,
                now(),
                role,
                json.dumps(limits),
                deadline_for(limits) if status == "open" else None,
            )
            await self._insert_event(
                connection,
                "handoff_created",
                "orin",
                {"handoff_id": handoff_id, "to": agent_id, "status": status},
            )
        return _handoff(row, self.cipher)

    async def handoff(self, handoff_id: str) -> Handoff | None:
        pool = await self._get_pool()
        row = await pool.fetchrow("SELECT * FROM handoffs WHERE id = $1", handoff_id)
        return _handoff(row, self.cipher) if row else None

    async def list_handoffs(
        self,
        statuses: Sequence[str] | None,
        limit: int,
        oldest_first: bool = False,
        offset: int = 0,
    ) -> list[Handoff]:
        pool = await self._get_pool()
        order = "created_at, id" if oldest_first else "created_at DESC, id"
        rows = await pool.fetch(
            "SELECT * FROM handoffs WHERE ($1::text[] IS NULL OR status = ANY($1::text[]))"
            f" ORDER BY {order} LIMIT $2 OFFSET $3",
            list(statuses) if statuses is not None else None,
            limit,
            offset,
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def _change_unfinished(
        self,
        handoff_id: str,
        set_sql: str | Callable[[Handoff], tuple[str, tuple[Any, ...]]],
        params: tuple[Any, ...],
        event: dict[str, Any],
        statuses: Sequence[str] = UNFINISHED_HANDOFF,
        expect_agent: str | None = None,
        expect_assignment: int | None = None,
        also: Callable[[Handoff], tuple[str, str, dict[str, Any]] | None] | None = None,
    ) -> Handoff | None:
        """Apply `set_sql` ($1… are `params`) to the handoff if it is in `statuses` (and with
        `expect_agent`, if given), and log `event` with its previous agent, plus the event
        `also` gives for the handoff as it was."""
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT * FROM handoffs WHERE id = $1 AND status = ANY($2::text[])"
                " AND ($3::text IS NULL OR agent_id = $3)"
                " AND ($4::int IS NULL OR assignment = $4) FOR UPDATE",
                handoff_id,
                list(statuses),
                expect_agent,
                expect_assignment,
            )
            if row is None:
                return None
            before = _handoff(row, self.cipher)
            if callable(set_sql):
                set_sql, params = set_sql(before)
            after = await connection.fetchrow(
                f"UPDATE handoffs SET {set_sql} WHERE id = ${len(params) + 1} RETURNING *",
                *params,
                handoff_id,
            )
            await self._insert_event(
                connection,
                event.pop("type"),
                "orin",
                {"handoff_id": handoff_id, "from": before.agent_id, **event},
            )
            if also is not None and (extra := also(before)) is not None:
                await self._insert_event(connection, *extra)
        return _handoff(after, self.cipher)

    async def assign_handoff(
        self,
        handoff_id: str,
        agent_id: str | None,
        reason: str,
        expect_statuses: Sequence[str] = UNFINISHED_HANDOFF,
        expect_agent: str | None = None,
        expect_assignment: int | None = None,
        timed_out: bool = False,
        adopt: tuple[str, dict[str, Any]] | None = None,
    ) -> Handoff | None:
        counted = ", timeouts = timeouts + 1" if timed_out else ""

        def change(before: Handoff) -> tuple[str, tuple[Any, ...]]:
            if agent_id is None:
                return (
                    f"status = $1, picked_up_at = NULL, deadline = NULL, approval = NULL{counted}",
                    (WAITING,),
                )
            # A plan was approved for the last agent; the next one sends its own.
            if adopt is not None and before.role is None:
                role, limits = adopt
                return (
                    f"agent_id = $1, status = 'open', picked_up_at = NULL, deadline = $2,"
                    f" approval = NULL, role = $3, limits = $4,"
                    f" assignment = assignment + 1{counted}",
                    (agent_id, deadline_for(limits), role, json.dumps(limits)),
                )
            return (
                f"agent_id = $1, status = 'open', picked_up_at = NULL, deadline = $2,"
                f" approval = NULL, assignment = assignment + 1{counted}",
                (agent_id, deadline_for(before.limits)),
            )

        event = {"type": "handoff_assigned", "to": agent_id, "reason": reason}
        return await self._change_unfinished(
            handoff_id,
            change,
            (),
            event,
            expect_statuses,
            expect_agent,
            expect_assignment,
            also=moved_event(agent_id, reason, timed_out),
        )

    async def take_back_handoff(
        self,
        handoff_id: str,
        status: str,
        reason: str,
        expect_assignment: int,
        statuses: Sequence[str] = ACTIVE_HANDOFF,
    ) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id,
            "status = $1, done_at = $2, deadline = NULL, assignment = assignment + 1",
            (status, now()),
            {"type": "handoff_taken_back", "status": status, "reason": reason},
            statuses,
            expect_assignment=expect_assignment,
        )

    async def rate_handoff(self, handoff_id: str, rating: str, note: str | None) -> Handoff | None:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "UPDATE handoffs SET rating = $1, rating_note = $2, rated_at = $3,"
                f" {_set_bits(self.cipher, 'handoffs', 'rating_note')}"
                " WHERE id = $4 AND status = ANY($5::text[]) RETURNING *",
                rating,
                self.cipher.seal(note) if note else None,
                now(),
                handoff_id,
                list(RATEABLE),
            )
            if row is None:
                return None
            await self._insert_event(
                connection,
                "handoff_rated",
                "owner",
                {"handoff_id": handoff_id, "agent": row["agent_id"], "rating": rating},
            )
        return _handoff(row, self.cipher)

    async def agent_handoffs(self, agent_id: str, since: str) -> list[Handoff]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM handoffs WHERE agent_id = $1 AND created_at >= $2 ORDER BY created_at",
            agent_id,
            since,
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def events_since(self, types: Sequence[str], since: str) -> list[LoggedEvent]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM events WHERE type = ANY($1::text[]) AND created_at >= $2"
            " ORDER BY cursor LIMIT 10000",
            list(types),
            since,
        )
        return [_logged(row, self.cipher) for row in rows]

    async def events_page(
        self, source: str, also_types: Sequence[str], before: int | None, limit: int
    ) -> list[LoggedEvent]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM events WHERE (source = $1 OR type = ANY($2::text[]))"
            " AND ($3::bigint IS NULL OR cursor < $3) ORDER BY cursor DESC LIMIT $4",
            source,
            list(also_types),
            before,
            limit,
        )
        return [_logged(row, self.cipher) for row in rows]

    async def start_remote(
        self,
        handoff_id: str,
        agent_id: str,
        assignment: int,
        task_id: str,
        context_id: str | None,
        remote: dict[str, Any],
    ) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id,
            "status = 'picked_up', picked_up_at = $1, remote_task_id = $2,"
            " remote_context_id = $3, remote = $4, remote_open = 1,"
            f" {_set_bits(self.cipher, 'handoffs', 'remote')}",
            (now(), task_id, context_id, self.cipher.seal(json.dumps(remote))),
            {"type": "handoff_sent", "to": agent_id},
            ("open",),
            expect_agent=agent_id,
            expect_assignment=assignment,
        )

    async def save_remote(self, handoff_id: str, remote: dict[str, Any], still_open: bool) -> None:
        pool = await self._get_pool()
        await pool.execute(
            "UPDATE handoffs SET remote = $1, remote_open = $2,"
            f" {_set_bits(self.cipher, 'handoffs', 'remote')} WHERE id = $3",
            self.cipher.seal(json.dumps(remote)),
            int(still_open),
            handoff_id,
        )

    async def open_remote_handoffs(self, limit: int) -> list[Handoff]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM handoffs WHERE remote_open = 1 ORDER BY created_at LIMIT $1", limit
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def hold_for_input(
        self, handoff_id: str, assignment: int, remote: dict[str, Any]
    ) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id,
            "status = $1, remote = $2, deadline = NULL,"
            f" {_set_bits(self.cipher, 'handoffs', 'remote')}",
            (AWAITING_INPUT, self.cipher.seal(json.dumps(remote))),
            {"type": "handoff_held", "reason": "waiting for the owner's answer"},
            ("picked_up",),
            expect_assignment=assignment,
        )

    async def resume_remote(
        self, handoff_id: str, assignment: int, remote: dict[str, Any]
    ) -> Handoff | None:
        def change(before: Handoff) -> tuple[str, tuple[Any, ...]]:
            return (
                "status = 'picked_up', remote = $1, deadline = $2,"
                f" {_set_bits(self.cipher, 'handoffs', 'remote')}",
                (self.cipher.seal(json.dumps(remote)), deadline_for(before.limits)),
            )

        return await self._change_unfinished(
            handoff_id,
            change,
            (),
            {"type": "handoff_resumed"},
            (AWAITING_INPUT,),
            expect_assignment=assignment,
        )

    async def cancel_handoff(self, handoff_id: str) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id,
            "status = 'cancelled', done_at = $1",
            (now(),),
            {"type": "handoff_cancelled"},
        )

    async def hold_for_approval(
        self, agent_id: str, handoff_id: str, assignment: int, approval: dict[str, Any]
    ) -> Handoff | None:
        return await self._change_unfinished(
            handoff_id,
            "status = $1, approval = $2, deadline = NULL,"
            f" {_set_bits(self.cipher, 'handoffs', 'approval')}",
            (AWAITING_APPROVAL, self.cipher.seal(json.dumps(approval))),
            {"type": "handoff_held", "reason": "waiting for the owner's approval"},
            ACTIVE_HANDOFF,
            expect_agent=agent_id,
            expect_assignment=assignment,
        )

    async def decide_approval(
        self, handoff_id: str, approval: dict[str, Any], expect_assignment: int
    ) -> Handoff | None:
        def change(before: Handoff) -> tuple[str, tuple[Any, ...]]:
            return (
                "status = 'picked_up', approval = $1, deadline = $2,"
                f" {_set_bits(self.cipher, 'handoffs', 'approval')}",
                (self.cipher.seal(json.dumps(approval)), deadline_for(before.limits)),
            )

        return await self._change_unfinished(
            handoff_id,
            change,
            (),
            {"type": "handoff_decided", "decision": approval.get("state")},
            (AWAITING_APPROVAL,),
            expect_assignment=expect_assignment,
        )

    async def overdue_handoffs(self, at: str, limit: int) -> list[Handoff]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM handoffs WHERE status = ANY($1::text[]) AND deadline IS NOT NULL"
            " AND deadline < $2 ORDER BY deadline LIMIT $3",
            list(ACTIVE_HANDOFF),
            at,
            limit,
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def add_handoff_progress(
        self,
        agent_id: str,
        handoff_id: str,
        note: str,
        assignment: int | None = None,
        cost_usd: float = 0.0,
    ) -> int | None:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT 1 FROM handoffs WHERE id = $1 AND agent_id = $2"
                " AND status = ANY($3::text[]) AND ($4::int IS NULL OR assignment = $4) FOR UPDATE",
                handoff_id,
                agent_id,
                list(ACTIVE_HANDOFF),
                assignment,
            )
            if row is None:
                return None
            created_at = now()
            cursor = await self._insert_event(
                connection,
                "handoff_progress",
                agent_id,
                {"handoff_id": handoff_id, "note": note},
                created_at,
            )
            await connection.execute(
                "INSERT INTO handoff_progress"
                " (event_cursor, handoff_id, agent_id, note, sealed, created_at, cost_usd)"
                " VALUES ($1, $2, $3, $4, $5, $6, $7)",
                cursor,
                handoff_id,
                agent_id,
                self.cipher.seal(note),
                _mask(self.cipher, "handoff_progress"),
                created_at,
                cost_usd,
            )
            await connection.execute(
                "UPDATE handoffs SET steps = steps + 1, cost_usd = cost_usd + $1 WHERE id = $2",
                cost_usd,
                handoff_id,
            )
        return cursor

    async def agent_spend(self, agent_id: str, since: str) -> float:
        pool = await self._get_pool()
        spent = await pool.fetchval(
            "SELECT (SELECT COALESCE(SUM(cost_usd), 0) FROM handoff_progress"
            " WHERE agent_id = $1 AND created_at >= $2) + (SELECT COALESCE(SUM(cost_usd), 0)"
            " FROM conversations WHERE source = $1 AND created_at >= $2)",
            agent_id,
            since,
        )
        return float(spent)

    async def charge_conversation(self, conversation_id: str, cost_usd: float) -> None:
        pool = await self._get_pool()
        await pool.execute(
            "UPDATE conversations SET cost_usd = $1 WHERE id = $2", cost_usd, conversation_id
        )

    async def handoff_result(self, handoff_id: str) -> str | None:
        pool = await self._get_pool()
        row = await pool.fetchrow(
            "SELECT c.response, c.sealed FROM handoffs h JOIN conversations c"
            " ON c.event_cursor = h.result_event_cursor WHERE h.id = $1",
            handoff_id,
        )
        return _open(self.cipher, row, "conversations", "response") if row else None

    async def handoff_progress(self, handoff_id: str) -> list[ProgressNote]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM handoff_progress WHERE handoff_id = $1 ORDER BY event_cursor",
            handoff_id,
        )
        return [_progress(row, self.cipher) for row in rows]

    async def active_handoffs(self, agent_id: str) -> list[Handoff]:
        return await self.handoffs_of(agent_id, ACTIVE_HANDOFF)

    async def handoffs_of(self, agent_id: str, statuses: Sequence[str]) -> list[Handoff]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM handoffs WHERE agent_id = $1 AND status = ANY($2::text[])"
            " ORDER BY created_at",
            agent_id,
            list(statuses),
        )
        return [_handoff(row, self.cipher) for row in rows]

    async def take_handoffs(self, agent_id: str) -> list[Handoff]:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            # Pickups by the same agent take turns, so an overlapping poll's snapshot starts
            # after the other pickup commits and still returns what that pickup took.
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext('orin-pickup:' || $1))", agent_id
            )
            rows = await self._pick_up(connection, agent_id)
        return [_handoff(row, self.cipher) for row in rows]

    @staticmethod
    async def _pick_up(connection: Any, agent_id: str) -> list[Any]:
        # One statement, one snapshot: the rows this call picked up plus those it already had,
        # never a handoff assigned after the pickup.
        return await connection.fetch(
            "WITH taken AS ("
            " UPDATE handoffs SET status = 'picked_up', picked_up_at = $1"
            " WHERE agent_id = $2 AND status = 'open' RETURNING *)"
            " SELECT * FROM taken UNION ALL"
            " SELECT * FROM handoffs WHERE agent_id = $2 AND status = 'picked_up'"
            " ORDER BY created_at",
            now(),
            agent_id,
        )

    async def complete_handoff(
        self,
        agent_id: str,
        handoff_id: str,
        result: str,
        assignment: int | None = None,
        outcome: dict[str, Any] | None = None,
        held: bool = False,
        statuses: Sequence[str] = ACTIVE_HANDOFF,
    ) -> Handoff | None:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT * FROM handoffs WHERE id = $1 AND agent_id = $2"
                " AND status = ANY($3::text[]) AND ($4::int IS NULL OR assignment = $4) FOR UPDATE",
                handoff_id,
                agent_id,
                list(statuses),
                assignment,
            )
            if row is None:
                return None
            handoff = _handoff(row, self.cipher)
            event_cursor = await self._insert_conversation(
                connection,
                uuid.uuid4().hex,
                handoff.task,
                result,
                handoff_route(handoff),
                [],
                agent_id,
                held,
            )
            done = await connection.fetchrow(
                "UPDATE handoffs SET status = 'done', done_at = $1, result_event_cursor = $2,"
                f" outcome = $3, deadline = NULL, {_set_bits(self.cipher, 'handoffs', 'outcome')}"
                " WHERE id = $4 RETURNING *",
                now(),
                event_cursor,
                self.cipher.seal(json.dumps(outcome)) if outcome else None,
                handoff_id,
            )
        return _handoff(done, self.cipher)


def make_store(
    database_url: str | None,
    sqlite_path: Path,
    embedder: Embedder | None = None,
    cipher: Cipher = PLAIN,
) -> Store:
    if database_url:
        return PostgresStore(database_url, embedder=embedder, cipher=cipher)
    return SQLiteStore(sqlite_path, cipher=cipher)

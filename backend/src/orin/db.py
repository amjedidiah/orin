"""Storage: the append-only event log, what is derived from it, images and connected agents.

Two backends with one interface: SQLite for local development and tests, Postgres (Neon)
when `DATABASE_URL` is set, e.g. on Vercel where there is no persistent disk. Both
prepare their schema on first use, so nothing depends on app startup hooks.
"""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import aiosqlite
import asyncpg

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
    last_seen_at TEXT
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
    done_at TEXT
);
CREATE INDEX IF NOT EXISTS handoffs_agent_status ON handoffs (agent_id, status);
"""

POSTGRES_SCHEMA = """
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
    last_seen_at TEXT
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
    done_at TEXT
);
CREATE INDEX IF NOT EXISTS handoffs_agent_status ON handoffs (agent_id, status);
"""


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


def now() -> str:
    return datetime.now(UTC).isoformat()


def _conversation(row: Any) -> Conversation:
    """`row` is an aiosqlite.Row or an asyncpg.Record; both support row["column"]."""
    return Conversation(
        id=row["id"],
        number=row["event_cursor"],
        source=row["source"],
        prompt=row["prompt"],
        response=row["response"],
        route=json.loads(row["route"]),
        steps=json.loads(row["steps"]),
        created_at=row["created_at"],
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


@dataclass(frozen=True)
class Fact:
    id: str
    kind: str
    text: str
    source: str
    updated_at: str


@dataclass(frozen=True)
class FeedItem:
    """One event an agent can read: a conversation (prompt + response) or a remembered note."""

    cursor: int
    kind: str
    source: str
    created_at: str
    body: dict[str, str]


# Handoffs an agent still has to finish.
ACTIVE_HANDOFF = ("open", "picked_up")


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
    )


def _handoff(row: Any) -> Handoff:
    return Handoff(
        id=row["id"],
        agent_id=row["agent_id"],
        task=row["task"],
        context_refs=json.loads(row["context_refs"]),
        reason=row["reason"],
        status=row["status"],
        result_event_cursor=row["result_event_cursor"],
        created_at=row["created_at"],
        picked_up_at=row["picked_up_at"],
        done_at=row["done_at"],
    )


def _fact(row: Any) -> Fact:
    return Fact(row["id"], row["kind"], row["text"], row["source"], row["updated_at"])


def _feed_item(row: Any) -> FeedItem:
    """A row of `events` left-joined to `conversations` (prompt, response may be NULL)."""
    if row["type"] == "note":
        body = {"note": json.loads(row["payload"])["text"]}
    else:
        body = {"prompt": row["prompt"] or "", "response": row["response"] or ""}
    return FeedItem(row["cursor"], row["type"], row["source"], row["created_at"], body)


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


FEED_SELECT = (
    "SELECT e.cursor, e.type, e.source, e.payload, e.created_at, c.prompt, c.response"
    " FROM events e LEFT JOIN conversations c ON c.event_cursor = e.cursor"
)


class Store(Protocol):
    async def init(self) -> None: ...

    async def save_conversation(
        self,
        conversation_id: str,
        prompt: str,
        response: str,
        route: dict[str, Any],
        steps: list[dict[str, Any]],
        source: str = "orin",
    ) -> int:
        """Append a `conversation` event and the prompt-history row derived from it."""
        ...

    async def recent_conversations(
        self, limit: int, source: str | None = None
    ) -> list[Conversation]:
        """Most recent first, optionally only those from one source."""
        ...

    async def save_image(self, name: str, data: bytes) -> None: ...

    async def load_image(self, name: str) -> bytes | None: ...

    async def hit_rate_limit(self, key: str, limit: int, window_seconds: int) -> bool:
        """Count one hit against `key`; False once it passes `limit` within the window."""
        ...

    async def create_agent(
        self, agent_id: str, name: str, token_hash: str, scopes: list[str], strengths: list[str]
    ) -> Agent: ...

    async def agent(self, agent_id: str) -> Agent | None: ...

    async def agent_by_token_hash(self, token_hash: str) -> Agent | None: ...

    async def list_agents(self) -> list[Agent]: ...

    async def revoke_agent(self, agent_id: str) -> bool:
        """True if the agent existed and wasn't already revoked."""
        ...

    async def touch_agent(
        self, agent_id: str, read_cursor: int | None = None, wrote: bool = False
    ) -> None:
        """Record a call: last seen always, the read cursor (never moves back), the write time."""
        ...

    async def append_event(self, type: str, source: str, payload: dict[str, Any]) -> int: ...

    async def add_note(self, source: str, text: str) -> int:
        """A `note` event plus the `facts` row derived from it; returns the event cursor."""
        ...

    async def profile(self) -> dict[str, str]: ...

    async def facts(self, kind: str, limit: int) -> list[Fact]:
        """Live (not deleted) facts of one kind, most recently updated first."""
        ...

    async def feed_after(self, cursor: int, exclude_source: str, limit: int) -> list[FeedItem]:
        """Conversations and notes after `cursor`, oldest first, none from `exclude_source`."""
        ...

    async def search_memory(self, query: str, limit: int) -> list[FeedItem]:
        """Notes and conversations containing `query` (case-insensitive), newest first."""
        ...

    async def create_handoff(
        self, handoff_id: str, agent_id: str, task: str, reason: str, context_refs: list[str]
    ) -> Handoff: ...

    async def active_handoffs(self, agent_id: str) -> list[Handoff]:
        """The agent's open and picked-up handoffs, oldest first."""
        ...

    async def take_handoffs(self, agent_id: str) -> list[Handoff]:
        """Mark the agent's open handoffs picked up; returns every active one."""
        ...

    async def complete_handoff(self, agent_id: str, handoff_id: str, result: str) -> Handoff | None:
        """Finish an active handoff of this agent; the result joins the prompt history."""
        ...


class SQLiteStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._ready = False

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        if not self._ready:
            await self.init()
        async with aiosqlite.connect(self.path) as db:
            await db.execute("PRAGMA foreign_keys = ON")
            yield db

    async def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path) as db:
            await db.executescript(SQLITE_SCHEMA)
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
    ) -> int:
        async with self._connect() as db:
            event_cursor = await self._insert_conversation(
                db, conversation_id, prompt, response, route, steps, source
            )
            await db.commit()
        return event_cursor

    @staticmethod
    async def _insert_event(
        db: aiosqlite.Connection,
        type: str,
        source: str,
        payload: dict[str, Any],
        created_at: str | None = None,
    ) -> int:
        cursor = await db.execute(
            "INSERT INTO events (type, source, payload, created_at) VALUES (?, ?, ?, ?)",
            (type, source, json.dumps(payload), created_at or now()),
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
    ) -> int:
        created_at = now()
        payload = {"conversation_id": conversation_id, "route": route, "steps": steps}
        event_cursor = await self._insert_event(db, "conversation", source, payload, created_at)
        await db.execute(
            "INSERT INTO conversations"
            " (id, source, prompt, response, route, steps, event_cursor, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                conversation_id,
                source,
                prompt,
                response,
                json.dumps(route),
                json.dumps(steps),
                event_cursor,
                created_at,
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
        where, params = ("WHERE source = ?", (source,)) if source is not None else ("", ())
        rows = await self._fetch(
            f"SELECT * FROM conversations {where} ORDER BY event_cursor DESC LIMIT ?",
            (*params, limit),
        )
        return [_conversation(row) for row in rows]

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

    async def create_agent(
        self, agent_id: str, name: str, token_hash: str, scopes: list[str], strengths: list[str]
    ) -> Agent:
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO agents (id, name, token_hash, scopes, strengths, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (agent_id, name, token_hash, " ".join(scopes), json.dumps(strengths), now()),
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

    async def append_event(self, type: str, source: str, payload: dict[str, Any]) -> int:
        async with self._connect() as db:
            cursor = await self._insert_event(db, type, source, payload)
            await db.commit()
        return cursor

    async def add_note(self, source: str, text: str) -> int:
        async with self._connect() as db:
            cursor = await self._insert_event(db, "note", source, {"text": text})
            await db.execute(
                "INSERT INTO facts (id, kind, text, source, source_event_cursors, updated_at)"
                " VALUES (?, 'note', ?, ?, ?, ?)",
                (uuid.uuid4().hex, text, source, json.dumps([cursor]), now()),
            )
            await db.commit()
        return cursor

    async def profile(self) -> dict[str, str]:
        rows = await self._fetch("SELECT key, value FROM profile ORDER BY key")
        return {row["key"]: row["value"] for row in rows}

    async def facts(self, kind: str, limit: int) -> list[Fact]:
        rows = await self._fetch(
            "SELECT * FROM facts WHERE kind = ? AND deleted = 0 ORDER BY updated_at DESC LIMIT ?",
            (kind, limit),
        )
        return [_fact(row) for row in rows]

    async def feed_after(self, cursor: int, exclude_source: str, limit: int) -> list[FeedItem]:
        rows = await self._fetch(
            f"{FEED_SELECT} WHERE e.cursor > ? AND e.type IN ('conversation', 'note')"
            " AND e.source != ? ORDER BY e.cursor LIMIT ?",
            (cursor, exclude_source, limit),
        )
        return [_feed_item(row) for row in rows]

    async def search_memory(self, query: str, limit: int) -> list[FeedItem]:
        pattern = like_pattern(query)
        rows = await self._fetch(
            f"{FEED_SELECT} WHERE (e.type = 'note' AND e.cursor IN ("
            "  SELECT value FROM facts, json_each(facts.source_event_cursors)"
            "  WHERE facts.deleted = 0 AND facts.text LIKE ? ESCAPE '\\'))"
            " OR (e.type = 'conversation'"
            "  AND (c.prompt LIKE ? ESCAPE '\\' OR c.response LIKE ? ESCAPE '\\'))"
            " ORDER BY e.cursor DESC LIMIT ?",
            (pattern, pattern, pattern, limit),
        )
        return [_feed_item(row) for row in rows]

    async def create_handoff(
        self, handoff_id: str, agent_id: str, task: str, reason: str, context_refs: list[str]
    ) -> Handoff:
        async with self._connect() as db:
            await db.execute(
                "INSERT INTO handoffs"
                " (id, agent_id, task, context_refs, reason, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, 'open', ?)",
                (handoff_id, agent_id, task, json.dumps(context_refs), reason, now()),
            )
            await db.commit()
        [handoff] = [
            _handoff(row)
            for row in await self._fetch("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))
        ]
        return handoff

    async def active_handoffs(self, agent_id: str) -> list[Handoff]:
        rows = await self._fetch(
            "SELECT * FROM handoffs WHERE agent_id = ? AND status IN (?, ?) ORDER BY created_at",
            (agent_id, *ACTIVE_HANDOFF),
        )
        return [_handoff(row) for row in rows]

    async def take_handoffs(self, agent_id: str) -> list[Handoff]:
        async with self._connect() as db:
            await db.execute(
                "UPDATE handoffs SET status = 'picked_up', picked_up_at = ?"
                " WHERE agent_id = ? AND status = 'open'",
                (now(), agent_id),
            )
            await db.commit()
        return await self.active_handoffs(agent_id)

    async def complete_handoff(self, agent_id: str, handoff_id: str, result: str) -> Handoff | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            # Claim it first: the guarded UPDATE takes SQLite's write lock, so a concurrent
            # completion waits, then finds the handoff already done and changes nothing.
            claimed = await db.execute(
                "UPDATE handoffs SET status = 'done', done_at = ?"
                " WHERE id = ? AND agent_id = ? AND status IN (?, ?)",
                (now(), handoff_id, agent_id, *ACTIVE_HANDOFF),
            )
            if claimed.rowcount != 1:
                await db.rollback()
                return None
            rows = list(
                await db.execute_fetchall("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))
            )
            handoff = _handoff(rows[0])
            event_cursor = await self._insert_conversation(
                db, uuid.uuid4().hex, handoff.task, result, handoff_route(handoff), [], agent_id
            )
            await db.execute(
                "UPDATE handoffs SET result_event_cursor = ? WHERE id = ?",
                (event_cursor, handoff_id),
            )
            await db.commit()
            rows = list(
                await db.execute_fetchall("SELECT * FROM handoffs WHERE id = ?", (handoff_id,))
            )
        return _handoff(rows[0])


class PostgresStore:
    def __init__(self, dsn: str, server_settings: dict[str, str] | None = None) -> None:
        self.dsn = dsn
        self.server_settings = server_settings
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
                            await connection.execute(POSTGRES_SCHEMA)
                    except BaseException:
                        # Don't leak a pool per request while the schema keeps failing.
                        await pool.close()
                        raise
                    self._pool = pool
        return self._pool

    async def init(self) -> None:
        await self._get_pool()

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
    ) -> int:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            return await self._insert_conversation(
                connection, conversation_id, prompt, response, route, steps, source
            )

    @staticmethod
    async def _insert_event(
        connection: Any,
        type: str,
        source: str,
        payload: dict[str, Any],
        created_at: str | None = None,
    ) -> int:
        cursor = await connection.fetchval(
            "INSERT INTO events (type, source, payload, created_at)"
            " VALUES ($1, $2, $3, $4) RETURNING cursor",
            type,
            source,
            json.dumps(payload),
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
    ) -> int:
        created_at = now()
        payload = {"conversation_id": conversation_id, "route": route, "steps": steps}
        event_cursor = await self._insert_event(
            connection, "conversation", source, payload, created_at
        )
        await connection.execute(
            "INSERT INTO conversations"
            " (id, source, prompt, response, route, steps, event_cursor, created_at)"
            " VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            conversation_id,
            source,
            prompt,
            response,
            json.dumps(route),
            json.dumps(steps),
            event_cursor,
            created_at,
        )
        return event_cursor

    async def recent_conversations(
        self, limit: int, source: str | None = None
    ) -> list[Conversation]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM conversations WHERE ($2::text IS NULL OR source = $2)"
            " ORDER BY event_cursor DESC LIMIT $1",
            limit,
            source,
        )
        return [_conversation(row) for row in rows]

    async def save_image(self, name: str, data: bytes) -> None:
        pool = await self._get_pool()
        await pool.execute(
            "INSERT INTO images (name, data, created_at) VALUES ($1, $2, $3)", name, data, now()
        )

    async def load_image(self, name: str) -> bytes | None:
        pool = await self._get_pool()
        data = await pool.fetchval("SELECT data FROM images WHERE name = $1", name)
        return bytes(data) if data is not None else None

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

    async def create_agent(
        self, agent_id: str, name: str, token_hash: str, scopes: list[str], strengths: list[str]
    ) -> Agent:
        pool = await self._get_pool()
        row = await pool.fetchrow(
            "INSERT INTO agents (id, name, token_hash, scopes, strengths, created_at)"
            " VALUES ($1, $2, $3, $4, $5, $6) RETURNING *",
            agent_id,
            name,
            token_hash,
            " ".join(scopes),
            json.dumps(strengths),
            now(),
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

    async def append_event(self, type: str, source: str, payload: dict[str, Any]) -> int:
        pool = await self._get_pool()
        async with pool.acquire() as connection:
            return await self._insert_event(connection, type, source, payload)

    async def add_note(self, source: str, text: str) -> int:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            cursor = await self._insert_event(connection, "note", source, {"text": text})
            await connection.execute(
                "INSERT INTO facts (id, kind, text, source, source_event_cursors, updated_at)"
                " VALUES ($1, 'note', $2, $3, $4, $5)",
                uuid.uuid4().hex,
                text,
                source,
                json.dumps([cursor]),
                now(),
            )
        return cursor

    async def profile(self) -> dict[str, str]:
        pool = await self._get_pool()
        rows = await pool.fetch("SELECT key, value FROM profile ORDER BY key")
        return {row["key"]: row["value"] for row in rows}

    async def facts(self, kind: str, limit: int) -> list[Fact]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM facts WHERE kind = $1 AND NOT deleted ORDER BY updated_at DESC LIMIT $2",
            kind,
            limit,
        )
        return [_fact(row) for row in rows]

    async def feed_after(self, cursor: int, exclude_source: str, limit: int) -> list[FeedItem]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            f"{FEED_SELECT} WHERE e.cursor > $1 AND e.type IN ('conversation', 'note')"
            " AND e.source != $2 ORDER BY e.cursor LIMIT $3",
            cursor,
            exclude_source,
            limit,
        )
        return [_feed_item(row) for row in rows]

    async def search_memory(self, query: str, limit: int) -> list[FeedItem]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            f"{FEED_SELECT} WHERE (e.type = 'note' AND e.cursor IN ("
            "  SELECT value::bigint FROM facts,"
            "  jsonb_array_elements_text(facts.source_event_cursors::jsonb) AS value"
            "  WHERE NOT facts.deleted AND facts.text ILIKE $1 ESCAPE '\\'))"
            " OR (e.type = 'conversation'"
            "  AND (c.prompt ILIKE $1 ESCAPE '\\' OR c.response ILIKE $1 ESCAPE '\\'))"
            " ORDER BY e.cursor DESC LIMIT $2",
            like_pattern(query),
            limit,
        )
        return [_feed_item(row) for row in rows]

    async def create_handoff(
        self, handoff_id: str, agent_id: str, task: str, reason: str, context_refs: list[str]
    ) -> Handoff:
        pool = await self._get_pool()
        row = await pool.fetchrow(
            "INSERT INTO handoffs"
            " (id, agent_id, task, context_refs, reason, status, created_at)"
            " VALUES ($1, $2, $3, $4, $5, 'open', $6) RETURNING *",
            handoff_id,
            agent_id,
            task,
            json.dumps(context_refs),
            reason,
            now(),
        )
        return _handoff(row)

    async def active_handoffs(self, agent_id: str) -> list[Handoff]:
        pool = await self._get_pool()
        rows = await pool.fetch(
            "SELECT * FROM handoffs WHERE agent_id = $1 AND status = ANY($2::text[])"
            " ORDER BY created_at",
            agent_id,
            list(ACTIVE_HANDOFF),
        )
        return [_handoff(row) for row in rows]

    async def take_handoffs(self, agent_id: str) -> list[Handoff]:
        pool = await self._get_pool()
        await pool.execute(
            "UPDATE handoffs SET status = 'picked_up', picked_up_at = $1"
            " WHERE agent_id = $2 AND status = 'open'",
            now(),
            agent_id,
        )
        return await self.active_handoffs(agent_id)

    async def complete_handoff(self, agent_id: str, handoff_id: str, result: str) -> Handoff | None:
        pool = await self._get_pool()
        async with pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT * FROM handoffs WHERE id = $1 AND agent_id = $2"
                " AND status = ANY($3::text[]) FOR UPDATE",
                handoff_id,
                agent_id,
                list(ACTIVE_HANDOFF),
            )
            if row is None:
                return None
            handoff = _handoff(row)
            event_cursor = await self._insert_conversation(
                connection,
                uuid.uuid4().hex,
                handoff.task,
                result,
                handoff_route(handoff),
                [],
                agent_id,
            )
            done = await connection.fetchrow(
                "UPDATE handoffs SET status = 'done', done_at = $1, result_event_cursor = $2"
                " WHERE id = $3 RETURNING *",
                now(),
                event_cursor,
                handoff_id,
            )
        return _handoff(done)


def make_store(database_url: str | None, sqlite_path: Path) -> Store:
    if database_url:
        return PostgresStore(database_url)
    return SQLiteStore(sqlite_path)

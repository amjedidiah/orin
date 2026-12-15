"""PostgresStore against a real database. Skipped unless TEST_DATABASE_URL is set.

Each run works in its own throwaway schema, dropped afterwards, so it never touches the
tables a deployment uses.
"""

import os
import uuid

import asyncpg
import pytest

from orin.db import PostgresStore

DSN = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")


@pytest.fixture
async def store():
    assert DSN
    schema = f"orin_test_{uuid.uuid4().hex[:12]}"
    connection = await asyncpg.connect(DSN, statement_cache_size=0)
    await connection.execute(f'CREATE SCHEMA "{schema}"')
    pg = PostgresStore(DSN, server_settings={"search_path": schema})
    try:
        yield pg
    finally:
        await pg.close()
        await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await connection.close()


async def test_conversations_round_trip_newest_first(store: PostgresStore):
    route = {"target": "muse-spark", "reason": "fits", "alternatives": [], "steps": []}
    first = await store.save_conversation("a", "hello", "hi", route, [{"target": "muse-spark"}])
    second = await store.save_conversation("b", "again", "hey", route, [])

    conversations = await store.recent_conversations(10)

    assert second > first
    assert [c.id for c in conversations] == ["b", "a"]
    assert conversations[1].number == first
    assert conversations[1].route == route
    assert conversations[1].steps == [{"target": "muse-spark"}]


async def test_images_round_trip(store: PostgresStore):
    await store.save_image("f" * 32 + ".png", b"\x89PNG data")

    assert await store.load_image("f" * 32 + ".png") == b"\x89PNG data"
    assert await store.load_image("missing.png") is None


async def test_rate_limit_counts_until_the_window_ends(store: PostgresStore):
    assert await store.hit_rate_limit("client", 2, 60)
    assert await store.hit_rate_limit("client", 2, 60)
    assert not await store.hit_rate_limit("client", 2, 60)
    assert await store.hit_rate_limit("other", 2, 60)
    assert await store.hit_rate_limit("expiring", 1, 0)
    assert await store.hit_rate_limit("expiring", 1, 60)


async def test_agents_round_trip_and_revoke(store: PostgresStore):
    agent = await store.create_agent("cursor-1a2b", "Cursor", "hash-1", ["read", "write"], ["code"])

    assert await store.agent_by_token_hash("hash-1") == agent
    assert (agent.scopes, agent.strengths, agent.subscribed) == (["read", "write"], ["code"], True)
    await store.touch_agent("cursor-1a2b", read_cursor=7, wrote=True)
    await store.touch_agent("cursor-1a2b", read_cursor=3)
    touched = await store.agent("cursor-1a2b")
    assert touched is not None and touched.last_read_cursor == 7
    assert touched.last_write_at is not None
    assert await store.revoke_agent("cursor-1a2b") is True
    assert await store.revoke_agent("cursor-1a2b") is False
    assert [a.id for a in await store.list_agents()] == ["cursor-1a2b"]


async def test_notes_feed_and_search(store: PostgresStore):
    route = {"target": "muse-spark", "reason": "fits", "alternatives": [], "steps": []}
    await store.save_conversation("c1", "Plan the launch", "Friday", route, [])
    note = await store.add_note("muse-code", "Landing page is 100% done")
    await store.append_event("mcp_call", "muse-code", {"tool": "remember"})

    feed = await store.feed_after(0, exclude_source="cursor", limit=10)
    own_excluded = await store.feed_after(0, exclude_source="muse-code", limit=10)
    found = await store.search_memory("%", 10)

    assert [(i.kind, i.source) for i in feed] == [("conversation", "orin"), ("note", "muse-code")]
    assert [i.kind for i in own_excluded] == ["conversation"]
    assert [(i.cursor, i.body) for i in found] == [(note, {"note": "Landing page is 100% done"})]
    assert [i.kind for i in await store.search_memory("PLAN", 10)] == ["conversation"]
    assert await store.recent_conversations(10, source="muse-code") == []
    assert await store.recent_conversations(10, source="") == []


async def test_handoff_lifecycle(store: PostgresStore):
    await store.create_agent("muse-code", "Muse Code", "hash-2", ["read", "write"], [])
    await store.create_handoff("h1", "muse-code", "Update the launch date", "edits your repo", [])

    [taken] = await store.take_handoffs("muse-code")
    assert await store.complete_handoff("someone-else", "h1", "no") is None
    done = await store.complete_handoff("muse-code", "h1", "Changed index.html")

    assert taken.status == "picked_up"
    assert done is not None and done.status == "done" and done.result_event_cursor
    assert await store.complete_handoff("muse-code", "h1", "again") is None
    [conversation] = await store.recent_conversations(10, source="muse-code")
    assert conversation.route["routed_by"] == "handoff"

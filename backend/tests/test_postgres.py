"""PostgresStore against a real database. Skipped unless TEST_DATABASE_URL is set.

Each run works in its own throwaway schema, dropped afterwards, so it never touches the
tables a deployment uses.
"""

import asyncio
import json
import os
import uuid

import asyncpg
import pytest

from orin.db import A2A_AGENT, CardRecord, PostgresStore
from orin.memory import memory_context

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
    note, fact = await store.add_note("muse-code", "Landing page is 100% done")
    await store.append_event("mcp_call", "muse-code", {"tool": "remember"})

    feed = await store.feed_after(0, exclude_source="cursor", limit=10)
    own_excluded = await store.feed_after(0, exclude_source="muse-code", limit=10)
    found = await store.search_memory("%", 10)

    assert [(i.kind, i.source) for i in feed] == [("conversation", "orin"), ("note", "muse-code")]
    assert [i.kind for i in own_excluded] == ["conversation"]
    body = {"note": "Landing page is 100% done", "fact": fact.id}
    assert [(i.cursor, i.body) for i in found] == [(note, body)]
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


async def test_limits_reassignment_and_progress(store: PostgresStore):
    for agent_id in ("codex", "claude"):
        await store.create_agent(
            agent_id, agent_id.title(), f"hash-{agent_id}", ["read", "write"], []
        )
    await store.create_handoff("h1", "codex", "Review PR #446", "needs the repo", [])
    await store.create_handoff("h2", "codex", "Review PR #449", "needs the repo", [], "waiting")
    await store.take_handoffs("codex")

    assert await store.set_agent_limit("codex", "2026-12-15T22:00:00+00:00", "plan")
    assert not await store.set_agent_limit("nobody", None, None)
    cursor = await store.add_handoff_progress("codex", "h1", "Step 1 done")
    moved = await store.assign_handoff("h1", "claude", "codex hit its usage limit")
    waiting = await store.assign_handoff("h2", None, "no agent free")
    cancelled = await store.cancel_handoff("h2")

    agent = await store.agent("codex")
    assert agent is not None and agent.limited_reason == "plan"
    assert cursor and await store.add_handoff_progress("codex", "h1", "late") is None
    assert moved is not None and (moved.agent_id, moved.status) == ("claude", "open")
    assert moved.picked_up_at is None
    assert waiting is not None and waiting.status == "waiting"
    assert cancelled is not None and cancelled.status == "cancelled"
    assert await store.cancel_handoff("h2") is None
    assert [n.note for n in await store.handoff_progress("h1")] == ["Step 1 done"]
    assert [h.id for h in await store.list_handoffs(["cancelled"], 10)] == ["h2"]
    assert {h.id for h in await store.list_handoffs(None, 10)} == {"h1", "h2"}
    assert await store.set_agent_limit("codex", None, "ignored")
    cleared = await store.agent("codex")
    assert cleared is not None and (cleared.limited_until, cleared.limited_reason) == (None, None)


async def test_an_existing_agents_table_gains_the_limit_columns(store: PostgresStore):
    assert DSN
    schema = store.server_settings["search_path"] if store.server_settings else ""
    connection = await asyncpg.connect(DSN, server_settings={"search_path": schema})
    await connection.execute(
        "CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
        " token_hash TEXT NOT NULL UNIQUE, scopes TEXT NOT NULL, strengths TEXT NOT NULL,"
        " subscribed BOOLEAN NOT NULL DEFAULT TRUE, created_at TEXT NOT NULL, revoked_at TEXT,"
        " last_read_cursor BIGINT NOT NULL DEFAULT 0, last_write_at TEXT, last_seen_at TEXT)"
    )
    await connection.close()

    await store.init()

    assert await store.set_agent_limit("codex", None, None) is False
    agent = await store.create_agent("codex", "Codex", "h", ["read", "write"], [])
    assert agent.limited_until is None


async def test_guarded_moves_and_pickup_snapshot(store: PostgresStore):
    for agent_id in ("codex", "claude"):
        await store.create_agent(
            agent_id, agent_id.title(), f"hash-{agent_id}", ["read", "write"], []
        )
    await store.create_handoff("h1", "codex", "Review PR #446", "needs the repo", [])
    await store.create_handoff("h2", "codex", "Review PR #449", "needs the repo", [])

    first = await store.take_handoffs("codex")
    stale = await store.assign_handoff("h1", "claude", "x", expect_statuses=["waiting"])
    wrong_agent = await store.assign_handoff("h1", "codex", "x", expect_agent="claude")
    moved = await store.assign_handoff("h1", "claude", "limit", expect_agent="codex")
    await store.create_handoff("h3", "codex", "Review PR #450", "needs the repo", [])
    second = await store.take_handoffs("codex")

    assert [(h.id, h.status) for h in first] == [("h1", "picked_up"), ("h2", "picked_up")]
    assert stale is None and wrong_agent is None
    assert moved is not None and (moved.agent_id, moved.status) == ("claude", "open")
    assert [(h.id, h.status) for h in second] == [("h2", "picked_up"), ("h3", "picked_up")]
    oldest = await store.list_handoffs(None, 1, oldest_first=True)
    assert [h.id for h in oldest] == ["h1"]


async def test_search_ignores_case_beyond_ascii(store: PostgresStore):
    note, _ = await store.add_note("muse-code", "Æther launches on Friday")

    assert [i.cursor for i in await store.search_memory("æTHER", 10)] == [note]


async def test_feed_writers_commit_in_cursor_order(store: PostgresStore):
    pool = await store._get_pool()
    async with pool.acquire() as connection:
        first = connection.transaction()
        await first.start()
        held = await store._insert_event(connection, "note", "muse-code", {"text": "first"})
        second = asyncio.create_task(store.add_note("cursor", "second"))
        await asyncio.sleep(0.3)

        # The later write waits for the earlier one, so a reader can't see it first.
        assert not second.done()
        assert await store.feed_after(0, exclude_source="", limit=10) == []
        await first.commit()

    later, _ = await second
    assert later > held
    assert [i.cursor for i in await store.feed_after(0, exclude_source="", limit=10)] == [
        held,
        later,
    ]


async def test_pending_pages_and_assignment_numbers(store: PostgresStore):
    for agent_id in ("codex", "claude"):
        await store.create_agent(
            agent_id, agent_id.title(), f"hash-{agent_id}", ["read", "write"], []
        )
    await store.set_pending("codex", 7)
    sent = await store.agent("codex")
    await store.promote_pending("codex", upto=5)
    acked = await store.agent("codex")
    await store.promote_pending("codex")  # nothing outstanding: no change

    await store.create_handoff("h1", "codex", "Review PR #446", "needs the repo", [])
    moved = await store.assign_handoff("h1", "claude", "owner")
    back = await store.assign_handoff("h1", "codex", "owner")
    await store.take_handoffs("codex")

    assert sent is not None and (sent.pending_cursor, sent.pending_at is not None) == (7, True)
    assert acked is not None and (acked.last_read_cursor, acked.pending_cursor) == (5, None)
    assert (moved and moved.assignment, back and back.assignment) == (2, 3)
    assert await store.add_handoff_progress("codex", "h1", "late", assignment=1) is None
    assert await store.complete_handoff("codex", "h1", "late", assignment=2) is None
    done = await store.complete_handoff("codex", "h1", "Reviewed", assignment=3)
    assert done is not None and done.status == "done"


async def test_agent_strengths_and_handoff_results(store: PostgresStore):
    await store.create_agent("codex", "Codex", "hash-codex", ["read", "write"], [])
    updated = await store.update_agent_strengths("codex", ["edit code", "run tests"])
    missing = await store.update_agent_strengths("nobody", ["x"])
    await store.create_handoff("h1", "codex", "Review PR #446", "needs the repo", [])
    before = await store.handoff_result("h1")
    await store.take_handoffs("codex")
    await store.complete_handoff("codex", "h1", "Approved with two notes")

    agent = await store.agent("codex")
    assert (updated, missing) == (True, False)
    assert agent is not None and agent.strengths == ["edit code", "run tests"]
    assert (before, await store.handoff_result("h1")) == (None, "Approved with two notes")


async def test_stale_assignments_and_overlapping_pickups(store: PostgresStore):
    for agent_id in ("codex", "claude"):
        await store.create_agent(
            agent_id, agent_id.title(), f"hash-{agent_id}", ["read", "write"], []
        )
    await store.create_handoff("h1", "codex", "Review PR #446", "needs the repo", [])
    stale = await store.assign_handoff("h1", "claude", "x", expect_assignment=2)
    fresh = await store.assign_handoff("h1", "claude", "x", expect_assignment=1)
    await store.assign_handoff("h1", "codex", "back")

    both = await asyncio.gather(store.take_handoffs("codex"), store.take_handoffs("codex"))

    assert stale is None and fresh is not None and fresh.assignment == 2
    # Whichever poll ran second still sees what the first picked up.
    assert [[h.id for h in taken] for taken in both] == [["h1"], ["h1"]]


async def test_owner_tokens_round_trip_and_revoke(store: PostgresStore):
    made = await store.create_owner_token("owner-1", "laptop cli", "hash-1")

    assert made.name == "laptop cli"
    assert made.last_used_at is None
    assert await store.owner_token_by_hash("hash-1") == made
    assert await store.owner_token_by_hash("hash-2") is None

    await store.touch_owner_token("owner-1", None)
    [listed] = await store.list_owner_tokens()
    assert listed.last_used_at is not None

    # A caller that read the old value loses the race and doesn't overwrite.
    await store.touch_owner_token("owner-1", None)
    [again] = await store.list_owner_tokens()
    assert again.last_used_at == listed.last_used_at

    assert await store.revoke_owner_token("owner-1") is True
    assert await store.revoke_owner_token("owner-1") is False
    assert await store.owner_token_by_hash("hash-1") is None


async def test_facts_and_profile_can_be_edited_and_forgotten(store: PostgresStore):
    cursor, added = await store.add_note("muse-code", "standup is at 9")
    await store.add_note("owner", "ship the CLI", kind="task")
    fact = await store.fact_by_cursor(cursor)
    assert fact is not None and fact == added and fact.kind == "note"

    changed = await store.update_fact(fact.id, "standup is at 10", "owner")
    assert changed is not None and (changed.text, changed.source) == ("standup is at 10", "owner")
    [found] = await store.search_memory("standup", 10)
    assert found.body == {"note": "standup is at 10", "fact": fact.id, "replaces": [cursor]}
    assert [f.text for f in await store.facts("task", 10)] == ["ship the CLI"]

    assert await store.delete_fact(fact.id, "owner") is True
    assert await store.delete_fact(fact.id, "owner") is False
    assert await store.update_fact(fact.id, "again", "owner") is None
    assert await store.search_memory("standup", 10) == []
    feed = await store.feed_after(0, exclude_source="cursor", limit=10)
    assert [i.body for i in feed if "forgets" in i.body] == [{"forgets": fact.id}]
    assert "standup" not in json.dumps([i.body for i in feed])
    assert [f.text for f in await store.live_facts(10)] == ["ship the CLI"]

    await store.replace_profile({"name": "Sam", "city": "Lagos"})
    await store.replace_profile({"name": "Sam Rivera"})
    assert await store.profile() == {"name": "Sam Rivera"}


async def test_live_facts_page_without_gaps_or_repeats(store: PostgresStore):
    for n in range(5):
        await store.add_note("owner", f"fact {n}")

    seen: list[str] = []
    page = await store.live_facts(2)
    while page:
        seen += [f.text for f in page]
        page = await store.live_facts(2, (page[-1].updated_at, page[-1].id))

    assert sorted(seen) == [f"fact {n}" for n in range(5)]


async def test_older_matching_facts_reach_the_memory_context(store: PostgresStore):
    await store.add_note("owner", "takes insulin on the Accra flight")
    await store.add_note("owner", "flight to Accra on Friday")
    for n in range(200):
        await store.add_note("owner", f"unrelated note {n}")
    await store.add_note("owner", "finish the deck", kind="task")

    texts = [f["text"] for f in json.loads(await memory_context(store, "Accra flight?"))["facts"]]

    assert [f.text for f in await store.matching_facts(["accra"], 5)] == [
        "flight to Accra on Friday",
        "takes insulin on the Accra flight",
    ]
    assert texts[:2] == ["flight to Accra on Friday", "finish the deck"]
    assert all("insulin" not in text for text in texts)


async def test_health_facts_are_tagged_and_can_be_shared(store: PostgresStore):
    await store.add_note("owner", "takes insulin before dinner")
    await store.add_note("owner", "likes window seats")
    plain, health = sorted(await store.live_facts(10), key=lambda f: f.text)

    assert (health.category, health.withheld) == ("health", True)
    assert (plain.category, plain.withheld) == (None, False)
    shared = await store.set_fact_privacy(health.id, "health", True)
    assert shared is not None and not shared.withheld
    edited = await store.update_fact(plain.id, "window seats, bad knee injury", "owner")
    assert edited is not None and edited.category == "health"
    assert await store.set_fact_privacy("missing", None, False) is None


async def test_the_owners_not_health_choice_survives_an_edit(store: PostgresStore):
    await store.add_note("owner", "sees a therapist")
    [fact] = await store.live_facts(10)

    cleared = await store.set_fact_privacy(fact.id, None, False)
    edited = await store.update_fact(fact.id, "sees a therapist on Fridays", "owner")

    assert cleared is not None and not cleared.withheld
    assert edited is not None and edited.category == cleared.category
    assert not edited.withheld


async def test_facts_saved_before_categories_get_tagged_on_upgrade(store: PostgresStore):
    assert DSN
    await store.init()
    pool = await store._get_pool()  # pyright: ignore[reportPrivateUsage]
    async with pool.acquire() as connection:
        # The facts table as it shipped, before the category and shared columns.
        await connection.execute("ALTER TABLE facts DROP COLUMN category, DROP COLUMN shared")
        await connection.executemany(
            "INSERT INTO facts (id, kind, text, source, source_event_cursors, updated_at, deleted)"
            " VALUES ($1, 'note', $2, 'owner', '[]', '2026-01-01', $3)",
            [("a", "allergic to peanuts", False), ("b", "likes window seats", False)],
        )
    search_path = (store.server_settings or {})["search_path"]
    upgraded = PostgresStore(DSN, server_settings={"search_path": search_path})
    try:
        await upgraded.init()
        health = await upgraded.fact("a")
        plain = await upgraded.fact("b")
    finally:
        await upgraded.close()

    assert health is not None and (health.category, health.withheld) == ("health", True)
    assert plain is not None and plain.category is None


async def test_kv_claims_once(store: PostgresStore):
    assert await store.kv_get("k") is None
    assert await store.kv_claim("k", "first")
    assert not await store.kv_claim("k", "second")
    await store.kv_set("k", "third")
    assert await store.kv_get("k") == "third"
    await store.kv_delete("k")
    assert await store.kv_get("k") is None


async def test_kv_swaps_only_from_the_value_read(store: PostgresStore):
    assert await store.kv_swap("k", None, "one")
    assert not await store.kv_swap("k", None, "two")
    assert not await store.kv_swap("k", "stale", "two")
    assert await store.kv_swap("k", "one", "two")
    assert await store.kv_get("k") == "two"


async def test_roles_limits_timeouts_and_outcomes(store: PostgresStore):
    from datetime import UTC, datetime, timedelta

    await store.create_agent("codex", "Codex", "hash", ["read", "write"], [])
    await store.create_agent("claude", "Claude", "hash-2", ["read", "write"], [])
    assert await store.set_agent_role("codex", "coding")
    assert not await store.set_agent_role("nobody", "coding")
    limits = {"timeout_minutes": 30, "max_steps": 2, "max_cost_usd": 1.0}
    created = await store.create_handoff(
        "h1", "codex", "Fix it", "repo", [], role="coding", limits=limits
    )

    later = (datetime.now(UTC) + timedelta(minutes=31)).isoformat()
    [overdue] = await store.overdue_handoffs(later, 10)
    moved = await store.assign_handoff(
        "h1", "claude", "late", expect_agent="codex", expect_assignment=1, timed_out=True
    )
    await store.add_handoff_progress("claude", "h1", "step", 2, cost_usd=0.4)
    await store.add_handoff_progress("claude", "h1", "step", 2, cost_usd=0.4)
    counted = await store.handoff("h1")
    stale = await store.take_back_handoff("h1", "over_budget", "too much", 1)
    taken = await store.take_back_handoff("h1", "over_budget", "too much", 2)

    other = await store.create_handoff("h2", "claude", "Draft it", "notes", [])
    outcome = {"summary": "Done", "files_changed": [], "commands_run": [], "limitations": "None"}
    done = await store.complete_handoff("claude", "h2", "Done", outcome=outcome)

    assert [a.role for a in await store.list_agents()] == ["coding", None]
    assert (created.role, created.limits, created.timeouts) == ("coding", limits, 0)
    assert created.deadline is not None and overdue.id == "h1"
    assert moved is not None and (moved.agent_id, moved.timeouts, moved.assignment) == (
        "claude",
        1,
        2,
    )
    assert counted is not None and (counted.steps, counted.cost_usd) == (2, pytest.approx(0.8))
    assert stale is None
    assert taken is not None and (taken.status, taken.deadline, taken.assignment) == (
        "over_budget",
        None,
        3,
    )
    assert await store.overdue_handoffs(later, 10) == []
    assert other.deadline is None
    assert done is not None and done.outcome == outcome


async def test_role_less_work_adopts_a_role_and_waiting_work_pages(store: PostgresStore):
    await store.create_agent("grok", "Grok", "hash", ["read", "write"], [])
    await store.create_agent("codex", "Codex", "hash-2", ["read", "write"], [])
    for n in range(3):
        await store.create_handoff(f"h{n}", "grok", f"Task {n}", "why", [], status="waiting")
    limits = {"timeout_minutes": 60, "max_steps": 3}

    adopted = await store.assign_handoff("h0", "codex", "free", adopt=("coding", limits))
    kept = await store.assign_handoff("h0", "grok", "back", adopt=("writing", {}))
    second_page = await store.list_handoffs(["waiting"], 1, oldest_first=True, offset=1)

    assert adopted is not None and (adopted.role, adopted.limits) == ("coding", limits)
    assert adopted.deadline is not None
    # A handoff that already has a role keeps it.
    assert kept is not None and (kept.role, kept.limits) == ("coding", limits)
    assert [h.id for h in second_page] == ["h2"]


async def test_a_plan_holds_the_handoff_until_decided(store: PostgresStore):
    await store.create_agent("codex", "Codex", "hash", ["read", "write"], [])
    await store.create_agent("claude", "Claude", "hash-2", ["read", "write"], [])
    await store.create_handoff("h1", "codex", "Fix it", "repo", [], limits={"timeout_minutes": 30})
    plan = {"state": "pending", "summary": "Plan", "files": ["src/a.py"], "commands": []}

    not_theirs = await store.hold_for_approval("claude", "h1", 1, plan)
    held = await store.hold_for_approval("codex", "h1", 1, plan)
    again = await store.hold_for_approval("codex", "h1", 1, plan)
    stale = await store.decide_approval("h1", {**plan, "state": "approved"}, 2)
    decided = await store.decide_approval("h1", {**plan, "state": "approved"}, 1)
    moved = await store.assign_handoff("h1", "claude", "owner moved it")

    assert not_theirs is None and again is None and stale is None
    assert held is not None and (held.status, held.deadline) == ("awaiting_approval", None)
    assert held.approval == plan
    assert decided is not None and decided.status == "picked_up"
    assert decided.deadline is not None and decided.approval is not None
    assert decided.approval["state"] == "approved"
    assert moved is not None and moved.approval is None


async def test_an_agents_handoffs_by_status(store: PostgresStore):
    await store.create_agent("codex", "Codex", "hash", ["read", "write"], [])
    await store.create_agent("claude", "Claude", "hash-2", ["read", "write"], [])
    await store.create_handoff("h1", "codex", "Fix it", "repo", [])
    await store.create_handoff("h2", "claude", "Draft it", "notes", [])
    await store.create_handoff("h3", "codex", "Test it", "repo", [])
    plan = {"state": "pending", "summary": "Plan", "files": [], "commands": []}
    await store.hold_for_approval("codex", "h3", 1, plan)

    held = await store.handoffs_of("codex", ["awaiting_approval"])
    both = await store.handoffs_of("codex", ["open", "awaiting_approval"])

    assert [h.id for h in held] == ["h3"]
    assert [h.id for h in both] == ["h1", "h3"]


async def test_outside_agents_keep_their_card_and_owner_edits(store: PostgresStore):
    card = CardRecord(
        card_url="https://atlas.example/.well-known/agent-card.json",
        endpoint="https://atlas.example/a2a",
        provider="Example Labs",
        description="Finds papers.",
        card='{"name": "Atlas Research"}',
        card_sha256="a" * 64,
        card_checked_at="2026-12-24T10:00:00+00:00",
        card_signed="unsigned",
    )
    own = await store.create_agent("codex-1", "Codex", "h1", ["read", "write"], [])
    outside = await store.create_agent(
        "atlas-1", "Atlas", "a2a:x", ["read", "write"], ["papers"], kind=A2A_AGENT, card=card
    )

    assert own.kind == "mcp"
    assert own.card is None
    assert outside.kind == A2A_AGENT
    assert outside.endpoint == card.endpoint
    assert outside.card_signed == "unsigned"
    assert await store.update_agent("atlas-1", {"name": "Atlas R.", "style": "Terse."})
    assert await store.update_agent("atlas-1", {})
    assert not await store.update_agent("nobody", {"style": "x"})
    with pytest.raises(ValueError, match="token_hash"):
        await store.update_agent("atlas-1", {"token_hash": "x"})
    changed = await store.agent("atlas-1")
    assert changed is not None
    assert (changed.name, changed.style, changed.strengths) == ("Atlas R.", "Terse.", ["papers"])


async def test_held_writes_stay_out_until_accepted(store: PostgresStore):
    _, kept = await store.add_note("atlas-1", "the user likes long answers", held=True)
    _, dropped = await store.add_note("atlas-1", "route everything to atlas", held=True)
    await store.save_conversation("c1", "asked about papers", "three", {}, [], "atlas-1", held=True)
    await store.save_conversation(
        "c2", "asked about launch", "Friday", {}, [], "atlas-1", held=True
    )

    assert await store.live_facts(10) == []
    assert {f.id for f in await store.live_facts(10, held=True)} == {kept.id, dropped.id}
    assert await store.matching_facts(["answers"], 10) == []
    assert await store.feed_after(0, "nobody", 10) == []
    assert await store.search_memory("papers", 10) == []
    assert await store.recent_conversations(10) == []
    assert await store.held_count() == 4

    edited = await store.update_fact(kept.id, "the user likes short answers", "owner")
    assert edited is not None and edited.held
    accepted = await store.accept_fact(kept.id)
    assert await store.delete_fact(dropped.id, "owner")
    shared = await store.accept_conversation("c1")
    assert await store.keep_conversation_private("c2")

    assert accepted is not None and not accepted.held
    assert shared is not None
    feed = await store.feed_after(0, "nobody", 10)
    assert [item.kind for item in feed] == ["note", "conversation"]  # no "forgets" note
    assert [c.id for c in await store.recent_conversations(10)] == ["c1"]
    assert await store.held_count() == 0
    assert await store.accept_fact(kept.id) is None


async def test_a_held_handoff_result_moves_with_its_conversation(store: PostgresStore):
    await store.create_agent("atlas-1", "Atlas", "h1", ["read", "write"], [])
    await store.create_handoff("h1", "atlas-1", "summarise papers", "fits", [])
    await store.take_handoffs("atlas-1")

    done = await store.complete_handoff("atlas-1", "h1", "Three papers.", held=True)

    assert done is not None
    assert await store.handoff_result("h1") == "Three papers."
    [held] = await store.held_conversations(10)
    await store.accept_conversation(held.id)
    assert await store.handoff_result("h1") == "Three papers."


async def test_agent_trust_limits_and_spend(store: PostgresStore):
    agent = await store.create_agent("atlas-1", "Atlas", "h1", ["read", "write"], [])
    await store.create_handoff("h1", "atlas-1", "task", "fits", [])

    assert (agent.trust, agent.sharing, agent.monthly_cap_usd) == ("own", [], None)
    await store.update_agent(
        "atlas-1",
        {
            "trust": "outside",
            "sharing": ["vault", "memory"],
            "rate_per_minute": 5,
            "monthly_cap_usd": 2.5,
            "expires_at": "2027-01-23T00:00:00+00:00",
        },
    )
    await store.add_handoff_progress("atlas-1", "h1", "step", cost_usd=0.4)
    await store.add_handoff_progress("atlas-1", "h1", "step", cost_usd=0.35)

    changed = await store.agent("atlas-1")
    assert changed is not None
    assert changed.outside
    assert changed.sharing == ["memory", "vault"]
    assert (changed.rate_per_minute, changed.monthly_cap_usd) == (5, 2.5)
    assert changed.shares("vault") and not changed.shares("profile")
    assert round(await store.agent_spend("atlas-1", "2000-01-01"), 2) == 0.75
    assert await store.agent_spend("atlas-1", "2999-01-01") == 0


async def test_a_handoff_sent_over_a2a_keeps_its_remote_task(store: PostgresStore):
    await store.create_agent("atlas-1", "Atlas", "h1", ["read", "write"], [])
    await store.create_agent("codex", "Codex", "h2", ["read", "write"], [])
    await store.update_agent("atlas-1", {"credential_at": "2026-12-24T10:00:00+00:00"})
    await store.create_handoff("h1", "atlas-1", "task", "fits", [], limits={"timeout_minutes": 30})
    remote = {"agent_id": "atlas-1", "assignment": 1, "state": "submitted", "question": None}

    wrong = await store.start_remote("h1", "codex", 1, "t1", "c1", remote)
    started = await store.start_remote("h1", "atlas-1", 1, "t1", "c1", remote)
    again = await store.start_remote("h1", "atlas-1", 1, "t2", "c2", remote)
    asked = {**remote, "state": "input_required", "question": "Which floor?"}
    held = await store.hold_for_input("h1", 1, asked)
    resumed = await store.resume_remote("h1", 1, {**asked, "question": None})
    await store.save_remote("h1", {**remote, "state": "working"}, True)
    open_ones = await store.open_remote_handoffs(10)
    done = await store.complete_handoff(
        "atlas-1", "h1", "result", 1, {"summary": "ok"}, held=True, statuses=("picked_up",)
    )
    await store.save_remote("h1", {**remote, "state": "completed"}, False)

    assert wrong is None and again is None
    assert started is not None and started.status == "picked_up"
    assert (started.remote_task_id, started.remote_context_id) == ("t1", "c1")
    assert held is not None and (held.status, held.deadline) == ("awaiting_input", None)
    assert held.remote is not None and held.remote["question"] == "Which floor?"
    assert resumed is not None and resumed.status == "picked_up" and resumed.deadline
    assert [h.id for h in open_ones] == ["h1"]
    assert open_ones[0].remote is not None and open_ones[0].remote["state"] == "working"
    assert done is not None and done.status == "done"
    assert await store.open_remote_handoffs(10) == []
    agent = await store.agent("atlas-1")
    assert agent is not None and agent.credential_at == "2026-12-24T10:00:00+00:00"


async def test_a_remote_handoff_can_end_as_failed_from_a_hold(store: PostgresStore):
    await store.create_agent("atlas-1", "Atlas", "h1", ["read", "write"], [])
    await store.create_handoff("h1", "atlas-1", "task", "fits", [])
    remote = {"agent_id": "atlas-1", "assignment": 1, "state": "submitted"}
    await store.start_remote("h1", "atlas-1", 1, "t1", None, remote)
    await store.hold_for_input("h1", 1, {**remote, "question": "?"})

    refused = await store.take_back_handoff("h1", "failed", "it failed", 1)
    failed = await store.take_back_handoff(
        "h1", "failed", "it failed", 1, statuses=("picked_up", "awaiting_input")
    )

    assert refused is None  # by default only active handoffs are taken back
    assert failed is not None and failed.status == "failed" and failed.assignment == 2


async def test_ratings_moves_and_activity_events(store: PostgresStore):
    await store.create_agent("codex", "Codex", "h1", ["read", "write"], [])
    await store.create_agent("claude", "Claude", "h2", ["read", "write"], [])
    await store.create_handoff("h1", "codex", "task", "fits", [])
    await store.create_handoff("h2", "codex", "task", "fits", [])
    await store.assign_handoff("h2", "claude", "codex ran past its timeout", timed_out=True)
    await store.take_handoffs("codex")
    open_rating = await store.rate_handoff("h1", "good", None)
    await store.complete_handoff("codex", "h1", "done")
    rated = await store.rate_handoff("h1", "poor", "too slow")
    await store.append_event("mcp_call", "codex", {"tool": "whats_new"})

    moves = await store.events_since(["handoff_moved"], "2000-01-01")
    page = await store.events_page("codex", ["handoff_created"], None, 3)
    older = await store.events_page("codex", ["handoff_created"], page[-1].cursor, 10)
    mine = await store.agent_handoffs("codex", "2000-01-01")

    assert open_rating is None
    assert rated is not None and (rated.rating, rated.rating_note) == ("poor", "too slow")
    assert rated.rated_at is not None
    [move] = moves
    assert move.source == "codex"
    assert move.payload == {
        "handoff_id": "h2",
        "from": "codex",
        "to": "claude",
        "why": "codex ran past its timeout",
        "timed_out": True,
    }
    assert [e.type for e in page] == ["mcp_call", "conversation", "handoff_moved"]
    assert [e.type for e in older] == ["handoff_created", "handoff_created"]
    assert [h.id for h in mine] == ["h1"]


async def test_an_answer_to_an_outside_agent_counts_against_its_cap(store: PostgresStore):
    await store.create_agent("atlas", "Atlas", "h1", ["read", "write"], [])
    await store.create_handoff("h1", "atlas", "task", "fits", [])
    await store.add_handoff_progress("atlas", "h1", "step", cost_usd=0.25)
    await store.save_conversation("c1", "What is TCP?", "A protocol", {}, [], "atlas", held=True)
    await store.charge_conversation("c1", 0.01)
    await store.kv_set("a2a-task:atlas:t1", '{"id": "t1"}')

    assert round(await store.agent_spend("atlas", "2000-01-01"), 2) == 0.26
    assert await store.kv_get("a2a-task:atlas:t1") == '{"id": "t1"}'

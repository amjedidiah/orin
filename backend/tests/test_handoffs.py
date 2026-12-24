"""Handoff routing: which agent gets the work, and how it moves when an agent hits its limit."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from orin import handoffs
from orin.db import SQLiteStore, Store
from orin.handoffs import (
    NoAgent,
    agent_status,
    clear_limit,
    dispatch_waiting,
    hand_off,
    mark_limited,
    reassign,
    release_agent,
)

AT = datetime(2026, 12, 15, 21, 0, tzinfo=UTC)


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    db = SQLiteStore(tmp_path / "orin.db")
    # Connected in this order, so Codex is tried first.
    await db.create_agent("codex", "Codex", "hash-codex", ["read", "write"], [])
    await db.create_agent("claude", "Claude", "hash-claude", ["read", "write"], [])
    return db


async def status_of(store: Store, agent_id: str, at: datetime = AT):
    agent = await store.agent(agent_id)
    assert agent is not None
    return agent_status(agent, at)


async def test_a_handoff_goes_to_the_first_available_agent(store: Store):
    handoff = await hand_off(store, "Review PR #446", "needs the repo", at=AT)

    assert (handoff.agent_id, handoff.status) == ("codex", "open")


async def test_a_limited_agents_work_moves_on_with_its_progress(store: Store):
    handoff = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    await store.take_handoffs("codex")
    await store.add_handoff_progress("codex", handoff.id, "Step 1 done: notes in review.md")

    moved = await mark_limited(store, "codex", reason="usage limit", at=AT)

    assert [(h.id, h.agent_id, h.status) for h in moved or []] == [(handoff.id, "claude", "open")]
    assert [n.agent_id for n in await store.handoff_progress(handoff.id)] == ["codex"]
    # The limited agent can no longer touch it; the new one can.
    assert await store.add_handoff_progress("codex", handoff.id, "late") is None
    assert await store.complete_handoff("codex", handoff.id, "late") is None
    assert await store.complete_handoff("claude", handoff.id, "Reviewed") is not None
    status = await status_of(store, "codex")
    assert not status.available and "usage limit until" in (status.reason or "")


async def test_with_every_agent_limited_the_work_waits_for_the_first_one_back(store: Store):
    handoff = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    await mark_limited(store, "claude", at=AT)

    [moved] = await mark_limited(store, "codex", at=AT) or []
    assert (moved.agent_id, moved.status) == ("codex", "waiting")

    assert await clear_limit(store, "claude", at=AT)
    found = await store.handoff(handoff.id)
    assert found is not None and (found.agent_id, found.status) == ("claude", "open")


async def test_a_limit_runs_out_on_its_own(store: Store):
    await mark_limited(store, "codex", until=AT + timedelta(minutes=5), at=AT)
    await mark_limited(store, "claude", until=AT + timedelta(minutes=5), at=AT)
    waiting = await hand_off(store, "Review PR #446", "needs the repo", at=AT)

    later = AT + timedelta(minutes=6)
    assert waiting.status == "waiting"
    assert (await status_of(store, "codex", later)).available
    [assigned] = await dispatch_waiting(store, at=later)
    assert (assigned.id, assigned.agent_id, assigned.status) == (waiting.id, "codex", "open")


async def test_a_limit_with_no_reset_time_lasts_an_hour(store: Store):
    await mark_limited(store, "codex", at=AT)

    assert not (await status_of(store, "codex", AT + timedelta(minutes=59))).available
    assert (await status_of(store, "codex", AT + timedelta(minutes=61))).available


async def test_agent_status_gives_the_reason(store: Store):
    await store.create_agent("grok", "Grok", "hash-grok", ["read"], [])
    await store.revoke_agent("claude")
    await mark_limited(store, "codex", reason="Codex plan", at=AT)

    assert (await status_of(store, "grok")).reason == "read-only, can't finish handoffs"
    assert (await status_of(store, "claude")).reason == "revoked"
    assert (await status_of(store, "codex")).reason == (
        f"usage limit until {(AT + timedelta(hours=1)).isoformat()} (Codex plan)"
    )


async def test_a_named_agent_must_be_available(store: Store):
    await mark_limited(store, "codex", at=AT)

    with pytest.raises(NoAgent, match="codex is unavailable"):
        await hand_off(store, "Review PR #446", "needs the repo", agent_id="codex", at=AT)
    with pytest.raises(NoAgent, match="no agent nobody"):
        await hand_off(store, "Review PR #446", "needs the repo", agent_id="nobody", at=AT)
    handoff = await hand_off(store, "Review PR #446", "needs the repo", agent_id="claude", at=AT)
    assert handoff.agent_id == "claude"


async def test_reassign_skips_the_current_agent(store: Store):
    handoff = await hand_off(store, "Review PR #446", "needs the repo", at=AT)

    moved = await reassign(store, handoff.id, None, "owner moved it", at=AT)

    assert moved is not None and moved.agent_id == "claude"


async def test_finished_or_cancelled_handoffs_stay_put(store: Store):
    done = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    await store.complete_handoff("codex", done.id, "Reviewed")
    cancelled = await hand_off(store, "Review PR #449", "needs the repo", at=AT)

    first = await store.cancel_handoff(cancelled.id)

    assert first is not None and first.status == "cancelled" and first.done_at
    assert await store.cancel_handoff(cancelled.id) is None
    assert await reassign(store, done.id, None, "too late", at=AT) is None
    assert await mark_limited(store, "codex", at=AT) == []


async def test_without_agents_a_handoff_is_refused(tmp_path: Path):
    with pytest.raises(NoAgent, match="no agents"):
        await hand_off(SQLiteStore(tmp_path / "empty.db"), "Review", "repo", at=AT)


async def test_moves_and_cancels_are_logged(store: Store):
    handoff = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    await mark_limited(store, "codex", at=AT)
    await store.cancel_handoff(handoff.id)

    rows = await store._fetch(  # pyright: ignore[reportAttributeAccessIssue]
        "SELECT type, payload FROM events WHERE type LIKE 'handoff_%' ORDER BY cursor"
    )

    assert [row["type"] for row in rows] == [
        "handoff_created",
        "handoff_assigned",
        "handoff_moved",
        "handoff_cancelled",
    ]
    assert '"to": "codex"' in rows[0]["payload"]
    assert '"from": "codex", "to": "claude"' in rows[1]["payload"]
    # The move counts against the agent that had it (see orin.record).
    assert '"from": "codex", "to": "claude"' in rows[2]["payload"]
    assert '"timed_out": false' in rows[2]["payload"]


async def test_list_handoffs_filters_by_status_newest_first(store: Store):
    first = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    second = await hand_off(store, "Review PR #449", "needs the repo", at=AT)
    await store.cancel_handoff(first.id)

    assert [h.id for h in await store.list_handoffs(None, 10)] == [second.id, first.id]
    assert [h.id for h in await store.list_handoffs(["cancelled"], 10)] == [first.id]


async def test_an_existing_database_gains_the_limit_columns(tmp_path: Path):
    path = tmp_path / "old.db"
    async with aiosqlite.connect(path) as db:
        await db.execute(
            "CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
            " token_hash TEXT NOT NULL UNIQUE, scopes TEXT NOT NULL, strengths TEXT NOT NULL,"
            " subscribed INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, revoked_at TEXT,"
            " last_read_cursor INTEGER NOT NULL DEFAULT 0, last_write_at TEXT, last_seen_at TEXT)"
        )
        await db.execute(
            "INSERT INTO agents (id, name, token_hash, scopes, strengths, created_at)"
            " VALUES ('codex', 'Codex', 'h', 'read write', '[]', '2026-11-03T00:00:00+00:00')"
        )
        await db.commit()

    store = SQLiteStore(path)
    await store.init()
    await store.init()  # a second start finds the columns and changes nothing

    assert await store.set_agent_limit("codex", AT.isoformat(), "plan")
    agent = await store.agent("codex")
    assert agent is not None and (agent.limited_until, agent.limited_reason) == (
        AT.isoformat(),
        "plan",
    )


async def test_a_waiting_handoff_can_go_back_to_its_last_agent(store: Store):
    await store.revoke_agent("claude")
    await mark_limited(store, "codex", at=AT)
    waiting = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    await clear_limit_without_dispatch(store, "codex")

    moved = await reassign(store, waiting.id, None, "owner retry", at=AT)

    assert moved is not None and (moved.agent_id, moved.status) == ("codex", "open")


async def clear_limit_without_dispatch(store: Store, agent_id: str) -> None:
    assert await store.set_agent_limit(agent_id, None, None)


async def test_stale_moves_change_nothing(store: Store):
    handoff = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    await store.take_handoffs("codex")

    # A dispatch that saw it waiting, or a limit report for an agent that no longer has it.
    assert (
        await store.assign_handoff(handoff.id, "claude", "x", expect_statuses=["waiting"]) is None
    )
    assert await store.assign_handoff(handoff.id, "codex", "x", expect_agent="claude") is None
    found = await store.handoff(handoff.id)
    assert found is not None and (found.agent_id, found.status) == ("codex", "picked_up")


async def test_a_limit_reported_while_assigning_still_moves_the_work(store: Store):
    create = store.create_handoff

    async def create_then_limit(*args, **kwargs):
        # The limit report lands after the pick and scans before this handoff exists.
        created = await create(*args, **kwargs)
        await store.set_agent_limit("codex", (AT + timedelta(hours=1)).isoformat(), None)
        return created

    store.create_handoff = create_then_limit  # pyright: ignore[reportAttributeAccessIssue]

    handoff = await hand_off(store, "Review PR #446", "needs the repo", at=AT)

    assert (handoff.agent_id, handoff.status) == ("claude", "open")


async def test_dispatch_goes_oldest_first_through_every_batch(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("orin.handoffs.DISPATCH_BATCH", 1)
    await mark_limited(store, "codex", at=AT)
    await mark_limited(store, "claude", at=AT)
    oldest = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    newer = await hand_off(store, "Review PR #449", "needs the repo", at=AT)

    # Batches of one: the second batch still runs, so nothing past the first is stranded.
    assigned = await dispatch_waiting(store, at=AT + timedelta(hours=2))

    assert [h.id for h in assigned] == [oldest.id, newer.id]


async def test_two_first_starts_add_the_columns_once(tmp_path: Path):
    path = tmp_path / "old.db"
    async with aiosqlite.connect(path) as db:
        await db.execute(
            "CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
            " token_hash TEXT NOT NULL UNIQUE, scopes TEXT NOT NULL, strengths TEXT NOT NULL,"
            " subscribed INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, revoked_at TEXT,"
            " last_read_cursor INTEGER NOT NULL DEFAULT 0, last_write_at TEXT, last_seen_at TEXT)"
        )
        await db.commit()

    await asyncio.gather(SQLiteStore(path).init(), SQLiteStore(path).init())

    async with aiosqlite.connect(path) as db:
        columns = [row[1] for row in await db.execute_fetchall("PRAGMA table_info(agents)")]
    assert columns.count("limited_until") == 1


async def test_a_move_decided_on_a_stale_read_does_not_apply(store: Store):
    handoff = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    await reassign(store, handoff.id, "claude", "owner", at=AT)
    await reassign(store, handoff.id, "codex", "owner", at=AT)  # back to codex, assignment 3

    stale = await store.assign_handoff(
        handoff.id, "claude", "stale", expect_agent="codex", expect_assignment=handoff.assignment
    )

    current = await store.handoff(handoff.id)
    assert stale is None
    assert current is not None and (current.agent_id, current.assignment) == ("codex", 3)


async def test_a_cleared_limit_stops_a_stale_report_moving_work(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    first = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    second = await hand_off(store, "Review PR #449", "needs the repo", at=AT)
    real_pick = handoffs.pick_agent
    calls = 0

    async def pick_then_clear(*args: Any, **kwargs: Any):
        nonlocal calls
        calls += 1
        if calls == 1:  # the owner clears the limit while the first move is under way
            await store.set_agent_limit("codex", None, None)
        return await real_pick(*args, **kwargs)

    monkeypatch.setattr("orin.handoffs.pick_agent", pick_then_clear)
    moved = await mark_limited(store, "codex", at=AT)

    assert [h.id for h in moved or []] == [first.id]
    kept = await store.handoff(second.id)
    assert kept is not None and kept.agent_id == "codex"


async def test_revoking_an_agent_moves_its_unfinished_work(store: Store):
    handoff = await hand_off(store, "Review PR #446", "needs the repo", at=AT)
    await store.take_handoffs("codex")
    await store.revoke_agent("codex")

    [moved] = await release_agent(store, "codex", at=AT)

    assert (moved.id, moved.agent_id, moved.status) == (handoff.id, "claude", "open")

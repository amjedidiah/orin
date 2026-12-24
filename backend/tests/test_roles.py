"""Agent roles, and the time, step and cost limits a handoff runs under."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from orin import handoffs as handoffs_module
from orin.chat import Orchestrator
from orin.db import SQLiteStore, Store
from orin.handoffs import (
    NoAgent,
    clear_limit,
    dispatch_waiting,
    expire_overdue,
    hand_off,
    mark_limited,
    reassign,
    record_progress,
    release_agent,
    request_approval,
    utcnow,
)
from orin.roles import (
    DEFAULT_TIMEOUT_MINUTES,
    Role,
    load_roles,
    over_budget,
    save_roles,
)
from orin.router import AgentOption, RoleOption

CODING = Role(
    name="coding",
    description="Changes code and opens pull requests",
    preferred_agent="codex",
    setup="high reasoning effort",
    actions=["edit files in the repo", "run the tests"],
    timeout_minutes=60,
    max_steps=3,
    max_cost_usd=2.0,
)
WRITING = Role(name="writing", description="Drafts and edits prose", preferred_agent="claude")


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    db = SQLiteStore(tmp_path / "orin.db")
    # Connected in this order: a generalist first, then the two role agents.
    await db.create_agent("grok", "Grok", "hash-grok", ["read", "write"], [])
    await db.create_agent("claude", "Claude", "hash-claude", ["read", "write"], [])
    await db.create_agent("codex", "Codex", "hash-codex", ["read", "write"], [])
    await db.set_agent_role("claude", "writing")
    await db.set_agent_role("codex", "coding")
    await save_roles(db, {"coding": CODING, "writing": WRITING})
    return db


async def test_roles_round_trip_through_the_store(store: Store):
    assert await load_roles(store) == {"coding": CODING, "writing": WRITING}


async def test_a_roles_preferred_agent_gets_its_work(store: Store):
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")

    assert (handoff.agent_id, handoff.role) == ("codex", "coding")
    assert handoff.limits["max_steps"] == 3
    assert handoff.limits["setup"] == "high reasoning effort"
    assert handoff.deadline is not None


async def test_a_generalist_covers_a_role_whose_agents_are_busy(store: Store):
    await mark_limited(store, "codex")

    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")

    assert handoff.agent_id == "grok"


async def test_an_agent_never_takes_another_roles_work(store: Store):
    await mark_limited(store, "codex")
    await mark_limited(store, "grok")

    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")

    # Claude is free, but writes; the work waits for a coding agent or a generalist.
    assert (handoff.status, handoff.agent_id) == ("waiting", "grok")
    with pytest.raises(NoAgent, match="takes writing work"):
        await hand_off(store, "Fix it", "needs the repo", agent_id="claude", role="coding")
    with pytest.raises(NoAgent, match="takes writing work"):
        await reassign(store, handoff.id, "claude", "try Claude")


async def test_waiting_role_work_goes_only_to_an_agent_that_fits(store: Store):
    await mark_limited(store, "codex")
    await mark_limited(store, "grok")
    waiting = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")
    other = await hand_off(store, "Draft the update", "needs your notes", role="writing")

    assigned = await dispatch_waiting(store)

    assert other.agent_id == "claude"
    assert assigned == []
    current = await store.handoff(waiting.id)
    assert current is not None and current.status == "waiting"


async def test_work_with_no_role_skips_role_agents_only_when_named(tmp_path: Path):
    db = SQLiteStore(tmp_path / "orin.db")
    # The specialist connects first, so only the ranking keeps it off role-less work.
    await db.create_agent("claude", "Claude", "hash-claude", ["read", "write"], [])
    await db.create_agent("grok", "Grok", "hash-grok", ["read", "write"], [])
    await db.set_agent_role("claude", "writing")
    await save_roles(db, {"writing": WRITING})

    handoff = await hand_off(db, "Look this up", "needs the web")
    named = await hand_off(db, "Draft it", "needs your notes", agent_id="claude")

    assert (handoff.agent_id, handoff.role) == ("grok", None)
    assert handoff.limits == {"timeout_minutes": DEFAULT_TIMEOUT_MINUTES}
    # Naming a role agent runs the work under that agent's role.
    assert (named.agent_id, named.role) == ("claude", "writing")


async def test_role_less_work_picked_for_a_specialist_runs_under_its_role(store: Store):
    await mark_limited(store, "grok")

    handoff = await hand_off(store, "Look this up", "needs the web")

    assert (handoff.agent_id, handoff.role) == ("claude", "writing")


async def test_waiting_role_less_work_takes_the_role_of_the_agent_it_goes_to(store: Store):
    for agent_id in ("grok", "claude", "codex"):
        await mark_limited(store, agent_id)
    waiting = await hand_off(store, "Tidy the repo", "needs the repo")
    assert (waiting.status, waiting.role) == ("waiting", None)

    await clear_limit(store, "codex")

    current = await store.handoff(waiting.id)
    assert current is not None
    assert (current.agent_id, current.role) == ("codex", "coding")
    assert current.limits["max_steps"] == 3


async def test_dispatch_reaches_work_behind_a_batch_no_agent_can_take(
    store: Store, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(handoffs_module, "DISPATCH_BATCH", 2)
    for agent_id in ("grok", "claude", "codex"):
        await mark_limited(store, agent_id)
    for n in range(3):
        await hand_off(store, f"Fix bug {n}", "needs the repo", role="coding")
    writing = await hand_off(store, "Draft the update", "needs your notes", role="writing")

    await clear_limit(store, "claude")

    current = await store.handoff(writing.id)
    assert current is not None and (current.status, current.agent_id) == ("open", "claude")


async def test_a_role_is_offered_when_only_a_generalist_is_free(store: Store):
    await mark_limited(store, "codex")
    none: Any = None
    orchestrator = Orchestrator(none, none, store, none)

    options = await orchestrator._agent_options()  # pyright: ignore[reportPrivateUsage]

    assert AgentOption("grok", "Grok", (), "no finished work yet") in options
    assert RoleOption("coding", CODING.description, ("Grok",)) in options
    assert RoleOption("writing", WRITING.description, ("Claude",)) in options


async def test_with_no_roles_set_every_agent_takes_any_work(tmp_path: Path):
    db = SQLiteStore(tmp_path / "orin.db")
    await db.create_agent("codex", "Codex", "hash-codex", ["read", "write"], [])

    handoff = await hand_off(db, "Fix the login bug", "needs the repo", role="coding")

    assert (handoff.agent_id, handoff.role) == ("codex", "coding")
    assert handoff.limits == {"timeout_minutes": DEFAULT_TIMEOUT_MINUTES}


async def test_a_late_handoff_moves_once_then_is_taken_back(store: Store):
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")
    await store.take_handoffs("codex")

    assert await expire_overdue(store) == []
    [moved] = await expire_overdue(store, utcnow() + timedelta(minutes=61))
    assert (moved.agent_id, moved.status, moved.timeouts) == ("grok", "open", 1)
    # The late agent's calls no longer count.
    assert await store.add_handoff_progress("codex", handoff.id, "late") is None
    assert await store.complete_handoff("codex", handoff.id, "late") is None

    [taken] = await expire_overdue(store, utcnow() + timedelta(minutes=125))
    assert taken.status == "timed_out"
    assert taken.deadline is None
    assert await store.complete_handoff("grok", handoff.id, "late") is None
    assert await expire_overdue(store, utcnow() + timedelta(days=1)) == []


async def test_a_handoff_over_its_step_limit_is_taken_back(store: Store):
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")
    await store.take_handoffs("codex")

    for step in range(3):
        cursor, taken = await record_progress(store, "codex", handoff.id, f"step {step}")
        assert cursor is not None and taken is None
    cursor, taken = await record_progress(store, "codex", handoff.id, "step 4")

    assert cursor is not None
    assert taken is not None and taken.status == "over_budget"
    assert (taken.steps, taken.deadline) == (4, None)
    assert await store.complete_handoff("codex", handoff.id, "late") is None


async def test_a_handoff_over_its_cost_limit_is_taken_back(store: Store):
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")
    await store.take_handoffs("codex")

    _, first = await record_progress(store, "codex", handoff.id, "step 1", cost_usd=1.5)
    _, second = await record_progress(store, "codex", handoff.id, "step 2", cost_usd=0.75)

    assert first is None
    assert second is not None and second.status == "over_budget"
    assert second.cost_usd == pytest.approx(2.25)


async def test_progress_from_someone_else_counts_nothing(store: Store):
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")

    assert await record_progress(store, "grok", handoff.id, "not mine") == (None, None)
    current = await store.handoff(handoff.id)
    assert current is not None and current.steps == 0


def test_over_budget_says_which_limit():
    limits = {"max_steps": 2, "max_cost_usd": 1.0}

    assert over_budget(2, 1.0, limits) is None
    assert over_budget(3, 0.0, limits) == "used 3 steps, over its limit of 2"
    assert over_budget(1, 1.5, limits) == "cost $1.50, over its limit of $1.00"
    assert over_budget(100, 100.0, {}) is None


async def test_a_finished_handoff_keeps_its_outcome(store: Store):
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")
    outcome = {
        "summary": "Fixed it",
        "files_changed": ["app/login.py"],
        "commands_run": ["pytest"],
        "limitations": "None",
    }

    done = await store.complete_handoff("codex", handoff.id, "Fixed it", outcome=outcome)

    assert done is not None
    assert (done.status, done.outcome, done.deadline) == ("done", outcome, None)


async def test_a_handoff_held_for_approval_moves_on_when_its_agent_goes(store: Store):
    first = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")
    second = await hand_off(store, "Fix the signup bug", "needs the repo", role="coding")
    for handoff in (first, second):
        held = await request_approval(store, "codex", handoff.id, 1, "Patch it", ["src/a.py"], [])
        assert held is not None and held.status == "awaiting_approval"

    limited = await mark_limited(store, "codex")
    await store.set_agent_role("grok", "coding")
    await store.create_agent("codex-2", "Codex 2", "hash-codex-2", ["read", "write"], [])
    await store.set_agent_role("codex-2", "coding")
    await store.revoke_agent("grok")
    released = await release_agent(store, "grok")

    assert limited is not None and [h.agent_id for h in limited] == ["grok", "grok"]
    assert all(h.status == "open" and h.approval is None for h in limited)
    assert [(h.agent_id, h.assignment) for h in released] == [("codex-2", 3), ("codex-2", 3)]

"""Which connected agent gets a handoff, and what happens when an agent hits its usage limit.

Orin can't see an agent's quota: whoever runs the agent (the owner, or a launcher acting for
them) reports the limit. A limited agent's unfinished handoffs move to the next available
agent with their progress notes, or wait until one is free.

Each handoff keeps the role it was routed for, and only agents that fit that role take it (see
`orin.roles`): the role's preferred agent first, then its other agents, then generalists, each
group in the order they were connected. A handoff past its deadline is moved on once, then
taken back as timed out; one past its step or cost limit is taken back as over budget.

A role that needs approval holds each handoff once its agent sends a plan, until the owner
approves or rejects it; either way the handoff goes back to the agent with the decision.

An outside agent reached over A2A (see `orin.remote`) takes work like any other, except work
whose role needs approval: it can't send Orin a plan first. Its card may ask for a credential,
and it takes no work until the owner has set one.
"""

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from orin.card_text import UnsupportedSignIn, credential_scheme
from orin.db import (
    A2A_AGENT,
    ACTIVE_HANDOFF,
    AWAITING_APPROVAL,
    AWAITING_INPUT,
    OVER_BUDGET,
    TIMED_OUT,
    UNFINISHED_HANDOFF,
    WAITING,
    WRITE_SCOPE,
    Agent,
    Handoff,
    Store,
)
from orin.guardrails import breaches
from orin.record import track_records
from orin.roles import Role, fits, limits_for, load_roles, over_budget, rank
from orin.trust import expired, month_window

# How long an agent stays limited when the report gives no reset time.
DEFAULT_LIMIT = timedelta(hours=1)
# A held handoff moves on too when its agent goes; its plan (or its question) is dropped and
# the next agent starts afresh.
MOVABLE = (*ACTIVE_HANDOFF, AWAITING_APPROVAL, AWAITING_INPUT)
# Bounds on one call's work: re-routes of a single handoff, waiting handoffs dispatched.
MAX_MOVES = 5
DISPATCH_BATCH = 100


class NoAgent(Exception):
    """The handoff can't go to the requested agent, or there is no agent at all."""


@dataclass(frozen=True)
class AgentStatus:
    available: bool
    reason: str | None = None


def utcnow() -> datetime:
    return datetime.now(UTC)


NEEDS_CREDENTIAL = "waiting for the API key or token its card asks for"


def sign_in_blocker(agent: Agent) -> str | None:
    """Why Orin can't sign in to an A2A agent yet; None when it can (or needn't)."""
    if agent.kind != A2A_AGENT:
        return None
    try:
        scheme = credential_scheme(json.loads(agent.card or "{}"))
    except UnsupportedSignIn as error:
        return str(error)
    if scheme is not None and agent.credential_at is None:
        return NEEDS_CREDENTIAL
    return None


def agent_status(agent: Agent, at: datetime) -> AgentStatus:
    if agent.revoked_at is not None:
        return AgentStatus(False, "revoked")
    if blocker := sign_in_blocker(agent):
        return AgentStatus(False, blocker)
    if expired(agent.expires_at, at):
        return AgentStatus(False, "its token expired")
    if not agent.subscribed:
        return AgentStatus(False, "not subscribed")
    if WRITE_SCOPE not in agent.scopes:
        return AgentStatus(False, "read-only, can't finish handoffs")
    if agent.limited_until is not None and datetime.fromisoformat(agent.limited_until) > at:
        reason = f"usage limit until {agent.limited_until}"
        if agent.limited_reason:
            reason += f" ({agent.limited_reason})"
        return AgentStatus(False, reason)
    return AgentStatus(True)


def takes(agent: Agent, role: str | None, roles: dict[str, Role]) -> bool:
    """Whether the agent may take work of `role`: it fits the role, and an A2A agent (which
    can't send a plan) isn't given work whose role needs the owner's approval of one."""
    if not fits(agent, role):
        return False
    if agent.kind != A2A_AGENT:
        return True
    return not limits_for(roles, role or agent.role).get("needs_approval")


def refusal(agent: Agent, role: str | None) -> str:
    if not fits(agent, role):
        return f"{agent.id} takes {agent.role} work, not {role}"
    return f"{agent.id} is reached over A2A and can't send a plan, which {role} work needs approved"


async def pick_agent(
    store: Store,
    at: datetime,
    exclude: frozenset[str] = frozenset(),
    role: str | None = None,
    roles: dict[str, Role] | None = None,
) -> Agent | None:
    """The best available agent for `role` (see the module notes), skipping `exclude`.
    Among those of equal rank, the one with the better track record (see `orin.record`)."""
    roles = await load_roles(store) if roles is None else roles
    candidates = [
        agent
        for agent in await store.list_agents()
        if agent.id not in exclude
        and takes(agent, role, roles)
        and agent_status(agent, at).available
    ]
    # sorted() is stable, so each group keeps the order the agents were connected in.
    ranked = sorted(candidates, key=lambda agent: rank(agent, role, roles))
    if not ranked:
        return None
    best = rank(ranked[0], role, roles)
    tied = [agent for agent in ranked if rank(agent, role, roles) == best]
    if len(tied) == 1:
        return tied[0]
    # Among agents of equal standing, a better track record goes first (ties keep the order
    # they were connected in); the role's preferred agent and its own agents still come first.
    records = await track_records(store, [agent.id for agent in tied], at)
    return sorted(tied, key=lambda agent: -records[agent.id].score())[0]


def adoption(
    handoff_role: str | None, agent: Agent | None, roles: dict[str, Role]
) -> tuple[str, dict[str, Any]] | None:
    """A role-less handoff given to a specialist runs under the specialist's role and limits."""
    if handoff_role is not None or agent is None or agent.role is None:
        return None
    return agent.role, limits_for(roles, agent.role)


async def settle(store: Store, handoff: Handoff, at: datetime) -> Handoff:
    """Move an open handoff on if its agent became unavailable while it was being assigned.

    A limit report sets the limit before it scans the agent's handoffs, and an assignment is
    written before this check, so one of the two always sees the other.
    """
    for _ in range(MAX_MOVES):
        if handoff.status != "open":
            return handoff
        agent = await store.agent(handoff.agent_id)
        if agent is not None and agent_status(agent, at).available:
            return handoff
        held_by = handoff.agent_id
        roles = await load_roles(store)
        nxt = await pick_agent(
            store, at, exclude=frozenset({held_by}), role=handoff.role, roles=roles
        )
        changed = await store.assign_handoff(
            handoff.id,
            nxt.id if nxt else None,
            f"{held_by} became unavailable",
            expect_statuses=ACTIVE_HANDOFF,
            expect_agent=held_by,
            expect_assignment=handoff.assignment,
            adopt=adoption(handoff.role, nxt, roles),
        )
        if changed is None:  # someone else moved or finished it meanwhile
            return await store.handoff(handoff.id) or handoff
        handoff = changed
    return handoff


async def available_agent(store: Store, agent_id: str, at: datetime) -> Agent:
    agent = await store.agent(agent_id)
    if agent is None:
        raise NoAgent(f"no agent {agent_id}")
    status = agent_status(agent, at)
    if not status.available:
        raise NoAgent(f"{agent_id} is unavailable: {status.reason}")
    return agent


async def hand_off(
    store: Store,
    task: str,
    reason: str,
    agent_id: str | None = None,
    context_refs: list[str] | None = None,
    at: datetime | None = None,
    role: str | None = None,
) -> Handoff:
    """A new handoff for `agent_id` (must be available and fit `role`), else the best available
    agent for `role`. It runs under the role's limits; with no role, under an agent's own role.

    With no agent available it is created waiting, assigned to the first connected agent that
    isn't revoked and fits the role, and the next dispatch gives it to whichever is free first.
    """
    at = at or utcnow()
    handoff_id = uuid.uuid4().hex
    refs = context_refs or []
    roles = await load_roles(store)
    if agent_id is not None:
        agent = await available_agent(store, agent_id, at)
        if not takes(agent, role, roles):
            raise NoAgent(refusal(agent, role))
        role = role or agent.role
    else:
        agent = await pick_agent(store, at, role=role, roles=roles)
        if agent is not None:
            role = role or agent.role
    limits = limits_for(roles, role)
    if agent is not None:
        created = await store.create_handoff(
            handoff_id, agent.id, task, reason, refs, role=role, limits=limits
        )
        return await settle(store, created, at)
    holder = next(
        (a for a in await store.list_agents() if a.revoked_at is None and takes(a, role, roles)),
        None,
    )
    if holder is None:
        raise NoAgent(f"no {role} agent is connected" if role else "no agents are connected")
    return await store.create_handoff(
        handoff_id, holder.id, task, reason, refs, status=WAITING, role=role, limits=limits
    )


async def reassign(
    store: Store, handoff_id: str, agent_id: str | None, reason: str, at: datetime | None = None
) -> Handoff | None:
    """Move an unfinished handoff to `agent_id` (must be available) or the next available
    agent (other than its current one, unless it is waiting); None if the handoff is finished,
    unknown, or changed meanwhile."""
    at = at or utcnow()
    handoff = await store.handoff(handoff_id)
    if handoff is None or handoff.status not in UNFINISHED_HANDOFF:
        return None
    roles = await load_roles(store)
    if agent_id is not None:
        agent = await available_agent(store, agent_id, at)
        if not takes(agent, handoff.role, roles):
            raise NoAgent(refusal(agent, handoff.role))
    else:
        # A waiting handoff only keeps its last agent's id; that agent may be free again.
        skip = frozenset() if handoff.status == WAITING else frozenset({handoff.agent_id})
        agent = await pick_agent(store, at, exclude=skip, role=handoff.role, roles=roles)
    changed = await store.assign_handoff(
        handoff_id,
        agent.id if agent else None,
        reason,
        expect_statuses=(handoff.status,),
        expect_agent=handoff.agent_id,
        expect_assignment=handoff.assignment,
        adopt=adoption(handoff.role, agent, roles),
    )
    return await settle(store, changed, at) if changed else None


async def mark_limited(
    store: Store,
    agent_id: str,
    until: datetime | None = None,
    reason: str | None = None,
    at: datetime | None = None,
) -> list[Handoff] | None:
    """Record that the agent hit its usage limit and move its unfinished handoffs on.

    Returns the moved handoffs (each open for another agent, or waiting), None if the agent
    is unknown.
    """
    at = at or utcnow()
    limit_end = until or at + DEFAULT_LIMIT
    if not await store.set_agent_limit(agent_id, limit_end.isoformat(), reason):
        return None
    why = f"{agent_id} hit its usage limit"
    roles = await load_roles(store)
    moved = []
    for handoff in await store.handoffs_of(agent_id, MOVABLE):
        # A limit cleared (or replaced) meanwhile means this report is stale: keep the rest.
        current = await store.agent(agent_id)
        if current is None or current.limited_until != limit_end.isoformat():
            break
        agent = await pick_agent(
            store, at, exclude=frozenset({agent_id}), role=handoff.role, roles=roles
        )
        changed = await store.assign_handoff(
            handoff.id,
            agent.id if agent else None,
            why,
            expect_statuses=MOVABLE,
            expect_agent=agent_id,
            expect_assignment=handoff.assignment,
            adopt=adoption(handoff.role, agent, roles),
        )
        if changed is not None:
            moved.append(await settle(store, changed, at))
    return moved


async def release_agent(
    store: Store, agent_id: str, at: datetime | None = None, why: str | None = None
) -> list[Handoff]:
    """Move a revoked (or expired) agent's unfinished work on, so nothing waits for it."""
    at = at or utcnow()
    roles = await load_roles(store)
    moved = []
    for handoff in await store.handoffs_of(agent_id, MOVABLE):
        agent = await pick_agent(
            store, at, exclude=frozenset({agent_id}), role=handoff.role, roles=roles
        )
        # Only the assignment scanned here: if it moved meanwhile, it stays where it went.
        changed = await store.assign_handoff(
            handoff.id,
            agent.id if agent else None,
            why or f"{agent_id} was revoked",
            expect_statuses=MOVABLE,
            expect_agent=agent_id,
            expect_assignment=handoff.assignment,
            adopt=adoption(handoff.role, agent, roles),
        )
        if changed is not None:
            moved.append(await settle(store, changed, at))
    return moved


async def release_expired(store: Store, at: datetime | None = None) -> list[Handoff]:
    """Move on the unfinished work of agents whose token expired: they can't finish it."""
    at = at or utcnow()
    moved = []
    for agent in await store.list_agents():
        if agent.revoked_at is None and expired(agent.expires_at, at):
            moved += await release_agent(store, agent.id, at, f"{agent.id}'s token expired")
    return moved


async def check_spending(
    store: Store, agent_id: str, at: datetime | None = None
) -> tuple[str, list[Handoff]] | None:
    """When the agent has spent more than its monthly cap, mark it limited until the month
    ends, so its unfinished work moves on. Returns why and what moved; None if it is under its
    cap, has none, or is already limited for it."""
    at = at or utcnow()
    agent = await store.agent(agent_id)
    if agent is None or agent.monthly_cap_usd is None:
        return None
    start, following = month_window(at)
    spent = await store.agent_spend(agent_id, start.isoformat())
    if spent <= agent.monthly_cap_usd:
        return None
    if agent.limited_until is not None and agent.limited_until >= following.isoformat():
        return None
    why = f"spent ${spent:.2f} this month, over its cap of ${agent.monthly_cap_usd:.2f}"
    moved = await mark_limited(store, agent_id, following, why, at)
    return why, moved or []


async def clear_limit(store: Store, agent_id: str, at: datetime | None = None) -> bool:
    """The agent is usable again; waiting handoffs are dispatched. False if it is unknown."""
    if not await store.set_agent_limit(agent_id, None, None):
        return False
    await dispatch_waiting(store, at)
    return True


async def dispatch_waiting(store: Store, at: datetime | None = None) -> list[Handoff]:
    """Give each waiting handoff, oldest first, to the first available agent."""
    at = at or utcnow()
    assigned = []
    roles = await load_roles(store)
    # Handoffs no free agent fits stay waiting, so skip past them to reach later ones.
    skipped = 0
    while True:
        batch = await store.list_handoffs(
            [WAITING], DISPATCH_BATCH, oldest_first=True, offset=skipped
        )
        for handoff in batch:
            agent = await pick_agent(store, at, role=handoff.role, roles=roles)
            changed = None
            if agent is not None:
                changed = await store.assign_handoff(
                    handoff.id,
                    agent.id,
                    "an agent became available",
                    expect_statuses=(WAITING,),
                    expect_assignment=handoff.assignment,
                    adopt=adoption(handoff.role, agent, roles),
                )
            if changed is None:
                skipped += 1
            else:
                assigned.append(await settle(store, changed, at))
        if len(batch) < DISPATCH_BATCH:
            return assigned


async def expire_overdue(store: Store, at: datetime | None = None) -> list[Handoff]:
    """Move on each handoff past its deadline (once), or take it back as timed out.

    Either way its assignment changes, so the late agent's progress and completion are refused.
    """
    at = at or utcnow()
    changed: list[Handoff] = []
    for handoff in await store.overdue_handoffs(at.isoformat(), DISPATCH_BATCH):
        minutes = handoff.limits.get("timeout_minutes")
        why = f"{handoff.agent_id} ran past its {minutes}-minute timeout"
        if handoff.timeouts == 0:
            roles = await load_roles(store)
            nxt = await pick_agent(
                store, at, exclude=frozenset({handoff.agent_id}), role=handoff.role, roles=roles
            )
            moved = await store.assign_handoff(
                handoff.id,
                nxt.id if nxt else None,
                why,
                expect_statuses=ACTIVE_HANDOFF,
                expect_agent=handoff.agent_id,
                expect_assignment=handoff.assignment,
                timed_out=True,
                adopt=adoption(handoff.role, nxt, roles),
            )
            if moved is not None:
                changed.append(await settle(store, moved, at))
        else:
            taken = await store.take_back_handoff(
                handoff.id, TIMED_OUT, why + " again", handoff.assignment
            )
            if taken is not None:
                changed.append(taken)
    return changed


async def record_progress(
    store: Store,
    agent_id: str,
    handoff_id: str,
    note: str,
    assignment: int | None = None,
    cost_usd: float = 0.0,
) -> tuple[int | None, Handoff | None]:
    """Save a progress note; returns its cursor (None if the handoff isn't the agent's) and,
    when this step took the handoff past its step or cost limit, the handoff taken back."""
    cursor = await store.add_handoff_progress(agent_id, handoff_id, note, assignment, cost_usd)
    if cursor is None:
        return None, None
    handoff = await store.handoff(handoff_id)
    if handoff is None:
        return cursor, None
    why = over_budget(handoff.steps, handoff.cost_usd, handoff.limits)
    if why is None:
        return cursor, None
    taken = await store.take_back_handoff(handoff_id, OVER_BUDGET, why, handoff.assignment)
    return cursor, taken


def needs_approval(handoff: Handoff) -> bool:
    """Whether the agent still has to get a plan approved before it may finish."""
    if not handoff.limits.get("needs_approval"):
        return False
    return (handoff.approval or {}).get("state") != "approved"


async def request_approval(
    store: Store,
    agent_id: str,
    handoff_id: str,
    assignment: int,
    summary: str,
    files: list[str],
    commands: list[str],
) -> Handoff | None:
    """Hold the agent's handoff until the owner decides on its plan. The plan is checked against
    the role's allowlists first, so the owner sees what it would breach. None if the handoff
    isn't the agent's active one."""
    handoff = await store.handoff(handoff_id)
    if handoff is None:
        return None
    approval = {
        "state": "pending",
        "summary": summary,
        "files": files,
        "commands": commands,
        "breaches": breaches(handoff.limits, commands, files),
        "requested_at": utcnow().isoformat(),
    }
    return await store.hold_for_approval(agent_id, handoff_id, assignment, approval)


async def decide_approval(
    store: Store, handoff_id: str, approve: bool, note: str | None = None
) -> Handoff | None:
    """The owner's yes or no to a held handoff's plan; None if it isn't waiting on one."""
    handoff = await store.handoff(handoff_id)
    if handoff is None or handoff.status != AWAITING_APPROVAL or handoff.approval is None:
        return None
    approval = {
        **handoff.approval,
        "state": "approved" if approve else "rejected",
        "note": note,
        "decided_at": utcnow().isoformat(),
    }
    return await store.decide_approval(handoff_id, approval, handoff.assignment)

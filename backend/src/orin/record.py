"""Each agent's track record and activity, computed from handoffs and the event log (no table
of their own), over the last 90 days.

A finished handoff only says the agent finished, so the owner's rating counts too. Poor
outcomes are work rated poor, failed, timed out (taken back, or moved on after a timeout) or
over budget. An agent with POOR_IN_A_ROW of them in a row is flagged; Orin never pauses it on
its own. Among agents of equal standing (the same rank for the handoff's role), a better
record goes first; the owner's role choices always come first. The router may read a short
summary Orin computes here, never text an agent wrote.
"""

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from orin.db import (
    FAILED,
    HANDOFF_MOVED,
    OVER_BUDGET,
    TIMED_OUT,
    Handoff,
    LoggedEvent,
    Store,
)

WINDOW = timedelta(days=90)
POOR_IN_A_ROW = 3
ACTIVITY_LIMIT = 100
# Events read for one page of activity at most, so a quiet agent's page stays quick.
ACTIVITY_SCAN = 1000
ACTIVITY_BATCH = 200
# Events about handoffs, logged by Orin, that name the agent in their payload.
HANDOFF_EVENTS = (
    "handoff_created",
    "handoff_assigned",
    "handoff_sent",
    "handoff_taken_back",
    "handoff_cancelled",
    "handoff_held",
    "handoff_decided",
    "handoff_resumed",
    "handoff_rated",
)
POOR_ENDS = (FAILED, TIMED_OUT, OVER_BUDGET)


@dataclass(frozen=True)
class Record:
    finished: int = 0
    failed: int = 0
    # Taken back as timed out, plus moves on after a timeout.
    timed_out: int = 0
    over_budget: int = 0
    cancelled: int = 0
    # Moves for any other reason (a limit, a revoke, the owner reassigning it).
    moved: int = 0
    # Finished handoffs that went outside the role's guardrails.
    breaches: int = 0
    plans_rejected: int = 0
    good: int = 0
    poor: int = 0
    median_minutes: float | None = None
    total_cost_usd: float = 0.0
    average_cost_usd: float | None = None
    poor_in_a_row: int = 0
    # What started the current run of poor outcomes, so the owner is told once per run.
    poor_since: str | None = None
    window_days: int = WINDOW.days

    @property
    def flagged(self) -> bool:
        return self.poor_in_a_row >= POOR_IN_A_ROW

    def score(self) -> int:
        """Higher is better; only compared between agents of equal standing."""
        bad = self.failed + self.timed_out + self.over_budget
        return (
            2 * self.good
            + self.finished
            - 3 * self.poor
            - 2 * bad
            - self.breaches
            - self.plans_rejected
        )

    def summary(self) -> str:
        """A few words for the router and the CLI, from counts only."""
        parts = [
            (self.finished, "done"),
            (self.good, "rated good"),
            (self.poor, "rated poor"),
            (self.failed, "failed"),
            (self.timed_out, "timed out"),
            (self.over_budget, "over budget"),
            (self.moved, "moved on"),
        ]
        said = [f"{count} {words}" for count, words in parts if count]
        return ", ".join(said) if said else "no finished work yet"

    def flag(self) -> str | None:
        if not self.flagged:
            return None
        return (
            f"{self.poor_in_a_row} poor outcomes in a row. Consider pausing it (set a limit) or"
            " revoking it."
        )

    def out(self) -> dict[str, Any]:
        return {
            "finished": self.finished,
            "failed": self.failed,
            "timed_out": self.timed_out,
            "over_budget": self.over_budget,
            "cancelled": self.cancelled,
            "moved": self.moved,
            "breaches": self.breaches,
            "plans_rejected": self.plans_rejected,
            "good": self.good,
            "poor": self.poor,
            "median_minutes": self.median_minutes,
            "total_cost_usd": round(self.total_cost_usd, 4),
            "average_cost_usd": (
                round(self.average_cost_usd, 4) if self.average_cost_usd is not None else None
            ),
            "poor_in_a_row": self.poor_in_a_row,
            "window_days": self.window_days,
            "summary": self.summary(),
        }


@dataclass
class _Outcome:
    at: str
    poor: bool
    key: str


@dataclass
class _Shared:
    """The events every agent's record reads, fetched once for several agents."""

    moves: dict[str, list[LoggedEvent]] = field(default_factory=dict)
    rejected: dict[str, int] = field(default_factory=dict)


async def _shared(store: Store, since: str) -> _Shared:
    shared = _Shared()
    for event in await store.events_since((HANDOFF_MOVED, "handoff_decided"), since):
        if event.type == HANDOFF_MOVED:
            shared.moves.setdefault(event.source, []).append(event)
        elif event.payload.get("decision") == "rejected":
            agent = str(event.payload.get("from") or "")
            shared.rejected[agent] = shared.rejected.get(agent, 0) + 1
    return shared


def _minutes(handoff: Handoff) -> float | None:
    start = handoff.picked_up_at or handoff.created_at
    if not handoff.done_at or not start:
        return None
    taken = datetime.fromisoformat(handoff.done_at) - datetime.fromisoformat(start)
    return round(taken.total_seconds() / 60, 1)


async def _record(store: Store, agent_id: str, since: str, shared: _Shared) -> Record:
    handoffs = await store.agent_handoffs(agent_id, since)
    counts: dict[str, int] = {}
    outcomes: list[_Outcome] = []
    minutes: list[float] = []
    breaches = good = poor = 0
    for handoff in handoffs:
        counts[handoff.status] = counts.get(handoff.status, 0) + 1
        if handoff.rating == "good":
            good += 1
        elif handoff.rating == "poor":
            poor += 1
        if handoff.status == "done":
            if (handoff.outcome or {}).get("breaches"):
                breaches += 1
            if (taken := _minutes(handoff)) is not None:
                minutes.append(taken)
        if handoff.status == "done" or handoff.status in POOR_ENDS:
            bad = handoff.status in POOR_ENDS or handoff.rating == "poor"
            outcomes.append(_Outcome(handoff.done_at or handoff.created_at, bad, handoff.id))
    moved_after_timeout = moved = 0
    for event in shared.moves.get(agent_id, []):
        if event.payload.get("timed_out"):
            moved_after_timeout += 1
            outcomes.append(_Outcome(event.created_at, True, f"moved:{event.cursor}"))
        else:
            moved += 1
    outcomes.sort(key=lambda outcome: outcome.at)
    in_a_row, since_key = 0, None
    for outcome in reversed(outcomes):
        if not outcome.poor:
            break
        in_a_row += 1
        since_key = outcome.key
    finished = counts.get("done", 0)
    spent = await store.agent_spend(agent_id, since)
    return Record(
        finished=finished,
        failed=counts.get(FAILED, 0),
        timed_out=counts.get(TIMED_OUT, 0) + moved_after_timeout,
        over_budget=counts.get(OVER_BUDGET, 0),
        cancelled=counts.get("cancelled", 0),
        moved=moved,
        breaches=breaches,
        plans_rejected=shared.rejected.get(agent_id, 0),
        good=good,
        poor=poor,
        median_minutes=statistics.median(minutes) if minutes else None,
        total_cost_usd=spent,
        average_cost_usd=spent / finished if finished else None,
        poor_in_a_row=in_a_row,
        poor_since=since_key,
    )


async def track_records(store: Store, agent_ids: list[str], at: datetime) -> dict[str, Record]:
    """The records of `agent_ids` over the last WINDOW."""
    if not agent_ids:
        return {}
    since = (at - WINDOW).isoformat()
    shared = await _shared(store, since)
    return {agent_id: await _record(store, agent_id, since, shared) for agent_id in agent_ids}


async def track_record(store: Store, agent_id: str, at: datetime) -> Record:
    return (await track_records(store, [agent_id], at))[agent_id]


async def flag_notice(store: Store, agent_id: str, name: str, at: datetime) -> str | None:
    """What to tell the owner when the agent has just been flagged; None if it isn't, or
    they were already told about this run of poor outcomes."""
    record = await track_record(store, agent_id, at)
    if not record.flagged or record.poor_since is None:
        return None
    if not await store.kv_claim(f"agent:{agent_id}:flagged:{record.poor_since}", at.isoformat()):
        return None
    return (
        f"{name} has had {record.poor_in_a_row} poor outcomes in a row ({record.summary()} in"
        f" the last {WINDOW.days} days). Consider pausing it with a limit or revoking it on the"
        " board. Orin keeps giving it work until you decide."
    )


# --- activity


@dataclass(frozen=True)
class ActivityItem:
    cursor: int
    kind: str
    created_at: str
    text: str
    handoff_id: str | None = None


def _describe(agent_id: str, event: LoggedEvent) -> str | None:
    """The event in Orin's own words, from fields Orin wrote; None when it isn't about the
    agent. Text an agent wrote (notes, progress, results) is never shown."""
    payload = event.payload
    kind = event.type
    mine = event.source == agent_id
    if kind == "mcp_call" and mine:
        return f"Called {payload.get('tool', 'a tool')}"
    if kind == "handoff_progress" and mine:
        return "Reported progress on a handoff"
    if kind in ("note", "held_note") and mine:
        return "Saved a note, held for review" if kind == "held_note" else "Saved a note"
    if kind in ("conversation", "held_conversation") and mine:
        if (payload.get("route") or {}).get("asked_by") == agent_id:
            return "Asked Orin a question over A2A"
        if (payload.get("route") or {}).get("routed_by") == "handoff":
            return "Finished a handoff" + (", held for review" if kind != "conversation" else "")
        return "Logged a conversation"
    if kind == HANDOFF_MOVED and mine:
        cause = "after a timeout" if payload.get("timed_out") else "to another agent"
        if payload.get("to") is None:
            cause = "back to waiting" + (" after a timeout" if payload.get("timed_out") else "")
        return f"A handoff moved on {cause}"
    if kind == "a2a_push" and mine:
        return f"Pushed an update ({payload.get('state') or 'no state'})"
    if kind == "handoff_created" and payload.get("to") == agent_id:
        waiting = payload.get("status") == "waiting"
        return "Will get a handoff once it is free" if waiting else "Was given a handoff"
    if kind == "handoff_assigned" and payload.get("to") == agent_id:
        return "Was given a handoff"
    if kind == "handoff_sent" and payload.get("to") == agent_id:
        return "Was sent a handoff over A2A"
    held_by = payload.get("from") == agent_id
    if kind == "handoff_taken_back" and held_by:
        return f"A handoff was taken back ({str(payload.get('status', '')).replace('_', ' ')})"
    if kind == "handoff_cancelled" and held_by:
        return "The owner cancelled a handoff"
    if kind == "handoff_held" and held_by:
        return "A handoff is waiting on the owner"
    if kind == "handoff_decided" and held_by:
        return f"The owner {payload.get('decision', 'decided on')} its plan"
    if kind == "handoff_resumed" and held_by:
        return "Went back to work after the owner's answer"
    if kind == "handoff_rated" and payload.get("agent") == agent_id:
        return f"The owner rated its work {payload.get('rating')}"
    return None


async def activity(
    store: Store, agent_id: str, before: int | None, limit: int
) -> tuple[list[ActivityItem], int | None]:
    """The agent's latest activity before cursor `before`, newest first, and the cursor to
    pass for the next page (None at the end)."""
    items: list[ActivityItem] = []
    scanned = 0
    cursor = before
    while len(items) < limit and scanned < ACTIVITY_SCAN:
        batch = await store.events_page(agent_id, HANDOFF_EVENTS, cursor, ACTIVITY_BATCH)
        if not batch:
            return items, None
        for event in batch:
            scanned += 1
            cursor = event.cursor
            text = _describe(agent_id, event)
            if text is not None:
                handoff = event.payload.get("handoff_id")
                items.append(
                    ActivityItem(
                        event.cursor,
                        event.type,
                        event.created_at,
                        text,
                        str(handoff) if handoff else None,
                    )
                )
                if len(items) == limit:
                    return items, event.cursor
        if len(batch) < ACTIVITY_BATCH:
            return items, None
    return items, cursor

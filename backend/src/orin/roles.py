"""Agent roles: what kind of work an agent takes, and the limits a handoff of that kind runs under.

The owner sets roles with `scripts/agent.py`; they are kept as one JSON value in the store.
An agent with no role is a generalist: it takes work of any role when no agent of that role is
free, and work with no role at all ahead of specialists. An agent with a role never takes
another role's work, and takes role-less work, under its own role, only when no generalist is free.
"""

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from orin.db import Agent, Store

ROLES_KEY = "roles"
# A handoff with no role, or a role that sets no timeout, runs out after this long.
DEFAULT_TIMEOUT_MINUTES = 240
ROLE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


@dataclass(frozen=True)
class Role:
    name: str
    description: str = ""
    # Picked first for this role's work when it's free, e.g. Codex for coding.
    preferred_agent: str | None = None
    # How the preferred agent should run it, e.g. "high reasoning effort" or "Opus".
    setup: str = ""
    # What an agent may do on this role's work, sent with each handoff.
    actions: list[str] = field(default_factory=list)
    timeout_minutes: int | None = None
    max_steps: int | None = None
    max_cost_usd: float | None = None
    # Guardrails (see orin.guardrails). None sets no limit; [] allows nothing.
    allowed_commands: list[str] | None = None
    allowed_paths: list[str] | None = None
    # The agent sends its plan with `request_approval` and waits for the owner's yes.
    needs_approval: bool = False

    def limits(self) -> dict[str, Any]:
        return {
            "timeout_minutes": self.timeout_minutes or DEFAULT_TIMEOUT_MINUTES,
            "max_steps": self.max_steps,
            "max_cost_usd": self.max_cost_usd,
            "actions": list(self.actions),
            "setup": self.setup,
            "allowed_commands": self.allowed_commands,
            "allowed_paths": self.allowed_paths,
            "needs_approval": self.needs_approval,
        }


def default_limits() -> dict[str, Any]:
    return {"timeout_minutes": DEFAULT_TIMEOUT_MINUTES}


async def load_roles(store: Store) -> dict[str, Role]:
    raw = await store.kv_get(ROLES_KEY)
    if not raw:
        return {}
    return {name: Role(**fields) for name, fields in json.loads(raw).items()}


async def save_roles(store: Store, roles: dict[str, Role]) -> None:
    await store.kv_set(ROLES_KEY, json.dumps({name: asdict(r) for name, r in roles.items()}))


def limits_for(roles: dict[str, Role], role: str | None) -> dict[str, Any]:
    found = roles.get(role) if role else None
    return found.limits() if found else default_limits()


def fits(agent: Agent, role: str | None) -> bool:
    """Whether the agent may take work of `role` at all."""
    return role is None or agent.role is None or agent.role == role


def rank(agent: Agent, role: str | None, roles: dict[str, Role]) -> int:
    """Lower goes first: the role's preferred agent, then its other agents, then generalists.

    Work with no role goes to generalists first, so a specialist takes it only when no
    generalist is free.
    """
    if role is None:
        return 0 if agent.role is None else 1
    found = roles.get(role)
    if found and found.preferred_agent == agent.id:
        return 0
    if agent.role == role:
        return 1
    return 2


def over_budget(steps: int, cost_usd: float, limits: dict[str, Any]) -> str | None:
    """Why a handoff has used more than its limits allow, or None."""
    max_steps = limits.get("max_steps")
    max_cost = limits.get("max_cost_usd")
    if max_steps is not None and steps > max_steps:
        return f"used {steps} steps, over its limit of {max_steps}"
    if max_cost is not None and cost_usd > max_cost:
        return f"cost ${cost_usd:.2f}, over its limit of ${max_cost:.2f}"
    return None

"""The job search's applications: openings Orin found, scored, and drafted for the owner.

A small sealed index (`applications`) holds each application's opening, score and status, and
each draft and posting text sits under its own sealed key, so a status change doesn't rewrite
every draft. Orin drafts; the owner reviews, sends and marks an application as applied.
"""

import json
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Literal

from orin.db import Store
from orin.kvlist import change_list, load_list
from orin.openings import Opening

INDEX_KEY = "applications"
MAX_APPLICATIONS = 300
Status = Literal["new", "drafted", "applied", "dismissed"]
# The owner's own steps; `new` and `drafted` are Orin's.
OWNER_STATUSES = ("applied", "dismissed")


def draft_key(application_id: str) -> str:
    return f"application:{application_id}:draft"


def posting_key(application_id: str) -> str:
    return f"application:{application_id}:posting"


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


class ApplicationsBusy(RuntimeError):
    """The application list kept changing underneath a change; try again."""


class ApplicationError(Exception):
    """An application that can't be changed as asked; the message says why."""


@dataclass(frozen=True)
class Application:
    id: str
    source: str
    external_id: str
    title: str
    company: str
    location: str
    remote: bool
    url: str
    posted_at: str
    employment_type: str
    created_at: str
    updated_at: str
    # 0 to 100, how well it fits the CV and preferences; None until scored.
    score: int | None = None
    reason: str = ""
    status: Status = "new"


@dataclass(frozen=True)
class Draft:
    cv: str
    cover_letter: str


async def load(store: Store) -> list[Application]:
    return await load_list(store, INDEX_KEY, Application)


async def change(
    store: Store, apply: Callable[[list[Application]], list[Application] | None]
) -> bool:
    return await change_list(
        store,
        INDEX_KEY,
        Application,
        apply,
        lambda: ApplicationsBusy("the application list kept changing; try again"),
    )


async def find(store: Store, application_id: str) -> Application | None:
    return next((a for a in await load(store) if a.id == application_id), None)


async def add_openings(store: Store, openings: list[Opening]) -> list[Application]:
    """New applications for openings just found, their posting text kept for scoring and
    drafting. Past MAX_APPLICATIONS, the oldest finished ones make room, then the oldest that
    were never drafted."""
    if not openings:
        return []
    now = utcnow()
    added = [
        Application(
            id=uuid.uuid4().hex[:12],
            source=o.source,
            external_id=o.external_id,
            title=o.title,
            company=o.company,
            location=o.location,
            remote=o.remote,
            url=o.url,
            posted_at=o.posted_at,
            employment_type=o.employment_type,
            created_at=now,
            updated_at=now,
        )
        for o in openings
    ]
    for application, opening in zip(added, openings, strict=True):
        await store.kv_set(posting_key(application.id), opening.description)
    dropped: list[Application] = []

    def apply(current: list[Application]) -> list[Application]:
        dropped.clear()
        extra = len(current) + len(added) - MAX_APPLICATIONS
        if extra > 0:
            # Finished ones go first, then the oldest still new; drafts the owner may still
            # want, and the openings just found, stay.
            order = {"applied": 0, "dismissed": 0, "new": 1}
            removable = sorted(
                (a for a in current if a.status in order),
                key=lambda a: (order[a.status], a.updated_at),
            )
            dropped.extend(removable[:extra])
        gone = {a.id for a in dropped}
        return [*(a for a in current if a.id not in gone), *added]

    await change(store, apply)
    for application in dropped:
        await _forget(store, application.id)
    return added


async def set_scores(store: Store, scores: dict[str, tuple[int, str]]) -> None:
    now = utcnow()

    def apply(current: list[Application]) -> list[Application]:
        return [
            replace(a, score=scores[a.id][0], reason=scores[a.id][1], updated_at=now)
            if a.id in scores
            else a
            for a in current
        ]

    await change(store, apply)


async def posting(store: Store, application_id: str) -> str:
    return await store.kv_get(posting_key(application_id)) or ""


async def draft(store: Store, application_id: str) -> Draft | None:
    raw = await store.kv_get(draft_key(application_id))
    return Draft(**json.loads(raw)) if raw else None


async def save_draft(store: Store, application_id: str, new: Draft) -> Application:
    """Keep a draft (Orin's or the owner's edit); a new application becomes `drafted`."""
    changed: list[Application] = []

    def apply(current: list[Application]) -> list[Application] | None:
        changed.clear()
        for index, a in enumerate(current):
            if a.id == application_id:
                status: Status = "drafted" if a.status == "new" else a.status
                changed.append(replace(a, status=status, updated_at=utcnow()))
                return [*current[:index], changed[0], *current[index + 1 :]]
        return None

    if await find(store, application_id) is None:
        raise ApplicationError("no such application")
    await store.kv_set(draft_key(application_id), json.dumps(asdict(new)))
    if not await change(store, apply):
        await store.kv_delete(draft_key(application_id))  # deleted meanwhile
        raise ApplicationError("no such application")
    return changed[0]


async def set_status(store: Store, application_id: str, status: Status) -> Application:
    if status not in OWNER_STATUSES:
        raise ApplicationError(f"you can mark an application as {' or '.join(OWNER_STATUSES)}")
    changed: list[Application] = []

    def apply(current: list[Application]) -> list[Application] | None:
        changed.clear()
        for index, a in enumerate(current):
            if a.id == application_id:
                changed.append(replace(a, status=status, updated_at=utcnow()))
                return [*current[:index], changed[0], *current[index + 1 :]]
        return None

    if not await change(store, apply):
        raise ApplicationError("no such application")
    return changed[0]


async def delete(store: Store, application_id: str) -> bool:
    def apply(current: list[Application]) -> list[Application] | None:
        kept = [a for a in current if a.id != application_id]
        return kept if len(kept) < len(current) else None

    if not await change(store, apply):
        return False
    await _forget(store, application_id)
    return True


async def _forget(store: Store, application_id: str) -> None:
    await store.kv_delete(draft_key(application_id))
    await store.kv_delete(posting_key(application_id))

"""Reminders: a short text and a time, sent to the owner once when it comes due.

Reminders are kept as one JSON value in the key-value store, like jobs. The cron route
(`/api/cron/jobs`) sends the ones that are due through Telegram. Each send first claims
`reminder:<id>:<due time>`, so a reminder goes out once even when the route runs twice; a
snoozed reminder has a new due time, so it can go out again.

Times are stored in UTC. The owner's time zone (the profile's `timezone`, else ORIN_TIMEZONE)
is used to read times like "5pm" and to show them back.
"""

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from orin.config import Settings
from orin.db import Store

REMINDERS_KEY = "reminders"
MAX_REMINDERS = 500
MAX_TEXT = 500
# Sent reminders are kept this long for the list, then dropped.
KEEP_SENT = 50
# Bounds one cron call, so it stays short; the rest go out on the next call.
SENDS_PER_CALL = 20


class ReminderError(Exception):
    """A reminder that can't be saved as asked (in the past, too many, unknown id)."""


@dataclass(frozen=True)
class Reminder:
    id: str
    text: str
    # When it is due, ISO 8601 in UTC.
    due_at: str
    created_at: str
    sent_at: str | None = None
    # Whether a channel took it when it was sent; False when Telegram isn't set up.
    delivered: bool = False

    @property
    def due(self) -> datetime:
        return datetime.fromisoformat(self.due_at)


def utcnow() -> datetime:
    return datetime.now(UTC)


async def owner_zone(store: Store, settings: Settings) -> ZoneInfo:
    """The owner's time zone: the profile's `timezone`, else ORIN_TIMEZONE, else UTC."""
    for name in ((await store.profile()).get("timezone"), settings.orin_timezone):
        if name:
            try:
                return ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                continue
    return ZoneInfo("UTC")


async def load_reminders(store: Store) -> list[Reminder]:
    raw = await store.kv_get(REMINDERS_KEY)
    return [Reminder(**fields) for fields in json.loads(raw)] if raw else []


class RemindersBusy(RuntimeError):
    """The reminder list kept changing underneath a change; try again."""


SWAP_TRIES = 20


async def change_reminders(
    store: Store, change: Callable[[list[Reminder]], list[Reminder] | None]
) -> bool:
    """Apply `change` to the reminder list atomically: if the list changed meanwhile, read it
    again and redo the change, so two changes at once never undo each other. False if `change`
    returned None (nothing to do)."""
    for _ in range(SWAP_TRIES):
        raw = await store.kv_get(REMINDERS_KEY)
        reminders = [Reminder(**fields) for fields in json.loads(raw)] if raw else []
        changed = change(reminders)
        if changed is None:
            return False
        if await store.kv_swap(REMINDERS_KEY, raw, json.dumps([asdict(r) for r in changed])):
            return True
    raise RemindersBusy("the reminder list kept changing; try again")


def pending(reminders: list[Reminder]) -> list[Reminder]:
    return sorted((r for r in reminders if r.sent_at is None), key=lambda r: r.due)


async def add_reminder(
    store: Store, text: str, at: datetime, now: datetime | None = None
) -> Reminder:
    now = now or utcnow()
    text = " ".join(text.split())
    if not text or len(text) > MAX_TEXT:
        raise ReminderError(f"a reminder is 1 to {MAX_TEXT} characters")
    if at.tzinfo is None:
        raise ReminderError("a reminder's time needs a time zone")
    if at <= now:
        raise ReminderError("that time has already passed")
    reminder = Reminder(
        id=uuid.uuid4().hex[:12],
        text=text,
        due_at=at.astimezone(UTC).isoformat(),
        created_at=now.isoformat(),
    )

    def change(reminders: list[Reminder]) -> list[Reminder] | None:
        return None if len(pending(reminders)) >= MAX_REMINDERS else [*reminders, reminder]

    if not await change_reminders(store, change):
        raise ReminderError(f"Orin keeps at most {MAX_REMINDERS} reminders")
    return reminder


async def snooze_reminder(
    store: Store, reminder_id: str, until: datetime, now: datetime | None = None
) -> Reminder:
    """Move a reminder to `until`; a sent one comes back as pending."""
    now = now or utcnow()
    if until.tzinfo is None or until <= now:
        raise ReminderError("snooze to a time that hasn't passed, with a time zone")
    moved: list[Reminder] = []

    def change(reminders: list[Reminder]) -> list[Reminder] | None:
        moved.clear()
        for index, reminder in enumerate(reminders):
            if reminder.id == reminder_id:
                moved.append(
                    replace(
                        reminder,
                        due_at=until.astimezone(UTC).isoformat(),
                        sent_at=None,
                        delivered=False,
                    )
                )
                return [*reminders[:index], moved[0], *reminders[index + 1 :]]
        return None

    if not await change_reminders(store, change):
        raise ReminderError("no such reminder")
    return moved[0]


async def delete_reminder(store: Store, reminder_id: str) -> bool:
    def change(reminders: list[Reminder]) -> list[Reminder] | None:
        kept = [r for r in reminders if r.id != reminder_id]
        return kept if len(kept) < len(reminders) else None

    return await change_reminders(store, change)


def when(reminder: Reminder, zone: ZoneInfo) -> str:
    """The due time in the owner's zone, as people say it: "Wed 16 Dec, 17:00 (Africa/Lagos)"."""
    return reminder.due.astimezone(zone).strftime(f"%a %d %b, %H:%M ({zone.key})")


async def send_due_reminders(
    store: Store, send: Callable[[str], Awaitable[bool]], at: datetime | None = None
) -> list[Reminder]:
    """Send every reminder due by `at`, each once, and mark it sent. Returns those sent."""
    at = at or utcnow()
    due = [r for r in pending(await load_reminders(store)) if r.due <= at][:SENDS_PER_CALL]
    sent: list[Reminder] = []
    for reminder in due:
        if not await store.kv_claim(f"reminder:{reminder.id}:{reminder.due_at}", at.isoformat()):
            continue  # another run took this one
        delivered = await send(f"Reminder: {reminder.text}")
        sent.append(replace(reminder, sent_at=at.isoformat(), delivered=delivered))
    if sent:
        # Mark them sent atomically: a reminder added, snoozed or marked by another run
        # meanwhile must survive this write.
        by_id = {(r.id, r.due_at): r for r in sent}

        def mark(reminders: list[Reminder]) -> list[Reminder]:
            current = [by_id.get((r.id, r.due_at), r) for r in reminders]
            done = sorted((r for r in current if r.sent_at), key=lambda r: r.sent_at or "")
            dropped = {r.id for r in done[:-KEEP_SENT]} if len(done) > KEEP_SENT else set()
            return [r for r in current if r.id not in dropped]

        await change_reminders(store, mark)
    return sent

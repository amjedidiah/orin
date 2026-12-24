"""Scheduled jobs: a prompt Orin runs on a cron schedule, or a task it hands to an agent.

A scheduler (Vercel Cron, or anything that can call a URL) calls the cron route; each call runs
every job whose latest schedule slot hasn't run yet. A slot runs once even if the route is called
twice, because each run first claims `job:<id>:run:<slot>` in the store.
"""

import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from orin.chat import Orchestrator, StepResult, gather_reply
from orin.db import Store
from orin.handoffs import NoAgent, hand_off, utcnow
from orin.router import AGENT_PREFIX
from orin.telegram import handoff_key, notify

logger = logging.getLogger(__name__)

JOBS_KEY = "jobs"
MAX_JOBS = 50
# Jobs run one after another inside one function call, so a call runs only so many.
RUNS_PER_CALL = 5
# How far back a schedule is searched for its latest slot (covers yearly schedules).
LOOKBACK_DAYS = 366
SUMMARY_CHARS = 500


class CronError(ValueError):
    """A schedule that isn't a valid five-field cron expression."""


FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31), ("month", 1, 12))
WEEKDAY = ("day of week", 0, 7)  # 0 and 7 are both Sunday


def _is_range(body: str) -> bool:
    start, dash, end = body.partition("-")
    return bool(dash) and start.isdigit() and end.isdigit()


def _field(text: str, name: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        body, _, step_text = part.partition("/")
        if len(body) > 5 or len(step_text) > 2:  # no field value needs more than two digits
            raise CronError(f"bad {name} field: {part[:20]}")
        if step_text and not step_text.isdigit():
            raise CronError(f"bad step in the {name} field: {part}")
        step = int(step_text) if step_text else 1
        if step < 1:
            raise CronError(f"the {name} step must be at least 1")
        if body == "*":
            start, end = low, high
        elif _is_range(body):
            start_text, _, end_text = body.partition("-")
            start, end = int(start_text), int(end_text)
        elif body.isdigit():
            start = int(body)
            end = high if step_text else start
        else:
            raise CronError(f"bad {name} field: {part}")
        if not (low <= start <= end <= high):
            raise CronError(f"the {name} field must be within {low}-{high}: {part}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 is Sunday
    any_day: bool
    any_weekday: bool

    @classmethod
    def parse(cls, expression: str) -> "Cron":
        parts = expression.split()
        if len(parts) != 5:
            raise CronError("a schedule has five fields: minute hour day-of-month month weekday")
        minutes, hours, days, months = (
            _field(text, *spec) for text, spec in zip(parts[:4], FIELDS, strict=True)
        )
        weekdays = frozenset(d % 7 for d in _field(parts[4], *WEEKDAY))
        return cls(minutes, hours, days, months, weekdays, parts[2] == "*", parts[4] == "*")

    def _matches_day(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        in_month = day.day in self.days
        in_week = (day.isoweekday() % 7) in self.weekdays
        # Cron's rule: with both day fields restricted, either one matching is enough.
        if self.any_day or self.any_weekday:
            return in_month and in_week
        return in_month or in_week

    def latest(self, at: datetime) -> datetime | None:
        """The latest slot at or before `at`, in `at`'s time zone; None within a year."""
        for back in range(LOOKBACK_DAYS + 1):
            day = (at - timedelta(days=back)).date()
            if not self._matches_day(day):
                continue
            for hour in sorted(self.hours, reverse=True):
                if back == 0 and hour > at.hour:
                    continue
                for minute in sorted(self.minutes, reverse=True):
                    if back == 0 and hour == at.hour and minute > at.minute:
                        continue
                    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=at.tzinfo)
        return None


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise CronError(f"unknown time zone {name}") from error


@dataclass(frozen=True)
class Job:
    id: str
    name: str
    schedule: str
    prompt: str
    timezone: str = "UTC"
    # Hand the prompt to this agent as a task, instead of answering it with a model.
    agent_id: str | None = None
    telegram: bool = False
    paused: bool = False
    created_at: str = field(default_factory=lambda: utcnow().isoformat())

    def due_slot(self, at: datetime) -> datetime | None:
        """The slot to run now, if the job's latest slot came after it was created."""
        slot = Cron.parse(self.schedule).latest(at.astimezone(zone(self.timezone)))
        if slot is None or slot < datetime.fromisoformat(self.created_at):
            return None
        return slot


def new_job(
    name: str,
    schedule: str,
    prompt: str,
    timezone: str = "UTC",
    agent_id: str | None = None,
    telegram: bool = False,
) -> Job:
    Cron.parse(schedule)
    zone(timezone)
    return Job(
        uuid.uuid4().hex, name, " ".join(schedule.split()), prompt, timezone, agent_id, telegram
    )


async def load_jobs(store: Store) -> list[Job]:
    raw = await store.kv_get(JOBS_KEY)
    return [Job(**fields) for fields in json.loads(raw)] if raw else []


async def save_jobs(store: Store, jobs: list[Job]) -> None:
    await store.kv_set(JOBS_KEY, json.dumps([asdict(job) for job in jobs]))


class JobsBusy(RuntimeError):
    """The job list kept changing underneath a change; try again."""


SWAP_TRIES = 20


async def change_jobs(store: Store, change: Callable[[list[Job]], list[Job] | None]) -> bool:
    """Apply `change` to the job list atomically: if the list changed meanwhile, read it again
    and redo the change, so two changes at once never undo each other. False if `change`
    returned None (nothing to do)."""
    for _ in range(SWAP_TRIES):
        raw = await store.kv_get(JOBS_KEY)
        jobs = [Job(**fields) for fields in json.loads(raw)] if raw else []
        changed = change(jobs)
        if changed is None:
            return False
        if await store.kv_swap(JOBS_KEY, raw, json.dumps([asdict(job) for job in changed])):
            return True
    raise JobsBusy("the job list kept changing; try again")


async def add_job(store: Store, job: Job) -> bool:
    """Add `job`; False if Orin already keeps `MAX_JOBS`."""
    return await change_jobs(store, lambda jobs: None if len(jobs) >= MAX_JOBS else [*jobs, job])


async def update_job(store: Store, job_id: str, **changes: Any) -> Job | None:
    updated: list[Job] = []

    def change(jobs: list[Job]) -> list[Job] | None:
        updated.clear()
        for index, job in enumerate(jobs):
            if job.id == job_id:
                updated.append(replace(job, **changes))
                return [*jobs[:index], updated[0], *jobs[index + 1 :]]
        return None

    return updated[0] if await change_jobs(store, change) else None


async def delete_job(store: Store, job_id: str) -> bool:
    def change(jobs: list[Job]) -> list[Job] | None:
        kept = [job for job in jobs if job.id != job_id]
        return kept if len(kept) < len(jobs) else None

    if not await change_jobs(store, change):
        return False
    await store.kv_delete(last_run_key(job_id))
    return True


def last_run_key(job_id: str) -> str:
    return f"job:{job_id}:last"


@dataclass(frozen=True)
class Run:
    job_id: str
    slot: str
    ran_at: str
    ok: bool
    summary: str
    conversation_id: str | None = None
    handoff_id: str | None = None
    sent_to_telegram: bool = False


async def last_run(store: Store, job_id: str) -> Run | None:
    raw = await store.kv_get(last_run_key(job_id))
    return Run(**json.loads(raw)) if raw else None


def _short(text: str) -> str:
    return text if len(text) <= SUMMARY_CHARS else text[: SUMMARY_CHARS - 1] + "…"


async def run_job(orchestrator: Orchestrator, job: Job, slot: datetime) -> Run:
    """Run one job now and keep its result in history (and the job's last run)."""
    store, settings = orchestrator.store, orchestrator.settings
    heading = f"Scheduled: {job.name}"
    conversation_id: str | None = None
    handoff_id: str | None = None
    # A handoff registered for Telegram gets its one message from handoff_finished.
    told_later = False
    if job.agent_id is not None:
        try:
            handoff = await hand_off(store, job.prompt, heading, agent_id=job.agent_id)
        except NoAgent as error:
            ok, text = False, f"Not handed off: {error}"
            step = StepResult(target=f"{AGENT_PREFIX}{job.agent_id}", error=text)
        else:
            handoff_id = handoff.id
            agent = await store.agent(handoff.agent_id)
            name = agent.name if agent else handoff.agent_id
            ok, text = True, f"Handed to {name}. Its result will show in Orin."
            step = StepResult(
                target=f"{AGENT_PREFIX}{handoff.agent_id}",
                served_by=name,
                output=f"Handed to {name}.",
                handoff_id=handoff.id,
            )
        # Saved like a chat turn, so every run shows in history and a handoff on the board.
        conversation_id = uuid.uuid4().hex
        route = {
            "target": step.target,
            "reason": heading,
            "alternatives": [],
            "steps": [{"target": step.target, "instruction": job.prompt}],
            "routed_by": "default",
        }
        await store.save_conversation(
            conversation_id, job.prompt, step.output or text, route, [step.record()]
        )
        if handoff_id and job.telegram and settings.telegram_owner_id is not None:
            # handoff_finished messages the owner once the agent finishes.
            await store.kv_set(handoff_key(handoff_id), str(settings.telegram_owner_id))
            told_later = True
    else:
        owner = settings.telegram_owner_id if job.telegram else None

        async def tell_when_done(routed_id: str, _name: str) -> None:
            nonlocal told_later
            # handoff_finished messages the owner once the agent finishes.
            await store.kv_set(handoff_key(routed_id), str(owner))
            told_later = True

        reply = await gather_reply(
            orchestrator, job.prompt, on_handoff=tell_when_done if owner is not None else None
        )
        text = reply.joined or "(no answer)"
        if reply.images:
            text += f"\n\n({len(reply.images)} image(s) in Orin)"
        ok, conversation_id = not reply.failed, reply.conversation_id
    sent = False
    if job.telegram and not told_later:
        # Telegram's servers see this too, so secrets stay out of it.
        sent = await notify(settings, settings.redactor.text(f"{heading}\n\n{text}"))
    run = Run(
        job_id=job.id,
        slot=slot.isoformat(),
        ran_at=utcnow().isoformat(),
        ok=ok,
        summary=_short(text),
        conversation_id=conversation_id,
        handoff_id=handoff_id,
        sent_to_telegram=sent,
    )
    await store.kv_set(last_run_key(job.id), json.dumps(asdict(run)))
    return run


async def run_due_jobs(orchestrator: Orchestrator, at: datetime | None = None) -> list[Run]:
    """Run each unpaused job whose latest slot hasn't run, up to `RUNS_PER_CALL` per call.

    The jobs that ran longest ago (or never) go first, so a cap reached on one call doesn't
    keep the same jobs out of every call."""
    at = at or datetime.now(UTC)
    store = orchestrator.store
    due: list[tuple[str, Job, datetime]] = []
    for job in await load_jobs(store):
        slot = None if job.paused else job.due_slot(at)
        if slot is None:
            continue
        previous = await last_run(store, job.id)
        due.append((previous.ran_at if previous else "", job, slot))
    due.sort(key=lambda item: item[0])  # stable: ties keep the order the jobs were added
    runs: list[Run] = []
    for _, job, slot in due:
        if len(runs) >= RUNS_PER_CALL:
            break
        if not await store.kv_claim(f"job:{job.id}:run:{slot.isoformat()}", at.isoformat()):
            continue
        try:
            run = await run_job(orchestrator, job, slot)
        except Exception as error:
            # One failing job mustn't stop the rest of the batch (or the reminders the cron
            # route sends after it). Its slot is already claimed, so record why it failed.
            logger.exception("scheduled job %s failed for slot %s", job.id, slot.isoformat())
            run = await _record_failure(store, job, slot, error)
        runs.append(run)
    return runs


async def _record_failure(store: Store, job: Job, slot: datetime, error: Exception) -> Run:
    """Keep a failed run as the job's last run. The error's text stays in the server log: it
    can carry details (queries, hosts) that don't belong in the summary the owner sees."""
    run = Run(
        job_id=job.id,
        slot=slot.isoformat(),
        ran_at=utcnow().isoformat(),
        ok=False,
        summary=f"Run failed ({type(error).__name__}). The details are in the server log.",
    )
    try:
        await store.kv_set(last_run_key(job.id), json.dumps(asdict(run)))
    except Exception:
        # The store itself may be what failed; the batch still goes on.
        logger.exception("could not record the failed run of scheduled job %s", job.id)
    return run

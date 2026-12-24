"""Scheduled jobs: cron schedules, running each slot once, pausing, handoffs and Telegram."""

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from conftest import FakeGateway, route_json
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from orin import jobs, telegram
from orin.chat import Orchestrator
from orin.jobs import (
    JOBS_KEY,
    RUNS_PER_CALL,
    Cron,
    CronError,
    Job,
    add_job,
    delete_job,
    last_run,
    load_jobs,
    new_job,
    run_due_jobs,
    save_jobs,
    update_job,
)
from orin.main import app
from orin.reminders import add_reminder
from orin.telegram import Telegram, handoff_finished, handoff_key

SECRET = "synthetic-cron-secret"
CREATED = datetime(2026, 12, 1, tzinfo=UTC)


def job(schedule: str = "0 9 * * *", **fields) -> Job:
    base = new_job("Morning summary", schedule, "Summarize my open pull requests")
    return Job(**{**base.__dict__, "created_at": CREATED.isoformat(), **fields})


def at(text: str, tz: str = "UTC") -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(tz))


# --- schedules


@pytest.mark.parametrize(
    ("schedule", "now", "latest"),
    [
        ("0 9 * * *", "2026-12-16T10:30", "2026-12-16T09:00"),
        ("0 9 * * *", "2026-12-16T08:59", "2026-12-15T09:00"),
        ("*/15 * * * *", "2026-12-16T10:44", "2026-12-16T10:30"),
        ("30 8 * * 1-5", "2026-12-20T12:00", "2026-12-18T08:30"),  # Sunday → Friday
        ("0 0 1 * *", "2026-12-16T00:00", "2026-12-01T00:00"),
        ("0 12 * * 0", "2026-12-20T12:00", "2026-12-20T12:00"),  # 0 is Sunday
        ("0 12 * * 7", "2026-12-20T12:00", "2026-12-20T12:00"),  # so is 7
        ("0 6 1,15 * *", "2026-12-14T07:00", "2026-12-01T06:00"),
        ("5-10/5 1 * * *", "2026-12-16T01:59", "2026-12-16T01:10"),
    ],
)
def test_the_latest_slot(schedule: str, now: str, latest: str):
    assert Cron.parse(schedule).latest(at(now)) == at(latest)


def test_both_day_fields_match_either_one():
    # The 13th, or any Friday: cron's rule when both day fields are set.
    cron = Cron.parse("0 9 13 * 5")

    assert cron.latest(at("2026-12-12T10:00")) == at("2026-12-11T09:00")  # a Friday
    assert cron.latest(at("2026-12-13T10:00")) == at("2026-12-13T09:00")  # a Sunday, the 13th


@pytest.mark.parametrize(
    "schedule",
    [
        "",
        "* * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * * 13 *",
        "*/0 * * * *",
        "a * * * *",
        "1-2-3 * * * *",
        "-5 * * * *",
        "5- * * * *",
    ],
)
def test_bad_schedules_are_refused(schedule: str):
    with pytest.raises(CronError):
        Cron.parse(schedule)


def test_a_long_run_of_digits_is_refused_quickly():
    with pytest.raises(CronError):
        Cron.parse("9" * 50_000 + " * * * *")


def test_a_schedule_reads_in_the_jobs_time_zone():
    lagos = job(timezone="Africa/Lagos")

    # 08:30 UTC is 09:30 in Lagos, so the 09:00 Lagos slot is due.
    assert lagos.due_slot(at("2026-12-16T08:30")) == at("2026-12-16T09:00", "Africa/Lagos")
    with pytest.raises(CronError, match="time zone"):
        new_job("x", "0 9 * * *", "x", timezone="Mars/Olympus")


def test_slots_before_the_job_existed_never_run():
    fresh = job(created_at=at("2026-12-16T09:30").isoformat())

    assert fresh.due_slot(at("2026-12-16T10:00")) is None
    assert fresh.due_slot(at("2026-12-17T09:00")) == at("2026-12-17T09:00")


# --- running


async def test_a_slot_runs_once_however_often_the_scheduler_calls(orchestrator: Orchestrator):
    await save_jobs(orchestrator.store, [job()])

    first = await run_due_jobs(orchestrator, at("2026-12-16T09:05"))
    again = await run_due_jobs(orchestrator, at("2026-12-16T09:06"))
    next_day = await run_due_jobs(orchestrator, at("2026-12-17T09:01"))

    assert [r.slot for r in first] == [at("2026-12-16T09:00").isoformat()]
    assert again == []
    assert [r.slot for r in next_day] == [at("2026-12-17T09:00").isoformat()]


async def test_a_run_is_kept_in_history(orchestrator: Orchestrator):
    await save_jobs(orchestrator.store, [job()])

    [run] = await run_due_jobs(orchestrator, at("2026-12-16T09:05"))

    [conversation] = await orchestrator.store.recent_conversations(1)
    assert (run.ok, run.summary, run.conversation_id) == (True, "Hello from Spark", conversation.id)
    assert conversation.prompt == "Summarize my open pull requests"
    assert await last_run(orchestrator.store, run.job_id) == run


async def test_paused_jobs_dont_run(orchestrator: Orchestrator):
    await save_jobs(orchestrator.store, [job(paused=True)])

    assert await run_due_jobs(orchestrator, at("2026-12-16T09:05")) == []


async def test_one_call_runs_only_so_many_jobs(orchestrator: Orchestrator):
    jobs = [job(id=f"job-{n}") for n in range(RUNS_PER_CALL + 2)]
    await save_jobs(orchestrator.store, jobs)

    first = await run_due_jobs(orchestrator, at("2026-12-16T09:05"))
    rest = await run_due_jobs(orchestrator, at("2026-12-16T09:06"))

    assert (len(first), len(rest)) == (RUNS_PER_CALL, 2)


async def test_jobs_held_back_by_the_cap_go_first_next_time(orchestrator: Orchestrator):
    jobs = [job(id=f"job-{n}") for n in range(RUNS_PER_CALL + 2)]
    await save_jobs(orchestrator.store, jobs)

    # A daily scheduler: one call a day, each day a new slot for every job.
    first = await run_due_jobs(orchestrator, at("2026-12-16T09:05"))
    second = await run_due_jobs(orchestrator, at("2026-12-17T09:05"))

    assert [r.job_id for r in first] == [f"job-{n}" for n in range(RUNS_PER_CALL)]
    assert [r.job_id for r in second][:2] == ["job-5", "job-6"]


async def test_job_changes_made_at_once_all_stick(orchestrator: Orchestrator):
    store = orchestrator.store
    await save_jobs(store, [job(id="a"), job(id="b"), job(id="c")])
    real_swap = store.kv_swap
    raced = False

    async def swap_after_another_change(key: str, expected: str | None, value: str) -> bool:
        nonlocal raced
        if key == JOBS_KEY and not raced:
            raced = True  # another request pauses "b" between this one's read and its write
            await update_job(store, "b", paused=True)
        return await real_swap(key, expected, value)

    store.kv_swap = swap_after_another_change  # type: ignore[method-assign]
    await update_job(store, "a", paused=True)
    store.kv_swap = real_swap  # type: ignore[method-assign]

    added = job(id="d")
    await asyncio.gather(delete_job(store, "c"), add_job(store, added))

    jobs = {j.id: j.paused for j in await load_jobs(store)}
    assert jobs == {"a": True, "b": True, "d": False}


async def test_a_telegram_job_routed_to_an_agent_reports_its_result(
    orchestrator: Orchestrator, gateway: FakeGateway, sent: list[str]
):
    store = orchestrator.store
    await store.create_agent("codex", "Codex", "hash-codex", ["read", "write"], [])
    gateway.route_reply = route_json("agent:codex", [("agent:codex", "summarize them")])
    await save_jobs(store, [job(telegram=True)])

    await run_due_jobs(orchestrator, at("2026-12-16T09:05"))

    [handoff] = await store.list_handoffs(None, 10)
    assert await store.kv_get(handoff_key(handoff.id)) == "42"
    assert sent == []  # the handoff's result is the run's one message


async def test_a_job_for_an_agent_shows_its_handoff_on_the_board(orchestrator: Orchestrator):
    store = orchestrator.store
    await store.create_agent("codex", "Codex", "hash-codex", ["read", "write"], [])
    await save_jobs(store, [job(agent_id="codex")])

    [run] = await run_due_jobs(orchestrator, at("2026-12-16T09:05"))

    [conversation] = await store.recent_conversations(1)
    [step] = conversation.steps
    assert run.ok and run.handoff_id is not None
    assert (step["target"], step["handoff_id"]) == ("agent:codex", run.handoff_id)
    handoff = await store.handoff(run.handoff_id)
    assert handoff is not None and handoff.task == "Summarize my open pull requests"


async def test_a_job_for_a_missing_agent_records_why(orchestrator: Orchestrator):
    await save_jobs(orchestrator.store, [job(agent_id="gone")])

    [run] = await run_due_jobs(orchestrator, at("2026-12-16T09:05"))

    assert (run.ok, run.summary) == (False, "Not handed off: no agent gone")
    [conversation] = await orchestrator.store.recent_conversations(1)
    assert conversation.id == run.conversation_id
    assert conversation.prompt == "Summarize my open pull requests"
    assert conversation.response == "Not handed off: no agent gone"
    [step] = conversation.steps
    assert (step["target"], step["error"]) == ("agent:gone", "Not handed off: no agent gone")


@pytest.fixture
def broken_job(monkeypatch: pytest.MonkeyPatch) -> str:
    """Make the job with id "broken" raise inside run_job, as a database error would."""
    real_run_job = jobs.run_job

    async def run_job(orchestrator: Orchestrator, job: Job, slot: datetime):
        if job.id == "broken":
            raise RuntimeError("synthetic database error")
        return await real_run_job(orchestrator, job, slot)

    monkeypatch.setattr(jobs, "run_job", run_job)
    return "broken"


async def test_one_failing_job_doesnt_stop_the_others(orchestrator: Orchestrator, broken_job: str):
    await save_jobs(orchestrator.store, [job(id="first"), job(id=broken_job), job(id="last")])

    runs = await run_due_jobs(orchestrator, at("2026-12-16T09:05"))

    assert [(r.job_id, r.ok) for r in runs] == [
        ("first", True),
        (broken_job, False),
        ("last", True),
    ]
    failed = await last_run(orchestrator.store, broken_job)
    assert failed is not None and failed == runs[1]
    assert failed.slot == at("2026-12-16T09:00").isoformat()
    assert failed.summary == "Run failed (RuntimeError). The details are in the server log."
    assert "synthetic database error" not in failed.summary
    # Its slot stays claimed: the failure is recorded, not retried on the next call.
    assert await run_due_jobs(orchestrator, at("2026-12-16T09:06")) == []


async def test_a_failed_run_is_kept_even_if_recording_it_fails(
    orchestrator: Orchestrator, broken_job: str, monkeypatch: pytest.MonkeyPatch
):
    await save_jobs(orchestrator.store, [job(id=broken_job), job(id="next")])
    store = orchestrator.store
    real_set = store.kv_set

    async def kv_set(key: str, value: str) -> None:
        if key == jobs.last_run_key(broken_job):
            raise RuntimeError("synthetic database error")
        await real_set(key, value)

    monkeypatch.setattr(store, "kv_set", kv_set)

    runs = await run_due_jobs(orchestrator, at("2026-12-16T09:05"))

    assert [(r.job_id, r.ok) for r in runs] == [(broken_job, False), ("next", True)]
    assert await last_run(store, broken_job) is None


@pytest.fixture
def sent(orchestrator: Orchestrator, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    texts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        texts.append(json.loads(request.content)["text"])
        return httpx.Response(200, json={"ok": True, "result": {}})

    bot = Telegram("123:test-token", httpx.MockTransport(handler))
    monkeypatch.setattr(telegram, "bot_for", lambda _settings: bot)
    orchestrator.settings = orchestrator.settings.model_copy(update={"telegram_owner_id": 42})
    return texts


async def test_a_telegram_job_sends_one_message_per_run(
    orchestrator: Orchestrator, sent: list[str]
):
    await save_jobs(orchestrator.store, [job(telegram=True), job(id="quiet")])

    await run_due_jobs(orchestrator, at("2026-12-16T09:05"))
    await run_due_jobs(orchestrator, at("2026-12-16T09:06"))

    assert sent == ["Scheduled: Morning summary\n\nHello from Spark"]


async def test_a_telegram_job_for_an_agent_sends_one_message_once_it_finishes(
    orchestrator: Orchestrator, sent: list[str]
):
    store = orchestrator.store
    await store.create_agent("codex", "Codex", "hash-codex", ["read", "write"], [])
    await save_jobs(store, [job(agent_id="codex", telegram=True)])

    [run] = await run_due_jobs(orchestrator, at("2026-12-16T09:05"))

    assert run.handoff_id is not None
    assert sent == []
    done = await store.complete_handoff("codex", run.handoff_id, "Two PRs need you")
    assert done is not None
    await handoff_finished(store, orchestrator.settings, done)
    await handoff_finished(store, orchestrator.settings, done)
    assert sent == ["Done: Summarize my open pull requests\n\nTwo PRs need you"]


async def test_a_telegram_job_whose_agent_is_missing_says_so_at_once(
    orchestrator: Orchestrator, sent: list[str]
):
    await save_jobs(orchestrator.store, [job(agent_id="gone", telegram=True)])

    await run_due_jobs(orchestrator, at("2026-12-16T09:05"))

    assert sent == ["Scheduled: Morning summary\n\nNot handed off: no agent gone"]


# --- routes


@pytest.fixture
async def client(orchestrator: Orchestrator):
    app.state.orchestrator = orchestrator
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_the_owner_adds_pauses_runs_and_deletes_jobs(
    client: AsyncClient, orchestrator: Orchestrator
):
    body = {"name": "Morning summary", "schedule": "0 9 * * 1-5", "prompt": "Summarize"}

    created = await client.post("/api/jobs", json=body)
    job_id = created.json()["id"]
    paused = await client.patch(f"/api/jobs/{job_id}", json={"paused": True})
    ran = await client.post(f"/api/jobs/{job_id}/run")
    listed = (await client.get("/api/jobs")).json()
    deleted = await client.delete(f"/api/jobs/{job_id}")

    assert created.status_code == 201
    assert created.json()["timezone"] == "UTC"
    assert paused.json()["paused"] is True
    assert (ran.status_code, ran.json()["summary"]) == (200, "Hello from Spark")
    assert listed[0]["last_run"]["summary"] == "Hello from Spark"
    assert deleted.status_code == 204
    assert await load_jobs(orchestrator.store) == []
    assert (await client.delete(f"/api/jobs/{job_id}")).status_code == 404


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"schedule": "0 9 * *"}, "five fields"),
        ({"schedule": "0 25 * * *"}, "hour"),
        ({"timezone": "Nowhere/City"}, "time zone"),
        ({"agent_id": "gone"}, "no agent gone"),
    ],
)
async def test_bad_jobs_are_refused(client: AsyncClient, body: dict, detail: str):
    base = {"name": "x", "schedule": "0 9 * * *", "prompt": "x"}

    response = await client.post("/api/jobs", json={**base, **body})

    assert response.status_code == 422
    assert detail in response.text


async def test_the_cron_route_needs_the_secret(client: AsyncClient, orchestrator: Orchestrator):
    assert (await client.get("/api/cron/jobs")).status_code == 404  # off until it's set
    orchestrator.settings.cron_secret = SecretStr(SECRET)

    missing = await client.get("/api/cron/jobs")
    wrong = await client.get("/api/cron/jobs", headers={"authorization": "Bearer nope"})
    right = await client.get("/api/cron/jobs", headers={"authorization": f"Bearer {SECRET}"})

    assert (missing.status_code, wrong.status_code) == (401, 401)
    assert right.json() == {"ran": 0, "reminded": 0}


async def test_the_cron_route_runs_due_jobs(
    client: AsyncClient, orchestrator: Orchestrator, gateway: FakeGateway
):
    orchestrator.settings.cron_secret = SecretStr(SECRET)
    created = datetime.now(UTC) - timedelta(days=2)
    await save_jobs(orchestrator.store, [job("* * * * *", created_at=created.isoformat())])
    headers = {"authorization": f"Bearer {SECRET}"}

    first = await client.post("/api/cron/jobs", headers=headers)

    assert first.json() == {"ran": 1, "reminded": 0}
    assert len(gateway.route_prompts) == 1


async def test_the_cron_route_sends_reminders_after_a_failing_job(
    client: AsyncClient, orchestrator: Orchestrator, broken_job: str
):
    orchestrator.settings.cron_secret = SecretStr(SECRET)
    created = datetime.now(UTC) - timedelta(days=2)
    every_minute = [
        job("* * * * *", id=broken_job, created_at=created.isoformat()),
        job("* * * * *", id="after", created_at=created.isoformat()),
    ]
    await save_jobs(orchestrator.store, every_minute)
    now = datetime.now(UTC)
    await add_reminder(
        orchestrator.store,
        "call the bank",
        now - timedelta(minutes=1),
        now=now - timedelta(hours=1),
    )

    response = await client.post("/api/cron/jobs", headers={"authorization": f"Bearer {SECRET}"})

    assert response.json() == {"ran": 2, "reminded": 1}
    failed = await last_run(orchestrator.store, broken_job)
    assert failed is not None and not failed.ok


async def test_the_public_demo_has_no_jobs(client: AsyncClient, orchestrator: Orchestrator):
    orchestrator.settings.orin_public_demo = True
    orchestrator.settings.cron_secret = SecretStr(SECRET)

    assert (await client.get("/api/jobs")).status_code == 404
    headers = {"authorization": f"Bearer {SECRET}"}
    assert (await client.get("/api/cron/jobs", headers=headers)).status_code == 404


def test_vercel_calls_the_cron_route_once_a_day():
    import json
    from pathlib import Path

    config = json.loads((Path(__file__).parents[2] / "vercel.json").read_text())
    [cron] = config["crons"]

    assert cron["path"] == "/api/cron/jobs"
    # Vercel's Hobby plan refuses to deploy a cron that runs more than once a day.
    minute, hour, *days = cron["schedule"].split()
    assert minute.isdigit() and hour.isdigit() and days == ["*", "*", "*"]

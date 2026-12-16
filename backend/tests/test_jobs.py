"""Scheduled jobs: cron schedules, running each slot once, pausing, handoffs and Telegram."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from conftest import FakeGateway
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from orin import telegram
from orin.chat import Orchestrator
from orin.jobs import (
    RUNS_PER_CALL,
    Cron,
    CronError,
    Job,
    last_run,
    load_jobs,
    new_job,
    run_due_jobs,
    save_jobs,
)
from orin.main import app
from orin.telegram import Telegram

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
    ],
)
def test_bad_schedules_are_refused(schedule: str):
    with pytest.raises(CronError):
        Cron.parse(schedule)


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
    assert right.json() == {"ran": 0}


async def test_the_cron_route_runs_due_jobs(
    client: AsyncClient, orchestrator: Orchestrator, gateway: FakeGateway
):
    orchestrator.settings.cron_secret = SecretStr(SECRET)
    created = datetime.now(UTC) - timedelta(days=2)
    await save_jobs(orchestrator.store, [job("* * * * *", created_at=created.isoformat())])
    headers = {"authorization": f"Bearer {SECRET}"}

    first = await client.post("/api/cron/jobs", headers=headers)

    assert first.json() == {"ran": 1}
    assert len(gateway.route_prompts) == 1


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

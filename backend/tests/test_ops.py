"""Reminders and Google Calendar: the store, the cron route, chat, the API, MCP and the CLI.

Every event, calendar and token here is synthetic; Google is a mock transport."""

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import pytest
from conftest import FakeGateway, collect, route_json
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from typer.testing import CliRunner

from orin import calendar
from orin.calendar import CalendarError
from orin.chat import Orchestrator
from orin.cli import commands as cli
from orin.config import Settings
from orin.crypto import unseal
from orin.db import Store
from orin.main import app
from orin.ops import CALENDAR, REMINDERS
from orin.registry import MUSE_SPARK
from orin.reminders import (
    REMINDERS_KEY,
    ReminderError,
    add_reminder,
    load_reminders,
    owner_zone,
    pending,
    send_due_reminders,
    snooze_reminder,
)

SECRET = "synthetic-cron-secret"
NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
REFRESH = "synthetic-refresh-token"
ACCESS = "synthetic-access-token"
LAGOS = ZoneInfo("Africa/Lagos")


@pytest.fixture
async def client(orchestrator: Orchestrator):
    app.state.orchestrator = orchestrator
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


def connectable(settings: Settings) -> Settings:
    settings.google_client_id = "synthetic-client.apps.example"
    settings.google_client_secret = SecretStr("synthetic-client-secret")
    settings.orin_public_url = "https://orin.example"
    settings.orin_encryption_key = SecretStr(Fernet.generate_key().decode())
    return settings


class Google:
    """A stand-in for Google's token and Calendar endpoints."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.events: list[dict[str, Any]] = [
            {
                "id": "e1",
                "summary": "Design review",
                "start": {"dateTime": "2026-12-16T15:00:00+01:00"},
                "end": {"dateTime": "2026-12-16T16:00:00+01:00"},
                "htmlLink": "https://calendar.example/e1",
            },
            {"id": "e2", "summary": "Holiday", "start": {"date": "2026-12-18"}, "end": {}},
        ]
        self.revoked = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url == calendar.TOKEN_URL:
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                return httpx.Response(200, json={"refresh_token": REFRESH, "access_token": ACCESS})
            if self.revoked:
                return httpx.Response(400, json={"error": "invalid_grant"})
            assert form["refresh_token"] == [REFRESH]
            return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3599})
        if url == calendar.REVOKE_URL:
            return httpx.Response(200)
        if url.startswith(calendar.EVENTS_URL):
            assert request.headers["authorization"] == f"Bearer {ACCESS}"
            if request.method == "POST":
                body = json.loads(request.content)
                event = {"id": "new", "htmlLink": "https://calendar.example/new", **body}
                self.events.append(event)
                return httpx.Response(200, json=event)
            return httpx.Response(200, json={"items": self.events})
        return httpx.Response(404)

    def client(self) -> Callable[[], httpx.AsyncClient]:
        return lambda: httpx.AsyncClient(transport=httpx.MockTransport(self))


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> Google:
    fake = Google()
    monkeypatch.setattr(calendar, "http_client", fake.client())
    return fake


async def connect(store: Store, settings: Settings, google: Google) -> None:
    url = await calendar.start_connect(store, settings)
    state = parse_qs(urlparse(url).query)["state"][0]
    await calendar.finish_connect(store, settings, "synthetic-code", state, google.client())


# --- reminders


async def test_a_reminder_goes_out_once_even_if_the_cron_runs_twice(orchestrator: Orchestrator):
    store = orchestrator.store
    await add_reminder(store, "call the bank", NOW + timedelta(minutes=5), now=NOW)
    sent: list[str] = []

    async def send(text: str) -> bool:
        sent.append(text)
        return True

    early = await send_due_reminders(store, send, NOW + timedelta(minutes=4))
    first = await send_due_reminders(store, send, NOW + timedelta(minutes=6))
    again = await send_due_reminders(store, send, NOW + timedelta(minutes=7))

    assert (len(early), len(first), len(again)) == (0, 1, 0)
    assert sent == ["Reminder: call the bank"]
    [stored] = await load_reminders(store)
    assert stored.delivered and stored.sent_at is not None


async def test_two_cron_runs_at_once_send_a_reminder_once(orchestrator: Orchestrator):
    store = orchestrator.store
    await add_reminder(store, "stand-up", NOW + timedelta(minutes=1), now=NOW)
    reminder = (await load_reminders(store))[0]
    # Another run already claimed this reminder at this due time.
    await store.kv_claim(f"reminder:{reminder.id}:{reminder.due_at}", "other run")

    async def send(text: str) -> bool:
        raise AssertionError("sent twice")

    assert await send_due_reminders(store, send, NOW + timedelta(minutes=2)) == []


async def test_two_cron_runs_at_once_leave_no_reminder_waiting(orchestrator: Orchestrator):
    store = orchestrator.store
    for text in ("stand-up", "call the bank"):
        await add_reminder(store, text, NOW + timedelta(minutes=1), now=NOW)
    sent: list[str] = []
    both_sent = asyncio.Event()
    both_read = asyncio.Event()
    reads = 0
    real_get = store.kv_get

    async def send(text: str) -> bool:
        # Each run claims and sends one reminder, then waits for the other run to send its own.
        sent.append(text)
        if len(sent) == 2:
            both_sent.set()
        await both_sent.wait()
        return True

    async def get_after_the_other_run_reads(key: str) -> str | None:
        # Both runs read the list before either marks its reminder sent.
        nonlocal reads
        value = await real_get(key)
        if key == REMINDERS_KEY and both_sent.is_set() and reads < 2:
            reads += 1
            if reads == 2:
                both_read.set()
            await both_read.wait()
        return value

    store.kv_get = get_after_the_other_run_reads  # type: ignore[method-assign]
    at = NOW + timedelta(minutes=2)
    first, second = await asyncio.gather(
        send_due_reminders(store, send, at), send_due_reminders(store, send, at)
    )
    store.kv_get = real_get  # type: ignore[method-assign]

    assert (len(first), len(second)) == (1, 1)
    assert sorted(sent) == ["Reminder: call the bank", "Reminder: stand-up"]
    assert pending(await load_reminders(store)) == []


async def test_a_snoozed_reminder_goes_out_again(orchestrator: Orchestrator):
    store = orchestrator.store
    reminder = await add_reminder(store, "water the plants", NOW + timedelta(minutes=1), now=NOW)

    async def send(text: str) -> bool:
        return False  # Telegram not set up

    await send_due_reminders(store, send, NOW + timedelta(minutes=2))
    later = NOW + timedelta(hours=1)
    moved = await snooze_reminder(store, reminder.id, later, now=NOW + timedelta(minutes=3))

    assert moved.sent_at is None and moved.due == later
    assert len(await send_due_reminders(store, send, later)) == 1


async def test_reminder_times_follow_the_profile_zone(orchestrator: Orchestrator):
    store = orchestrator.store
    assert (await owner_zone(store, orchestrator.settings)).key == "UTC"
    await store.replace_profile({"timezone": "Africa/Lagos"})

    assert (await owner_zone(store, orchestrator.settings)).key == "Africa/Lagos"


@pytest.mark.parametrize(
    ("text", "at", "message"),
    [
        ("past", NOW - timedelta(minutes=1), "already passed"),
        ("", NOW + timedelta(hours=1), "1 to 500"),
        ("naive", datetime(2026, 12, 17, 9, 0), "time zone"),
    ],
)
async def test_bad_reminders_are_refused(
    orchestrator: Orchestrator, text: str, at: datetime, message: str
):
    with pytest.raises(ReminderError, match=message):
        await add_reminder(orchestrator.store, text, at, now=NOW)


async def test_reminders_api(client: AsyncClient, orchestrator: Orchestrator):
    await orchestrator.store.replace_profile({"timezone": "Africa/Lagos"})
    at = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0)

    created = await client.post(
        "/api/reminders", json={"text": "renew passport", "at": at.isoformat()}
    )
    reminder_id = created.json()["id"]
    snoozed = await client.patch(
        f"/api/reminders/{reminder_id}", json={"until": (at + timedelta(hours=2)).isoformat()}
    )
    listed = await client.get("/api/reminders")
    deleted = await client.delete(f"/api/reminders/{reminder_id}")
    missing = await client.delete(f"/api/reminders/{reminder_id}")

    assert created.status_code == 201
    assert "Africa/Lagos" in created.json()["due"]
    assert snoozed.json()["due_at"] == (at + timedelta(hours=2)).isoformat()
    assert [r["text"] for r in listed.json()] == ["renew passport"]
    assert (deleted.status_code, missing.status_code) == (204, 404)


async def test_a_past_reminder_is_refused_by_the_api(client: AsyncClient):
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    response = await client.post("/api/reminders", json={"text": "too late", "at": past})

    assert response.status_code == 422


async def test_the_cron_route_sends_due_reminders(client: AsyncClient, orchestrator: Orchestrator):
    orchestrator.settings.cron_secret = SecretStr(SECRET)
    store = orchestrator.store
    await add_reminder(store, "leave for the airport", datetime.now(UTC) + timedelta(seconds=1))
    reminders = await load_reminders(store)
    # Make it due now without waiting: move its due time into the past directly.
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    await store.kv_set("reminders", json.dumps([{**r.__dict__, "due_at": past} for r in reminders]))
    headers = {"authorization": f"Bearer {SECRET}"}

    first = await client.post("/api/cron/jobs", headers=headers)
    second = await client.post("/api/cron/jobs", headers=headers)

    assert first.json() == {"ran": 0, "reminded": 1}
    assert second.json() == {"ran": 0, "reminded": 0}
    assert pending(await load_reminders(store)) == []


async def test_the_public_demo_has_no_reminders(client: AsyncClient, orchestrator: Orchestrator):
    orchestrator.settings.orin_public_demo = True

    assert (await client.get("/api/reminders")).status_code == 404
    assert (await client.get("/api/calendar/callback?code=x&state=y")).status_code == 404


# --- chat


async def test_chat_sets_a_reminder_in_the_owner_zone(
    orchestrator: Orchestrator, gateway: FakeGateway
):
    await orchestrator.store.replace_profile({"timezone": "Africa/Lagos"})
    tomorrow = (datetime.now(LAGOS) + timedelta(days=1)).date()
    action = {
        "action": "create",
        "text": "call the bank",
        "at": f"{tomorrow}T17:00:00",
        "match": "",
    }
    gateway.route_reply = [
        route_json(REMINDERS, [(REMINDERS, "set a reminder")]),
        json.dumps(action),
    ]

    events = await collect(orchestrator, "remind me tomorrow at 5pm to call the bank")

    [reminder] = await load_reminders(orchestrator.store)
    assert reminder.due == datetime.combine(tomorrow, datetime.min.time(), LAGOS).replace(hour=17)
    tokens = "".join(e["text"] for e in events if e["type"] == "token")
    assert "17:00 (Africa/Lagos): call the bank" in tokens
    # The tool reads the user's own words, with the current time in their zone.
    assert "remind me tomorrow at 5pm" in gateway.route_prompts[1]
    assert "Africa/Lagos" in gateway.route_requests[1][0]


async def test_chat_offers_the_calendar_only_once_connected(
    orchestrator: Orchestrator, gateway: FakeGateway, google: Google
):
    await collect(orchestrator, "what's on today?")
    assert REMINDERS in gateway.route_requests[0][0]
    assert CALENDAR not in gateway.route_requests[0][0]

    connectable(orchestrator.settings)
    await connect(orchestrator.store, orchestrator.settings, google)
    gateway.route_reply = [
        route_json(CALENDAR, [(CALENDAR, "list events")]),
        json.dumps({"action": "list", "days": 3, "title": "", "start": "", "end": ""}),
    ]
    events = await collect(orchestrator, "what's on my calendar?")

    assert CALENDAR in gateway.route_requests[1][0]
    tokens = "".join(e["text"] for e in events if e["type"] == "token")
    assert "Design review" in tokens and "Holiday" in tokens


async def test_a_tool_cannot_be_one_step_of_many(orchestrator: Orchestrator, gateway: FakeGateway):
    gateway.route_reply = route_json(REMINDERS, [(MUSE_SPARK, "plan"), (REMINDERS, "set it")])

    events = await collect(orchestrator, "remind me")

    assert events[0]["routed_by"] == "default"
    assert await load_reminders(orchestrator.store) == []


async def test_the_public_demo_gets_no_tools(orchestrator: Orchestrator, gateway: FakeGateway):
    orchestrator.settings.orin_public_demo = True

    await collect(orchestrator, "remind me at 5")

    assert REMINDERS not in gateway.route_requests[0][0]


# --- Google Calendar


async def test_connecting_stores_the_refresh_token_sealed(
    orchestrator: Orchestrator, google: Google
):
    store, settings = orchestrator.store, connectable(orchestrator.settings)

    url = await calendar.start_connect(store, settings)
    query = parse_qs(urlparse(url).query)
    await calendar.finish_connect(
        store, settings, "synthetic-code", query["state"][0], google.client()
    )

    assert query["redirect_uri"] == ["https://orin.example/api/calendar/callback"]
    assert query["access_type"] == ["offline"]
    assert query["scope"] == ["https://www.googleapis.com/auth/calendar.events.owned"]
    sealed = await store.kv_get(calendar.TOKEN_KEY)
    assert sealed is not None and REFRESH not in sealed
    assert unseal(settings, sealed) == REFRESH


async def test_a_callback_state_works_once(orchestrator: Orchestrator, google: Google):
    store, settings = orchestrator.store, connectable(orchestrator.settings)
    url = await calendar.start_connect(store, settings)
    state = parse_qs(urlparse(url).query)["state"][0]

    with pytest.raises(CalendarError, match="stale"):
        await calendar.finish_connect(store, settings, "code", "forged", google.client())
    await calendar.finish_connect(store, settings, "code", state, google.client())
    with pytest.raises(CalendarError, match="stale"):
        await calendar.finish_connect(store, settings, "code", state, google.client())


async def test_connecting_needs_an_encryption_key(orchestrator: Orchestrator):
    settings = connectable(orchestrator.settings)
    settings.orin_encryption_key = None

    with pytest.raises(CalendarError, match="ORIN_ENCRYPTION_KEY"):
        await calendar.start_connect(orchestrator.store, settings)


async def test_events_are_listed_and_created(orchestrator: Orchestrator, google: Google):
    store, settings = orchestrator.store, connectable(orchestrator.settings)
    await connect(store, settings, google)

    events = await calendar.upcoming(store, settings, days=3, now=NOW, client=google.client())
    start = datetime(2026, 12, 17, 10, 0, tzinfo=LAGOS)
    created = await calendar.create_event(
        store, settings, "Dentist", start, start + timedelta(minutes=45), client=google.client()
    )

    assert [e.title for e in events] == ["Design review", "Holiday"]
    assert events[1].start == "2026-12-18"
    listing = next(r for r in google.requests if r.method == "GET")
    assert listing.url.params["singleEvents"] == "true"
    assert listing.url.params["timeMin"] == NOW.isoformat()
    assert created.title == "Dentist"
    assert "attendees" not in json.loads(google.requests[-1].content)


async def test_calls_fail_clearly_when_not_connected(orchestrator: Orchestrator, google: Google):
    settings = connectable(orchestrator.settings)

    with pytest.raises(CalendarError, match="isn't connected"):
        await calendar.upcoming(orchestrator.store, settings, client=google.client())


async def test_a_revoked_token_is_dropped_with_a_clear_error(
    orchestrator: Orchestrator, google: Google
):
    store, settings = orchestrator.store, connectable(orchestrator.settings)
    await connect(store, settings, google)
    google.revoked = True

    with pytest.raises(CalendarError, match="revoked or has expired; connect it again"):
        await calendar.upcoming(store, settings, client=google.client())
    assert not await calendar.connected(store)


async def test_the_api_never_returns_the_token(
    client: AsyncClient, orchestrator: Orchestrator, google: Google
):
    connectable(orchestrator.settings)

    started = await client.post("/api/calendar/connect")
    state = parse_qs(urlparse(started.json()["url"]).query)["state"][0]
    callback = await client.get(f"/api/calendar/callback?code=synthetic-code&state={state}")
    status = await client.get("/api/calendar")
    events = await client.get("/api/calendar/events?days=2")
    added = await client.post(
        "/api/calendar/events",
        json={
            "title": "Gym",
            "start": "2026-12-17T07:00:00+01:00",
            "end": "2026-12-17T08:00:00+01:00",
        },
    )
    removed = await client.delete("/api/calendar")

    assert "connected" in callback.text
    assert status.json() == {"configured": True, "connected": True}
    assert [e["title"] for e in events.json()] == ["Design review", "Holiday"]
    assert added.status_code == 201 and added.json()["title"] == "Gym"
    assert removed.status_code == 204
    for response in (started, callback, status, events, added):
        assert REFRESH not in response.text and ACCESS not in response.text
    assert (await client.get("/api/calendar/events")).status_code == 409


async def test_a_bad_callback_says_so(client: AsyncClient, orchestrator: Orchestrator):
    connectable(orchestrator.settings)

    response = await client.get("/api/calendar/callback?code=x&state=forged")

    assert response.status_code == 400
    assert "Start connecting again" in response.text


async def test_connect_without_a_client_id_is_unavailable(client: AsyncClient):
    response = await client.post("/api/calendar/connect")

    assert response.status_code == 503


# --- CLI

runner = CliRunner()


def test_parse_when_reads_common_times():
    now = datetime(2026, 12, 16, 18, 30, tzinfo=LAGOS)

    assert cli.parse_when("in 30m", now) == now + timedelta(minutes=30)
    assert cli.parse_when("in 2 hours", now) == now + timedelta(hours=2)
    assert cli.parse_when("17:00", now) == datetime(2026, 12, 17, 17, 0, tzinfo=LAGOS)
    assert cli.parse_when("19:15", now) == datetime(2026, 12, 16, 19, 15, tzinfo=LAGOS)
    assert cli.parse_when("tomorrow 9:30", now) == datetime(2026, 12, 17, 9, 30, tzinfo=LAGOS)
    assert cli.parse_when("2026-12-20T08:00", now) == datetime(2026, 12, 20, 8, 0, tzinfo=LAGOS)
    with pytest.raises(cli.OrinError):
        cli.parse_when("someday", now)


def test_orin_remind_and_reminders(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    saved: list[dict[str, Any]] = []

    def server(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/reminders":
            body = json.loads(request.content)
            reminder = {
                "id": "r1",
                "text": body["text"],
                "due_at": body["at"],
                "due": "Thu 17 Dec, 09:30 (Africa/Lagos)",
                "created_at": "now",
                "sent_at": None,
                "delivered": False,
            }
            saved.append(reminder)
            return httpx.Response(201, json=reminder)
        if request.url.path == "/api/reminders":
            return httpx.Response(200, json=saved)
        return httpx.Response(404, json={"detail": "not found"})

    monkeypatch.setattr(cli, "transport", httpx.MockTransport(server))
    monkeypatch.setenv("ORIN_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("ORIN_URL", "http://orin.test")
    monkeypatch.setenv("ORIN_TOKEN", "orin_owner_synthetic-token-for-tests")

    made = runner.invoke(cli.app, ["remind", "call", "the", "bank", "--at", "tomorrow 9:30"])
    listed = runner.invoke(cli.app, ["reminders"])

    assert made.exit_code == 0, made.output
    assert "r1" in made.stderr and "09:30" in made.stderr
    assert saved[0]["text"] == "call the bank"
    assert datetime.fromisoformat(saved[0]["due_at"]).tzinfo is not None
    assert listed.exit_code == 0 and "call the bank" in listed.stdout


async def test_google_being_unreachable_is_a_clear_error(
    orchestrator: Orchestrator, google: Google
):
    store, settings = orchestrator.store, connectable(orchestrator.settings)
    await connect(store, settings, google)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("synthetic outage")

    def offline() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(down))

    with pytest.raises(CalendarError, match="couldn't reach Google"):
        await calendar.upcoming(store, settings, client=offline)

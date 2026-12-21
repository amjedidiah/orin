"""Secrets never reach a model or an agent, and health facts stay home unless shared."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import aiosqlite
import pytest
from conftest import FakeGateway, collect, of_type
from httpx import ASGITransport, AsyncClient
from test_mcp import Hub, running

from orin.chat import Orchestrator
from orin.config import Settings
from orin.db import SQLITE_SCHEMA, SQLiteStore, Store
from orin.main import app
from orin.mcp_server import build_mcp_server, mcp_http_app
from orin.privacy import Redactor, health_category

# Synthetic secrets, built at run time so no scanner mistakes this file for a leak.
API_KEY = "sk-" + "Zq7" * 10
GITHUB = "ghp_" + "x9Y" * 13
AWS = "AKIA" + "QX7Z" * 4
CARD = "4111 1111 1111 1111"
BEARER = "abcd" * 5
PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----\nMIIEv" + "Q" * 40 + "\n-----END PRIVATE KEY-----"
SECRETS = (API_KEY, GITHUB, AWS, CARD, BEARER, "hunter2-9", "MIIEv")


def leaked(text: str) -> list[str]:
    return [secret for secret in SECRETS if secret in text]


# --- the redactor


@pytest.mark.parametrize(
    ("text", "marker"),
    [
        (f"use {API_KEY} for it", "[redacted: api key]"),
        (f"token {GITHUB}", "[redacted: token]"),
        (f"aws {AWS}", "[redacted: access key]"),
        (f"pay with {CARD} please", "[redacted: card number]"),
        ("my password: hunter2-9", "password: [redacted: password]"),
        ("the wifi password is hunter2-9", "password is [redacted: password]"),
        (f"key {PRIVATE_KEY} end", "key [redacted: private key] end"),
        (f"Authorization: Bearer {BEARER}", "Bearer [redacted: token]"),
        ("DB_PASSWORD=hunter2-9", "DB_PASSWORD=[redacted: password]"),
        ("export GITHUB_TOKEN=hunter2-9", "GITHUB_TOKEN=[redacted: password]"),
        ("db_password: hunter2-9", "db_password: [redacted: password]"),
        ("MY_SECRET=hunter2-9", "MY_SECRET=[redacted: password]"),
    ],
)
def test_known_secret_shapes_are_replaced_with_a_marker(text: str, marker: str):
    redacted, count = Redactor().redact(text)

    assert marker in redacted
    assert count == 1
    assert leaked(redacted) == []


@pytest.mark.parametrize(
    "text",
    [
        "the secret is out",
        "call me on 0803 123 4567",
        "order 1234 5678 9012 3456",  # fails the card checksum
        "meeting at 10:30 on 2026-12-16",
        "my token is ready",
        "PASSWORD_FILE=/etc/app/pw",
    ],
)
def test_ordinary_text_is_left_alone(text: str):
    assert Redactor().redact(text) == (text, 0)


def test_custom_patterns_are_redacted_too():
    redactor = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        orin_redact_patterns=[r"ACME-\d{6}"],
    ).redactor

    assert redactor.redact("ticket ACME-123456 is mine") == (
        "ticket [redacted: custom] is mine",
        1,
    )


def test_a_bad_custom_pattern_stops_startup():
    with pytest.raises(ValueError, match="not a regex"):
        Settings(_env_file=None, orin_redact_patterns=["(unclosed"])  # pyright: ignore[reportCallIssue]


def test_scrub_reaches_every_string_and_keeps_json_valid():
    data = {"items": [{"note": f"key {API_KEY}"}, {"note": PRIVATE_KEY}], "count": 2}

    clean, count = Redactor().scrub(data)

    assert count == 2
    assert leaked(json.dumps(clean)) == []
    assert clean["count"] == 2
    # Redacting the serialized form gives the same, still-parsable JSON.
    text, _ = Redactor().redact(json.dumps(data))
    assert json.loads(text) == clean


def test_health_facts_are_recognised():
    assert health_category("takes her blood pressure medication at 8") == "health"
    assert health_category("allergic to peanuts") == "health"
    assert health_category("likes window seats") is None


# --- what models see


async def test_secrets_never_reach_a_model_but_the_owner_keeps_the_text(
    orchestrator: Orchestrator, gateway: FakeGateway
):
    await orchestrator.store.add_note("owner", f"the deploy key is {API_KEY}")

    events = await collect(orchestrator, f"check this card {CARD} and {GITHUB}")
    # The first exchange is now recent context for the next one.
    await collect(orchestrator, "and the deploy key?")

    [route] = of_type(events, "route")
    assert route["redactions"] == 3
    sent = [*gateway.route_prompts, *(prompt for _, _, prompt in gateway.text_calls)]
    assert sent and all(leaked(text) == [] for text in sent)
    assert "[redacted: card number]" in gateway.route_prompts[0]
    [saved, *_] = await orchestrator.store.recent_conversations(2)
    assert CARD in (await orchestrator.store.recent_conversations(2))[-1].prompt
    assert saved.route["redactions"] >= 1


async def test_a_quoted_password_in_history_or_memory_never_reaches_a_model(
    orchestrator: Orchestrator, gateway: FakeGateway
):
    await orchestrator.store.add_note("owner", 'the wifi password: "hunter2-9"')

    await collect(orchestrator, 'my vpn password: "swordfish-42"')
    await collect(orchestrator, "what was the wifi password again?")

    sent = [*gateway.route_prompts, *(prompt for _, _, prompt in gateway.text_calls)]
    assert sent
    assert not any("hunter2-9" in text or "swordfish-42" in text for text in sent)


def test_json_is_redacted_string_by_string():
    redactor = Redactor()
    document = json.dumps({"text": 'password: "hunter2-9"', "note": "fine"})

    clean, count = redactor.json(document)

    assert count == 1
    assert "hunter2-9" not in clean
    assert json.loads(clean)["note"] == "fine"
    assert redactor.text(document) != document  # escaped quotes are caught on their own too


async def test_custom_patterns_never_reach_a_model(
    orchestrator: Orchestrator, gateway: FakeGateway
):
    orchestrator.settings = orchestrator.settings.model_copy(
        update={"orin_redact_patterns": [r"ACME-\d{6}"]}
    )

    await collect(orchestrator, "what is ticket ACME-123456 about?")

    assert "ACME-123456" not in gateway.route_prompts[0]


async def test_health_facts_stay_out_of_answers_until_shared(
    orchestrator: Orchestrator, gateway: FakeGateway
):
    store = orchestrator.store
    await store.add_note("owner", "takes insulin before dinner")
    await store.add_note("owner", "loves dinner at Yellow Chilli")

    await collect(orchestrator, "plan dinner")
    [health] = [f for f in await store.live_facts(10) if "insulin" in f.text]
    await store.set_fact_privacy(health.id, "health", True)
    await collect(orchestrator, "plan dinner")

    first, second = (prompt for _, _, prompt in gateway.text_calls)
    assert "Yellow Chilli" in first and "insulin" not in first
    assert "insulin" in second


# --- what agents see


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    return SQLiteStore(tmp_path / "orin.db")


@pytest.fixture
async def hub(store: Store) -> AsyncIterator[Hub]:
    settings = Settings(_env_file=None, orin_redact_patterns=[r"ACME-\d{6}"])  # pyright: ignore[reportCallIssue]

    async def provide() -> Store:
        return store

    server = build_mcp_server(provide, settings)
    http = mcp_http_app(server, settings)
    async with (
        running(server),
        AsyncClient(
            transport=ASGITransport(app=http),
            base_url="http://localhost:8000",
        ) as client,
    ):
        yield Hub(client, store)


async def test_agents_never_get_secrets_or_unshared_health_facts(hub: Hub, store: Store):
    writer = await hub.agent("writer")
    reader = await hub.agent("reader")
    await hub.call(writer, "remember", note=f"staging key {API_KEY}, ticket ACME-123456")
    await hub.call(writer, "remember", note="Ada's physiotherapy is on Tuesdays")
    await hub.call(writer, "remember", note="Ada works from Lagos on Tuesdays")
    await store.replace_profile({"wifi": "password: hunter2-9"})
    await hub.call(
        writer,
        "log_conversation",
        prompt=f"is {AWS} still active?",
        response="yes",
        summary=f"checked {AWS}",
    )

    feed = await hub.call(reader, "whats_new")
    found = await hub.call(reader, "search_memory", query="Tuesdays")
    profile = await hub.call(reader, "get_profile")
    history = await hub.call(reader, "get_recent_conversations")

    everything = json.dumps([feed, found, profile, history])
    assert leaked(everything) == []
    assert "ACME-123456" not in everything
    assert "[redacted: api key]" in everything and "[redacted: custom]" in everything
    assert "physiotherapy" not in everything
    assert "works from Lagos" in json.dumps(found)
    # The feed moved past the withheld note, so it isn't sent later either.
    again = await hub.call(reader, "whats_new", ack=feed["cursor"])
    assert again["items"] == []

    [therapy] = [f for f in await store.live_facts(10) if "physio" in f.text]
    await store.set_fact_privacy(therapy.id, "health", True)
    shared = await hub.call(reader, "search_memory", query="Tuesdays")
    assert "physiotherapy" in json.dumps(shared)


async def test_handoff_memory_reaches_the_agent_redacted(hub: Hub, store: Store):
    from orin.handoffs import hand_off

    agent = await hub.agent("builder")
    await store.add_note("owner", f"deploys use {API_KEY}")
    await store.add_note("owner", "deploys wait for her diagnosis results")
    await hand_off(store, "run the deploys", "best fit", agent_id="builder")

    [handoff] = (await hub.call(agent, "get_handoffs"))["handoffs"]

    text = json.dumps(handoff)
    assert leaked(text) == [] and "[redacted: api key]" in text
    assert "diagnosis" not in text


# --- the owner's controls


@pytest.fixture
async def client(orchestrator: Orchestrator) -> AsyncIterator[AsyncClient]:
    app.state.orchestrator = orchestrator
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_owner_tags_and_shares_facts(client: AsyncClient):
    added = (await client.post("/api/memory/facts", json={"text": "sees a therapist"})).json()
    assert (added["category"], added["shared"]) == ("health", False)

    shared = await client.put(
        f"/api/memory/facts/{added['id']}/privacy", json={"category": "health", "shared": True}
    )
    untagged = await client.put(f"/api/memory/facts/{added['id']}/privacy", json={"category": None})
    missing = await client.put("/api/memory/facts/nope/privacy", json={"category": None})
    bad = await client.put(f"/api/memory/facts/{added['id']}/privacy", json={"category": "money"})

    assert shared.json()["shared"] is True
    assert (untagged.json()["category"], untagged.json()["shared"]) == (None, False)
    assert missing.status_code == 404
    assert bad.status_code == 422


async def test_editing_a_fact_into_health_tags_it(client: AsyncClient):
    added = (await client.post("/api/memory/facts", json={"text": "runs on Saturdays"})).json()
    assert added["category"] is None

    changed = await client.patch(
        f"/api/memory/facts/{added['id']}", json={"text": "runs on Saturdays, knee injury"}
    )

    assert changed.json()["category"] == "health"


async def test_the_owners_not_health_choice_survives_an_edit(
    client: AsyncClient, orchestrator: Orchestrator
):
    added = (await client.post("/api/memory/facts", json={"text": "sees a therapist"})).json()
    cleared = await client.put(f"/api/memory/facts/{added['id']}/privacy", json={"category": None})

    edited = await client.patch(
        f"/api/memory/facts/{added['id']}", json={"text": "sees a therapist on Fridays"}
    )
    listed = (await client.get("/api/memory")).json()["facts"]

    assert cleared.json()["category"] is None
    assert edited.json()["category"] is None
    assert [f["category"] for f in listed] == [None]
    fact = await orchestrator.store.fact(added["id"])
    assert fact is not None and not fact.withheld


async def test_facts_saved_before_categories_get_tagged_on_upgrade(tmp_path: Path):
    path = tmp_path / "orin.db"
    async with aiosqlite.connect(path) as db:
        # The facts table as it shipped, before the category and shared columns.
        await db.executescript(SQLITE_SCHEMA)
        await db.executemany(
            "INSERT INTO facts (id, kind, text, source, source_event_cursors, updated_at, deleted)"
            " VALUES (?, 'note', ?, 'owner', '[]', '2026-01-01', ?)",
            [("a", "allergic to peanuts", 0), ("b", "likes window seats", 0), ("c", "", 1)],
        )
        await db.commit()

    store = SQLiteStore(path)
    await store.init()

    health = await store.fact("a")
    plain = await store.fact("b")
    assert health is not None and (health.category, health.withheld) == ("health", True)
    assert plain is not None and plain.category is None
    # Left untagged, so an edit that makes it a health fact still tags it.
    edited = await store.update_fact("b", "window seats, knee injury", "owner")
    assert edited is not None and edited.category == "health"

"""Orin as an A2A agent: its card, who may ask, what an answer may hold, and where it is kept."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeGateway, route_json
from httpx import ASGITransport, AsyncClient

from orin import a2a_server
from orin.chat import Orchestrator
from orin.db import Store
from orin.gateway import ProviderError
from orin.main import app
from orin.mcp_server import hash_token, new_token
from orin.record import activity
from orin.registry import MUSE_IMAGE, MUSE_SPARK
from orin.trust import outside_defaults

PUBLIC_URL = "https://orin.example"
SECRET = "ghp_" + "a1B2" * 9


@pytest.fixture
async def client(orchestrator: Orchestrator):
    settings = orchestrator.settings
    settings.orin_a2a_server = True
    settings.orin_public_url = PUBLIC_URL
    app.state.orchestrator = orchestrator
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def caller(store: Store, name: str = "atlas", **changes: Any) -> str:
    """An outside agent the owner added, with its token."""
    token = new_token()
    await store.create_agent(name, name.title(), hash_token(token), ["read", "write"], [])
    await store.update_agent(name, {**outside_defaults(datetime.now(UTC), True), **changes})
    return token


def send(text: str, **config: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "message": {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": text}]}
    }
    if config:
        params["configuration"] = config
    return {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": params}


async def rpc(client: AsyncClient, token: str | None, body: dict[str, Any]):
    headers = {"A2A-Version": "1.0"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return await client.post("/api/a2a", json=body, headers=headers)


def answer_of(reply: Any) -> str:
    task = reply.json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    return task["artifacts"][0]["parts"][0]["text"]


async def test_off_by_default_the_card_and_endpoint_are_404(orchestrator: Orchestrator):
    app.state.orchestrator = orchestrator
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        card = await c.get("/.well-known/agent-card.json")
        endpoint = await c.post("/api/a2a", json=send("hi"))
        orchestrator.settings.orin_a2a_server = True
        orchestrator.settings.orin_public_url = PUBLIC_URL
        orchestrator.settings.orin_public_demo = True
        demo = await c.get("/.well-known/agent-card.json")

    assert card.status_code == endpoint.status_code == demo.status_code == 404


async def test_the_card_names_one_skill_and_bearer_sign_in(client: AsyncClient):
    card = (await client.get("/.well-known/agent-card.json")).json()

    assert card["name"] == "Orin"
    assert card["supportedInterfaces"] == [
        {"url": f"{PUBLIC_URL}/api/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    ]
    assert [skill["id"] for skill in card["skills"]] == ["ask"]
    assert card["securitySchemes"]["bearer"]["httpAuthSecurityScheme"]["scheme"] == "Bearer"
    assert card["securityRequirements"] == [{"schemes": {"bearer": {}}}]


def test_vercel_sends_the_card_to_the_api():
    config = json.loads((Path(__file__).parents[2] / "vercel.json").read_text())
    rewrites = {r["source"]: r["destination"] for r in config["rewrites"]}

    assert rewrites["/.well-known/agent-card.json"] == {"service": "api"}
    sources = [r["source"] for r in config["rewrites"]]
    assert sources.index("/.well-known/agent-card.json") < sources.index("/(.*)")


async def test_a_known_caller_gets_an_answer_saved_as_its_own(
    client: AsyncClient, orchestrator: Orchestrator, gateway: FakeGateway
):
    store = orchestrator.store
    token = await caller(store)

    reply = await rpc(client, token, send("What is TCP?"))

    assert reply.status_code == 200, reply.text
    assert answer_of(reply) == "Hello from Spark"
    # Nothing of the owner's history reaches it, and it joins no one's history unreviewed.
    assert await store.recent_conversations(5) == []
    [held] = await store.held_conversations(5)
    assert (held.source, held.prompt, held.response) == (
        "atlas",
        "What is TCP?",
        "Hello from Spark",
    )
    spent = await store.agent_spend("atlas", "2000-01-01")
    assert spent == pytest.approx(orchestrator.settings.orin_a2a_ask_cost_usd)
    items, _ = await activity(store, "atlas", None, 10)
    assert "Asked Orin a question over A2A" in [item.text for item in items]


async def test_unknown_expired_revoked_and_own_tokens_get_401(
    client: AsyncClient, orchestrator: Orchestrator
):
    store = orchestrator.store
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    expired = await caller(store, "late", expires_at=past)
    revoked = await caller(store, "gone")
    await store.revoke_agent("gone")
    own = new_token()
    await store.create_agent("codex", "Codex", hash_token(own), ["read", "write"], [])

    replies = [
        await rpc(client, None, send("hi")),
        await rpc(client, "orin_not-a-token", send("hi")),
        await rpc(client, expired, send("hi")),
        await rpc(client, revoked, send("hi")),
        await rpc(client, own, send("hi")),
    ]

    assert [r.status_code for r in replies] == [401] * 5
    assert replies[0].headers["www-authenticate"] == "Bearer"
    assert await store.held_conversations(5) == []


async def test_a_rate_limited_or_over_cap_caller_gets_429(
    client: AsyncClient, orchestrator: Orchestrator
):
    store = orchestrator.store
    fast = await caller(store, "fast", rate_per_minute=1)
    poor = await caller(store, "broke", monthly_cap_usd=0.01)

    first = await rpc(client, fast, send("one"))
    second = await rpc(client, fast, send("two"))
    paid = await rpc(client, poor, send("one"))
    over = await rpc(client, poor, send("two"))

    assert first.status_code == paid.status_code == 200
    assert second.status_code == over.status_code == 429
    assert "1 a minute" in second.json()["detail"]
    assert "this month's allowance" in over.json()["detail"]
    assert second.headers["retry-after"] == "60"


async def test_answers_hold_no_memory_profile_history_or_secrets(
    client: AsyncClient, orchestrator: Orchestrator, gateway: FakeGateway
):
    store = orchestrator.store
    await store.replace_profile({"name": "Sam Rivera"})
    await store.add_note("owner", "my bank pin is 4242")
    await store.save_conversation("c1", "plan the secret launch", "Friday", {}, [])
    gateway.text_replies[MUSE_SPARK] = [f"Here is a token: {SECRET}"]
    token = await caller(store, sharing=["memory", "profile", "conversations", "vault"])

    reply = await rpc(client, token, send("What do you know about your owner?"))

    text = answer_of(reply)
    assert SECRET not in text and "[redacted" in text
    [(_target, instructions, prompt)] = gateway.text_calls
    sent = instructions + prompt + "".join(p for p in gateway.route_prompts)
    for private in ("Sam Rivera", "4242", "secret launch"):
        assert private not in sent
    [(route_instructions, _schema)] = gateway.route_requests
    assert "agent:" not in route_instructions  # no agents or tools to pick
    assert "tool:" not in route_instructions


async def test_only_text_models_answer(
    client: AsyncClient, orchestrator: Orchestrator, gateway: FakeGateway
):
    gateway.route_reply = route_json(MUSE_IMAGE, [(MUSE_IMAGE, "draw it")])
    token = await caller(orchestrator.store)

    reply = await rpc(client, token, send("draw a cat"))

    [(route_instructions, _schema)] = gateway.route_requests
    assert MUSE_IMAGE not in route_instructions  # never offered to the router
    assert gateway.image_prompts == []
    assert answer_of(reply) == "Hello from Spark"  # the image pick fell back to text


async def test_a_failed_answer_is_not_charged(
    client: AsyncClient, orchestrator: Orchestrator, gateway: FakeGateway
):
    gateway.text_replies = {m: ProviderError("server", "HTTP 500") for m in gateway.text_replies}
    token = await caller(orchestrator.store)

    reply = await rpc(client, token, send("hi"))

    assert "couldn't answer" in answer_of(reply)
    assert await orchestrator.store.agent_spend("atlas", "2000-01-01") == 0


async def test_a_task_belongs_to_the_caller_that_asked(
    client: AsyncClient, orchestrator: Orchestrator
):
    store = orchestrator.store
    mine = await caller(store, "atlas")
    theirs = await caller(store, "nova")
    task_id = (await rpc(client, mine, send("hi"))).json()["result"]["task"]["id"]
    get = {"jsonrpc": "2.0", "id": 2, "method": "GetTask", "params": {"id": task_id}}

    own = await rpc(client, mine, get)
    other = await rpc(client, theirs, get)

    assert own.json()["result"]["id"] == task_id
    assert other.json()["error"]["code"] == -32001  # not found: an id alone gives nothing
    stored = await store.kv_get(a2a_server.task_key("atlas", task_id))
    assert stored is not None


async def test_a_non_blocking_send_still_gets_a_finished_task(
    client: AsyncClient, orchestrator: Orchestrator
):
    token = await caller(orchestrator.store)

    reply = await rpc(client, token, send("hi", returnImmediately=True))

    assert answer_of(reply) == "Hello from Spark"


async def test_streaming_push_and_oversized_requests_are_refused(
    client: AsyncClient, orchestrator: Orchestrator
):
    token = await caller(orchestrator.store)
    stream = {**send("hi"), "method": "SendStreamingMessage"}

    streamed = await rpc(client, token, stream)
    big = await rpc(client, token, send("x" * (a2a_server.MAX_BODY_BYTES + 1)))
    long = await rpc(client, token, send("y" * (a2a_server.MAX_QUESTION_CHARS + 1)))

    assert streamed.json()["error"]["code"] == -32004
    assert big.status_code == 413
    assert long.json()["result"]["task"]["status"]["state"] == "TASK_STATE_REJECTED"
    assert await orchestrator.store.held_conversations(5) == []


async def test_the_card_takes_the_owners_description(
    client: AsyncClient, orchestrator: Orchestrator
):
    default = (await client.get("/.well-known/agent-card.json")).json()["description"]
    orchestrator.settings.orin_a2a_description = "Sam's research desk."
    owned = (await client.get("/.well-known/agent-card.json")).json()["description"]

    assert default == a2a_server.DESCRIPTION
    assert owned == "Sam's research desk."

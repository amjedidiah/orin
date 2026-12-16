import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import route_json
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from orin.chat import Orchestrator
from orin.main import app
from orin.registry import BYOK, MUSE_IMAGE, MUSE_SPARK, MUSE_SPARK_OPEN
from orin.security import SECURITY_HEADERS, SESSION_SECONDS, session_is_valid


@pytest.fixture
async def client(orchestrator: Orchestrator):
    app.state.orchestrator = orchestrator
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


def parse_sse(body: str) -> list[dict]:
    events = []
    for block in body.strip().split("\n\n"):
        data = next(line for line in block.splitlines() if line.startswith("data: "))
        events.append(json.loads(data.removeprefix("data: ")))
    return events


async def test_health(client: AsyncClient):
    response = await client.get("/api/health")

    assert response.json() == {
        "status": "ok",
        "meta_api": "ok",
        "open_weights_hosts": ["baseten"],
        "encryption": "off",
    }


async def test_chat_streams_server_sent_events(client: AsyncClient):
    response = await client.post("/api/chat", json={"message": "hello"})

    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    assert events[0]["type"] == "route"
    assert events[-1]["type"] == "done"


@pytest.mark.parametrize("message", ["", "   ", "\n\t "])
async def test_chat_rejects_a_blank_message(client: AsyncClient, message: str):
    response = await client.post("/api/chat", json={"message": message})

    assert response.status_code == 422


async def test_chat_trims_the_message(client: AsyncClient, orchestrator: Orchestrator):
    await client.post("/api/chat", json={"message": "  hello  "})

    [stored] = await orchestrator.store.recent_conversations(1)
    assert stored.prompt == "hello"


async def test_ask_returns_the_whole_answer_at_once(client: AsyncClient):
    response = await client.post("/api/ask", json={"message": "hello"})

    assert response.status_code == 200
    assert response.json() == {"answer": "Hello from Spark", "images": []}


async def test_ask_rejects_a_blank_message(client: AsyncClient):
    response = await client.post("/api/ask", json={"message": "  "})

    assert response.status_code == 422


async def test_ask_links_the_images_it_made(client: AsyncClient, gateway):
    gateway.route_reply = route_json(
        MUSE_IMAGE, [(MUSE_SPARK, "write an image prompt"), (MUSE_IMAGE, "draw it")]
    )

    body = (await client.post("/api/ask", json={"message": "draw a lighthouse"})).json()

    [image] = body["images"]
    assert image.startswith("/api/images/")
    assert (await client.get(image)).status_code == 200


async def test_history_lists_stored_conversations(client: AsyncClient):
    await client.post("/api/chat", json={"message": "hello"})

    [conversation] = (await client.get("/api/history")).json()

    assert conversation["prompt"] == "hello"
    assert conversation["route"]["target"] == "muse-spark"


async def test_targets_report_availability(client: AsyncClient, gateway):
    gateway.configured_ids.discard(MUSE_SPARK_OPEN)

    targets = {t["id"]: t for t in (await client.get("/api/targets")).json()}

    assert targets[MUSE_SPARK_OPEN]["available"] is False
    assert targets[MUSE_SPARK_OPEN]["reason"] == "not configured"
    assert targets["muse-spark"]["available"] is True


async def test_byok_target_is_listed_only_once_configured(client: AsyncClient, gateway):
    before = [t["id"] for t in (await client.get("/api/targets")).json()]
    gateway.configured_ids.add(BYOK)
    after = {t["id"]: t for t in (await client.get("/api/targets")).json()}

    assert BYOK not in before
    assert after[BYOK]["available"] is True
    assert after[BYOK]["cost"] == "paid"


@pytest.mark.parametrize("name", ["missing.png", "..%2Forin.db", "0" * 32 + ".png"])
async def test_images_only_serves_saved_files(client: AsyncClient, name: str):
    response = await client.get(f"/api/images/{name}")

    assert response.status_code == 404


OWNER_TOKEN = "synthetic-owner-token-of-32-chars-or-more"


@pytest.fixture
def owner_token(orchestrator: Orchestrator) -> str:
    orchestrator.settings.orin_local_open = False
    orchestrator.settings.orin_owner_token = SecretStr(OWNER_TOKEN)
    return OWNER_TOKEN


async def log_in(client: AsyncClient, token: str = OWNER_TOKEN):
    return await client.post("/api/session", json={"token": token})


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/chat"),
        ("POST", "/api/ask"),
        ("GET", "/api/history"),
        ("GET", "/api/targets"),
        ("GET", f"/api/images/{'0' * 32}.png"),
        ("GET", "/api/agents"),
        ("POST", "/api/agents"),
        ("DELETE", "/api/agents/codex"),
        ("POST", "/api/agents/codex/limit"),
        ("DELETE", "/api/agents/codex/limit"),
        ("GET", "/api/handoffs"),
        ("POST", "/api/handoffs"),
        ("POST", "/api/handoffs/dispatch"),
        ("GET", "/api/handoffs/h1"),
        ("PATCH", "/api/handoffs/h1"),
        ("GET", "/api/jobs"),
        ("POST", "/api/jobs"),
        ("PATCH", "/api/jobs/j1"),
        ("DELETE", "/api/jobs/j1"),
        ("POST", "/api/jobs/j1/run"),
    ],
)
async def test_owner_session_guards_data_routes(
    client: AsyncClient, owner_token: str, method: str, path: str
):
    response = await client.request(method, path, json={"message": "hi"})

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Cookie"


async def test_owner_token_itself_opens_nothing_but_the_session_route(
    client: AsyncClient, owner_token: str
):
    bearer = {"Authorization": f"Bearer {owner_token}"}
    client.cookies.set("orin_session", owner_token)

    assert (await client.get("/api/history", headers=bearer)).status_code == 401


async def test_log_in_sets_a_cookie_scripts_cannot_read(client: AsyncClient, owner_token: str):
    response = await log_in(client)

    cookie = response.headers["set-cookie"]
    assert response.status_code == 204
    assert cookie.startswith("orin_session=")
    assert owner_token not in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert "Path=/" in cookie
    assert (await client.get("/api/targets")).status_code == 200


async def test_hosted_cookie_is_secure_with_a_host_prefix(
    client: AsyncClient, orchestrator: Orchestrator, owner_token: str
):
    orchestrator.settings.vercel = True

    cookie = (await log_in(client)).headers["set-cookie"]

    assert cookie.startswith("__Host-orin_session=")
    assert "Secure" in cookie


async def test_https_behind_a_proxy_still_gets_a_secure_cookie(
    client: AsyncClient, orchestrator: Orchestrator, owner_token: str
):
    # Self-hosted behind Tailscale serve: TLS ends at the proxy, the API sees plain HTTP.
    orchestrator.settings.orin_public_url = "https://orin.example-tailnet.ts.net"

    cookie = (await log_in(client)).headers["set-cookie"]

    assert cookie.startswith("__Host-orin_session=")
    assert "Secure" in cookie


async def test_wrong_key_gets_no_session(client: AsyncClient, owner_token: str):
    response = await log_in(client, "wrong")

    assert response.status_code == 401
    assert "set-cookie" not in response.headers


async def test_log_out_ends_the_session(client: AsyncClient, owner_token: str):
    await log_in(client)

    response = await client.delete("/api/session")

    assert response.status_code == 204
    assert (await client.get("/api/targets")).status_code == 401


async def test_rotating_the_owner_token_ends_existing_sessions(
    client: AsyncClient, orchestrator: Orchestrator, owner_token: str
):
    await log_in(client)
    orchestrator.settings.orin_owner_token = SecretStr("another-synthetic-token-32-characters")

    assert (await client.get("/api/targets")).status_code == 401


async def test_expired_session_is_rejected(
    client: AsyncClient, owner_token: str, monkeypatch: pytest.MonkeyPatch
):
    await log_in(client)
    assert (await client.get("/api/targets")).status_code == 200
    # Only the server's clock moves: the test client's cookie jar still sends the cookie.
    later = SimpleNamespace(time=lambda: time.time() + SESSION_SECONDS + 1)
    monkeypatch.setattr("orin.security.time", later)

    assert (await client.get("/api/targets")).status_code == 401


@pytest.mark.parametrize(
    "value", ["", "abc", "9999999999.abc", "9999999999." + "0" * 64, "9" * 5000 + "." + "0" * 64]
)
def test_forged_session_values_fail(value: str):
    assert not session_is_valid(value, OWNER_TOKEN)


async def test_login_attempts_are_limited_even_for_the_right_key(
    client: AsyncClient, owner_token: str
):
    for _ in range(10):
        assert (await log_in(client, "wrong")).status_code == 401

    blocked = await log_in(client)

    assert blocked.status_code == 429
    assert blocked.headers["retry-after"] == "900"
    assert "set-cookie" not in blocked.headers


async def test_weak_owner_token_locks_the_instance(client: AsyncClient, orchestrator: Orchestrator):
    orchestrator.settings.orin_owner_token = SecretStr("short")

    assert (await client.get("/api/history")).status_code == 503
    assert (await log_in(client, "short")).status_code == 503


async def test_session_status_reports_whether_a_key_is_needed(
    client: AsyncClient, orchestrator: Orchestrator
):
    assert (await client.get("/api/session")).json() == {"required": False}

    orchestrator.settings.orin_owner_token = SecretStr(OWNER_TOKEN)

    assert (await client.get("/api/session")).json() == {"required": True}


async def test_missing_token_locks_any_host_by_default(
    client: AsyncClient, orchestrator: Orchestrator
):
    orchestrator.settings.orin_local_open = False

    assert (await client.get("/api/history")).status_code == 503


async def test_hosted_instance_without_owner_token_stays_locked(
    client: AsyncClient, orchestrator: Orchestrator
):
    orchestrator.settings.vercel = True  # ORIN_LOCAL_OPEN is on in tests and must not count here

    response = await client.get("/api/history")

    assert response.status_code == 503


async def test_hosted_public_demo_opens_without_owner_token(
    client: AsyncClient, orchestrator: Orchestrator
):
    orchestrator.settings.vercel = True
    orchestrator.settings.orin_public_demo = True

    response = await client.get("/api/history")

    assert response.status_code == 200


async def test_public_demo_never_shares_history(client: AsyncClient, orchestrator: Orchestrator):
    await client.post("/api/chat", json={"message": "a private note"})
    orchestrator.settings.orin_public_demo = True

    assert (await client.get("/api/history")).json() == []


async def test_public_demo_limits_each_client(client: AsyncClient, orchestrator: Orchestrator):
    orchestrator.settings.orin_public_demo = True

    for _ in range(20):
        assert (await client.post("/api/chat", json={"message": "hi"})).status_code == 200
    blocked = await client.post("/api/chat", json={"message": "hi"})

    assert blocked.status_code == 429
    assert blocked.headers["retry-after"] == "3600"


async def test_demo_limit_uses_the_vercel_client_address(
    client: AsyncClient, orchestrator: Orchestrator
):
    orchestrator.settings.vercel = True
    orchestrator.settings.orin_public_demo = True
    first = {"x-forwarded-for": "203.0.113.1, 10.0.0.1"}
    second = {"x-forwarded-for": "203.0.113.2"}

    for _ in range(20):
        await client.post("/api/chat", json={"message": "hi"}, headers=first)

    assert (
        await client.post("/api/chat", json={"message": "hi"}, headers=first)
    ).status_code == 429
    assert (
        await client.post("/api/chat", json={"message": "hi"}, headers=second)
    ).status_code == 200


async def test_forwarded_header_is_ignored_off_vercel(
    client: AsyncClient, orchestrator: Orchestrator
):
    orchestrator.settings.orin_public_demo = True

    for index in range(20):
        headers = {"x-forwarded-for": f"203.0.113.{index}"}
        await client.post("/api/chat", json={"message": "hi"}, headers=headers)
    spoofed = {"x-forwarded-for": "203.0.113.200"}

    assert (
        await client.post("/api/chat", json={"message": "hi"}, headers=spoofed)
    ).status_code == 429


async def test_public_demo_has_a_daily_cap(client: AsyncClient, orchestrator: Orchestrator):
    orchestrator.settings.orin_public_demo = True
    for _ in range(300):
        await orchestrator.store.hit_rate_limit("demo:all", 300, 86400)

    assert (await client.post("/api/chat", json={"message": "hi"})).status_code == 429


async def test_health_stays_public_with_owner_token(client: AsyncClient, owner_token: str):
    response = await client.get("/api/health")

    assert response.status_code == 200


async def test_images_revalidate_through_the_owner_check(
    client: AsyncClient, orchestrator: Orchestrator
):
    name = "a" * 32 + ".png"
    await orchestrator.store.save_image(name, b"\x89PNG data")

    first = await client.get(f"/api/images/{name}")
    again = await client.get(
        f"/api/images/{name}", headers={"If-None-Match": first.headers["etag"]}
    )

    assert first.status_code == 200
    assert first.content == b"\x89PNG data"
    assert first.headers["cache-control"] == "private, no-cache"
    assert first.headers["x-content-type-options"] == "nosniff"
    assert again.status_code == 304


async def test_missing_image_is_404_even_with_a_cached_etag(client: AsyncClient):
    name = "c" * 32 + ".png"

    response = await client.get(f"/api/images/{name}", headers={"If-None-Match": f'"{name}"'})

    assert response.status_code == 404


async def test_cached_image_still_needs_an_owner_session(client: AsyncClient, owner_token: str):
    name = "b" * 32 + ".png"

    response = await client.get(f"/api/images/{name}", headers={"If-None-Match": f'"{name}"'})

    assert response.status_code == 401


async def test_responses_carry_security_headers_and_stay_out_of_caches(client: AsyncClient):
    response = await client.get("/api/health")

    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
    assert response.headers["cache-control"] == "no-store"


async def test_chat_stream_keeps_its_own_cache_header(client: AsyncClient):
    response = await client.post("/api/chat", json={"message": "hello"})

    assert response.headers["cache-control"] == "no-cache"
    assert "content-security-policy" in response.headers


def test_vercel_serves_the_web_app_the_same_security_headers():
    config = json.loads((Path(__file__).parents[2] / "vercel.json").read_text())
    rules = {rule["source"]: rule["headers"] for rule in config["services"]["web"]["headers"]}

    assert {h["key"]: h["value"] for h in rules["/(.*)"]} == SECURITY_HEADERS
    # A cached service worker would keep serving an old build after a deploy.
    assert rules["/sw.js"] == [{"key": "Cache-Control", "value": "no-cache"}]


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_api_docs_are_off(client: AsyncClient, path: str):
    assert (await client.get(path)).status_code == 404


# --- agents and handoffs


async def connect_agents(orchestrator: Orchestrator) -> None:
    for agent_id in ("codex", "claude"):
        await orchestrator.store.create_agent(
            agent_id, agent_id.title(), f"hash-{agent_id}", ["read", "write"], []
        )


async def test_owner_hands_off_and_a_limit_moves_the_work(
    client: AsyncClient, orchestrator: Orchestrator
):
    await connect_agents(orchestrator)

    created = await client.post("/api/handoffs", json={"task": "Review PR #446"})
    handoff_id = created.json()["id"]
    await orchestrator.store.take_handoffs("codex")
    await orchestrator.store.add_handoff_progress("codex", handoff_id, "Step 1 done")
    limited = await client.post("/api/agents/codex/limit", json={"reason": "Codex plan"})
    agents = {a["id"]: a for a in (await client.get("/api/agents")).json()}
    detail = (await client.get(f"/api/handoffs/{handoff_id}")).json()

    assert created.status_code == 201
    assert (created.json()["agent_id"], created.json()["status"]) == ("codex", "open")
    assert [(h["id"], h["agent_id"]) for h in limited.json()["moved"]] == [(handoff_id, "claude")]
    assert agents["codex"]["available"] is False
    assert "Codex plan" in agents["codex"]["reason"]
    assert agents["claude"]["available"] is True
    assert (detail["agent_id"], [n["source"] for n in detail["progress"]]) == ("claude", ["codex"])

    cleared = await client.delete("/api/agents/codex/limit")
    assert cleared.json()["available"] is True and cleared.json()["limited_until"] is None


async def test_handoffs_wait_until_an_agent_is_back(
    client: AsyncClient, orchestrator: Orchestrator
):
    await connect_agents(orchestrator)
    for agent_id in ("codex", "claude"):
        await client.post(f"/api/agents/{agent_id}/limit", json={})

    waiting = (await client.post("/api/handoffs", json={"task": "Review PR #446"})).json()
    nothing = (await client.post("/api/handoffs/dispatch")).json()
    await client.delete("/api/agents/claude/limit")
    listed = (await client.get("/api/handoffs", params={"status": "open"})).json()

    assert waiting["status"] == "waiting"
    assert nothing == []
    assert [(h["id"], h["agent_id"]) for h in listed] == [(waiting["id"], "claude")]


async def test_owner_cancels_or_reassigns_a_handoff(
    client: AsyncClient, orchestrator: Orchestrator
):
    await connect_agents(orchestrator)
    handoff_id = (await client.post("/api/handoffs", json={"task": "Review PR #446"})).json()["id"]

    moved = await client.patch(
        f"/api/handoffs/{handoff_id}", json={"action": "reassign", "agent_id": "claude"}
    )
    cancelled = await client.patch(f"/api/handoffs/{handoff_id}", json={"action": "cancel"})
    again = await client.patch(f"/api/handoffs/{handoff_id}", json={"action": "cancel"})
    missing = await client.patch("/api/handoffs/nope", json={"action": "cancel"})

    assert moved.json()["agent_id"] == "claude"
    assert cancelled.json()["status"] == "cancelled"
    assert again.status_code == 409
    assert missing.status_code == 404


async def test_owner_approves_or_rejects_a_held_plan(
    client: AsyncClient, orchestrator: Orchestrator
):
    from orin.handoffs import request_approval

    store = orchestrator.store
    await connect_agents(orchestrator)
    handoff_id = (
        await client.post("/api/handoffs", json={"task": "Fix the test", "agent_id": "codex"})
    ).json()["id"]
    not_held = await client.patch(f"/api/handoffs/{handoff_id}", json={"action": "approve"})
    await request_approval(store, "codex", handoff_id, 1, "Edit the test", ["tests/a.py"], [])

    held = (await client.get(f"/api/handoffs/{handoff_id}")).json()
    rejected = await client.patch(
        f"/api/handoffs/{handoff_id}", json={"action": "reject", "note": "Don't touch tests"}
    )
    await request_approval(store, "codex", handoff_id, 1, "Edit the code", ["src/a.py"], [])
    approved = await client.patch(f"/api/handoffs/{handoff_id}", json={"action": "approve"})

    assert not_held.status_code == 409
    assert held["status"] == "awaiting_approval"
    assert held["approval"]["files"] == ["tests/a.py"]
    assert rejected.json()["status"] == "picked_up"
    assert rejected.json()["approval"]["note"] == "Don't touch tests"
    assert approved.json()["approval"]["state"] == "approved"


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"task": "Review", "agent_id": "nobody"}, 409),
        ({"task": "   "}, 422),
        ({"task": "x" * 8001}, 422),
    ],
)
async def test_bad_handoffs_are_refused(
    client: AsyncClient, orchestrator: Orchestrator, body: dict, status: int
):
    await connect_agents(orchestrator)

    assert (await client.post("/api/handoffs", json=body)).status_code == status


async def test_a_handoff_needs_a_connected_agent(client: AsyncClient):
    response = await client.post("/api/handoffs", json={"task": "Review PR #446"})

    assert response.status_code == 409
    assert response.json()["detail"] == "no agents are connected"


async def test_a_limit_must_end_in_the_future(client: AsyncClient, orchestrator: Orchestrator):
    await connect_agents(orchestrator)
    past = "2020-01-01T00:00:00+00:00"

    assert (await client.post("/api/agents/codex/limit", json={"until": past})).status_code == 422
    assert (
        await client.post("/api/agents/codex/limit", json={"until": "2030-01-01T00:00:00"})
    ).status_code == 422  # no time zone
    assert (await client.post("/api/agents/nobody/limit", json={})).status_code == 404
    assert (await client.delete("/api/agents/nobody/limit")).status_code == 404


async def test_targets_list_the_owners_agents_after_the_models(
    client: AsyncClient, orchestrator: Orchestrator
):
    await connect_agents(orchestrator)
    await orchestrator.store.revoke_agent("claude")
    await client.post("/api/agents/codex/limit", json={"reason": "Codex plan"})

    targets = (await client.get("/api/targets")).json()
    orchestrator.settings.orin_public_demo = True
    demo = (await client.get("/api/targets")).json()

    agents = [t for t in targets if t["output"] == "agent"]
    assert targets[-len(agents) :] == agents
    assert [(a["id"], a["name"], a["available"]) for a in agents] == [
        ("agent:codex", "Codex", False)
    ]
    assert "Codex plan" in agents[0]["reason"]
    assert not any(t["output"] == "agent" for t in demo)


async def test_a_finished_handoff_shows_its_result(client: AsyncClient, orchestrator: Orchestrator):
    await connect_agents(orchestrator)
    handoff_id = (await client.post("/api/handoffs", json={"task": "Review PR #446"})).json()["id"]
    before = (await client.get(f"/api/handoffs/{handoff_id}")).json()
    await orchestrator.store.take_handoffs("codex")
    await orchestrator.store.complete_handoff("codex", handoff_id, "Approved with two notes")

    after = (await client.get(f"/api/handoffs/{handoff_id}")).json()

    assert before["result"] is None
    assert (after["status"], after["result"]) == ("done", "Approved with two notes")


async def test_a_handoff_for_a_role_shows_its_limits_and_outcome(
    client: AsyncClient, orchestrator: Orchestrator
):
    from orin.roles import Role, save_roles

    await connect_agents(orchestrator)
    await orchestrator.store.set_agent_role("claude", "coding")
    await save_roles(orchestrator.store, {"coding": Role("coding", max_steps=5)})
    created = (
        await client.post("/api/handoffs", json={"task": "Fix the test", "role": "coding"})
    ).json()
    outcome = {
        "summary": "Fixed",
        "files_changed": ["a.py"],
        "commands_run": ["pytest"],
        "limitations": "None",
    }
    await orchestrator.store.complete_handoff("claude", created["id"], "Fixed", outcome=outcome)

    after = (await client.get(f"/api/handoffs/{created['id']}")).json()
    agents = (await client.get("/api/agents")).json()

    assert (created["agent_id"], created["role"], created["steps"]) == ("claude", "coding", 0)
    assert created["limits"]["max_steps"] == 5
    assert created["deadline"] is not None
    assert (after["status"], after["outcome"], after["deadline"]) == ("done", outcome, None)
    assert {a["id"]: a["role"] for a in agents} == {"codex": None, "claude": "coding"}


async def test_a_named_agent_with_another_role_is_refused(
    client: AsyncClient, orchestrator: Orchestrator
):
    await connect_agents(orchestrator)
    await orchestrator.store.set_agent_role("claude", "writing")

    response = await client.post(
        "/api/handoffs", json={"task": "Fix it", "agent_id": "claude", "role": "coding"}
    )

    assert response.status_code == 409
    assert "takes writing work" in response.json()["detail"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/agents"),
        ("POST", "/api/agents"),
        ("DELETE", "/api/agents/codex"),
        ("GET", "/api/handoffs"),
    ],
)
async def test_public_demo_hides_agents_and_handoffs(
    client: AsyncClient, orchestrator: Orchestrator, method: str, path: str
):
    orchestrator.settings.orin_public_demo = True

    assert (await client.request(method, path)).status_code == 404


async def test_owner_connects_an_agent_and_gets_its_token_once(
    client: AsyncClient, orchestrator: Orchestrator
):
    from orin.mcp_server import hash_token
    from orin.roles import Role, save_roles

    await save_roles(orchestrator.store, {"coding": Role("coding")})

    response = await client.post(
        "/api/agents", json={"name": "Claude Code on laptop", "role": "coding"}
    )
    body = response.json()
    agent = await orchestrator.store.agent_by_token_hash(hash_token(body["token"]))
    listed = (await client.get("/api/agents")).json()

    assert response.status_code == 201
    assert body["agent"]["id"].startswith("claude-code-on-laptop-")
    assert (body["agent"]["role"], body["agent"]["scopes"]) == ("coding", ["read", "write"])
    assert body["token"].startswith("orin_")
    assert agent is not None and agent.id == body["agent"]["id"]
    assert all("token" not in a for a in listed)  # never shown again


async def test_connecting_an_agent_to_an_unknown_role_is_refused(client: AsyncClient):
    response = await client.post("/api/agents", json={"name": "Codex", "role": "nobody"})

    assert response.status_code == 422
    assert "no role nobody" in response.json()["detail"]


async def test_disconnecting_an_agent_revokes_it_and_moves_its_work(
    client: AsyncClient, orchestrator: Orchestrator
):
    await connect_agents(orchestrator)
    created = (await client.post("/api/handoffs", json={"task": "Review PR #7"})).json()
    await orchestrator.store.take_handoffs(created["agent_id"])

    response = await client.delete(f"/api/agents/{created['agent_id']}")
    missing = await client.delete("/api/agents/nobody")

    assert response.status_code == 200
    assert response.json()["agent"]["revoked"] is True
    assert [h["id"] for h in response.json()["moved"]] == [created["id"]]
    assert missing.status_code == 404

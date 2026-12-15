"""The MCP hub over real HTTP: auth, transport checks, every tool, and the app wiring."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mcp.server.mcpserver import MCPServer

from orin.chat import Orchestrator, format_context
from orin.config import Settings
from orin.db import SQLiteStore, Store
from orin.main import app
from orin.mcp_server import (
    READ_SCOPE,
    WRITE_SCOPE,
    build_mcp_server,
    hash_token,
    mcp_http_app,
    new_token,
)

HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
READ_TOOLS = {
    "get_profile",
    "get_active_tasks",
    "search_memory",
    "get_recent_conversations",
    "whats_new",
}
WRITE_TOOLS = {"remember", "log_conversation", "get_handoffs", "complete_handoff"}


class Hub:
    def __init__(self, client: AsyncClient, store: Store) -> None:
        self.client = client
        self.store = store
        self.ids = 0

    async def agent(self, name: str, write: bool = True) -> str:
        token = new_token()
        scopes = [READ_SCOPE, WRITE_SCOPE] if write else [READ_SCOPE]
        await self.store.create_agent(name, name.title(), hash_token(token), scopes, [])
        return token

    async def rpc(
        self, token: str | None, method: str, params: dict[str, Any] | None = None, **headers: str
    ) -> Any:
        self.ids += 1
        auth = {"authorization": f"Bearer {token}"} if token else {}
        return await self.client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": self.ids, "method": method, "params": params or {}},
            headers={**HEADERS, **auth, **headers},
        )

    async def call(self, token: str, tool: str, **arguments: Any) -> dict[str, Any]:
        """A tool's result; raises with the error text if the tool refused."""
        response = await self.rpc(token, "tools/call", {"name": tool, "arguments": arguments})
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        text = result["content"][0]["text"] if result["content"] else ""
        if result["isError"]:
            raise ToolRefused(text)
        return result.get("structuredContent") or json.loads(text)


class ToolRefused(Exception):
    pass


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    return SQLiteStore(tmp_path / "orin.db")


@pytest.fixture
async def hub(store: Store) -> AsyncIterator[Hub]:
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

    async def provide() -> Store:
        return store

    server = build_mcp_server(provide, settings)
    http = mcp_http_app(server, settings)
    async with (
        running(server),
        AsyncClient(transport=ASGITransport(app=http), base_url="http://localhost:8000") as client,
    ):
        yield Hub(client, store)


@asynccontextmanager
async def running(server: MCPServer) -> AsyncIterator[None]:
    """Run the session manager in a task of its own: pytest-asyncio may set a fixture up and
    tear it down in different tasks, and the manager's task group must exit where it entered."""
    started, stop = asyncio.Event(), asyncio.Event()

    async def serve() -> None:
        async with server.session_manager.run():
            started.set()
            await stop.wait()

    task = asyncio.create_task(serve())
    await started.wait()
    try:
        yield
    finally:
        stop.set()
        await task


# --- auth and transport


async def test_requests_without_a_valid_token_get_401(hub: Hub):
    token = await hub.agent("cursor")
    await hub.store.revoke_agent("cursor")

    for bad in (None, "orin_not-a-real-token", "something-else", token):
        response = await hub.rpc(bad, "tools/list")
        assert response.status_code == 401, bad
        assert response.headers["www-authenticate"].startswith("Bearer")


async def test_unknown_host_is_refused(hub: Hub):
    token = await hub.agent("cursor")

    response = await hub.rpc(token, "tools/list", host="evil.example")

    assert response.status_code == 421


async def test_initialize_with_an_older_protocol_gets_the_instructions(hub: Hub):
    token = await hub.agent("cursor")
    params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "synthetic-client", "version": "0"},
    }

    response = await hub.rpc(token, "initialize", params)

    assert response.status_code == 200
    assert "whats_new" in response.json()["result"]["instructions"]


async def test_tools_list_marks_exactly_the_reads_read_only(hub: Hub):
    token = await hub.agent("cursor")

    tools = (await hub.rpc(token, "tools/list")).json()["result"]["tools"]

    read_only = {t["name"] for t in tools if t.get("annotations", {}).get("readOnlyHint")}
    assert {t["name"] for t in tools} == READ_TOOLS | WRITE_TOOLS
    assert read_only == READ_TOOLS


async def test_calls_work_without_a_protocol_version_header(hub: Hub):
    token = await hub.agent("cursor")

    assert await hub.call(token, "get_profile") == {"profile": {}}


# --- scopes and limits


async def test_read_only_agent_cannot_write(hub: Hub):
    token = await hub.agent("grok", write=False)

    with pytest.raises(ToolRefused, match="read-only"):
        await hub.call(token, "remember", note="launch is Friday")
    assert (await hub.call(token, "whats_new"))["items"] == []


async def test_oversized_note_is_refused(hub: Hub):
    token = await hub.agent("cursor")

    with pytest.raises(ToolRefused):
        await hub.call(token, "remember", note="x" * 2001)


# --- shared memory


async def test_one_agents_note_reaches_the_others_and_the_cursor_moves(hub: Hub):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")

    await hub.call(muse, "remember", note="Ada launches her side project on Friday")
    first = await hub.call(cursor, "whats_new")
    again = await hub.call(cursor, "whats_new")
    own = await hub.call(muse, "whats_new")

    [item] = first["items"]
    assert (item["kind"], item["source"], item["note"]) == (
        "note",
        "muse-code",
        "Ada launches her side project on Friday",
    )
    assert again["items"] == [] and again["cursor"] == first["cursor"]
    assert own["items"] == []
    agent = await hub.store.agent("cursor")
    assert agent is not None and agent.last_read_cursor == first["cursor"]
    assert agent.last_seen_at is not None


async def test_whats_new_pages_past_twenty_items(hub: Hub):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")
    for n in range(21):
        await hub.call(muse, "remember", note=f"note {n}")

    page = await hub.call(cursor, "whats_new")
    rest = await hub.call(cursor, "whats_new")

    assert (len(page["items"]), page["more"]) == (20, True)
    assert ([i["note"] for i in rest["items"]], rest["more"]) == (["note 20"], False)


async def test_whats_new_since_rereads_from_a_cursor(hub: Hub):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")
    await hub.call(muse, "remember", note="first")
    await hub.call(cursor, "whats_new")

    reread = await hub.call(cursor, "whats_new", since=0)

    assert [i["note"] for i in reread["items"]] == ["first"]


async def test_logged_conversation_joins_the_shared_prompt_history(hub: Hub):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")

    await hub.call(muse, "log_conversation", summary="Planned the launch", transcript="Q: … A: …")
    history = await hub.call(cursor, "get_recent_conversations", source="muse-code")

    [conversation] = history["conversations"]
    assert (conversation["source"], conversation["prompt"]) == ("muse-code", "Planned the launch")
    # Orin's own chat context sees it too, labelled by source; the board's history doesn't.
    assert '"source": "muse-code"' in format_context(await hub.store.recent_conversations(5))
    assert await hub.store.recent_conversations(5, source="orin") == []


async def test_search_memory_matches_literally_and_ignores_case(hub: Hub):
    muse = await hub.agent("muse-code")
    await hub.call(muse, "remember", note="Landing page is 100% done")
    await hub.call(muse, "remember", note="Nothing to see")

    by_percent = await hub.call(muse, "search_memory", query="%")
    by_case = await hub.call(muse, "search_memory", query="LANDING")

    assert [r["note"] for r in by_percent["results"]] == ["Landing page is 100% done"]
    assert [r["note"] for r in by_case["results"]] == ["Landing page is 100% done"]


async def test_every_call_is_logged_without_its_text(hub: Hub, store: Store):
    muse = await hub.agent("muse-code")

    await hub.call(muse, "remember", note="secret-ish detail")

    calls = [i for i in await store.feed_after(0, exclude_source="", limit=50)]
    assert [i.kind for i in calls] == ["note"]  # mcp_call events never reach the feed
    agent = await store.agent("muse-code")
    assert agent is not None and agent.last_write_at is not None


# --- handoffs


async def test_handoff_lifecycle(hub: Hub, store: Store):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")
    await store.create_handoff("h1", "muse-code", "Update the launch date", "edits your repo", [])

    listed = await hub.call(muse, "whats_new")
    taken = await hub.call(muse, "get_handoffs")
    with pytest.raises(ToolRefused, match="no open handoff"):
        await hub.call(cursor, "complete_handoff", handoff_id="h1", result="not mine")
    done = await hub.call(muse, "complete_handoff", handoff_id="h1", result="Changed index.html")
    with pytest.raises(ToolRefused, match="no open handoff"):
        await hub.call(muse, "complete_handoff", handoff_id="h1", result="again")

    assert [h["status"] for h in listed["open_handoffs"]] == ["open"]
    assert [h["status"] for h in taken["handoffs"]] == ["picked_up"]
    assert done["handoff"]["status"] == "done"
    [result] = (await hub.call(cursor, "get_recent_conversations"))["conversations"]
    assert (result["source"], result["prompt"], result["response"]) == (
        "muse-code",
        "Update the launch date",
        "Changed index.html",
    )
    assert (await hub.call(muse, "whats_new"))["open_handoffs"] == []


# --- app wiring


async def test_app_serves_mcp_at_the_exact_path(orchestrator: Orchestrator):
    app.state.orchestrator = orchestrator
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
            response = await client.post("/mcp", json={}, headers=HEADERS)

    assert response.status_code == 401  # not a 307 to /mcp/


async def test_mcp_is_unavailable_until_the_app_has_started(orchestrator: Orchestrator):
    app.state.orchestrator = orchestrator
    app.state.mcp = None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/mcp", json={}, headers=HEADERS)

    assert response.status_code == 503


def test_vercel_routes_mcp_to_the_api_service():
    config = json.loads((Path(__file__).parents[2] / "vercel.json").read_text())
    rewrites = [r["source"] for r in config["rewrites"]]

    assert {"source": "/mcp", "destination": {"service": "api"}} in config["rewrites"]
    assert rewrites.index("/mcp") < rewrites.index("/(.*)")


def test_allowed_hosts_include_vercel_and_configured_hosts():
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        vercel_url="orin-abc123.vercel.app",
        vercel_project_production_url="orin-topaz.vercel.app",
        orin_public_url="https://orin.example",
        orin_mcp_allowed_hosts="extra.example, ",
    )

    hosts = settings.mcp_allowed_hosts

    assert {"localhost:*", "orin-topaz.vercel.app", "orin-abc123.vercel.app"} <= set(hosts)
    assert {"orin.example", "extra.example"} <= set(hosts)


async def test_empty_source_filter_is_refused(hub: Hub):
    token = await hub.agent("cursor")

    with pytest.raises(ToolRefused):
        await hub.call(token, "get_recent_conversations", source="")


async def test_concurrent_completions_finish_a_handoff_once(store: Store):
    await store.create_agent("muse-code", "Muse Code", "hash", ["read", "write"], [])
    await store.create_handoff("h1", "muse-code", "Update the launch date", "edits your repo", [])

    results = await asyncio.gather(
        *(store.complete_handoff("muse-code", "h1", f"result {n}") for n in range(5))
    )

    assert sum(r is not None for r in results) == 1
    assert len(await store.recent_conversations(10, source="muse-code")) == 1

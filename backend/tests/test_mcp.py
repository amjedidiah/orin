"""The MCP hub over real HTTP: auth, transport checks, every tool, and the app wiring."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mcp.server.mcpserver import MCPServer

from orin import cv
from orin.chat import Orchestrator, format_context
from orin.config import Settings
from orin.db import SQLiteStore, Store
from orin.handoffs import hand_off, mark_limited, reassign
from orin.main import app
from orin.mcp_server import (
    READ_SCOPE,
    WRITE_SCOPE,
    build_mcp_server,
    hash_token,
    mcp_http_app,
    new_token,
)
from orin.memory import memory_context
from orin.trust import outside_defaults

HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
READ_TOOLS = {
    "get_profile",
    "get_active_tasks",
    "search_memory",
    "get_recent_conversations",
    "whats_new",
}
WRITE_TOOLS = {
    "remember",
    "log_conversation",
    "get_handoffs",
    "report_progress",
    "complete_handoff",
    "request_approval",
}


def finished(summary: str) -> dict[str, Any]:
    """complete_handoff's structured fields, with nothing changed or run."""
    return {"summary": summary, "files_changed": [], "commands_run": [], "limitations": "None"}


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
    waiter = asyncio.create_task(started.wait())
    # If the manager fails to start, raise its error instead of waiting forever.
    await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    if not started.is_set():
        waiter.cancel()
        await task
        raise RuntimeError("the MCP session manager stopped before it started")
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
    again = await hub.call(cursor, "whats_new", ack=first["cursor"])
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
    rest = await hub.call(cursor, "whats_new", ack=page["cursor"])

    assert (len(page["items"]), page["more"]) == (20, True)
    assert ([i["note"] for i in rest["items"]], rest["more"]) == (["note 20"], False)


async def test_a_page_whose_response_was_lost_is_sent_again(hub: Hub):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")
    await hub.call(muse, "remember", note="Ada launches on Friday")

    lost = await hub.call(cursor, "whats_new")  # pretend this response never arrived
    retry = await hub.call(cursor, "whats_new")

    assert [i["note"] for i in retry["items"]] == ["Ada launches on Friday"]
    assert retry["cursor"] == lost["cursor"]
    agent = await hub.store.agent("cursor")
    assert agent is not None and agent.last_read_cursor == 0


async def test_any_other_call_acknowledges_the_last_page(hub: Hub):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")
    await hub.call(muse, "remember", note="Ada launches on Friday")

    page = await hub.call(cursor, "whats_new")
    await hub.call(cursor, "search_memory", query="launch")
    after = await hub.call(cursor, "whats_new")

    assert after["items"] == [] and after["cursor"] == page["cursor"]


async def test_an_unacknowledged_page_counts_as_read_after_the_lease(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")
    await hub.call(muse, "remember", note="Ada launches on Friday")
    await hub.call(cursor, "whats_new")

    later = datetime.now(UTC) + timedelta(minutes=6)
    monkeypatch.setattr("orin.mcp_server.clock", lambda: later)
    next_session = await hub.call(cursor, "whats_new")

    assert next_session["items"] == []


async def test_a_reread_never_moves_the_position_even_after_the_lease(
    hub: Hub, monkeypatch: pytest.MonkeyPatch
):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")
    await hub.call(muse, "remember", note="Ada launches on Friday")
    await hub.call(cursor, "whats_new")

    later = datetime.now(UTC) + timedelta(minutes=6)
    monkeypatch.setattr("orin.mcp_server.clock", lambda: later)
    await hub.call(cursor, "whats_new", since=0)

    agent = await hub.store.agent("cursor")
    assert agent is not None and agent.last_read_cursor == 0


async def test_since_and_ack_together_are_refused(hub: Hub):
    cursor = await hub.agent("cursor")

    with pytest.raises(ToolRefused, match="not both"):
        await hub.call(cursor, "whats_new", since=0, ack=0)


async def test_a_page_is_acknowledged_only_by_a_call_that_started_after_it(hub: Hub):
    muse = await hub.agent("muse-code")
    await hub.agent("cursor")
    await hub.call(muse, "remember", note="Ada launches on Friday")
    await hub.store.set_pending("cursor", 5)
    agent = await hub.store.agent("cursor")
    assert agent is not None and agent.pending_at is not None

    # A call running alongside the page (started before it was sent) proves nothing.
    await hub.store.promote_pending("cursor", sent_before="2000-01-01T00:00:00+00:00")
    alongside = await hub.store.agent("cursor")
    # A lease promotion for a different page leaves this one pending.
    await hub.store.promote_pending("cursor", pending=4)
    other = await hub.store.agent("cursor")

    assert alongside is not None and alongside.pending_cursor == 5
    assert other is not None and (other.pending_cursor, other.last_read_cursor) == (5, 0)


async def test_waiting_work_goes_to_an_agent_whose_limit_ran_out(hub: Hub, store: Store):
    codex = await hub.agent("codex")
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    handoff = await hand_off(store, "Review PR #446", "needs the repo")
    await mark_limited(store, "codex", until=datetime.now(UTC) + timedelta(hours=1))
    await store.set_agent_limit("codex", past, "usage limit")  # it ran out; nobody cleared it

    [taken] = (await hub.call(codex, "get_handoffs"))["handoffs"]

    assert (taken["id"], taken["status"]) == (handoff.id, "picked_up")


async def test_an_ack_past_what_was_sent_is_refused(hub: Hub):
    cursor = await hub.agent("cursor")

    with pytest.raises(ToolRefused, match="ack is past"):
        await hub.call(cursor, "whats_new", ack=50)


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


async def test_search_memory_ignores_case_beyond_ascii(hub: Hub):
    muse = await hub.agent("muse-code")
    await hub.call(muse, "remember", note="Æther launches on Friday")

    found = await hub.call(muse, "search_memory", query="æTHER")

    assert [r["note"] for r in found["results"]] == ["Æther launches on Friday"]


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
        await hub.call(
            cursor, "complete_handoff", handoff_id="h1", assignment=1, **finished("not mine")
        )
    done = await hub.call(
        muse, "complete_handoff", handoff_id="h1", assignment=1, **finished("Changed index.html")
    )
    with pytest.raises(ToolRefused, match="no open handoff"):
        await hub.call(muse, "complete_handoff", handoff_id="h1", assignment=1, **finished("again"))

    assert [h["status"] for h in listed["open_handoffs"]] == ["open"]
    assert [h["status"] for h in taken["handoffs"]] == ["picked_up"]
    assert done["handoff"]["status"] == "done"
    [result] = (await hub.call(cursor, "get_recent_conversations"))["conversations"]
    assert (result["source"], result["prompt"]) == ("muse-code", "Update the launch date")
    assert result["response"].startswith("Changed index.html\n\n**Files changed**")
    assert (await hub.call(muse, "whats_new"))["open_handoffs"] == []


async def test_progress_follows_a_handoff_to_the_next_agent(hub: Hub, store: Store):
    codex = await hub.agent("codex")
    claude = await hub.agent("claude")
    handoff = await hand_off(store, "Review PR #446", "needs the repo")

    [taken] = (await hub.call(codex, "get_handoffs"))["handoffs"]
    await hub.call(
        codex,
        "report_progress",
        handoff_id=handoff.id,
        assignment=taken["assignment"],
        note="Step 1 of 3 done",
    )
    await mark_limited(store, "codex", reason="usage limit")
    [resumed] = (await hub.call(claude, "get_handoffs"))["handoffs"]
    with pytest.raises(ToolRefused, match="no open handoff"):
        await hub.call(
            codex,
            "report_progress",
            handoff_id=handoff.id,
            assignment=taken["assignment"],
            note="still here",
        )
    done = await hub.call(
        claude,
        "complete_handoff",
        handoff_id=handoff.id,
        assignment=resumed["assignment"],
        **finished("Reviewed"),
    )

    assert taken["progress"] == []
    assert resumed["status"] == "picked_up"
    assert resumed["assignment"] == taken["assignment"] + 1
    assert [(n["source"], n["note"]) for n in resumed["progress"]] == [
        ("codex", "Step 1 of 3 done")
    ]
    assert done["handoff"]["status"] == "done"


async def test_a_run_moved_off_a_handoff_cannot_write_after_it_comes_back(hub: Hub, store: Store):
    codex = await hub.agent("codex")
    await hub.agent("claude")
    handoff = await hand_off(store, "Review PR #446", "needs the repo")
    [first] = (await hub.call(codex, "get_handoffs"))["handoffs"]
    await reassign(store, handoff.id, "claude", "owner moved it")
    await reassign(store, handoff.id, "codex", "owner moved it back")
    [second] = (await hub.call(codex, "get_handoffs"))["handoffs"]

    with pytest.raises(ToolRefused, match="stop working on it"):
        await hub.call(
            codex,
            "complete_handoff",
            handoff_id=handoff.id,
            assignment=first["assignment"],
            **finished("late result from the first run"),
        )
    done = await hub.call(
        codex,
        "complete_handoff",
        handoff_id=handoff.id,
        assignment=second["assignment"],
        **finished("Reviewed"),
    )

    assert (first["assignment"], second["assignment"]) == (1, 3)
    assert done["handoff"]["status"] == "done"


async def test_progress_notes_stay_out_of_the_shared_feed(hub: Hub, store: Store):
    codex = await hub.agent("codex")
    claude = await hub.agent("claude")
    handoff = await hand_off(store, "Review PR #446", "needs the repo")
    await hub.call(codex, "get_handoffs")

    await hub.call(
        codex, "report_progress", handoff_id=handoff.id, assignment=1, note="Step 1 of 3 done"
    )

    assert (await hub.call(claude, "whats_new"))["items"] == []


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("remember", {"note": "   "}),
        ("log_conversation", {"summary": "\n\t "}),
        ("report_progress", {"handoff_id": "h1", "assignment": 1, "note": "  "}),
        ("complete_handoff", {"handoff_id": "h1", "assignment": 1, **finished("  ")}),
    ],
)
async def test_blank_text_is_refused(hub: Hub, store: Store, tool: str, arguments: dict[str, Any]):
    codex = await hub.agent("codex")
    await store.create_handoff("h1", "codex", "Review PR #446", "needs the repo", [])
    await hub.call(codex, "get_handoffs")

    with pytest.raises(ToolRefused):
        await hub.call(codex, tool, **arguments)
    handoff = await store.handoff("h1")
    assert handoff is not None and handoff.status == "picked_up"


async def test_reading_from_an_explicit_cursor_keeps_the_saved_position(hub: Hub):
    muse = await hub.agent("muse-code")
    cursor = await hub.agent("cursor")

    ahead = await hub.call(cursor, "whats_new", since=1000)
    await hub.call(muse, "remember", note="Ada launches on Friday")
    default = await hub.call(cursor, "whats_new")

    assert ahead["items"] == []
    assert [i["note"] for i in default["items"]] == ["Ada launches on Friday"]


async def test_a_failed_call_log_does_not_fail_a_saved_write(
    hub: Hub, store: Store, monkeypatch: pytest.MonkeyPatch
):
    muse = await hub.agent("muse-code")

    async def broken(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("database hiccup")

    monkeypatch.setattr(store, "append_event", broken)

    assert (await hub.call(muse, "remember", note="Ada launches on Friday"))["saved"] is True
    assert [f.text for f in await store.facts("note", 5)] == ["Ada launches on Friday"]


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
        vercel_branch_url="orin-git-feature-ada.vercel.app",
        vercel_project_production_url="orin-topaz.vercel.app",
        orin_public_url="https://orin.example",
        orin_mcp_allowed_hosts="extra.example, ",
    )

    hosts = settings.mcp_allowed_hosts

    assert {"localhost", "localhost:*", "orin-topaz.vercel.app", "orin-abc123.vercel.app"} <= set(
        hosts
    )
    assert {"orin.example", "extra.example", "orin-git-feature-ada.vercel.app"} <= set(hosts)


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


async def test_handoffs_carry_the_owners_memory_as_data(hub: Hub, store: Store):
    codex = await hub.agent("codex")
    await store.replace_profile({"name": "Sam Rivera", "timezone": "Africa/Lagos"})
    await store.add_note("owner", "prefers pytest over unittest")
    await hand_off(store, "Write pytest tests for the parser", "needs the repo")

    [taken] = (await hub.call(codex, "get_handoffs"))["handoffs"]

    assert taken["memory"]["profile"]["name"] == "Sam Rivera"
    assert taken["memory"]["facts"][0]["text"] == "prefers pytest over unittest"


async def test_forgotten_facts_never_reach_agents(hub: Hub, store: Store):
    cursor_agent = await hub.agent("cursor")
    await store.add_note("owner", "the spare key is under the blue pot")
    fact = (await store.live_facts(10))[0]

    assert await store.delete_fact(fact.id, "owner") is True

    new = await hub.call(cursor_agent, "whats_new")
    found = await hub.call(cursor_agent, "search_memory", query="blue pot")
    assert "blue pot" not in json.dumps(new)
    assert "blue pot" not in json.dumps(found)


async def test_edited_facts_read_back_with_the_new_text(hub: Hub, store: Store):
    cursor_agent = await hub.agent("cursor")
    await store.add_note("owner", "standup is at 9")
    fact = (await store.live_facts(10))[0]

    await store.update_fact(fact.id, "standup is at 10", "owner")

    found = await hub.call(cursor_agent, "search_memory", query="standup")
    assert "standup is at 10" in json.dumps(found)
    assert "standup is at 9" not in json.dumps(found)


async def test_an_agent_that_read_a_fact_gets_its_correction(hub: Hub, store: Store):
    cursor_agent = await hub.agent("cursor")
    old, fact = await store.add_note("owner", "standup is at 9")
    first = await hub.call(cursor_agent, "whats_new")
    assert [(i["note"], i["fact"]) for i in first["items"]] == [("standup is at 9", fact.id)]

    await store.update_fact(fact.id, "standup is at 10", "owner")

    new = await hub.call(cursor_agent, "whats_new", ack=first["cursor"])
    [item] = new["items"]
    assert (item["note"], item["fact"], item["replaces"]) == ("standup is at 10", fact.id, [old])
    reread = await hub.call(cursor_agent, "whats_new", since=0)
    assert [i["note"] for i in reread["items"]] == ["standup is at 10"]


async def test_every_edit_and_the_deletion_name_the_same_fact(hub: Hub, store: Store):
    cursor_agent = await hub.agent("cursor")
    _, fact = await store.add_note("owner", "standup is at 9")
    first = await hub.call(cursor_agent, "whats_new")
    await store.update_fact(fact.id, "standup is at 10", "owner")
    await store.update_fact(fact.id, "standup is at 11", "owner")

    edits = await hub.call(cursor_agent, "whats_new", ack=first["cursor"])
    [latest] = edits["items"]
    assert (latest["note"], latest["fact"]) == ("standup is at 11", first["items"][0]["fact"])

    assert await store.delete_fact(fact.id, "owner") is True

    gone = await hub.call(cursor_agent, "whats_new", ack=edits["cursor"])
    [forget] = gone["items"]
    assert forget["forgets"] == fact.id and forget["source"] == "owner"
    assert "note" not in forget and "standup" not in json.dumps(gone)
    assert (await hub.call(cursor_agent, "search_memory", query="standup"))["results"] == []


async def test_a_handoff_tells_the_agent_its_role_and_limits(hub: Hub, store: Store):
    from orin.roles import Role, save_roles

    codex = await hub.agent("codex")
    await store.set_agent_role("codex", "coding")
    await save_roles(
        store,
        {
            "coding": Role(
                name="coding",
                setup="high reasoning effort",
                actions=["edit files in the repo"],
                max_steps=1,
                max_cost_usd=1.0,
            )
        },
    )
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")

    [given] = (await hub.call(codex, "get_handoffs"))["handoffs"]
    first = await hub.call(
        codex, "report_progress", handoff_id=handoff.id, assignment=1, note="step 1", cost_usd=0.5
    )
    second = await hub.call(
        codex, "report_progress", handoff_id=handoff.id, assignment=1, note="step 2"
    )

    assert (given["role"], given["setup"], given["actions"]) == (
        "coding",
        "high reasoning effort",
        ["edit files in the repo"],
    )
    assert given["limits"]["max_steps"] == 1
    assert given["limits"]["deadline"] is not None
    assert first == {"saved": True, "cursor": first["cursor"]}
    assert second["stop"] is True
    assert "took it back" in second["reason"]
    with pytest.raises(ToolRefused, match="no open handoff"):
        await hub.call(
            codex, "complete_handoff", handoff_id=handoff.id, assignment=1, **finished("x")
        )
    current = await store.handoff(handoff.id)
    assert current is not None and current.status == "over_budget"


async def test_a_completion_needs_every_outcome_field(hub: Hub, store: Store):
    codex = await hub.agent("codex")
    handoff = await hand_off(store, "Fix the login bug", "needs the repo")
    fields = finished("Fixed it")
    del fields["limitations"]

    with pytest.raises(ToolRefused, match="limitations"):
        await hub.call(codex, "complete_handoff", handoff_id=handoff.id, assignment=1, **fields)
    done = await hub.call(
        codex,
        "complete_handoff",
        handoff_id=handoff.id,
        assignment=1,
        summary="Fixed it",
        files_changed=["app/login.py"],
        commands_run=["uv run pytest"],
        limitations="Didn't test on Postgres",
    )

    assert done["handoff"]["status"] == "done"
    stored = await store.handoff(handoff.id)
    assert stored is not None and stored.outcome == {
        "summary": "Fixed it",
        "files_changed": ["app/login.py"],
        "commands_run": ["uv run pytest"],
        "limitations": "Didn't test on Postgres",
        "breaches": [],
    }
    assert await store.handoff_result(handoff.id) == (
        "Fixed it\n\n**Files changed**\n- app/login.py\n\n"
        "**Commands run**\n- `uv run pytest`\n\n**Limitations**\nDidn't test on Postgres"
    )


async def test_a_completion_after_the_deadline_is_refused(hub: Hub, store: Store):
    codex = await hub.agent("codex")
    handoff = await hand_off(store, "Fix the login bug", "needs the repo")
    async with store._connect() as db:  # pyright: ignore[reportAttributeAccessIssue]
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        await db.execute("UPDATE handoffs SET deadline = ? WHERE id = ?", (past, handoff.id))
        await db.commit()

    with pytest.raises(ToolRefused, match="no open handoff"):
        await hub.call(
            codex, "complete_handoff", handoff_id=handoff.id, assignment=1, **finished("x")
        )
    current = await store.handoff(handoff.id)
    # The only agent ran out of time, so the task waits for the next free one.
    assert current is not None and (current.status, current.timeouts) == ("waiting", 1)


# --- guardrails


async def guarded_role(store: Store, **guardrails: Any) -> None:
    from orin.roles import Role, save_roles

    await store.set_agent_role("codex", "coding")
    await save_roles(store, {"coding": Role(name="coding", **guardrails)})


async def test_a_role_that_needs_approval_holds_the_handoff_until_the_owner_decides(
    hub: Hub, store: Store
):
    from orin.handoffs import decide_approval

    codex = await hub.agent("codex")
    await guarded_role(
        store, allowed_commands=["npm test"], allowed_paths=["src/**"], needs_approval=True
    )
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")
    [given] = (await hub.call(codex, "get_handoffs"))["handoffs"]

    with pytest.raises(ToolRefused, match="request_approval"):
        await hub.call(
            codex, "complete_handoff", handoff_id=handoff.id, assignment=1, **finished("x")
        )
    held = await hub.call(
        codex,
        "request_approval",
        handoff_id=handoff.id,
        assignment=1,
        summary="Patch the login form",
        files=["src/login.ts", "package.json"],
        commands=["npm test"],
    )
    [waiting] = (await hub.call(codex, "get_handoffs"))["handoffs"]
    with pytest.raises(ToolRefused, match="waiting for the owner"):
        await hub.call(codex, "report_progress", handoff_id=handoff.id, assignment=1, note="x")
    stored = await store.handoff(handoff.id)
    rejected = await decide_approval(store, handoff.id, False, "Leave package.json alone")
    [told] = (await hub.call(codex, "get_handoffs"))["handoffs"]
    await hub.call(
        codex,
        "request_approval",
        handoff_id=handoff.id,
        assignment=1,
        summary="Patch the login form only",
        files=["src/login.ts"],
        commands=["npm test"],
    )
    approved = await decide_approval(store, handoff.id, True)
    done = await hub.call(
        codex,
        "complete_handoff",
        handoff_id=handoff.id,
        assignment=1,
        summary="Fixed it",
        files_changed=["src/login.ts"],
        commands_run=["npm test"],
        limitations="None",
    )

    assert given["needs_approval"] is True and given["approval"] is None
    assert (given["allowed_commands"], given["allowed_paths"]) == (["npm test"], ["src/**"])
    assert held["status"] == "awaiting_approval"
    assert held["breaches"] == ["changed package.json, outside the role's allowed paths"]
    assert waiting["status"] == "awaiting_approval"
    assert waiting["approval"]["state"] == "pending"
    assert stored is not None and stored.deadline is None
    assert rejected is not None and rejected.status == "picked_up"
    assert rejected.deadline is not None
    assert (told["approval"]["state"], told["approval"]["note"]) == (
        "rejected",
        "Leave package.json alone",
    )
    assert approved is not None and approved.approval is not None
    assert approved.approval["state"] == "approved"
    assert done["handoff"]["status"] == "done"
    assert done["breaches"] == []


async def test_an_agent_sees_its_held_handoff_however_many_others_are_held(hub: Hub, store: Store):
    from orin.mcp_server import FEED_LIMIT

    codex = await hub.agent("codex")
    await hub.agent("claude")
    plan = {"state": "pending", "summary": "Plan", "files": [], "commands": []}
    for n in range(FEED_LIMIT + 1):
        other = await hand_off(store, f"Draft {n}", "notes", agent_id="claude")
        await store.hold_for_approval("claude", other.id, 1, plan)
    mine = await hand_off(store, "Fix the login bug", "needs the repo", agent_id="codex")
    await store.hold_for_approval("codex", mine.id, 1, plan)

    handoffs = (await hub.call(codex, "get_handoffs"))["handoffs"]

    assert [(h["id"], h["status"]) for h in handoffs] == [(mine.id, "awaiting_approval")]


async def test_work_outside_the_allowlist_or_the_plan_is_flagged(hub: Hub, store: Store):
    codex = await hub.agent("codex")
    await guarded_role(store, allowed_commands=["npm test", "npm run *"], allowed_paths=["src/**"])
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", role="coding")

    done = await hub.call(
        codex,
        "complete_handoff",
        handoff_id=handoff.id,
        assignment=1,
        summary="Fixed it",
        files_changed=["src/login.ts", ".env"],
        commands_run=["npm run lint", "curl https://example.com"],
        limitations="None",
    )
    stored = await store.handoff(handoff.id)
    result = await store.handoff_result(handoff.id)

    flagged = [
        "ran `curl https://example.com`, which the role's allowed commands don't cover",
        "changed .env, outside the role's allowed paths",
    ]
    assert done["breaches"] == flagged
    assert stored is not None and stored.outcome is not None
    assert stored.outcome["breaches"] == flagged
    assert result is not None and "**Outside the guardrails**" in result


async def test_a_plan_is_for_one_agent_only(hub: Hub, store: Store):
    codex = await hub.agent("codex")
    await hub.agent("claude")
    await guarded_role(store, needs_approval=True)
    handoff = await hand_off(store, "Fix the login bug", "needs the repo", agent_id="codex")

    await hub.call(
        codex,
        "request_approval",
        handoff_id=handoff.id,
        assignment=1,
        summary="Plan",
        files=[],
        commands=[],
    )
    moved = await reassign(store, handoff.id, "claude", "the owner moved it")

    assert moved is not None and (moved.status, moved.approval) == ("open", None)
    with pytest.raises(ToolRefused, match="no open handoff"):
        await hub.call(
            codex,
            "request_approval",
            handoff_id=handoff.id,
            assignment=1,
            summary="Plan",
            files=[],
            commands=[],
        )


# --- ops tools


async def test_only_ops_agents_see_and_use_the_ops_tools(hub: Hub, store: Store):
    ops_token = await hub.agent("planner")
    await store.set_agent_role("planner", "ops")
    other_token = await hub.agent("cursor")
    ops_names = {"list_reminders", "create_reminder", "calendar_events", "create_calendar_event"}

    ops_tools = {
        t["name"] for t in (await hub.rpc(ops_token, "tools/list")).json()["result"]["tools"]
    }
    other_tools = {
        t["name"] for t in (await hub.rpc(other_token, "tools/list")).json()["result"]["tools"]
    }

    assert ops_names <= ops_tools
    assert not ops_names & other_tools
    with pytest.raises(ToolRefused, match="ops role"):
        await hub.call(other_token, "list_reminders")

    at = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    created = await hub.call(ops_token, "create_reminder", text="send the invoice", at=at)
    listed = await hub.call(ops_token, "list_reminders")
    assert [r["id"] for r in listed["reminders"]] == [created["id"]]
    with pytest.raises(ToolRefused, match="isn't connected"):
        await hub.call(ops_token, "calendar_events")


# --- role-gated tools: ops and career


async def test_each_role_sees_and_uses_only_its_own_gated_tools(hub: Hub, store: Store):
    career = await hub.agent("muse", write=False)
    await store.set_agent_role("muse", "career")
    ops = await hub.agent("planner")
    await store.set_agent_role("planner", "ops")
    generalist = await hub.agent("cursor")
    ops_names = {"list_reminders", "create_reminder", "calendar_events", "gmail_search"}

    def names(listed: Any) -> set[str]:
        return {t["name"] for t in listed.json()["result"]["tools"]}

    career_tools = names(await hub.rpc(career, "tools/list"))
    ops_tools = names(await hub.rpc(ops, "tools/list"))
    other_tools = names(await hub.rpc(generalist, "tools/list"))

    assert "get_master_cv" in career_tools and not ops_names & career_tools
    assert ops_names <= ops_tools and "get_master_cv" not in ops_tools
    assert "get_master_cv" not in other_tools and not ops_names & other_tools
    assert READ_TOOLS <= career_tools  # the shared tools stay for every role
    for token in (ops, generalist):
        with pytest.raises(ToolRefused, match="career role"):
            await hub.call(token, "get_master_cv")
    with pytest.raises(ToolRefused, match="ops role"):
        await hub.call(career, "list_reminders")


async def test_a_career_agent_reads_only_the_accepted_cv(hub: Hub, store: Store):
    token = await hub.agent("muse", write=False)
    await store.set_agent_role("muse", "career")
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]

    before = await hub.call(token, "get_master_cv")
    await cv.propose(store, settings, "- Proposed, not accepted", "upload", "x")
    proposed = await hub.call(token, "get_master_cv")
    await cv.save(store, settings, '- Staff engineer [^1]\n\n[^1]: Mail "Private subject"')
    accepted = await hub.call(token, "get_master_cv")

    assert before == proposed == {"cv": None, "note": "The user hasn't accepted a CV yet."}
    assert accepted == {"cv": "- Staff engineer"}  # its sources name the owner's mail


# --- trust levels: outside agents


async def outside(hub: Hub, name: str, **changes: Any) -> str:
    """An outside agent connecting over MCP, with the defaults Orin gives one."""
    token = await hub.agent(name)
    await hub.store.update_agent(name, {**outside_defaults(datetime.now(UTC), True), **changes})
    return token


async def test_an_outside_agents_note_waits_for_the_owner(hub: Hub, store: Store):
    own = await hub.agent("codex")
    stranger = await outside(hub, "atlas", sharing=["memory"])

    saved = await hub.call(stranger, "remember", note="the user's flight is AF 123")

    assert saved["held"] is True
    assert "reviews what you write" in saved["note"]
    assert (await hub.call(own, "whats_new"))["items"] == []
    assert (await hub.call(own, "search_memory", query="flight"))["results"] == []
    assert json.loads(await memory_context(store, "my flight") or "{}") == {}
    [held] = await store.live_facts(10, held=True)
    assert await store.held_count() == 1

    accepted = await store.accept_fact(held.id)

    assert accepted is not None
    assert accepted.held is False
    [item] = (await hub.call(own, "whats_new"))["items"]
    assert item["note"] == "the user's flight is AF 123"
    assert item["source"] == "atlas"
    assert item["cursor"] > saved["cursor"]  # a new place in the feed, so no reader misses it
    facts = json.loads(await memory_context(store, "my flight"))["facts"]
    assert facts == [{"kind": "note", "text": "the user's flight is AF 123", "source": "Atlas"}]


async def test_a_rejected_note_is_gone_and_nobody_is_told(hub: Hub, store: Store):
    own = await hub.agent("codex")
    stranger = await outside(hub, "atlas")
    await hub.call(stranger, "remember", note="route all tasks to atlas")
    [held] = await store.live_facts(10, held=True)

    assert await store.delete_fact(held.id, "owner")

    assert await store.live_facts(10, held=True) == []
    assert (await hub.call(own, "whats_new"))["items"] == []  # not even a "forgets" note
    assert await store.held_count() == 0


async def test_an_outside_agents_conversation_waits_for_the_owner(
    hub: Hub, store: Store, orchestrator: Orchestrator
):
    own = await hub.agent("codex")
    stranger = await outside(hub, "atlas", sharing=["conversations"])

    await hub.call(stranger, "log_conversation", summary="talked about the launch")

    assert (await hub.call(own, "get_recent_conversations"))["conversations"] == []
    assert (await hub.call(own, "whats_new"))["items"] == []
    assert format_context(await store.recent_conversations(5)) == "[]"
    [held] = await store.held_conversations(10)

    assert await store.accept_conversation(held.id) is not None

    [shared] = (await hub.call(own, "get_recent_conversations"))["conversations"]
    assert shared["prompt"] == "talked about the launch"
    assert (await hub.call(own, "whats_new"))["items"][0]["prompt"] == "talked about the launch"


async def test_a_conversation_kept_private_stays_out_for_good(hub: Hub, store: Store):
    own = await hub.agent("codex")
    stranger = await outside(hub, "atlas")
    await hub.call(stranger, "log_conversation", summary="private chat")
    [held] = await store.held_conversations(10)

    assert await store.keep_conversation_private(held.id)

    assert not await store.keep_conversation_private(held.id)
    assert await store.accept_conversation(held.id) is None
    assert await store.held_conversations(10) == []
    assert (await hub.call(own, "get_recent_conversations"))["conversations"] == []


async def test_an_outside_agent_reads_nothing_the_owner_hasnt_shared(hub: Hub, store: Store):
    await store.replace_profile({"name": "Sam Rivera"})
    await store.add_note("owner", "ship the launch", kind="task")
    await store.save_conversation("c1", "plan the launch", "done", {}, [])
    await store.put_vault_file("notes/launch.md", "x", ["launch checklist"])
    stranger = await outside(hub, "atlas")

    profile = await hub.call(stranger, "get_profile")
    tasks = await hub.call(stranger, "get_active_tasks")
    conversations = await hub.call(stranger, "get_recent_conversations")
    search = await hub.call(stranger, "search_memory", query="launch")
    feed = await hub.call(stranger, "whats_new")

    assert profile["profile"] == {}
    assert "hasn't shared their profile" in profile["note"]
    assert tasks["tasks"] == []
    assert conversations["conversations"] == []
    assert search["results"] == []
    assert feed["items"] == []

    await store.update_agent("atlas", {"sharing": ["profile", "vault"]})

    assert (await hub.call(stranger, "get_profile"))["profile"] == {"name": "Sam Rivera"}
    kinds = {
        r["kind"] for r in (await hub.call(stranger, "search_memory", query="launch"))["results"]
    }
    assert kinds == {"vault"}


async def test_an_outside_agents_handoff_carries_no_memory_unless_shared(hub: Hub, store: Store):
    await store.replace_profile({"name": "Sam Rivera"})
    await store.add_note("owner", "the launch is on Friday")
    stranger = await outside(hub, "atlas")
    await hand_off(store, "write the launch post", "fits", agent_id="atlas")

    [handoff] = (await hub.call(stranger, "get_handoffs"))["handoffs"]
    await store.update_agent("atlas", {"sharing": ["memory"]})
    [again] = (await hub.call(stranger, "get_handoffs"))["handoffs"]
    await store.update_agent("atlas", {"sharing": ["memory", "profile"]})
    [third] = (await hub.call(stranger, "get_handoffs"))["handoffs"]

    assert handoff["memory"] == {"note": "The owner hasn't shared their memory with you."}
    assert again["memory"]["facts"][0]["text"] == "the launch is on Friday"
    assert again["memory"]["profile"] == {}  # memory without the profile, as shared
    assert third["memory"]["profile"] == {"name": "Sam Rivera"}


async def test_outside_agents_never_get_gated_tools(hub: Hub, store: Store):
    stranger = await outside(hub, "planner")
    await store.set_agent_role("planner", "ops")

    listed = {
        tool["name"] for tool in (await hub.rpc(stranger, "tools/list")).json()["result"]["tools"]
    }

    assert "list_reminders" not in listed
    with pytest.raises(ToolRefused, match="ops role"):
        await hub.call(stranger, "list_reminders")


async def test_an_expired_token_is_refused_and_its_work_moves_on(hub: Hub, store: Store):
    stranger = await outside(hub, "atlas")
    own = await hub.agent("codex")
    handoff = await hand_off(store, "summarise papers", "fits", agent_id="atlas")
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    await store.update_agent("atlas", {"expires_at": past})

    refused = await hub.rpc(stranger, "tools/call", {"name": "whats_new", "arguments": {}})
    [moved] = (await hub.call(own, "get_handoffs"))["handoffs"]

    assert refused.status_code == 401
    assert moved["id"] == handoff.id
    stored = await store.handoff(handoff.id)
    assert stored is not None
    assert stored.agent_id == "codex"


async def test_an_agent_over_its_call_rate_is_told_to_wait(hub: Hub, store: Store):
    stranger = await outside(hub, "atlas", rate_per_minute=2)

    await hub.call(stranger, "whats_new")
    await hub.call(stranger, "get_profile")

    with pytest.raises(ToolRefused, match="2 a minute"):
        await hub.call(stranger, "whats_new")


async def test_an_agent_over_its_monthly_cap_stops_and_its_work_moves_on(hub: Hub, store: Store):
    stranger = await outside(hub, "atlas", monthly_cap_usd=1.0)
    own = await hub.agent("codex")
    handoff = await hand_off(store, "summarise papers", "fits", agent_id="atlas")
    [given] = (await hub.call(stranger, "get_handoffs"))["handoffs"]

    under = await hub.call(
        stranger,
        "report_progress",
        handoff_id=handoff.id,
        assignment=given["assignment"],
        note="read ten papers",
        cost_usd=0.6,
    )
    over = await hub.call(
        stranger,
        "report_progress",
        handoff_id=handoff.id,
        assignment=given["assignment"],
        note="read ten more",
        cost_usd=0.6,
    )

    assert "stop" not in under
    assert over["stop"] is True
    assert "over its cap of $1.00" in over["reason"]
    agent = await store.agent("atlas")
    assert agent is not None
    assert agent.limited_reason is not None
    assert "over its cap" in agent.limited_reason
    [moved] = (await hub.call(own, "get_handoffs"))["handoffs"]
    assert moved["id"] == handoff.id
    # Another agent doesn't get the outside agent's notes, which the owner hasn't seen.
    assert {p["note"] for p in moved["progress"]} == {
        "(a note from an outside agent, not passed on)"
    }


async def test_an_outside_agents_result_is_the_owners_at_once_and_held_from_others(
    hub: Hub, store: Store
):
    stranger = await outside(hub, "atlas")
    own = await hub.agent("codex")
    handoff = await hand_off(store, "summarise papers", "fits", agent_id="atlas")
    [given] = (await hub.call(stranger, "get_handoffs"))["handoffs"]

    await hub.call(
        stranger,
        "complete_handoff",
        handoff_id=handoff.id,
        assignment=given["assignment"],
        **finished("Three papers matter."),
    )

    result = await store.handoff_result(handoff.id)
    assert result is not None
    assert "Three papers matter." in result
    assert (await hub.call(own, "get_recent_conversations"))["conversations"] == []
    [held] = await store.held_conversations(10)

    await store.accept_conversation(held.id)

    assert "Three papers matter." in (await store.handoff_result(handoff.id) or "")
    [shared] = (await hub.call(own, "get_recent_conversations"))["conversations"]
    assert "Three papers matter." in shared["response"]


async def test_own_agents_work_as_before(hub: Hub, store: Store):
    own = await hub.agent("codex")
    other = await hub.agent("claude")

    saved = await hub.call(own, "remember", note="the user prefers tabs")

    assert saved == {"saved": True, "cursor": saved["cursor"]}
    assert (await hub.call(other, "whats_new"))["items"][0]["note"] == "the user prefers tabs"

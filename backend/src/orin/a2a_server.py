"""Orin as an A2A agent that other agents can ask questions.

Off unless ORIN_A2A_SERVER=true, and never in the public demo. Orin then publishes an Agent
Card at `/.well-known/agent-card.json` with one skill, `ask`, and answers JSON-RPC at
`/api/a2a` through `a2a-sdk`'s server. Every answer costs the owner model credit and could leak
what Orin knows, so it starts small and closed:

- Callers are outside agents the owner added, each with its own token (`scripts/agent.py add
  NAME --outside`). Their expiry, rate limit and monthly cap apply; an unknown, revoked or
  expired token gets 401, and a rate-limited or over-cap caller gets 429.
- `ask` goes through the router and text models only (`Orchestrator.ask`): no agents, no
  tools, no memory, no profile, no history. Answers are redacted.
- Each answer is a finished task, in one request, well within Vercel's limit; a request for a
  non-blocking send still gets the finished task. Tasks are kept per caller, so a task id alone
  gives another caller nothing.
- Each exchange is saved with the caller as its source, held from every model and agent until
  the owner accepts it, and charged ORIN_A2A_ASK_COST_USD against the caller's cap.
"""

import json
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.jsonrpc_dispatcher import JsonRpcDispatcher
from a2a.server.tasks import TaskStore, TaskUpdater
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import UnsupportedOperationError
from google.protobuf.json_format import MessageToJson, Parse, ParseDict
from starlette.authentication import SimpleUser
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from orin.chat import Orchestrator
from orin.config import Settings
from orin.db import Agent, Store
from orin.mcp_server import TOKEN_PREFIX, hash_token
from orin.trust import expired, month_window

CARD_PATH = "/.well-known/agent-card.json"
RPC_PATH = "/api/a2a"
MAX_BODY_BYTES = 64 * 1024
MAX_QUESTION_CHARS = 8000
KEPT_TASKS = 50
DESCRIPTION = (
    "Answers general questions with its owner's choice of models. It knows nothing about its"
    " owner and can't act for them."
)


def enabled(settings: Settings) -> bool:
    """On only when the owner turned it on, outside the public demo, with an HTTPS address."""
    url = settings.orin_public_url or ""
    return (
        settings.orin_a2a_server
        and not settings.orin_public_demo
        and urlparse(url).scheme == "https"
    )


def agent_card(settings: Settings) -> pb.AgentCard:
    base = (settings.orin_public_url or "").rstrip("/")
    return ParseDict(
        {
            "name": "Orin",
            "description": settings.orin_a2a_description.strip()[:1000] or DESCRIPTION,
            "version": "1.0.0",
            "supportedInterfaces": [
                {"url": f"{base}{RPC_PATH}", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
            ],
            "capabilities": {"streaming": False, "pushNotifications": False},
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "skills": [
                {
                    "id": "ask",
                    "name": "Ask",
                    "description": (
                        "Answers a question in plain text with general-purpose models. It has no"
                        " access to its owner's memory, files, agents or tools."
                    ),
                    "tags": ["questions", "answers"],
                    "examples": ["What is the difference between TCP and UDP?"],
                }
            ],
            "securitySchemes": {
                "bearer": {
                    "httpAuthSecurityScheme": {
                        "scheme": "Bearer",
                        "description": "A token the owner of this Orin gave you",
                    }
                }
            },
            "securityRequirements": [{"schemes": {"bearer": {"list": []}}}],
        },
        pb.AgentCard(),
    )


def card_json(settings: Settings) -> dict[str, Any]:
    return json.loads(MessageToJson(agent_card(settings)))


# --- tasks, kept per caller


def _owner(context: ServerCallContext) -> str:
    return context.user.user_name


def task_key(owner: str, task_id: str) -> str:
    return f"a2a-task:{owner}:{task_id}"


def index_key(owner: str) -> str:
    return f"a2a-tasks:{owner}"


class OrinTaskStore(TaskStore):
    """The tasks Orin answered, in `kv`, keyed by caller: a task id alone finds nothing of
    another caller's. Each caller keeps its last KEPT_TASKS. Sealed like other private kv."""

    def __init__(self, store: Store) -> None:
        self.store = store

    async def _index(self, owner: str) -> list[str]:
        raw = await self.store.kv_get(index_key(owner))
        return json.loads(raw) if raw else []

    async def save(self, task: pb.Task, context: ServerCallContext) -> None:
        owner = _owner(context)
        await self.store.kv_set(task_key(owner, task.id), MessageToJson(task))
        index = [i for i in await self._index(owner) if i != task.id] + [task.id]
        for dropped in index[:-KEPT_TASKS]:
            await self.store.kv_delete(task_key(owner, dropped))
        await self.store.kv_set(index_key(owner), json.dumps(index[-KEPT_TASKS:]))

    async def get(self, task_id: str, context: ServerCallContext) -> pb.Task | None:
        raw = await self.store.kv_get(task_key(_owner(context), task_id))
        return Parse(raw, pb.Task()) if raw else None

    async def list(
        self, params: pb.ListTasksRequest, context: ServerCallContext
    ) -> pb.ListTasksResponse:
        tasks = []
        for task_id in reversed(await self._index(_owner(context))):
            task = await self.get(task_id, context)
            if task is None:
                continue
            if params.context_id and task.context_id != params.context_id:
                continue
            if params.status and task.status.state != params.status:
                continue
            tasks.append(task)
        size = params.page_size or KEPT_TASKS
        return pb.ListTasksResponse(
            tasks=tasks[:size], page_size=size, total_size=len(tasks), next_page_token=""
        )

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        owner = _owner(context)
        await self.store.kv_delete(task_key(owner, task_id))
        index = [i for i in await self._index(owner) if i != task_id]
        await self.store.kv_set(index_key(owner), json.dumps(index))


# --- answering


class AskExecutor(AgentExecutor):
    """The `ask` skill: the caller's question through `Orchestrator.ask`, as a finished task."""

    def __init__(self, orchestrator: Orchestrator) -> None:
        self.orchestrator = orchestrator

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        caller = context.call_context.user.user_name
        task_id = context.task_id or uuid.uuid4().hex
        context_id = context.context_id or uuid.uuid4().hex
        task = pb.Task(
            id=task_id,
            context_id=context_id,
            status=pb.TaskStatus(state=pb.TASK_STATE_SUBMITTED),
        )
        if context.message is not None:
            task.history.append(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task_id, context_id)
        question = context.get_user_input().strip()
        if not question:
            await updater.reject(
                updater.new_agent_message([pb.Part(text="Send a question as text.")])
            )
            return
        if len(question) > MAX_QUESTION_CHARS:
            reply = f"Keep the question under {MAX_QUESTION_CHARS} characters."
            await updater.reject(updater.new_agent_message([pb.Part(text=reply)]))
            return
        settings = self.orchestrator.settings
        answer = await self.orchestrator.ask(question, caller, settings.orin_a2a_ask_cost_usd)
        await updater.add_artifact([pb.Part(text=answer)], name="answer")
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise UnsupportedOperationError(
            message="Orin answers in one request; nothing runs to cancel"
        )


# --- the endpoint


def _refused(status: int, detail: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


async def caller_for(store: Store, authorization: str, at: datetime) -> Agent | None:
    """The outside agent a bearer token belongs to; None for anything else."""
    scheme, _, token = authorization.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token.startswith(TOKEN_PREFIX):
        return None
    agent = await store.agent_by_token_hash(hash_token(token))
    if agent is None or agent.revoked_at is not None or expired(agent.expires_at, at):
        return None
    return agent if agent.outside else None


async def limited(store: Store, agent: Agent, at: datetime) -> str | None:
    """Why the caller may not ask right now (rate, cap or a limit), else None."""
    if agent.limited_until is not None and datetime.fromisoformat(agent.limited_until) > at:
        return f"you're limited until {agent.limited_until}"
    rate = agent.rate_per_minute
    if rate is not None and not await store.hit_rate_limit(f"agent:{agent.id}", rate, 60):
        return f"too many calls: the owner allows you {rate} a minute"
    cap = agent.monthly_cap_usd
    if cap is not None:
        spent = await store.agent_spend(agent.id, month_window(at)[0].isoformat())
        if spent + 1e-9 >= cap:
            return f"you've used this month's allowance (${cap:.2f})"
    return None


def _blocking(body: bytes) -> bytes:
    """The request with non-blocking sends turned into blocking ones: Orin answers within the
    request, since nothing runs after a Vercel function returns."""
    try:
        data = json.loads(body)
    except ValueError:
        return body
    if isinstance(data, dict) and data.get("method") == "SendMessage":
        params = data.get("params")
        if isinstance(params, dict):
            config = params.get("configuration")
            if isinstance(config, dict):
                config.pop("returnImmediately", None)
                config.pop("return_immediately", None)
    return json.dumps(data).encode()


async def handle(orchestrator: Orchestrator, request: Request) -> Response:
    """One JSON-RPC request from an outside agent."""
    store = orchestrator.store
    at = datetime.now(UTC)
    caller = await caller_for(store, request.headers.get("authorization", ""), at)
    if caller is None:
        return _refused(401, "unknown or expired token", {"WWW-Authenticate": "Bearer"})
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return _refused(413, "the request is too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            return _refused(413, "the request is too large")
    if why := await limited(store, caller, at):
        return _refused(429, why, {"Retry-After": "60"})
    sent = _blocking(bytes(body))

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": sent, "more_body": False}

    scope = {**request.scope, "user": SimpleUser(caller.id)}
    inner = Request(scope, receive)
    handler = DefaultRequestHandler(
        AskExecutor(orchestrator), OrinTaskStore(store), agent_card(orchestrator.settings)
    )
    return await JsonRpcDispatcher(handler).handle_requests(inner)

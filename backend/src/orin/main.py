"""FastAPI application."""

import json
import logging
import re
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import datetime
from typing import Annotated, Any, Literal
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    SecretStr,
    StringConstraints,
    model_validator,
)
from starlette.datastructures import State
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from orin import a2a_server as a2a_server_module
from orin import agent_cards, applications, calendar, cv, gmail, google, google_docs, remote
from orin.availability import Availability
from orin.calendar import CalendarError
from orin.card_text import UnsupportedSignIn, credential_scheme
from orin.chat import Orchestrator, gather_reply
from orin.config import Settings, get_settings
from orin.crypto import Cipher, Unreadable
from orin.db import (
    A2A_AGENT,
    AWAITING_INPUT,
    MCP_AGENT,
    OUTSIDE_TRUST,
    OWN_TRUST,
    SHARE_KEYS,
    Agent,
    Fact,
    Handoff,
    Store,
    make_store,
)
from orin.documents import MAX_BYTES as MAX_DOCUMENT_BYTES
from orin.gateway import HealthStatus, ModelGateway
from orin.handoffs import (
    NoAgent,
    agent_status,
    clear_limit,
    decide_approval,
    dispatch_waiting,
    hand_off,
    mark_limited,
    reassign,
    release_agent,
    utcnow,
)
from orin.jobs import (
    MAX_JOBS,
    CronError,
    Job,
    JobKind,
    JobsBusy,
    add_job,
    delete_job,
    last_run,
    load_jobs,
    new_job,
    run_due_jobs,
    run_job,
    update_job,
)
from orin.mcp_server import (
    READ_SCOPE,
    WRITE_SCOPE,
    build_mcp_server,
    hash_token,
    mcp_http_app,
    new_token,
)
from orin.owner_tokens import bearer, new_owner_token, owner_token_for, owner_token_id
from orin.privacy import NOT_SENSITIVE
from orin.record import ACTIVITY_LIMIT, activity, track_record
from orin.registry import MODELS
from orin.reminders import (
    Reminder,
    ReminderError,
    RemindersBusy,
    add_reminder,
    delete_reminder,
    load_reminders,
    owner_zone,
    send_due_reminders,
    snooze_reminder,
    when,
)
from orin.roles import ROLE_NAME, load_roles
from orin.router import AGENT_PREFIX
from orin.security import (
    MIN_OWNER_TOKEN_LENGTH,
    SESSION_SECONDS,
    SecurityHeaders,
    client_key,
    issue_session,
    session_cookie_name,
    session_is_valid,
    uses_https,
)
from orin.semantic import chunk_text, embedder_from_settings
from orin.telegram import (
    bot_for,
    expire_and_tell,
    handle_update,
    handoff_finished,
    notify,
    tell_if_flagged,
    tell_owner,
)
from orin.trust import MAX_TOKEN_DAYS, expiry, month_window, outside_defaults
from orin.vault import MAX_FILE_BYTES, denied, is_text_name, valid_vault_path
from orin.voice import MAX_AUDIO_BYTES, NotConfigured, VoiceError, transcribe

logger = logging.getLogger(__name__)

IMAGE_NAME = re.compile(r"^[0-9a-f]{32}\.png$")

LOGIN_ATTEMPTS = 10
LOGIN_WINDOW_SECONDS = 15 * 60
DEMO_CALLS_PER_CLIENT = 20
DEMO_CLIENT_WINDOW_SECONDS = 60 * 60
DEMO_CALLS_PER_DAY = 300
DAY_SECONDS = 24 * 60 * 60


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # The MCP hub's session manager can only start once, so each app run builds a fresh one.
    settings = get_settings()

    async def store() -> Store:
        return (await orchestrator_for(app.state)).store

    server = build_mcp_server(store, settings)
    app.state.mcp = mcp_http_app(server, settings)
    async with server.session_manager.run():
        yield


# The API docs are off: nothing uses them, and they'd map the API for anyone who finds them.
app = FastAPI(title="Orin", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


async def list_busy(_request: Request, error: Exception) -> JSONResponse:
    """A list (jobs, reminders, applications) kept changing underneath a change: retry."""
    return JSONResponse({"detail": str(error)}, status_code=409)


for _busy in (JobsBusy, RemindersBusy, applications.ApplicationsBusy):
    app.add_exception_handler(_busy, list_busy)


SEALED_DETAIL = (
    "Stored memory is sealed. Set ORIN_ENCRYPTION_KEY, or add the old key to"
    " ORIN_OLD_ENCRYPTION_KEYS."
)


@app.exception_handler(Unreadable)
async def sealed_memory(_request: Request, _error: Unreadable) -> JSONResponse:
    """Sealed text that no configured key opens: a setup problem, not a server bug."""
    return JSONResponse({"detail": SEALED_DETAIL}, status_code=503)


app.add_middleware(SecurityHeaders)


def build_orchestrator() -> Orchestrator:
    settings = get_settings()
    gateway = ModelGateway(settings)
    database_url = settings.database_url.get_secret_value() if settings.database_url else None
    store = make_store(
        database_url,
        settings.database_path,
        embedder_from_settings(settings),
        Cipher.from_settings(settings),
    )
    return Orchestrator(settings, gateway, store, Availability(gateway))


async def orchestrator_for(state: State) -> Orchestrator:
    # Built on first use, shared by the API and the MCP hub (one store and pool per process).
    # Tests set `app.state.orchestrator` directly. Async so it runs on the event loop: with no
    # await between the check and the assignment, overlapping first requests can't each build
    # a store (and a connection pool).
    if getattr(state, "orchestrator", None) is None:
        state.orchestrator = build_orchestrator()
    return state.orchestrator


async def get_orchestrator(request: Request) -> Orchestrator:
    return await orchestrator_for(request.app.state)


OrchestratorDep = Annotated[Orchestrator, Depends(get_orchestrator)]


def owner_secret(settings: Settings) -> str | None:
    """The token that protects this instance, or None when it is deliberately open."""
    token = settings.orin_owner_token
    if token is None:
        if settings.orin_public_demo or (settings.orin_local_open and not settings.vercel):
            return None
        raise HTTPException(status_code=503, detail="ORIN_OWNER_TOKEN is not set")
    secret = token.get_secret_value()
    if len(secret) < MIN_OWNER_TOKEN_LENGTH:
        raise HTTPException(
            status_code=503,
            detail=f"ORIN_OWNER_TOKEN must be at least {MIN_OWNER_TOKEN_LENGTH} characters",
        )
    return secret


async def require_owner(request: Request, orchestrator: OrchestratorDep) -> None:
    settings = orchestrator.settings
    secret = owner_secret(settings)
    if secret is None:
        return
    authorization = request.headers.get("authorization")
    if authorization is not None:
        # A client that sends credentials is judged by them alone, so a bad, empty or
        # non-bearer value never falls back to a cookie that happens to ride along.
        token = bearer(authorization)
        if token is None or await owner_token_for(orchestrator.store, token) is None:
            raise HTTPException(
                status_code=401,
                detail="owner token not recognised",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return
    session = request.cookies.get(session_cookie_name(uses_https(request, settings)))
    if session is None or not session_is_valid(session, secret):
        raise HTTPException(
            status_code=401,
            detail="owner session required",
            headers={"WWW-Authenticate": "Cookie"},
        )


async def enforce_limit(store: Store, key: str, limit: int, window_seconds: int) -> None:
    if not await store.hit_rate_limit(key, limit, window_seconds):
        raise HTTPException(
            status_code=429,
            detail="too many requests",
            headers={"Retry-After": str(window_seconds)},
        )


async def limit_public_demo(request: Request, orchestrator: OrchestratorDep) -> None:
    """Model calls cost money, so an open demo gets a per-client limit and a daily cap."""
    settings = orchestrator.settings
    if not settings.orin_public_demo:
        return
    store = orchestrator.store
    client = client_key(request, settings)
    await enforce_limit(store, f"demo:{client}", DEMO_CALLS_PER_CLIENT, DEMO_CLIENT_WINDOW_SECONDS)
    await enforce_limit(store, "demo:all", DEMO_CALLS_PER_DAY, DAY_SECONDS)


def no_public_demo(orchestrator: OrchestratorDep) -> None:
    # Demo visitors share one store; agents and handoffs are the owner's alone.
    if orchestrator.settings.orin_public_demo:
        raise HTTPException(status_code=404, detail="not found")


public = APIRouter(prefix="/api")
protected = APIRouter(prefix="/api", dependencies=[Depends(require_owner)])
owner_only = APIRouter(
    prefix="/api", dependencies=[Depends(require_owner), Depends(no_public_demo)]
)


class SessionStatus(BaseModel):
    required: bool


class SessionRequest(BaseModel):
    token: Annotated[str, StringConstraints(min_length=1, max_length=512)]


class CliTokenRequest(SessionRequest):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class CliTokenResponse(BaseModel):
    token: str


async def check_owner_key(key: str, request: Request, orchestrator: OrchestratorDep) -> str | None:
    settings = orchestrator.settings
    secret = owner_secret(settings)
    if secret is None:
        return None
    await enforce_limit(
        orchestrator.store,
        f"login:{client_key(request, settings)}",
        LOGIN_ATTEMPTS,
        LOGIN_WINDOW_SECONDS,
    )
    if not secrets.compare_digest(key.encode(), secret.encode()):
        raise HTTPException(status_code=401, detail="that key didn't fit")
    return secret


@public.get("/session")
async def session_status(orchestrator: OrchestratorDep) -> SessionStatus:
    return SessionStatus(required=owner_secret(orchestrator.settings) is not None)


@public.post("/session", status_code=204)
async def create_session(
    body: SessionRequest, request: Request, orchestrator: OrchestratorDep
) -> Response:
    """Swap the owner token for an HttpOnly session cookie that page scripts can't read."""
    response = Response(status_code=204)
    secret = await check_owner_key(body.token, request, orchestrator)
    if secret is None:
        return response
    secure = uses_https(request, orchestrator.settings)
    response.set_cookie(
        session_cookie_name(secure),
        issue_session(secret),
        max_age=SESSION_SECONDS,
        path="/",
        secure=secure,
        httponly=True,
        samesite="strict",
    )
    return response


@public.post("/cli/token", status_code=201, dependencies=[Depends(no_public_demo)])
async def issue_cli_token(
    body: CliTokenRequest, request: Request, response: Response, orchestrator: OrchestratorDep
) -> CliTokenResponse:
    if await check_owner_key(body.token, request, orchestrator) is None:
        raise HTTPException(status_code=403, detail="this instance doesn't require an owner key")
    token = new_owner_token()
    await orchestrator.store.create_owner_token(owner_token_id(), body.name, hash_token(token))
    response.headers["Cache-Control"] = "no-store"
    return CliTokenResponse(token=token)


@public.delete("/session", status_code=204)
async def end_session(request: Request, orchestrator: OrchestratorDep) -> Response:
    secure = uses_https(request, orchestrator.settings)
    response = Response(status_code=204)
    response.delete_cookie(
        session_cookie_name(secure), path="/", secure=secure, httponly=True, samesite="strict"
    )
    return response


class HealthResponse(BaseModel):
    status: Literal["ok"]
    meta_api: HealthStatus
    open_weights_hosts: list[str]
    # "off": memory and conversations are stored as plain text (no ORIN_ENCRYPTION_KEY).
    encryption: Literal["on", "off"]


@public.get("/health")
async def health(orchestrator: OrchestratorDep) -> HealthResponse:
    gateway = orchestrator.gateway
    return HealthResponse(
        status="ok",
        meta_api=await gateway.meta_api_status(),
        open_weights_hosts=gateway.open_weights_host_names(),
        encryption="on" if orchestrator.store.cipher.on else "off",
    )


class ChatRequest(BaseModel):
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]


@protected.post("/chat", dependencies=[Depends(limit_public_demo)])
async def chat(body: ChatRequest, orchestrator: OrchestratorDep) -> StreamingResponse:
    async def events() -> AsyncIterator[str]:
        async for event in orchestrator.chat(body.message):
            yield f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class Answer(BaseModel):
    answer: str
    images: list[str]


@owner_only.post("/ask")
async def ask(body: ChatRequest, orchestrator: OrchestratorDep) -> Answer:
    """The whole answer in one response, for clients that can't read a stream (a phone shortcut)."""
    reply = await gather_reply(orchestrator, body.message)
    return Answer(answer=reply.joined, images=[f"/api/images/{name}" for name in reply.images])


@protected.get("/history")
async def history(
    orchestrator: OrchestratorDep, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> list[dict]:
    # Demo visitors share one store, so one visitor's prompts must never reach another.
    if orchestrator.settings.orin_public_demo:
        return []
    # Orin's own calls only: agent-logged rows have no route card for the board to draw yet.
    conversations = await orchestrator.store.recent_conversations(limit, source="orin")
    return [conversation.__dict__ for conversation in conversations]


class TargetStatus(BaseModel):
    id: str
    name: str
    output: str
    cost: str
    strengths: list[str]
    available: bool
    reason: str | None


async def agent_targets(orchestrator: Orchestrator) -> list[TargetStatus]:
    """The owner's connected agents, as the router sees them; none in the public demo."""
    if orchestrator.settings.orin_public_demo:
        return []
    at = utcnow()
    result = []
    for agent in await orchestrator.store.list_agents():
        if agent.revoked_at is not None:
            continue
        status = agent_status(agent, at)
        result.append(
            TargetStatus(
                id=f"{AGENT_PREFIX}{agent.id}",
                name=agent.name,
                output="agent",
                # Outside agents are run by someone else; the owner's own run on their plans.
                cost="outside" if agent.kind == A2A_AGENT else "subscription",
                strengths=agent.strengths,
                available=status.available,
                reason=status.reason,
            )
        )
    return result


@protected.get("/targets")
async def targets(orchestrator: OrchestratorDep) -> list[TargetStatus]:
    result = []
    for model in MODELS.values():
        if model.optional and not orchestrator.gateway.configured(model.id):
            continue
        status = orchestrator.availability.status(model.id)
        result.append(
            TargetStatus(
                id=model.id,
                name=model.name,
                output=model.output,
                cost=model.cost,
                strengths=list(model.strengths),
                available=status.available,
                reason=status.reason,
            )
        )
    return result + await agent_targets(orchestrator)


class SkillOut(BaseModel):
    name: str
    description: str
    tags: list[str]


class CardOut(BaseModel):
    """An Agent Card as read, for the owner to review. All of its text is the publisher's."""

    url: str
    name: str
    description: str
    version: str
    provider: str | None
    endpoint: str | None
    binding: str | None
    skills: list[SkillOut]
    security: list[str]
    push: bool
    signed: Literal["valid", "invalid", "unsigned"]
    signature_note: str | None
    warnings: list[str]
    sha256: str
    checked_at: str


class CardChangeOut(BaseModel):
    """A re-read card that differs from the accepted one; nothing changes until accepted."""

    card: CardOut
    changes: list[str]


class AgentOut(BaseModel):
    id: str
    name: str
    scopes: list[str]
    subscribed: bool
    revoked: bool
    last_seen_at: str | None
    limited_until: str | None
    limited_reason: str | None
    available: bool
    reason: str | None
    role: str | None = None
    # "mcp": connects to Orin with its token. "a2a": an outside agent Orin calls.
    kind: str = MCP_AGENT
    strengths: list[str] = []
    style: str | None = None
    created_at: str = ""
    card_url: str | None = None
    endpoint: str | None = None
    provider: str | None = None
    description: str | None = None
    card_signed: str | None = None
    card_checked_at: str | None = None
    skills: list[SkillOut] = []
    card_change: CardChangeOut | None = None
    # "own" (trusted like the owner) or "outside" (see orin.trust).
    trust: str = OWN_TRUST
    sharing: list[str] = []
    expires_at: str | None = None
    rate_per_minute: int | None = None
    monthly_cap_usd: float | None = None
    # What the agent reported spending on its steps this calendar month (UTC).
    spent_this_month: float = 0.0
    # The credential an A2A agent's card asks for ("Bearer token", "API key in the X-Key
    # header"), and when the owner last set it. The credential itself is never returned.
    credential: str | None = None
    credential_at: str | None = None
    # Its track record over the last 90 days (see orin.record), and why it is flagged, if it is.
    record: dict[str, Any] = {}
    flag: str | None = None


def credential_needed(agent: Agent) -> str | None:
    if agent.kind != A2A_AGENT:
        return None
    try:
        scheme = credential_scheme(json.loads(agent.card or "{}"))
    except UnsupportedSignIn:
        return None
    if scheme is None:
        return None
    return "Bearer token" if scheme.kind == "bearer" else f"API key in the {scheme.header} header"


def card_out(preview: agent_cards.CardPreview) -> CardOut:
    return CardOut(**preview.out())


def card_change_key(agent_id: str) -> str:
    """Where a re-read card that differs from the accepted one waits for the owner."""
    return f"agent:{agent_id}:card"


async def pending_card(
    store: Store, agent_id: str
) -> tuple[agent_cards.CardPreview, list[str]] | None:
    raw = await store.kv_get(card_change_key(agent_id))
    if raw is None:
        return None
    data = json.loads(raw)
    return agent_cards.CardPreview.from_dict(data["card"]), data["changes"]


async def agent_out(store: Store, agent: Agent) -> AgentOut:
    at = utcnow()
    status = agent_status(agent, at)
    summary = agent_cards.stored_summary(agent.card)
    change = await pending_card(store, agent.id) if agent.kind == A2A_AGENT else None
    return AgentOut(
        id=agent.id,
        name=agent.name,
        scopes=agent.scopes,
        subscribed=agent.subscribed,
        revoked=agent.revoked_at is not None,
        last_seen_at=agent.last_seen_at,
        limited_until=agent.limited_until,
        limited_reason=agent.limited_reason,
        available=status.available,
        reason=status.reason,
        role=agent.role,
        kind=agent.kind,
        strengths=agent.strengths,
        style=agent.style,
        created_at=agent.created_at,
        card_url=agent.card_url,
        endpoint=agent.endpoint,
        provider=agent.provider,
        description=agent.description,
        card_signed=agent.card_signed,
        card_checked_at=agent.card_checked_at,
        skills=[SkillOut(**asdict(skill)) for skill in summary.skills] if summary else [],
        card_change=CardChangeOut(card=card_out(change[0]), changes=change[1]) if change else None,
        trust=agent.trust,
        sharing=agent.sharing,
        expires_at=agent.expires_at,
        rate_per_minute=agent.rate_per_minute,
        monthly_cap_usd=agent.monthly_cap_usd,
        spent_this_month=await store.agent_spend(agent.id, month_window(at)[0].isoformat()),
        credential=credential_needed(agent),
        credential_at=agent.credential_at,
        record=(record := await track_record(store, agent.id, at)).out(),
        flag=record.flag() if agent.revoked_at is None else None,
    )


class ProgressOut(BaseModel):
    source: str
    note: str
    created_at: str


class RemoteOut(BaseModel):
    """A handoff sent to an outside agent over A2A, as the board shows it. The question is the
    agent's own words, shown as plain text."""

    task_id: str
    state: str
    question: str | None = None
    # Whether the agent pushes updates; otherwise Orin checks the task itself.
    push: bool = False
    updated_at: str | None = None


class HandoffOut(BaseModel):
    id: str
    agent_id: str
    task: str
    reason: str
    context_refs: list[str]
    status: str
    created_at: str
    picked_up_at: str | None
    done_at: str | None
    assignment: int
    role: str | None
    limits: dict[str, Any]
    deadline: str | None
    steps: int
    cost_usd: float
    timeouts: int
    outcome: dict[str, Any] | None
    approval: dict[str, Any] | None
    progress: list[ProgressOut] | None = None
    result: str | None = None
    remote: RemoteOut | None = None
    # The owner's rating of the finished work ("good" or "poor"), with their note.
    rating: str | None = None
    rating_note: str | None = None
    rated_at: str | None = None


HANDOFF_HIDDEN = {"result_event_cursor", "remote", "remote_task_id", "remote_context_id"}


def handoff_out(handoff: Handoff) -> HandoffOut:
    out = HandoffOut(**{k: v for k, v in handoff.__dict__.items() if k not in HANDOFF_HIDDEN})
    known = handoff.remote or {}
    if handoff.remote_task_id and known.get("assignment") == handoff.assignment:
        out.remote = RemoteOut(
            task_id=handoff.remote_task_id,
            state=str(known.get("state") or "submitted"),
            question=known.get("question") if handoff.status == AWAITING_INPUT else None,
            push=bool(known.get("push")),
            updated_at=known.get("updated_at"),
        )
    return out


async def deliver(orchestrator: Orchestrator) -> None:
    """Send handoffs now assigned to outside agents, and cancel remote tasks that no longer
    stand for theirs (see `orin.remote`)."""
    store, settings = orchestrator.store, orchestrator.settings
    await remote.sync(store, settings, tell_owner(store, settings))


async def agent_or_404(store: Store, agent_id: str) -> Agent:
    agent = await store.agent(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="no such agent")
    return agent


@owner_only.get("/agents")
async def agents(orchestrator: OrchestratorDep) -> list[AgentOut]:
    store = orchestrator.store
    return [await agent_out(store, agent) for agent in await store.list_agents()]


AgentName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Strength = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Strengths = Annotated[list[Strength], Field(max_length=20)]
RoleName = Annotated[str, StringConstraints(pattern=ROLE_NAME.pattern)]
Style = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
CardURL = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Trust = Literal["own", "outside"]
ShareKey = Literal["memory", "profile", "conversations", "vault"]
TokenDays = Annotated[int, Field(ge=1, le=MAX_TOKEN_DAYS)]
CallsPerMinute = Annotated[int, Field(ge=1, le=600)]
MonthlyCap = Annotated[float, Field(ge=0, le=10000)]


class NewAgent(BaseModel):
    name: AgentName
    write: bool = True
    strengths: Strengths = []
    role: RoleName | None = None
    # An outside agent Orin calls over A2A, from the card at this address. Its strengths are
    # what the owner picked from the card or wrote: nothing is copied from the card unpicked.
    card_url: CardURL | None = None
    # An endpoint on another host than the card needs the owner's explicit yes.
    allow_other_host: bool = False
    style: Style | None = None
    # An outside agent connecting over MCP: its writes are held, it reads only what the owner
    # shares, and its token runs out (after 30 days unless `expires_in_days` says otherwise).
    # A card's agent is always outside.
    trust: Trust = "own"
    expires_in_days: TokenDays | None = None


class CreatedAgent(BaseModel):
    agent: AgentOut
    # Shown once: only its hash is stored. Keep it in the agent's config or the OS keychain.
    # None for an A2A agent, which never connects to Orin.
    token: str | None


class CardRequest(BaseModel):
    url: CardURL


def agent_id_for(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "agent"
    return f"{slug[:32]}-{secrets.token_hex(2)}"


def card_refused(error: agent_cards.CardError) -> HTTPException:
    return HTTPException(status_code=422, detail=f"Couldn't use that card: {error}.")


async def read_card(url: str) -> agent_cards.CardPreview:
    try:
        return await agent_cards.read_card(url, utcnow().isoformat())
    except agent_cards.CardError as error:
        raise card_refused(error) from error


def usable_endpoint(preview: agent_cards.CardPreview, allow_other_host: bool) -> None:
    try:
        agent_cards.check_endpoint(preview, allow_other_host)
    except agent_cards.CardError as error:
        raise card_refused(error) from error


@owner_only.post("/agents/cards/preview")
async def preview_card(body: CardRequest, orchestrator: OrchestratorDep) -> CardOut:
    """Read an outside agent's card and say what to look at; nothing is saved."""
    return card_out(await read_card(body.url))


async def known_role(store: Store, role: str | None) -> None:
    if role is not None and role not in await load_roles(store):
        raise HTTPException(status_code=422, detail=f"no role {role}; define it first")


@owner_only.post("/agents", status_code=201)
async def create_agent(body: NewAgent, orchestrator: OrchestratorDep) -> CreatedAgent:
    """Connect an agent: what `scripts/agent.py add` does, for `orin agents scan`; or, with
    `card_url`, add an outside agent that Orin calls over A2A."""
    store = orchestrator.store
    await known_role(store, body.role)
    if body.card_url is not None:
        preview = await read_card(body.card_url)
        try:
            agent = await agent_cards.add_agent(
                store,
                preview,
                agent_id_for(body.name),
                body.name,
                body.strengths,
                body.allow_other_host,
            )
        except agent_cards.DuplicateCard as error:
            raise HTTPException(status_code=409, detail=f"{error}.") from error
        except agent_cards.CardError as error:
            raise card_refused(error) from error
        token = None
    else:
        token = new_token()
        scopes = [READ_SCOPE, WRITE_SCOPE] if body.write else [READ_SCOPE]
        agent = await store.create_agent(
            agent_id_for(body.name), body.name, hash_token(token), scopes, body.strengths
        )
    if body.role is not None:
        await store.set_agent_role(agent.id, body.role)
    changes: dict[str, Any] = {"style": body.style} if body.style else {}
    at = utcnow()
    if body.card_url is not None or body.trust == OUTSIDE_TRUST:
        changes |= outside_defaults(at, token=body.card_url is None)
    if body.expires_in_days is not None and body.card_url is None:
        changes["expires_at"] = expiry(body.expires_in_days, at)
    await store.update_agent(agent.id, changes)
    created = await agent_out(store, await agent_or_404(store, agent.id))
    return CreatedAgent(agent=created, token=token)


class AgentChange(BaseModel):
    """What the owner changes on an agent; fields left out stay as they are."""

    name: AgentName | None = None
    strengths: Strengths | None = None
    # Empty clears the note.
    style: Style | None = None
    # null gives the agent any work.
    role: RoleName | None = None
    trust: Trust | None = None
    # What an outside agent may read; the whole list, replacing the last.
    sharing: Annotated[list[ShareKey], Field(max_length=len(SHARE_KEYS))] | None = None
    # null removes the limit (an outside agent keeps one: refused).
    rate_per_minute: CallsPerMinute | None = None
    monthly_cap_usd: MonthlyCap | None = None
    # A token valid this many days from now; null for one that never runs out (own agents).
    expires_in_days: TokenDays | None = None


@owner_only.patch("/agents/{agent_id}")
async def change_agent(agent_id: str, body: AgentChange, orchestrator: OrchestratorDep) -> AgentOut:
    store = orchestrator.store
    agent = await agent_or_404(store, agent_id)
    if agent.revoked_at is not None:
        raise HTTPException(status_code=409, detail="The agent is revoked.")
    sent = body.model_fields_set
    if "role" in sent:
        await known_role(store, body.role)
        await store.set_agent_role(agent_id, body.role)
    if "strengths" in sent and body.strengths is not None:
        await store.update_agent_strengths(agent_id, body.strengths)
    changes: dict[str, Any] = {}
    if "name" in sent and body.name is not None:
        changes["name"] = body.name
    if "style" in sent:
        changes["style"] = body.style or None
    changes |= trust_changes(agent, body, sent, utcnow())
    await store.update_agent(agent_id, changes)
    return await agent_out(store, await agent_or_404(store, agent_id))


def trust_changes(agent: Agent, body: AgentChange, sent: set[str], at: datetime) -> dict[str, Any]:
    """The trust, sharing, limits and expiry the owner set, checked against the agent's kind:
    a card's agent stays outside, and an outside agent with a token keeps it expiring."""
    trust = body.trust if "trust" in sent and body.trust is not None else agent.trust
    if agent.kind == A2A_AGENT and trust != OUTSIDE_TRUST:
        raise HTTPException(status_code=422, detail="An agent reached over A2A is always outside.")
    changes: dict[str, Any] = {}
    if trust != agent.trust:
        changes["trust"] = trust
        if trust == OUTSIDE_TRUST:
            # Becoming outside starts from nothing shared and the default limits.
            defaults = outside_defaults(at, token=agent.kind == MCP_AGENT)
            changes |= {k: v for k, v in defaults.items() if k != "expires_at"}
            if agent.kind == MCP_AGENT and agent.expires_at is None:
                changes["expires_at"] = defaults["expires_at"]
    if "sharing" in sent and body.sharing is not None:
        changes["sharing"] = list(dict.fromkeys(body.sharing))
    if "rate_per_minute" in sent:
        changes["rate_per_minute"] = body.rate_per_minute
    if "monthly_cap_usd" in sent:
        changes["monthly_cap_usd"] = body.monthly_cap_usd
    if "expires_in_days" in sent:
        if body.expires_in_days is not None:
            changes["expires_at"] = expiry(body.expires_in_days, at)
        elif trust == OUTSIDE_TRUST and agent.kind == MCP_AGENT:
            raise HTTPException(status_code=422, detail="An outside agent's token must expire.")
        else:
            changes["expires_at"] = None
    if trust == OUTSIDE_TRUST and changes.get("rate_per_minute", 0) is None:
        raise HTTPException(status_code=422, detail="An outside agent keeps a call rate limit.")
    return changes


async def a2a_agent(store: Store, agent_id: str) -> Agent:
    agent = await agent_or_404(store, agent_id)
    if agent.kind != A2A_AGENT:
        raise HTTPException(status_code=409, detail="The agent has no Agent Card.")
    if agent.revoked_at is not None:
        raise HTTPException(status_code=409, detail="The agent is revoked.")
    return agent


@owner_only.post("/agents/{agent_id}/card/refresh")
async def refresh_card(agent_id: str, orchestrator: OrchestratorDep) -> AgentOut:
    """Read the agent's card again. A changed card waits for the owner: until it's accepted,
    the accepted card, strengths and endpoint stay as they are."""
    store = orchestrator.store
    agent = await a2a_agent(store, agent_id)
    assert agent.card_url is not None
    preview = await read_card(agent.card_url)
    if preview.sha256 == agent.card_sha256 and preview.signed == agent.card_signed:
        await store.update_agent(agent_id, {"card_checked_at": preview.checked_at})
        await store.kv_delete(card_change_key(agent_id))
    else:
        found = agent_cards.changes(
            agent_cards.stored_summary(agent.card), agent.card_signed, preview
        )
        await store.kv_set(
            card_change_key(agent_id), json.dumps({"card": preview.as_dict(), "changes": found})
        )
    return await agent_out(store, await agent_or_404(store, agent_id))


class CardAccept(BaseModel):
    # The re-read card the owner reviewed: a card read again since then isn't accepted.
    sha256: Annotated[str, StringConstraints(min_length=64, max_length=64)]
    allow_other_host: bool = False


@owner_only.post("/agents/{agent_id}/card/accept")
async def accept_card(agent_id: str, body: CardAccept, orchestrator: OrchestratorDep) -> AgentOut:
    store = orchestrator.store
    await a2a_agent(store, agent_id)
    change = await pending_card(store, agent_id)
    if change is None or change[0].sha256 != body.sha256:
        raise HTTPException(
            status_code=409, detail="The card changed again since you reviewed it. Reload."
        )
    preview = change[0]
    usable_endpoint(preview, body.allow_other_host)
    await store.update_agent(agent_id, asdict(preview.record()))
    await store.kv_delete(card_change_key(agent_id))
    return await agent_out(store, await agent_or_404(store, agent_id))


@owner_only.delete("/agents/{agent_id}/card/pending")
async def keep_card(agent_id: str, orchestrator: OrchestratorDep) -> AgentOut:
    """Keep the accepted card and drop the re-read one."""
    store = orchestrator.store
    await a2a_agent(store, agent_id)
    await store.kv_delete(card_change_key(agent_id))
    return await agent_out(store, await agent_or_404(store, agent_id))


class RevokedAgent(BaseModel):
    agent: AgentOut
    moved: list[HandoffOut]


@owner_only.delete("/agents/{agent_id}")
async def revoke_agent(agent_id: str, orchestrator: OrchestratorDep) -> RevokedAgent:
    """Revoke an agent's token; its unfinished handoffs move to another agent."""
    store = orchestrator.store
    await agent_or_404(store, agent_id)
    await store.revoke_agent(agent_id)
    await store.kv_delete(card_change_key(agent_id))
    moved = await release_agent(store, agent_id)  # also on a retry: whatever is left moves
    await deliver(orchestrator)  # its remote tasks are cancelled while it can still sign in
    await remote.forget_credential(store, agent_id)
    moved = [await store.handoff(h.id) or h for h in moved]
    return RevokedAgent(
        agent=await agent_out(store, await agent_or_404(store, agent_id)),
        moved=[handoff_out(h) for h in moved],
    )


class CredentialRequest(BaseModel):
    value: Annotated[SecretStr, Field(min_length=1, max_length=4000)]


@owner_only.put("/agents/{agent_id}/credential")
async def set_agent_credential(
    agent_id: str, body: CredentialRequest, orchestrator: OrchestratorDep
) -> AgentOut:
    """Keep the API key or token an outside agent's card asks for, sealed. It is never
    returned or logged; revoking the agent deletes it."""
    store = orchestrator.store
    agent = await agent_or_404(store, agent_id)
    if agent.revoked_at is not None:
        raise HTTPException(status_code=409, detail="the agent is revoked")
    value = body.value.get_secret_value().strip()
    if not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise HTTPException(status_code=422, detail="the credential must be one line of text")
    try:
        await remote.set_credential(store, orchestrator.settings, agent, value)
    except remote.RemoteError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    await dispatch_waiting(store)  # work waiting for an agent may go to this one now
    await deliver(orchestrator)
    return await agent_out(store, await agent_or_404(store, agent_id))


@owner_only.delete("/agents/{agent_id}/credential")
async def delete_agent_credential(agent_id: str, orchestrator: OrchestratorDep) -> AgentOut:
    """Forget an outside agent's credential; it takes no more work until one is set again."""
    store = orchestrator.store
    await agent_or_404(store, agent_id)
    await remote.forget_credential(store, agent_id)
    return await agent_out(store, await agent_or_404(store, agent_id))


class ActivityItemOut(BaseModel):
    cursor: int
    kind: str
    created_at: str
    # In Orin's own words: what an agent wrote is never shown here.
    text: str
    handoff_id: str | None = None


class ActivityOut(BaseModel):
    items: list[ActivityItemOut]
    # Pass as `before` for the next page; None at the end.
    next: int | None = None


@owner_only.get("/agents/{agent_id}/activity")
async def agent_activity(
    agent_id: str,
    orchestrator: OrchestratorDep,
    before: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=ACTIVITY_LIMIT)] = 50,
) -> ActivityOut:
    """The agent's calls, handoffs, moves, ratings and (for A2A agents) sends and pushes,
    newest first, a page at a time."""
    store = orchestrator.store
    await agent_or_404(store, agent_id)
    items, after = await activity(store, agent_id, before, limit)
    return ActivityOut(items=[ActivityItemOut(**asdict(item)) for item in items], next=after)


Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class LimitRequest(BaseModel):
    until: AwareDatetime | None = None
    reason: Reason | None = None


class LimitResult(BaseModel):
    agent: AgentOut
    moved: list[HandoffOut]


@owner_only.post("/agents/{agent_id}/limit")
async def limit_agent(
    agent_id: str, body: LimitRequest, orchestrator: OrchestratorDep
) -> LimitResult:
    """The agent hit its usage limit: its unfinished handoffs move to the next agent."""
    at = utcnow()
    if body.until is not None and body.until <= at:
        raise HTTPException(status_code=422, detail="until must be in the future")
    store = orchestrator.store
    moved = await mark_limited(store, agent_id, body.until, body.reason, at)
    if moved is None:
        raise HTTPException(status_code=404, detail="no such agent")
    await deliver(orchestrator)
    moved = [await store.handoff(h.id) or h for h in moved]
    return LimitResult(
        agent=await agent_out(store, await agent_or_404(store, agent_id)),
        moved=[handoff_out(h) for h in moved],
    )


@owner_only.delete("/agents/{agent_id}/limit")
async def unlimit_agent(agent_id: str, orchestrator: OrchestratorDep) -> AgentOut:
    """The agent is usable again; waiting handoffs are dispatched."""
    store = orchestrator.store
    if not await clear_limit(store, agent_id):
        raise HTTPException(status_code=404, detail="no such agent")
    await deliver(orchestrator)
    return await agent_out(store, await agent_or_404(store, agent_id))


HandoffStatus = Literal[
    "open",
    "picked_up",
    "waiting",
    "awaiting_approval",
    "awaiting_input",
    "done",
    "cancelled",
    "failed",
    "timed_out",
    "over_budget",
]


@owner_only.get("/handoffs")
async def handoffs(
    orchestrator: OrchestratorDep,
    status: Annotated[list[HandoffStatus] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[HandoffOut]:
    await expire_and_tell(
        orchestrator.store, orchestrator.settings
    )  # the board shows what's timed out as it happens
    return [handoff_out(h) for h in await orchestrator.store.list_handoffs(status, limit)]


class HandoffRequest(BaseModel):
    task: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    reason: Reason = "handed off by the owner"
    agent_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    role: Annotated[str, StringConstraints(min_length=1, max_length=32)] | None = None


@owner_only.post("/handoffs", status_code=201)
async def create_handoff(body: HandoffRequest, orchestrator: OrchestratorDep) -> HandoffOut:
    try:
        handoff = await hand_off(
            orchestrator.store, body.task, body.reason, body.agent_id, role=body.role
        )
    except NoAgent as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    await deliver(orchestrator)
    return handoff_out(await orchestrator.store.handoff(handoff.id) or handoff)


@owner_only.post("/handoffs/dispatch")
async def dispatch_handoffs(orchestrator: OrchestratorDep) -> list[HandoffOut]:
    """Give waiting handoffs to agents that are available now (e.g. a limit ran out)."""
    store = orchestrator.store
    assigned = await dispatch_waiting(store)
    await deliver(orchestrator)
    return [handoff_out(await store.handoff(h.id) or h) for h in assigned]


@owner_only.get("/handoffs/{handoff_id}")
async def handoff(handoff_id: str, orchestrator: OrchestratorDep) -> HandoffOut:
    store = orchestrator.store
    await expire_and_tell(store, orchestrator.settings)
    found = await store.handoff(handoff_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such handoff")
    result = handoff_out(found)
    result.progress = [
        ProgressOut(source=n.agent_id, note=n.note, created_at=n.created_at)
        for n in await store.handoff_progress(handoff_id)
    ]
    result.result = await store.handoff_result(handoff_id)
    return result


class HandoffChange(BaseModel):
    action: Literal["cancel", "reassign", "approve", "reject", "answer", "rate"]
    # With rate: the owner's view of the finished work, and an optional note (`note`).
    rating: Literal["good", "poor"] | None = None
    agent_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    # With approve or reject: what the agent should know, such as what to change in its plan.
    note: Reason | None = None
    # With answer: the owner's reply to an outside agent's question.
    answer: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
        | None
    ) = None


@owner_only.patch("/handoffs/{handoff_id}")
async def change_handoff(
    handoff_id: str, body: HandoffChange, orchestrator: OrchestratorDep
) -> HandoffOut:
    store = orchestrator.store
    if await store.handoff(handoff_id) is None:
        raise HTTPException(status_code=404, detail="no such handoff")
    try:
        if body.action == "cancel":
            changed = await store.cancel_handoff(handoff_id)
            if changed is not None:
                await handoff_finished(store, orchestrator.settings, changed)
        elif body.action in ("approve", "reject"):
            changed = await decide_approval(store, handoff_id, body.action == "approve", body.note)
            if changed is None:
                raise HTTPException(status_code=409, detail="the handoff isn't waiting on a plan")
        elif body.action == "rate":
            if body.rating is None:
                raise HTTPException(status_code=422, detail="send good or poor")
            changed = await store.rate_handoff(handoff_id, body.rating, body.note)
            if changed is None:
                raise HTTPException(status_code=409, detail="only finished work can be rated")
            await tell_if_flagged(store, orchestrator.settings, changed.agent_id)
        elif body.action == "answer":
            if body.answer is None:
                raise HTTPException(status_code=422, detail="send the answer")
            settings = orchestrator.settings
            tell = tell_owner(store, settings)
            changed = await remote.answer(store, settings, handoff_id, body.answer, tell)
        else:
            changed = await reassign(store, handoff_id, body.agent_id, "reassigned by the owner")
    except NoAgent as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except remote.RemoteError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    if changed is None:
        raise HTTPException(status_code=409, detail="the handoff is already finished")
    await deliver(orchestrator)  # a cancelled or moved handoff's remote task is cancelled
    return handoff_out(await store.handoff(handoff_id) or changed)


@public.post("/a2a/push/{handoff_id}")
async def a2a_push(
    handoff_id: str, request: Request, orchestrator: OrchestratorDep
) -> dict[str, str]:
    """Where an outside agent pushes updates on a handoff Orin sent it (A2A push
    notifications). Each handoff's sending has its own random token, checked in constant time;
    a wrong token or handoff changes nothing, and a finished handoff answers 410."""
    settings = orchestrator.settings
    if settings.orin_public_demo:
        raise HTTPException(status_code=404, detail="Not Found")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > remote.MAX_PUSH_BYTES:
        raise HTTPException(status_code=413, detail="the update is too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > remote.MAX_PUSH_BYTES:
            raise HTTPException(status_code=413, detail="the update is too large")
    store = orchestrator.store
    result = await remote.receive_push(
        store,
        settings,
        handoff_id,
        request.headers.get(remote.PUSH_HEADER),
        bytes(body),
        tell_owner(store, settings),
    )
    if result.status != 200:
        raise HTTPException(status_code=result.status, detail=result.detail)
    return {"status": result.detail}


MEMORY_LIMIT = 500
# Agent ids always end in a short hex suffix, so the owner's notes can't pass for an agent's.
OWNER_SOURCE = "owner"
FactKind = Literal["note", "task"]
FactText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
# The profile is edited as `key: value` lines, so a key holds no colon or line break and
# doesn't start with # (a comment in the CLI editor), and a value is one line. Anything
# accepted here then reads back exactly from that text.
ProfileKey = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[^:#\r\n][^:\r\n]*$"
    ),
]
ProfileValue = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=2000, pattern=r"^[^\r\n]*$")
]


class FactOut(BaseModel):
    id: str
    kind: str
    text: str
    source: str
    updated_at: str
    # "health" keeps a fact from every model and agent unless `shared` is true.
    category: Literal["health"] | None = None
    shared: bool = False
    # An outside agent's note, kept from every model and agent until the owner accepts it.
    held: bool = False


class MemoryOut(BaseModel):
    profile: dict[str, str]
    facts: list[FactOut]
    # Pass as `after` for the next page of facts; None once every fact has been sent.
    next: str | None = None
    # Notes and conversations from outside agents waiting for the owner's review.
    held_count: int = 0


class HeldConversationOut(BaseModel):
    id: str
    source: str
    prompt: str
    response: str
    created_at: str


class HeldOut(BaseModel):
    facts: list[FactOut]
    conversations: list[HeldConversationOut]
    count: int


class HeldCount(BaseModel):
    count: int


class FactRequest(BaseModel):
    text: FactText
    kind: FactKind = "note"


class FactChange(BaseModel):
    text: FactText


class FactPrivacy(BaseModel):
    category: Literal["health"] | None
    shared: bool = False


class ProfileRequest(BaseModel):
    profile: Annotated[dict[ProfileKey, ProfileValue], Field(max_length=100)]


def fact_out(fact: Fact) -> FactOut:
    # NOT_SENSITIVE (the owner said it isn't health) reads as no category.
    category = None if fact.category == NOT_SENSITIVE else fact.category
    return FactOut(**replace(fact, category=category).__dict__)


def page_token(fact: Fact) -> str:
    return f"{fact.updated_at}|{fact.id}"


def parse_page_token(token: str) -> tuple[str, str]:
    stamp, sep, fact_id = token.partition("|")
    if not sep or not stamp or not fact_id:
        raise HTTPException(status_code=422, detail="after is not a page token from this API")
    return stamp, fact_id


async def memory_page(store: Store, limit: int, after: str | None) -> MemoryOut:
    # One extra row says whether another page follows.
    facts = await store.live_facts(limit + 1, parse_page_token(after) if after else None)
    page = facts[:limit]
    return MemoryOut(
        profile=await store.profile(),
        facts=[fact_out(f) for f in page],
        next=page_token(page[-1]) if len(facts) > limit else None,
        held_count=await store.held_count(),
    )


@owner_only.get("/memory")
async def memory(
    orchestrator: OrchestratorDep,
    after: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MEMORY_LIMIT)] = MEMORY_LIMIT,
) -> MemoryOut:
    """The profile and one page of facts, newest first; follow `next` for the rest."""
    return await memory_page(orchestrator.store, limit, after)


@owner_only.post("/memory/facts", status_code=201)
async def add_fact(body: FactRequest, orchestrator: OrchestratorDep) -> FactOut:
    """Remembered as the owner's note, so agents see it in `whats_new` and search."""
    _, added = await orchestrator.store.add_note(OWNER_SOURCE, body.text, kind=body.kind)
    return fact_out(added)


@owner_only.patch("/memory/facts/{fact_id}")
async def change_fact(fact_id: str, body: FactChange, orchestrator: OrchestratorDep) -> FactOut:
    changed = await orchestrator.store.update_fact(fact_id, body.text, OWNER_SOURCE)
    if changed is None:
        raise HTTPException(status_code=404, detail="no such fact")
    return fact_out(changed)


@owner_only.put("/memory/facts/{fact_id}/privacy")
async def set_fact_privacy(
    fact_id: str, body: FactPrivacy, orchestrator: OrchestratorDep
) -> FactOut:
    """Tag a fact as health (kept from models and agents) or not, and share one anyway."""
    changed = await orchestrator.store.set_fact_privacy(fact_id, body.category, body.shared)
    if changed is None:
        raise HTTPException(status_code=404, detail="no such fact")
    return fact_out(changed)


@owner_only.delete("/memory/facts/{fact_id}", status_code=204)
async def forget_fact(fact_id: str, orchestrator: OrchestratorDep) -> Response:
    if not await orchestrator.store.delete_fact(fact_id, OWNER_SOURCE):
        raise HTTPException(status_code=404, detail="no such fact")
    return Response(status_code=204)


HELD_LIMIT = 200


@owner_only.get("/memory/held")
async def held(orchestrator: OrchestratorDep) -> HeldOut:
    """What outside agents wrote and the owner hasn't reviewed: kept from models and agents."""
    store = orchestrator.store
    return HeldOut(
        facts=[fact_out(f) for f in await store.live_facts(HELD_LIMIT, held=True)],
        conversations=[
            HeldConversationOut(
                id=c.id,
                source=c.source,
                prompt=c.prompt,
                response=c.response,
                created_at=c.created_at,
            )
            for c in await store.held_conversations(HELD_LIMIT)
        ],
        count=await store.held_count(),
    )


@owner_only.get("/memory/held/count")
async def held_count(orchestrator: OrchestratorDep) -> HeldCount:
    return HeldCount(count=await orchestrator.store.held_count())


@owner_only.post("/memory/facts/{fact_id}/accept")
async def accept_fact(fact_id: str, orchestrator: OrchestratorDep) -> FactOut:
    """Share an outside agent's note with models and agents. Rejecting is deleting it."""
    accepted = await orchestrator.store.accept_fact(fact_id)
    if accepted is None:
        raise HTTPException(status_code=409, detail="That note isn't waiting for review.")
    return fact_out(accepted)


@owner_only.post("/memory/conversations/{conversation_id}/accept", status_code=204)
async def accept_conversation(conversation_id: str, orchestrator: OrchestratorDep) -> Response:
    """Share an outside agent's conversation, or result, with models and agents."""
    if await orchestrator.store.accept_conversation(conversation_id) is None:
        raise HTTPException(status_code=409, detail="That conversation isn't waiting for review.")
    return Response(status_code=204)


@owner_only.post("/memory/conversations/{conversation_id}/reject", status_code=204)
async def reject_conversation(conversation_id: str, orchestrator: OrchestratorDep) -> Response:
    """Keep it from models and agents for good; it stays in the owner's own history."""
    if not await orchestrator.store.keep_conversation_private(conversation_id):
        raise HTTPException(status_code=409, detail="That conversation isn't waiting for review.")
    return Response(status_code=204)


@owner_only.put("/memory/profile")
async def replace_profile(body: ProfileRequest, orchestrator: OrchestratorDep) -> MemoryOut:
    """The profile becomes exactly what is sent; blank values are dropped."""
    store = orchestrator.store
    await store.replace_profile({k: v for k, v in body.profile.items() if v})
    return await memory_page(store, MEMORY_LIMIT, None)


VaultPath = Annotated[str, StringConstraints(min_length=1, max_length=512)]


class VaultFileOut(BaseModel):
    path: str
    sha256: str
    updated_at: str


class VaultOut(BaseModel):
    files: list[VaultFileOut]


class VaultFileIn(BaseModel):
    path: VaultPath
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    text: Annotated[str, StringConstraints(max_length=MAX_FILE_BYTES)]


class VaultRootClaim(BaseModel):
    name: VaultPath
    owner: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
    take_over: bool = False


class VaultRemove(BaseModel):
    paths: Annotated[
        list[Annotated[str, StringConstraints(max_length=512)]], Field(max_length=1000)
    ]


class VaultRemoved(BaseModel):
    removed: int


@owner_only.get("/vault")
async def vault(orchestrator: OrchestratorDep) -> VaultOut:
    """Every synced file, so the CLI can send only what changed and drop what's gone."""
    files = await orchestrator.store.vault_files()
    return VaultOut(files=[VaultFileOut(**f.__dict__) for f in files])


@owner_only.put("/vault/files", status_code=204)
async def put_vault_file(body: VaultFileIn, orchestrator: OrchestratorDep) -> Response:
    # The CLI already applies the denylist; the server checks again so a secret file name
    # is never stored, whatever sends it.
    if not valid_vault_path(body.path) or not is_text_name(body.path):
        raise HTTPException(status_code=422, detail="not a vault text file path")
    if denied(body.path):
        raise HTTPException(status_code=422, detail="that file is on the vault denylist")
    await orchestrator.store.put_vault_file(body.path, body.sha256, chunk_text(body.text))
    return Response(status_code=204)


@owner_only.post("/vault/roots", status_code=204)
async def claim_vault_root(body: VaultRootClaim, orchestrator: OrchestratorDep) -> Response:
    """Keep the top folder `name` for the CLI install `owner`, the first to sync it, so two
    installs syncing different folders with the same name can't overwrite or remove each
    other's files. `take_over` hands it to `owner`, for an install that replaces the old one."""
    if "/" in body.name or not valid_vault_path(body.name):
        raise HTTPException(status_code=422, detail="not a vault folder name")
    key = f"vault:root:{body.name}"
    store = orchestrator.store
    if body.take_over:
        await store.kv_set(key, body.owner)
    elif not await store.kv_claim(key, body.owner) and await store.kv_get(key) != body.owner:
        raise HTTPException(status_code=409, detail="another install syncs this folder name")
    return Response(status_code=204)


@owner_only.post("/vault/remove")
async def remove_vault_files(body: VaultRemove, orchestrator: OrchestratorDep) -> VaultRemoved:
    return VaultRemoved(removed=await orchestrator.store.remove_vault_files(body.paths))


class Transcript(BaseModel):
    text: str


@owner_only.post("/transcribe")
async def transcribe_audio(request: Request, orchestrator: OrchestratorDep) -> Transcript:
    """The words in a recording sent as the request body (WebM, Ogg, MP3, M4A or WAV)."""
    if int(request.headers.get("content-length") or 0) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="recordings can be 25 MB at most")
    audio = bytearray()
    async for chunk in request.stream():
        audio += chunk
        if len(audio) > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="recordings can be 25 MB at most")
    if not audio:
        raise HTTPException(status_code=422, detail="send the recording as the request body")
    try:
        return Transcript(text=await transcribe(orchestrator.settings, bytes(audio)))
    except NotConfigured as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except VoiceError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@public.post("/telegram")
async def telegram_webhook(request: Request, orchestrator: OrchestratorDep) -> dict[str, bool]:
    """Telegram's webhook. Only calls carrying the secret set with setWebhook get through, and
    only the owner's private messages get an answer."""
    settings = orchestrator.settings
    secret = settings.telegram_webhook_secret
    bot = bot_for(settings)
    if secret is None or bot is None or settings.orin_public_demo:
        raise HTTPException(status_code=404, detail="Not Found")
    sent = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not secrets.compare_digest(sent.encode(), secret.get_secret_value().encode()):
        raise HTTPException(status_code=401, detail="bad secret token")
    try:
        update = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=422, detail="not JSON") from error
    if isinstance(update, dict):
        await handle_update(orchestrator, bot, update)
    # Always 200 once the secret checks out, or Telegram resends the update.
    return {"ok": True}


# --- scheduled jobs

JobName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
JobPrompt = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]


class JobRequest(BaseModel):
    name: JobName
    schedule: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    # A prompt job answers (or hands off) its prompt; a job search needs none.
    kind: JobKind = "prompt"
    prompt: JobPrompt | None = None
    timezone: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    agent_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    telegram: bool = False

    @model_validator(mode="after")
    def _fits_kind(self) -> "JobRequest":
        if self.kind == "prompt" and not self.prompt:
            raise ValueError("a prompt job needs a prompt")
        if self.kind == "job_search" and self.agent_id is not None:
            raise ValueError("a job search runs in Orin; it can't be handed to an agent")
        return self


class JobChange(BaseModel):
    paused: bool


class RunOut(BaseModel):
    slot: str
    ran_at: str
    ok: bool
    summary: str
    conversation_id: str | None
    handoff_id: str | None
    sent_to_telegram: bool


class JobOut(BaseModel):
    id: str
    name: str
    schedule: str
    kind: str
    prompt: str
    timezone: str
    agent_id: str | None
    telegram: bool
    paused: bool
    created_at: str
    last_run: RunOut | None


async def job_out(store: Store, job: Job) -> JobOut:
    run = await last_run(store, job.id)
    fields = asdict(job)
    return JobOut(
        **fields,
        last_run=RunOut(**{k: v for k, v in asdict(run).items() if k != "job_id"}) if run else None,
    )


@owner_only.get("/jobs")
async def jobs(orchestrator: OrchestratorDep) -> list[JobOut]:
    store = orchestrator.store
    return [await job_out(store, job) for job in await load_jobs(store)]


@owner_only.post("/jobs", status_code=201)
async def create_job(body: JobRequest, orchestrator: OrchestratorDep) -> JobOut:
    store = orchestrator.store
    if body.agent_id is not None and await store.agent(body.agent_id) is None:
        raise HTTPException(status_code=422, detail=f"no agent {body.agent_id}")
    try:
        job = new_job(
            body.name,
            body.schedule,
            body.prompt if body.kind == "prompt" and body.prompt else "",
            body.timezone or orchestrator.settings.orin_timezone,
            body.agent_id,
            body.telegram,
            body.kind,
        )
    except CronError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    if not await add_job(store, job):
        raise HTTPException(status_code=409, detail=f"Orin keeps at most {MAX_JOBS} jobs")
    return await job_out(store, job)


@owner_only.patch("/jobs/{job_id}")
async def change_job(job_id: str, body: JobChange, orchestrator: OrchestratorDep) -> JobOut:
    job = await update_job(orchestrator.store, job_id, paused=body.paused)
    if job is None:
        raise HTTPException(status_code=404, detail="no such job")
    return await job_out(orchestrator.store, job)


@owner_only.delete("/jobs/{job_id}", status_code=204)
async def remove_job(job_id: str, orchestrator: OrchestratorDep) -> Response:
    if not await delete_job(orchestrator.store, job_id):
        raise HTTPException(status_code=404, detail="no such job")
    return Response(status_code=204)


@owner_only.post("/jobs/{job_id}/run")
async def run_job_now(job_id: str, orchestrator: OrchestratorDep) -> RunOut:
    """Run a job once now, outside its schedule (paused or not)."""
    found = next((j for j in await load_jobs(orchestrator.store) if j.id == job_id), None)
    if found is None:
        raise HTTPException(status_code=404, detail="no such job")
    run = await run_job(orchestrator, found, utcnow())
    return RunOut(**{k: v for k, v in asdict(run).items() if k != "job_id"})


@public.api_route("/cron/jobs", methods=["GET", "POST"])
async def cron_jobs(request: Request, orchestrator: OrchestratorDep) -> dict[str, int]:
    """Run due jobs. Vercel Cron calls it with `Authorization: Bearer $CRON_SECRET`; any other
    scheduler can do the same. Off (404) until CRON_SECRET is set, and in the public demo."""
    settings = orchestrator.settings
    secret = settings.cron_secret
    if secret is None or not secret.get_secret_value() or settings.orin_public_demo:
        raise HTTPException(status_code=404, detail="Not Found")
    sent = request.headers.get("authorization", "")
    expected = f"Bearer {secret.get_secret_value()}"
    if not secrets.compare_digest(sent.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="bad cron secret")
    await expire_and_tell(orchestrator.store, settings)  # handoffs past their deadline, too
    ran = await run_due_jobs(orchestrator)
    await deliver(orchestrator)  # a job may have handed work to an outside agent

    async def send(text: str) -> bool:
        return await notify(settings, settings.redactor.text(text))

    reminded = await send_due_reminders(orchestrator.store, send)
    return {"ran": len(ran), "reminded": len(reminded)}


# --- reminders

ReminderText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class ReminderRequest(BaseModel):
    text: ReminderText
    at: AwareDatetime


class ReminderSnooze(BaseModel):
    until: AwareDatetime


class ReminderOut(BaseModel):
    id: str
    text: str
    due_at: str
    due: str  # in the owner's time zone, as people read it
    created_at: str
    sent_at: str | None
    delivered: bool


async def reminder_out(orchestrator: Orchestrator, reminder: Reminder) -> ReminderOut:
    zone = await owner_zone(orchestrator.store, orchestrator.settings)
    return ReminderOut(**asdict(reminder), due=when(reminder, zone))


@owner_only.get("/reminders")
async def reminders(orchestrator: OrchestratorDep) -> list[ReminderOut]:
    found = sorted(await load_reminders(orchestrator.store), key=lambda r: r.due)
    return [await reminder_out(orchestrator, r) for r in found]


@owner_only.post("/reminders", status_code=201)
async def create_reminder(body: ReminderRequest, orchestrator: OrchestratorDep) -> ReminderOut:
    try:
        reminder = await add_reminder(orchestrator.store, body.text, body.at)
    except ReminderError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return await reminder_out(orchestrator, reminder)


@owner_only.patch("/reminders/{reminder_id}")
async def snooze(
    reminder_id: str, body: ReminderSnooze, orchestrator: OrchestratorDep
) -> ReminderOut:
    try:
        reminder = await snooze_reminder(orchestrator.store, reminder_id, body.until)
    except ReminderError as error:
        status = 404 if str(error) == "no such reminder" else 422
        raise HTTPException(status_code=status, detail=str(error)) from error
    return await reminder_out(orchestrator, reminder)


@owner_only.delete("/reminders/{reminder_id}", status_code=204)
async def remove_reminder(reminder_id: str, orchestrator: OrchestratorDep) -> Response:
    if not await delete_reminder(orchestrator.store, reminder_id):
        raise HTTPException(status_code=404, detail="no such reminder")
    return Response(status_code=204)


# --- Google: Calendar, Gmail and Google Docs connect the same way, each with its own token


class GoogleStatus(BaseModel):
    configured: bool
    connected: bool


class GoogleLink(BaseModel):
    url: str


class EventOut(BaseModel):
    id: str
    title: str
    start: str
    end: str
    location: str | None
    link: str | None


class EventRequest(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    start: AwareDatetime
    end: AwareDatetime
    description: Annotated[str, StringConstraints(max_length=2000)] | None = None


def calendar_failed(error: CalendarError) -> HTTPException:
    return HTTPException(status_code=409, detail=str(error))


CALLBACK_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" \
content="width=device-width"><title>Orin</title><p style="font:16px system-ui;margin:2em">{}</p>"""

# Each product's module keeps its own `http_client`, which tests swap for a mock transport.
GOOGLE_PRODUCTS = (
    (calendar.PRODUCT, "/calendar", lambda: calendar.http_client()),
    (gmail.PRODUCT, "/gmail", lambda: gmail.http_client()),
    (google_docs.PRODUCT, "/google-docs", lambda: google_docs.http_client()),
)


def add_google_routes(
    product: google.Product, path: str, client: Callable[[], httpx.AsyncClient]
) -> None:
    """Status, connect, Google's callback and disconnect for one product, at `/api{path}`."""

    async def status(orchestrator: OrchestratorDep) -> GoogleStatus:
        return GoogleStatus(
            configured=google.configured(orchestrator.settings),
            connected=await google.connected(product, orchestrator.store),
        )

    async def connect(orchestrator: OrchestratorDep) -> GoogleLink:
        """The Google consent page to open in the browser. Google sends it back to the callback."""
        try:
            url = await google.start_connect(product, orchestrator.store, orchestrator.settings)
        except product.error as error:
            raise HTTPException(status_code=503, detail=str(error)) from error
        return GoogleLink(url=url)

    async def callback(
        orchestrator: OrchestratorDep,
        state: Annotated[str, Query(max_length=200)] = "",
        code: Annotated[str, Query(max_length=2000)] = "",
        error: Annotated[str, Query(max_length=200)] = "",
    ) -> HTMLResponse:
        """Where Google sends the browser back. Public because the session cookie is SameSite
        strict and doesn't ride along on Google's redirect; the single-use state guards it."""
        settings = orchestrator.settings
        if settings.orin_public_demo:
            raise HTTPException(status_code=404, detail="not found")
        if error or not code:
            return HTMLResponse(
                CALLBACK_PAGE.format(f"{product.name} wasn't connected. You can close this page."),
                status_code=400,
            )
        try:
            await google.finish_connect(product, orchestrator.store, settings, code, state, client)
        except product.error as failure:
            # This page is public, so it gets a fixed line; the reason goes to the server log.
            logger.warning("%s callback failed: %s", product.name, failure)
            return HTMLResponse(
                CALLBACK_PAGE.format(
                    f"{product.name} wasn't connected. Start connecting again from Orin."
                ),
                status_code=400,
            )
        return HTMLResponse(
            CALLBACK_PAGE.format(f"{product.name} is connected. You can close this page.")
        )

    async def disconnect(orchestrator: OrchestratorDep) -> Response:
        store, settings = orchestrator.store, orchestrator.settings
        if not await google.disconnect(product, store, settings, client):
            raise HTTPException(status_code=404, detail=f"{product.name} isn't connected")
        return Response(status_code=204)

    owner_only.add_api_route(path, status, methods=["GET"])
    owner_only.add_api_route(f"{path}/connect", connect, methods=["POST"])
    public.add_api_route(f"{path}/callback", callback, methods=["GET"], response_class=HTMLResponse)
    owner_only.add_api_route(path, disconnect, methods=["DELETE"], status_code=204)


for _product, _path, _client in GOOGLE_PRODUCTS:
    add_google_routes(_product, _path, _client)


@owner_only.get("/calendar/events")
async def calendar_events(
    orchestrator: OrchestratorDep, days: Annotated[int, Query(ge=1, le=31)] = 7
) -> list[EventOut]:
    try:
        events = await calendar.upcoming(orchestrator.store, orchestrator.settings, days=days)
    except CalendarError as error:
        raise calendar_failed(error) from error
    return [EventOut(**asdict(event)) for event in events]


@owner_only.post("/calendar/events", status_code=201)
async def add_calendar_event(body: EventRequest, orchestrator: OrchestratorDep) -> EventOut:
    try:
        event = await calendar.create_event(
            orchestrator.store,
            orchestrator.settings,
            body.title,
            body.start,
            body.end,
            body.description,
        )
    except CalendarError as error:
        raise calendar_failed(error) from error
    return EventOut(**asdict(event))


# --- the master CV

CVText = Annotated[str, StringConstraints(min_length=1, max_length=cv.MAX_CHARS)]
# A CV file is small; this also bounds what a request body can make the server hold.
MAX_CV_UPLOAD = MAX_DOCUMENT_BYTES


class CVVersionOut(BaseModel):
    id: str
    markdown: str
    source: str
    detail: str
    created_at: str
    note: str


class CVSources(BaseModel):
    google_docs: bool
    gmail: bool


class CVOut(BaseModel):
    accepted: CVVersionOut | None
    proposal: CVVersionOut | None
    # Which Google sources a build can use now; with neither, the owner uploads or pastes.
    sources: CVSources


class CVSave(BaseModel):
    markdown: CVText


class CVAccept(BaseModel):
    # The proposal the owner reviewed, so a newer one is never accepted unseen.
    id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    # The proposal as the owner edited it; leave it out to accept it as proposed.
    markdown: CVText | None = None


async def cv_out(orchestrator: Orchestrator) -> CVOut:
    store = orchestrator.store
    found = await cv.load(store)

    def version(v: cv.Version | None) -> CVVersionOut | None:
        return CVVersionOut(**asdict(v)) if v else None

    return CVOut(
        accepted=version(found.accepted),
        proposal=version(found.proposal),
        sources=CVSources(**await cv.sources(store, orchestrator.settings)),
    )


def cv_refused(error: cv.CVError) -> HTTPException:
    return HTTPException(status_code=409, detail=str(error))


@owner_only.get("/cv")
async def get_cv(orchestrator: OrchestratorDep) -> CVOut:
    """The accepted CV, the proposal waiting for review, and which sources can build one."""
    return await cv_out(orchestrator)


@owner_only.put("/cv")
async def save_cv(body: CVSave, orchestrator: OrchestratorDep) -> CVOut:
    """The owner's own CV text, pasted or edited: saved as accepted."""
    try:
        await cv.save(orchestrator.store, orchestrator.settings, body.markdown)
    except cv.CVError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return await cv_out(orchestrator)


@owner_only.post("/cv/upload")
async def upload_cv(request: Request, orchestrator: OrchestratorDep) -> CVOut:
    """A PDF, Word or text CV sent as the request body, its name in `X-Filename`: proposed,
    so the owner can check the text Orin read from it."""
    too_big = f"a CV file can be {MAX_CV_UPLOAD // 2**20} MB at most"
    if int(request.headers.get("content-length") or 0) > MAX_CV_UPLOAD:
        raise HTTPException(status_code=413, detail=too_big)
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_CV_UPLOAD:
            raise HTTPException(status_code=413, detail=too_big)
    if not data:
        raise HTTPException(status_code=422, detail="send the CV file as the request body")
    name = unquote(request.headers.get("x-filename", ""))[:200]
    mime_type = request.headers.get("content-type", "")
    try:
        await cv.from_upload(
            orchestrator.store, orchestrator.settings, name, mime_type, bytes(data)
        )
    except cv.CVError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return await cv_out(orchestrator)


@owner_only.post("/cv/build")
async def build_cv(orchestrator: OrchestratorDep) -> CVOut:
    """Propose a CV: the newest CV doc in Google Docs, else one built from Gmail."""
    try:
        await cv.build(orchestrator.store, orchestrator.settings, orchestrator.gateway)
    except cv.CVError as error:
        raise cv_refused(error) from error
    return await cv_out(orchestrator)


@owner_only.post("/cv/accept")
async def accept_cv(body: CVAccept, orchestrator: OrchestratorDep) -> CVOut:
    try:
        await cv.accept(orchestrator.store, orchestrator.settings, body.id, body.markdown)
    except cv.CVError as error:
        raise cv_refused(error) from error
    return await cv_out(orchestrator)


@owner_only.delete("/cv/proposal")
async def discard_cv_proposal(
    orchestrator: OrchestratorDep, proposal_id: Annotated[str, Query(alias="id", max_length=64)]
) -> CVOut:
    """Discard the proposal the owner reviewed, named by its `id`."""
    try:
        discarded = await cv.discard(orchestrator.store, proposal_id)
    except cv.CVError as error:
        raise cv_refused(error) from error
    if not discarded:
        raise HTTPException(status_code=404, detail="there's no proposed CV")
    return await cv_out(orchestrator)


# --- the job search's applications

DraftText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30_000)
]


class ApplicationOut(BaseModel):
    id: str
    source: str
    external_id: str
    title: str
    company: str
    location: str
    remote: bool
    url: str
    posted_at: str
    employment_type: str
    created_at: str
    updated_at: str
    score: int | None
    reason: str
    status: str


class DraftOut(BaseModel):
    cv: str
    cover_letter: str


class ApplicationDetail(ApplicationOut):
    # The posting's text, as the board gave it.
    posting: str
    draft: DraftOut | None


class DraftIn(BaseModel):
    cv: DraftText
    cover_letter: DraftText


class ApplicationChange(BaseModel):
    # The owner's own steps: Orin never applies or sends anything.
    status: Literal["applied", "dismissed"]


async def application_detail(store: Store, found: applications.Application) -> ApplicationDetail:
    draft = await applications.draft(store, found.id)
    return ApplicationDetail(
        **asdict(found),
        posting=await applications.posting(store, found.id),
        draft=DraftOut(**asdict(draft)) if draft else None,
    )


async def application_or_404(store: Store, application_id: str) -> applications.Application:
    found = await applications.find(store, application_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such application")
    return found


@owner_only.get("/applications")
async def list_applications(orchestrator: OrchestratorDep) -> list[ApplicationOut]:
    """Every application, best match first; unscored ones last, newest first."""
    found = await applications.load(orchestrator.store)
    found.sort(key=lambda a: a.created_at, reverse=True)
    found.sort(key=lambda a: -1 if a.score is None else a.score, reverse=True)
    return [ApplicationOut(**asdict(a)) for a in found]


@owner_only.get("/applications/{application_id}")
async def get_application(application_id: str, orchestrator: OrchestratorDep) -> ApplicationDetail:
    store = orchestrator.store
    return await application_detail(store, await application_or_404(store, application_id))


@owner_only.put("/applications/{application_id}/draft")
async def save_application_draft(
    application_id: str, body: DraftIn, orchestrator: OrchestratorDep
) -> ApplicationDetail:
    """The owner's edit of the tailored CV and cover letter."""
    store = orchestrator.store
    redact = orchestrator.settings.redactor.text
    try:
        saved = await applications.save_draft(
            store, application_id, applications.Draft(redact(body.cv), redact(body.cover_letter))
        )
    except applications.ApplicationError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return await application_detail(store, saved)


@owner_only.patch("/applications/{application_id}")
async def change_application(
    application_id: str, body: ApplicationChange, orchestrator: OrchestratorDep
) -> ApplicationOut:
    """Mark an application as applied (the owner sent it) or dismiss it."""
    try:
        changed = await applications.set_status(orchestrator.store, application_id, body.status)
    except applications.ApplicationError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return ApplicationOut(**asdict(changed))


@owner_only.delete("/applications/{application_id}", status_code=204)
async def delete_application(application_id: str, orchestrator: OrchestratorDep) -> Response:
    """Delete an application with its draft."""
    if not await applications.delete(orchestrator.store, application_id):
        raise HTTPException(status_code=404, detail="no such application")
    return Response(status_code=204)


@protected.get("/images/{name}")
async def image(name: str, request: Request, orchestrator: OrchestratorDep) -> Response:
    if not IMAGE_NAME.match(name):
        raise HTTPException(status_code=404, detail="image not found")
    # Images never change once saved, so the name is the ETag. `no-cache` makes the browser
    # revalidate every time, which re-runs the owner check; an unchanged image costs a 304.
    # The lookup comes first: a missing image is a 404 even for a cached ETag.
    data = await orchestrator.store.load_image(name)
    if data is None:
        raise HTTPException(status_code=404, detail="image not found")
    headers = {"Cache-Control": "private, no-cache", "ETag": f'"{name}"'}
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    return Response(data, media_type="image/png", headers=headers)


@public.post("/a2a")
async def a2a_server(request: Request, orchestrator: OrchestratorDep) -> Response:
    """Orin as an A2A agent (see orin.a2a_server): JSON-RPC from outside agents the owner
    added. Off (404) unless ORIN_A2A_SERVER is set, and in the public demo."""
    if not a2a_server_module.enabled(orchestrator.settings):
        raise HTTPException(status_code=404, detail="Not Found")
    return await a2a_server_module.handle(orchestrator, request)


@app.get(a2a_server_module.CARD_PATH, include_in_schema=False)
async def agent_card(orchestrator: OrchestratorDep) -> JSONResponse:
    """Orin's Agent Card, when the A2A server is on."""
    if not a2a_server_module.enabled(orchestrator.settings):
        raise HTTPException(status_code=404, detail="Not Found")
    card = a2a_server_module.card_json(orchestrator.settings)
    return JSONResponse(card, headers={"Cache-Control": "public, max-age=300"})


app.include_router(public)
app.include_router(protected)
app.include_router(owner_only)


class ForwardToMCP:
    """`/mcp` → the hub built in `lifespan`. An ASGI app, so it sees every method unchanged."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        mcp = getattr(scope["app"].state, "mcp", None)
        if mcp is None:
            await PlainTextResponse("MCP hub not started", status_code=503)(scope, receive, send)
            return
        await mcp(scope, receive, send)


# An exact route: a Mount at /mcp would answer POST /mcp with a redirect to /mcp/.
app.router.routes.append(Route("/mcp", ForwardToMCP()))

# In production the same process serves the built web app (`web/dist`) at `/`.
_web_dist = get_settings().orin_web_dist
if _web_dist is not None and _web_dist.is_dir():
    app.mount("/", StaticFiles(directory=_web_dist, html=True), name="web")

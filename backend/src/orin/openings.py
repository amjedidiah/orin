"""Job openings from official job board APIs, and the owner's job preferences.

Orin talks to outside services only through their official APIs, so openings come from the
public, read-only job board APIs of Greenhouse, Lever and Ashby. Each lists one company's
openings, so the owner names the boards to watch in their profile, next to their other job
preferences (see `PREFERENCE_KEYS`). A run looks at each board's newest MAX_PER_BOARD
openings. Each opening is offered once: the first run to see it claims
`opening:<source>:<id>` in the store, even when two runs overlap. Each board also keeps the ids
it has offered (`openings:seen:<source>:<board>`), so a run doesn't ask the store about every
opening it offered before.
"""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import unescape
from typing import Any
from urllib.parse import quote

import httpx

from orin.db import Store
from orin.documents import clip, html_text

TIMEOUT = 15.0
MAX_BOARDS = 10
# A run offers at most this many new openings; the rest wait, unclaimed, for the next run.
MAX_NEW = 40
# Each board's newest openings that a run looks at; Lever is read a page at a time up to MAX_FETCH.
MAX_PER_BOARD = 200
MAX_FETCH = 1_000
LEVER_PAGE = 100
DESCRIPTION_CHARS = 8_000
BOARD_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards/{}"
LEVER = ("https://api.lever.co/v0/postings/{}", "https://api.eu.lever.co/v0/postings/{}")
ASHBY = "https://api.ashbyhq.com/posting-api/job-board/{}"

# Profile keys the owner sets, one line each, comma separated where there can be several.
PREFERENCE_KEYS = {
    "job_roles": "roles you want, e.g. backend engineer, fullstack engineer",
    "job_seniority": "e.g. senior, staff",
    "job_locations": "e.g. remote, Lagos",
    "job_type": "contract, full-time or both",
    "job_rate_floor": "the least you'd take, e.g. $90/hour",
    "job_skip_companies": "companies to leave out",
    "job_boards": "boards to watch, e.g. greenhouse:acme, lever:globex, ashby:initech",
}


def http_client() -> httpx.AsyncClient:
    """Tests swap this for a client with a mock transport."""
    return httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False)


Client = Callable[[], httpx.AsyncClient]


@dataclass(frozen=True)
class Board:
    source: str
    token: str

    @property
    def label(self) -> str:
        return f"{self.source}:{self.token}"


@dataclass(frozen=True)
class Preferences:
    roles: list[str] = field(default_factory=list)
    seniority: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    rate_floor: str = ""
    skip_companies: list[str] = field(default_factory=list)
    boards: list[Board] = field(default_factory=list)
    # Board entries Orin couldn't use, with why, for the run's summary.
    problems: list[str] = field(default_factory=list)

    def for_model(self) -> dict[str, Any]:
        """What a model scoring openings needs: everything but the boards."""
        return {
            "roles": self.roles,
            "seniority": self.seniority,
            "locations": self.locations,
            "type": self.types,
            "rate_floor": self.rate_floor,
        }


def _listed(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def preferences(profile: dict[str, str]) -> Preferences:
    """The job preferences in the profile; board entries that can't be used are explained."""
    boards: list[Board] = []
    problems: list[str] = []
    for entry in _listed(profile.get("job_boards", "")):
        source, _, token = entry.partition(":")
        source = source.strip().lower()
        token = token.strip()
        if source not in SOURCES:
            problems.append(f"{entry}: Orin reads greenhouse, lever or ashby boards")
        elif not BOARD_TOKEN.match(token):
            problems.append(f"{entry}: not a board name")
        elif (board := Board(source, token)) not in boards:
            boards.append(board)
    if len(boards) > MAX_BOARDS:
        problems.append(f"Orin watches the first {MAX_BOARDS} boards only")
    return Preferences(
        roles=_listed(profile.get("job_roles", "")),
        seniority=_listed(profile.get("job_seniority", "")),
        locations=_listed(profile.get("job_locations", "")),
        types=_listed(profile.get("job_type", "")),
        rate_floor=profile.get("job_rate_floor", "").strip(),
        skip_companies=_listed(profile.get("job_skip_companies", "")),
        boards=boards[:MAX_BOARDS],
        problems=problems,
    )


@dataclass(frozen=True)
class Opening:
    source: str
    external_id: str
    title: str
    company: str
    location: str
    remote: bool
    url: str
    # ISO 8601, as the board gives it; "" when it gives none.
    posted_at: str
    description: str
    # As the board words it, e.g. "Contract" or "FullTime"; "" when it doesn't say.
    employment_type: str = ""

    @property
    def key(self) -> str:
        return f"opening:{self.source}:{self.external_id}"


class BoardError(Exception):
    """A board that couldn't be read; the message says why, for the run's summary."""


Fetch = Callable[[httpx.AsyncClient, Board], Awaitable[list[Opening]]]


async def _get_json(http: httpx.AsyncClient, url: str, params: dict[str, str]) -> Any:
    try:
        response = await http.get(url, params=params)
    except httpx.HTTPError as error:
        raise BoardError("couldn't reach it") from error
    if response.status_code == 404:
        raise BoardError("no such board")
    if response.status_code != 200:
        raise BoardError(f"it answered HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as error:
        raise BoardError("it didn't answer with a job list") from error


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _description(text: str) -> str:
    return clip(text.strip(), DESCRIPTION_CHARS)


def _iso_from_ms(value: Any) -> str:
    try:
        return datetime.fromtimestamp(int(value) / 1000, UTC).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


async def greenhouse(http: httpx.AsyncClient, board: Board) -> list[Opening]:
    base = GREENHOUSE.format(quote(board.token, safe=""))
    data = await _get_json(http, f"{base}/jobs", {"content": "true"})
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise BoardError("it didn't answer with a job list")
    company = board.token
    try:
        about = await _get_json(http, base, {})
    except BoardError:
        about = None  # the board's name is a nicety; the openings still count
    if isinstance(about, dict) and _text(about.get("name")):
        company = _text(about.get("name"))
    openings = []
    for job in jobs[:MAX_FETCH]:
        location = _text((job.get("location") or {}).get("name"))
        openings.append(
            Opening(
                source="greenhouse",
                external_id=str(job["id"]),
                title=_text(job.get("title")),
                company=company,
                location=location,
                remote="remote" in location.casefold(),
                url=str(job.get("absolute_url") or ""),
                posted_at=str(job.get("updated_at") or ""),
                # Greenhouse sends the description's HTML entity-encoded.
                description=_description(html_text(unescape(str(job.get("content") or "")))),
            )
        )
    return openings


def _lever_description(posting: dict[str, Any]) -> str:
    """The posting's text: its description, each list (requirements and the like) and its
    closing text, which Lever keeps apart."""
    parts = [str(posting.get("descriptionPlain") or "").strip()]
    for item in posting.get("lists") or []:
        if isinstance(item, dict):
            body = html_text(str(item.get("content") or ""))
            heading = _text(item.get("text"))
            if heading or body:
                parts.append(f"{heading}\n{body}".strip())
    parts.append(str(posting.get("additionalPlain") or "").strip())
    return _description("\n\n".join(part for part in parts if part))


async def lever(http: httpx.AsyncClient, board: Board) -> list[Opening]:
    token = quote(board.token, safe="")
    host = LEVER[0]
    postings: list[Any] = []
    while len(postings) < MAX_FETCH:
        params = {"mode": "json", "skip": str(len(postings)), "limit": str(LEVER_PAGE)}
        try:
            page = await _get_json(http, host.format(token), params)
        except BoardError as error:
            if str(error) != "no such board" or postings or host == LEVER[1]:
                raise
            host = LEVER[1]  # accounts on Lever's EU host answer only there
            continue
        if not isinstance(page, list):
            raise BoardError("it didn't answer with a job list")
        postings += page
        if len(page) < LEVER_PAGE:
            break
    openings = []
    for posting in postings[:MAX_FETCH]:
        categories = posting.get("categories") or {}
        workplace = str(posting.get("workplaceType") or "").casefold()
        location = _text(categories.get("location"))
        openings.append(
            Opening(
                source="lever",
                external_id=str(posting["id"]),
                title=_text(posting.get("text")),
                company=board.token,
                location=location,
                remote=workplace == "remote" if workplace else "remote" in location.casefold(),
                url=str(posting.get("hostedUrl") or ""),
                posted_at=_iso_from_ms(posting.get("createdAt")),
                description=_lever_description(posting),
                employment_type=_text(categories.get("commitment")),
            )
        )
    return openings


async def ashby(http: httpx.AsyncClient, board: Board) -> list[Opening]:
    data = await _get_json(http, ASHBY.format(quote(board.token, safe="")), {})
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        raise BoardError("it didn't answer with a job list")
    openings = []
    for job in jobs:
        if job.get("isListed") is False:
            continue  # reached only by a direct link: the company keeps it off its board
        openings.append(
            Opening(
                source="ashby",
                external_id=str(job.get("id") or job.get("jobUrl") or ""),
                title=_text(job.get("title")),
                company=board.token,
                location=_text(job.get("location")),
                # `isRemote` is true for hybrid roles too; `workplaceType` tells them apart.
                remote=job["workplaceType"] == "Remote"
                if job.get("workplaceType")
                else bool(job.get("isRemote")),
                url=str(job.get("jobUrl") or ""),
                posted_at=str(job.get("publishedAt") or ""),
                description=_description(str(job.get("descriptionPlain") or "")),
                employment_type=_text(job.get("employmentType")),
            )
        )
        if len(openings) >= MAX_FETCH:
            break
    return [o for o in openings if o.external_id]


SOURCES: dict[str, Fetch] = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby}


@dataclass
class Found:
    """What one run found: openings not offered before, and boards that couldn't be read."""

    openings: list[Opening]
    errors: list[str]
    boards: int


def _posted(opening: Opening) -> datetime:
    """When the opening was posted, for sorting; undated ones go last."""
    try:
        moment = datetime.fromisoformat(opening.posted_at.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _skipped(opening: Opening, board: Board, skip: list[str]) -> bool:
    names = {opening.company.casefold(), board.token.casefold()}
    return any(company.casefold() in names for company in skip)


def seen_key(board: Board) -> str:
    return f"openings:seen:{board.source}:{board.token}"


async def _fetch(http: httpx.AsyncClient, board: Board) -> list[Opening] | str:
    """The board's openings, or why it couldn't be read."""
    try:
        return await SOURCES[board.source](http, board)
    except BoardError as error:
        return str(error)
    except (KeyError, TypeError, AttributeError, ValueError):
        return "it answered in a shape Orin doesn't know"


async def _remember_seen(store: Store, board: Board, on_board: set[str], offered: set[str]) -> None:
    """Add the ids offered to the board's seen list, dropping ids no longer on the board. Only a
    shortcut: the claim markers decide what was offered, so a lost race is fine to skip."""
    key = seen_key(board)
    for _ in range(3):
        raw = await store.kv_get(key)
        seen = set(json.loads(raw)) if raw else set()
        kept = sorted((seen & on_board) | offered)
        if kept == sorted(seen) or await store.kv_swap(key, raw, json.dumps(kept)):
            return


async def new_openings(
    store: Store, prefs: Preferences, limit: int = MAX_NEW, client: Client | None = None
) -> Found:
    """Openings on the owner's boards that no run has offered yet, newest first per board, at
    most `limit`. Boards are read at once; one that fails is named in `errors` and the others
    still count."""
    errors = list(prefs.problems)
    async with (client or http_client)() as http:
        results = await asyncio.gather(*(_fetch(http, board) for board in prefs.boards))
    boards: list[tuple[Board, list[Opening]]] = []
    for board, result in zip(prefs.boards, results, strict=True):
        if isinstance(result, str):
            errors.append(f"{board.label}: {result}")
            continue
        newest = sorted(result, key=_posted, reverse=True)[:MAX_PER_BOARD]
        boards.append((board, [o for o in newest if not _skipped(o, board, prefs.skip_companies)]))
    fresh: list[Opening] = []
    claimed_at = datetime.now(UTC).isoformat()
    for board, found in boards:
        raw = await store.kv_get(seen_key(board))
        seen = set(json.loads(raw)) if raw else set()
        offered: set[str] = set()
        for opening in found:
            if len(fresh) >= limit:
                break
            if opening.external_id in seen:
                continue
            # The claim, not the seen list, makes each opening go out once across runs.
            if await store.kv_claim(opening.key, claimed_at):
                fresh.append(opening)
            offered.add(opening.external_id)
        await _remember_seen(store, board, {o.external_id for o in found}, offered)
    return Found(openings=fresh, errors=errors, boards=len(prefs.boards))

"""Job openings from official job board APIs, and the owner's job preferences.

Orin talks to outside services only through their official APIs, so openings come from the
public, read-only job board APIs of Greenhouse, Lever and Ashby. Each lists one company's
openings, so the owner names the boards to watch in their profile, next to their other job
preferences (see `PREFERENCE_KEYS`). Each opening is offered once: the first run to see it
claims `opening:<source>:<id>` in the store, even when two runs overlap.
"""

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
MAX_PER_BOARD = 200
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
    for job in jobs[:MAX_PER_BOARD]:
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


async def lever(http: httpx.AsyncClient, board: Board) -> list[Opening]:
    token = quote(board.token, safe="")
    params = {"mode": "json", "limit": str(MAX_PER_BOARD)}
    try:
        data = await _get_json(http, LEVER[0].format(token), params)
    except BoardError as error:
        if str(error) != "no such board":
            raise
        data = await _get_json(
            http, LEVER[1].format(token), params
        )  # an account on Lever's EU host
    if not isinstance(data, list):
        raise BoardError("it didn't answer with a job list")
    openings = []
    for posting in data[:MAX_PER_BOARD]:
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
                remote=workplace == "remote" or "remote" in location.casefold(),
                url=str(posting.get("hostedUrl") or ""),
                posted_at=_iso_from_ms(posting.get("createdAt")),
                description=_description(str(posting.get("descriptionPlain") or "")),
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
                remote=job.get("workplaceType") == "Remote" or bool(job.get("isRemote")),
                url=str(job.get("jobUrl") or ""),
                posted_at=str(job.get("publishedAt") or ""),
                description=_description(str(job.get("descriptionPlain") or "")),
                employment_type=_text(job.get("employmentType")),
            )
        )
        if len(openings) >= MAX_PER_BOARD:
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


async def new_openings(
    store: Store, prefs: Preferences, limit: int = MAX_NEW, client: Client | None = None
) -> Found:
    """Openings on the owner's boards that no run has offered yet, newest first per board, at
    most `limit`. A board that fails is named in `errors` and the others still count."""
    errors = list(prefs.problems)
    candidates: list[tuple[Board, Opening]] = []
    async with (client or http_client)() as http:
        for board in prefs.boards:
            try:
                found = await SOURCES[board.source](http, board)
            except BoardError as error:
                errors.append(f"{board.label}: {error}")
                continue
            except (KeyError, TypeError, AttributeError, ValueError):
                errors.append(f"{board.label}: it answered in a shape Orin doesn't know")
                continue
            found.sort(key=_posted, reverse=True)
            candidates += [
                (board, o) for o in found if not _skipped(o, board, prefs.skip_companies)
            ]
    fresh: list[Opening] = []
    claimed_at = datetime.now(UTC).isoformat()
    for _board, opening in candidates:
        if len(fresh) >= limit:
            break
        if await store.kv_get(opening.key) is None and await store.kv_claim(
            opening.key, claimed_at
        ):
            fresh.append(opening)
    return Found(openings=fresh, errors=errors, boards=len(prefs.boards))

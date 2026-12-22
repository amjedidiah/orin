"""Job preferences from the profile and openings from Greenhouse, Lever and Ashby.

Every board, posting and company here is synthetic, shaped like each vendor's documented
public API response; the boards are a mock transport."""

import asyncio
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from orin.db import SQLiteStore, Store
from orin.openings import (
    ASHBY,
    GREENHOUSE,
    LEVER,
    MAX_BOARDS,
    Board,
    Preferences,
    new_openings,
    preferences,
)

GREENHOUSE_JOBS = {
    "jobs": [
        {
            "id": 101,
            "title": "Senior Backend Engineer",
            "location": {"name": "Remote - Africa"},
            "absolute_url": "https://boards.example/acme/101",
            "updated_at": "2026-12-20T10:00:00-05:00",
            # Greenhouse sends the description's HTML entity-encoded.
            "content": "&lt;p&gt;Build &amp;amp; run payments.&lt;/p&gt;"
            "&lt;ul&gt;&lt;li&gt;Python&lt;/li&gt;&lt;/ul&gt;",
        },
        {
            "id": 102,
            "title": "Office Manager",
            "location": {"name": "Berlin"},
            "absolute_url": "https://boards.example/acme/102",
            "updated_at": "2026-12-01T10:00:00-05:00",
            "content": "",
        },
    ],
    "meta": {"total": 2},
}
LEVER_POSTINGS = [
    {
        "id": "lev-1",
        "text": "Fullstack Engineer (Contract)",
        "categories": {"location": "Lagos", "commitment": "Contract", "team": "Product"},
        "workplaceType": "remote",
        "hostedUrl": "https://jobs.example/globex/lev-1",
        "createdAt": 1797753600000,
        "descriptionPlain": "React and Node.js with TypeScript.",
    }
]
ASHBY_BOARD = {
    "apiVersion": "1",
    "jobs": [
        {
            "id": "ash-1",
            "title": "Staff Engineer",
            "location": "Remote",
            "isRemote": True,
            "workplaceType": "Remote",
            "isListed": True,
            "employmentType": "FullTime",
            "jobUrl": "https://jobs.example/initech/ash-1",
            "publishedAt": "2026-12-19T09:00:00.000+00:00",
            "descriptionPlain": "Lead the platform team.",
        },
        {"id": "ash-2", "title": "Hidden role", "isListed": False, "jobUrl": "https://x"},
    ],
}

API_HOSTS = {"boards-api.greenhouse.io", "api.lever.co", "api.eu.lever.co", "api.ashbyhq.com"}


class Boards:
    """The three vendors' public job board APIs, answering with synthetic postings."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, httpx.Response | Callable[[], httpx.Response]] = {
            GREENHOUSE.format("acme") + "/jobs": httpx.Response(200, json=GREENHOUSE_JOBS),
            GREENHOUSE.format("acme"): httpx.Response(200, json={"name": "Acme Synthetic"}),
            GREENHOUSE.format("empty") + "/jobs": httpx.Response(200, json={"jobs": []}),
            GREENHOUSE.format("broken") + "/jobs": httpx.Response(500),
            LEVER[0].format("globex"): httpx.Response(200, json=LEVER_POSTINGS),
            LEVER[1].format("eurocorp"): httpx.Response(200, json=LEVER_POSTINGS),
            ASHBY.format("initech"): httpx.Response(200, json=ASHBY_BOARD),
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        route = self.routes.get(str(request.url).split("?")[0])
        if route is None:
            return httpx.Response(404)
        return route() if callable(route) else route

    def client(self) -> Callable[[], httpx.AsyncClient]:
        return lambda: httpx.AsyncClient(transport=httpx.MockTransport(self))


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    store = SQLiteStore(tmp_path / "orin.db")
    await store.init()
    return store


def prefs(boards: str, **profile: str) -> Preferences:
    return preferences({"job_boards": boards, **profile})


def test_preferences_come_from_the_profile():
    found = preferences(
        {
            "job_roles": "backend engineer, fullstack engineer",
            "job_locations": "remote, Lagos",
            "job_type": "contract",
            "job_rate_floor": "$90/hour",
            "job_skip_companies": "Acme Synthetic",
            "job_boards": "greenhouse:acme, Lever:globex, lever:globex, workday:x, ashby:bad/name",
        }
    )

    assert found.roles == ["backend engineer", "fullstack engineer"]
    assert found.locations == ["remote", "Lagos"] and found.types == ["contract"]
    assert found.boards == [Board("greenhouse", "acme"), Board("lever", "globex")]
    assert found.problems == [
        "workday:x: Orin reads greenhouse, lever or ashby boards",
        "ashby:bad/name: not a board name",
    ]
    assert found.for_model() == {
        "roles": ["backend engineer", "fullstack engineer"],
        "seniority": [],
        "locations": ["remote", "Lagos"],
        "type": ["contract"],
        "rate_floor": "$90/hour",
    }


def test_only_so_many_boards_are_watched():
    found = prefs(", ".join(f"ashby:co{n}" for n in range(MAX_BOARDS + 2)))

    assert len(found.boards) == MAX_BOARDS
    assert found.problems == [f"Orin watches the first {MAX_BOARDS} boards only"]


async def test_each_board_maps_to_one_opening_shape(store: Store):
    boards = Boards()

    found = await new_openings(
        store, prefs("greenhouse:acme, lever:globex, ashby:initech"), client=boards.client()
    )

    by_id = {o.external_id: o for o in found.openings}
    assert list(by_id) == ["101", "102", "lev-1", "ash-1"]  # newest first on each board
    assert found.errors == [] and found.boards == 3
    acme = by_id["101"]
    assert (acme.source, acme.company, acme.location, acme.remote) == (
        "greenhouse",
        "Acme Synthetic",
        "Remote - Africa",
        True,
    )
    assert acme.description == "Build & run payments.\n\n- Python"
    lev = by_id["lev-1"]
    assert (lev.title, lev.remote, lev.employment_type) == (
        "Fullstack Engineer (Contract)",
        True,
        "Contract",
    )
    assert lev.posted_at.startswith("2026-12-20T08:00:00")
    assert by_id["ash-1"].remote and by_id["ash-1"].employment_type == "FullTime"
    assert "ash-2" not in by_id  # unlisted on its board
    assert {r.url.host for r in boards.requests} <= API_HOSTS  # official APIs, never a page


async def test_an_empty_board_gives_nothing_and_a_failing_board_is_named(store: Store):
    found = await new_openings(
        store,
        prefs("greenhouse:empty, greenhouse:broken, ashby:missing, lever:globex, nope:x"),
        client=Boards().client(),
    )

    assert [o.external_id for o in found.openings] == ["lev-1"]
    assert found.errors == [
        "nope:x: Orin reads greenhouse, lever or ashby boards",
        "greenhouse:broken: it answered HTTP 500",
        "ashby:missing: no such board",
    ]


async def test_unreachable_and_odd_answers_are_named(store: Store):
    boards = Boards()

    def down() -> httpx.Response:
        raise httpx.ConnectError("synthetic outage")

    boards.routes[ASHBY.format("initech")] = down
    boards.routes[LEVER[0].format("globex")] = httpx.Response(200, json={"not": "a list"})
    boards.routes[GREENHOUSE.format("acme") + "/jobs"] = httpx.Response(200, text="<html>")

    found = await new_openings(
        store, prefs("ashby:initech, lever:globex, greenhouse:acme"), client=boards.client()
    )

    assert found.openings == []
    assert found.errors == [
        "ashby:initech: couldn't reach it",
        "lever:globex: it didn't answer with a job list",
        "greenhouse:acme: it didn't answer with a job list",
    ]


async def test_a_lever_board_on_the_eu_host_is_found(store: Store):
    found = await new_openings(store, prefs("lever:eurocorp"), client=Boards().client())

    assert [o.external_id for o in found.openings] == ["lev-1"]


async def test_an_opening_is_offered_once_even_when_runs_overlap(store: Store):
    boards = Boards()
    wanted = prefs("greenhouse:acme, ashby:initech")

    first, second = await asyncio.gather(
        new_openings(store, wanted, client=boards.client()),
        new_openings(store, wanted, client=boards.client()),
    )
    later = await new_openings(store, wanted, client=boards.client())

    offered = [o.external_id for o in first.openings + second.openings]
    assert sorted(offered) == ["101", "102", "ash-1"]
    assert later.openings == []


async def test_skipped_companies_and_the_cap_leave_the_rest_for_later(store: Store):
    boards = Boards()
    wanted = prefs("greenhouse:acme, lever:globex, ashby:initech", job_skip_companies="initech")

    first = await new_openings(store, wanted, limit=2, client=boards.client())
    second = await new_openings(store, wanted, limit=2, client=boards.client())

    assert [o.external_id for o in first.openings] == ["101", "102"]
    assert [o.external_id for o in second.openings] == ["lev-1"]

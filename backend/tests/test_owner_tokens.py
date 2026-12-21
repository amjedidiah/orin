import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from orin.chat import Orchestrator
from orin.db import SQLiteStore
from orin.main import app
from orin.mcp_server import hash_token, new_token
from orin.owner_tokens import (
    OWNER_TOKEN_PREFIX,
    bearer,
    new_owner_token,
    owner_token_for,
    owner_token_id,
)

OWNER_SECRET = "synthetic-owner-token-of-32-chars-or-more"

GUARDED = [
    ("POST", "/api/chat"),
    ("POST", "/api/ask"),
    ("GET", "/api/history"),
    ("GET", "/api/targets"),
    ("GET", "/api/agents"),
    ("GET", "/api/handoffs"),
    ("GET", "/api/jobs"),
]


@pytest.fixture
async def client(orchestrator: Orchestrator):
    orchestrator.settings.orin_local_open = False
    orchestrator.settings.orin_owner_token = SecretStr(OWNER_SECRET)
    app.state.orchestrator = orchestrator
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def issue(orchestrator: Orchestrator, name: str = "laptop cli") -> tuple[str, str]:
    token = new_owner_token()
    made = await orchestrator.store.create_owner_token(owner_token_id(), name, hash_token(token))
    return made.id, token


async def test_cli_pairing_exchanges_the_board_key_for_a_named_token(
    client: AsyncClient, orchestrator: Orchestrator
):
    payload = {"name": "Orin CLI on test-mac", "token": "wrong-board-key"}
    assert (await client.post("/api/cli/token", json=payload)).status_code == 401
    assert await orchestrator.store.list_owner_tokens() == []

    paired = await client.post("/api/cli/token", json={**payload, "token": OWNER_SECRET})

    assert paired.status_code == 201
    assert paired.headers["cache-control"] == "no-store"
    token = paired.json()["token"]
    assert token.startswith(OWNER_TOKEN_PREFIX)
    assert (
        await client.get("/api/agents", headers={"Authorization": f"Bearer {token}"})
    ).is_success
    [listed] = await orchestrator.store.list_owner_tokens()
    assert listed.name == payload["name"]


async def test_cli_pairing_shares_the_board_login_rate_limit(
    client: AsyncClient, orchestrator: Orchestrator
):
    for _ in range(10):
        assert (await client.post("/api/session", json={"token": "wrong-key"})).status_code == 401

    response = await client.post("/api/cli/token", json={"name": "Test CLI", "token": OWNER_SECRET})

    assert response.status_code == 429
    assert await orchestrator.store.list_owner_tokens() == []


@pytest.mark.parametrize(("demo", "status"), [(False, 403), (True, 404)])
async def test_cli_pairing_requires_a_private_instance_with_a_board_key(
    client: AsyncClient, orchestrator: Orchestrator, demo: bool, status: int
):
    orchestrator.settings.orin_public_demo = demo
    orchestrator.settings.orin_local_open = True
    orchestrator.settings.orin_owner_token = None

    response = await client.post("/api/cli/token", json={"name": "Test CLI", "token": OWNER_SECRET})

    assert response.status_code == status
    assert await orchestrator.store.list_owner_tokens() == []


@pytest.mark.parametrize(("method", "path"), GUARDED)
async def test_owner_token_opens_guarded_routes(
    client: AsyncClient, orchestrator: Orchestrator, method: str, path: str
):
    _, token = await issue(orchestrator)

    response = await client.request(
        method, path, json={"message": "hi"}, headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 200


@pytest.mark.parametrize(
    "value",
    [
        OWNER_TOKEN_PREFIX + "not-a-real-token",
        OWNER_SECRET,
        "orin_" + "a" * 43,
        "",
    ],
)
async def test_unknown_bearer_values_are_refused(client: AsyncClient, value: str):
    response = await client.get("/api/history", headers={"Authorization": f"Bearer {value}"})

    assert response.status_code == 401


async def test_unknown_token_is_refused_with_a_bearer_challenge(client: AsyncClient):
    response = await client.get(
        "/api/history", headers={"Authorization": f"Bearer {OWNER_TOKEN_PREFIX}nope"}
    )

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_agent_tokens_do_not_act_as_the_owner(
    client: AsyncClient, orchestrator: Orchestrator
):
    token = new_token()
    await orchestrator.store.create_agent("codex-1", "Codex", hash_token(token), ["read"], [])

    response = await client.get("/api/history", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401


async def test_revoked_token_stops_at_once(client: AsyncClient, orchestrator: Orchestrator):
    token_id, token = await issue(orchestrator)
    headers = {"Authorization": f"Bearer {token}"}
    assert (await client.get("/api/history", headers=headers)).status_code == 200

    assert await orchestrator.store.revoke_owner_token(token_id) is True
    assert await orchestrator.store.revoke_owner_token(token_id) is False

    assert (await client.get("/api/history", headers=headers)).status_code == 401


@pytest.mark.parametrize(
    "header", [f"Bearer {OWNER_TOKEN_PREFIX}nope", "Bearer ", "Bearer", "Basic abc", ""]
)
async def test_bad_credentials_do_not_fall_back_to_the_cookie(client: AsyncClient, header: str):
    assert (await client.post("/api/session", json={"token": OWNER_SECRET})).status_code == 204
    assert (await client.get("/api/history")).status_code == 200

    response = await client.get("/api/history", headers={"Authorization": header})

    assert response.status_code == 401


async def test_use_is_recorded(client: AsyncClient, orchestrator: Orchestrator):
    token_id, token = await issue(orchestrator)

    await client.get("/api/history", headers={"Authorization": f"Bearer {token}"})

    [listed] = await orchestrator.store.list_owner_tokens()
    assert listed.id == token_id
    assert listed.last_used_at is not None


async def test_use_is_recorded_at_most_once_a_minute(orchestrator: Orchestrator):
    store = orchestrator.store
    _, token = await issue(orchestrator)

    first = await owner_token_for(store, token)
    assert first is not None
    [after_first] = await store.list_owner_tokens()
    await owner_token_for(store, token)
    [after_second] = await store.list_owner_tokens()

    assert after_first.last_used_at == after_second.last_used_at


async def test_a_stale_last_use_does_not_overwrite(orchestrator: Orchestrator):
    store = orchestrator.store
    token_id, _ = await issue(orchestrator)

    await store.touch_owner_token(token_id, None)
    [recorded] = await store.list_owner_tokens()
    assert recorded.last_used_at is not None

    # A second request that read last_used_at before the first wrote it loses the race.
    await store.touch_owner_token(token_id, None)
    [after] = await store.list_owner_tokens()
    assert after.last_used_at == recorded.last_used_at


async def test_a_revoked_token_is_not_touched(orchestrator: Orchestrator):
    store = orchestrator.store
    token_id, _ = await issue(orchestrator)

    await store.revoke_owner_token(token_id)
    await store.touch_owner_token(token_id, None)
    [listed] = await store.list_owner_tokens()

    assert listed.last_used_at is None


async def test_only_the_hash_is_stored(orchestrator: Orchestrator):
    _, token = await issue(orchestrator)

    store = orchestrator.store
    assert isinstance(store, SQLiteStore)
    rows = await store._fetch("SELECT * FROM owner_tokens")

    assert token not in {value for row in rows for value in row}
    assert rows[0]["token_hash"] == hash_token(token)


async def test_tokens_are_listed_with_their_names(orchestrator: Orchestrator):
    await issue(orchestrator, "laptop cli")
    await issue(orchestrator, "ios shortcut")

    names = [token.name for token in await orchestrator.store.list_owner_tokens()]

    assert names == ["laptop cli", "ios shortcut"]


def test_new_tokens_are_distinct_and_prefixed():
    first, second = new_owner_token(), new_owner_token()

    assert first != second
    assert first.startswith(OWNER_TOKEN_PREFIX)
    assert len(first) > len(OWNER_TOKEN_PREFIX) + 40


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("Bearer abc", "abc"),
        ("bearer  abc ", "abc"),
        ("Basic abc", None),
        ("Bearer", None),
    ],
)
def test_bearer_parsing(header: str | None, expected: str | None):
    assert bearer(header) == expected

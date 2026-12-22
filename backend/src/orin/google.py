"""Google sign-in shared by every Google product Orin reads: Calendar, Gmail and Google Docs.

Each product connects on its own with OAuth and keeps its own refresh token, sealed with
ORIN_ENCRYPTION_KEY (see `orin.crypto`) before it is stored, and never logged or returned by
the API. Each call trades that token for a short-lived access token. A `Product` says what
differs: the scope, where the token and the consent state are kept, the callback path and
the words used in messages.
"""

import json
import secrets
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from orin.config import Settings
from orin.crypto import NoKey, Unreadable, can_seal, reseal_secret, seal, unseal
from orin.db import Store

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
# How long the owner has to finish Google's consent screen.
STATE_TTL = 600
TIMEOUT = 15.0
UNREACHABLE = "couldn't reach Google; try again in a moment"


def http_client() -> httpx.AsyncClient:
    """Tests swap this (or a product module's own) for a client with a mock transport."""
    return httpx.AsyncClient(timeout=TIMEOUT)


Client = Callable[[], httpx.AsyncClient]


@dataclass(frozen=True)
class Product:
    # As people say it: "Google Calendar".
    name: str
    # In "the calendar token".
    noun: str
    # In "to connect a calendar".
    what: str
    scope: str
    token_key: str
    state_key: str
    # Where Google sends the browser back, under ORIN_PUBLIC_URL.
    callback_path: str
    # Raised for anything the owner has to fix or retry, with a message they can act on.
    error: type[Exception]

    def __post_init__(self) -> None:
        PRODUCTS[self.token_key] = self


# Every product, by token key: revoking at Google ends the grant for all of them (see disconnect).
PRODUCTS: dict[str, Product] = {}


def redirect_uri(product: Product, settings: Settings) -> str:
    if not settings.orin_public_url:
        raise product.error("set ORIN_PUBLIC_URL first, so Google can send you back")
    return settings.orin_public_url.rstrip("/") + product.callback_path


def configured(settings: Settings) -> bool:
    return bool(
        settings.google_client_id and settings.google_client_secret and settings.orin_public_url
    )


async def connected(product: Product, store: Store) -> bool:
    return await store.kv_get(product.token_key) is not None


async def start_connect(product: Product, store: Store, settings: Settings) -> str:
    """The Google consent URL; the state in it is good for one callback within 10 minutes."""
    if not configured(settings):
        settings_needed = "GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and ORIN_PUBLIC_URL"
        raise product.error(f"set {settings_needed} to connect {product.what}")
    if not can_seal(settings):
        raise product.error(
            f"set ORIN_ENCRYPTION_KEY first, so the {product.noun} token is stored sealed"
        )
    state = secrets.token_urlsafe(24)
    await store.kv_set(product.state_key, json.dumps({"state": state, "at": time.time()}))
    query = {
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri(product, settings),
        "response_type": "code",
        "scope": product.scope,
        "access_type": "offline",
        # Google sends a refresh token only on consent; ask every time so a reconnect gets one.
        "prompt": "consent",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(query)}"


async def finish_connect(
    product: Product, store: Store, settings: Settings, code: str, state: str, client: Client
) -> None:
    """Check the state, trade the code for tokens and keep the refresh token, sealed."""
    raw = await store.kv_get(product.state_key)
    saved = json.loads(raw) if raw else None
    if (
        saved is None
        or not secrets.compare_digest(saved["state"].encode(), state.encode())
        or time.time() - saved["at"] > STATE_TTL
    ):
        raise product.error("this sign-in link is stale; start connecting again")
    await store.kv_delete(product.state_key)  # one callback per state
    secret = settings.google_client_secret
    assert secret is not None  # checked when the connection started
    try:
        async with client() as http:
            response = await http.post(
                TOKEN_URL,
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": secret.get_secret_value(),
                    "redirect_uri": redirect_uri(product, settings),
                    "grant_type": "authorization_code",
                },
            )
    except httpx.HTTPError as error:
        raise product.error(UNREACHABLE) from error
    if response.status_code != 200:
        raise product.error("Google didn't accept the sign-in; start connecting again")
    refresh = response.json().get("refresh_token")
    if not refresh:
        raise product.error("Google sent no refresh token; start connecting again")
    try:
        await store.kv_set(product.token_key, seal(settings, refresh))
    except NoKey as error:
        raise product.error(str(error)) from error


async def reseal_token(product: Product, store: Store, settings: Settings) -> bool:
    """Seal the product's stored access with the current key; False when none is stored.

    Only the value it read is replaced, so a disconnect or reconnect made meanwhile stands."""
    while True:
        sealed = await store.kv_get(product.token_key)
        if sealed is None:
            return False
        if await store.kv_swap(product.token_key, sealed, reseal_secret(settings, sealed)):
            return True


async def _refresh_token(product: Product, store: Store, settings: Settings) -> str:
    sealed = await store.kv_get(product.token_key)
    if sealed is None:
        raise product.error(f"{product.name} isn't connected")
    try:
        return unseal(settings, sealed)
    except (NoKey, Unreadable) as error:
        raise product.error(
            f"can't read the {product.noun} token ({error}); connect again"
        ) from error


async def access_token(
    product: Product, store: Store, settings: Settings, http: httpx.AsyncClient
) -> str:
    """A short-lived access token. A revoked or expired refresh token is forgotten."""
    refresh = await _refresh_token(product, store, settings)
    secret = settings.google_client_secret
    if not settings.google_client_id or secret is None:
        raise product.error("set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET")
    response = await http.post(
        TOKEN_URL,
        data={
            "client_id": settings.google_client_id,
            "client_secret": secret.get_secret_value(),
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        },
    )
    if response.status_code == 400 and _error_code(response) == "invalid_grant":
        # Revoked in the Google account, or expired: the stored token is no use any more.
        await store.kv_delete(product.token_key)
        raise product.error(f"{product.name} access was revoked or has expired; connect it again")
    if response.status_code != 200:
        raise product.error(f"Google refused the token refresh (HTTP {response.status_code})")
    return response.json()["access_token"]


def _error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("error") if isinstance(body, dict) else None


async def disconnect(product: Product, store: Store, settings: Settings, client: Client) -> bool:
    """Forget the product's token. False if none was stored.

    Every product shares one OAuth client, and revoking any of its tokens at Google ends the
    owner's whole grant to that client, so the others would stop working too. So only the last
    product to disconnect revokes at Google (best effort); the others are forgotten here."""
    if not await connected(product, store):
        return False
    others = [p for p in PRODUCTS.values() if p is not product and await connected(p, store)]
    if not others:
        try:
            refresh = await _refresh_token(product, store, settings)
            async with client() as http:
                await http.post(REVOKE_URL, data={"token": refresh})
        except (product.error, httpx.HTTPError):
            pass  # forgetting it locally is what matters
    await store.kv_delete(product.token_key)
    return True


@dataclass
class Session:
    """Read calls on one product with one access token, so a run of reads refreshes it once."""

    product: Product
    http: httpx.AsyncClient
    token: str

    async def get(self, url: str, params: Any = None, what: str = "answer") -> httpx.Response:
        """A GET that answered 200; anything else is the product's error, naming `what` failed."""
        try:
            response = await self.http.get(
                url, params=params, headers={"authorization": f"Bearer {self.token}"}
            )
        except httpx.HTTPError as error:
            raise self.product.error(UNREACHABLE) from error
        if response.status_code != 200:
            raise self.product.error(
                f"{self.product.name} couldn't {what} (HTTP {response.status_code})"
            )
        return response


@asynccontextmanager
async def session(
    product: Product, store: Store, settings: Settings, client: Client
) -> AsyncIterator[Session]:
    async with client() as http:
        try:
            token = await access_token(product, store, settings, http)
        except httpx.HTTPError as error:
            raise product.error(UNREACHABLE) from error
        yield Session(product, http, token)

"""Google Calendar: connected once with OAuth, then read upcoming events and add new ones.

Only the owner's primary calendar, and only events without guests: inviting people needs a
confirmation step first. The refresh token is sealed with ORIN_ENCRYPTION_KEY (see
`orin.crypto`) before it is stored, and it is never logged or returned by the API. Each call
trades it for a short-lived access token.
"""

import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from orin.config import Settings
from orin.crypto import NoKey, Unreadable, can_seal, reseal_secret, seal, unseal
from orin.db import Store

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
# Read and add events on calendars the owner owns; nothing else of their account.
SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
TOKEN_KEY = "calendar:token"
STATE_KEY = "calendar:state"
# How long the owner has to finish Google's consent screen.
STATE_TTL = 600
MAX_EVENTS = 50
TIMEOUT = 15.0


class CalendarError(Exception):
    """Google Calendar isn't set up or connected, or Google refused the call."""


def http_client() -> httpx.AsyncClient:
    """Tests swap this for a client with a mock transport."""
    return httpx.AsyncClient(timeout=TIMEOUT)


Client = Callable[[], httpx.AsyncClient]


@dataclass(frozen=True)
class Event:
    id: str
    title: str
    # ISO 8601: a date-time with its offset, or a date for an all-day event.
    start: str
    end: str
    location: str | None = None
    link: str | None = None


def redirect_uri(settings: Settings) -> str:
    if not settings.orin_public_url:
        raise CalendarError("set ORIN_PUBLIC_URL first, so Google can send you back")
    return settings.orin_public_url.rstrip("/") + "/api/calendar/callback"


def configured(settings: Settings) -> bool:
    return bool(
        settings.google_client_id and settings.google_client_secret and settings.orin_public_url
    )


async def connected(store: Store) -> bool:
    return await store.kv_get(TOKEN_KEY) is not None


async def start_connect(store: Store, settings: Settings) -> str:
    """The Google consent URL; the state in it is good for one callback within 10 minutes."""
    if not configured(settings):
        raise CalendarError(
            "set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and ORIN_PUBLIC_URL to connect a calendar"
        )
    if not can_seal(settings):
        raise CalendarError("set ORIN_ENCRYPTION_KEY first, so the calendar token is stored sealed")
    state = secrets.token_urlsafe(24)
    await store.kv_set(STATE_KEY, json.dumps({"state": state, "at": time.time()}))
    query = {
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri(settings),
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        # Google sends a refresh token only on consent; ask every time so a reconnect gets one.
        "prompt": "consent",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(query)}"


async def finish_connect(
    store: Store, settings: Settings, code: str, state: str, client: Client | None = None
) -> None:
    """Check the state, trade the code for tokens and keep the refresh token, sealed."""
    raw = await store.kv_get(STATE_KEY)
    saved = json.loads(raw) if raw else None
    if (
        saved is None
        or not secrets.compare_digest(saved["state"].encode(), state.encode())
        or time.time() - saved["at"] > STATE_TTL
    ):
        raise CalendarError("this sign-in link is stale; start connecting again")
    await store.kv_delete(STATE_KEY)  # one callback per state
    secret = settings.google_client_secret
    assert secret is not None  # checked when the connection started
    try:
        async with (client or http_client)() as http:
            response = await http.post(
                TOKEN_URL,
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": secret.get_secret_value(),
                    "redirect_uri": redirect_uri(settings),
                    "grant_type": "authorization_code",
                },
            )
    except httpx.HTTPError as error:
        raise CalendarError(UNREACHABLE) from error
    if response.status_code != 200:
        raise CalendarError("Google didn't accept the sign-in; start connecting again")
    refresh = response.json().get("refresh_token")
    if not refresh:
        raise CalendarError("Google sent no refresh token; start connecting again")
    try:
        await store.kv_set(TOKEN_KEY, seal(settings, refresh))
    except NoKey as error:
        raise CalendarError(str(error)) from error


async def reseal_token(store: Store, settings: Settings) -> bool:
    """Seal the stored calendar access with the current key; False when none is stored.

    Only the value it read is replaced, so a disconnect or reconnect made meanwhile stands."""
    while True:
        sealed = await store.kv_get(TOKEN_KEY)
        if sealed is None:
            return False
        if await store.kv_swap(TOKEN_KEY, sealed, reseal_secret(settings, sealed)):
            return True


async def _refresh_token(store: Store, settings: Settings) -> str:
    sealed = await store.kv_get(TOKEN_KEY)
    if sealed is None:
        raise CalendarError("Google Calendar isn't connected")
    try:
        return unseal(settings, sealed)
    except (NoKey, Unreadable) as error:
        raise CalendarError(f"can't read the calendar token ({error}); connect again") from error


async def _access_token(store: Store, settings: Settings, http: httpx.AsyncClient) -> str:
    refresh = await _refresh_token(store, settings)
    secret = settings.google_client_secret
    if not settings.google_client_id or secret is None:
        raise CalendarError("set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET")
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
        await store.kv_delete(TOKEN_KEY)
        raise CalendarError("Google Calendar access was revoked or has expired; connect it again")
    if response.status_code != 200:
        raise CalendarError(f"Google refused the token refresh (HTTP {response.status_code})")
    return response.json()["access_token"]


def _error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("error") if isinstance(body, dict) else None


UNREACHABLE = "couldn't reach Google; try again in a moment"


def _event(item: dict[str, Any]) -> Event:
    start, end = item.get("start", {}), item.get("end", {})
    return Event(
        id=item["id"],
        title=item.get("summary") or "(no title)",
        start=start.get("dateTime") or start.get("date", ""),
        end=end.get("dateTime") or end.get("date", ""),
        location=item.get("location"),
        link=item.get("htmlLink"),
    )


def _failed(response: httpx.Response, what: str) -> CalendarError:
    return CalendarError(f"Google Calendar couldn't {what} (HTTP {response.status_code})")


async def upcoming(
    store: Store,
    settings: Settings,
    days: int = 7,
    limit: int = 20,
    now: datetime | None = None,
    client: Client | None = None,
) -> list[Event]:
    """Events from now until `days` ahead, soonest first, repeating ones expanded."""
    now = now or datetime.now(UTC)
    try:
        async with (client or http_client)() as http:
            token = await _access_token(store, settings, http)
            response = await http.get(
                EVENTS_URL,
                params={
                    "timeMin": now.isoformat(),
                    "timeMax": (now + timedelta(days=days)).isoformat(),
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "maxResults": str(min(limit, MAX_EVENTS)),
                },
                headers={"authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as error:
        raise CalendarError(UNREACHABLE) from error
    if response.status_code != 200:
        raise _failed(response, "list your events")
    return [_event(item) for item in response.json().get("items", [])]


async def create_event(
    store: Store,
    settings: Settings,
    title: str,
    start: datetime,
    end: datetime,
    description: str | None = None,
    client: Client | None = None,
) -> Event:
    """A new event on the primary calendar, with no guests."""
    if start.tzinfo is None or end.tzinfo is None:
        raise CalendarError("an event's times need a time zone")
    if end <= start:
        raise CalendarError("an event has to end after it starts")
    body: dict[str, Any] = {
        "summary": title,
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": end.isoformat()},
    }
    if description:
        body["description"] = description
    try:
        async with (client or http_client)() as http:
            token = await _access_token(store, settings, http)
            response = await http.post(
                EVENTS_URL, json=body, headers={"authorization": f"Bearer {token}"}
            )
    except httpx.HTTPError as error:
        raise CalendarError(UNREACHABLE) from error
    if response.status_code not in (200, 201):
        raise _failed(response, "add the event")
    return _event(response.json())


async def disconnect(store: Store, settings: Settings, client: Client | None = None) -> bool:
    """Revoke the token at Google (best effort) and forget it. False if none was stored."""
    if not await connected(store):
        return False
    try:
        refresh = await _refresh_token(store, settings)
        async with (client or http_client)() as http:
            await http.post(REVOKE_URL, data={"token": refresh})
    except (CalendarError, httpx.HTTPError):
        pass  # forgetting it locally is what matters
    await store.kv_delete(TOKEN_KEY)
    return True

"""Google Calendar: connected once with OAuth, then read upcoming events and add new ones.

Only the owner's primary calendar, and only events without guests: inviting people needs a
confirmation step first. Signing in is shared with the other Google products (`orin.google`):
the refresh token is sealed before it is stored and never logged or returned by the API. Each
call trades it for a short-lived access token.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from orin import google
from orin.config import Settings
from orin.db import Store

TOKEN_URL = google.TOKEN_URL
REVOKE_URL = google.REVOKE_URL
EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
# Read and add events on calendars the owner owns; nothing else of their account.
SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
TOKEN_KEY = "calendar:token"
STATE_KEY = "calendar:state"
MAX_EVENTS = 50
UNREACHABLE = google.UNREACHABLE


class CalendarError(Exception):
    """Google Calendar isn't set up or connected, or Google refused the call."""


PRODUCT = google.Product(
    name="Google Calendar",
    noun="calendar",
    what="a calendar",
    scope=SCOPE,
    token_key=TOKEN_KEY,
    state_key=STATE_KEY,
    callback_path="/api/calendar/callback",
    error=CalendarError,
)


def http_client() -> httpx.AsyncClient:
    """Tests swap this for a client with a mock transport."""
    return google.http_client()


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
    return google.redirect_uri(PRODUCT, settings)


def configured(settings: Settings) -> bool:
    return google.configured(settings)


async def connected(store: Store) -> bool:
    return await google.connected(PRODUCT, store)


async def start_connect(store: Store, settings: Settings) -> str:
    """The Google consent URL; the state in it is good for one callback within 10 minutes."""
    return await google.start_connect(PRODUCT, store, settings)


async def finish_connect(
    store: Store, settings: Settings, code: str, state: str, client: Client | None = None
) -> None:
    """Check the state, trade the code for tokens and keep the refresh token, sealed."""
    await google.finish_connect(PRODUCT, store, settings, code, state, client or http_client)


async def reseal_token(store: Store, settings: Settings) -> bool:
    """Seal the stored calendar access with the current key; False when none is stored."""
    return await google.reseal_token(PRODUCT, store, settings)


async def _access_token(store: Store, settings: Settings, http: httpx.AsyncClient) -> str:
    return await google.access_token(PRODUCT, store, settings, http)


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
    return await google.disconnect(PRODUCT, store, settings, client or http_client)

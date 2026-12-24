"""Outside agents' A2A Agent Cards: read one safely, check its signature, and list what the
owner should look at before accepting it.

A card is written by whoever publishes the agent, so everything in it is untrusted: it can
carry instructions, lookalike names or misleading claims, and a valid signature only proves
the card wasn't changed, not that its publisher is trustworthy. Orin shows a card to the owner
as plain text, and only what the owner accepts (a name, strengths, a role) reaches the router.

Cards are read over HTTPS from hosts that resolve to public addresses only, with a size cap,
a short timeout and redirects allowed only within the same host.
"""

import asyncio
import copy
import hashlib
import ipaddress
import json
import secrets
import socket
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

import httpx
from a2a.client.card_resolver import parse_agent_card
from a2a.types import a2a_pb2
from a2a.utils.signing import SignatureVerificationError, create_signature_verifier
from google.protobuf.json_format import ParseError
from jwt import PyJWK, PyJWKSet
from jwt.exceptions import PyJWKError, PyJWKSetError
from jwt.utils import base64url_decode

from orin.db import A2A_AGENT, READ_SCOPE, WRITE_SCOPE, Agent, CardRecord, Store

# Where A2A publishes an agent's card, when the owner gives only the agent's address.
CARD_PATH = "/.well-known/agent-card.json"
MAX_CARD_BYTES = 64 * 1024
MAX_KEYS_BYTES = 64 * 1024
TIMEOUT = httpx.Timeout(5.0)
MAX_REDIRECTS = 3
# A description past this many characters gets a warning: long text is where instructions hide.
LONG_DESCRIPTION = 1000
MAX_SKILLS = 50
# Signature algorithms a card may use; naming them prevents algorithm confusion.
ALGORITHMS = ["ES256", "ES384", "ES512", "RS256", "RS384", "RS512", "PS256", "EdDSA"]
# The A2A bindings Orin can talk, best first. gRPC is left out.
BINDINGS = ("JSONRPC", "HTTP+JSON")

Signed = Literal["valid", "invalid", "unsigned"]
Resolver = Callable[[str], Awaitable[list[str]]]


class CardError(Exception):
    """The card can't be read or used; the message says why, in words the owner can act on."""


class DuplicateCard(CardError):
    """An agent with the same card is already added."""


async def resolve(host: str) -> list[str]:
    """Every address `host` resolves to."""
    loop = asyncio.get_running_loop()
    try:
        found = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise CardError(f"{host} can't be found") from error
    return [str(info[4][0]) for info in found]


def http_client() -> httpx.AsyncClient:
    """The client cards and signing keys are read with; tests swap in a mock transport."""
    return httpx.AsyncClient(
        timeout=TIMEOUT, follow_redirects=False, headers={"User-Agent": "Orin"}
    )


def card_address(url: str) -> str:
    """The card's URL: the address as given, or the agent's well-known card under it."""
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise CardError("the card's address must start with https://")
    if not parsed.hostname:
        raise CardError("the card's address has no host")
    if parsed.username or parsed.password:
        raise CardError("the card's address can't carry a user name or password")
    if parsed.path in ("", "/"):
        return parsed._replace(path=CARD_PATH, fragment="").geturl()
    return parsed._replace(fragment="").geturl()


async def public_address(host: str, resolver: Resolver | None = None) -> str:
    """The address to reach `host` at. Refuses a host that is, or resolves to, a private,
    local or reserved address, so a card can't make Orin reach into the network it runs in."""
    try:
        addresses = [str(ipaddress.ip_address(host.strip("[]")))]
    except ValueError:
        addresses = await (resolver or resolve)(host)
    if not addresses:
        raise CardError(f"{host} can't be found")
    for address in addresses:
        if not ipaddress.ip_address(address).is_global:
            raise CardError(f"{host} is on a private or local network address")
    return addresses[0]


def pinned(url: str, address: str) -> tuple[str, dict[str, str], dict[str, Any]]:
    """`url` sent to the checked `address`, so a second DNS answer can't point the request
    somewhere else; the Host header and TLS (SNI and the certificate check) keep the name."""
    parsed = urlparse(url)
    ip = ipaddress.ip_address(address)
    netloc = f"[{ip}]" if ip.version == 6 else str(ip)
    if parsed.port:
        netloc += f":{parsed.port}"
    headers = {"Host": parsed.netloc, "Accept": "application/json"}
    return parsed._replace(netloc=netloc).geturl(), headers, {"sni_hostname": parsed.hostname}


async def fetch_json(
    client: httpx.AsyncClient, url: str, limit: int, resolver: Resolver | None = None
) -> Any:
    """GET `url` as JSON: HTTPS, public hosts, at most `limit` bytes, redirects only within
    the same host."""
    host = urlparse(url).hostname
    for _ in range(MAX_REDIRECTS + 1):
        parsed = urlparse(url)
        if parsed.scheme != "https":
            raise CardError("Orin only reads cards over HTTPS")
        if parsed.hostname != host:
            raise CardError(f"{host} redirects to another host ({parsed.hostname})")
        address = await public_address(parsed.hostname or "", resolver)
        target, headers, extensions = pinned(url, address)
        try:
            request = client.build_request("GET", target, headers=headers, extensions=extensions)
            reply = await client.send(request, stream=True)
            try:
                if reply.is_redirect:
                    url = urljoin(url, reply.headers.get("location", ""))
                    continue
                if reply.status_code != 200:
                    raise CardError(f"{host} answered HTTP {reply.status_code}")
                declared = reply.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > limit:
                    raise CardError(f"the card is larger than {limit // 1024} KB")
                body = bytearray()
                async for chunk in reply.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > limit:
                        raise CardError(f"the card is larger than {limit // 1024} KB")
            finally:
                await reply.aclose()
        except httpx.TimeoutException as error:
            raise CardError(f"{host} took too long to answer") from error
        except httpx.HTTPError as error:
            raise CardError(f"{host} couldn't be reached") from error
        try:
            return json.loads(bytes(body))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise CardError("the card isn't valid JSON") from error
    raise CardError(f"{host} redirects too many times")


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    tags: list[str]


@dataclass(frozen=True)
class CardSummary:
    """What a card says, read without the network: the parts the owner reviews."""

    name: str
    description: str
    version: str
    provider: str | None
    # The address Orin would call, over the first binding it can talk; None if there's none.
    endpoint: str | None
    binding: str | None
    skills: list[Skill]
    # The sign-in schemes the card declares, in words.
    security: list[str]
    push: bool
    has_signatures: bool


def _text(value: str, limit: int = 4000) -> str:
    return value if len(value) <= limit else value[:limit] + "…"


def _scheme(name: str, scheme: a2a_pb2.SecurityScheme) -> str:
    kind = scheme.WhichOneof("scheme")
    if kind == "http_auth_security_scheme":
        return f"{scheme.http_auth_security_scheme.scheme or 'HTTP'} token ({name})"
    if kind == "api_key_security_scheme":
        key = scheme.api_key_security_scheme
        return f"API key in {key.location or 'header'} {key.name} ({name})"
    if kind == "oauth2_security_scheme":
        return f"OAuth 2.0 ({name}), not supported yet"
    if kind == "open_id_connect_security_scheme":
        return f"OpenID Connect ({name}), not supported yet"
    if kind == "mtls_security_scheme":
        return f"mutual TLS ({name}), not supported yet"
    return f"unknown scheme ({name})"


def parse(raw: Any) -> a2a_pb2.AgentCard:
    """The card as the SDK reads it (older 0.3 cards included)."""
    if not isinstance(raw, dict):
        raise CardError("the card isn't a JSON object")
    try:
        # The SDK rewrites older fields in place, so it gets a copy.
        return parse_agent_card(copy.deepcopy(raw))
    except (ParseError, ValueError, TypeError, KeyError) as error:
        raise CardError("the card doesn't follow the A2A Agent Card format") from error


def summarize(raw: Any) -> CardSummary:
    card = parse(raw)
    interfaces = sorted(
        (i for i in card.supported_interfaces if i.protocol_binding.upper() in BINDINGS),
        key=lambda i: BINDINGS.index(i.protocol_binding.upper()),
    )
    first = interfaces[0] if interfaces else None
    provider = None
    if card.HasField("provider"):
        provider = card.provider.organization or None
        if provider and card.provider.url:
            provider += f" ({card.provider.url})"
    return CardSummary(
        name=_text(card.name, 200),
        description=_text(card.description),
        version=_text(card.version, 100),
        provider=provider,
        endpoint=first.url if first else None,
        binding=first.protocol_binding.upper() if first else None,
        skills=[
            Skill(_text(s.name, 200), _text(s.description, 1000), [_text(t, 100) for t in s.tags])
            for s in list(card.skills)[:MAX_SKILLS]
        ],
        security=[_scheme(name, scheme) for name, scheme in sorted(card.security_schemes.items())],
        push=card.capabilities.push_notifications,
        has_signatures=len(card.signatures) > 0,
    )


def hidden_characters(text: str) -> bool:
    """Characters that don't show: format and private-use characters, and control characters
    other than line breaks and tabs."""
    return any(
        unicodedata.category(c) in ("Cf", "Co", "Cs")
        or (unicodedata.category(c) == "Cc" and c not in "\n\r\t")
        for c in text
    )


def mixed_alphabets(text: str) -> bool:
    """A word mixing basic Latin letters with letters from another alphabet, the usual way to
    make a name look like another (a Cyrillic letter inside a Latin word)."""
    for word in text.split():
        letters = [c for c in word if c.isalpha()]
        latin = any(c.isascii() for c in letters)
        other = any(not c.isascii() for c in letters)
        if latin and other:
            return True
    return False


def warnings_for(summary: CardSummary, url: str) -> list[str]:
    """What the owner should look at before accepting the card."""
    found: list[str] = []
    card_host = urlparse(url).hostname
    if summary.endpoint is None:
        found.append("The card names no endpoint Orin can call over JSON-RPC or HTTP+JSON.")
    else:
        endpoint = urlparse(summary.endpoint)
        if endpoint.scheme != "https":
            found.append("The endpoint isn't HTTPS, so Orin won't call it.")
        if endpoint.hostname != card_host:
            found.append(
                f"The endpoint is on {endpoint.hostname}, not {card_host}, where the card is: "
                "make sure you trust both."
            )
    texts = [summary.name, summary.description, *(s.name for s in summary.skills)]
    texts += [s.description for s in summary.skills]
    if any(hidden_characters(text) for text in texts):
        found.append("The card's text has characters that don't show on screen.")
    if any(mixed_alphabets(text) for text in [summary.name, *(s.name for s in summary.skills)]):
        found.append(
            "A name mixes letters from different alphabets, which can make it look like another."
        )
    if len(summary.description) > LONG_DESCRIPTION:
        found.append(f"The description is longer than {LONG_DESCRIPTION} characters.")
    missing = [
        label
        for label, value in (
            ("a name", summary.name),
            ("a description", summary.description),
            ("a version", summary.version),
            ("any skills", summary.skills),
        )
        if not value
    ]
    if missing:
        found.append(f"The card is missing {', '.join(missing)}.")
    if summary.security and all("not supported" in s for s in summary.security):
        found.append("It asks for a sign-in Orin doesn't support yet.")
    return found


async def _signing_keys(
    client: httpx.AsyncClient, raw: Any, resolver: Resolver | None
) -> tuple[dict[str | None, list[PyJWK]], list[str]]:
    """The keys each signature's `jku` names, by URL, and why any couldn't be fetched."""
    keys: dict[str | None, list[PyJWK]] = {}
    problems: list[str] = []
    for signature in raw.get("signatures") or []:
        try:
            header = json.loads(base64url_decode(str(signature.get("protected", ""))))
        except (ValueError, TypeError, AttributeError):
            continue
        jku = header.get("jku") if isinstance(header, dict) else None
        if not isinstance(jku, str) or jku in keys:
            continue
        try:
            found = await fetch_json(client, jku, MAX_KEYS_BYTES, resolver)
            keys[jku] = list(PyJWKSet.from_dict(found).keys)
        except CardError as error:
            problems.append(f"its signing keys couldn't be read: {error}")
        except (PyJWKSetError, PyJWKError, TypeError, ValueError):
            problems.append("its signing keys aren't a valid key set")
    return keys, problems


async def check_signature(
    client: httpx.AsyncClient, raw: Any, resolver: Resolver | None = None
) -> tuple[Signed, str | None]:
    """Whether the card's signature checks out against the keys its `jku` names. A valid
    signature only proves the card wasn't changed since its publisher signed it."""
    card = parse(raw)
    if not card.signatures:
        return "unsigned", None
    keys, problems = await _signing_keys(client, raw, resolver)

    def key_for(kid: str | None, jku: str | None) -> PyJWK:
        candidates = keys.get(jku, [])
        for key in candidates:
            if kid is None or key.key_id == kid:
                return key
        raise SignatureVerificationError(f"no signing key {kid}")

    try:
        create_signature_verifier(key_for, ALGORITHMS)(card)
    except SignatureVerificationError:
        return "invalid", (problems[0] if problems else "no signature matches the card")
    return "valid", None


@dataclass(frozen=True)
class CardPreview:
    """A card as read just now, with its signature status and warnings. Nothing is saved."""

    url: str
    summary: CardSummary
    signed: Signed
    signature_note: str | None
    warnings: list[str]
    # The card exactly as read, as canonical JSON, and its hash.
    card: str
    sha256: str
    checked_at: str = ""

    def record(self) -> CardRecord:
        assert self.summary.endpoint is not None
        return CardRecord(
            card_url=self.url,
            endpoint=self.summary.endpoint,
            provider=self.summary.provider,
            description=self.summary.description or None,
            card=self.card,
            card_sha256=self.sha256,
            card_checked_at=self.checked_at,
            card_signed=self.signed,
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def out(self) -> dict[str, Any]:
        """The card as the API returns it for review."""
        return {
            "url": self.url,
            **{k: v for k, v in asdict(self.summary).items() if k != "has_signatures"},
            "signed": self.signed,
            "signature_note": self.signature_note,
            "warnings": self.warnings,
            "sha256": self.sha256,
            "checked_at": self.checked_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CardPreview":
        summary = dict(data["summary"])
        summary["skills"] = [Skill(**s) for s in summary["skills"]]
        return cls(**{**data, "summary": CardSummary(**summary)})


def canonical(raw: Any) -> str:
    return json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


async def read_card(url: str, checked_at: str, resolver: Resolver | None = None) -> CardPreview:
    """Fetch, parse and check the card at `url` (or under it, at the well-known path)."""
    address = card_address(url)
    async with http_client() as client:
        raw = await fetch_json(client, address, MAX_CARD_BYTES, resolver)
        summary = summarize(raw)
        signed, note = await check_signature(client, raw, resolver)
    text = canonical(raw)
    return CardPreview(
        url=address,
        summary=summary,
        signed=signed,
        signature_note=note,
        warnings=warnings_for(summary, address),
        card=text,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        checked_at=checked_at,
    )


def stored_summary(card_json: str | None) -> CardSummary | None:
    """The summary of a card the owner accepted earlier; None if there's none or it no longer
    parses (the SDK changed)."""
    if not card_json:
        return None
    try:
        return summarize(json.loads(card_json))
    except (CardError, json.JSONDecodeError):
        return None


def changes(before: CardSummary | None, signed_before: str | None, after: CardPreview) -> list[str]:
    """What a re-read card changed, in words, for the owner to accept or keep."""
    new = after.summary
    if before is None:
        return ["The card Orin had can no longer be read, so everything is new."]
    found = []
    for label, old, now_ in (
        ("name", before.name, new.name),
        ("description", before.description, new.description),
        ("version", before.version, new.version),
        ("provider", before.provider, new.provider),
        ("endpoint", before.endpoint, new.endpoint),
    ):
        if old != now_:
            found.append(f"The {label} changed from {old or 'none'} to {now_ or 'none'}.")
    old_skills = {s.name for s in before.skills}
    new_skills = {s.name for s in new.skills}
    if added := sorted(new_skills - old_skills):
        found.append(f"Skills added: {', '.join(added)}.")
    if removed := sorted(old_skills - new_skills):
        found.append(f"Skills removed: {', '.join(removed)}.")
    if before.security != new.security:
        found.append(f"Sign-in schemes are now: {', '.join(new.security) or 'none'}.")
    if signed_before != after.signed:
        found.append(f"The signature is now {after.signed} (was {signed_before or 'unknown'}).")
    if not found:
        found.append("Details outside the summary changed.")
    return found


def check_endpoint(preview: CardPreview, allow_other_host: bool) -> str:
    """The endpoint Orin would call; refuses one it couldn't, or one on another host than the
    card without the owner's yes."""
    endpoint = preview.summary.endpoint
    if endpoint is None:
        raise CardError("the card names no endpoint Orin can call (JSON-RPC or HTTP+JSON)")
    if urlparse(endpoint).scheme != "https":
        raise CardError("the card's endpoint isn't HTTPS")
    endpoint_host = urlparse(endpoint).hostname
    card_host = urlparse(preview.url).hostname
    if endpoint_host != card_host and not allow_other_host:
        raise CardError(
            f"the endpoint is on {endpoint_host}, not {card_host}, where the card is; confirm "
            "that you trust both to go on"
        )
    return endpoint


async def add_agent(
    store: Store,
    preview: CardPreview,
    agent_id: str,
    name: str,
    strengths: list[str],
    allow_other_host: bool = False,
) -> Agent:
    """An outside agent from a card the owner reviewed, with the strengths they picked.

    It gets no token: Orin calls it and it never connects, so its stored hash matches none.
    """
    check_endpoint(preview, allow_other_host)
    if any(a.card_url == preview.url and a.revoked_at is None for a in await store.list_agents()):
        raise DuplicateCard("an agent with this card is already added")
    return await store.create_agent(
        agent_id,
        name,
        f"a2a:{secrets.token_hex(32)}",
        [READ_SCOPE, WRITE_SCOPE],
        strengths,
        kind=A2A_AGENT,
        card=preview.record(),
    )

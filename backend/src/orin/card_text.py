"""Agent Cards, as the API returns them, in words for a terminal. Kept apart from
`orin.agent_cards` so the CLI doesn't load the A2A SDK to print one."""

from dataclasses import dataclass
from typing import Any


def strength_choices(card: dict[str, Any]) -> list[str]:
    """What the owner can pick strengths from: each skill's name, then its tags, once each."""
    picks = [skill["name"] for skill in card["skills"]]
    picks += [tag for skill in card["skills"] for tag in skill["tags"]]
    return [pick for pick in dict.fromkeys(picks) if pick.strip()]


def preview_lines(card: dict[str, Any]) -> list[str]:
    """A card (as the API returns it) as plain lines for a terminal. Its text is the
    publisher's, so it is shown as written and never followed."""
    signed = {
        "valid": "signed, and the signature checks out",
        "invalid": f"badly signed: {card.get('signature_note') or 'no signature matches'}",
        "unsigned": "not signed",
    }[card["signed"]]
    lines = [
        f"Card: {card['url']}",
        f"Name: {card['name'] or '(none)'}  Version: {card['version'] or '(none)'}",
        f"By: {card['provider'] or '(not given)'}",
        f"Endpoint: {card['endpoint'] or '(none Orin can call)'}",
        f"Signature: {signed}",
        f"Sign-in: {', '.join(card['security']) or 'none'}",
        f"Description: {card['description'] or '(none)'}",
        "Skills:",
        *(f"  - {s['name']}: {', '.join(s['tags']) or 'no tags'}" for s in card["skills"]),
    ]
    lines += [f"Warning: {warning}" for warning in card["warnings"]]
    return lines


@dataclass(frozen=True)
class CredentialScheme:
    """How Orin sends the credential an agent's card asks for: as a bearer token in the
    Authorization header, or as an API key in the header the card names."""

    name: str
    kind: str  # "bearer" or "header"
    header: str


class UnsupportedSignIn(ValueError):
    """The card only accepts sign-ins Orin can't do (OAuth, OpenID Connect, mutual TLS...)."""


def _field(raw: dict[str, Any], camel: str, snake: str) -> Any:
    return raw.get(camel, raw.get(snake))


def _supported(name: str, scheme: dict[str, Any]) -> CredentialScheme | None:
    http = _field(scheme, "httpAuthSecurityScheme", "http_auth_security_scheme")
    if isinstance(http, dict) and str(http.get("scheme", "")).lower() == "bearer":
        return CredentialScheme(name, "bearer", "Authorization")
    key = _field(scheme, "apiKeySecurityScheme", "api_key_security_scheme")
    if isinstance(key, dict) and str(key.get("location", "")).lower() == "header":
        header = str(key.get("name", "")).strip()
        if header and header.isascii() and header.replace("-", "").isalnum():
            return CredentialScheme(name, "header", header)
    return None


def credential_scheme(card: dict[str, Any]) -> CredentialScheme | None:
    """The credential Orin sends the agent: None when its card asks for none. Raises
    UnsupportedSignIn when every sign-in the card accepts is one Orin can't do."""
    requirements = _field(card, "securityRequirements", "security_requirements") or []
    schemes = _field(card, "securitySchemes", "security_schemes") or {}
    if not requirements:
        return None
    for requirement in requirements:
        named = list((requirement or {}).get("schemes", {}))
        if not named:
            return None  # an empty requirement: no sign-in needed
        if len(named) == 1 and isinstance(schemes.get(named[0]), dict):
            found = _supported(named[0], schemes[named[0]])
            if found is not None:
                return found
    raise UnsupportedSignIn(
        "its card only accepts sign-ins Orin can't do yet (such as OAuth, OpenID Connect or"
        " mutual TLS)"
    )

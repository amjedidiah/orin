"""Agent Cards, as the API returns them, in words for a terminal. Kept apart from
`orin.agent_cards` so the CLI doesn't load the A2A SDK to print one."""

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

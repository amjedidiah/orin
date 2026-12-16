"""What never leaves Orin: secrets are redacted from everything sent to a model or handed to an
agent, and health facts stay home unless the owner shares them one by one."""

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

MARKER = "[redacted: {}]"
HEALTH = "health"
CATEGORIES = (HEALTH,)
# Stored when the owner says a fact isn't health, so a later edit doesn't tag it again.
# The API shows it as no category.
NOT_SENSITIVE = "none"


def _luhn(digits: str) -> bool:
    total = 0
    for position, char in enumerate(reversed(digits)):
        value = int(char)
        if position % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


@dataclass(frozen=True)
class Rule:
    name: str
    pattern: re.Pattern[str]
    # The group that holds the secret; the rest of the match (a label like "password:") stays.
    group: int = 0
    check: Callable[[str], bool] | None = None


# A value already replaced by a marker isn't a password ("token is [redacted: token]").
_NOT_MARKED = r"(?!\[redacted)"
# Not after a letter or digit, so env-style names like DB_PASSWORD or GITHUB_TOKEN count too.
_LABEL = (
    r"(?i)(?<![A-Za-z0-9])"
    r"(?:password|passwd|passphrase|passcode|pwd|pin|secret|api[ _-]?key|token)\b"
)

# Known secret shapes. Order matters: longer, more specific shapes go first so a private key is
# one redaction, not several.
SECRET_RULES = (
    Rule(
        "private key",
        # Without its END line, up to a quote or the end, so JSON around it stays intact.
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[^\"]*?"
            r"(?:-----END [A-Z ]*PRIVATE KEY-----|(?=\")|$)"
        ),
    ),
    Rule("orin token", re.compile(r"\borin_[A-Za-z0-9_-]{20,}")),
    Rule("api key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    Rule("api key", re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    Rule("api key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    Rule("access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    Rule("token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})")),
    Rule("token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    Rule("token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    Rule("token", re.compile(r"(?i)\bbearer\s+([A-Za-z0-9._~+/=-]{16,})"), group=1),
    # "password: x" and "password=x" are always a secret; "the password is x" only when x
    # looks like one, so "the secret is out" stays as written.
    # A quote may close the label ("password": "x"), and quotes may be escaped with a
    # backslash, as in text that was already written out as JSON.
    Rule(
        "password",
        re.compile(
            _LABEL + r"(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?" + _NOT_MARKED + r"([^\s\"'\\]{4,})"
        ),
        group=1,
    ),
    Rule(
        "password",
        re.compile(_LABEL + r"\s+is\s+[\"']?" + _NOT_MARKED + r"([^\s\"']{4,})"),
        group=1,
        check=lambda found: len(found) >= 12 or bool(re.search(r"[\d\W_]", found)),
    ),
    Rule(
        "card number",
        re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])"),
        check=lambda found: _luhn(re.sub(r"\D", "", found)),
    ),
)


@dataclass
class Redactor:
    """Replaces secrets with a marker such as `[redacted: api key]` and counts them."""

    extra: Iterable[str] = ()
    rules: tuple[Rule, ...] = field(init=False)

    def __post_init__(self) -> None:
        custom = tuple(Rule("custom", re.compile(pattern)) for pattern in self.extra)
        self.rules = SECRET_RULES + custom

    def redact(self, text: str) -> tuple[str, int]:
        count = 0
        for rule in self.rules:

            def replace(match: re.Match[str], rule: Rule = rule) -> str:
                nonlocal count
                secret = match.group(rule.group)
                if not secret or (rule.check and not rule.check(secret)):
                    return match.group(0)
                count += 1
                start, end = match.span(rule.group)
                whole = match.group(0)
                offset = match.start()
                return whole[: start - offset] + MARKER.format(rule.name) + whole[end - offset :]

            text = rule.pattern.sub(replace, text)
        return text, count

    def text(self, text: str) -> str:
        return self.redact(text)[0]

    def json(self, text: str) -> tuple[str, int]:
        """Redact a JSON document string by string, so escaping can't hide a secret; text that
        isn't JSON is redacted as it is."""
        if not text:
            return text, 0
        try:
            data = json.loads(text)
        except ValueError:
            return self.redact(text)
        clean, count = self.scrub(data)
        return json.dumps(clean, ensure_ascii=False), count

    def scrub(self, value: Any) -> tuple[Any, int]:
        """Redact every string inside JSON-like data (keys included), returning the copy and
        how many secrets it held."""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            total = 0
            out: dict[Any, Any] = {}
            for key, item in value.items():
                clean_key, found_in_key = self.scrub(key) if isinstance(key, str) else (key, 0)
                clean, found = self.scrub(item)
                out[clean_key] = clean
                total += found_in_key + found
            return out, total
        if isinstance(value, list | tuple):
            total = 0
            items = []
            for item in value:
                clean, found = self.scrub(item)
                items.append(clean)
                total += found
            return items, total
        return value, 0


# Words that mark a remembered fact as about the owner's health. Kept narrow, since a tagged
# fact is withheld from every model and agent until the owner shares it.
_HEALTH = re.compile(
    r"(?i)\b(?:diagnos\w*|medication\w*|medicine\w*|prescri\w*|dosage|allerg\w*|symptom\w*"
    r"|\w*therap\w*|physio\w*|psychiatr\w*|doctor\w*|physician|clinic|hospital\w*|surger\w*|pregnan\w*"
    r"|blood pressure|blood sugar|diabet\w*|asthma|cancer|chemo\w*|depress\w*|anxiety"
    r"|adhd|insulin|vaccin\w*|illness|disease|injur\w*)\b"
)


def health_category(text: str) -> str | None:
    """`health` when the text reads as a health fact, else None."""
    return HEALTH if _HEALTH.search(text) else None


def withheld(category: str | None, shared: bool) -> bool:
    """Whether a fact stays out of what models and agents see."""
    return category == HEALTH and not shared

"""Guardrails for agents Orin hands work to: what a role allows, checks of what an agent did
against it, and the agent-side settings that enforce it on the agent's own machine.

Orin never runs an agent's shell or writes its files, so it can't block a command itself. It
checks what the agent reports (planned and finished commands and files) against the role's
allowlists and flags anything outside them, and it prints settings for Claude Code and Codex
that make the agent refuse those actions in the first place. See docs/guardrails.md.

Patterns follow Claude Code's rules, so one allowlist reads the same on both sides:
- a command pattern is the whole command, with `*` matching anything (`npm run *`; a trailing
  ` *` also matches the bare command);
- a path pattern is gitignore-style and relative to the repository: `*` stays within one folder,
  `**` crosses folders, a name with no `/` matches at any depth, and a folder matches the files
  under it.
"""

import json
import re
import shlex
from typing import Any

from orin.roles import Role

# Operators that join commands in one shell line (the ones Claude Code splits on); each part
# is checked on its own. A `&` in a redirect such as `2>&1` or `&>` doesn't join commands.
COMMAND_SPLIT = re.compile(r"&&|\|\||\|&|;|\||(?<![<>])&(?!>)|\n")
# Shell features that run a command Orin can't see, so no allowlist can vouch for them.
HIDDEN_COMMANDS = ("$(", "`", "<(", ">(")
# Enough to show what went wrong without filling the board with one bad run.
MAX_BREACHES = 50


def _command_pattern(pattern: str) -> re.Pattern[str]:
    pattern = " ".join(pattern.split())
    tail = ""
    if pattern.endswith(" *"):
        pattern, tail = pattern[:-2], "(?: .*)?"
    return re.compile("^" + ".*".join(re.escape(part) for part in pattern.split("*")) + tail + "$")


def command_allowed(command: str, patterns: list[str]) -> bool:
    """Whether every command in this shell line matches one of `patterns`. A pattern that joins
    commands (as a plan's `npm test && npm run lint` does) counts as each of them."""
    if any(marker in command for marker in HIDDEN_COMMANDS):
        return False
    compiled = [
        _command_pattern(part)
        for pattern in patterns
        for part in COMMAND_SPLIT.split(pattern)
        if part.strip()
    ]
    parts = [" ".join(part.split()) for part in COMMAND_SPLIT.split(command)]
    parts = [part for part in parts if part]
    return bool(parts) and all(any(rx.match(part) for rx in compiled) for part in parts)


def _normal_path(path: str) -> str | None:
    """The path relative to the repository, or None when it points outside it."""
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    if not path or path.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", path):
        return None
    if ".." in path.split("/"):
        return None
    return path.rstrip("/")


def repo_pattern(pattern: str) -> str:
    """A path pattern without the leading `./` or `/`: both mean the repository root here."""
    pattern = pattern.strip().replace("\\", "/")
    while pattern.startswith(("./", "/")):
        pattern = pattern[1:] if pattern.startswith("/") else pattern[2:]
    return pattern.rstrip("/")


def _path_pattern(pattern: str) -> re.Pattern[str]:
    # A leading / or ./ anchors at the root, as does any / inside the pattern.
    anchored = pattern.strip().startswith(("/", "./"))
    pattern = repo_pattern(pattern)
    anchored = anchored or "/" in pattern
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    # A bare name matches at any depth; a match on a folder covers what's under it.
    anywhere = "" if anchored else "(?:.*/)?"
    return re.compile("^" + anywhere + "".join(out) + "(?:/.*)?$")


def path_allowed(path: str, patterns: list[str]) -> bool:
    """Whether `path` is inside the repository and matches one of `patterns`."""
    normal = _normal_path(path)
    return normal is not None and any(_path_pattern(p).match(normal) for p in patterns)


def breaches(
    limits: dict[str, Any],
    commands: list[str],
    files: list[str],
    plan: dict[str, Any] | None = None,
) -> list[str]:
    """What in `commands` and `files` falls outside the role's allowlists, or outside an
    approved `plan` (its files and commands, read as patterns)."""
    found: list[str] = []
    allowed_commands = limits.get("allowed_commands")
    allowed_paths = limits.get("allowed_paths")
    for command in commands:
        if allowed_commands is not None and not command_allowed(command, allowed_commands):
            found.append(f"ran `{command}`, which the role's allowed commands don't cover")
        elif plan is not None and not command_allowed(command, plan.get("commands", [])):
            found.append(f"ran `{command}`, which wasn't in the approved plan")
    for path in files:
        if allowed_paths is not None and not path_allowed(path, allowed_paths):
            found.append(f"changed {path}, outside the role's allowed paths")
        elif plan is not None and not path_allowed(path, plan.get("files", [])):
            found.append(f"changed {path}, which wasn't in the approved plan")
    if len(found) > MAX_BREACHES:
        found = [*found[:MAX_BREACHES], f"and {len(found) - MAX_BREACHES} more"]
    return found


def claude_settings(role: Role) -> dict[str, Any]:
    """Claude Code project settings (`.claude/settings.json`) that enforce the role.

    With an allowlist, the session runs in `dontAsk` mode: anything not allowed is refused
    instead of waiting on a prompt nobody will answer. A list left unset allows that whole
    tool, matching Orin, where no list means no limit.
    """
    allow = ["mcp__orin"]
    if role.allowed_commands is None:
        if role.allowed_paths is not None:
            allow.append("Bash")
    else:
        allow += [f"Bash({command})" for command in role.allowed_commands]
    if role.allowed_paths is None:
        if role.allowed_commands is not None:
            allow.append("Edit")
    else:
        # A leading / anchors at the project root, where this settings file lives.
        allow += [f"Edit(/{repo_pattern(path)})" for path in role.allowed_paths]
    limited = role.allowed_commands is not None or role.allowed_paths is not None
    return {
        "permissions": {
            "allow": allow,
            "defaultMode": "dontAsk" if limited else "default",
            "disableBypassPermissionsMode": "disable",
        }
    }


def codex_config(role: Role) -> str:
    """A Codex profile (`config.toml` keys) for the role: writes stay in the workspace, or
    nowhere when the role may change no files."""
    sandbox = "read-only" if role.allowed_paths == [] else "workspace-write"
    lines = [
        f"# Orin role: {role.name}",
        f"sandbox_mode = {json.dumps(sandbox)}",
        '# Ask before leaving the sandbox; "never" for an unattended run, where the',
        "# sandbox refuses instead of asking.",
        'approval_policy = "on-request"',
    ]
    if role.allowed_paths:
        lines += [
            "# The sandbox can't narrow writes below the workspace. Orin flags any file",
            f"# outside these on the board: {', '.join(role.allowed_paths)}",
        ]
    return "\n".join(lines) + "\n"


def codex_rules(role: Role) -> str:
    """Codex command rules (a `.rules` file) that let the role's commands run without asking.

    Codex rules match fixed leading words, so `npm test` also allows `npm test --watch`, and a
    pattern with `*` before its end can't be written as one; those are left as comments.
    """
    lines = [f"# Orin role: {role.name}. Commands this role may run without asking."]
    if role.allowed_commands is None:
        lines.append("# The role sets no command allowlist, so there are no rules to add.")
    for pattern in role.allowed_commands or []:
        prefix = " ".join(pattern.split())
        if prefix.endswith(" *"):
            prefix = prefix[:-2]
        try:
            words = shlex.split(prefix)
        except ValueError:
            words = []
        if not words or any("*" in word for word in words):
            lines.append(f"# Not a fixed prefix, so Orin checks it after the run: {pattern}")
            continue
        lines.append(
            "prefix_rule(\n"
            f"    pattern = {json.dumps(words)},\n"
            '    decision = "allow",\n'
            f"    justification = {json.dumps(f'Allowed for the Orin {role.name} role')},\n"
            ")"
        )
    return "\n".join(lines) + "\n"

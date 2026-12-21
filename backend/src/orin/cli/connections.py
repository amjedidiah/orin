"""Agents this machine connected to Orin: ids and settings in a file, tokens in the keychain.

The file (`agents.json` beside the CLI config) never holds a token. Each agent's token goes in
the OS keychain through `keyring` (macOS Keychain, Windows Credential Locker, the Secret
Service on Linux). Where no keychain is available, connecting refuses rather than write the
token to disk.
"""

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

import keyring
import keyring.errors

from orin.cli import config as config_file
from orin.cli.client import OrinError

SERVICE = "orin-agent"


@dataclass(frozen=True)
class Connection:
    kind: str  # claude or codex
    agent_id: str
    name: str
    url: str  # the Orin it is connected to
    role: str | None = None
    workdir: str | None = None  # where the runner runs it; the current directory if unset


def path() -> Path:
    return config_file.config_path().parent / "agents.json"


def load() -> dict[str, Connection]:
    file = path()
    if not file.exists():
        return {}
    data = json.loads(file.read_text())
    return {kind: Connection(**fields) for kind, fields in data.items()}


def save(connections: dict[str, Connection]) -> None:
    file = path()
    file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        json.dump({kind: asdict(c) for kind, c in connections.items()}, out, indent=2)
        out.write("\n")


def keep_token(agent_id: str, token: str) -> None:
    try:
        keyring.set_password(SERVICE, agent_id, token)
    except keyring.errors.KeyringError as error:
        raise OrinError(
            "No OS keychain is available, so Orin won't keep the agent's token. "
            f"({error.__class__.__name__}) On Linux, install and unlock a Secret Service "
            "keyring such as GNOME Keyring."
        ) from error


def token(agent_id: str) -> str:
    try:
        found = keyring.get_password(SERVICE, agent_id)
    except keyring.errors.KeyringError as error:
        raise OrinError(f"Can't read the keychain ({error.__class__.__name__}).") from error
    if not found:
        raise OrinError(
            f"No token in the keychain for {agent_id}. Run `orin agents scan` to connect again."
        )
    return found


def forget_token(agent_id: str) -> None:
    try:
        keyring.delete_password(SERVICE, agent_id)
    except keyring.errors.PasswordDeleteError:
        pass  # already gone
    except keyring.errors.KeyringError as error:
        raise OrinError(f"Can't reach the keychain ({error.__class__.__name__}).") from error

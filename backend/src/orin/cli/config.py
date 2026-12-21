"""Where the CLI finds Orin: environment variables first, then the file `orin login` writes."""

import json
import os
import tempfile
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import typer

KEYS = ("url", "token", "local_model_url", "local_model")
ENV = {
    "url": "ORIN_URL",
    "token": "ORIN_TOKEN",
    "local_model_url": "ORIN_LOCAL_MODEL_URL",
    "local_model": "ORIN_LOCAL_MODEL",
}


@dataclass(frozen=True)
class Config:
    url: str | None = None
    token: str | None = None
    # An OpenAI-compatible server on this machine, such as Ollama at http://localhost:11434/v1.
    local_model_url: str | None = None
    local_model: str | None = None
    # Folders `orin vault sync` may read, and the owner's own patterns it must skip.
    vault_allow: tuple[str, ...] = field(default=())
    vault_deny: tuple[str, ...] = field(default=())
    # This install's vault id, made on its first sync. Orin keeps each synced folder name for
    # the install that first synced it, so two installs with a `notes` folder stay apart.
    vault_id: str | None = None

    @property
    def has_local_model(self) -> bool:
        return bool(self.local_model_url and self.local_model)


def config_path() -> Path:
    override = os.environ.get("ORIN_CONFIG")
    if override:
        return Path(override)
    return Path(typer.get_app_dir("orin")) / "config.toml"


def _refuse(path: Path, problem: str) -> typer.Exit:
    """Say what's wrong with the config file and stop the command, before anything is read."""
    typer.echo(f"{path}: {problem}", err=True)
    return typer.Exit(1)


def _strings(path: Path, vault: dict[str, Any], key: str) -> tuple[str, ...]:
    """A [vault] list, refused unless it's an array of strings: a bare string would otherwise
    be read one character at a time."""
    value = vault.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _refuse(path, f'[vault] {key} must be a list of strings, like ["~/notes"].')
    return tuple(value)


def read_file(path: Path) -> Config:
    if not path.exists():
        return Config()
    data = tomllib.loads(path.read_text())
    vault = data.get("vault", {})
    if not isinstance(vault, dict):
        raise _refuse(path, "vault must be a [vault] table.")
    return Config(
        **{key: str(data[key]) for key in KEYS if data.get(key)},
        vault_allow=_strings(path, vault, "allow"),
        vault_deny=_strings(path, vault, "deny"),
        vault_id=str(vault["id"]) if vault.get("id") else None,
    )


def load() -> Config:
    config = read_file(config_path())
    from_env = {key: os.environ[name] for key, name in ENV.items() if os.environ.get(name)}
    if "url" in from_env and from_env["url"].rstrip("/") != (config.url or "").rstrip("/"):
        # The saved token belongs to the saved URL; never send it to another endpoint.
        config = replace(config, token=None)
    return replace(config, **from_env)


def _quoted(value: str) -> str:
    # A JSON string is a valid TOML basic string once DEL, which TOML forbids raw, is escaped.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def save(config: Config, path: Path | None = None) -> Path:
    """Write the config readable by this user only, since it can hold a token."""
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{key} = {_quoted(value)}" for key in KEYS if (value := getattr(config, key))]
    if config.vault_allow or config.vault_deny or config.vault_id:
        lines += [
            "",
            "[vault]",
            f"allow = [{', '.join(_quoted(p) for p in config.vault_allow)}]",
            f"deny = [{', '.join(_quoted(p) for p in config.vault_deny)}]",
        ]
        if config.vault_id:
            lines.append(f"id = {_quoted(config.vault_id)}")
    # A private temporary file swapped in whole, so the token never passes through an old,
    # possibly readable inode and a failed write leaves the previous config intact.
    file = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write("\n".join(lines) + "\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path

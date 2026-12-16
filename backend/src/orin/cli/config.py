"""Where the CLI finds Orin: environment variables first, then the file `orin login` writes."""

import os
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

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

    @property
    def has_local_model(self) -> bool:
        return bool(self.local_model_url and self.local_model)


def config_path() -> Path:
    override = os.environ.get("ORIN_CONFIG")
    if override:
        return Path(override)
    return Path(typer.get_app_dir("orin")) / "config.toml"


def read_file(path: Path) -> Config:
    if not path.exists():
        return Config()
    data = tomllib.loads(path.read_text())
    return Config(**{key: str(data[key]) for key in KEYS if data.get(key)})


def load() -> Config:
    config = read_file(config_path())
    from_env = {key: os.environ[name] for key, name in ENV.items() if os.environ.get(name)}
    return replace(config, **from_env)


def _quoted(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def save(config: Config, path: Path | None = None) -> Path:
    """Write the config readable by this user only, since it can hold a token."""
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{key} = {_quoted(value)}" for key in KEYS if (value := getattr(config, key))]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write("\n".join(lines) + "\n")
    path.chmod(0o600)
    return path

"""Find the agents and local models already installed on this machine.

Only official, documented ways in: the agent's own command on PATH, its own sign-in check, and
Ollama's local API. Nothing is connected or run here; `orin agents scan` asks first.
"""

import shutil
import subprocess
from dataclasses import dataclass

import httpx

# Agents the runner can drive, with their official non-interactive mode and sign-in check.
# Claude Code: `claude auth status` exits 0 when signed in, 1 when not.
# Codex: `codex login status` exits 0 when signed in.
AGENTS: dict[str, tuple[str, str, list[str], str]] = {
    "claude": ("Claude Code", "claude", ["auth", "status"], "claude auth login"),
    "codex": ("Codex", "codex", ["login", "status"], "codex login"),
}
# Found and named, but not run: Grok Build has a headless mode, but no documented sign-in
# check or output schema yet. Grok is usable today as a model through BYOK (see the README).
SEEN_ONLY: dict[str, tuple[str, str]] = {"grok": ("Grok Build", "grok")}
OLLAMA_URL = "http://127.0.0.1:11434"
CHECK_SECONDS = 15


@dataclass(frozen=True)
class FoundAgent:
    kind: str
    name: str
    path: str
    signed_in: bool | None  # None: no way to check
    runnable: bool
    note: str = ""


@dataclass(frozen=True)
class FoundModels:
    url: str  # OpenAI-compatible base URL, for the CLI's offline fallback
    models: list[str]


def _signed_in(path: str, args: list[str], login: str) -> tuple[bool, str]:
    try:
        # The check's output can name the account; it is never printed or kept.
        result = subprocess.run(
            [path, *args], capture_output=True, text=True, timeout=CHECK_SECONDS, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"its sign-in check failed ({error.__class__.__name__})"
    if result.returncode == 0:
        return True, ""
    return False, f"not signed in: run `{login}`"


def find_agents() -> list[FoundAgent]:
    found: list[FoundAgent] = []
    for kind, (name, command, check, login) in AGENTS.items():
        path = shutil.which(command)
        if path is None:
            continue
        signed_in, note = _signed_in(path, check, login)
        found.append(FoundAgent(kind, name, path, signed_in, runnable=True, note=note))
    for kind, (name, command) in SEEN_ONLY.items():
        path = shutil.which(command)
        if path is not None:
            note = "found; Orin can't run it yet, but can use Grok as a model (see the README)"
            found.append(FoundAgent(kind, name, path, None, runnable=False, note=note))
    return found


def find_local_models(
    base: str = OLLAMA_URL, transport: httpx.BaseTransport | None = None
) -> FoundModels | None:
    """Models an Ollama server on this machine has pulled, or None when none answers."""
    try:
        with httpx.Client(timeout=3.0, transport=transport) as http:
            response = http.get(f"{base}/api/tags")
            response.raise_for_status()
            names = [str(m["name"]) for m in response.json().get("models", []) if m.get("name")]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return FoundModels(url=f"{base}/v1", models=names) if names else None

"""A small HTTP client for Orin's API, with errors a person can act on."""

import json
from collections.abc import Iterator
from typing import Any

import httpx

from orin.cli.config import Config

TIMEOUT = httpx.Timeout(10.0, read=120.0)


class OrinError(Exception):
    """Something the person can fix; the message says what."""


class AuthenticationError(OrinError):
    """The server requires a valid owner credential."""


REMOVE_BATCH = 1000


class Unreachable(OrinError):
    """The server didn't answer at all, so a local model may stand in."""


class OrinClient:
    def __init__(self, config: Config, transport: httpx.BaseTransport | None = None) -> None:
        if not config.url:
            raise OrinError("No Orin URL. Set ORIN_URL or run `orin login`.")
        headers = {"Authorization": f"Bearer {config.token}"} if config.token else {}
        self.url = config.url.rstrip("/")
        self.has_token = bool(config.token)
        self.http = httpx.Client(
            base_url=self.url, headers=headers, timeout=TIMEOUT, transport=transport
        )

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> "OrinClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _check(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        if response.status_code == 401 and not self.has_token:
            raise AuthenticationError(
                "This Orin instance needs an owner token. Make one with "
                "`scripts/owner_token.py add`, then run `orin login` or set ORIN_TOKEN."
            )
        if response.status_code == 401:
            raise AuthenticationError(
                "Orin refused the token. Make one with `scripts/owner_token.py add`, "
                "then run `orin login` or set ORIN_TOKEN."
            )
        if response.status_code == 403:
            raise OrinError("This Orin instance doesn't allow that (it may be the public demo).")
        if response.status_code == 429:
            raise OrinError("Orin is rate limiting this client. Try again in a little while.")
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        if isinstance(detail, list):
            detail = "; ".join(str(item.get("msg", item)) for item in detail)
        raise OrinError(f"Orin answered {response.status_code}: {detail or response.text[:200]}")

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self.http.request(method, path, **kwargs)
        except httpx.TransportError as error:
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        self._check(response)
        return response.json()

    def chat(self, message: str) -> Iterator[dict[str, Any]]:
        """Orin's server-sent events for one call, as they arrive."""
        try:
            with self.http.stream("POST", "/api/chat", json={"message": message}) as response:
                if response.status_code >= 400:
                    response.read()
                    self._check(response)
                for line in response.iter_lines():
                    if line.startswith("data: "):
                        yield json.loads(line.removeprefix("data: "))
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            # Nothing was answered yet, so a local model can still step in.
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        except httpx.TransportError as error:
            raise OrinError(f"The connection to Orin broke off ({error}).") from error

    def create_handoff(self, task: str, agent_id: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {"task": task, "reason": "handed off from the orin cli"}
        if agent_id:
            body["agent_id"] = agent_id
        return self._request("POST", "/api/handoffs", json=body)

    def handoff(self, handoff_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/handoffs/{handoff_id}")

    def handoffs(self, statuses: list[str]) -> list[dict[str, Any]]:
        return self._request("GET", "/api/handoffs", params=[("status", s) for s in statuses])

    def agents(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/agents")

    def create_agent(self, name: str, role: str | None) -> dict[str, Any]:
        """Connect an agent. The answer holds its token, shown this once."""
        return self._request("POST", "/api/agents", json={"name": name, "role": role})

    def revoke_agent(self, agent_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/agents/{agent_id}")

    def memory(self) -> dict[str, Any]:
        """The profile and every fact, following the pages until the last one."""
        memory = self._request("GET", "/api/memory")
        facts = list(memory["facts"])
        while memory.get("next"):
            memory = self._request("GET", "/api/memory", params={"after": memory["next"]})
            facts += memory["facts"]
        return {"profile": memory["profile"], "facts": facts}

    def vault_files(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/vault")["files"]

    def put_vault_file(self, path: str, sha256: str, text: str) -> None:
        body = {"path": path, "sha256": sha256, "text": text}
        try:
            response = self.http.put("/api/vault/files", json=body)
        except httpx.TransportError as error:
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        self._check(response)

    def remove_vault_files(self, paths: list[str]) -> int:
        removed = 0
        for start in range(0, len(paths), REMOVE_BATCH):  # the API takes 1,000 at a time
            batch = paths[start : start + REMOVE_BATCH]
            removed += self._request("POST", "/api/vault/remove", json={"paths": batch})["removed"]
        return removed

    def remember(self, text: str, kind: str) -> dict[str, Any]:
        return self._request("POST", "/api/memory/facts", json={"text": text, "kind": kind})

    def forget(self, fact_id: str) -> None:
        try:
            response = self.http.delete(f"/api/memory/facts/{fact_id}")
        except httpx.TransportError as error:
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        if response.status_code == 404:
            raise OrinError(f"No fact with id {fact_id}. `orin memory list` shows the ids.")
        self._check(response)

    def reminders(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/reminders")

    def add_reminder(self, text: str, at: str) -> dict[str, Any]:
        return self._request("POST", "/api/reminders", json={"text": text, "at": at})

    def snooze_reminder(self, reminder_id: str, until: str) -> dict[str, Any]:
        return self._request("PATCH", f"/api/reminders/{reminder_id}", json={"until": until})

    def delete_reminder(self, reminder_id: str) -> None:
        try:
            response = self.http.delete(f"/api/reminders/{reminder_id}")
        except httpx.TransportError as error:
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        if response.status_code == 404:
            raise OrinError(f"No reminder with id {reminder_id}. `orin reminders` shows the ids.")
        self._check(response)

    def replace_profile(self, profile: dict[str, str]) -> dict[str, Any]:
        return self._request("PUT", "/api/memory/profile", json={"profile": profile})

    def check_access(self) -> None:
        """Raise unless this URL and token can read the owner's data."""
        self._request("GET", "/api/history", params={"limit": 1})

    def pair_cli(self, key: str, name: str) -> str:
        try:
            response = self.http.post("/api/cli/token", json={"token": key, "name": name})
        except httpx.TransportError as error:
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        if response.status_code == 401:
            raise OrinError("Orin refused the board key. Run `orin setup` to try again.")
        self._check(response)
        if response.status_code != 201:
            raise OrinError("Orin returned an unexpected response while pairing the CLI.")
        return response.json()["token"]


def local_answer(
    config: Config, prompt: str, transport: httpx.BaseTransport | None = None
) -> Iterator[str]:
    """Stream an answer from the configured local model (OpenAI-compatible chat API)."""
    assert config.local_model_url and config.local_model
    body = {
        "model": config.local_model,
        "stream": True,
        "messages": [{"role": "user", "content": prompt}],
    }
    url = config.local_model_url.rstrip("/") + "/chat/completions"
    try:
        with (
            httpx.Client(timeout=TIMEOUT, transport=transport) as http,
            http.stream("POST", url, json=body) as response,
        ):
            if response.status_code >= 400:
                response.read()
                raise OrinError(
                    f"The local model at {config.local_model_url} answered "
                    f"{response.status_code}: {response.text[:200]}"
                )
            for line in response.iter_lines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                choices = json.loads(line.removeprefix("data: ")).get("choices") or []
                text = (choices[0].get("delta") or {}).get("content") if choices else None
                if text:
                    yield text
    except httpx.TransportError as error:
        raise OrinError(
            f"Can't reach the local model at {config.local_model_url} either ({error})."
        ) from error

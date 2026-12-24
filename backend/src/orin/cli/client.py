"""A small HTTP client for Orin's API, with errors a person can act on."""

import json
from collections.abc import Iterator
from typing import Any

import httpx

from orin.cli.config import Config

TIMEOUT = httpx.Timeout(10.0, read=120.0)

DEMO_HINT = "This Orin instance doesn't allow that (it may be the public demo)."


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
        if response.is_success:
            return
        if response.is_redirect:
            raise OrinError(
                f"Orin returned a redirect ({response.status_code}). "
                "Check ORIN_URL and whether the deployment requires separate access."
            )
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
            raise OrinError(DEMO_HINT)
        if response.status_code == 429:
            raise OrinError("Orin is rate limiting this client. Try again in a little while.")
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        # The public demo hides the owner's agents and handoffs behind a bare 404.
        path = response.request.url.path
        if (
            response.status_code == 404
            and detail == "not found"
            and path.startswith(("/api/agents", "/api/handoffs"))
        ):
            raise OrinError(DEMO_HINT)
        if isinstance(detail, list):
            detail = "; ".join(str(item.get("msg", item)) for item in detail)
        raise OrinError(f"Orin answered {response.status_code}: {detail or response.text[:200]}")

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self.http.request(method, path, **kwargs)
        except httpx.TransportError as error:
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        self._check(response)
        try:
            return response.json()
        except ValueError as error:
            raise OrinError("Orin did not return JSON. Check ORIN_URL.") from error

    def _send(self, method: str, path: str, **kwargs: Any) -> None:
        """A request whose answer has no body (204)."""
        try:
            response = self.http.request(method, path, **kwargs)
        except httpx.TransportError as error:
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        self._check(response)

    def chat(self, message: str) -> Iterator[dict[str, Any]]:
        """Orin's server-sent events for one call, as they arrive."""
        try:
            with self.http.stream("POST", "/api/chat", json={"message": message}) as response:
                if not response.is_success:
                    response.read()
                    self._check(response)
                for line in response.iter_lines():
                    if data := _sse_data(line):
                        event = json.loads(data)
                        yield event
                        if event["type"] == "done":
                            return
                raise OrinError("Orin closed the response before the answer finished.")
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

    def rate_handoff(self, handoff_id: str, rating: str, note: str | None) -> dict[str, Any]:
        """The owner's good or poor for an agent's finished work."""
        body: dict[str, Any] = {"action": "rate", "rating": rating}
        if note:
            body["note"] = note
        return self._request("PATCH", f"/api/handoffs/{handoff_id}", json=body)

    def agent_activity(self, agent_id: str, limit: int = 20) -> dict[str, Any]:
        return self._request("GET", f"/api/agents/{agent_id}/activity", params={"limit": limit})

    def answer_handoff(self, handoff_id: str, answer: str) -> dict[str, Any]:
        """Send the owner's answer to an outside agent's question."""
        body = {"action": "answer", "answer": answer}
        return self._request("PATCH", f"/api/handoffs/{handoff_id}", json=body)

    def handoffs(self, statuses: list[str]) -> list[dict[str, Any]]:
        return self._request("GET", "/api/handoffs", params=[("status", s) for s in statuses])

    def agents(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/agents")

    def create_agent(self, name: str, role: str | None) -> dict[str, Any]:
        """Connect an agent. The answer holds its token, shown this once."""
        return self._request("POST", "/api/agents", json={"name": name, "role": role})

    def preview_card(self, url: str) -> dict[str, Any]:
        """An outside agent's A2A Agent Card, read and checked by Orin; nothing is saved."""
        return self._request("POST", "/api/agents/cards/preview", json={"url": url})

    def add_card_agent(
        self, url: str, name: str, strengths: list[str], allow_other_host: bool
    ) -> dict[str, Any]:
        """Add an outside agent from its card, with the strengths the owner picked."""
        body = {
            "name": name,
            "card_url": url,
            "strengths": strengths,
            "allow_other_host": allow_other_host,
        }
        return self._request("POST", "/api/agents", json=body)

    def set_credential(self, agent_id: str, value: str) -> dict[str, Any]:
        """Keep the API key or token an outside agent's card asks for (never shown again)."""
        path = f"/api/agents/{agent_id}/credential"
        return self._request("PUT", path, json={"value": value})

    def clear_credential(self, agent_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/agents/{agent_id}/credential")

    def change_agent(self, agent_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """Change what the owner sets on an agent; fields left out stay as they are."""
        return self._request("PATCH", f"/api/agents/{agent_id}", json=changes)

    def held(self) -> dict[str, Any]:
        """Notes and conversations from outside agents waiting for the owner's review."""
        return self._request("GET", "/api/memory/held")

    def accept_held(self, kind: str, item_id: str) -> None:
        path = "facts" if kind == "fact" else "conversations"
        self._send("POST", f"/api/memory/{path}/{item_id}/accept")

    def reject_held(self, kind: str, item_id: str) -> None:
        """A note is deleted; a conversation stays in the owner's history, kept private."""
        if kind == "fact":
            self.forget(item_id)
        else:
            self._send("POST", f"/api/memory/conversations/{item_id}/reject")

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

    def claim_vault_root(self, name: str, owner: str, take_over: bool = False) -> bool:
        """Keep the vault folder `name` for this install. False when another install has it."""
        body = {"name": name, "owner": owner, "take_over": take_over}
        try:
            response = self.http.post("/api/vault/roots", json=body)
        except httpx.TransportError as error:
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        if response.status_code == 409:
            return False
        self._check(response)
        return True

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

    def cv(self) -> dict[str, Any]:
        return self._request("GET", "/api/cv")

    def save_cv(self, markdown: str) -> dict[str, Any]:
        return self._request("PUT", "/api/cv", json={"markdown": markdown})

    def applications(self) -> list[dict[str, Any]]:
        return self._request("GET", "/api/applications")

    def application(self, application_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/applications/{application_id}")

    def mark_application(self, application_id: str, status: str) -> dict[str, Any]:
        return self._request(
            "PATCH", f"/api/applications/{application_id}", json={"status": status}
        )

    def delete_application(self, application_id: str) -> None:
        try:
            response = self.http.delete(f"/api/applications/{application_id}")
        except httpx.TransportError as error:
            raise Unreachable(f"Can't reach Orin at {self.url} ({error}).") from error
        self._check(response)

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


def _sse_data(line: str) -> str | None:
    """The data field of one server-sent event line; the space after the colon is optional."""
    if not line.startswith("data:"):
        return None
    return line.removeprefix("data:").removeprefix(" ")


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
            if response.is_redirect:
                raise OrinError(
                    f"The local model returned a redirect ({response.status_code}). "
                    "Check ORIN_LOCAL_MODEL_URL."
                )
            if not response.is_success:
                response.read()
                raise OrinError(
                    f"The local model at {config.local_model_url} answered "
                    f"{response.status_code}: {response.text[:200]}"
                )
            for line in response.iter_lines():
                data = _sse_data(line)
                if not data:
                    continue
                if data == "[DONE]":
                    return
                try:
                    choices = json.loads(data).get("choices") or []
                except (ValueError, AttributeError) as error:
                    raise OrinError(
                        f"The local model at {config.local_model_url} did not stream a chat "
                        "completion. Check ORIN_LOCAL_MODEL_URL."
                    ) from error
                if choices:
                    choice = choices[0]
                    if text := (choice.get("delta") or {}).get("content"):
                        yield text
                    if choice.get("finish_reason"):
                        return
            raise OrinError("The local model closed the response before the answer finished.")
    except httpx.TransportError as error:
        raise OrinError(
            f"Can't reach the local model at {config.local_model_url} either ({error})."
        ) from error

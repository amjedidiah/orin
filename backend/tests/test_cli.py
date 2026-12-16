import json
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orin.cli import commands as cli
from orin.cli import config as config_file
from orin.cli.config import Config

runner = CliRunner()

TOKEN = "orin_owner_synthetic-token-for-tests"


def sse(*events: dict) -> str:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


CHAT_EVENTS = sse(
    {"type": "route", "reason": "a short question", "steps": []},
    {
        "type": "step_start",
        "index": 0,
        "target": "muse-spark",
        "name": "Muse Spark",
        "cost": "free",
        "served_by": "Meta Model API",
    },
    {"type": "token", "index": 0, "text": "Hello "},
    {"type": "token", "index": 0, "text": "there."},
    {"type": "done", "conversation_id": "c1", "number": 1},
)


class Stub:
    """A stand-in Orin server that records what it was sent."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.handoff_reads = 0
        self.refuse = False
        self.profile: dict[str, str] = {"name": "Sam Rivera"}
        self.facts: list[dict] = [
            {
                "id": "f0",
                "kind": "task",
                "text": "ship the CLI",
                "source": "owner",
                "updated_at": "2026-12-15",
            }
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.refuse or request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"detail": "owner token not recognised"})
        path, method = request.url.path, request.method
        if path == "/api/chat":
            return httpx.Response(
                200, text=CHAT_EVENTS, headers={"content-type": "text/event-stream"}
            )
        if path == "/api/history":
            return httpx.Response(200, json=[])
        if path == "/api/handoffs" and method == "POST":
            body = json.loads(request.content)
            return httpx.Response(
                201,
                json={"id": "h1", "agent_id": body.get("agent_id") or "codex", "status": "open"},
            )
        if path == "/api/handoffs/h1":
            self.handoff_reads += 1
            if self.handoff_reads == 1:
                return httpx.Response(200, json={"status": "picked_up", "progress": []})
            note = {"source": "codex", "note": "tests written", "created_at": "2026-12-16T01:00"}
            return httpx.Response(
                200, json={"status": "done", "progress": [note], "result": "All green."}
            )
        if path == "/api/handoffs":
            return httpx.Response(
                200,
                json=[{"id": "h2", "agent_id": "codex", "status": "open", "task": "fix the build"}],
            )
        if path == "/api/memory":
            # One fact a page, so every memory test also walks the pages.
            start = int(request.url.params.get("after", "0"))
            more = start + 1 < len(self.facts)
            page = {
                "profile": dict(self.profile),
                "facts": self.facts[start : start + 1],
                "next": str(start + 1) if more else None,
            }
            return httpx.Response(200, json=page)
        if path == "/api/memory/facts" and method == "POST":
            body = json.loads(request.content)
            fact = {
                "id": "f1",
                "kind": body["kind"],
                "text": body["text"],
                "source": "owner",
                "updated_at": "2026-12-16",
            }
            self.facts.append(fact)
            return httpx.Response(201, json=fact)
        if path.startswith("/api/memory/facts/") and method == "DELETE":
            fact_id = path.rsplit("/", 1)[1]
            if not any(f["id"] == fact_id for f in self.facts):
                return httpx.Response(404, json={"detail": "no such fact"})
            self.facts = [f for f in self.facts if f["id"] != fact_id]
            return httpx.Response(204)
        if path == "/api/memory/profile" and method == "PUT":
            self.profile = json.loads(request.content)["profile"]
            return httpx.Response(200, json={"profile": self.profile, "facts": self.facts})
        if path == "/api/agents":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "codex",
                        "name": "Codex",
                        "revoked": False,
                        "available": True,
                        "reason": None,
                        "last_seen_at": None,
                    }
                ],
            )
        return httpx.Response(404, json={"detail": "not found"})


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Stub:
    server = Stub()
    monkeypatch.setattr(cli, "transport", httpx.MockTransport(server))
    monkeypatch.setattr(cli, "POLL_SECONDS", 0)
    monkeypatch.setenv("ORIN_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("ORIN_URL", "http://orin.test")
    monkeypatch.setenv("ORIN_TOKEN", TOKEN)
    for name in ("ORIN_LOCAL_MODEL_URL", "ORIN_LOCAL_MODEL"):
        monkeypatch.delenv(name, raising=False)
    return server


def test_ask_streams_the_answer_to_stdout(stub: Stub):
    result = runner.invoke(cli.app, ["ask", "say", "hello"])

    assert result.exit_code == 0, result.output
    assert "Hello there." in result.stdout
    assert "Muse Spark" in result.stderr
    assert json.loads(stub.requests[0].content) == {"message": "say hello"}


def test_ask_quiet_prints_only_the_answer(stub: Stub):
    result = runner.invoke(cli.app, ["ask", "-q", "hello"])

    assert result.stderr == ""
    assert result.stdout.strip() == "Hello there."


def test_ask_sends_piped_input_with_the_prompt(stub: Stub):
    result = runner.invoke(cli.app, ["ask", "write a PR description"], input="diff --git a b\n")

    assert result.exit_code == 0, result.output
    sent = json.loads(stub.requests[0].content)["message"]
    assert sent == "write a PR description\n\ndiff --git a b"


def test_missing_url_says_how_to_fix_it(stub: Stub, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("ORIN_URL")

    result = runner.invoke(cli.app, ["ask", "hello"])

    assert result.exit_code == 1
    assert "ORIN_URL" in result.stderr
    assert "orin login" in result.stderr


def test_refused_token_says_how_to_fix_it(stub: Stub):
    stub.refuse = True

    result = runner.invoke(cli.app, ["status"])

    assert result.exit_code == 1
    assert "refused the token" in result.stderr


def down(request: httpx.Request) -> httpx.Response:
    if request.url.host == "orin.test":
        raise httpx.ConnectError("connection refused", request=request)
    return local_model(request)


def silent(request: httpx.Request) -> httpx.Response:
    if request.url.host == "orin.test":
        raise httpx.ConnectTimeout("timed out", request=request)
    return local_model(request)


def local_model(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/v1/chat/completions"
    assert json.loads(request.content)["model"] == "llama3.2"
    body = (
        'data: {"choices":[{"delta":{"content":"Local "}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"answer."}}]}\n\n'
        "data: [DONE]\n\n"
    )
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def test_server_down_without_a_local_model_is_a_clear_error(
    stub: Stub, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(cli, "transport", httpx.MockTransport(down))

    result = runner.invoke(cli.app, ["ask", "hello"])

    assert result.exit_code == 1
    assert "Can't reach Orin" in result.stderr


@pytest.mark.parametrize("handler", [down, silent], ids=["refused", "timed-out"])
def test_server_down_falls_back_to_the_local_model_and_says_so(
    stub: Stub, monkeypatch: pytest.MonkeyPatch, handler: Any
):
    monkeypatch.setattr(cli, "transport", httpx.MockTransport(handler))
    monkeypatch.setenv("ORIN_LOCAL_MODEL_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("ORIN_LOCAL_MODEL", "llama3.2")

    result = runner.invoke(cli.app, ["ask", "hello"])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "Local answer."
    assert "answered locally by llama3.2" in result.stderr
    assert "not by Orin" in result.stderr


def test_run_hands_off_and_prints_the_id(stub: Stub):
    result = runner.invoke(cli.app, ["run", "fix", "the", "build", "--agent", "codex"])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "h1"
    sent = json.loads(stub.requests[0].content)
    assert sent["task"] == "fix the build"
    assert sent["agent_id"] == "codex"


def test_run_follow_streams_progress_and_prints_the_result(stub: Stub):
    result = runner.invoke(cli.app, ["run", "fix the build", "--follow"])

    assert result.exit_code == 0, result.output
    assert "tests written" in result.stderr
    assert "done" in result.stderr
    assert result.stdout.strip() == "All green."


def test_status_lists_agents_and_open_handoffs(stub: Stub):
    result = runner.invoke(cli.app, ["status"])

    assert result.exit_code == 0, result.output
    assert "Codex" in result.stdout
    assert "fix the build" in result.stdout
    statuses = stub.requests[-1].url.params.get_list("status")
    assert statuses == ["open", "picked_up", "waiting"]


def test_login_checks_access_and_saves_a_private_config(
    stub: Stub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.delenv("ORIN_URL")
    monkeypatch.delenv("ORIN_TOKEN")

    result = runner.invoke(cli.app, ["login", "--url", "http://orin.test"], input=f"{TOKEN}\n")

    assert result.exit_code == 0, result.output
    path = tmp_path / "config.toml"
    assert config_file.read_file(path) == Config(url="http://orin.test", token=TOKEN)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert TOKEN not in result.output


def test_login_with_a_bad_token_saves_nothing(
    stub: Stub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.delenv("ORIN_TOKEN")

    result = runner.invoke(cli.app, ["login", "--url", "http://orin.test"], input="wrong\n")

    assert result.exit_code == 1
    assert not (tmp_path / "config.toml").exists()


def test_environment_overrides_the_config_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    path = tmp_path / "config.toml"
    monkeypatch.setenv("ORIN_CONFIG", str(path))
    config_file.save(Config(url="http://saved.test", token='to"ken\\'), path)
    monkeypatch.setenv("ORIN_URL", "http://env.test")
    monkeypatch.delenv("ORIN_TOKEN", raising=False)

    loaded = config_file.load()

    assert loaded.url == "http://env.test"
    assert loaded.token == 'to"ken\\'


def test_missing_token_on_a_locked_instance_says_how_to_fix_it(
    stub: Stub, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("ORIN_TOKEN")

    result = runner.invoke(cli.app, ["status"])

    assert result.exit_code == 1
    assert "needs an owner token" in result.stderr


def test_a_failed_answer_exits_non_zero(stub: Stub, monkeypatch: pytest.MonkeyPatch):
    failing = sse(
        {"type": "route", "reason": "fits", "steps": []},
        {"type": "step_error", "index": 0, "reason": "No model could answer."},
        {"type": "done", "conversation_id": "c1", "number": 1},
    )
    monkeypatch.setattr(
        cli,
        "transport",
        httpx.MockTransport(lambda _: httpx.Response(200, text=failing)),
    )

    result = runner.invoke(cli.app, ["ask", "hello"])

    assert result.exit_code == 1
    assert "No model could answer." in result.stderr


def test_remember_saves_and_prints_the_fact(stub: Stub):
    result = runner.invoke(cli.app, ["remember", "prefers", "aisle", "seats"])

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "prefers aisle seats"
    assert "f1" in result.stderr
    assert stub.facts[-1]["kind"] == "note"


def test_remember_a_task(stub: Stub):
    runner.invoke(cli.app, ["remember", "--task", "renew passport"])

    assert stub.facts[-1]["kind"] == "task"


def test_forget_deletes_and_reports_unknown_ids(stub: Stub):
    assert runner.invoke(cli.app, ["forget", "f0"]).exit_code == 0
    assert stub.facts == []

    missing = runner.invoke(cli.app, ["forget", "f0"])
    assert missing.exit_code == 1
    assert "orin memory list" in missing.stderr


def test_memory_list_shows_profile_and_facts(stub: Stub):
    result = runner.invoke(cli.app, ["memory", "list"])

    assert result.exit_code == 0, result.output
    assert "Sam Rivera" in result.stdout
    assert "ship the CLI" in result.stdout


def test_memory_export_writes_markdown(stub: Stub, tmp_path: Path):
    target = tmp_path / "memory.md"
    stub.facts.append(
        {
            "id": "f9",
            "kind": "note",
            "text": "likes aisle seats",
            "source": "owner",
            "updated_at": "2026-12-14",
        }
    )

    result = runner.invoke(cli.app, ["memory", "export", "--out", str(target)])

    assert result.exit_code == 0, result.output
    text = target.read_text()
    assert text.startswith("# What Orin remembers")
    assert "- **name:** Sam Rivera" in text
    assert "## Open tasks\n\n- ship the CLI" in text
    assert "## Notes\n\n- likes aisle seats" in text
    assert "Wrote 2 facts" in result.stderr


def test_profile_edit_saves_changes_and_reports_them(stub: Stub, monkeypatch: pytest.MonkeyPatch):
    seen: list[str] = []

    def editor(text: str, **_: object) -> str:
        seen.append(text)
        return text.replace("name: Sam Rivera", "name: Sam R.") + "city: Lagos\n"

    monkeypatch.setattr(cli.click, "edit", editor)

    result = runner.invoke(cli.app, ["profile", "edit"])

    assert result.exit_code == 0, result.output
    assert "name: Sam Rivera" in seen[0]
    assert stub.profile == {"name": "Sam R.", "city": "Lagos"}
    assert "added: city" in result.stderr
    assert "changed: name" in result.stderr


def test_profile_edit_without_saving_changes_nothing(stub: Stub, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli.click, "edit", lambda *_, **__: None)

    result = runner.invoke(cli.app, ["profile", "edit"])

    assert result.exit_code == 0
    assert "No changes" in result.stderr
    assert not any(r.method == "PUT" for r in stub.requests)


def test_profile_edit_rejects_a_malformed_line(stub: Stub, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(cli.click, "edit", lambda *_, **__: "name Sam\n")

    result = runner.invoke(cli.app, ["profile", "edit"])

    assert result.exit_code == 1
    assert "Line 1" in result.stderr

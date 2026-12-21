"""The vault: the denylist, the API's own checks, and `orin vault` syncing a folder through
the real API into SQLite. Synthetic files only."""

import os
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from typer.testing import CliRunner

from orin.chat import Orchestrator
from orin.cli import commands as cli
from orin.cli import vault
from orin.main import app
from orin.mcp_server import hash_token
from orin.owner_tokens import new_owner_token, owner_token_id
from orin.vault import denied, valid_vault_path

runner = CliRunner()


@pytest.mark.parametrize(
    "path",
    [
        "notes/.env",
        "notes/.env.local",
        "notes/prod.env",
        "notes/server.pem",
        "notes/.ssh/config.md",
        "notes/.git/info.txt",
        "notes/id_ed25519",
        "notes/api-token.txt",
        "notes/my-secrets.md",
        "notes/node_modules/pkg/readme.md",
    ],
)
def test_denylist_catches_secret_files(path: str):
    assert denied(path)


def test_denylist_lets_ordinary_notes_through_and_takes_extra_patterns():
    assert not denied("notes/plans/q1.md")
    assert denied("notes/private/diary.md", ["notes/private/*"])
    assert denied("notes/draft.md", ["draft*"])


def test_extra_patterns_ignore_case():
    assert denied("notes/Private/standup.md", ["notes/private/*"])
    assert denied("notes/private/standup.md", ["Notes/Private/*"])
    assert denied("notes/Draft.md", ["DRAFT*"])


@pytest.mark.parametrize(
    "path", ["", "/abs/x.md", "a/../b.md", "a//b.md", "a/./b.md", "a\\b.md", "a\n/b.md", "a/b.md\n"]
)
def test_vault_paths_must_be_plain_and_relative(path: str):
    assert not valid_vault_path(path)


@pytest.fixture
async def api(orchestrator: Orchestrator):
    app.state.orchestrator = orchestrator
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_api_refuses_denied_and_odd_paths(api: AsyncClient):
    sha = "0" * 64
    for path in ("notes/.env", "notes/key.pem", "../x.md", "notes/photo.png"):
        response = await api.put(
            "/api/vault/files", json={"path": path, "sha256": sha, "text": "x"}
        )
        assert response.status_code == 422, path

    ok = await api.put("/api/vault/files", json={"path": "notes/a.md", "sha256": sha, "text": "hi"})
    assert ok.status_code == 204
    assert [f["path"] for f in (await api.get("/api/vault")).json()["files"]] == ["notes/a.md"]


class Bridge(httpx.BaseTransport):
    """Lets the CLI's own httpx client call the app in-process through TestClient."""

    def __init__(self, client: TestClient) -> None:
        self.client = client

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self.client.request(
            request.method, str(request.url), headers=request.headers, content=request.read()
        )
        return httpx.Response(response.status_code, content=response.content)


@pytest.fixture
async def live(orchestrator: Orchestrator, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The CLI talking to the real API (and its SQLite store) with an owner token."""
    token = new_owner_token()
    await orchestrator.store.create_owner_token(owner_token_id(), "tests", hash_token(token))
    app.state.orchestrator = orchestrator
    monkeypatch.setattr(cli, "transport", Bridge(TestClient(app)))
    monkeypatch.setenv("ORIN_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("ORIN_URL", "http://testserver")
    monkeypatch.setenv("ORIN_TOKEN", token)
    return orchestrator


def folder(tmp_path: Path) -> Path:
    notes = tmp_path / "home" / "notes"
    (notes / "plans").mkdir(parents=True)
    (notes / "plans" / "q1.md").write_text("Ship the CLI.\n\nThen the vault.")
    (notes / "groceries.txt").write_text("oat milk")
    (notes / ".env").write_text("SECRET=synthetic")
    (notes / "server.key").write_text("synthetic key")
    (notes / ".git").mkdir()
    (notes / ".git" / "notes.md").write_text("git internals")
    (notes / "photo.png").write_bytes(b"\x89PNG")
    (notes / "ignored.md").write_text("build output")
    (notes / ".gitignore").write_text("ignored.md\n")
    (notes / "link.md").symlink_to(tmp_path / "outside.md")
    (tmp_path / "outside.md").write_text("not in the vault")
    subprocess.run(["git", "init", "-q", str(notes)], check=True)
    return notes


async def test_sync_sends_only_allowed_text_and_follows_changes(live: Orchestrator, tmp_path: Path):
    notes = folder(tmp_path)
    store = live.store

    refused = runner.invoke(cli.app, ["vault", "sync", str(notes)])
    assert refused.exit_code == 1
    assert "allowed folder" in refused.stderr

    assert runner.invoke(cli.app, ["vault", "allow", str(notes)]).exit_code == 0
    first = runner.invoke(cli.app, ["vault", "sync", str(notes)])
    assert first.exit_code == 0, first.output
    assert [f.path for f in await store.vault_files()] == [
        "notes/groceries.txt",
        "notes/plans/q1.md",
    ]
    [hit] = await store.search_memory("vault", 5)
    assert (hit.kind, hit.body["path"]) == ("vault", "notes/plans/q1.md")

    (notes / "plans" / "q1.md").write_text("Ship the vault first.")
    (notes / "groceries.txt").unlink()
    again = runner.invoke(cli.app, ["vault", "sync", str(notes)])
    assert again.exit_code == 0, again.output
    assert "1 sent, 1 removed" in again.stderr
    assert [f.path for f in await store.vault_files()] == ["notes/plans/q1.md"]
    [hit] = await store.search_memory("first", 5)
    assert hit.body["text"] == "Ship the vault first."


async def test_remove_drops_a_folder_from_the_vault(live: Orchestrator, tmp_path: Path):
    notes = folder(tmp_path)
    runner.invoke(cli.app, ["vault", "allow", str(notes)])
    runner.invoke(cli.app, ["vault", "sync", str(notes)])

    result = runner.invoke(cli.app, ["vault", "remove", str(notes / "plans")])

    assert result.exit_code == 0, result.output
    assert [f.path for f in await live.store.vault_files()] == ["notes/groceries.txt"]
    assert await live.store.search_memory("vault", 5) == []
    missing = runner.invoke(cli.app, ["vault", "remove", "notes/plans"])
    assert missing.exit_code == 1


async def test_extra_deny_patterns_from_the_config_win(live: Orchestrator, tmp_path: Path):
    notes = folder(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text(f'[vault]\nallow = ["{notes}"]\ndeny = ["plans/*"]\n')

    result = runner.invoke(cli.app, ["vault", "sync", str(notes)])

    assert result.exit_code == 0, result.output
    assert [f.path for f in await live.store.vault_files()] == ["notes/groceries.txt"]


def test_credential_files_are_denied_whatever_their_prefix():
    assert denied("notes/gcp-credentials.yaml")
    assert denied("notes/db-credential.txt")


async def test_two_allowed_folders_cannot_share_a_name(live: Orchestrator, tmp_path: Path):
    first = tmp_path / "a" / "notes"
    second = tmp_path / "b" / "notes"
    for folder in (first, second):
        folder.mkdir(parents=True)
        (folder / "x.md").write_text("synthetic")
    assert runner.invoke(cli.app, ["vault", "allow", str(first)]).exit_code == 0

    refused = runner.invoke(cli.app, ["vault", "allow", str(second)])

    assert refused.exit_code == 1
    assert "Rename one folder" in refused.stderr
    config = tmp_path / "config.toml"
    config.write_text(f'[vault]\nallow = ["{first}", "{second}"]\n')
    assert runner.invoke(cli.app, ["vault", "sync", str(second)]).exit_code == 1
    assert await live.store.vault_files() == []


async def test_large_removals_go_in_batches(live: Orchestrator, monkeypatch: pytest.MonkeyPatch):
    from orin.cli import client as client_module

    monkeypatch.setattr(client_module, "REMOVE_BATCH", 2)
    for n in range(5):
        await live.store.put_vault_file(f"notes/{n}.md", "0" * 64, [f"note {n}"])

    result = runner.invoke(cli.app, ["vault", "remove", "notes"])

    assert result.exit_code == 0, result.output
    assert "Removed 5 files" in result.stderr
    assert await live.store.vault_files() == []


async def test_folders_inside_a_denied_folder_are_never_read(live: Orchestrator, tmp_path: Path):
    notes = tmp_path / "home" / ".ssh" / "notes"
    notes.mkdir(parents=True)
    (notes / "hosts.md").write_text("synthetic host notes")
    assert runner.invoke(cli.app, ["vault", "allow", str(notes)]).exit_code == 0

    result = runner.invoke(cli.app, ["vault", "sync", str(notes)])

    assert result.exit_code == 0, result.output
    assert await live.store.vault_files() == []


def nested_repo(tmp_path: Path) -> Path:
    """A plain folder holding a git repository that ignores its build notes."""
    notes = tmp_path / "home" / "notes"
    project = notes / "project"
    project.mkdir(parents=True)
    (notes / "todo.md").write_text("synthetic todo")
    (project / "readme.md").write_text("synthetic readme")
    (project / "build.md").write_text("generated")
    (project / ".gitignore").write_text("build.md\n")
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    return notes


async def test_nested_repositories_keep_their_ignore_rules(live: Orchestrator, tmp_path: Path):
    notes = nested_repo(tmp_path)
    runner.invoke(cli.app, ["vault", "allow", str(notes)])

    result = runner.invoke(cli.app, ["vault", "sync", str(notes)])

    assert result.exit_code == 0, result.output
    assert [f.path for f in await live.store.vault_files()] == [
        "notes/project/readme.md",
        "notes/todo.md",
    ]


async def test_sync_sends_nothing_when_git_cannot_check(live: Orchestrator, tmp_path: Path):
    notes = nested_repo(tmp_path)
    broken = notes / "broken"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /nowhere\n")  # a worktree pointer to nothing
    (broken / "a.md").write_text("synthetic")
    runner.invoke(cli.app, ["vault", "allow", str(notes)])

    result = runner.invoke(cli.app, ["vault", "sync", str(notes)])

    assert result.exit_code == 1
    assert "Nothing was sent" in result.stderr
    assert await live.store.vault_files() == []


async def test_a_file_that_stops_being_utf8_is_dropped(live: Orchestrator, tmp_path: Path):
    notes = folder(tmp_path)
    runner.invoke(cli.app, ["vault", "allow", str(notes)])
    runner.invoke(cli.app, ["vault", "sync", str(notes)])

    (notes / "groceries.txt").write_bytes(b"oat milk \xff\xfe")
    result = runner.invoke(cli.app, ["vault", "sync", str(notes)])

    assert result.exit_code == 0, result.output
    assert "0 sent, 1 removed" in result.stderr
    assert [f.path for f in await live.store.vault_files()] == ["notes/plans/q1.md"]
    assert await live.store.search_memory("oat", 5) == []


async def test_file_names_with_brackets_print_as_they_are(live: Orchestrator, tmp_path: Path):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "Plans [draft].md").write_text("synthetic")
    runner.invoke(cli.app, ["vault", "allow", str(notes)])
    assert runner.invoke(cli.app, ["vault", "sync", str(notes)]).exit_code == 0

    result = runner.invoke(cli.app, ["vault", "list"])

    assert "notes/Plans [draft].md" in result.stdout


async def test_installs_with_same_named_folders_keep_their_own_files(
    live: Orchestrator, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    laptop, desktop = tmp_path / "laptop" / "notes", tmp_path / "desktop" / "notes"
    for notes, name in ((laptop, "a.md"), (desktop, "b.md")):
        notes.mkdir(parents=True)
        (notes / name).write_text("synthetic")
    # Synced before folders had an owner: the first install to sync again keeps the name.
    await live.store.put_vault_file("notes/a.md", "0" * 64, ["older copy"])

    def vault(install: str, *args: str):
        monkeypatch.setenv("ORIN_CONFIG", str(tmp_path / f"{install}.toml"))
        return runner.invoke(cli.app, ["vault", *args])

    async def synced() -> list[str]:
        return [f.path for f in await live.store.vault_files()]

    assert vault("laptop", "allow", str(laptop)).exit_code == 0
    assert vault("laptop", "sync", str(laptop)).exit_code == 0
    assert vault("desktop", "allow", str(desktop)).exit_code == 0
    refused = vault("desktop", "sync", str(desktop))
    assert refused.exit_code == 1
    assert "--take-over" in refused.stderr
    assert await synced() == ["notes/a.md"]

    # The laptop still updates and drops its own files.
    (laptop / "a.md").unlink()
    (laptop / "c.md").write_text("synthetic")
    again = vault("laptop", "sync", str(laptop))
    assert again.exit_code == 0, again.output
    assert "1 sent, 1 removed" in again.stderr
    assert await synced() == ["notes/c.md"]

    # A new install can take a name over; the old one is then refused.
    assert vault("desktop", "sync", str(desktop), "--take-over").exit_code == 0
    assert await synced() == ["notes/b.md"]
    assert vault("laptop", "sync", str(laptop)).exit_code == 1
    assert await synced() == ["notes/b.md"]


async def test_api_refuses_odd_vault_folder_names(api: AsyncClient):
    owner = "0" * 32
    for name in ("a/b", "..", ""):
        response = await api.post("/api/vault/roots", json={"name": name, "owner": owner})
        assert response.status_code == 422, name
    bad = await api.post("/api/vault/roots", json={"name": "notes", "owner": "not-an-id"})
    assert bad.status_code == 422


def test_racing_syncs_agree_on_one_install_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ORIN_CONFIG", str(tmp_path / "config.toml"))
    link = os.link

    def another_sync_got_there_first(source: str, target: str) -> None:
        Path(target).write_text("f" * 32)
        link(source, target)

    monkeypatch.setattr(vault.os, "link", another_sync_got_there_first)
    assert vault.install_id() == "f" * 32
    monkeypatch.setattr(vault.os, "link", link)
    assert vault.install_id() == "f" * 32
    assert [p.name for p in tmp_path.iterdir()] == ["config.vault-id"]

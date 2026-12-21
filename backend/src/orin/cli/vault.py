"""`orin vault`: sync text files from folders you allow, so Orin and your agents can search
them. Only folders listed under [vault] allow are read; the denylist always wins."""

import hashlib
import os
import subprocess
import tempfile
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from orin.cli import config as config_file
from orin.cli.client import OrinError
from orin.cli.config import Config
from orin.vault import MAX_FILE_BYTES, denied, is_text_name

vault_app = typer.Typer(help="Sync notes and files Orin can search.", no_args_is_help=True)


def allowed_roots(config: Config) -> list[Path]:
    return [Path(p).expanduser().resolve() for p in config.vault_allow]


def clashing_root(folder: Path, roots: list[Path]) -> Path | None:
    """Another allowed folder with the same name. Vault paths start with the folder's name,
    so two such folders would overwrite and delete each other's files."""
    return next((r for r in roots if r != folder and r.name == folder.name), None)


def root_for(path: Path, roots: list[Path]) -> Path | None:
    """The allowed folder that holds `path`, if any."""
    for root in roots:
        if path == root or path.is_relative_to(root):
            return root
    return None


def vault_path(root: Path, file: Path) -> str:
    """The name the server keeps: the allowed folder's name, then the path inside it."""
    return "/".join((root.name, *file.relative_to(root).parts))


class IgnoreCheckFailed(Exception):
    """Git couldn't say which files a repository ignores, so nothing should be sent."""


def repo_root(folder: Path, cache: dict[Path, Path | None]) -> Path | None:
    """The nearest folder at or above `folder` holding `.git` (a folder, or a file in a
    worktree or submodule): the repository whose ignore rules apply there."""
    if folder not in cache:
        if (folder / ".git").exists():
            cache[folder] = folder
        else:
            cache[folder] = None if folder.parent == folder else repo_root(folder.parent, cache)
    return cache[folder]


def git_ignored(files: list[Path]) -> set[Path]:
    """Files git would ignore. Each file is checked against the repository that holds it,
    nested ones included. Raises IgnoreCheckFailed when git can't answer for a repository."""
    by_repo: dict[Path, list[Path]] = {}
    cache: dict[Path, Path | None] = {}
    for file in files:
        if (repo := repo_root(file.parent, cache)) is not None:
            by_repo.setdefault(repo, []).append(file)
    ignored: set[Path] = set()
    for repo, owned in by_repo.items():
        try:
            result = subprocess.run(
                ["git", "-C", str(repo), "check-ignore", "--stdin", "-z"],
                input="\0".join(str(f) for f in owned) + "\0",
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise IgnoreCheckFailed(f"couldn't run git in {repo}: {error}") from error
        # 0: some ignored, 1: none ignored; anything else means git couldn't tell.
        if result.returncode not in (0, 1):
            detail = result.stderr.strip() or f"exit code {result.returncode}"
            raise IgnoreCheckFailed(f"git couldn't check ignored files in {repo}: {detail}")
        ignored |= {Path(p) for p in result.stdout.split("\0") if p}
    return ignored


def collect(target: Path, root: Path, extra_deny: tuple[str, ...]) -> dict[str, Path]:
    """Text files under `target` that pass the denylist and .gitignore, by vault path.
    Raises IgnoreCheckFailed when git can't say what a repository ignores."""
    candidates: list[Path] = []
    files = [target] if target.is_file() else sorted(target.rglob("*"))
    for file in files:
        # Symlinks could point outside the allowed folder, so they're never followed.
        if file.is_symlink() or not file.is_file():
            continue
        relative = file.relative_to(root).as_posix()
        # The full path too, so an allowed folder inside a denied one (~/.ssh/notes) is skipped.
        if denied(file.as_posix()) or denied(relative, extra_deny) or not is_text_name(file.name):
            continue
        if file.stat().st_size > MAX_FILE_BYTES:
            continue
        candidates.append(file)
    ignored = git_ignored(candidates)
    return {vault_path(root, f): f for f in candidates if f not in ignored}


def install_id() -> str:
    """This install's vault id, kept in a file beside its config and made once. Two syncs
    racing to make it agree: each links a finished file into place, only the first link
    lands, and both read back that one."""
    path = config_file.config_path().with_suffix(".vault-id")
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as file:
        file.write(uuid.uuid4().hex)
    try:
        os.link(file.name, path)
    except FileExistsError:
        pass  # another sync made it first
    finally:
        Path(file.name).unlink(missing_ok=True)
    return path.read_text().strip()


def under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


@vault_app.command("allow")
def allow(
    folder: Annotated[Path, typer.Argument(exists=True, file_okay=False, resolve_path=True)],
) -> None:
    """Let `orin vault sync` read this folder."""
    from orin.cli.commands import err

    config = config_file.read_file(config_file.config_path())
    clash = clashing_root(folder, allowed_roots(config))
    if clash is not None:
        name = escape(folder.name)
        err.print(f"[red]{escape(str(clash))} is already allowed with the name {name}.[/red]")
        err.print("Rename one folder, or sync a parent folder that holds both.")
        raise typer.Exit(1)
    if str(folder) not in config.vault_allow:
        config = replace(config, vault_allow=(*config.vault_allow, str(folder)))
        config_file.save(config)
    shown = escape(str(folder))
    err.print(f"Allowed {shown}. Sync it with `orin vault sync {shown}`.")


@vault_app.command("sync")
def sync(
    target: Annotated[Path, typer.Argument(exists=True, resolve_path=True)],
    take_over: Annotated[
        bool,
        typer.Option(
            "--take-over",
            help="sync this folder's name even though another install synced one with it",
        ),
    ] = False,
) -> None:
    """Send new and changed text files under TARGET, and drop ones that are gone."""
    from orin.cli.commands import client_for, err, fail

    config = config_file.load()
    roots = allowed_roots(config)
    root = root_for(target, roots)
    if root is None:
        raise fail(
            f"{escape(str(target))} isn't in an allowed folder. Add one with `orin vault allow`."
        )
    if (clash := clashing_root(root, roots)) is not None:
        raise fail(
            f"{escape(str(root))} and {escape(str(clash))} share the name {escape(root.name)};"
            " remove one from \\[vault] allow."
        )
    try:
        local = collect(target, root, config.vault_deny)
    except IgnoreCheckFailed as error:
        raise fail(f"{escape(str(error))}. Nothing was sent.") from error
    prefix = vault_path(root, target)
    owner = install_id()
    with client_for(config) as client:
        try:
            if not client.claim_vault_root(root.name, owner, take_over):
                name = escape(root.name)
                raise fail(
                    f"Another Orin CLI install syncs a folder named {name}, and this sync would"
                    " overwrite or remove its files. Rename this folder, or if that install is"
                    f" gone, run `orin vault sync {escape(str(target))} --take-over`."
                )
            remote = {f["path"]: f["sha256"] for f in client.vault_files()}
            sent = 0
            kept: set[str] = set()
            for path, file in local.items():
                data = file.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                if remote.get(path) == digest:
                    kept.add(path)
                    continue
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    # Counted as gone below, so an older synced copy doesn't stay searchable.
                    err.print(f"[dim]skipped {escape(path)}: not UTF-8 text[/dim]")
                    continue
                client.put_vault_file(path, digest, text)
                kept.add(path)
                sent += 1
            gone = [p for p in remote if under(p, prefix) and p not in kept]
            removed = client.remove_vault_files(gone) if gone else 0
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(f"Synced {escape(prefix)}: {sent} sent, {removed} removed, {len(kept)} in the vault.")


@vault_app.command("remove")
def remove(
    path: Annotated[str, typer.Argument(help="a vault path, or a folder or file on this machine")],
) -> None:
    """Remove synced files at PATH (and under it) from Orin."""
    from orin.cli.commands import client_for, err, fail

    config = config_file.load()
    local = Path(path).expanduser()
    prefix = path.strip("/")
    if local.exists():
        resolved = local.resolve()
        root = root_for(resolved, allowed_roots(config))
        if root is not None:
            prefix = vault_path(root, resolved)
    with client_for(config) as client:
        try:
            paths = [f["path"] for f in client.vault_files() if under(f["path"], prefix)]
            removed = client.remove_vault_files(paths) if paths else 0
        except OrinError as error:
            raise fail(str(error)) from error
    if not removed:
        raise fail(f"Nothing synced under {escape(prefix)}. `orin vault list` shows what is.")
    err.print(f"Removed {removed} file{'s' if removed != 1 else ''} under {escape(prefix)}.")


@vault_app.command("list")
def list_files() -> None:
    """Show every synced file."""
    from orin.cli.commands import client_for, fail, out

    with client_for(config_file.load()) as client:
        try:
            files = client.vault_files()
        except OrinError as error:
            raise fail(str(error)) from error
    if not files:
        out.print("Nothing synced yet. Try `orin vault allow` and `orin vault sync`.")
    for f in files:
        out.print(f"{escape(f['path'])}  [dim]{f['updated_at']}[/dim]")

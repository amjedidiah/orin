"""`orin vault`: sync text files from folders you allow, so Orin and your agents can search
them. Only folders listed under [vault] allow are read; the denylist always wins."""

import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer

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


def git_ignored(folder: Path, files: list[Path]) -> set[Path]:
    """Files git would ignore, when `folder` is in a git work tree; none otherwise."""
    if not files:
        return set()
    try:
        result = subprocess.run(
            ["git", "-C", str(folder), "check-ignore", "--stdin", "-z"],
            input="\0".join(str(f) for f in files) + "\0",
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    # 0: some ignored, 1: none ignored, 128: not a git repository.
    if result.returncode not in (0, 1):
        return set()
    return {Path(p) for p in result.stdout.split("\0") if p}


def collect(target: Path, root: Path, extra_deny: tuple[str, ...]) -> dict[str, Path]:
    """Text files under `target` that pass the denylist and .gitignore, by vault path."""
    candidates: list[Path] = []
    files = [target] if target.is_file() else sorted(target.rglob("*"))
    for file in files:
        # Symlinks could point outside the allowed folder, so they're never followed.
        if file.is_symlink() or not file.is_file():
            continue
        relative = file.relative_to(root).as_posix()
        if denied(relative, extra_deny) or not is_text_name(file.name):
            continue
        if file.stat().st_size > MAX_FILE_BYTES:
            continue
        candidates.append(file)
    ignored = git_ignored(target if target.is_dir() else target.parent, candidates)
    return {vault_path(root, f): f for f in candidates if f not in ignored}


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
        err.print(f"[red]{clash} is already allowed with the name {folder.name}.[/red]")
        err.print("Rename one folder, or sync a parent folder that holds both.")
        raise typer.Exit(1)
    if str(folder) not in config.vault_allow:
        config = replace(config, vault_allow=(*config.vault_allow, str(folder)))
        config_file.save(config)
    err.print(f"Allowed {folder}. Sync it with `orin vault sync {folder}`.")


@vault_app.command("sync")
def sync(
    target: Annotated[Path, typer.Argument(exists=True, resolve_path=True)],
) -> None:
    """Send new and changed text files under TARGET, and drop ones that are gone."""
    from orin.cli.commands import client_for, err, fail

    config = config_file.load()
    roots = allowed_roots(config)
    root = root_for(target, roots)
    if root is None:
        raise fail(f"{target} isn't in an allowed folder. Add one with `orin vault allow`.")
    if (clash := clashing_root(root, roots)) is not None:
        raise fail(f"{root} and {clash} share the name {root.name}; remove one from [vault] allow.")
    local = collect(target, root, config.vault_deny)
    prefix = vault_path(root, target)
    with client_for(config) as client:
        try:
            remote = {f["path"]: f["sha256"] for f in client.vault_files()}
            sent = 0
            for path, file in local.items():
                data = file.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                if remote.get(path) == digest:
                    continue
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    err.print(f"[dim]skipped {path}: not UTF-8 text[/dim]")
                    continue
                client.put_vault_file(path, digest, text)
                sent += 1
            gone = [p for p in remote if under(p, prefix) and p not in local]
            removed = client.remove_vault_files(gone) if gone else 0
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(f"Synced {prefix}: {sent} sent, {removed} removed, {len(local)} in the vault.")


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
        raise fail(f"Nothing synced under {prefix}. `orin vault list` shows what is.")
    err.print(f"Removed {removed} file{'s' if removed != 1 else ''} under {prefix}.")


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
        out.print(f"{f['path']}  [dim]{f['updated_at']}[/dim]")

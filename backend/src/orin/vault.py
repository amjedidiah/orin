"""Rules for the owner's vault: text files synced from folders they allow. The denylist is
checked on their machine by the CLI and again by the server, and it always wins."""

import fnmatch
import re
from collections.abc import Sequence
from pathlib import PurePosixPath

# Files that hold secrets or keys, matched on the file name (case ignored).
DENY_NAMES = (
    ".env",
    ".env.*",
    "*.env",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "*.gpg",
    "*.asc",
    "*.ovpn",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".pgpass",
    "known_hosts",
    "authorized_keys",
    "*credential*",
    "*secret*",
    "*token*",
    "*password*",
)
# Folders never entered: secrets, version control and installed packages.
DENY_DIRS = (
    ".git",
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".config",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
)
TEXT_SUFFIXES = frozenset(
    {".md", ".markdown", ".txt", ".rst", ".org", ".adoc", ".csv", ".tsv", ".yaml", ".yml"}
)
MAX_FILE_BYTES = 512 * 1024
MAX_PATH_CHARS = 512
_SEGMENT = re.compile(r"^[^/\\\x00-\x1f]+$")


def denied(path: str, extra: Sequence[str] = ()) -> bool:
    """True when any folder in `path` or its file name is on the denylist (or matches one of
    the owner's own `extra` patterns)."""
    parts = PurePosixPath(path).parts
    if any(part.lower() in DENY_DIRS for part in parts[:-1]):
        return True
    name = parts[-1].lower() if parts else ""
    patterns = (*DENY_NAMES, *(p.lower() for p in extra))
    return any(fnmatch.fnmatch(name, pattern) for pattern in patterns) or any(
        fnmatch.fnmatch(path.lower(), pattern.lower()) for pattern in extra
    )


def is_text_name(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in TEXT_SUFFIXES


def valid_vault_path(path: str) -> bool:
    """`folder/sub/file.md`: relative, no `..`, no empty or odd segments."""
    if not path or len(path) > MAX_PATH_CHARS or path.startswith("/"):
        return False
    segments = path.split("/")
    return all(_SEGMENT.fullmatch(s) and s not in (".", "..") for s in segments)

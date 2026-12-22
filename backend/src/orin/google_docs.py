"""Google Docs, read only: find the owner's docs named like a CV and export one as Markdown.

Connected with its own OAuth token (`orin.google`). Listing files needs a Drive scope, so it
asks for `drive.readonly`, the narrowest that can search; nothing here writes to Drive.
"""

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from orin import google
from orin.config import Settings
from orin.db import Store
from orin.documents import clip

FILES_URL = "https://www.googleapis.com/drive/v3/files"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DOC_TYPE = "application/vnd.google-apps.document"
# Words a CV's name starts with. Drive matches `name contains` on word prefixes, any case.
CV_NAMES = ("CV", "Resume", "Résumé", "Curriculum")
MAX_FOUND = 5
MAX_CHARS = 60_000


class GoogleDocsError(Exception):
    """Google Docs isn't set up or connected, or Google refused the call."""


PRODUCT = google.Product(
    name="Google Docs",
    noun="Google Docs",
    what="Google Docs",
    scope=SCOPE,
    token_key="google_docs:token",
    state_key="google_docs:state",
    callback_path="/api/google-docs/callback",
    error=GoogleDocsError,
)


def http_client() -> httpx.AsyncClient:
    """Tests swap this for a client with a mock transport."""
    return google.http_client()


Client = Callable[[], httpx.AsyncClient]


@dataclass(frozen=True)
class Doc:
    id: str
    name: str
    # When it last changed, RFC 3339.
    modified: str


def cv_query() -> str:
    names = " or ".join(f"name contains '{word}'" for word in CV_NAMES)
    return f"mimeType = '{DOC_TYPE}' and trashed = false and ({names})"


async def find_cvs(
    store: Store, settings: Settings, limit: int = MAX_FOUND, client: Client | None = None
) -> list[Doc]:
    """The owner's Google Docs named like a CV, most recently changed first."""
    async with google.session(PRODUCT, store, settings, client or http_client) as session:
        response = await session.get(
            FILES_URL,
            params={
                "q": cv_query(),
                "orderBy": "modifiedTime desc",
                "pageSize": str(max(1, min(limit, MAX_FOUND))),
                "fields": "files(id,name,modifiedTime)",
                "spaces": "drive",
            },
            what="search your docs",
        )
    return [
        Doc(id=f["id"], name=f.get("name", ""), modified=f.get("modifiedTime", ""))
        for f in response.json().get("files", []) or []
    ]


async def export_markdown(
    store: Store, settings: Settings, doc_id: str, client: Client | None = None
) -> str:
    """One doc as Markdown, capped at MAX_CHARS."""
    async with google.session(PRODUCT, store, settings, client or http_client) as session:
        response = await session.get(
            f"{FILES_URL}/{doc_id}/export",
            params={"mimeType": "text/markdown"},
            what="export the doc",
        )
    return clip(response.text.strip(), MAX_CHARS)

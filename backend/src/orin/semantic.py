"""Meaning-based search: text becomes vectors through an OpenAI-compatible embeddings API, and
Postgres (with pgvector) finds the nearest ones. Without both, Orin keeps its word match."""

import logging
from collections.abc import Callable
from typing import Any

import httpx

from orin.config import Settings

log = logging.getLogger(__name__)

BATCH = 32
INPUT_CHARS = 6000
CHUNK_CHARS = 1500
TIMEOUT = httpx.Timeout(30.0, connect=5.0)


class EmbeddingError(Exception):
    """The embeddings API couldn't be reached or answered something unusable."""


class Embedder:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        redact: Callable[[str], str] = str,
    ) -> None:
        self.url = base_url.rstrip("/") + "/embeddings"
        self.model = model
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.transport = transport
        # The provider is a third party, so secrets are redacted before anything is sent.
        self.redact = redact

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=self.transport) as http:
            for start in range(0, len(texts), BATCH):
                batch = [self.redact(text)[:INPUT_CHARS] for text in texts[start : start + BATCH]]
                vectors += await self._embed_batch(http, batch)
        return vectors

    async def _embed_batch(self, http: httpx.AsyncClient, batch: list[str]) -> list[list[float]]:
        body = {"model": self.model, "input": batch}
        try:
            response = await http.post(self.url, json=body, headers=self.headers)
            response.raise_for_status()
            data: list[dict[str, Any]] = response.json()["data"]
            ordered = sorted(data, key=lambda item: item["index"])
            vectors = [[float(x) for x in item["embedding"]] for item in ordered]
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            raise EmbeddingError(f"embeddings request failed: {error}") from error
        if len(vectors) != len(batch):
            raise EmbeddingError("embeddings API returned the wrong number of vectors")
        return vectors


def embedder_from_settings(settings: Settings) -> Embedder | None:
    """An embedder when the owner configured one; the URL and model are both needed."""
    if not (settings.embeddings_base_url and settings.embeddings_model):
        return None
    key = settings.embeddings_api_key
    return Embedder(
        settings.embeddings_base_url,
        settings.embeddings_model,
        key.get_secret_value() if key else None,
        redact=settings.redactor.text,
    )


def vector_literal(vector: list[float]) -> str:
    """pgvector's text form, so no client-side codec is needed."""
    return "[" + ",".join(repr(x) for x in vector) + "]"


def chunk_text(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """Split on blank lines into pieces of at most `size` characters; a paragraph longer than
    that is cut. Empty text gives no chunks."""
    chunks: list[str] = []
    current = ""
    for paragraph in (p.strip() for p in text.split("\n\n")):
        if not paragraph:
            continue
        while len(paragraph) > size:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(paragraph[:size])
            paragraph = paragraph[size:]
        if current and len(current) + 2 + len(paragraph) > size:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{paragraph}" if current else paragraph
    if current:
        chunks.append(current)
    return chunks

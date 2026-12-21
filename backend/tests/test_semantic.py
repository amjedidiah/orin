"""Meaning search on Postgres with pgvector, using a stand-in embeddings API whose vectors
group words by topic. Synthetic data only."""

import asyncio
import json
import os
import re
import uuid

import asyncpg
import httpx
import pytest

from orin import db
from orin.db import PostgresStore, SQLiteStore
from orin.semantic import Embedder, chunk_text

DSN = os.environ.get("TEST_DATABASE_URL")

TOPICS = (
    {"deploy", "deploys", "shipping", "ship", "release", "releases"},
    {"coffee", "tea", "espresso"},
    {"passport", "visa", "travel"},
)


def vector_for(text: str) -> list[float]:
    words = set(re.findall(r"\w+", text.lower()))
    vector = [float(len(words & topic)) for topic in TOPICS]
    return [*vector, 0.1]  # never all zeros, so cosine distance is defined


class FakeEmbeddings:
    def __init__(self) -> None:
        self.calls = 0
        self.down = False
        self.refused_word: str | None = None  # inputs holding it get a 400, like a bad input

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.down:
            return httpx.Response(503)
        body = json.loads(request.content)
        if self.refused_word and any(self.refused_word in text for text in body["input"]):
            return httpx.Response(400)
        assert body["model"] == "test-embed"
        data = [{"index": n, "embedding": vector_for(text)} for n, text in enumerate(body["input"])]
        return httpx.Response(200, json={"data": data})


@pytest.fixture
def embeddings() -> FakeEmbeddings:
    return FakeEmbeddings()


@pytest.fixture
async def store(embeddings: FakeEmbeddings):
    if not DSN:
        pytest.skip("TEST_DATABASE_URL not set")
    schema = f"orin_test_{uuid.uuid4().hex[:12]}"
    connection = await asyncpg.connect(DSN, statement_cache_size=0)
    await connection.execute(f'CREATE SCHEMA "{schema}"')
    embedder = Embedder(
        "http://embed.test/v1", "test-embed", transport=httpx.MockTransport(embeddings)
    )
    pg = PostgresStore(DSN, server_settings={"search_path": schema}, embedder=embedder)
    try:
        yield pg
    finally:
        await pg.close()
        await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await connection.close()


async def test_finds_related_wording_that_words_alone_miss(store: PostgresStore):
    await store.add_note("owner", "Friday deploys are frozen until January")
    await store.add_note("owner", "Prefers espresso in the morning")

    [first, *_] = await store.search_memory("shipping", 2)

    assert first.body["note"] == "Friday deploys are frozen until January"
    related = await store.related_facts("when can we release", 1)
    assert related is not None
    assert [f.text for f in related] == ["Friday deploys are frozen until January"]


async def test_exact_word_matches_still_come_back(store: PostgresStore):
    await store.add_note("owner", "The espresso machine is in the kitchen")

    found = await store.search_memory("kitchen", 5)

    assert "The espresso machine is in the kitchen" in [i.body.get("note") for i in found]


async def test_synced_vault_text_is_searchable_by_meaning(store: PostgresStore):
    await store.put_vault_file(
        "notes/trip.md", "a" * 64, chunk_text("Renew the passport.\n\nBook flights.")
    )

    found = await store.search_memory("visa", 3)

    assert found[0].kind == "vault"
    assert found[0].body["path"] == "notes/trip.md"
    assert await store.remove_vault_files(["notes/trip.md"]) == 1
    assert all(i.kind != "vault" for i in await store.search_memory("visa", 3))


async def test_edited_and_forgotten_facts_leave_no_old_vector(store: PostgresStore):
    cursor = await store.add_note("owner", "Prefers tea")
    fact = await store.fact_by_cursor(cursor)
    assert fact is not None
    await store.search_memory("coffee", 3)  # embeds the fact

    await store.update_fact(fact.id, "Ships the release on Fridays", "owner")
    [hit] = await store.related_facts("deploy", 1) or []
    assert hit.text == "Ships the release on Fridays"

    await store.delete_fact(fact.id)
    pool = await store._get_pool()
    assert await pool.fetchval("SELECT count(*) FROM embeddings WHERE kind = 'fact'") == 0


async def test_falls_back_to_word_match_when_embeddings_are_down(
    store: PostgresStore, embeddings: FakeEmbeddings
):
    await store.add_note("owner", "Friday deploys are frozen")
    embeddings.down = True

    found = await store.search_memory("frozen", 5)

    assert [i.body["note"] for i in found] == ["Friday deploys are frozen"]
    assert await store.related_facts("shipping", 3) is None


async def test_sqlite_keeps_word_match(tmp_path):
    sqlite = SQLiteStore(tmp_path / "orin.db")
    await sqlite.add_note("owner", "Friday deploys are frozen")

    assert await sqlite.search_memory("shipping", 5) == []
    assert await sqlite.related_facts("shipping", 5) is None
    [hit] = await sqlite.search_memory("deploys", 5)
    assert hit.body["note"] == "Friday deploys are frozen"


def test_chunks_split_on_paragraphs_within_the_size():
    text = "one\n\ntwo\n\n" + "x" * 25
    assert chunk_text(text, size=10) == ["one\n\ntwo", "x" * 10, "x" * 10, "x" * 5]
    assert chunk_text("\n\n  \n\n") == []


async def test_forgetting_during_indexing_leaves_no_vector(store: PostgresStore):
    cursor = await store.add_note("owner", "Prefers tea")
    fact = await store.fact_by_cursor(cursor)
    assert fact is not None
    await store.put_vault_file("notes/trip.md", "a" * 64, ["Renew the passport."])
    assert store.embedder is not None
    embed = store.embedder.embed

    async def forget_while_embedding(texts: list[str]) -> list[list[float]]:
        vectors = await embed(texts)
        await store.delete_fact(fact.id)
        await store.remove_vault_files(["notes/trip.md"])
        return vectors

    store.embedder.embed = forget_while_embedding  # pyright: ignore[reportAttributeAccessIssue]
    pool = await store._get_pool()
    await store._index_pending(pool, store.embedder)

    assert await pool.fetchval("SELECT count(*) FROM embeddings") == 0


async def test_a_refused_input_does_not_stop_meaning_search(
    store: PostgresStore, embeddings: FakeEmbeddings
):
    await store.add_note("owner", "Friday deploys are frozen until January")
    await store.search_memory("coffee", 3)  # indexes the fact
    embeddings.refused_word = "unembeddable"
    await store.add_note("owner", "An unembeddable note about espresso")
    await store.add_note("owner", "Travel needs a visa")

    [first, *_] = await store.search_memory("shipping", 2)

    assert first.body["note"] == "Friday deploys are frozen until January"
    related = await store.related_facts("passport", 1)
    assert related is not None
    assert [f.text for f in related] == ["Travel needs a visa"]
    calls = embeddings.calls
    await store.related_facts("passport", 1)
    assert embeddings.calls == calls + 1  # only the query: the refused note isn't retried


async def test_slow_embeddings_fall_back_to_word_match(
    store: PostgresStore, monkeypatch: pytest.MonkeyPatch
):
    await store.add_note("owner", "Friday deploys are frozen")
    assert store.embedder is not None

    async def stall(texts: list[str]) -> list[list[float]]:
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(db, "MEANING_SECONDS", 0.1)
    monkeypatch.setattr(store.embedder, "embed", stall)

    found = await store.search_memory("frozen", 5)

    assert [i.body["note"] for i in found] == ["Friday deploys are frozen"]
    assert await store.related_facts("shipping", 3) is None

"""Memory and conversations sealed at rest, read back, searched, and re-sealed on rotation.

Runs against SQLite, and against Postgres too when TEST_DATABASE_URL is set.
"""

import os
import sqlite3
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import asyncpg
import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient

from orin.calendar import TOKEN_KEY, reseal_token
from orin.chat import Orchestrator
from orin.config import Settings
from orin.crypto import PLAIN, Cipher, NoKey, Unreadable, seal, unseal
from orin.db import SEALED_COLUMNS, PostgresStore, SQLiteStore, Store
from orin.main import app

DSN = os.environ.get("TEST_DATABASE_URL")
OLD_KEY = Fernet.generate_key().decode()
NEW_KEY = Fernet.generate_key().decode()
# Synthetic text that must never show up in the database once a key is set.
SECRET_NOTE = "Plum Street gate code is synthetic 4471"
SECRET_PROMPT = "What did the synthetic oncology letter say?"
SECRET_ANSWER = "It said the synthetic scan was clear."

# Opens a store with a cipher, and reads every sealed column's raw stored values.
Open = Callable[[Cipher], Store]


async def raw_rows(store: Store, sql: str) -> list[tuple[object, ...]]:
    if isinstance(store, SQLiteStore):
        with sqlite3.connect(store.path) as db:
            return db.execute(sql).fetchall()
    assert isinstance(store, PostgresStore)
    pool = await store._get_pool()  # pyright: ignore[reportPrivateUsage]
    return [tuple(row) for row in await pool.fetch(sql)]


async def raw_cells(store: Store) -> list[tuple[str, bool]]:
    """Every stored value of a sealed column, with whether its row marks it sealed."""
    cells: list[tuple[str, bool]] = []
    for table, _key, columns, where in SEALED_COLUMNS:
        sql = f"SELECT {', '.join(columns)}, sealed FROM {table}"
        for row in await raw_rows(store, sql + (f" WHERE {where}" if where else "")):
            *values, sealed = row
            assert isinstance(sealed, int)
            cells += [
                (v, bool(sealed & 1 << n)) for n, v in enumerate(values) if isinstance(v, str)
            ]
    return cells


async def raw_values(store: Store) -> list[str]:
    return [value for value, _sealed in await raw_cells(store) if value]


@pytest.fixture(params=["sqlite", "postgres"])
async def open_store(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Open]:
    if request.param == "sqlite":
        yield lambda cipher: SQLiteStore(tmp_path / "orin.db", cipher=cipher)
        return
    if not DSN:
        pytest.skip("TEST_DATABASE_URL not set")
    schema = f"orin_test_{uuid.uuid4().hex[:12]}"
    connection = await asyncpg.connect(DSN, statement_cache_size=0)
    await connection.execute(f'CREATE SCHEMA "{schema}"')
    opened: list[PostgresStore] = []

    dsn = DSN

    def make(cipher: Cipher) -> Store:
        store = PostgresStore(dsn, server_settings={"search_path": schema}, cipher=cipher)
        opened.append(store)
        return store

    try:
        yield make
    finally:
        for store in opened:
            await store.close()
        await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await connection.close()


async def fill(store: Store) -> None:
    await store.add_note("owner", SECRET_NOTE)
    await store.save_conversation(
        "c1", SECRET_PROMPT, SECRET_ANSWER, {"target": "muse-spark"}, [{"output": SECRET_ANSWER}]
    )
    await store.replace_profile({"name": "Synthetic Ada"})
    await store.put_vault_file("notes/gate.md", "sha", [SECRET_NOTE])


SECRET_JOBS = '[{"id": "j1", "prompt": "Summarise the synthetic oncology letter"}]'
SECRET_REPLY = '{"reply": "The synthetic scan was clear."}'
SECRET_REMINDERS = '[{"id": "r1", "text": "Synthetic gate code 4471"}]'
SECRET_CV = '{"markdown": "- Synthetic staff engineer at Plum Street Labs"}'
SECRET_APPLICATIONS = '[{"id": "a1", "title": "Synthetic role at Plum Street Labs"}]'


async def fill_work(store: Store) -> None:
    """A finished handoff (with a plan, progress and outcome), a job and a reminder."""
    await store.create_agent("a1", "Coder", "hash-a1", ["read", "write"], [])
    await store.create_handoff("h1", "a1", SECRET_PROMPT, "synthetic route reason", [])
    await store.take_handoffs("a1")
    await store.add_handoff_progress("a1", "h1", "synthetic progress: read the letter")
    await store.hold_for_approval("a1", "h1", 1, {"plan": "synthetic plan"})
    await store.decide_approval("h1", {"state": "approved", "plan": "synthetic plan"}, 1)
    await store.complete_handoff(
        "a1", "h1", SECRET_ANSWER, outcome={"summary": "synthetic summary"}
    )
    await store.kv_set("jobs", SECRET_JOBS)
    await store.kv_set("job:j1:last", SECRET_REPLY)
    await store.kv_set("reminders", SECRET_REMINDERS)
    await store.kv_set("cv", SECRET_CV)
    await store.kv_set("cv:proposal", SECRET_CV)
    await store.kv_set("applications", SECRET_APPLICATIONS)
    await store.kv_set("application:a1:draft", SECRET_CV)
    await store.kv_set("telegram:voice:1", "on")
    # The owner's rating note, an outside agent's question (#65) and an A2A answer (#67).
    await store.rate_handoff("h1", "poor", "synthetic rating note")
    await store.create_handoff("h2", "a1", "synthetic task two", "synthetic reason", [])
    remote = {"agent_id": "a1", "assignment": 1, "question": "synthetic question"}
    await store.start_remote("h2", "a1", 1, "t1", "c1", remote)
    await store.kv_set("a2a-task:a1:t1", '{"answer": "synthetic A2A answer"}')


async def test_with_a_key_the_database_holds_no_plain_text(open_store: Open):
    store = open_store(Cipher([NEW_KEY]))
    await fill(store)
    [fact] = await store.facts("note", 10)
    edited = await store.update_fact(fact.id, SECRET_NOTE + " (new)", "owner")

    await fill_work(store)
    cells = await raw_cells(store)
    [conversation] = await store.recent_conversations(1, source="orin")

    assert cells and all(sealed for value, sealed in cells if value)
    assert not any("synthetic" in value.casefold() for value, _sealed in cells)
    assert edited is not None and edited.text == SECRET_NOTE + " (new)"
    assert (conversation.prompt, conversation.response) == (SECRET_PROMPT, SECRET_ANSWER)
    assert conversation.steps == [{"output": SECRET_ANSWER}]
    assert await store.profile() == {"name": "Synthetic Ada"}


async def test_sealed_memory_is_still_searchable(open_store: Open):
    store = open_store(Cipher([NEW_KEY]))
    await fill(store)

    found = await store.search_memory("PLUM street", 10)
    answered = await store.search_memory("scan was clear", 10)
    feed = await store.feed_after(0, "nobody", 10)

    assert {item.kind for item in found} == {"note", "vault"}
    assert [item.body["note"] for item in found if item.kind == "note"] == [SECRET_NOTE]
    assert [item.body.get("response") for item in answered] == [SECRET_ANSWER]
    assert [item.body.get("note") or item.body["prompt"] for item in feed] == [
        SECRET_NOTE,
        SECRET_PROMPT,
    ]


async def test_sealed_older_facts_still_match_by_word(open_store: Open):
    store = open_store(Cipher([NEW_KEY]))
    await store.add_note("owner", SECRET_NOTE)
    await store.add_note("owner", "A sealed synthetic note")

    found = await store.matching_facts(["street", "absent"], 5)

    assert [fact.text for fact in found] == [SECRET_NOTE]
    assert await store.matching_facts([], 5) == []


async def test_without_a_key_old_text_reads_and_sealed_text_refuses(open_store: Open):
    plain = open_store(PLAIN)
    await fill(plain)
    sealed = open_store(Cipher([NEW_KEY]))
    await sealed.add_note("owner", "A sealed synthetic note")

    readable = await plain.search_memory("Plum Street", 10)

    assert [item.body.get("note") for item in readable if item.kind == "note"] == [SECRET_NOTE]
    with pytest.raises(Unreadable):
        await plain.facts("note", 10)
    # Mixed rows read fine with the key: old plain rows as they are, new ones opened.
    assert {f.text for f in await sealed.facts("note", 10)} == {
        SECRET_NOTE,
        "A sealed synthetic note",
    }


async def test_the_api_says_how_to_open_sealed_memory_when_no_key_does(
    orchestrator: Orchestrator,
):
    # A row sealed with a key this server wasn't started with.
    sealed = SQLiteStore(orchestrator.settings.database_path, cipher=Cipher([NEW_KEY]))
    await sealed.add_note("owner", "A sealed synthetic note")
    app.state.orchestrator = orchestrator

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/memory")

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Stored memory is sealed. Set ORIN_ENCRYPTION_KEY, or add the old key to"
        " ORIN_OLD_ENCRYPTION_KEYS."
    }


async def test_rotation_seals_plain_rows_and_moves_old_keys_to_the_new_one(open_store: Open):
    await fill(open_store(PLAIN))
    first = await open_store(Cipher([OLD_KEY])).reseal()
    rotating = open_store(Cipher([NEW_KEY, OLD_KEY]))

    moved = await rotating.reseal()
    again = await rotating.reseal()
    new_only = open_store(Cipher([NEW_KEY]))
    old_only = open_store(Cipher([OLD_KEY]))

    assert first == moved > 0
    assert again == 0
    assert [f.text for f in await new_only.facts("note", 10)] == [SECRET_NOTE]
    assert not any("synthetic" in v.casefold() for v in await raw_values(new_only))
    with pytest.raises(Unreadable):
        await old_only.facts("note", 10)


async def test_handoffs_jobs_and_reminders_read_back_through_the_seal(open_store: Open):
    store = open_store(Cipher([NEW_KEY]))
    await fill_work(store)

    handoff = await store.handoff("h1")
    [progress] = await store.handoff_progress("h1")
    swapped = await store.kv_swap("jobs", SECRET_JOBS, "[]")
    stale = await store.kv_swap("jobs", SECRET_JOBS, "[1]")

    assert handoff is not None
    assert (handoff.task, handoff.reason) == (SECRET_PROMPT, "synthetic route reason")
    assert handoff.approval == {"state": "approved", "plan": "synthetic plan"}
    assert handoff.outcome == {"summary": "synthetic summary"}
    assert await store.handoff_result("h1") == SECRET_ANSWER
    assert progress.note == "synthetic progress: read the letter"
    assert (swapped, stale) == (True, False)
    assert await store.kv_get("jobs") == "[]"
    assert await store.kv_get("job:j1:last") == SECRET_REPLY
    assert await store.kv_get("reminders") == SECRET_REMINDERS
    assert await store.kv_get("cv") == await store.kv_get("cv:proposal") == SECRET_CV
    assert await store.kv_get("applications") == SECRET_APPLICATIONS
    assert await store.kv_get("application:a1:draft") == SECRET_CV
    # A marker isn't private: it stays as it is, so it can still be compared in SQL.
    assert await raw_rows(store, "SELECT value FROM kv WHERE key = 'telegram:voice:1'") == [("on",)]


async def test_plain_text_that_looks_sealed_still_reads_and_seals(open_store: Open):
    lookalike = "orin:sealed:not a token, just what the owner typed"
    plain = open_store(PLAIN)
    await plain.add_note("owner", lookalike)
    await plain.kv_set("jobs", lookalike)

    keyed = open_store(Cipher([NEW_KEY]))
    before = [f.text for f in await keyed.facts("note", 10)]
    sealed = await keyed.reseal()

    assert before == [lookalike] and sealed > 0
    assert [f.text for f in await keyed.facts("note", 10)] == [lookalike]
    assert await keyed.kv_get("jobs") == lookalike
    assert all(is_sealed for value, is_sealed in await raw_cells(keyed) if value)


async def test_old_keys_alone_still_find_sealed_memory(open_store: Open):
    await fill(open_store(Cipher([OLD_KEY])))
    retired = open_store(Cipher.from_settings(keys(None, OLD_KEY)))

    found = await retired.search_memory("plum street", 10)

    assert [item.body["note"] for item in found if item.kind == "note"] == [SECRET_NOTE]


async def test_compacting_leaves_no_plain_text_in_active_storage(open_store: Open):
    await fill(open_store(PLAIN))
    await fill_work(open_store(PLAIN))
    keyed = open_store(Cipher([NEW_KEY]))
    unsealed = await storage_marker(keyed)
    await keyed.reseal()
    resealed = await storage_marker(keyed)

    await keyed.compact()

    after = await storage_marker(keyed)
    if isinstance(keyed, SQLiteStore):
        assert isinstance(unsealed, bytes) and isinstance(after, bytes)
        assert b"Plum Street" in unsealed
        assert not any(word in after for word in (b"Plum Street", b"oncology", b"ynthetic"))
    else:
        assert resealed != after  # VACUUM FULL wrote each table to new files


async def storage_marker(store: Store) -> object:
    """SQLite: the database file's bytes (with its write-ahead log); Postgres: the files
    each sealed table is stored in."""
    if isinstance(store, SQLiteStore):
        files = [store.path, store.path.with_name(store.path.name + "-wal")]
        return b"".join(f.read_bytes() for f in files if f.exists())
    tables = [table for table, *_ in SEALED_COLUMNS]
    return await raw_rows(
        store, "SELECT " + ", ".join(f"pg_relation_filepath('{t}')" for t in tables)
    )


def test_a_cipher_with_no_key_passes_text_through():
    assert PLAIN.seal("hello") == "hello"
    assert PLAIN.open("hello", sealed=False) == "hello"
    assert not PLAIN.on and Cipher([NEW_KEY]).on


def test_a_sealed_value_no_key_opens_fails_closed():
    with pytest.raises(Unreadable):
        Cipher([NEW_KEY]).open("orin:sealed:not a token", sealed=True)
    with pytest.raises(Unreadable):
        PLAIN.open(Cipher([NEW_KEY]).seal("text"), sealed=True)


def keys(current: str | None, old: str | None = None) -> Settings:
    return Settings.model_validate(
        {"orin_encryption_key": current, "orin_old_encryption_keys": old}
    )


def test_old_keys_alone_read_but_never_seal():
    sealed = Cipher([OLD_KEY]).seal(SECRET_NOTE)
    retired = Cipher.from_settings(keys(None, OLD_KEY))

    assert not retired.on and retired.can_read_sealed
    assert retired.open(sealed, sealed=True) == SECRET_NOTE
    assert retired.seal("new text") == "new text"
    with pytest.raises(NoKey):
        retired.reseal(sealed, sealed=True)


async def test_rotation_moves_the_calendar_access_to_the_new_key(open_store: Open):
    store = open_store(PLAIN)
    await store.kv_set(TOKEN_KEY, seal(keys(OLD_KEY), "synthetic-refresh-token"))

    assert await reseal_token(store, keys(NEW_KEY, OLD_KEY))

    assert unseal(keys(NEW_KEY), await store.kv_get(TOKEN_KEY) or "") == "synthetic-refresh-token"


async def test_rotation_without_a_calendar_has_nothing_to_move(open_store: Open):
    assert not await reseal_token(open_store(PLAIN), keys(NEW_KEY, OLD_KEY))

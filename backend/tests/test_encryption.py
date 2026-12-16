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

from orin.calendar import TOKEN_KEY, reseal_token
from orin.config import Settings
from orin.crypto import PLAIN, SEALED, Cipher, Unreadable, seal, unseal
from orin.db import SEALED_COLUMNS, PostgresStore, SQLiteStore, Store

DSN = os.environ.get("TEST_DATABASE_URL")
OLD_KEY = Fernet.generate_key().decode()
NEW_KEY = Fernet.generate_key().decode()
# Synthetic text that must never show up in the database once a key is set.
SECRET_NOTE = "Plum Street gate code is synthetic 4471"
SECRET_PROMPT = "What did the synthetic oncology letter say?"
SECRET_ANSWER = "It said the synthetic scan was clear."

# Opens a store with a cipher, and reads every sealed column's raw stored values.
Open = Callable[[Cipher], Store]


async def raw_values(store: Store) -> list[str]:
    values: list[str] = []
    for table, _key, columns in SEALED_COLUMNS:
        sql = f"SELECT {', '.join(columns)} FROM {table}"
        if isinstance(store, SQLiteStore):
            with sqlite3.connect(store.path) as db:
                rows = db.execute(sql).fetchall()
        else:
            assert isinstance(store, PostgresStore)
            pool = await store._get_pool()  # pyright: ignore[reportPrivateUsage]
            rows = [tuple(row) for row in await pool.fetch(sql)]
        values += [value for row in rows for value in row if value]
    return values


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


async def test_with_a_key_the_database_holds_no_plain_text(open_store: Open):
    store = open_store(Cipher([NEW_KEY]))
    await fill(store)
    [fact] = await store.facts("note", 10)
    edited = await store.update_fact(fact.id, SECRET_NOTE + " (new)", "owner")

    stored = await raw_values(store)
    [conversation] = await store.recent_conversations(1)

    assert stored and all(value.startswith(SEALED) for value in stored)
    assert not any("synthetic" in value.casefold() for value in stored)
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


def test_a_cipher_with_no_key_passes_text_through():
    assert PLAIN.seal("hello") == "hello"
    assert PLAIN.open("hello") == "hello"
    assert not PLAIN.on and Cipher([NEW_KEY]).on


def keys(current: str | None, old: str | None = None) -> Settings:
    return Settings.model_validate(
        {"orin_encryption_key": current, "orin_old_encryption_keys": old}
    )


def test_old_keys_alone_read_but_never_seal():
    sealed = Cipher([OLD_KEY]).seal(SECRET_NOTE)
    retired = Cipher.from_settings(keys(None, OLD_KEY))

    assert not retired.on
    assert retired.open(sealed) == SECRET_NOTE
    assert retired.seal("new text") == "new text"
    assert retired.reseal(sealed) == sealed


async def test_rotation_moves_the_calendar_access_to_the_new_key(open_store: Open):
    store = open_store(PLAIN)
    await store.kv_set(TOKEN_KEY, seal(keys(OLD_KEY), "synthetic-refresh-token"))

    assert await reseal_token(store, keys(NEW_KEY, OLD_KEY))

    assert unseal(keys(NEW_KEY), await store.kv_get(TOKEN_KEY) or "") == "synthetic-refresh-token"


async def test_rotation_without_a_calendar_has_nothing_to_move(open_store: Open):
    assert not await reseal_token(open_store(PLAIN), keys(NEW_KEY, OLD_KEY))

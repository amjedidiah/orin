"""Seal Orin's memory and conversations with the current encryption key.

Run from `backend/` with every Orin process that writes to the database stopped (the server,
the Telegram bot, scheduled jobs, local runners): a running process keeps the key it started
with, and could write with the old key after this finishes, or put back a Google connection
(Calendar, Gmail or Google Docs) that changed meanwhile.

    uv run python scripts/rotate_key.py

To set a key for the first time, stop those writers and run this with ORIN_ENCRYPTION_KEY set.
To rotate, stop those writers, put the new key in ORIN_ENCRYPTION_KEY and the old one in
ORIN_OLD_ENCRYPTION_KEYS (comma separate several), then run this. After it succeeds, remove
ORIN_OLD_ENCRYPTION_KEYS and restart Orin with the new key.

Text written before a key was set is sealed too, and text the current key already sealed is left
as it is, so running it twice is safe. The stored access of each connected Google product
(Calendar, Gmail, Google Docs) moves to the new key too, so it keeps working once the old key is
gone, and so does each outside agent's credential. Last, the database's storage is rewritten
(SQLite: VACUUM; PostgreSQL: VACUUM FULL), so the text the rows held before sealing is gone from
its active files. Copies made before then
(backups, replicas, archived write-ahead logs, an old SQLite journal) still hold it: see "What
stays private" in the README.
"""

import asyncio
import sys

from orin import calendar, gmail, google, google_docs, remote
from orin.config import get_settings
from orin.crypto import Cipher, Unreadable
from orin.db import make_store


async def main() -> int:
    settings = get_settings()
    cipher = Cipher.from_settings(settings)
    if not cipher.on:
        print("Set ORIN_ENCRYPTION_KEY first.", file=sys.stderr)
        return 1
    url = settings.database_url.get_secret_value() if settings.database_url else None
    store = make_store(url, settings.database_path, cipher=cipher)
    try:
        changed = await store.reseal()
        products = (calendar.PRODUCT, gmail.PRODUCT, google_docs.PRODUCT)
        resealed = [p.name for p in products if await google.reseal_token(p, store, settings)]
        credentials = await remote.reseal_credentials(store, settings)
        await store.compact()
    except Unreadable as error:
        print(f"Stopped: {error}. Add the key that sealed it to ORIN_OLD_ENCRYPTION_KEYS.")
        return 1
    finally:
        close = getattr(store, "close", None)
        if close is not None:
            await close()
    print(f"Sealed {changed} rows with the current key, and rewrote the database's storage.")
    for name in resealed:
        print(f"Sealed the {name} access with the current key.")
    if credentials:
        print(f"Sealed {credentials} outside agents' credentials with the current key.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

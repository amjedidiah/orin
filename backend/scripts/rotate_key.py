"""Seal Orin's memory and conversations with the current encryption key.

Run from `backend/` after setting a key for the first time, or after moving to a new one:

    uv run python scripts/rotate_key.py

To rotate: make a new key, set ORIN_ENCRYPTION_KEY to it and ORIN_OLD_ENCRYPTION_KEYS to the
old one (comma separate several), run this, then remove ORIN_OLD_ENCRYPTION_KEYS. Text written
before a key was set is sealed too, and text the current key already sealed is left as it is,
so running it twice is safe. A connected Google Calendar's stored access moves to the new key
too, so it keeps working once the old key is gone.
"""

import asyncio
import sys

from orin.calendar import reseal_token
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
        calendar = await reseal_token(store, settings)
    except Unreadable as error:
        print(f"Stopped: {error}. Add the key that sealed it to ORIN_OLD_ENCRYPTION_KEYS.")
        return 1
    finally:
        close = getattr(store, "close", None)
        if close is not None:
            await close()
    print(f"Sealed {changed} rows with the current key.")
    if calendar:
        print("Sealed the Google Calendar access with the current key.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

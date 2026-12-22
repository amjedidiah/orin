"""A list of records kept as one JSON value in the key-value store, changed atomically.

Jobs, reminders and the job search's applications are each one such list. A change reads the
list, applies a function to it and writes it back only if nobody changed it meanwhile
(`Store.kv_swap`); otherwise it reads again and redoes the change, so two changes at once never
undo each other.
"""

import json
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from orin.db import Store

SWAP_TRIES = 20


async def load_list[T](store: Store, key: str, item: Callable[..., T]) -> list[T]:
    raw = await store.kv_get(key)
    return [item(**fields) for fields in json.loads(raw)] if raw else []


async def change_list[T](
    store: Store,
    key: str,
    item: Callable[..., T],
    change: Callable[[list[T]], list[T] | None],
    busy: Callable[[], Exception],
) -> bool:
    """Apply `change` to the list atomically. False if `change` returned None (nothing to do);
    raises `busy()` if the list kept changing underneath."""
    for _ in range(SWAP_TRIES):
        raw = await store.kv_get(key)
        items = [item(**fields) for fields in json.loads(raw)] if raw else []
        changed = change(items)
        if changed is None:
            return False
        if await store.kv_swap(key, raw, json.dumps([_fields(i) for i in changed])):
            return True
    raise busy()


def _fields(record: Any) -> dict[str, Any]:
    return asdict(record)

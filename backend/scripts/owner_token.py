"""Owner access tokens for scripts, the CLI and apps: make one (printed once), list, revoke.

Run from `backend/`:

    uv run python scripts/owner_token.py add "laptop cli"
    uv run python scripts/owner_token.py list
    uv run python scripts/owner_token.py revoke owner-1a2b3c4d

A client sends the token as `Authorization: Bearer <token>`. It opens the same routes as the
owner's browser session. Uses the same database as the app: local SQLite, or Postgres when
DATABASE_URL is set.
"""

import argparse
import asyncio

from orin.config import get_settings
from orin.db import PostgresStore, make_store
from orin.mcp_server import hash_token
from orin.owner_tokens import new_owner_token, owner_token_id


async def main() -> None:
    parser = argparse.ArgumentParser(description="Manage owner access tokens.")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="make a token and print it once")
    add.add_argument("name", help="what it is for, such as 'laptop cli'")
    commands.add_parser("list", help="list tokens")
    revoke = commands.add_parser("revoke", help="revoke a token")
    revoke.add_argument("token_id")
    args = parser.parse_args()

    settings = get_settings()
    url = settings.database_url.get_secret_value() if settings.database_url else None
    store = make_store(url, settings.database_path)
    try:
        if args.command == "add":
            token = new_owner_token()
            made = await store.create_owner_token(owner_token_id(), args.name, hash_token(token))
            print(f"owner token: {made.id} ({made.name})")
            print(f"token (shown once, keep it in your client's config): {token}")
        elif args.command == "list":
            for token in await store.list_owner_tokens():
                state = "revoked" if token.revoked_at else "active"
                print(f"{token.id}\t{token.name}\t{state}\tlast used {token.last_used_at or '-'}")
        elif args.command == "revoke":
            revoked = await store.revoke_owner_token(args.token_id)
            print("revoked" if revoked else "no active token with that id")
    finally:
        if isinstance(store, PostgresStore):
            await store.close()


if __name__ == "__main__":
    asyncio.run(main())

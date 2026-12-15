"""Connected agents: create one (prints its token once), list them, or revoke one.

Run from `backend/`:

    uv run python scripts/agent.py add "Muse Code" --write
    uv run python scripts/agent.py list
    uv run python scripts/agent.py revoke muse-code-1a2b

Uses the same database as the app: local SQLite, or Postgres when DATABASE_URL is set.
"""

import argparse
import asyncio
import re
import secrets

from orin.config import get_settings
from orin.db import PostgresStore, make_store
from orin.handoffs import release_agent
from orin.mcp_server import READ_SCOPE, WRITE_SCOPE, hash_token, new_token


def agent_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "agent"
    return f"{slug[:32]}-{secrets.token_hex(2)}"


async def main() -> None:
    parser = argparse.ArgumentParser(description="Manage the agents connected to Orin.")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="create an agent and print its token once")
    add.add_argument("name")
    add.add_argument("--write", action="store_true", help="allow writes (default: read-only)")
    add.add_argument("--strength", action="append", default=[], help="repeatable")
    commands.add_parser("list", help="list agents")
    strengths = commands.add_parser(
        "strengths", help="set what an agent is good at (the router reads it)"
    )
    strengths.add_argument("agent_id")
    strengths.add_argument("--strength", action="append", required=True, help="repeatable")
    revoke = commands.add_parser("revoke", help="revoke an agent's token")
    revoke.add_argument("agent_id")
    args = parser.parse_args()

    settings = get_settings()
    url = settings.database_url.get_secret_value() if settings.database_url else None
    store = make_store(url, settings.database_path)
    try:
        if args.command == "add":
            token = new_token()
            scopes = [READ_SCOPE, WRITE_SCOPE] if args.write else [READ_SCOPE]
            agent = await store.create_agent(
                agent_id(args.name), args.name, hash_token(token), scopes, args.strength
            )
            print(f"agent: {agent.id} ({' '.join(agent.scopes)})")
            print(f"token (shown once, store it in your agent's config): {token}")
        elif args.command == "list":
            for agent in await store.list_agents():
                state = "revoked" if agent.revoked_at else " ".join(agent.scopes)
                print(f"{agent.id}\t{agent.name}\t{state}\tlast seen {agent.last_seen_at or '-'}")
        elif args.command == "strengths":
            updated = await store.update_agent_strengths(args.agent_id, args.strength)
            print("updated" if updated else "no agent with that id")
        elif args.command == "revoke":
            if await store.agent(args.agent_id) is None:
                print("no agent with that id")
            else:
                revoked = await store.revoke_agent(args.agent_id)
                print("revoked" if revoked else "already revoked")
                # Also on a retry: whatever the last run didn't move on is moved now.
                moved = await release_agent(store, args.agent_id)
                print(f"moved {len(moved)} unfinished handoff(s) on")
    finally:
        if isinstance(store, PostgresStore):
            await store.close()


if __name__ == "__main__":
    asyncio.run(main())

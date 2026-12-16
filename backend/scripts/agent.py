"""Connected agents: create one (prints its token once), list them, or revoke one; and the
roles that decide which agent takes which work, under which limits.

Run from `backend/`:

    uv run python scripts/agent.py add "Muse Code" --write
    uv run python scripts/agent.py list
    uv run python scripts/agent.py revoke muse-code-1a2b
    uv run python scripts/agent.py define-role coding --description "Changes code" \
        --preferred codex-1a2b --setup "high reasoning effort" --action "edit the repo" \
        --timeout 60 --max-steps 20 --max-cost 5
    uv run python scripts/agent.py set-role codex-1a2b coding
    uv run python scripts/agent.py roles
    uv run python scripts/agent.py define-role coding --allow-command "npm test" \
        --allow-command "git diff *" --allow-path "src/**" --needs-approval
    uv run python scripts/agent.py settings coding

Uses the same database as the app: local SQLite, or Postgres when DATABASE_URL is set.
"""

import argparse
import asyncio
import json
import re
import secrets

from orin.config import get_settings
from orin.crypto import Cipher
from orin.db import PostgresStore, make_store
from orin.guardrails import claude_settings, codex_config, codex_rules
from orin.handoffs import release_agent
from orin.mcp_server import READ_SCOPE, WRITE_SCOPE, hash_token, new_token
from orin.roles import ROLE_NAME, Role, load_roles, save_roles


def allowlist(items: list[str] | None) -> str:
    if items is None:
        return "any"
    return ", ".join(items) or "none"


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
    set_role = commands.add_parser(
        "set-role", help="give an agent a role (it then takes only that role's work)"
    )
    set_role.add_argument("agent_id")
    set_role.add_argument("role", help="a defined role, or 'none' for any work")
    commands.add_parser("roles", help="list roles and their agents")
    define = commands.add_parser("define-role", help="add a role, or replace one")
    define.add_argument("name", help="lowercase letters, digits and dashes")
    define.add_argument("--description", default="")
    define.add_argument("--preferred", help="agent id picked first for this role")
    define.add_argument("--setup", default="", help="how the agent should run it")
    define.add_argument("--action", action="append", default=[], help="repeatable")
    define.add_argument("--timeout", type=int, help="minutes per assignment")
    define.add_argument("--max-steps", type=int, help="progress reports allowed")
    define.add_argument("--max-cost", type=float, help="US dollars allowed")
    define.add_argument(
        "--allow-command",
        action="append",
        help="a command the role may run, `*` for anything (repeatable; default: no limit)",
    )
    define.add_argument(
        "--allow-path",
        action="append",
        help="files the role may change, gitignore-style (repeatable; default: no limit)",
    )
    define.add_argument("--no-commands", action="store_true", help="the role runs no commands")
    define.add_argument("--no-writes", action="store_true", help="the role changes no files")
    define.add_argument(
        "--needs-approval",
        action="store_true",
        help="hold each handoff until you approve the agent's plan",
    )
    agent_settings = commands.add_parser(
        "settings", help="print Claude Code and Codex settings that enforce a role"
    )
    agent_settings.add_argument("role")
    agent_settings.add_argument(
        "--only",
        choices=["claude", "codex-config", "codex-rules"],
        help="print just one file, ready to save",
    )
    remove_role = commands.add_parser(
        "remove-role", help="delete a role (its agents become generalists)"
    )
    remove_role.add_argument("name")
    args = parser.parse_args()

    settings = get_settings()
    url = settings.database_url.get_secret_value() if settings.database_url else None
    store = make_store(url, settings.database_path, cipher=Cipher.from_settings(settings))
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
                role = agent.role or "any work"
                seen = agent.last_seen_at or "-"
                print(f"{agent.id}\t{agent.name}\t{state}\t{role}\tlast seen {seen}")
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
        elif args.command == "set-role":
            role = None if args.role == "none" else args.role
            if role is not None and role not in await load_roles(store):
                print(f"no role {role}; define it first with define-role")
            elif await store.set_agent_role(args.agent_id, role):
                print("updated")
            else:
                print("no agent with that id")
        elif args.command == "roles":
            agents = await store.list_agents()
            for name, role in (await load_roles(store)).items():
                members = [a.id for a in agents if a.role == name and a.revoked_at is None]
                limits = role.limits()
                print(
                    f"{name}\t{role.description or '-'}\tagents {', '.join(members) or '-'}"
                    f"\tpreferred {role.preferred_agent or '-'}"
                    f"\ttimeout {limits['timeout_minutes']}m"
                    f"\tsteps {role.max_steps or '-'}\tcost {role.max_cost_usd or '-'}"
                    f"\tcommands {allowlist(role.allowed_commands)}"
                    f"\tpaths {allowlist(role.allowed_paths)}"
                    f"\tapproval {'yes' if role.needs_approval else 'no'}"
                )
        elif args.command == "define-role":
            if not ROLE_NAME.match(args.name):
                parser.error("role names are lowercase letters, digits and dashes")
            if args.preferred and await store.agent(args.preferred) is None:
                parser.error(f"no agent {args.preferred}")
            for value, flag in ((args.timeout, "--timeout"), (args.max_steps, "--max-steps")):
                if value is not None and value < 1:
                    parser.error(f"{flag} must be at least 1")
            if args.max_cost is not None and args.max_cost <= 0:
                parser.error("--max-cost must be more than 0")
            if args.no_commands and args.allow_command:
                parser.error("--no-commands and --allow-command don't go together")
            if args.no_writes and args.allow_path:
                parser.error("--no-writes and --allow-path don't go together")
            roles = await load_roles(store)
            roles[args.name] = Role(
                name=args.name,
                description=args.description,
                preferred_agent=args.preferred,
                setup=args.setup,
                actions=args.action,
                timeout_minutes=args.timeout,
                max_steps=args.max_steps,
                max_cost_usd=args.max_cost,
                allowed_commands=[] if args.no_commands else args.allow_command,
                allowed_paths=[] if args.no_writes else args.allow_path,
                needs_approval=args.needs_approval,
            )
            await save_roles(store, roles)
            print(f"saved role {args.name}; new handoffs use it, current ones keep their limits")
        elif args.command == "settings":
            role = (await load_roles(store)).get(args.role)
            if role is None:
                print(f"no role {args.role}; define it first with define-role")
                return
            files = {
                "claude": (
                    ".claude/settings.json in the repository",
                    json.dumps(claude_settings(role), indent=2) + "\n",
                ),
                "codex-config": (
                    f"$CODEX_HOME/orin-{role.name}.config.toml, used with"
                    f" `codex --profile orin-{role.name}`",
                    codex_config(role),
                ),
                "codex-rules": (
                    f".codex/rules/orin-{role.name}.rules in the repository",
                    codex_rules(role),
                ),
            }
            if args.only:
                print(files[args.only][1], end="")
            else:
                for where, text in files.values():
                    print(f"=== Save as {where}\n{text}")
        elif args.command == "remove-role":
            roles = await load_roles(store)
            if roles.pop(args.name, None) is None:
                print("no role with that name")
            else:
                await save_roles(store, roles)
                for agent in await store.list_agents():
                    if agent.role == args.name:
                        await store.set_agent_role(agent.id, None)
                print(f"removed role {args.name}")
    finally:
        if isinstance(store, PostgresStore):
            await store.close()


if __name__ == "__main__":
    asyncio.run(main())

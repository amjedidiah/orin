# AGENTS.md

Guidance for coding agents working in this repository.

## Project

Orin routes each task to the best-fit AI model or agent, keeps one shared memory and prompt history, and falls back to a free open-weights model. Meta's Muse models do the routing, the model work and the memory.

Stack:

- `backend/`: Python 3.12 + FastAPI, managed with `uv`; package in `src/orin/`, tests in `tests/`
- `web/`: React + Vite + TypeScript, managed with `bun`; `/api/*` is proxied to the backend in development
- Models: Meta Model API (`https://api.meta.ai/v1`) through the `openai` SDK; Muse Spark Open on Baseten as the open-weights host
- Context store: SQLite via `aiosqlite` locally, Postgres (Neon) via `asyncpg` when `DATABASE_URL` is set
- MCP hub: `mcp` SDK (v2 `MCPServer`), stateless streamable HTTP at `/mcp`, one bearer token per agent (`backend/scripts/agent.py`)

## Commands

```sh
# backend/
uv sync
uv run orin                                            # dev server on :8000
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run pyright

# web/
bun install
bun run dev                                            # dev server on :5173
bun run lint && bun run test && bun run build
```

CI (`.github/workflows/ci.yml`) runs all of these on every push. Keep it green.

## Rules

- Commit or push only when the maintainer asks.
- Every commit message strictly follows Conventional Commits 1.0.0: `<type>(<optional scope>): <description>`, with `type` one of `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`; imperative, lowercase description, no trailing period; optional body and footers; `!` or a `BREAKING CHANGE:` footer for breaking changes.
- Keep `README.md` current with `main`. When a change adds, removes or changes what Orin does, how to run or deploy it, or a capability's status in the Progress table, update the README in the same change.
- After changing files, run a CodeRabbit review against `origin/main` (`coderabbit review --agent --base origin/main --include-untracked`) and fix every valid finding before asking the maintainer to commit. Report findings you judged invalid, with the reason.
- No AI or tool attribution in commits, PRs, code or docs (no co-author trailers, no "generated with" lines).
- Never commit secrets. Keys live in `.env`; `.env.example` holds empty placeholders.
- Planning files are gitignored on purpose. Never force-add ignored files.
- Talk to outside AI vendors only through their official APIs or protocols. No scraping, UI automation or private endpoints.
- Use only code, data and assets we have the rights to: permissively licensed dependencies and icons, no vendor logos.
- Use synthetic data for demos and tests. No real personal data.

## Deferred decisions

- Managed workers: agents pull handoffs over MCP, and the hosted Orin runs no workers of its own. The one planned exception is the CLI's local runner (#19), which runs agents already installed and signed in on your own machine, each connected only after you confirm it, under the guardrails in #14. Add a hosted worker runtime or a queue (Redis/RQ or Inngest) only when one of these holds: three or more worker types need ordering, retries or fan-out that pulled handoffs can't give; work must run with no external agent to pick it up; or Orin is hosted where long-running processes are allowed (self-hosting, #13). Vercel's serverless functions can't run them.
- WhatsApp: skipped for now. Its Business Platform requires a WhatsApp Business Account and a registered business phone number. Messages outside the 24-hour customer service window require approved templates and may incur per-message charges. The planned Telegram bot (#9) covers the same need through Telegram's free Bot API. Revisit if Telegram stops meeting that need.

## Model IDs

- Baseten: use `meta-models/muse-spark-open-1026`, not `meta-models/muse-spark-open` from Baseten's docs.
- Check every other model ID against Meta's official model list before using it.

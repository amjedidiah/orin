# Orin backend

Python + FastAPI. See the repository README for what Orin does.

```sh
uv sync                                  # install
cp .env.example .env                     # then fill in MODEL_API_KEY, and ORIN_OWNER_TOKEN or ORIN_LOCAL_OPEN=true
uv run orin serve                        # serve on http://127.0.0.1:8000
uv run pytest                            # tests
TEST_DATABASE_URL=postgresql://... uv run pytest   # also the Postgres tests (needs pgvector), as CI runs them
uv run orin --help                       # the command line client (see the repository README)
uv run ruff check . && uv run ruff format --check . && uv run pyright
uv run python scripts/smoke_spark.py     # one live Muse Spark call
uv run python scripts/smoke_open.py      # one live Muse Spark Open call on the open-weights hosts
uv run python scripts/smoke_byok.py      # one live call to your own model (BYOK_* in .env)
uv run python scripts/agent.py add "Muse Code" --write   # connect an agent to /mcp (token shown once)
uv run python scripts/agent.py list                     # see connected agents
uv run python scripts/agent.py strengths YOUR_AGENT_ID --strength "repo edits"   # use the id from list
uv run python scripts/agent.py revoke YOUR_AGENT_ID     # cut one off (ids come from list)
uv run python scripts/owner_token.py add "laptop cli"   # owner token for scripts and apps (shown once)
uv run python scripts/owner_token.py list               # see owner tokens and when each was last used
uv run python scripts/owner_token.py revoke owner-1a2b3c4d   # cut one off
uv run python scripts/eval_router.py     # live router accuracy on evals/router_cases.json
```

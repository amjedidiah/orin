# Orin

[![CI](https://github.com/amjedidiah/orin/actions/workflows/ci.yml/badge.svg)](https://github.com/amjedidiah/orin/actions/workflows/ci.yml)

> From the Yoruba word _orín_ (song, harmony). Many voices, one coherent melody.

You talk to Orin. Orin picks the best-fit AI model or agent for each task, sends the work with everything it needs to know, and brings the answer back, falling back to a free model when no paid one is available.

**Status:** in progress.

## What Orin does

- **Holds your context and prompts.** One memory and one prompt history across every model and agent you use, so you never re-explain yourself when you switch.
- **Picks the best-fit model or agent for each task.** Meta's Muse models decide where each task goes and what context it needs. Muse Spark handles reasoning, code and long writing, Muse Spark Open handles quick answers and summaries, and Muse Image draws images from a prompt that a text model writes first. You can also add your own model through an OpenAI-compatible streaming Chat Completions API. Every answer shows where it went and why.
- **Hands work to your agents.** Tasks that need an agent's own tools, such as editing your repository in Cursor, become handoffs over MCP. Connected agents can pick up tasks, report progress and send results back. If you report a usage limit or revoke an agent's token, Orin moves its unfinished work and progress notes to the next available agent. The task waits if no agent is available.
- **Falls back to a free model.** When no paid model or agent is available, Orin answers with Muse Spark Open, an open-weights model.
- **Works with agents that accept custom MCP servers.** It is designed for persistent agents such as xAI's Grok Bot, OpenAI's dots and Meta's Muse, but not yet tested with them; what each can do depends on the vendor's plan (see [Muse and dots](#muse-and-dots)).

## Progress

| Capability                                                            | Stage | Status  |
| --------------------------------------------------------------------- | ----- | ------- |
| Route each request to the best-fit Meta model and answer through Orin | 1     | Done    |
| Prompt history for everything that passes through Orin                | 1     | Done    |
| Free fallback to Muse Spark Open                                      | 1     | Done    |
| Shared memory and prompt history over MCP with connected agents       | 2     | Done    |
| Agent handoffs with automatic pickup and completion                   | 2     | Done    |
| Memory summaries on open weights and chat history import              | 3     | Planned |
| Model and agent availability and handoff status on the board          | 3     | Done    |
| Memory editor in the web app and CLI, used as context for answers    | 3     | Done    |
| Voice input, installable web app, iPhone Shortcut                     | 3     | Done    |
| Command line client with a local model fallback                       | 3     | Done    |
| Search memory by meaning, and sync notes from allowed folders         | 3     | Done    |
| Secrets redacted and health facts withheld from models and agents     | 3     | Done    |
| Memory and conversations encrypted at rest                            | 3     | Done    |
| Telegram bot with voice notes, files and `/run` handoffs             | 4     | Done    |
| Agent roles, with time, step and cost limits on each handoff          | 4     | Done    |
| Scheduled jobs, with results in history or on Telegram                | 4     | Done    |
| Guardrails: allowlists per role, plan approval and breach flags       | 4     | Done    |
| Reminders and Google Calendar, from chat, Telegram, the CLI and MCP   | 4     | Done    |
| Find local agents and models, and run handoffs with them              | 4     | Done    |
| Read Gmail and Google Docs, read only, for the job search             | 5     | Done    |
| Master CV from an upload, Google Docs or Gmail, reviewed before use   | 5     | Done    |
| Job preferences, and openings from official job board APIs            | 5     | Done    |
| Scheduled job search with scored openings and drafts to review        | 5     | Done    |
| Muse and dots read the CV over MCP (designed for, not yet tested)     | 5     | Planned |
| Outside agents added from their A2A Agent Card, with an Agents panel  | 6     | Done    |
| Trust levels: held writes, sharing rules, expiring tokens, agent limits | 6   | Done    |
| Hand work to outside agents over A2A, with push updates and polling   | 6     | Done    |
| Agents' track record, owner ratings and activity                       | 6     | Done    |
| Orin as an A2A agent other agents can ask questions (off by default)   | 6     | Done    |

## Run it locally

You need [uv](https://docs.astral.sh/uv/) for the backend and [Bun](https://bun.sh/) for the web app.

From the repository root, start the backend in one terminal.

```sh
cd backend
uv sync
cp .env.example .env      # set MODEL_API_KEY and either ORIN_OWNER_TOKEN or ORIN_LOCAL_OPEN=true
uv run orin serve         # http://127.0.0.1:8000
```

For the Muse Spark Open fallback, set `BASETEN_BASE_URL` and `BASETEN_API_KEY` or `MODAL_BASE_URL` and `MODAL_API_KEY` in `backend/.env`.

From the repository root, start the web app in a second terminal.

```sh
cd web
bun install
bun run dev               # http://localhost:5173, proxies /api to the backend
```

Orin stores its data in SQLite under `backend/data` by default, or in Postgres when `DATABASE_URL` is set. See [backend/README.md](backend/README.md) and [web/README.md](web/README.md) for tests, checks and smoke scripts.

## Connect an agent

Run these commands from `backend/`. For a hosted instance, set `DATABASE_URL` to the same Postgres database the API uses. Replace `YOUR_AGENT_ID` with the ID from `list`.

```sh
uv run python scripts/agent.py add "Cursor" --write   # prints the token once
uv run python scripts/agent.py list
uv run python scripts/agent.py strengths YOUR_AGENT_ID --strength "repo edits"
uv run python scripts/agent.py revoke YOUR_AGENT_ID
```

To connect, configure a Streamable HTTP MCP server in your client. Use `http://127.0.0.1:8000/mcp` locally or append `/mcp` to your deployed HTTPS URL. Configure the `Authorization: Bearer <token>` header with the token printed by `add`. Keep the token in your client's private configuration.

A read-only agent can search memory and read recent conversations. With `--write`, it can also save notes, log conversations and take handoffs. The router reads an agent's strengths when it decides which tasks to hand it.

### Add an outside agent from its Agent Card

An outside agent is one someone else runs. Instead of connecting to Orin, it publishes an A2A Agent Card, usually at `/.well-known/agent-card.json`, that says where to reach it. Add one from the **Agents** button on the board, or:

```sh
orin agents add-card https://agent.example                 # through your Orin, after a preview
uv run python scripts/agent.py add-card https://agent.example --name Atlas   # backend/, straight to the database
```

Orin reads the card over HTTPS, only from a host on a public address, at most 64 KB, and follows redirects only within the same host. Before anything is saved it shows you the card: its endpoint, publisher, skills and sign-in schemes, whether it is signed and whether the signature checks out against the keys its `jku` names, and warnings worth a look, such as an endpoint on another host than the card (which needs your explicit yes), characters that don't show, names that mix alphabets, a very long description or missing fields. A valid signature only proves the card wasn't changed since its publisher signed it, not that the publisher is trustworthy.

A card is written by its publisher, so Orin never follows it and never passes it to the router. You pick the agent's strengths from the card's skill names and tags, or write your own, and only those reach the router, as with your own agents. A style note you write shows on the board and is never sent anywhere. **Check card again** reads the card once more; when it changed, the board shows what changed, and the card, endpoint and strengths you accepted stay until you accept the new one. Remove an outside agent with **Revoke**.

The API routes are `POST /api/agents/cards/preview`, `POST /api/agents` with `card_url`, `PATCH /api/agents/{id}`, `POST /api/agents/{id}/card/refresh` and `/card/accept`, and `DELETE /api/agents/{id}/card/pending`.

### Trust levels and limits

Every agent is either your **own** (Claude Code, Codex, Cursor: trusted like you, exactly as before) or **outside** (run by someone else, whether it connects over MCP or Orin calls it over A2A). An agent added from a card is always outside. Make an MCP agent outside when you add it (`scripts/agent.py add NAME --write --outside`, or `"trust": "outside"` in `POST /api/agents`) or later (`orin agents trust ID outside`, the Agents panel, or `PATCH /api/agents/{id}`).

An outside agent works behind a boundary both ways:

- **What it writes waits for you.** Its `remember` notes, logged conversations and handoff results are kept from every model, agent, search and embeddings provider until you accept them in the Memory panel (a **Held for review** list, counted on the Memory button) or with `orin memory held`, `orin memory accept ID` and `orin memory reject ID`. Rejecting a note deletes it; rejecting a conversation keeps it in your own history, away from models and agents for good. You see a handoff's result on the board at once either way. Its progress notes aren't passed to the next agent if the work moves on.
- **It reads only what you share.** Nothing by default. `orin agents share ID --memory --profile --conversations --vault` (or the panel) turns on remembered facts (when it reads memory and with its handoffs), your profile, recent conversations and synced notes. Outside agents never get the `ops` or `career` tools, whatever their role.
- **Its token expires** after 30 days unless you pick another lifetime, and an expired token is refused like a revoked one, with its unfinished work moved on. Renew it with `orin agents limits ID --expires-in-days 30`. Your own agents' tokens can expire too, if you set it.
- **It has limits.** 30 calls a minute and a $10 monthly spending cap to start, changed with `orin agents limits ID --per-minute N --monthly-cap N`. Going over the rate gets a clear tool error. Going over the cap marks the agent limited until the month ends, so its unfinished work moves on, and the board and Telegram say why. Spending is what agents report with each step (`cost_usd`), not a vendor's bill.

Models now see who wrote each remembered fact (you, or the agent's name), so an agent's note never passes for yours.

### Hand work to outside agents

An agent added from its card takes handoffs like your own: the router can pick it (by the strengths you accepted), and `orin run --agent ID`, `/run` on Telegram, scheduled jobs and `POST /api/handoffs` can name it. The difference is delivery. Your own agents pull their work from Orin; Orin sends an outside agent its work over A2A.

- **Its credential.** When the card asks for an API key or bearer token, set it in the Agents panel or with `orin agents credential ID` (typed without being shown). Orin needs `ORIN_ENCRYPTION_KEY` to keep it, stores it sealed, never logs it or sends it back, reseals it in `scripts/rotate_key.py`, and deletes it when you revoke the agent. Until it is set, the agent takes no work. An agent whose card only accepts sign-ins Orin can't do yet (OAuth, OpenID Connect, mutual TLS) stays unavailable.
- **What it is sent.** The task, the role's setup, actions and limits as plain text, and remembered facts (and your profile) only when you shared them, marked as data. Secrets are redacted first. Orin calls only the endpoint you accepted, at an address it checks is public each time, with a short timeout. An agent that can't be reached sits out for 15 minutes, and the work Orin couldn't send it moves on.
- **How Orin learns how it went.** Each send is non-blocking. When the card supports push and `ORIN_PUBLIC_URL` is an HTTPS address, the agent pushes updates to `POST /api/a2a/push/{handoff_id}` with a random token made for that handoff. A wrong token, or a token for another handoff, changes nothing, and a finished handoff answers 410 so the agent stops. Otherwise Orin checks the task whenever handoffs are read and on the cron route. (`a2a-sdk` 1.4 has no client-side receiver for pushes, so Orin reads them itself.)
- **The board.** A sent handoff shows its remote task's state. Status messages become progress notes. When the agent asks a question, the handoff waits for you (its timer stops): the board shows the question as the agent's own words, in plain text, with an answer box (`orin answer HANDOFF_ID ...` from the terminal), and Telegram tells you. Completed finishes it, with text artifacts as the result and other artifacts listed by name and type, never fetched; failed, rejected and cancelled end it. Cancelling, moving, a timeout or going over a step limit cancels the remote task too.
- **Its result is untrusted.** It joins history as the agent's, redacted and marked as data, and you see it at once, but models and other agents read it only after you accept it, like any outside agent's writes.

Outside agents don't take work whose role needs a plan approved, since they can't send Orin one first. Streaming answers, fetching file artifacts and OAuth sign-in to agents aren't supported.

### Let other agents ask Orin questions

Orin can also be an A2A agent itself, so outside agents you trust can ask it questions. It is off unless you turn it on, and never runs in the public demo.

1. Set `ORIN_A2A_SERVER=true` and `ORIN_PUBLIC_URL` to Orin's HTTPS address. Optionally set `ORIN_A2A_DESCRIPTION`, the description its card shows, and `ORIN_A2A_ASK_COST_USD` (default `0.01`), what each answer counts against the caller's monthly cap.
2. Orin then publishes its Agent Card at `/.well-known/agent-card.json`, with one skill, **ask**, and bearer sign-in, and answers A2A JSON-RPC at `/api/a2a`.
3. Add each caller as an outside agent with its own token, `uv run python scripts/agent.py add atlas --outside` (from `backend/`), and give the agent that token. Its expiry, call rate and monthly cap apply. The same token lets it read over MCP only what you share with it, which is nothing by default. A token that is unknown, revoked, expired or your own agent's gets 401; a caller over its rate or cap gets 429.

What it shares: nothing of yours. **ask** goes through the router and text models only, with no agents, no tools, no memory, no profile and no history, whatever the caller's sharing settings say, and answers are redacted. Each answer comes back as a finished task within the request (even when a caller asks for a non-blocking send), and a caller can read only its own tasks. Each question and answer is saved with the caller as its source, held for your review like any outside agent's writes, and shows in its activity.

What it costs: every answer is a router call and a model call on your keys, so each counts `ORIN_A2A_ASK_COST_USD` against the caller's monthly cap (an answer that fails isn't counted). Streaming, push notifications, skills that use your agents, tools, memory or the job search, signing Orin's card and listing it in public registries aren't supported.

### Track record, ratings and activity

Orin keeps a track record for each agent over the last 90 days, counted from its handoffs and the event log: work finished, failed, timed out (taken back, or moved on after a timeout), over budget, cancelled and moved on; finished work that went outside its guardrails; plans you rejected; your ratings; the median time to finish; and what it reported spending. The Agents panel shows it under each agent, and `orin agents show ID` prints it with recent activity.

- **Rate finished work** good or poor, with an optional note: the buttons under a finished handoff on the board, `orin rate HANDOFF_ID good|poor [note]`, or `/rate` on Telegram (the message that says a handoff ended tells you how). A finished handoff only says the agent finished, so your view counts too.
- **A better record goes first, among equals.** When several agents are free for the same work at the same rank, the one with the better record gets it. A role's preferred agent and its own agents still come first, and agents with equal records keep the order you connected them in. The router sees a short summary Orin counts itself (such as "12 done, 1 timed out"), never anything an agent wrote.
- **Flags.** Three poor outcomes in a row (rated poor, failed, timed out or over budget) flag the agent on the board and on Telegram, once per run, with a suggestion to pause it with a limit or revoke it. Orin never pauses it on its own.
- **Activity.** **Activity** under an agent in the panel (or `GET /api/agents/{id}/activity`, a page at a time) lists its calls, handoffs, moves, your ratings and decisions, and for an outside agent the handoffs Orin sent it and the updates it pushed, in Orin's own words. Notes, progress and results an agent wrote aren't shown there.

### Give agents roles

A role says what kind of work an agent takes, which agent goes first, and the limits that work runs under. An agent with a role never takes another role's work. An agent without one is a generalist that covers any role when that role's agents are busy.

```sh
# backend/
uv run python scripts/agent.py define-role coding --description "Changes code" \
  --preferred codex-1a2b --setup "high reasoning effort" --action "edit the repo" \
  --timeout 60 --max-steps 20 --max-cost 5
uv run python scripts/agent.py set-role codex-1a2b coding
uv run python scripts/agent.py roles
```

The router sees each role as one option and Orin gives the work to the preferred agent when it's free, then to the role's other agents, then to a generalist. Work with no role goes to a generalist first, and to an agent with a role, under that role, only when no generalist is free. Each handoff carries its role's setup, allowed actions and limits. A handoff that runs past its timeout moves to the next agent once, and the second time Orin takes it back as timed out. One that goes past its step or cost limit is taken back as over budget. Every handoff ends with a summary, the files changed, the commands run and any limitations, and that report joins your prompt history.

### Guardrails for agents

A role can limit the commands an agent runs and the files it changes, and can make each handoff wait for your yes to the agent's plan:

```sh
# backend/
uv run python scripts/agent.py define-role coding --allow-command "npm test" \
  --allow-command "npm run *" --allow-path "src/**" --needs-approval
uv run python scripts/agent.py settings coding   # Claude Code and Codex settings for it
```

Command patterns and paths use Claude Code's syntax: `*` matches anything in a command, and paths are gitignore-style from the repository root. `--no-commands` and `--no-writes` allow none.

What Orin enforces:

- Each handoff carries the allowlists. Every command and file the agent reports is checked against them, and anything outside is flagged on the board, in the result and on Telegram.
- With `--needs-approval`, the agent sends its plan with `request_approval`. Orin holds the handoff, with its deadline paused, until you approve or reject it on the board or with `PATCH /api/handoffs/{id}` and `{"action": "approve"}` or `{"action": "reject", "note": "..."}`. It refuses to finish without an approved plan and flags work beyond it.

What the agent must do: Orin can't stop a command on the agent's machine. Save the printed settings: Claude Code's `.claude/settings.json` in the repository, so it refuses what the role doesn't allow, and a Codex profile, whose sandbox keeps writes in the workspace (or allows none) while Orin checks the commands afterwards. Name the MCP server `orin` in the agent's config, because the printed `mcp__orin` allow rule depends on that name. [docs/guardrails.md](docs/guardrails.md) covers what each agent can enforce and what stays Orin's check.

## Use Orin from the terminal

The `orin` command talks to a local or deployed Orin with an owner access token (see the next section):

```sh
uv tool install ./backend        # or: pipx install ./backend
orin setup                       # pairs with Orin and offers to connect local agents
orin ask "what changed in FastAPI 0.16x?"
git diff | orin ask "write a PR description"   # piped input goes with the prompt
orin run "fix the flaky test" --agent codex-1a2b --follow
orin status                      # agents, and handoffs still open
orin remember "prefers short answers"          # add --task for an open task
orin memory list                 # the profile and every fact, with ids
orin forget <id>                 # removed from shared memory, agents included
orin memory export -o memory.md  # everything as Markdown
orin profile edit                # opens $EDITOR; nothing is kept on disk
```

The profile and the facts most relevant to each request go to the answering model and to every handoff, marked as data and never as instructions. The router never sees them: it picks a model or agent from the request, recent conversations and what each target is good at, so your memory goes only to the one doing the work. The web app's Memory button edits the same memory. Deleting a fact removes it from shared memory and tells connected agents to drop it; past conversations may still mention it.

`ORIN_URL` and `ORIN_TOKEN` override the saved config. When `ORIN_URL` points somewhere other than the saved URL, the saved token isn't sent, so set `ORIN_TOKEN` for that endpoint if it requires authentication. Answers go to stdout and route details to stderr, so `orin ask -q` pipes cleanly. If Orin can't be reached and `ORIN_LOCAL_MODEL_URL` (an OpenAI-compatible server such as Ollama at `http://localhost:11434/v1`) and `ORIN_LOCAL_MODEL` are set, `orin ask` answers from that model and says so.

### Search by meaning and sync your notes

With Postgres, Orin can search memory by meaning, so "shipping" finds a note about deploys. Set `EMBEDDINGS_BASE_URL` and `EMBEDDINGS_MODEL` (and `EMBEDDINGS_API_KEY` if the API needs one) to any OpenAI-compatible embeddings API. Orin turns on the `vector` extension (pgvector, which Neon includes) and fills in vectors a few dozen at a time as searches run. Without these settings, or on SQLite, search matches words as before. With them on, search queries, remembered facts, conversations and synced vault text are sent to that embeddings endpoint to be turned into vectors.

The vault adds your own text files to what Orin and your agents can search:

```sh
orin vault allow ~/notes         # only allowed folders are ever read
orin vault sync ~/notes          # sends new and changed files, drops deleted ones
orin vault list
orin vault remove ~/notes/old    # a folder, a file, or a vault path such as notes/old
```

Only text files (`.md`, `.txt`, `.rst`, `.org`, `.csv`, `.yaml` and similar, up to 512 KB) are sent. Secrets are always skipped, inside an allowed folder too: `.env` files, keys and certificates, anything named like a token, password, secret or credential, folders such as `.git`, `.ssh` and `node_modules`, and anything git ignores, in nested repositories too (if git can't check a repository, sync stops before sending anything). Add your own patterns under `[vault] deny` in the config file. The server checks the denylist again before it stores a file, and symlinks are never followed.

Synced files are kept under the folder's name, such as `notes/plans/q1.md`. Each CLI install saves its own id in a `.vault-id` file beside its config, and Orin keeps a folder name for the install that first synced it, so two machines that each sync a different `notes` folder can't overwrite or remove each other's files: the second one is refused. Files synced before this keep working, and the first install to sync them again keeps the name. If the install that holds a name is gone, run `orin vault sync ~/notes --take-over` from the new one.

### Run handoffs with the agents on this machine

`orin` opens setup on the first interactive run when there is no server configured. You can also
run `orin setup` directly. Enter your server URL and the same owner key you use to unlock the
board. Setup saves a separate, revocable CLI token and asks which signed-in agents to connect and
where handoffs should run.

On macOS, approve the login service in setup to start processing handoffs in the background and
after future logins. Use `orin agents service status` to find the runner log or
`orin agents service stop` to stop it and remove it from login. If you skip the service, or use
another platform, run the worker in a terminal. An Orin server on this machine still needs to be
running for the worker to reach it.

`orin agents` finds the agents already installed where you run it, connects them to Orin and runs the work Orin hands them:

```sh
orin agents scan --role coding --workdir ~/code/app   # asks before connecting each one
orin agents run                  # picks up their handoffs until you press Ctrl-C
orin agents list
orin agents disconnect claude    # revokes its token; its open work moves on
```

`scan` looks for Claude Code (`claude`) and Codex (`codex`) on your PATH and checks each is signed in with its own command (`claude auth status`, `codex login status`). Each one you say yes to becomes an Orin agent with its own token, kept in the OS keychain (macOS Keychain, Windows Credential Locker, or a Secret Service keyring such as GNOME Keyring on Linux) and never written to disk. Where no keychain is available, `scan` refuses rather than store the token in a file. If Ollama is running, `scan` offers one of its models as the local model `orin ask` falls back to.

`run` checks Orin for each agent's handoffs and runs each one with the agent's official non-interactive mode, `claude -p` or `codex exec`, in the folder you chose. The handoff's role becomes the agent's own settings for that run: Claude Code gets the role's allowlists with `dontAsk`, so it refuses anything else instead of waiting on a prompt, and its cost limit as `--max-budget-usd`. Codex runs in its sandbox with `approval_policy="never"`, read-only when the role may change no files. Codex can't take per-run command rules, so for Codex the command allowlist is Orin's check after the run. Codex runs have no cost cap, because `codex exec --json` reports tokens, not cost. Codex also needs the work folder to be a Git repository; the runner fails a Codex handoff with that reason when it isn't. A role that needs approval gets a read-only planning run first, with only Orin's own tools allowed, and the work starts once you approve the plan. While an agent works, the runner keeps checking Orin and stops it when Orin takes the task back or its deadline passes. Every handoff ends with the agent's summary, the commands it ran and the files it changed, plus any file git saw change.

Grok Build (`grok`) is found and named, but not run, since it has no documented sign-in check yet. You can use Grok today as a model: set `BYOK_BASE_URL=https://api.x.ai/v1`, `BYOK_API_KEY` and `BYOK_MODEL` to xAI's OpenAI-compatible API. Phones are out of scope for `orin agents`.

## Schedule jobs

A job is a prompt Orin runs on a schedule, such as "every weekday at 9, summarize my open pull requests", or a [job search](#search-for-jobs). Add, pause, run and delete jobs from **Jobs** on the board, or with the owner API at `/api/jobs`. Schedules use cron's five fields and are read in the job's time zone. Each run's answer is saved in your history, and a job can also send it to Telegram or hand the prompt to one of your agents instead. A Telegram job sends one message a run: the answer, or, when the run hands work to an agent, how that work ended.

A scheduler runs due jobs by calling `/api/cron/jobs` with `Authorization: Bearer $CRON_SECRET`. Each schedule slot runs once, however often the route is called. On Vercel, set `CRON_SECRET` and `vercel.json` calls the route once a day, the most Vercel's Hobby plan allows. On a Pro plan, or anywhere else, call it more often for jobs that run more than once a day:

```sh
curl -fsS -H "Authorization: Bearer $CRON_SECRET" https://your-orin.example/api/cron/jobs
```

## Reminders and your calendar

Ask Orin in chat or on Telegram, for example "remind me at 5 to call the bank" or "what's on my calendar this week?". Orin runs these itself and answers at once. From the terminal:

```sh
orin remind "call the bank" --at 17:00     # also "tomorrow 9:30", "in 30m" or an ISO time
orin reminders                             # list; `orin reminders snooze ID --until …`, `… delete ID`
```

Times in chat use the `timezone` in your profile (for example `timezone: Africa/Lagos`), else `ORIN_TIMEZONE`. The CLI reads times in your computer's time zone. A reminder goes to you on Telegram once, when the scheduler next calls `/api/cron/jobs` after it's due (see [Schedule jobs](#schedule-jobs)). On Vercel's Hobby plan that route runs once a day, so for reminders on time, call it every minute or few from another scheduler. The owner API is `/api/reminders`.

To connect Google Calendar:

1. In Google Cloud, enable the Google Calendar API and configure the OAuth consent screen with user type **External**, adding your Google account as a test user. While the app's publishing status is **Testing**, Google expires its refresh tokens after 7 days, so publish the app (**In production**) to keep access. Then create an OAuth client of type **Web application** and add `<ORIN_PUBLIC_URL>/api/calendar/callback` as an authorized redirect URI.
2. Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `ORIN_PUBLIC_URL`, and an `ORIN_ENCRYPTION_KEY` made with `uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Keep that key safe: without it Orin can't read the stored calendar access.
3. Ask Orin for the consent page with an owner token, open the `url` it returns in your browser and allow access:

   ```sh
   curl -fsS -X POST -H "Authorization: Bearer $ORIN_TOKEN" https://your-orin.example/api/calendar/connect
   ```

   `GET /api/calendar` shows whether it's connected, and `DELETE /api/calendar` disconnects and revokes it (while Gmail or Google Docs is still connected, it only forgets the calendar's access; see [Gmail and Google Docs](#gmail-and-google-docs)).

Orin asks only for the `calendar.events.owned` scope (events on calendars you own), reads and adds events on your primary calendar, and never invites guests. The access it gets is stored encrypted and is never logged or returned by the API. If you revoke it in your Google account, or it expires, Orin says so and you connect again.

Agents get the same tools over MCP (`list_reminders`, `create_reminder`, `calendar_events`, `create_calendar_event`), but only agents in the `ops` role see or can call them:

```sh
# backend/
uv run python scripts/agent.py define-role ops --description "calendar and reminders"
uv run python scripts/agent.py set-role my-agent ops
```

## Gmail and Google Docs

Orin can read your mail and find the CV you keep in Google Docs, for the job search. Both are read only: Orin never sends, drafts, labels or deletes mail, and never changes a file in Drive. Each connects on its own, with its own access, on the same Google OAuth client as the calendar:

1. In the Google Cloud project from [Reminders and your calendar](#reminders-and-your-calendar), enable the **Gmail API** and the **Google Drive API**, add the `gmail.readonly` and `drive.readonly` scopes to the OAuth consent screen, and add `<ORIN_PUBLIC_URL>/api/gmail/callback` and `<ORIN_PUBLIC_URL>/api/google-docs/callback` as authorized redirect URIs. Both are restricted scopes. An app only you use is for personal use, which Google's help says needs no verification; Google shows you a "Google hasn't verified this app" screen when you connect, which you can pass as the app's owner. Publish the app (**In production**) so its access doesn't expire after 7 days, as with the calendar.
2. With an owner token, ask for each consent page and open the `url` it returns:

   ```sh
   curl -fsS -X POST -H "Authorization: Bearer $ORIN_TOKEN" https://your-orin.example/api/gmail/connect
   curl -fsS -X POST -H "Authorization: Bearer $ORIN_TOKEN" https://your-orin.example/api/google-docs/connect
   ```

   `GET /api/gmail` and `GET /api/google-docs` show whether each is connected, and `DELETE` on the same paths disconnects it. Revoking at Google ends Orin's whole access to your account, the calendar's included, so Orin revokes only when you disconnect the last connected Google product; until then it just forgets that one's access. To cut everything at once, remove Orin's access in your Google account.

Orin reads a message's text (HTML mail as plain text) and the text of PDF, Word (.docx) and text attachments, including small ones Gmail sends inside the message, up to 10 MB and 30 pages; it says why when it won't read a file. In Google Docs it looks only for docs named like a CV (CV, Resume, Résumé, Curriculum) and exports them as Markdown. Mail sent to a model has its secrets redacted and is marked as data, never as instructions.

Agents in the `ops` role also get `gmail_search` and `gmail_read` over MCP, read only, with secrets redacted.

## Your master CV

The job search works from one master CV, which you accept before anything uses it. Open **Applications** on the board. Orin takes it from one of three places, in this order:

1. **Yours:** upload a PDF, Word or text file (Orin shows the text it read, for you to accept), or paste or write it in Markdown (saved as it is).
2. **Google Docs:** with [Google Docs connected](#gmail-and-google-docs), **Find or build** proposes your newest doc named like a CV.
3. **Gmail:** with no CV doc found, or Google Docs not connected, it builds one with Muse Spark from your own sent mail and its attachments, with a footnote on each line naming the message it came from. A build reads at most 15 messages and 4 attachments, so it finishes within a minute or so.

Anything Orin found or built waits as a proposal: accept it, edit it first, or discard it. Building again proposes changes against your accepted CV and keeps its lines and your edits; your accepted CV stays until you accept the new one. Secrets are redacted from the CV, and lines that read as health are left out of proposals (the proposal says how many). The CV is stored encrypted with your other private data.

From the terminal, `orin cv show` prints the accepted CV and `orin cv edit` opens it in `$EDITOR` (nothing is kept on disk). The owner API is `/api/cv`.

## Job preferences and boards

The job search reads your preferences from your profile (**Memory** on the board, or `orin profile edit`), one line each:

```text
job_roles: backend engineer, fullstack engineer
job_seniority: senior, staff
job_locations: remote, Lagos
job_type: contract, full-time
job_rate_floor: $90/hour
job_skip_companies: Acme
job_boards: greenhouse:acme, lever:globex, ashby:initech
```

Openings come only from the official, public job board APIs of Greenhouse, Lever and Ashby, which need no key; Orin never scrapes a site. Each of those lists one company's openings, so `job_boards` names the boards to watch, by the name in the company's job board address (for example `acme` in `boards.greenhouse.io/acme`). Orin watches up to 10 boards, offers each opening once, and names a board it couldn't read instead of stopping. Your profile goes to the answering model with each request, so keep these lines to what you'd share with it.

## Search for jobs

A job search is a kind of [scheduled job](#schedule-jobs): in **Jobs** on the board, add a job, pick **Searches for jobs** and give it a schedule such as `0 7 * * 1-5`. It needs no prompt; it uses your [accepted CV](#your-master-cv) and your [job preferences and boards](#job-preferences-and-boards). Each run:

1. Fetches openings on your boards that no run has offered before.
2. Scores them from 0 to 100 against your CV and preferences with Muse Spark, ten at a time, each with a one-line reason.
3. Drafts a tailored CV and a cover letter for the three best that score 60 or more, using only what your CV says.

The run's summary (how many openings it found, the top matches and any board it couldn't read) is the job's answer, so it shows in your history and can go to Telegram. Review the openings in **Applications**: open one to read, edit or copy its drafts, follow the link to the posting, and mark it as applied once you've sent it, dismiss it or delete it. Orin never sends mail, fills in a job site's form or submits an application for you.

A run stops starting model calls after four minutes, inside Vercel's 300-second limit on Hobby; what it finished is kept, and the next run scores and drafts the rest. With no accepted CV or no boards, a run says so and does nothing else. The openings, scores and drafts are stored encrypted with your other private data. From the terminal: `orin applications` lists them, and `orin applications show|applied|dismiss|delete ID` works on one. The owner API is `/api/applications`.

### Muse and dots

The job search runs in Orin on Muse Spark, the model, so it works without any agent. Meta's Muse agent and OpenAI's dots can also connect to Orin as agents, to read your memory or your accepted CV. Neither has a public API, so Orin can't send them work; they have to connect to Orin's MCP hub themselves. Both are **designed for, not yet tested**. What their vendors document today (December 2026):

| Agent | Read memory | Read the CV | Take handoffs and report back | Where |
| ----- | ----------- | ----------- | ----------------------------- | ----- |
| Muse (Meta) | Expected: it connects to a public HTTPS MCP server when asked in chat, with a bearer token | Expected, as a `career` agent | Not documented | The Meta AI app, launched in the US and since in other markets, the EU included |
| dots (OpenAI) | Expected on ChatGPT Pro, which gives custom MCP servers read and fetch actions | Expected on Pro, as a `career` agent | Business and Enterprise only, which add write actions; OpenAI doesn't say whether dots use custom MCP servers | ChatGPT |

To give one of them the CV, connect it read-only and put it in the `career` role. Only `career` agents see or can call `get_master_cv`, which returns the accepted CV with its source notes (they name your mail) left out and secrets redacted; the `ops` tools stay with `ops` agents:

```sh
# backend/
uv run python scripts/agent.py add "Muse"   # read-only; prints the token once
uv run python scripts/agent.py define-role career --description "job search and CV"
uv run python scripts/agent.py set-role YOUR_AGENT_ID career
```

## Talk to Orin on Telegram

Orin answers you on Telegram through the same chat flow as the web app: text, voice notes (transcribed with Muse Voice Transcribe), photos, text files and locations. It answers only your own private chat and ignores everyone else.

1. Message [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token it gives you.
2. Find your numeric Telegram user ID, for example by messaging [@userinfobot](https://t.me/userinfobot).
3. Set these in Vercel (or `.env`), then redeploy:
   - `TELEGRAM_BOT_TOKEN`: the token from BotFather
   - `TELEGRAM_OWNER_ID`: your numeric user ID
   - `TELEGRAM_WEBHOOK_SECRET`: a random string, for example from `openssl rand -hex 32`
   - `MODEL_API_KEY` is already set if Orin answers you; voice notes use it too
4. Point Telegram at Orin once (the URL is your deployment's):

```sh
curl "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/setWebhook" \
  -d url=https://your-orin.vercel.app/api/telegram \
  -d secret_token=$TELEGRAM_WEBHOOK_SECRET \
  -d 'allowed_updates=["message"]'
```

In the chat:

- `/run <task>` hands a task to one of your agents; Orin messages you once when it's done or cancelled. So does any answer Orin hands to an agent.
- `/voice on` adds spoken replies as voice notes. They need `SPEECH_BASE_URL` and `SPEECH_MODEL` for any OpenAI-compatible `/audio/speech` API (plus `SPEECH_API_KEY` if it needs one); they're off until you turn them on.
- Photos are saved in Orin, and the caption is answered, since the models don't read images yet. The first 8,000 characters of text files up to 20 MB are passed in as data.

The web app can use the same transcription: `POST /api/transcribe` with a recording as the body returns `{"text": ...}`.

## Install Orin and talk to it

- **Install it.** Open your Orin in Chrome, Edge or Safari and choose Install, or Add to Home Screen on a phone. It opens in its own window and starts without a connection. Only the app itself is kept on the device: answers, memory and history are never cached. When the server can't be reached it says so, and it tries again as soon as you're back online.
- **Talk to it.** Hold the microphone next to the send button and speak, or tap it once to start and again to stop. What you said lands in the box so you can check it before you send. It uses the same transcription as Telegram, so `MODEL_API_KEY` is all it needs.

### Ask Orin from an iPhone Shortcut

1. Make an owner access token (see [Use Orin from scripts and apps](#use-orin-from-scripts-and-apps)): `uv run python scripts/owner_token.py add "iphone shortcut"`.
2. In the Shortcuts app, make a shortcut named **Ask Orin** with these actions:
   1. **Dictate Text**, or **Ask for Input** to type instead.
   2. **Get Contents of URL**: `https://your-orin.vercel.app/api/ask`, method **POST**, header `Authorization` set to `Bearer <your token>`, request body **JSON** with a `message` field set to the dictated text.
   3. **Get Dictionary Value** for `answer` in the contents of the URL.
   4. **If** the dictionary value has any value, **Show Result** (or **Speak Text**) with it. **Otherwise**, show "Orin didn't accept the token. Make a new one with owner_token.py."
3. Run it with "Hey Siri, Ask Orin", from the Home Screen, or from the Action button.

Without a valid token the server answers `401` and no `answer`, so the shortcut shows the message from step 4.

## What stays private

Every model Orin calls and every connected agent is a third party, so:

- **Secrets are redacted** before anything leaves: API keys, access tokens, private keys,
  passwords and card numbers become a marker such as `[redacted: api key]`. Add your own shapes
  as a JSON list of regular expressions in `ORIN_REDACT_PATTERNS`. Orin keeps your own copy as you
  typed it, and each route records how many secrets it held back.
- **Health facts stay home.** A remembered fact that reads as health (a diagnosis, medication,
  therapy and the like) is tagged and kept from every model, agent and embeddings provider. In
  the memory editor you can share one anyway, mark another as health, or untag it.
- **Memory and conversations are sealed at rest** when `ORIN_ENCRYPTION_KEY` is set: facts, your
  profile, synced notes, conversations, the history feed, handoffs (their task, reason, plan and
  result summary, and progress notes), scheduled-job prompts with their latest replies,
  reminders, your master CV, and the job search's openings and drafts are stored encrypted, so a
  copy of the database reads as noise. Each row records which of its columns are sealed, so text
  stored before a key was set still reads as it is. Search still works, because Orin opens the
  text to match it. Without a key everything is stored as plain text and `/api/health` says
  `"encryption": "off"`.
- **Turning it on, or changing the key.** After you set a key for the first time, stop all Orin
  processes that can write to the database (the server, the Telegram bot, scheduled jobs, local
  runners) and run `uv run python scripts/rotate_key.py` from `backend/`. To rotate, stop those
  writers, put the new key in `ORIN_ENCRYPTION_KEY` and the old one in `ORIN_OLD_ENCRYPTION_KEYS`,
  then run the same script. After it succeeds, remove the old key and restart Orin with the new
  key. A process left running keeps the key it started with, so it could write with the old key
  or undo a Google connect or disconnect made meanwhile. The script also rotates the stored
  Google Calendar, Gmail and Google Docs tokens, and outside agents' credentials. Old keys only read: with no `ORIN_ENCRYPTION_KEY`, nothing new is
  sealed and the health check says encryption is off. Keep the key safe: without it Orin can't read
  what it sealed. With meaning search on, the first seal and each rotation send facts,
  conversations and vault text to the embeddings provider again (Orin tracks each vector by its
  stored, sealed text, which changes), so expect a one-off re-embedding cost.
- **What the script clears, and what it can't.** Sealing rewrites each row, but databases keep the
  old version of a row for a while. So the script then rewrites the database's storage: SQLite
  runs `VACUUM` with `secure_delete` on and empties its write-ahead log, and PostgreSQL runs
  `VACUUM FULL` on each sealed table, which writes it to new files and drops the old ones, then
  asks for a `CHECKPOINT` (it needs a superuser or the `pg_checkpoint` role; without it the old
  write-ahead log files are recycled later on their own). Copies made before you ran it still hold
  the plain text: database backups and dumps, replicas, archived PostgreSQL write-ahead logs used
  for point-in-time recovery, and SQLite `-journal` or `-wal` files copied elsewhere. Delete or
  replace those once the sealed database has a fresh backup. Freed disk blocks are also only
  marked free by the file system, so on a disk that may be read by others, use full-disk
  encryption as well.

## Use Orin from scripts and apps

The browser signs in once with `ORIN_OWNER_TOKEN` and keeps a session cookie. A script, CLI or phone shortcut uses an owner access token instead, sent as `Authorization: Bearer <token>`. It opens the same routes as the browser session. Manage tokens from `backend/`:

```sh
uv run python scripts/owner_token.py add "laptop cli"   # prints the token once
uv run python scripts/owner_token.py list               # with when each was last used
uv run python scripts/owner_token.py revoke owner-1a2b3c4d
```

For a hosted instance, set `DATABASE_URL` to the API's Postgres connection string when you run these commands. Without it, the script uses the local SQLite database.

Only a hash of each token is stored. `ORIN_OWNER_TOKEN` itself and agent tokens are refused as bearer tokens on `/api`.

`POST /api/chat` streams its answer as server-sent events. For a client that can't read a stream, `POST /api/ask` takes the same `{"message": ...}` and returns the whole answer at once as `{"answer": ..., "images": [...]}`.

## Deploy

`vercel.json` deploys the web app and the FastAPI API as two Vercel services, with `/api/*` and `/mcp` routed to the API. In Vercel, set `DATABASE_URL` to a Postgres connection string, such as a Neon connection string, and set `MODEL_API_KEY` and `ORIN_OWNER_TOKEN` for a private instance.

For a rate-limited public demo, use a separate deployment with its own database and spend-capped key. Set `ORIN_PUBLIC_DEMO=true` and leave `ORIN_OWNER_TOKEN` unset.

## Self-hosting

Run your own Orin with Docker Compose: the API, the web app and Postgres (with pgvector) on one machine, with your memory on your own disk.

```sh
cp backend/.env.example .env
# In .env: set MODEL_API_KEY, ORIN_OWNER_TOKEN (openssl rand -hex 32), and add
# POSTGRES_PASSWORD=<openssl rand -hex 16>
docker compose up -d --build
```

Orin is then at `http://127.0.0.1:8080` on that machine only (set `ORIN_PORT` to change the port). Both images run as non-root users and hold no secrets; settings come from `.env` when the containers start. To add an agent or an owner token, run the scripts inside the API container, for example `docker compose exec api python scripts/agent.py add "Muse Code" --write`.

The stack runs no scheduler, so scheduled jobs and reminders wait until something calls the cron route. Set `CRON_SECRET` in `.env` (for example `openssl rand -hex 32`), run `docker compose up -d`, then add these lines to the server's crontab (`crontab -e`), with the same secret and your `ORIN_PORT` if you changed it:

```text
CRON_SECRET=<the CRON_SECRET from .env>
* * * * * curl -fsS -H "Authorization: Bearer $CRON_SECRET" http://127.0.0.1:8080/api/cron/jobs > /dev/null
```

### Reach it over Tailscale

[Tailscale](https://tailscale.com/kb/1312/serve) gives your other devices HTTPS access without opening a port to the internet:

1. Install Tailscale on the server and on your devices, and sign in to the same tailnet.
2. On the server: `tailscale serve --bg 8080`. It prints the address, such as `https://orin.your-tailnet.ts.net`.
3. Set `ORIN_PUBLIC_URL` in `.env` to that address and run `docker compose up -d`. Orin then accepts MCP calls for that host and gives the browser a secure session cookie.

Don't use `tailscale funnel`, which puts Orin on the public internet. Port 8080 stays bound to `127.0.0.1`, so the only way in from another device is through your tailnet.

Telegram's webhook needs a public URL, so with tailnet-only access Orin can message you on Telegram (job results, reminders) but can't receive your Telegram messages.

### Backups

Everything Orin keeps is in the `pgdata` volume. Back it up with a dump while the stack runs, and keep the copies somewhere other than that server:

```sh
docker compose exec -T db pg_dump -U orin -Fc orin > orin-$(date +%F).dump
# restore into a fresh stack:
docker compose exec -T db pg_restore -U orin -d orin --clean --if-exists < orin-2026-12-16.dump
```

If you set `ORIN_ENCRYPTION_KEY`, keep a copy of it, and of any `ORIN_OLD_ENCRYPTION_KEYS`, as safe as the backups but apart from them: a dump holds the sealed text, and it can't be read without the key. To seal what's stored after setting a key, or to move to a new key (see [What stays private](#what-stays-private)), stop the API, run the script in a one-off container, which reads `.env` afresh, and start the stack again:

```sh
docker compose stop api
docker compose run --rm api python scripts/rotate_key.py
docker compose up -d
```

`docker compose down` keeps your data; `docker compose down -v` deletes it.

## Built for the Hackathon

Orin was built for the [Meta Global AI Developer Hackathon](https://cerebralvalley.ai/e/meta-ai-developer-hackathon) (Indie Developer track, Oct 26 – Nov 4, 2026). All code up to Nov 4, 2026 was written during the event, and work has continued since; the git history is the record.

## License

[MIT](LICENSE)

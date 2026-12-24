"""The `orin` command: talk to Orin from any terminal."""

import os
import re
import socket
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import click
import httpx
import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from orin.cli import config as config_file
from orin.cli import connections, service
from orin.cli.client import AuthenticationError, OrinClient, OrinError, Unreachable, local_answer
from orin.cli.config import Config

app = typer.Typer(
    help="Use Orin from the terminal: ask it something, hand work to an agent, see status.",
    no_args_is_help=True,
    add_completion=False,
)

# Answers go to stdout so they can be piped; everything about them goes to stderr.
out = Console(highlight=False, soft_wrap=True, emoji=False)
err = Console(stderr=True, highlight=False)

# Tests swap these for a stub server and a fast clock.
transport: httpx.BaseTransport | None = None
POLL_SECONDS = 2.0

FINISHED = ("done", "cancelled", "failed", "timed_out", "over_budget")
OPEN = ("open", "picked_up", "waiting", "awaiting_approval", "awaiting_input")


def fail(message: str) -> typer.Exit:
    err.print(Text(message, style="red"))
    return typer.Exit(1)


def client_for(config: Config) -> OrinClient:
    try:
        return OrinClient(config, transport=transport)
    except OrinError as error:
        raise fail(str(error)) from error


def read_stdin() -> str:
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    return sys.stdin.read()


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8000,
    reload: Annotated[bool, typer.Option(help="restart when code changes")] = True,
) -> None:
    """Run the Orin API server on this machine."""
    import uvicorn

    uvicorn.run("orin.main:app", host=host, port=port, reload=reload)


@app.command()
def login(
    url: Annotated[str | None, typer.Option(help="where Orin runs")] = None,
) -> None:
    """Save the Orin URL and an owner token so other commands can use them."""
    current = config_file.read_file(config_file.config_path())
    url = url or typer.prompt("Orin URL", default=current.url or "http://127.0.0.1:8000")
    token = typer.prompt(
        "Owner token (blank for an instance that's open locally)",
        default="",
        hide_input=True,
        show_default=False,
    ).strip()
    # Keep everything else in the file, such as the local model and [vault] settings.
    new = replace(current, url=url, token=token or None)
    with client_for(new) as client:
        try:
            client.check_access()
        except OrinError as error:
            raise fail(str(error)) from error
    path = config_file.save(new)
    err.print(Text(f"Signed in to {url}. Saved to {path}."))


def _setup_config(url: str | None) -> Config:
    current = config_file.load()
    url = (url or current.url or typer.prompt("Orin URL", default="http://127.0.0.1:8000")).rstrip(
        "/"
    )
    try:
        address = urlsplit(url)
        _ = address.port
    except ValueError as error:
        raise OrinError("Enter the base URL of your Orin server.") from error
    loopback = address.hostname in {"localhost", "127.0.0.1", "::1"}
    if (
        not address.hostname
        or address.username
        or address.password
        or address.query
        or address.fragment
    ):
        raise OrinError("Enter the base URL of your Orin server.")
    if address.scheme != "https" and not (address.scheme == "http" and loopback):
        raise OrinError("Use HTTPS to pair with Orin, or HTTP for a loopback address.")

    stored = config_file.read_file(config_file.config_path())
    token = stored.token if stored.url and url == stored.url.rstrip("/") else None
    if current.url and url == current.url.rstrip("/"):
        token = os.environ.get("ORIN_TOKEN") or token
    config = replace(current, url=url, token=token)
    with client_for(config) as client:
        try:
            client.agents()  # Only a private Orin accepts agent connections.
        except AuthenticationError:
            key = typer.prompt(f"Board owner key for {url}", hide_input=True).strip()
            token = client.pair_cli(key, f"Orin CLI on {socket.gethostname()}"[:120])
            config = replace(config, token=token)
    config_file.save(config)
    return config


@app.command()
def setup(
    url: Annotated[str | None, typer.Option(help="where Orin runs")] = None,
    workdir: Annotated[Path | None, typer.Option(help="folder where handoffs may run")] = None,
    role: Annotated[str | None, typer.Option(help="role for new agent connections")] = None,
) -> None:
    """Pair with Orin, connect local agents and offer to start the background runner."""
    try:
        config = _setup_config(url)
        if workdir is None:
            workdir = Path(typer.prompt("Folder for handoffs", default=str(Path.cwd())))
        workdir = workdir.expanduser().resolve()
        if not workdir.is_dir():
            raise OrinError("Choose an existing folder for handoffs, or rerun with `--workdir`.")
        err.print(f"Paired with {config.url}.")
        scan_agents(config, role, workdir, yes=False)

        if not any(connection.url == config.url for connection in connections.load().values()):
            err.print("No local agents are connected. Run `orin setup` to connect one.")
            return
        if service.supported() and typer.confirm(
            f"Run handoffs in {workdir} in the background now and at macOS login?", default=False
        ):
            assert config.url is not None
            service.start(config.url, workdir)
            err.print("The runner is registered to start at login.")
        else:
            err.print("Run `orin agents run` to pick up handoffs from a terminal.")
    except OrinError as error:
        raise fail(str(error)) from error


def _describe(event: dict[str, Any]) -> str | None:
    kind = event["type"]
    if kind == "route":
        return f"route: {event.get('reason', '')}"
    if kind == "step_start":
        return f"→ {event['name']} via {event['served_by']} ({event['cost']})"
    if kind == "fallback":
        return f"fallback: {event['from']} → {event['to']} ({event['reason']})"
    if kind == "handoff":
        return (
            f"handed to {event['name']} as {event['handoff_id']} ({event['status']}). "
            f"Follow it with `orin run --follow-id {event['handoff_id']}`."
        )
    if kind == "image":
        return f"image: {event['url']}"
    return None


@app.command()
def ask(
    prompt: Annotated[list[str], typer.Argument(help="what to ask; piped input is added")],
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="print only the answer")] = False,
) -> None:
    """Ask Orin something and stream the answer. `git diff | orin ask "review this"` works."""
    message = " ".join(prompt).strip()
    piped = read_stdin().strip()
    if piped:
        message = f"{message}\n\n{piped}" if message else piped
    if not message:
        raise fail("Nothing to ask.")
    config = config_file.load()
    try:
        with client_for(config) as client:
            last_index = None
            failed = False
            for event in client.chat(message):
                if event["type"] == "token":
                    if last_index is not None and event["index"] != last_index:
                        out.print("\n")
                    last_index = event["index"]
                    out.print(event["text"], end="", markup=False)
                elif event["type"] == "done":
                    out.print()
                elif event["type"] == "step_error":
                    failed = True
                    err.print(Text(event["reason"], style="red"))
                elif not quiet and (line := _describe(event)):
                    err.print(Text(line, style="dim"))
    except Unreachable as error:
        if not config.has_local_model:
            raise fail(str(error)) from error
        err.print(
            Text(f"{error} Answering with the local model {config.local_model}.", style="yellow")
        )
        try:
            for text in local_answer(config, message, transport=transport):
                out.print(text, end="", markup=False)
        except OrinError as local_error:
            raise fail(str(local_error)) from local_error
        out.print()
        err.print(Text(f"answered locally by {config.local_model}, not by Orin", style="dim"))
    except OrinError as error:
        raise fail(str(error)) from error
    else:
        if failed:
            raise typer.Exit(1)


def _follow(client: OrinClient, handoff_id: str) -> dict[str, Any]:
    seen = 0
    status = None
    while True:
        handoff = client.handoff(handoff_id)
        notes = handoff.get("progress") or []
        for note in notes[seen:]:
            err.print(
                Text.assemble((note["created_at"], "dim"), f" {note['source']}: {note['note']}")
            )
        seen = len(notes)
        if handoff["status"] != status:
            status = handoff["status"]
            err.print(Text(status, style="bold"))
            question = (handoff.get("remote") or {}).get("question")
            if status == "awaiting_input" and question:
                # The agent's own words: shown as plain text, never as markup.
                err.print(Text(f"{handoff['agent_id']} asks: {question}"))
                err.print(f"Answer with `orin answer {handoff_id} ...`, or cancel it on the board.")
        if status in FINISHED:
            return handoff
        time.sleep(POLL_SECONDS)


@app.command()
def run(
    task: Annotated[list[str] | None, typer.Argument(help="the work to hand off")] = None,
    agent: Annotated[str | None, typer.Option(help="agent id; Orin picks one if left out")] = None,
    follow: Annotated[bool, typer.Option(help="show progress until it finishes")] = False,
    follow_id: Annotated[str | None, typer.Option(help="follow an existing handoff")] = None,
) -> None:
    """Hand a task to a connected agent, and optionally follow it to the end."""
    text = " ".join(task or []).strip()
    if not text and not follow_id:
        raise fail("Give a task, or --follow-id to follow an existing handoff.")
    with client_for(config_file.load()) as client:
        try:
            if follow_id:
                handoff_id = follow_id
            else:
                handoff = client.create_handoff(text, agent)
                handoff_id = handoff["id"]
                err.print(
                    Text(f"Handed to {handoff['agent_id']} as {handoff_id} ({handoff['status']}).")
                )
                if not follow:
                    out.print(handoff_id, markup=False)
                    return
            finished = _follow(client, handoff_id)
        except OrinError as error:
            raise fail(str(error)) from error
    if finished.get("result"):
        out.print(finished["result"], markup=False)
    if finished["status"] != "done":
        raise typer.Exit(1)


@app.command()
def rate(
    handoff_id: Annotated[str, typer.Argument(help="a finished handoff")],
    rating: Annotated[str, typer.Argument(help="good or poor")],
    note: Annotated[list[str] | None, typer.Argument(help="what was good or poor")] = None,
) -> None:
    """Rate an agent's finished work; ratings feed its track record."""
    if rating not in ("good", "poor"):
        raise fail("Rate it `good` or `poor`.")
    text = " ".join(note or []).strip() or None
    with client_for(config_file.load()) as client:
        try:
            client.rate_handoff(handoff_id, rating, text)
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(Text(f"Rated {handoff_id} {rating}."))


@app.command()
def answer(
    handoff_id: Annotated[str, typer.Argument(help="the handoff waiting for your answer")],
    text: Annotated[list[str], typer.Argument(help="your answer to the agent's question")],
) -> None:
    """Answer an outside agent's question so it can go on with a handoff."""
    reply = " ".join(text).strip()
    if not reply:
        raise fail("Give the answer.")
    with client_for(config_file.load()) as client:
        try:
            handoff = client.answer_handoff(handoff_id, reply)
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(Text(f"Sent. {handoff_id} is {handoff['status']}."))


@app.command()
def status() -> None:
    """Show each agent and the handoffs still open."""
    with client_for(config_file.load()) as client:
        try:
            agents = client.agents()
            handoffs = client.handoffs(list(OPEN))
        except OrinError as error:
            raise fail(str(error)) from error

    agent_table = Table(title="Agents", title_justify="left")
    for column in ("id", "name", "state", "last seen"):
        agent_table.add_column(column)
    active_agents = [item for item in agents if not item["revoked"]]
    for item in active_agents:
        state = "available" if item["available"] else (item["reason"] or "unavailable")
        agent_table.add_row(
            *(
                Text(value)
                for value in (item["id"], item["name"], state, item["last_seen_at"] or "-")
            )
        )

    handoff_table = Table(title="Open handoffs", title_justify="left")
    for column in ("id", "agent", "status", "task"):
        handoff_table.add_column(column)
    for item in handoffs:
        task = item["task"] if len(item["task"]) <= 60 else item["task"][:57] + "..."
        handoff_table.add_row(
            *(Text(value) for value in (item["id"], item["agent_id"], item["status"], task))
        )

    out.print(agent_table if active_agents else "No agents connected.")
    out.print(handoff_table if handoffs else "No open handoffs.")


RELATIVE = re.compile(r"in\s+(\d+)\s*(m|min|mins|minutes?|h|hours?|d|days?)", re.IGNORECASE)
CLOCK = re.compile(r"(?:(today|tomorrow)\s+)?(\d{1,2}):(\d{2})", re.IGNORECASE)


def parse_when(text: str, now: datetime | None = None) -> datetime:
    """A reminder time typed in the terminal, in this machine's time zone: an ISO time,
    `17:00` (the next one), `tomorrow 9:30`, or `in 30m` / `in 2h` / `in 1d`."""
    now = now or datetime.now().astimezone()
    text = text.strip()
    if match := RELATIVE.fullmatch(text):
        amount, unit = int(match[1]), match[2].lower()[0]
        return now + {"m": timedelta(minutes=amount), "h": timedelta(hours=amount)}.get(
            unit, timedelta(days=amount)
        )
    if match := CLOCK.fullmatch(text):
        day, hour, minute = (match[1] or "").lower(), int(match[2]), int(match[3])
        if hour > 23 or minute > 59:
            raise OrinError(f"{text} isn't a time of day.")
        moment = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if day == "tomorrow" or (not day and moment <= now):
            moment += timedelta(days=1)
        return moment
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as error:
        raise OrinError(
            f"Can't read {text!r} as a time. Try 17:00, `tomorrow 9:30`, `in 30m` or an ISO time."
        ) from error
    return moment if moment.tzinfo else moment.replace(tzinfo=now.tzinfo)


@app.command()
def remind(
    text: Annotated[list[str], typer.Argument(help="what to be reminded of")],
    at: Annotated[str, typer.Option(help="17:00, `tomorrow 9:30`, `in 30m` or an ISO time")],
) -> None:
    """Have Orin remind you of something, on Telegram, at a time in this machine's zone."""
    message = " ".join(text).strip()
    if not message:
        raise fail("Nothing to be reminded of.")
    with client_for(config_file.load()) as client:
        try:
            reminder = client.add_reminder(message, parse_when(at).isoformat())
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(f"Reminder {reminder['id']} set for {reminder['due']}.")


reminders_app = typer.Typer(help="See, snooze and delete reminders.")
app.add_typer(reminders_app, name="reminders")


@reminders_app.callback(invoke_without_command=True)
def reminders_list(context: typer.Context) -> None:
    """List the reminders still to come, and the last few sent."""
    if context.invoked_subcommand is not None:
        return
    with client_for(config_file.load()) as client:
        try:
            items = client.reminders()
        except OrinError as error:
            raise fail(str(error)) from error
    if not items:
        out.print('No reminders. Try `orin remind "call the bank" --at 17:00`.')
        return
    table = Table(title="Reminders", title_justify="left")
    for column in ("id", "due", "text", "state"):
        table.add_column(column)
    for item in items:
        state = (
            "waiting"
            if item["sent_at"] is None
            else ("sent" if item["delivered"] else "not delivered")
        )
        table.add_row(item["id"], item["due"], item["text"], state)
    out.print(table)


@reminders_app.command("snooze")
def reminders_snooze(
    reminder_id: Annotated[str, typer.Argument(help="id from `orin reminders`")],
    until: Annotated[str, typer.Option(help="17:00, `tomorrow 9:30`, `in 30m` or an ISO time")],
) -> None:
    """Move a reminder to a later time; a sent one comes back."""
    with client_for(config_file.load()) as client:
        try:
            reminder = client.snooze_reminder(reminder_id, parse_when(until).isoformat())
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(f"Reminder {reminder['id']} moved to {reminder['due']}.")


@reminders_app.command("delete")
def reminders_delete(
    reminder_id: Annotated[str, typer.Argument(help="id from `orin reminders`")],
) -> None:
    """Delete a reminder."""
    with client_for(config_file.load()) as client:
        try:
            client.delete_reminder(reminder_id)
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(f"Deleted reminder {reminder_id}.")


memory_app = typer.Typer(help="See and export what Orin remembers.", no_args_is_help=True)
profile_app = typer.Typer(help="The profile Orin keeps about you.", no_args_is_help=True)
app.add_typer(memory_app, name="memory")
app.add_typer(profile_app, name="profile")
from orin.cli.vault import vault_app  # noqa: E402  (vault.py imports helpers from here)

app.add_typer(vault_app, name="vault")


@app.command()
def remember(
    note: Annotated[list[str], typer.Argument(help="what Orin should remember")],
    task: Annotated[bool, typer.Option(help="save it as an open task")] = False,
) -> None:
    """Save a fact for Orin and your agents to use."""
    text = " ".join(note).strip()
    if not text:
        raise fail("Nothing to remember.")
    with client_for(config_file.load()) as client:
        try:
            fact = client.remember(text, "task" if task else "note")
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(f"Remembered {fact['kind']} {fact['id']}:")
    out.print(fact["text"], markup=False)


@app.command()
def forget(fact_id: Annotated[str, typer.Argument(help="id from `orin memory list`")]) -> None:
    """Remove a fact from shared memory. Past conversations may still mention it."""
    with client_for(config_file.load()) as client:
        try:
            client.forget(fact_id)
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(
        f"Removed {fact_id} from shared memory. Past conversations may still mention it.",
        markup=False,
    )


@memory_app.command("list")
def memory_list() -> None:
    """Show the profile and every fact, with ids."""
    with client_for(config_file.load()) as client:
        try:
            memory = client.memory()
        except OrinError as error:
            raise fail(str(error)) from error
    profile = Table(title="Profile", title_justify="left")
    profile.add_column("key")
    profile.add_column("value")
    for key, value in memory["profile"].items():
        profile.add_row(Text(key), Text(value))
    facts = Table(title="Facts", title_justify="left")
    for column in ("id", "kind", "text", "from", "updated"):
        facts.add_column(column)
    for item in memory["facts"]:
        # Text cells print stored text literally, never as Rich markup.
        facts.add_row(*(Text(item[k]) for k in ("id", "kind", "text", "source", "updated_at")))
    out.print(profile if memory["profile"] else "No profile yet. Try `orin profile edit`.")
    out.print(facts if memory["facts"] else "No facts yet. Try `orin remember`.")


HELD_ID = "id from `orin memory held`"


def _held_kind(client: OrinClient, item_id: str) -> str:
    """Whether the held item with this id is a note (fact) or a conversation."""
    held = client.held()
    if any(f["id"] == item_id for f in held["facts"]):
        return "fact"
    if any(c["id"] == item_id for c in held["conversations"]):
        return "conversation"
    raise fail(f"Nothing held has id {item_id}. `orin memory held` shows the ids.")


@memory_app.command("held")
def memory_held() -> None:
    """What outside agents wrote and you haven't reviewed: kept from models and agents."""
    with client_for(config_file.load()) as client:
        try:
            held = client.held()
        except OrinError as error:
            raise fail(str(error)) from error
    if not held["count"]:
        out.print("Nothing is waiting for review.")
        return
    table = Table(title="Held for review", title_justify="left")
    for column in ("id", "kind", "text", "from", "when"):
        table.add_column(column)
    for f in held["facts"]:
        table.add_row(Text(f["id"]), "note", Text(f["text"]), Text(f["source"]), f["updated_at"])
    for c in held["conversations"]:
        text = f"{c['prompt']}\n{c['response']}".strip()
        table.add_row(Text(c["id"]), "conversation", Text(text), Text(c["source"]), c["created_at"])
    out.print(table)


@memory_app.command("accept")
def memory_accept(item_id: Annotated[str, typer.Argument(help=HELD_ID)]) -> None:
    """Share a held note or conversation with models and agents."""
    with client_for(config_file.load()) as client:
        try:
            client.accept_held(_held_kind(client, item_id), item_id)
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(f"Accepted {item_id}: models and agents can use it now.", markup=False)


@memory_app.command("reject")
def memory_reject(item_id: Annotated[str, typer.Argument(help=HELD_ID)]) -> None:
    """Delete a held note, or keep a held conversation private for good."""
    with client_for(config_file.load()) as client:
        try:
            kind = _held_kind(client, item_id)
            client.reject_held(kind, item_id)
        except OrinError as error:
            raise fail(str(error)) from error
    done = "deleted it" if kind == "fact" else "kept in your history, away from models and agents"
    err.print(f"Rejected {item_id}: {done}.", markup=False)


def export_markdown(memory: dict[str, Any]) -> str:
    lines = ["# What Orin remembers", "", "## Profile", ""]
    if memory["profile"]:
        lines += [f"- **{key}:** {value}" for key, value in memory["profile"].items()]
    else:
        lines.append("Nothing yet.")
    for kind, title in (("task", "Open tasks"), ("note", "Notes")):
        items = [f for f in memory["facts"] if f["kind"] == kind]
        lines += ["", f"## {title}", ""]
        lines += [f"- {f['text']} _(from {f['source']}, {f['updated_at']})_" for f in items]
        if not items:
            lines.append("Nothing yet.")
    return "\n".join(lines) + "\n"


@memory_app.command("export")
def memory_export(
    output: Annotated[
        typer.FileTextWrite | None, typer.Option("--out", "-o", help="file to write")
    ] = None,
) -> None:
    """Write everything Orin remembers as Markdown, to stdout or a file."""
    with client_for(config_file.load()) as client:
        try:
            memory = client.memory()
        except OrinError as error:
            raise fail(str(error)) from error
    text = export_markdown(memory)
    if output is None:
        out.print(text, end="", markup=False)
    else:
        output.write(text)
        err.print(f"Wrote {len(memory['facts'])} facts and the profile to {output.name}.")


def parse_profile(text: str) -> dict[str, str]:
    """`key: value` lines; blank lines and lines starting with # are skipped."""
    profile: dict[str, str] = {}
    # Only LF ends a line, as in the editor text: values may hold other line separators.
    for number, line in enumerate(text.split("\n"), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition(":")
        if not sep or not key.strip():
            raise OrinError(f"Line {number} needs the form `key: value`.")
        profile[key.strip()] = value.strip()
    return profile


PROFILE_HELP = """\
# Your Orin profile. One `key: value` per line, for example `timezone: Africa/Lagos`.
# Lines starting with # are ignored. Delete a line to remove it. Save and close to apply.
"""


@profile_app.command("edit")
def profile_edit() -> None:
    """Open the profile in $EDITOR and save it back. The text is never kept on disk."""
    with client_for(config_file.load()) as client:
        try:
            current = client.memory()["profile"]
            body = PROFILE_HELP + "".join(f"{k}: {v}\n" for k, v in current.items())
            # click writes a temporary file for the editor and removes it afterwards.
            edited = click.edit(body, extension=".txt", require_save=True)
            if edited is None:
                err.print("No changes.")
                return
            profile = parse_profile(edited)
            if profile == current:
                err.print("No changes.")
                return
            saved = client.replace_profile(profile)["profile"]
        except OrinError as error:
            raise fail(str(error)) from error
    added = sorted(saved.keys() - current.keys())
    removed = sorted(current.keys() - saved.keys())
    changed = sorted(k for k in saved.keys() & current.keys() if saved[k] != current[k])
    for label, keys in (("added", added), ("changed", changed), ("removed", removed)):
        if keys:
            err.print(f"{label}: {', '.join(keys)}", markup=False)


cv_app = typer.Typer(help="Your master CV, used by the job search.", no_args_is_help=True)
app.add_typer(cv_app, name="cv")


@cv_app.command("show")
def cv_show() -> None:
    """Print the accepted CV as Markdown, and say if a new one waits for review."""
    with client_for(config_file.load()) as client:
        try:
            found = client.cv()
        except OrinError as error:
            raise fail(str(error)) from error
    if found["proposal"]:
        err.print(
            f"A proposed CV from {found['proposal']['detail']} waits for review in Applications"
            " on the board.",
            markup=False,
        )
    if not found["accepted"]:
        err.print("No accepted CV yet. Try `orin cv edit`, or Applications on the board.")
        return
    out.print(found["accepted"]["markdown"], markup=False)


CV_HELP = """\
<!-- Your master CV, in Markdown. Save and close to keep it; delete everything to cancel. -->
"""


@cv_app.command("edit")
def cv_edit() -> None:
    """Open the accepted CV in $EDITOR and save it back. The text is never kept on disk."""
    with client_for(config_file.load()) as client:
        try:
            accepted = client.cv()["accepted"]
            current = accepted["markdown"] if accepted else ""
            # click writes a temporary file for the editor and removes it afterwards.
            edited = click.edit(CV_HELP + current, extension=".md", require_save=True)
            text = (edited or "").replace(CV_HELP, "", 1).strip()
            if not text or text == current.strip():
                err.print("No changes.")
                return
            client.save_cv(text)
        except OrinError as error:
            raise fail(str(error)) from error
    err.print("Saved your CV.")


applications_app = typer.Typer(help="The job search's openings and the drafts it made.")
app.add_typer(applications_app, name="applications")


@applications_app.callback(invoke_without_command=True)
def applications_list(context: typer.Context) -> None:
    """List openings the job search found, best match first."""
    if context.invoked_subcommand is not None:
        return
    with client_for(config_file.load()) as client:
        try:
            items = client.applications()
        except OrinError as error:
            raise fail(str(error)) from error
    if not items:
        out.print("No openings yet. Add a job search in Jobs on the board, and your job_boards.")
        return
    table = Table(title="Applications", title_justify="left")
    for column in ("id", "score", "role", "company", "status", "why"):
        table.add_column(column)
    for item in items:
        score = "" if item["score"] is None else str(item["score"])
        cells = (item["id"], score, item["title"], item["company"], item["status"], item["reason"])
        # Text cells print what boards and models wrote literally, never as Rich markup.
        table.add_row(*(Text(cell) for cell in cells))
    out.print(table)


@applications_app.command("show")
def applications_show(
    application_id: Annotated[str, typer.Argument(help="id from `orin applications`")],
) -> None:
    """Print an opening with its tailored CV and cover letter, as Markdown."""
    with client_for(config_file.load()) as client:
        try:
            item = client.application(application_id)
        except OrinError as error:
            raise fail(str(error)) from error
    lines = [f"# {item['title']} at {item['company']}", "", item["url"], ""]
    if item["score"] is not None:
        lines += [f"Score {item['score']}: {item['reason']}", ""]
    draft = item["draft"]
    if draft:
        lines += ["## Cover letter", "", draft["cover_letter"], "", "## CV", "", draft["cv"]]
    else:
        lines.append("No draft yet.")
    out.print("\n".join(lines), markup=False)


def _mark(application_id: str, status: str, done: str) -> None:
    with client_for(config_file.load()) as client:
        try:
            client.mark_application(application_id, status)
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(f"{done} {application_id}.", markup=False)


@applications_app.command("applied")
def applications_applied(
    application_id: Annotated[str, typer.Argument(help="id from `orin applications`")],
) -> None:
    """Mark an application as sent; Orin never sends it for you."""
    _mark(application_id, "applied", "Marked as applied:")


@applications_app.command("dismiss")
def applications_dismiss(
    application_id: Annotated[str, typer.Argument(help="id from `orin applications`")],
) -> None:
    """Dismiss an opening you don't want."""
    _mark(application_id, "dismissed", "Dismissed")


@applications_app.command("delete")
def applications_delete(
    application_id: Annotated[str, typer.Argument(help="id from `orin applications`")],
) -> None:
    """Delete an application and its draft."""
    with client_for(config_file.load()) as client:
        try:
            client.delete_application(application_id)
        except OrinError as error:
            raise fail(str(error)) from error
    err.print(f"Deleted {application_id}.", markup=False)


from orin.cli.agents import agents_app, scan_agents  # noqa: E402 - agents imports these helpers

app.add_typer(agents_app, name="agents")

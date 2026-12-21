"""The `orin` command: talk to Orin from any terminal."""

import sys
import time
from typing import Annotated, Any

import httpx
import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from orin.cli import config as config_file
from orin.cli.client import OrinClient, OrinError, Unreachable, local_answer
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

FINISHED = ("done", "cancelled")
OPEN = ("open", "picked_up", "waiting")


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
    new = Config(
        url=url,
        token=token or None,
        local_model_url=current.local_model_url,
        local_model=current.local_model,
    )
    with client_for(new) as client:
        try:
            client.check_access()
        except OrinError as error:
            raise fail(str(error)) from error
    path = config_file.save(new)
    err.print(Text(f"Signed in to {url}. Saved to {path}."))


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
    if finished["status"] == "cancelled":
        raise typer.Exit(1)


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

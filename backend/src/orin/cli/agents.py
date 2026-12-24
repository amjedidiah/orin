"""`orin agents`: find the agents on this machine, connect them to Orin and run their work."""

import shutil
import signal
import socket
import time
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer
from rich.table import Table

from orin import card_text
from orin.cli import config as config_file
from orin.cli import connections, discovery, service
from orin.cli.client import OrinError
from orin.cli.config import Config
from orin.cli.runner import Agent, Hub, Runner, RunnerError

agents_app = typer.Typer(
    help="Find Claude Code, Codex and local models on this machine and connect them to Orin.",
    no_args_is_help=True,
)
service_app = typer.Typer(
    help="Manage the macOS login service for the runner.", no_args_is_help=True
)
agents_app.add_typer(service_app, name="service")

# Tests swap these for stubs.
transport = None
POLL_SECONDS = discovery.CHECK_SECONDS


def _ui():
    from orin.cli import commands

    return commands


def _status(agent: discovery.FoundAgent, connected: bool) -> str:
    if not agent.runnable:
        return agent.note
    if connected:
        return "connected"
    if agent.signed_in:
        return "signed in, not connected"
    return agent.note


@agents_app.command("scan")
def scan(
    role: Annotated[
        str | None, typer.Option(help="Orin role for the agents you connect, e.g. coder")
    ] = None,
    workdir: Annotated[
        Path | None,
        typer.Option(help="Folder the runner works in; the current folder when unset"),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Connect without asking")] = False,
) -> None:
    """List the agents and local models on this machine and offer to connect each one."""
    scan_agents(config_file.load(), role, workdir, yes)


def scan_agents(config: Config, role: str | None, workdir: Path | None, yes: bool) -> None:
    ui = _ui()
    config = replace(config, url=config.url.rstrip("/") if config.url else None)
    found = discovery.find_agents()
    saved = connections.load()
    table = Table("Agent", "Where", "State")
    for agent in found:
        connected = agent.kind in saved and saved[agent.kind].url == config.url
        table.add_row(agent.name, agent.path, _status(agent, connected))
    models = discovery.find_local_models(transport=transport)
    if models:
        table.add_row(
            "Ollama", models.url, f"{len(models.models)} model(s): " + ", ".join(models.models[:5])
        )
    if not found and not models:
        ui.err.print("No Claude Code, Codex, Grok Build or Ollama found on this machine.")
        return
    ui.err.print(table)

    to_connect = [
        a
        for a in found
        if a.runnable and a.signed_in and not (a.kind in saved and saved[a.kind].url == config.url)
    ]
    if to_connect:
        with ui.client_for(config) as client:
            for agent in to_connect:
                if not yes and not typer.confirm(
                    f"Connect {agent.name} to Orin at {client.url}?", default=True
                ):
                    continue
                name = f"{agent.name} on {socket.gethostname()}"
                try:
                    created = client.create_agent(name, role)
                    agent_id = created["agent"]["id"]
                    try:
                        connections.keep_token(agent_id, created["token"])
                    except OrinError:
                        client.revoke_agent(agent_id)  # no token kept, so none left working
                        raise
                except OrinError as error:
                    raise ui.fail(str(error)) from error
                saved[agent.kind] = connections.Connection(
                    kind=agent.kind,
                    agent_id=agent_id,
                    name=agent.name,
                    url=client.url,
                    role=role,
                    workdir=str(workdir.resolve()) if workdir else None,
                )
                connections.save(saved)
                ui.err.print(f"Connected {agent.name} as {agent_id}. Run `orin agents run`.")

    if models and not config.has_local_model:
        model = models.models[0]
        if yes or typer.confirm(
            f"Use {model} from Ollama when Orin can't be reached?", default=True
        ):
            stored = config_file.read_file(config_file.config_path())
            config_file.save(replace(stored, local_model_url=models.url, local_model=model))
            ui.err.print(f"Saved {model} as the local model for `orin ask`.")


@agents_app.command("add-card")
def add_card(
    url: Annotated[str, typer.Argument(help="The card's address, or the agent's address")],
    name: Annotated[str | None, typer.Option(help="What to call it (default: the card's)")] = None,
    strength: Annotated[
        list[str] | None,
        typer.Option(help="What it's good at, for the router (repeatable); asks when left out"),
    ] = None,
    allow_other_host: Annotated[
        bool, typer.Option(help="Accept an endpoint on another host than the card")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Add it without asking")] = False,
) -> None:
    """Add an outside agent that Orin calls over A2A, from its Agent Card, after a preview."""
    ui = _ui()
    with ui.client_for(config_file.load()) as client:
        try:
            card = client.preview_card(url)
        except OrinError as error:
            raise ui.fail(str(error)) from error
        for line in card_text.preview_lines(card):
            ui.out.print(line, markup=False)
        if card["endpoint"] is None:
            raise ui.fail("Orin can't call this agent: its card names no endpoint it can use.")
        picked = strength if strength is not None else _pick_strengths(card)
        label = (name or card["name"]).strip()[:80] or "Outside agent"
        if not yes and not typer.confirm(f"Add {label} as an outside agent?", default=False):
            ui.err.print("Not added.")
            return
        try:
            created = client.add_card_agent(card["url"], label, picked, allow_other_host)
        except OrinError as error:
            raise ui.fail(str(error)) from error
    agent = created["agent"]
    ui.err.print(f"Added {agent['name']} ({agent['id']}), reached over A2A at {agent['endpoint']}.")


def _pick_strengths(card: dict) -> list[str]:
    """Ask which of the card's skills and tags the router should read, or the owner's words."""
    ui = _ui()
    choices = card_text.strength_choices(card)
    for number, choice in enumerate(choices, start=1):
        ui.err.print(f"  {number}. {choice}", markup=False)
    answer = typer.prompt(
        "Strengths (numbers or your own words, comma separated; blank for none)",
        default="",
        show_default=False,
    )
    picked = []
    for item in (part.strip() for part in answer.split(",")):
        if item.isdigit() and 1 <= int(item) <= len(choices):
            picked.append(choices[int(item) - 1])
        elif item:
            picked.append(item)
    return list(dict.fromkeys(picked))


def _change(agent_id: str, changes: dict, done: str) -> None:
    ui = _ui()
    with ui.client_for(config_file.load()) as client:
        try:
            agent = client.change_agent(agent_id, changes)
        except OrinError as error:
            raise ui.fail(str(error)) from error
    ui.err.print(done.format(name=agent["name"]), markup=False)
    shared = ", ".join(agent.get("sharing") or []) or "nothing"
    cap = agent.get("monthly_cap_usd")
    limits = [
        f"{agent['rate_per_minute']} calls a minute" if agent.get("rate_per_minute") else None,
        f"${cap:.2f} a month" if cap is not None else None,
        f"token until {agent['expires_at']}" if agent.get("expires_at") else None,
    ]
    ui.out.print(f"{agent['name']} ({agent['id']}): {agent['trust']}", markup=False)
    if agent["trust"] == "outside":
        ui.out.print(f"Shared with it: {shared}", markup=False)
    ui.out.print(f"Limits: {', '.join(x for x in limits if x) or 'none'}", markup=False)


@agents_app.command("trust")
def set_trust(
    agent_id: Annotated[str, typer.Argument(help="The agent's id")],
    level: Annotated[str, typer.Argument(help="own (trusted like you) or outside")],
) -> None:
    """Trust an agent like yourself (own), or hold its writes and limit it (outside)."""
    if level not in ("own", "outside"):
        raise _ui().fail("Trust is `own` or `outside`.")
    _change(agent_id, {"trust": level}, f"{{name}} is now {level}.")


@agents_app.command("share")
def share(
    agent_id: Annotated[str, typer.Argument(help="The agent's id")],
    memory: Annotated[bool, typer.Option(help="Remembered facts, also with handoffs")] = False,
    profile: Annotated[bool, typer.Option(help="Your profile")] = False,
    conversations: Annotated[bool, typer.Option(help="Recent conversations")] = False,
    vault: Annotated[bool, typer.Option(help="Synced notes from your folders")] = False,
) -> None:
    """Set what an outside agent may read; whatever isn't named stays unshared."""
    picked = {"memory": memory, "profile": profile, "conversations": conversations, "vault": vault}
    sharing = [name for name, on in picked.items() if on]
    _change(agent_id, {"sharing": sharing}, "Changed what {name} may read.")


@agents_app.command("limits")
def limits(
    agent_id: Annotated[str, typer.Argument(help="The agent's id")],
    per_minute: Annotated[int | None, typer.Option(help="Calls a minute it may make")] = None,
    monthly_cap: Annotated[
        float | None, typer.Option(help="US dollars it may spend a month, as it reports them")
    ] = None,
    expires_in_days: Annotated[
        int | None, typer.Option(help="Renew its token for this many days")
    ] = None,
    no_rate_limit: Annotated[bool, typer.Option(help="Remove the call limit")] = False,
    no_cap: Annotated[bool, typer.Option(help="Remove the spending cap")] = False,
    no_expiry: Annotated[bool, typer.Option(help="Let its token never run out")] = False,
) -> None:
    """Set an agent's call rate, monthly spending cap and token lifetime."""
    changes: dict = {}
    if per_minute is not None or no_rate_limit:
        changes["rate_per_minute"] = None if no_rate_limit else per_minute
    if monthly_cap is not None or no_cap:
        changes["monthly_cap_usd"] = None if no_cap else monthly_cap
    if expires_in_days is not None or no_expiry:
        changes["expires_in_days"] = None if no_expiry else expires_in_days
    if not changes:
        raise _ui().fail("Name a limit to change, e.g. --per-minute 20 or --monthly-cap 5.")
    _change(agent_id, changes, "Changed {name}'s limits.")


@agents_app.command("show")
def show(
    agent_id: Annotated[str, typer.Argument(help="The agent's id")],
    limit: Annotated[int, typer.Option(help="How much recent activity to show")] = 20,
) -> None:
    """Show an agent's track record over the last 90 days and its recent activity."""
    ui = _ui()
    with ui.client_for(config_file.load()) as client:
        try:
            agent = next((a for a in client.agents() if a["id"] == agent_id), None)
            if agent is None:
                raise ui.fail(f"No agent {agent_id}.")
            recent = client.agent_activity(agent_id, limit)
        except OrinError as error:
            raise ui.fail(str(error)) from error
    record = agent.get("record") or {}
    state = "available" if agent["available"] else (agent["reason"] or "unavailable")
    out = ui.out
    out.print(f"{agent['name']} ({agent['id']}): {state}", markup=False)
    days = record.get("window_days", 90)
    out.print(f"Last {days} days: {record.get('summary', 'no record')}", markup=False)
    extras = []
    if record.get("median_minutes") is not None:
        extras.append(f"median {record['median_minutes']} minutes to finish")
    if record.get("total_cost_usd"):
        extras.append(f"${record['total_cost_usd']:.2f} spent")
    for key, words in (
        ("cancelled", "cancelled"),
        ("breaches", "outside its guardrails"),
        ("plans_rejected", "plans rejected"),
    ):
        if record.get(key):
            extras.append(f"{record[key]} {words}")
    if extras:
        out.print("; ".join(extras), markup=False)
    if agent.get("flag"):
        out.print(f"Flagged: {agent['flag']}", markup=False)
    out.print("Recent activity:" if recent["items"] else "No activity yet.", markup=False)
    for item in recent["items"]:
        out.print(f"  {item['created_at']}  {item['text']}", markup=False)


@agents_app.command("credential")
def credential(
    agent_id: Annotated[str, typer.Argument(help="The outside agent's id")],
    clear: Annotated[bool, typer.Option(help="Forget the credential instead")] = False,
) -> None:
    """Set the API key or token an outside agent's card asks for. It is typed without being
    shown, stored sealed, and never shown again."""
    ui = _ui()
    with ui.client_for(config_file.load()) as client:
        try:
            if clear:
                agent = client.clear_credential(agent_id)
                ui.err.print(f"Forgot {agent['name']}'s credential.", markup=False)
                return
            value = typer.prompt("API key or token", hide_input=True).strip()
            if not value:
                raise ui.fail("Give the credential.")
            agent = client.set_credential(agent_id, value)
        except OrinError as error:
            raise ui.fail(str(error)) from error
    ui.err.print(f"Saved {agent['name']}'s credential.", markup=False)


@agents_app.command("list")
def list_connected() -> None:
    """The agents this machine connected, and the Orin each one works for."""
    ui = _ui()
    saved = connections.load()
    if not saved:
        ui.err.print("No agents connected from this machine. Run `orin agents scan`.")
        return
    table = Table("Agent", "Id", "Orin", "Role", "Folder")
    for c in saved.values():
        table.add_row(c.name, c.agent_id, c.url, c.role or "-", c.workdir or "current")
    ui.out.print(table)


@agents_app.command("disconnect")
def disconnect(
    kind: Annotated[str, typer.Argument(help="claude or codex")],
) -> None:
    """Revoke the agent's token in Orin and remove it from this machine."""
    ui = _ui()
    saved = connections.load()
    connection = saved.get(kind)
    if connection is None:
        raise ui.fail(f"{kind} isn't connected from this machine.")
    config = replace(config_file.load(), url=connection.url)
    with ui.client_for(config) as client:
        try:
            moved = client.revoke_agent(connection.agent_id)["moved"]
        except OrinError as error:
            raise ui.fail(str(error)) from error
    connections.forget_token(connection.agent_id)
    del saved[kind]
    connections.save(saved)
    ui.err.print(f"Disconnected {connection.name}.")
    if moved:
        ui.err.print(f"Orin moved {len(moved)} unfinished task(s) to other agents.")


def _agents(only: str | None, workdir: Path | None, server: str | None) -> list[Agent]:
    ui = _ui()
    saved = connections.load()
    if only is not None:
        saved = {k: v for k, v in saved.items() if k == only}
    if server is not None:
        saved = {k: v for k, v in saved.items() if v.url == server}
    if not saved:
        raise ui.fail("No agents to run. Run `orin agents scan` first.")
    agents = []
    for connection in saved.values():
        command = discovery.AGENTS[connection.kind][1]
        path = shutil.which(command)
        if path is None:
            ui.err.print(f"[yellow]{connection.name} isn't on PATH any more; skipping it.[/yellow]")
            continue
        try:
            token = connections.token(connection.agent_id)
        except OrinError as error:
            raise ui.fail(str(error)) from error
        folder = workdir or (Path(connection.workdir) if connection.workdir else Path.cwd())
        hub = Hub(connection.url, token, transport=transport)
        agents.append(Agent(connection.kind, connection.name, path, hub, folder.resolve()))
    if not agents:
        raise ui.fail("None of the connected agents is installed here.")
    return agents


@agents_app.command("run")
def run_agents(
    once: Annotated[bool, typer.Option(help="Check once and exit")] = False,
    only: Annotated[str | None, typer.Option(help="Run just this agent: claude or codex")] = None,
    workdir: Annotated[
        Path | None, typer.Option(help="Folder to work in, over the one set at scan")
    ] = None,
    server: Annotated[
        str | None, typer.Option(help="Run agents connected to this Orin URL")
    ] = None,
) -> None:
    """Pick up Orin's tasks for the connected agents and run them, until you stop it."""
    try:
        with service.runner_lock():
            _run_agents(once, only, workdir, server)
    except OrinError as error:
        raise _ui().fail(str(error)) from error


def _interrupt(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


def _run_agents(once: bool, only: str | None, workdir: Path | None, server: str | None) -> None:
    ui = _ui()
    agents = _agents(only, workdir, server)
    runner = Runner(log=lambda line: ui.err.print(line))
    names = ", ".join(f"{a.name} in {a.workdir}" for a in agents)
    ui.err.print(f"Running {names}. Ctrl-C stops.")
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        while True:
            for agent in agents:
                try:
                    runner.tick(agent)
                except RunnerError as error:
                    ui.err.print(f"[yellow]{agent.name}: {error}[/yellow]")
            if once:
                return
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        ui.err.print("Stopped. Orin moves unfinished tasks on at their deadline.")
    finally:
        signal.signal(signal.SIGTERM, previous)
        for agent in agents:
            agent.hub.close()


@service_app.command("start")
def start_service(
    workdir: Annotated[
        Path | None, typer.Option(help="Folder for all of this server's agents")
    ] = None,
) -> None:
    """Start the runner in the background and at every macOS login."""
    ui = _ui()
    config = config_file.load()
    if not config.url:
        raise ui.fail("Run `orin setup` to connect to Orin first.")
    try:
        service.start(config.url.rstrip("/"), workdir)
    except OrinError as error:
        raise ui.fail(str(error)) from error
    ui.err.print("The runner is registered to start at login.")


@service_app.command("stop")
def stop_service() -> None:
    """Stop the runner and remove it from macOS login."""
    try:
        service.stop()
    except OrinError as error:
        raise _ui().fail(str(error)) from error
    _ui().err.print("The runner's login service is disabled.")


@service_app.command("status")
def service_status() -> None:
    """Show whether the background runner is registered."""
    try:
        status = service.status()
    except OrinError as error:
        raise _ui().fail(str(error)) from error
    _ui().out.print(status, markup=False)

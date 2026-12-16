"""`orin agents`: find the agents on this machine, connect them to Orin and run their work."""

import shutil
import socket
import time
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer
from rich.table import Table

from orin.cli import config as config_file
from orin.cli import connections, discovery
from orin.cli.client import OrinError
from orin.cli.runner import Agent, Hub, Runner, RunnerError

agents_app = typer.Typer(
    help="Find Claude Code, Codex and local models on this machine and connect them to Orin.",
    no_args_is_help=True,
)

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
    ui = _ui()
    config = config_file.load()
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


def _agents(only: str | None, workdir: Path | None) -> list[Agent]:
    ui = _ui()
    saved = connections.load()
    if only is not None:
        saved = {k: v for k, v in saved.items() if k == only}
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
) -> None:
    """Pick up Orin's tasks for the connected agents and run them, until you stop it."""
    ui = _ui()
    agents = _agents(only, workdir)
    runner = Runner(log=lambda line: ui.err.print(line))
    names = ", ".join(f"{a.name} in {a.workdir}" for a in agents)
    ui.err.print(f"Running {names}. Ctrl-C stops.")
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
        for agent in agents:
            agent.hub.close()

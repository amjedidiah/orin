"""Run Orin handoffs in the logged-in macOS user's session and Keychain."""

import os
import plistlib
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from orin.cli import config, connections
from orin.cli.client import OrinError

LABEL = "ai.orin.agent-runner"


def supported() -> bool:
    return sys.platform == "darwin"


def _domain() -> str:
    if not supported():
        raise OrinError("The login service requires macOS. Run `orin agents run` in a terminal.")
    return f"gui/{os.getuid()}"


def _plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["/bin/launchctl", *args], capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise OrinError(f"Couldn't reach launchd: {error}") from error


@contextmanager
def runner_lock() -> Iterator[None]:
    if not supported():
        yield
        return
    import fcntl

    path = config.config_path().parent / "runner.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise OrinError("An Orin runner is already active for this configuration.") from error
        yield


def start(url: str, workdir: Path | None) -> None:
    domain = _domain()
    saved = [connection for connection in connections.load().values() if connection.url == url]
    if not saved:
        raise OrinError("Connect an agent to this Orin instance with `orin agents scan` first.")
    if workdir is None and any(connection.workdir is None for connection in saved):
        raise OrinError("Choose a folder with `orin agents service start --workdir <path>`.")
    if workdir is not None and not workdir.is_dir():
        raise OrinError("The runner's working folder must be an existing directory.")

    config_path = config.config_path().absolute()
    arguments = [sys.executable, "-m", "orin", "agents", "run", "--server", url]
    if workdir is not None:
        arguments.extend(("--workdir", str(workdir.resolve())))
    log = config_path.with_name("runner.log")
    # LaunchAgents get a narrow PATH. Preserve the user's executable search path without
    # copying credential variables or relative paths from the invoking shell.
    path = os.pathsep.join(
        directory for directory in os.get_exec_path() if os.path.isabs(directory)
    )
    document = plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": arguments,
            "EnvironmentVariables": {"ORIN_CONFIG": str(config_path), "PATH": path},
            "KeepAlive": True,
            "StandardErrorPath": str(log),
            "Umask": 0o077,
        }
    )
    plist = _plist_path()
    try:
        installed = plist.exists()
        if installed and plist.read_bytes() != document:
            raise OrinError("Stop the existing Orin login service before changing its settings.")
        if _launchctl("print", f"{domain}/{LABEL}").returncode == 0:
            if installed:
                return
            raise OrinError("Stop the existing Orin login service before starting it again.")

        with runner_lock():
            log.parent.mkdir(parents=True, exist_ok=True)
            plist.parent.mkdir(parents=True, exist_ok=True)
            if not installed:
                with TemporaryDirectory(dir=plist.parent) as folder:
                    temporary = Path(folder) / plist.name
                    temporary.write_bytes(document)
                    temporary.chmod(0o600)
                    temporary.replace(plist)
        try:
            result = _launchctl("bootstrap", domain, str(plist))
            if result.returncode != 0:
                raise OrinError(f"Couldn't start the login service: {result.stderr.strip()}")
        except OrinError:
            if not installed:
                plist.unlink(missing_ok=True)
            raise
    except OSError as error:
        raise OrinError(f"Couldn't install the login service: {error}") from error


def stop() -> None:
    target = f"{_domain()}/{LABEL}"
    if _launchctl("print", target).returncode == 0:
        result = _launchctl("bootout", target)
        if result.returncode != 0:
            raise OrinError(f"Couldn't stop the login service: {result.stderr.strip()}")
    try:
        _plist_path().unlink(missing_ok=True)
    except OSError as error:
        raise OrinError(f"Couldn't remove the login service: {error}") from error


def status() -> str:
    target = f"{_domain()}/{LABEL}"
    if _launchctl("print", target).returncode == 0:
        return f"Registered with launchd. Log: {config.config_path().with_name('runner.log')}"
    if _plist_path().exists():
        return "Configured to start at login."
    return "The runner's login service is disabled."

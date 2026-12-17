"""Orin: routes each task to the best-fit model or agent."""


def main() -> None:
    import sys

    from orin.cli import app
    from orin.cli.config import load

    if len(sys.argv) == 1 and sys.stdin.isatty() and sys.stdout.isatty() and not load().url:
        app(["setup"])
        return

    app()

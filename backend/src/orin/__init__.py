"""Orin: routes each task to the best-fit model or agent."""


def main() -> None:
    from orin.cli import app

    app()

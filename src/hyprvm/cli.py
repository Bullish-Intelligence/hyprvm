"""The command-line interface of hyprvm."""

import typer

import hyprvm

app = typer.Typer(help="Boot a Hyprland home config in a headless VM.", no_args_is_help=True)


@app.callback()
def main() -> None:
    """Boot a Hyprland home config in a headless VM."""


@app.command()
def version() -> None:
    """Print the version of hyprvm."""
    typer.echo(hyprvm.__version__)

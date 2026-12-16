"""The command-line interface prints the version."""

from typer.testing import CliRunner

import hyprvm
from hyprvm.cli import app


def test_version_command_prints_the_version() -> None:
    """`hyprvm version` prints `__version__`."""
    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.output.strip() == hyprvm.__version__

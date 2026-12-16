"""The version of the package is the version in the package metadata."""

from importlib.metadata import version

import hyprvm


def test_the_version_is_the_metadata_version() -> None:
    """`__version__` reads the installed metadata of the distribution."""
    assert hyprvm.__version__ == version("hyprvm")

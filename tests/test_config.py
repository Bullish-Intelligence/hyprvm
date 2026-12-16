import json
from pathlib import Path

import pytest

from hyprvm.common import LoudFailure
from hyprvm.config import (
    Project,
    load_project,
    nixpkgs_ref,
    nixpkgs_rev,
    parse_project,
    parse_resolution,
)


def lock(root_inputs: dict, nodes: dict) -> dict:
    return {"root": "root", "nodes": {"root": {"inputs": root_inputs}, **nodes}}


def test_parse_resolution() -> None:
    assert parse_resolution("2256x1504") == (2256, 1504)
    with pytest.raises(LoudFailure):
        parse_resolution("big")


def test_defaults_without_file(tmp_path: Path) -> None:
    p = load_project(tmp_path)
    assert isinstance(p, Project)
    assert p.source is None
    assert p.resolution == "1280x800"
    assert p.assets_dir == tmp_path


def test_load_project_reads_file(tmp_path: Path) -> None:
    (tmp_path / "hyprvm.toml").write_text(
        """
[defaults]
resolution = "1920x1080"
scale = 1.25
gpu = "virgl"
home_attr = "me"

[guest]
modules = ["nix/guest.nix"]
substituters = ["https://cache.example.org"]
trusted_public_keys = ["cache.example.org-1:abc"]

[guest.inputs]
tool = "github:owner/tool/v1"

[guest.logs]
"app.log" = "cat ~/app.log"

[stage]
home_dirs = [".config/kitty"]
hook = "sh hook.sh"

[paths]
gates = "ci/gates"
"""
    )
    p = load_project(tmp_path)
    assert p.resolution == "1920x1080"
    assert p.scale == 1.25
    assert p.gpu == "virgl"
    assert p.home_attr == "me"
    assert p.guest_modules == [tmp_path / "nix/guest.nix"]
    assert p.guest_inputs == {"tool": "github:owner/tool/v1"}
    assert p.guest_logs == {"app.log": "cat ~/app.log"}
    assert p.home_dirs == [".config/kitty"]
    assert p.hook == "sh hook.sh"
    assert p.gates == tmp_path / "ci/gates"
    assert p.assets_dir == tmp_path / "ci"  # the parent of the gates directory
    assert p.baselines_dir == tmp_path / "ci" / "baselines"
    assert p.nix_args() == [
        "--extra-substituters",
        "https://cache.example.org",
        "--extra-trusted-public-keys",
        "cache.example.org-1:abc",
    ]


@pytest.mark.parametrize(
    "data",
    [
        {"nope": {}},
        {"defaults": {"colour": "red"}},
        {"defaults": {"gpu": "cuda"}},
        {"guest": {"modules": "not-a-list"}},
        {"guest": {"inputs": {"a": 1}}},
    ],
)
def test_bad_config_fails_loud(data: dict, tmp_path: Path) -> None:
    with pytest.raises(LoudFailure):
        parse_project(data, tmp_path)


def test_nixpkgs_rev_root_input() -> None:
    lk = lock({"nixpkgs": "nixpkgs_2"}, {"nixpkgs_2": {"locked": {"rev": "abc"}}})
    assert nixpkgs_rev(lk) == "abc"


def test_nixpkgs_rev_follows_path() -> None:
    lk = lock(
        {"nixpkgs": ["minix", "nixpkgs"], "minix": "minix"},
        {"minix": {"inputs": {"nixpkgs": "nixpkgs_6"}}, "nixpkgs_6": {"locked": {"rev": "def"}}},
    )
    assert nixpkgs_rev(lk) == "def"


def test_nixpkgs_rev_via_named_input() -> None:
    lk = lock(
        {"minix": "minix"},
        {"minix": {"inputs": {"nixpkgs": "np"}}, "np": {"locked": {"rev": "123"}}},
    )
    assert nixpkgs_rev(lk, "minix") == "123"
    with pytest.raises(LoudFailure):
        nixpkgs_rev(lk)


def test_nixpkgs_rev_missing_node() -> None:
    with pytest.raises(LoudFailure):
        nixpkgs_rev(lock({"nixpkgs": "gone"}, {}))


def test_nixpkgs_ref(tmp_path: Path) -> None:
    p = Project(root=tmp_path)
    assert nixpkgs_ref(p, "deadbeef") == "github:NixOS/nixpkgs/deadbeef"
    assert nixpkgs_ref(p, "github:me/nixpkgs/x") == "github:me/nixpkgs/x"
    with pytest.raises(LoudFailure):
        nixpkgs_ref(p, None)  # no flake.lock
    (tmp_path / "flake.lock").write_text(json.dumps(lock({"nixpkgs": "n"}, {"n": {"locked": {"rev": "r1"}}})))
    assert nixpkgs_ref(p, None) == "github:NixOS/nixpkgs/r1"

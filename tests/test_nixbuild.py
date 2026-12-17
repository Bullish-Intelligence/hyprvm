from pathlib import Path

import pytest

from hyprvm.common import LoudFailure
from hyprvm.config import Project
from hyprvm.nixbuild import configuration_nix, flake_text, pick_home_attr, seed_digest


def test_flake_text_has_inputs_and_modules() -> None:
    txt = flake_text("github:NixOS/nixpkgs/abc", {"tool": "github:o/tool/v1"}, [Path("/x/guest.nix")])
    assert 'inputs.nixpkgs.url = "github:NixOS/nixpkgs/abc";' in txt
    assert 'inputs.tool.url = "github:o/tool/v1";' in txt
    assert "/x/guest.nix" in txt
    assert "specialArgs = { inherit inputs; guestUser =" in txt


def test_flake_text_is_stable() -> None:
    a = flake_text("n", {"b": "u2", "a": "u1"}, [])
    b = flake_text("n", {"a": "u1", "b": "u2"}, [])
    assert a == b


def test_configuration_nix_has_key_and_memory() -> None:
    txt = configuration_nix("ssh-ed25519 AAAA test", 3000)
    assert '"ssh-ed25519 AAAA test"' in txt
    assert "memorySize = 3000;" in txt
    assert "link-home.sh" in txt


def test_configuration_does_not_name_the_home() -> None:
    # the image must stay the same when the home changes
    assert "homeConfigurations" not in configuration_nix("k", 1)
    assert "activation" not in configuration_nix("k", 1)


def test_seed_digest_follows_files(tmp_path: Path) -> None:
    mod = tmp_path / "m.nix"
    mod.write_text("{}")
    seeds = tmp_path / "seeds"
    seeds.mkdir()
    (seeds / "a.toml").write_text("1")
    p = Project(root=tmp_path, guest_modules=[mod], guest_watch=[seeds])
    d1 = seed_digest(p)
    assert d1 == seed_digest(p)
    (seeds / "a.toml").write_text("2")
    assert seed_digest(p) != d1


def test_pick_home_attr() -> None:
    assert pick_home_attr(["only"]) == "only"
    assert pick_home_attr(["a", "me"], "me") == "me"
    with pytest.raises(LoudFailure):
        pick_home_attr(["a", "b"], "me")


def test_login_script_starts_hyprland_through_start_hyprland_with_the_lua_entry() -> None:
    txt = configuration_nix("ssh-ed25519 AAA", 1024)
    assert "exec start-hyprland -- --config /mnt/host/hypr/_vm_entry.lua" in txt
    assert "exec Hyprland" not in txt
    assert "hyprland.conf" not in txt

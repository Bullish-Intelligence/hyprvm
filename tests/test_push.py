import os
from pathlib import Path

import pytest

from hyprvm.common import LoudFailure
from hyprvm.push import LINK_HOME_SH, resolve_hypr, rewrite_host_home, sync_dir


def test_sync_dir_copies_and_removes(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("a")
    (src / "sub" / "b.txt").write_text("b")
    dst.mkdir()
    (dst / "stale.txt").write_text("old")
    sync_dir(src, dst)
    assert (dst / "a.txt").read_text() == "a"
    assert (dst / "sub" / "b.txt").read_text() == "b"
    assert not (dst / "stale.txt").exists()


def test_sync_dir_keeps_unchanged_file(tmp_path: Path) -> None:
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "big").write_text("same")
    sync_dir(src, dst)
    before = (dst / "big").stat().st_ino
    sync_dir(src, dst)
    assert (dst / "big").stat().st_ino == before
    (src / "big").write_text("different size")
    os.utime(src / "big", None)
    sync_dir(src, dst)
    assert (dst / "big").read_text() == "different size"


def test_rewrite_host_home(tmp_path: Path) -> None:
    f = tmp_path / "c.toml"
    f.write_text('a = "/home/andrew/.config/x"\nb = "/home/ric/.config"\nc = /home/bob\n')
    (tmp_path / "bin").write_bytes(b"\xff\xfe/home/andrew/")
    rewrite_host_home(tmp_path, open(os.devnull, "w"))
    assert f.read_text() == 'a = "/home/ric/.config/x"\nb = "/home/ric/.config"\nc = /home/ric\n'


def test_resolve_hypr_from_config(tmp_path: Path) -> None:
    d = tmp_path / "lua"
    d.mkdir()
    (d / "main.lua").write_text("")
    assert resolve_hypr(str(d), None) == d
    other = tmp_path / "other"
    other.mkdir()
    (other / "hyprland.lua").write_text("")
    assert resolve_hypr(str(other), None) == other


def test_resolve_hypr_refuses_a_config_without_a_lua_entry(tmp_path: Path) -> None:
    conf = tmp_path / "h.conf"
    conf.write_text("")
    with pytest.raises(LoudFailure, match="main.lua or hyprland.lua") as exc:
        resolve_hypr(str(conf), None)
    assert exc.value.code == 1
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(LoudFailure, match="main.lua or hyprland.lua"):
        resolve_hypr(str(empty), None)
    with pytest.raises(LoudFailure):
        resolve_hypr(str(tmp_path / "missing"), None)


def test_resolve_hypr_from_home(tmp_path: Path) -> None:
    hypr = tmp_path / "home-files" / ".config" / "hypr"
    hypr.mkdir(parents=True)
    with pytest.raises(LoudFailure, match="no hypr/main.lua or hypr/hyprland.lua") as exc:
        resolve_hypr(None, tmp_path)
    assert exc.value.code == 1
    (hypr / "hyprland.lua").write_text("")
    assert resolve_hypr(None, tmp_path) == hypr
    with pytest.raises(LoudFailure):
        resolve_hypr(None, None)


def test_link_script_has_mount_placeholder() -> None:
    assert "__MNT__" in LINK_HOME_SH


def test_resolve_activation_refuses_a_conf_file_before_any_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hyprvm.cli as cli_mod
    from hyprvm.config import Project

    def no_build(*_a: object, **_k: object) -> None:
        raise AssertionError("the host check must run before a build")

    monkeypatch.setattr(cli_mod, "build_activation", no_build)
    monkeypatch.setattr(cli_mod, "run_pre_build", no_build)
    conf = tmp_path / "some.conf"
    conf.write_text("")
    with pytest.raises(LoudFailure, match="Lua config") as exc:
        cli_mod.resolve_activation(
            Project(root=tmp_path),
            config=str(conf),
            home_attr=None,
            no_home=True,
            overrides=[],
            resolution="1280x800",
            scale=1.0,
            variables={},
            log_fh=open(os.devnull, "w"),
        )
    assert exc.value.code == 1

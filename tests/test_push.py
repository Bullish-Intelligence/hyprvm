import os
from pathlib import Path
from typing import Any

import pytest

from hyprvm.common import LoudFailure
from hyprvm.push import LINK_HOME_SH, _resolve_hypr, conf_unsupported, parse_hypr_version, rewrite_host_home, sync_dir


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
    conf = tmp_path / "h.conf"
    conf.write_text("")
    assert _resolve_hypr(str(conf), None) == ("conf", conf)
    d = tmp_path / "lua"
    d.mkdir()
    (d / "main.lua").write_text("")
    assert _resolve_hypr(str(d), None) == ("lua", d)
    with pytest.raises(LoudFailure):
        _resolve_hypr(str(tmp_path / "missing.txt"), None)


def test_resolve_hypr_from_home(tmp_path: Path) -> None:
    hypr = tmp_path / "home-files" / ".config" / "hypr"
    hypr.mkdir(parents=True)
    (hypr / "hyprland.lua").write_text("")
    assert _resolve_hypr(None, tmp_path) == ("lua", hypr)
    with pytest.raises(LoudFailure):
        _resolve_hypr(None, None)


def test_link_script_has_mount_placeholder() -> None:
    assert "__MNT__" in LINK_HOME_SH


def test_parse_hypr_version() -> None:
    assert parse_hypr_version({"version": "0.57.2", "tag": "v0.57.2"}) == (0, 57, 2)
    assert parse_hypr_version({"tag": "v0.56.1-12-gabc"}) == (0, 56, 1)
    assert parse_hypr_version({"version": "0.55"}) == (0, 55, 0)
    assert parse_hypr_version({"version": "unknown"}) is None
    assert parse_hypr_version({}) is None


def test_conf_unsupported_from_0_57() -> None:
    assert conf_unsupported((0, 56, 2)) is None
    assert conf_unsupported((0, 50, 0)) is None
    assert conf_unsupported(None) is None
    for v in ((0, 57, 0), (0, 57, 2), (1, 0, 0)):
        why = conf_unsupported(v)
        assert why is not None
        assert "Lua" in why and "--nixpkgs" in why


def test_push_refuses_conf_on_lua_only_hyprland(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hyprvm.push as push_mod

    wrote: list[str] = []
    monkeypatch.setattr(push_mod, "write_share", lambda *_a: wrote.append("share"))

    class Guest057:
        def query(self, what: list[str], log_fh: object = None) -> dict[str, object]:
            return {"version": {"version": "0.57.2", "tag": "v0.57.2"}}

    src = push_mod.Source("conf", tmp_path, "h.conf")
    inst: Any = object()
    guest: Any = Guest057()
    with pytest.raises(LoudFailure, match="reads only Lua"):
        push_mod.push_source(inst, guest, src, open(os.devnull, "w"))
    assert wrote == []

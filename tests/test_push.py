import os
from pathlib import Path

import pytest

from hyprvm.common import LoudFailure
from hyprvm.push import LINK_HOME_SH, _resolve_hypr, rewrite_host_home, sync_dir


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

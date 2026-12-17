import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import hyprvm.app as app_mod
from hyprvm.app import APP_LINK_SCRIPT, AppLink, build_app, link_script, parse_store_path, restart_app
from hyprvm.common import LoudFailure
from hyprvm.config import DEFAULT_APP_LINK, AppConfig, Project, parse_project
from hyprvm.push import LINK_HOME_SH, stage_source, write_share
from hyprvm.vm import Guest

NULL = open(os.devnull, "w")


def parse(toml: dict[str, Any], tmp_path: Path) -> Project:
    return parse_project(toml, tmp_path)


def test_app_table_is_optional(tmp_path: Path) -> None:
    assert parse({}, tmp_path).app is None


def test_app_defaults(tmp_path: Path) -> None:
    p = parse({"app": {"package": ".#default"}}, tmp_path)
    assert p.app == AppConfig(package=".#default", link=DEFAULT_APP_LINK, restart=None)


def test_app_all_keys(tmp_path: Path) -> None:
    p = parse({"app": {"package": ".#app", "link": "/opt/x/app", "restart": "pkill app; setsid app &"}}, tmp_path)
    assert p.app == AppConfig(".#app", "/opt/x/app", "pkill app; setsid app &")


@pytest.mark.parametrize(
    "table",
    [
        {},  # no package
        {"package": ""},
        {"package": 3},
        {"package": ".#x", "bogus": 1},
        {"package": ".#x", "link": "relative/app"},
        {"package": ".#x", "link": "/"},
        {"package": ".#x", "link": "/run/../etc"},
        {"package": ".#x", "link": "/run/a b"},
        {"package": ".#x", "link": "/run/$(x)"},
        {"package": ".#x", "restart": ""},
        {"package": ".#x", "restart": 5},
    ],
)
def test_app_table_rejects_bad_values(table: dict[str, Any], tmp_path: Path) -> None:
    with pytest.raises(LoudFailure):
        parse({"app": table}, tmp_path)


def test_app_must_be_a_table(tmp_path: Path) -> None:
    with pytest.raises(LoudFailure):
        parse({"app": "x"}, tmp_path)


def test_parse_store_path_takes_the_first_output() -> None:
    out = "warning: x\n/nix/store/aaa-app\n/nix/store/bbb-app-dev\n"
    assert parse_store_path(out) == Path("/nix/store/aaa-app")
    with pytest.raises(LoudFailure):
        parse_store_path("nothing here\n")


def test_link_script() -> None:
    s = link_script("/run/hyprvm/app", Path("/nix/store/aaa-app"))
    assert "sudo mkdir -p /run/hyprvm" in s
    assert "sudo ln -sfn /nix/store/aaa-app /run/hyprvm/app" in s


def test_link_script_runs_before_setup_in_link_home() -> None:
    assert "__APP_LINK__" in LINK_HOME_SH
    assert LINK_HOME_SH.index("__APP_LINK__") < LINK_HOME_SH.index("setup.sh")


def test_build_app_without_table(tmp_path: Path) -> None:
    assert build_app(Project(root=tmp_path), NULL) is None


def test_build_app_runs_nix_and_keeps_the_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "store-app"
    out.mkdir()
    calls: list[list[str]] = []

    def fake(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        assert kw["cwd"] == tmp_path
        return subprocess.CompletedProcess(cmd, 0, f"/nix/store/x\n{out}\n", "")

    monkeypatch.setattr(app_mod, "run_checked", fake)
    monkeypatch.setattr(app_mod, "parse_store_path", lambda _s: out)
    monkeypatch.setattr(app_mod, "_BUILT", {})
    project = Project(root=tmp_path, app=AppConfig(".#default", "/run/hyprvm/app", "restart-me"))
    plan = build_app(project, NULL)
    assert plan == AppLink("/run/hyprvm/app", out, "restart-me")
    assert calls[0][:3] == ["nix", "build", ".#default"]
    assert "--no-link" in calls[0]
    build_app(project, NULL)
    assert len(calls) == 1  # built once per process


class FakeGuest(Guest):
    def __init__(self, rc: int, out: str = "", err: str = "") -> None:
        super().__init__(0, Path("key"), Path("ctl"))
        self.rc, self.out, self.err = rc, out, err
        self.cmds: list[str] = []

    def run_rc(self, remote: str, **_kw: Any) -> subprocess.CompletedProcess[str]:
        self.cmds.append(remote)
        return subprocess.CompletedProcess(remote, self.rc, self.out, self.err)


def test_restart_uses_the_guest_environment() -> None:
    g = FakeGuest(0, "started")
    ms = restart_app(g, AppLink("/run/hyprvm/app", Path("/nix/store/a"), "setsid app &"), NULL)
    assert ms >= 0
    assert "WAYLAND_DISPLAY" in g.cmds[0]
    assert g.cmds[0].endswith("setsid app &")


def test_restart_without_command_does_nothing() -> None:
    g = FakeGuest(0)
    assert restart_app(g, AppLink("/l", Path("/nix/store/a")), NULL) == 0
    assert g.cmds == []


def test_restart_failure_is_loud() -> None:
    with pytest.raises(LoudFailure, match="rc=3"):
        restart_app(FakeGuest(3, "", "boom"), AppLink("/l", Path("/nix/store/a"), "false"), NULL)


def test_restart_timeout_hint() -> None:
    with pytest.raises(LoudFailure, match="detach"):
        restart_app(FakeGuest(124), AppLink("/l", Path("/nix/store/a"), "sleep 99"), NULL)


# --- hooks without a home ---------------------------------------------------------------------------------------


def hook_project(tmp_path: Path, hook: str) -> Project:
    return Project(root=tmp_path, hook=hook)


def run_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    conf = tmp_path / "h.conf"
    conf.write_text("")
    project = hook_project(tmp_path, 'env | grep "^HYPRVM_" | sort > "$HYPRVM_ROOT/hook.env"')
    with stage_source(project, config=str(conf), resolution="1280x800", scale=1.0, log_fh=NULL, **kw):
        pass


def test_stage_hook_runs_without_a_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HYPRVM_ACTIVATION", raising=False)
    monkeypatch.delenv("HYPRVM_PATH_BIN", raising=False)
    run_stage(tmp_path, monkeypatch)
    env = (tmp_path / "hook.env").read_text()
    assert "HYPRVM_STAGE=" in env
    assert "HYPRVM_ROOT=" in env
    assert "HYPRVM_ACTIVATION" not in env
    assert "HYPRVM_PATH_BIN" not in env


def test_stage_hook_is_skipped_when_a_home_project_stages_a_plain_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_stage(tmp_path, monkeypatch, homeless=False)
    assert not (tmp_path / "hook.env").exists()


def test_stage_hook_with_a_home_sets_the_home_variables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    act = tmp_path / "act"
    (act / "home-path" / "bin").mkdir(parents=True)
    run_stage(tmp_path, monkeypatch, activation=act)
    env = (tmp_path / "hook.env").read_text()
    assert f"HYPRVM_ACTIVATION={act}" in env
    assert f"HYPRVM_PATH_BIN={(act / 'home-path' / 'bin').resolve()}" in env


# --- the share --------------------------------------------------------------------------------------------------


def fake_instance(share: Path) -> Any:
    share.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(share_dir=share, resolution="1280x800", scale=1.0)


def staged_source(tmp_path: Path, app: AppLink | None) -> Any:
    from hyprvm.push import Source

    stage = tmp_path / "stage"
    (stage / "hypr").mkdir(parents=True, exist_ok=True)
    (stage / "hypr" / "hyprland.conf").write_text("")
    return Source("conf", stage, "h.conf", app=app)


def test_write_share_writes_and_removes_the_app_link(tmp_path: Path) -> None:
    inst = fake_instance(tmp_path / "share")
    app = AppLink("/run/hyprvm/app", Path("/nix/store/a-app"), None)
    write_share(inst, staged_source(tmp_path, app), NULL)
    f = tmp_path / "share" / APP_LINK_SCRIPT
    assert "sudo ln -sfn /nix/store/a-app /run/hyprvm/app" in f.read_text()
    write_share(inst, staged_source(tmp_path, None), NULL)  # `push --no-app`
    assert not f.exists()


# --- when restart runs ------------------------------------------------------------------------------------------


def test_push_runs_restart_and_boot_does_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import inspect

    import hyprvm.push as push_mod

    calls: list[str] = []
    monkeypatch.setattr(push_mod, "write_share", lambda *_a: None)
    monkeypatch.setattr(push_mod, "link_home", lambda *_a: None)
    monkeypatch.setattr(push_mod, "check_conf_supported", lambda *_a: None)
    monkeypatch.setattr(push_mod, "check_dispatch_output", lambda *_a: None)
    monkeypatch.setattr(push_mod, "hypr_config_errors", lambda *_a: [])
    monkeypatch.setattr(push_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(push_mod, "restart_app", lambda _g, a, _l: calls.append(a.restart or "") or 7)

    class Hypr(FakeGuest):
        def hyprctl(self, args: str, log_fh: Any = None, *, timeout: float = 20.0) -> str:
            return "ok"

    inst: Any = SimpleNamespace(hypr_mode="conf")
    src = staged_source(tmp_path, AppLink("/l", Path("/nix/store/a"), "restart-me"))
    timings = push_mod.push_source(inst, Hypr(0), src, NULL)
    assert calls == ["restart-me"]
    assert timings["app_restart"] == 7
    src = staged_source(tmp_path, AppLink("/l", Path("/nix/store/a"), None))
    assert "app_restart" not in push_mod.push_source(inst, Hypr(0), src, NULL)
    assert calls == ["restart-me"]
    assert "restart_app" not in inspect.getsource(push_mod.boot_instance)

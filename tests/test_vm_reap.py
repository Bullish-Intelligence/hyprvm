"""Reap keeps a booting VM, removes a dead one, and a VM name has one owner."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hyprvm import cli, vm
from hyprvm.common import ORPHAN_SHM_MIN_AGE_S, LoudFailure, vms_dir


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A private state dir and a private scratch root: the test never touches real VMs."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HYPRVM_SCRATCH", str(tmp_path / "scratch"))
    (tmp_path / "scratch").mkdir()
    monkeypatch.setattr(vm, "_HELD_LOCKS", {})
    yield tmp_path
    for fh in list(vm._HELD_LOCKS.values()):
        fh.close()


def _make(tmp_path: Path, name: str, *, owner: bool = False) -> vm.Instance:
    return vm.make_instance(
        0,
        name,
        tmp_path / "out",
        tmp_path / "key",
        resolution="1280x800",
        mem=512,
        cores=1,
        owner=owner,
        scale=1.0,
        log_path=tmp_path / "run.log",
        gpu="soft",
        flake=str(tmp_path),
    )


def _drop_own_lock(name: str) -> None:
    """Close the lock of this process. Same effect as the creating process dying."""
    vm._HELD_LOCKS.pop(name).close()


_HOLDER = """
import sys
from hyprvm import vm
vm.acquire_vm_lock(sys.argv[1])
print("ready", flush=True)
sys.stdin.read()
"""


class _Holder:
    """Another process that holds the lock of a name, as `up` does while it boots."""

    def __init__(self, tmp_path: Path, name: str) -> None:
        env = {**os.environ, "XDG_STATE_HOME": str(tmp_path / "state"), "HYPRVM_SCRATCH": str(tmp_path / "scratch")}
        self.proc = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, name], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        assert self.proc.stdout is not None
        assert self.proc.stdout.readline().strip() == "ready"

    def stop(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        self.proc.wait(10)


def _backdate(inst: vm.Instance) -> None:
    old = time.time() - ORPHAN_SHM_MIN_AGE_S - 10
    for d in (inst.sock_dir, inst.run_dir):
        os.utime(d, (old, old))


def test_reap_keeps_a_booting_vm_of_a_live_process(env: Path) -> None:
    """The race: scratch and state exist, no QEMU pid yet, and the creating process lives."""
    inst = _make(env, "boot")
    assert inst.pid is None
    inst.started = time.time() - 3600  # age must not matter: the lock decides
    inst.save()
    _backdate(inst)
    _drop_own_lock("boot")  # reap runs in another process, so a child holds the lock
    holder = _Holder(env, "boot")
    try:
        assert vm.reap(sys.stdout) == []
        assert inst.sock_dir.is_dir()
        assert inst.state_file.is_file()
    finally:
        holder.stop()


def test_reap_keeps_the_vm_of_this_process(env: Path) -> None:
    """The same process holds the lock (gate and tour call reap while they own VMs)."""
    inst = _make(env, "own")
    assert vm.reap(sys.stdout) == []
    assert inst.sock_dir.is_dir()


def test_reap_removes_a_vm_whose_creator_died(env: Path) -> None:
    """A crashed `up`: no QEMU pid, no lock holder. The OS dropped the lock, so reap removes it."""
    inst = _make(env, "dead")
    _drop_own_lock("dead")
    actions = vm.reap(sys.stdout)
    assert any("stale VM dead" in a for a in actions)
    assert not inst.sock_dir.exists()
    assert not inst.run_dir.exists()
    assert not vm.lock_path("dead").exists()


def test_reap_removes_a_run_vm_whose_owner_died(env: Path) -> None:
    inst = _make(env, "owner", owner=True)
    _drop_own_lock("owner")
    inst.owner_pid = 2**22 + 12345  # no such process
    inst.save()
    assert vm.reap(sys.stdout)
    assert not inst.sock_dir.exists()


def test_reap_keeps_a_run_vm_with_a_live_owner_and_no_lock_holder(env: Path) -> None:
    inst = _make(env, "live-owner", owner=True)
    _drop_own_lock("live-owner")
    assert vm.reap(sys.stdout) == []
    assert inst.sock_dir.is_dir()


def test_reap_removes_a_vm_with_no_lock_file(env: Path) -> None:
    """A VM with no lock file has no holder. With no live QEMU it is stale, whatever its age."""
    inst = _make(env, "nolock")
    _drop_own_lock("nolock")
    vm.lock_path("nolock").unlink()
    assert any("stale VM nolock" in a for a in vm.reap(sys.stdout))
    assert not inst.sock_dir.exists()


def test_reap_keeps_scratch_of_a_held_lock_without_state(env: Path) -> None:
    """The window inside make_instance: the scratch dir exists, the state file does not."""
    inst = _make(env, "nostate")
    inst.state_file.unlink()
    _backdate(inst)
    _drop_own_lock("nostate")
    holder = _Holder(env, "nostate")
    try:
        assert vm.reap(sys.stdout) == []
        assert inst.sock_dir.is_dir()
    finally:
        holder.stop()
    assert vm.reap(sys.stdout)  # holder gone: now it is an orphan
    assert not inst.sock_dir.exists()


def test_the_same_name_twice_fails_clearly(env: Path) -> None:
    holder = _Holder(env, "dup")
    try:
        with pytest.raises(LoudFailure, match=r"already starting or running"):
            vm.acquire_vm_lock("dup", wait=0.3)
        with pytest.raises(LoudFailure, match=r"already starting or running"):
            _make(env, "dup")
        assert not (vms_dir() / "dup" / "state.json").exists()
    finally:
        holder.stop()


def test_make_instance_refuses_an_existing_vm(env: Path) -> None:
    _make(env, "exists")
    vm.release_vm_lock("exists")
    with pytest.raises(LoudFailure, match="already exists"):
        _make(env, "exists")


def test_a_state_file_with_an_unknown_field_is_refused(env: Path) -> None:
    inst = _make(env, "fields")
    data = json.loads(inst.state_file.read_text())
    data["future_field"] = 1
    with pytest.raises(TypeError, match="future_field"):
        vm.Instance.from_dict(data)


def _break_state(inst: vm.Instance, how: str) -> None:
    """Write a state file that does not load."""
    data = json.loads(inst.state_file.read_text())
    if how == "unknown":
        data["hypr_mode"] = "conf"  # a field of hyprvm 0.1.1
    elif how == "missing":
        del data["ssh_port"]
    elif how == "path":
        del data["sock_dir"]
    inst.state_file.write_text("{not json" if how == "json" else json.dumps(data))


_BREAKS = ["unknown", "missing", "path", "json"]


@pytest.mark.parametrize("how", _BREAKS)
def test_a_state_file_that_does_not_load_is_unreadable(env: Path, how: str) -> None:
    inst = _make(env, "old")
    _break_state(inst, how)
    assert vm.read_state(inst.state_file) is None
    assert vm.list_instances() == []
    assert vm.list_unreadable() == [inst.state_file]
    with pytest.raises(LoudFailure, match="does not load") as exc:
        vm.load_instance("old")
    assert exc.value.code == vm.EXIT_VM


@pytest.mark.parametrize("how", _BREAKS)
def test_status_lists_an_unreadable_vm_with_its_path(env: Path, how: str) -> None:
    inst = _make(env, "old")
    good = _make(env, "good")
    _break_state(inst, how)
    runner = CliRunner()
    text = runner.invoke(cli.app, ["status"])
    assert text.exit_code == 0
    assert "UNREADABLE" in text.output
    assert str(inst.state_file) in text.output
    assert "good" in text.output
    rows = json.loads(runner.invoke(cli.app, ["status", "--json"]).output)
    assert {r["name"]: r["state"] for r in rows} == {"old": "UNREADABLE", "good": "STALE"}
    assert next(r for r in rows if r["name"] == "old")["path"] == str(inst.state_file)
    assert good.state_file.is_file()


def test_down_names_the_state_file_that_does_not_load(env: Path) -> None:
    inst = _make(env, "old")
    _break_state(inst, "unknown")
    result = CliRunner().invoke(cli.app, ["down", "--name", "old"])
    assert result.exit_code == vm.EXIT_SETUP
    assert "hyprvm reap" in result.output


@pytest.mark.parametrize("how", _BREAKS)
def test_reap_removes_an_unreadable_vm_and_its_scratch(env: Path, how: str) -> None:
    inst = _make(env, "old")
    _break_state(inst, how)
    _drop_own_lock("old")
    actions = vm.reap(sys.stdout)
    assert any("unreadable VM old" in a for a in actions)
    assert not inst.sock_dir.exists()
    assert not inst.run_dir.exists()
    assert not vm.lock_path("old").exists()


def test_reap_keeps_an_unreadable_vm_that_a_live_lock_holds(env: Path) -> None:
    inst = _make(env, "old")
    _break_state(inst, "unknown")
    _drop_own_lock("old")
    holder = _Holder(env, "old")
    try:
        assert vm.reap(sys.stdout) == []
        assert inst.sock_dir.is_dir()
        assert inst.state_file.is_file()
    finally:
        holder.stop()

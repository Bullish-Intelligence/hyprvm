"""Reap keeps a booting VM, removes a dead one, and a VM name has one owner."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hyprvm import vm
from hyprvm.common import LEGACY_BOOT_GRACE_S, ORPHAN_SHM_MIN_AGE_S, LoudFailure, vms_dir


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
    inst.started = time.time() - 10 * LEGACY_BOOT_GRACE_S  # age must not matter: the lock decides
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


def test_reap_keeps_a_run_vm_with_a_live_owner_and_no_lock(env: Path) -> None:
    """An older hyprvm wrote this VM: no lock file, but the owner process lives."""
    inst = _make(env, "legacy-owner", owner=True)
    _drop_own_lock("legacy-owner")
    vm.lock_path("legacy-owner").unlink()
    assert vm.reap(sys.stdout) == []
    assert inst.sock_dir.is_dir()


def test_reap_keeps_a_young_booting_vm_of_an_older_hyprvm(env: Path) -> None:
    """No lock file, no QEMU pid: keep it for the grace period, then reap it."""
    inst = _make(env, "legacy-up")
    _drop_own_lock("legacy-up")
    vm.lock_path("legacy-up").unlink()
    assert vm.reap(sys.stdout) == []
    inst.started = time.time() - LEGACY_BOOT_GRACE_S - 10
    inst.save()
    assert vm.reap(sys.stdout)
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


def test_a_state_file_with_an_unknown_field_loads(env: Path) -> None:
    inst = _make(env, "fields")
    data = json.loads(inst.state_file.read_text())
    data["future_field"] = 1
    assert vm.Instance.from_dict(data).name == inst.name

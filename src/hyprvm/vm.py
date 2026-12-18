"""The VM: QMP and ssh control, instance state, boot, teardown, reap, guest logs, and crash detection."""

from __future__ import annotations

import atexit
import codecs
import contextlib
import dataclasses
import fcntl
import json
import os
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, TextIO

from .common import (
    DEFAULT_CORES,
    DEFAULT_MEM_MB,
    DEFAULT_RESOLUTION,
    DEFAULT_SCALE,
    EXIT_SETUP,
    EXIT_VM,
    GUEST_USER,
    LOCK_WAIT_S,
    MOUNT_POINT,
    ORPHAN_SHM_MIN_AGE_S,
    SHARE_TAG,
    STOP_WAIT_S,
    VIRGL_RENDERNODE,
    LoudFailure,
    RunRecord,
    kill_group,
    log_line,
    ms_since,
    pid_alive,
    pids_mentioning,
    proc_cmdline,
    proc_starttime,
    scratch_root,
    vms_dir,
)

ENV_FILE = "env.sh"  # on the share: PATH of the built home, sourced by every guest command


# --------------------------------------------------------------------------- #
# QMP client
# --------------------------------------------------------------------------- #


class Qmp:
    """QEMU Machine Protocol client over a unix socket (JSON lines)."""

    def __init__(self, path: Path, timeout: float = 120.0) -> None:
        self.sock = socket.socket(socket.AF_UNIX)
        end = time.time() + timeout
        while True:
            try:
                self.sock.connect(str(path))
                break
            except OSError:
                if time.time() > end:
                    raise LoudFailure(f"cannot connect to QMP socket {path} within {timeout}s", EXIT_VM) from None
                time.sleep(0.2)
        self.sock.settimeout(30)
        # QMP screendump has no surface under a GL display (--gpu virgl); then PNG frames come from `grim` in the guest.
        self.guest_capture: Callable[[Path], None] | None = None
        self.file = self.sock.makefile("rw")
        self.file.readline()  # QEMU greeting
        self.command("qmp_capabilities")

    def command(self, name: str, **arguments: object) -> dict:
        self.file.write(json.dumps({"execute": name, "arguments": arguments}) + "\n")
        self.file.flush()
        while True:
            line = self.file.readline()
            if not line:
                raise LoudFailure(f"QMP connection closed during {name}", EXIT_VM)
            answer = json.loads(line)
            if "return" in answer or "error" in answer:
                return answer

    def screendump(self, path: Path) -> None:
        if self.guest_capture is not None:
            self.guest_capture(path)
            return
        answer = self.command("screendump", filename=str(path), format="png")
        if "error" in answer:
            raise LoudFailure(f"QMP screendump failed: {answer}", EXIT_VM)

    def send_key(self, keys: list[str], hold_time: int = 100) -> None:
        """Send QMP qcode key names (for example ["CTRL", "ALT", "F2"])."""
        answer = self.command(
            "send-key",
            keys=[{"type": "qcode", "data": key.lower()} for key in keys],
            **{"hold-time": hold_time},
        )
        if "error" in answer:
            raise LoudFailure(f"QMP send-key failed: {answer}", EXIT_VM)

    def quit(self) -> None:
        # QEMU may close the socket before answering; that is success here.
        try:
            self.command("quit")
        except LoudFailure, OSError, ValueError:
            pass

    def close(self) -> None:
        # Close the makefile wrapper too: it holds its own reference to the fd,
        # and QEMU serves a single QMP client at a time.
        for c in (self.file, self.sock):
            try:
                c.close()
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Nix build + config discovery (host side)


# --------------------------------------------------------------------------- #
# SSH control: one ControlMaster per VM, batched hyprctl
# --------------------------------------------------------------------------- #

# `-F /dev/null` makes ssh ignore the host config. A sandbox (for example Testee) can show the root-owned
# files of /nix/store as foreign files, and ssh then fails with "Bad owner or permissions" on the system config.
# So hyprvm sets every option that it needs here and in `Guest._argv`.
SSH_BASE = [
    "ssh",
    "-F",
    "/dev/null",
    "-o",
    "BatchMode=yes",
    "-o",
    "IdentitiesOnly=yes",
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "LogLevel=ERROR",
    "-o",
    "ConnectTimeout=5",
]
SEP = "@@SEP@@"


def hyprctl_remote_prefix() -> str:
    # Discover the live Hyprland instance signature and set the runtime dir, so
    # hyprctl talks to the autologin user's compositor. hyprctl is on the system
    # PATH (programs.hyprland).
    uid_cmd = "XDG_RUNTIME_DIR=/run/user/$(id -u)"
    sig_cmd = "HYPRLAND_INSTANCE_SIGNATURE=$(ls -t /run/user/$(id -u)/hypr 2>/dev/null | head -1)"
    return f"export {uid_cmd}; export {sig_cmd};"


def guest_env_prefix() -> str:
    """hyprctl prefix plus WAYLAND_DISPLAY, so guest commands can talk to the
    compositor (clients) and to per-user sockets (noctalia msg, zellij)."""
    return (
        hyprctl_remote_prefix()
        + " export WAYLAND_DISPLAY=$(ls /run/user/$(id -u) 2>/dev/null | grep -E '^wayland-[0-9]+$' | head -1);"
        + f" [ -f {MOUNT_POINT}/{ENV_FILE} ] && . {MOUNT_POINT}/{ENV_FILE};"
    )


def guest_shell(cmd: str, *, root: bool = False, merge: bool = False) -> str:
    """The remote shell text that runs `cmd` as the guest user, with the Wayland and Hyprland environment.

    With `root`, the command runs through `sudo -n`. With `merge`, stderr goes to stdout.
    `Handle.run` of a scenario and `hyprvm exec` both use this text.
    """
    body = f"sudo -n sh -c {shlex.quote(cmd)}" if root else f"{{ {cmd}\n}}"
    return f"{guest_env_prefix()} {body}{' 2>&1' if merge else ''}"


class Guest:
    """SSH access to one VM through a single ControlMaster connection."""

    def __init__(self, port: int, key: Path, ctl: Path) -> None:
        self.port = port
        self.key = key
        self.ctl = ctl

    def _argv(self, *extra: str) -> list[str]:
        return [
            *SSH_BASE,
            "-i",
            str(self.key),
            "-p",
            str(self.port),
            "-o",
            f"ControlPath={self.ctl}",
            *extra,
        ]

    @property
    def _target(self) -> str:
        return f"{GUEST_USER}@127.0.0.1"

    def master_alive(self) -> bool:
        p = subprocess.run(
            self._argv("-O", "check", self._target),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        return p.returncode == 0

    def ensure_master(self) -> bool:
        """Make sure the persistent master connection is up. False = guest not
        reachable yet (caller decides whether that is fatal)."""
        if self.master_alive():
            return True
        self.ctl.parent.mkdir(parents=True, exist_ok=True)
        err = self.ctl.parent / "master.log"
        with open(err, "ab") as errfh:
            try:
                p = subprocess.run(
                    self._argv("-o", "ControlMaster=yes", "-o", "ControlPersist=30m", "-fN", self._target),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=errfh,
                    timeout=20,
                )
            except subprocess.TimeoutExpired:
                return False
        return p.returncode == 0 and self.master_alive()

    def close(self, log_fh=None) -> None:
        if not self.ctl.exists():
            return
        p = subprocess.run(
            self._argv("-O", "exit", self._target),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )
        if p.returncode != 0 and log_fh is not None:
            log_line(log_fh, f"  ssh master exit rc={p.returncode}: {p.stderr.strip()[:200]}")

    def run(self, remote: str, *, timeout: float = 20.0, log_fh=None, desc: str = "") -> subprocess.CompletedProcess:
        """Run a remote command over the master. Transient transport failures
        (rc 255 / timeout) re-establish the master and retry; any other failure,
        or exhausting retries, is fatal."""
        last = ""
        for attempt in range(1, 5):
            try:
                p = subprocess.run(
                    self._argv("-o", "ControlMaster=no", self._target, remote),
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                last = f"timed out after {timeout}s"
            else:
                if p.returncode == 0:
                    return p
                # 255 = ssh transport; 6 = hyprctl "IPC didn't respond in time" under load
                if p.returncode not in (255, 6):
                    raise LoudFailure(
                        f"ssh {desc or remote!r} exited {p.returncode}\nstdout: {p.stdout}\nstderr: {p.stderr}",
                        EXIT_VM,
                    )
                last = f"rc {p.returncode}: {(p.stderr.strip() or p.stdout.strip())[-120:]}"
            if log_fh is not None:
                log_line(log_fh, f"RETRY ssh {desc or remote!r} (attempt {attempt}/4): {last}")
            time.sleep(1.0)
            self.ensure_master()
        raise LoudFailure(f"ssh {desc or remote!r} failed after 4 attempts: {last}", EXIT_VM)

    def run_rc(self, remote: str, *, timeout: float = 20.0, log_fh=None) -> subprocess.CompletedProcess:
        """Like run(), but a non-zero exit status of the remote command is returned,
        not raised (the caller inspects it). Transport failures (rc 255) are
        retried and then raised; a timeout yields rc 124 with the reason in stderr."""
        last = ""
        for attempt in range(1, 4):
            try:
                p = subprocess.run(
                    self._argv("-o", "ControlMaster=no", self._target, remote),
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                return subprocess.CompletedProcess(remote, 124, "", f"timed out after {timeout}s")
            if p.returncode != 255:
                return p
            last = p.stderr.strip()[-120:]
            if log_fh is not None:
                log_line(log_fh, f"RETRY ssh {remote[:60]!r} (attempt {attempt}/3): rc 255 {last}")
            time.sleep(1.0)
            self.ensure_master()
        raise LoudFailure(f"ssh {remote[:80]!r} transport failed after 3 attempts: {last}", EXIT_VM)

    def run_stream(self, remote: str, *, timeout: float, out: TextIO, err: TextIO) -> int:
        """Run a remote command and copy its stdout and stderr to `out` and `err` as they arrive.

        Return the exit status of the remote command, or 124 on a timeout. A status of 255 means
        that ssh failed (or that the command itself exited 255). There is no retry: output has gone out.
        On a timeout the ssh client stops. A remote command that ignores SIGPIPE can keep running.
        """
        p = subprocess.Popen(
            self._argv("-o", "ControlMaster=no", self._target, remote),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        def pump(src: Any, dest: TextIO) -> None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while chunk := os.read(src.fileno(), 65536):
                dest.write(decoder.decode(chunk))
                dest.flush()
            dest.write(decoder.decode(b"", final=True))
            dest.flush()

        threads = [
            threading.Thread(target=pump, args=(p.stdout, out), daemon=True),
            threading.Thread(target=pump, args=(p.stderr, err), daemon=True),
        ]
        for t in threads:
            t.start()
        try:
            rc = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            rc = 124
        for t in threads:
            t.join(5)
        return rc

    def hyprctl(self, args: str, log_fh=None, *, timeout: float = 20.0) -> str:
        return self.run(
            f"{hyprctl_remote_prefix()} hyprctl {args}", timeout=timeout, log_fh=log_fh, desc=f"hyprctl {args}"
        ).stdout

    def hyprctl_batch(self, commands: list[str], log_fh=None) -> str:
        """Several hyprctl commands ('dispatch x', 'dismissnotify', ...) in one
        round trip via `hyprctl --batch`."""
        batch = " ; ".join(commands)
        return self.hyprctl(f"--batch {shlex.quote(batch)}", log_fh)

    def query(self, what: list[str], log_fh=None) -> dict[str, Any]:
        """Run several `hyprctl -j X` queries in ONE ssh call; return parsed JSON."""
        if not what:
            return {}
        script = f" && echo {SEP} && ".join(f"hyprctl -j {w}" for w in what)
        out = self.run(f"{hyprctl_remote_prefix()} {script}", log_fh=None, desc=f"hyprctl -j {','.join(what)}").stdout
        parts = out.split(f"{SEP}\n")
        if len(parts) != len(what):
            raise LoudFailure(
                f"hyprctl query batch returned {len(parts)} parts, wanted {len(what)}: {out[:200]!r}", EXIT_VM
            )
        res: dict[str, Any] = {}
        for w, text in zip(what, parts, strict=False):
            try:
                res[w] = json.loads(text)
            except json.JSONDecodeError as exc:
                raise LoudFailure(f"hyprctl -j {w} returned non-JSON: {text[:200]!r}", EXIT_VM) from exc
        return res


def check_dispatch_output(out: str, what: str) -> None:
    """hyprctl prints 'ok' per accepted command; anything else is a rejection."""
    rest = re.sub(r"ok", "", out).strip()
    if rest:
        raise LoudFailure(f"hyprctl rejected {what!r}: {out.strip()[:200]!r}", EXIT_SETUP)


# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Instance state, registry, teardown, reap
# --------------------------------------------------------------------------- #

_PATH_FIELDS = (
    "sock_dir",
    "share_dir",
    "qcow2",
    "out_dir",
    "qmp_sock",
    "serial_sock",
    "log_path",
    "run_dir",
    "ctl",
    "key",
    "qemu_log",
)


@dataclasses.dataclass
class Instance:
    index: int
    name: str
    sock_dir: Path  # /dev/shm/hyprvm-<name>  (short path for unix sockets)
    share_dir: Path  # host side of the 9p share
    qcow2: Path
    out_dir: Path
    ssh_port: int
    qmp_sock: Path
    serial_sock: Path
    log_path: Path
    run_dir: Path  # <state>/vms/<name>
    ctl: Path  # ssh ControlMaster socket
    key: Path
    qemu_log: Path
    resolution: str = DEFAULT_RESOLUTION
    scale: float = DEFAULT_SCALE
    mem: int = DEFAULT_MEM_MB
    cores: int = DEFAULT_CORES
    gpu: str = "soft"  # soft = llvmpipe on virtio-gpu; virgl = host render node through virglrenderer
    owner_pid: int | None = None  # a process that must stay alive; None = persistent (`up`)
    owner_start: int | None = None
    pid: int | None = None  # QEMU (== process-group id)
    started: float = 0.0
    flake: str = ""  # target flake root of this VM
    activation: str | None = None  # home activation that `push` reuses
    hypr_sig: str = ""  # instance signature of the compositor that hyprvm started or saw
    guest_logs: dict[str, str] = dataclasses.field(default_factory=dict)  # extra log name -> guest shell command

    @property
    def state_file(self) -> Path:
        return self.run_dir / "state.json"

    def save(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        data = {k: (str(v) if k in _PATH_FIELDS else v) for k, v in dataclasses.asdict(self).items()}
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, self.state_file)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Instance:
        d = dict(d)
        for k in _PATH_FIELDS:
            d[k] = Path(d[k])
        return cls(**d)

    def guest(self) -> Guest:
        return Guest(self.ssh_port, self.key, self.ctl)

    def qemu_alive(self) -> bool:
        """QEMU pid alive AND really ours (guards against pid reuse)."""
        return pid_alive(self.pid) and str(self.sock_dir) in proc_cmdline(self.pid or 0)

    def owner_alive(self) -> bool:
        if not self.owner_pid:
            return False
        return pid_alive(self.owner_pid) and proc_starttime(self.owner_pid) == self.owner_start


# A VM name has one lock file: <state>/vms/.<name>.lock. The process that creates the VM holds an exclusive
# flock on it from the claim until the VM is up or torn down. A booting VM has a scratch dir but may have no
# QEMU pid yet. A held lock tells reap that the VM lives. The OS drops the lock when the holder dies, so reap
# still removes the VM of a crashed `up`.

_LOCK_GUARD = threading.Lock()
_HELD_LOCKS: dict[str, Any] = {}


def lock_path(name: str) -> Path:
    return vms_dir() / f".{name}.lock"


def _open_lock(name: str) -> Any | None:
    """Take the lock of a VM name without waiting. Return the open file, or None when another holder has it."""
    path = lock_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    while True:
        fh = open(path, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return None
        try:
            same = os.fstat(fh.fileno()).st_ino == os.stat(path).st_ino
        except FileNotFoundError:
            same = False  # reap removed the file between open and flock: open the new one
        if same:
            return fh
        fh.close()


def _lock_holder(name: str) -> str:
    try:
        return lock_path(name).read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def acquire_vm_lock(name: str, wait: float = LOCK_WAIT_S) -> None:
    """Claim a VM name for this process. Raise LoudFailure when another process holds it. Idempotent."""
    with _LOCK_GUARD:
        if name in _HELD_LOCKS:
            return
    end = time.monotonic() + wait
    while True:
        fh = _open_lock(name)
        if fh is not None:
            break
        if time.monotonic() >= end:
            raise LoudFailure(
                f"VM {name!r} is already starting or running (lock held by pid {_lock_holder(name)}); "
                f"use another --name, or run `hyprvm down --name {name}`"
            )
        time.sleep(0.1)
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    with _LOCK_GUARD:
        _HELD_LOCKS[name] = fh


def release_vm_lock(name: str) -> None:
    with _LOCK_GUARD:
        fh = _HELD_LOCKS.pop(name, None)
    if fh is not None:
        fh.close()  # closing the file drops the flock


@contextlib.contextmanager
def reap_claim(name: str) -> Generator[str]:
    """Look at the lock of a VM name for reap. Yield "held" (a live process has it), "free" (this hyprvm made
    the VM and its holder is gone). A name with no lock file has no holder, so it is "free" too: this call
    makes the file. While the block runs, a "free" lock stays ours, so nobody can claim the name during the
    teardown."""
    with _LOCK_GUARD:
        ours = name in _HELD_LOCKS
    if ours:
        yield "held"
        return
    fh = _open_lock(name)
    if fh is None:
        yield "held"
        return
    try:
        yield "free"
    finally:
        fh.close()


def instance_is_stale(inst: Instance, lock: str) -> bool:
    """Decide whether reap may remove a VM. A held lock, a live owner, or a live QEMU keep it.
    A VM with no live holder, owner, or QEMU is stale. This includes a VM with no lock file."""
    if lock == "held":
        return False  # booting: scratch exists, QEMU pid is not saved yet
    if inst.owner_pid is not None:
        return not inst.owner_alive()  # run-owned VM: stale when the owner died
    if inst.qemu_alive():
        return False
    return True  # persistent VM: its lock holder is gone or its QEMU died


def read_state(sf: Path) -> Instance | None:
    """Load a state file. Return None when it does not load: bad JSON, an unknown field, or a missing field.
    hyprvm does not read the state files of older versions."""
    try:
        return Instance.from_dict(json.loads(sf.read_text()))
    except OSError, ValueError, TypeError, KeyError, AttributeError:
        return None


def scan_state() -> tuple[list[Instance], list[Path]]:
    """Read every state file. Return the VMs that load and the paths of the state files that do not."""
    insts: list[Instance] = []
    bad: list[Path] = []
    root = vms_dir()
    if not root.is_dir():
        return insts, bad
    for d in sorted(root.iterdir()):
        sf = d / "state.json"
        if not sf.is_file():
            continue
        inst = read_state(sf)
        if inst is None:
            bad.append(sf)
        else:
            insts.append(inst)
    return insts, bad


def list_instances() -> list[Instance]:
    return scan_state()[0]


def list_unreadable() -> list[Path]:
    """The state files that do not load. Each one is an unreadable VM."""
    return scan_state()[1]


def load_instance(name: str) -> Instance:
    sf = vms_dir() / name / "state.json"
    if not sf.is_file():
        raise LoudFailure(f"no VM named {name!r} (no {sf}); start one with `hyprvm up --name {name}`")
    inst = read_state(sf)
    if inst is None:
        raise LoudFailure(f"the state file {sf} does not load; run `hyprvm reap` to remove it", EXIT_VM)
    if not inst.qemu_alive():
        raise LoudFailure(f"VM {name!r} is not running (stale state); run `hyprvm reap` then `hyprvm up`", EXIT_VM)
    return inst


_PORT_LOCK = threading.Lock()
_RESERVED_PORTS: set[int] = set()


def pick_port() -> int:
    """Find a free localhost TCP port by bind-probing."""
    with _PORT_LOCK:
        used = {i.ssh_port for i in list_instances()} | _RESERVED_PORTS
        for _ in range(500):
            port = random.randint(20000, 39000)
            if port in used:
                continue
            with socket.socket() as s:
                try:
                    s.bind(("127.0.0.1", port))
                except OSError:
                    continue
            _RESERVED_PORTS.add(port)
            return port
    raise LoudFailure("no free TCP port found for the ssh hostfwd")


def make_instance(
    index: int,
    name: str,
    out_dir: Path,
    key: Path,
    *,
    resolution: str,
    mem: int,
    cores: int,
    owner: bool,
    scale: float,
    log_path: Path,
    gpu: str,
    flake: str,
    guest_logs: dict[str, str] | None = None,
) -> Instance:
    acquire_vm_lock(name)  # first: reap keeps the scratch of a VM whose lock is held
    try:
        return _make_instance(
            index,
            name,
            out_dir,
            key,
            resolution=resolution,
            mem=mem,
            cores=cores,
            owner=owner,
            scale=scale,
            log_path=log_path,
            gpu=gpu,
            flake=flake,
            guest_logs=guest_logs,
        )
    except BaseException:
        release_vm_lock(name)
        raise


def _make_instance(
    index: int,
    name: str,
    out_dir: Path,
    key: Path,
    *,
    resolution: str,
    mem: int,
    cores: int,
    owner: bool,
    scale: float,
    log_path: Path,
    gpu: str,
    flake: str,
    guest_logs: dict[str, str] | None = None,
) -> Instance:
    run_dir = vms_dir() / name
    if (run_dir / "state.json").exists():
        raise LoudFailure(f"VM {name!r} already exists; run `hyprvm down --name {name}` first")
    sock_dir = scratch_root() / f"hyprvm-{name}"
    sock_dir.mkdir(parents=True, exist_ok=True)
    share_dir = sock_dir / "share"
    share_dir.mkdir(exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(parents=True, exist_ok=True)
    inst = Instance(
        index=index,
        name=name,
        sock_dir=sock_dir,
        share_dir=share_dir,
        qcow2=sock_dir / "root.qcow2",
        out_dir=out_dir,
        ssh_port=pick_port(),
        qmp_sock=sock_dir / "qmp.sock",
        serial_sock=sock_dir / "serial.sock",
        log_path=log_path,
        run_dir=run_dir,
        ctl=sock_dir / "cm",
        key=key,
        qemu_log=out_dir / "qemu.log",
        resolution=resolution,
        scale=scale,
        mem=mem,
        cores=cores,
        gpu=gpu,
        owner_pid=os.getpid() if owner else None,
        owner_start=proc_starttime(os.getpid()) if owner else None,
        started=time.time(),
        flake=flake,
        guest_logs=dict(guest_logs or {}),
    )
    inst.save()
    return inst


_ACTIVE_LOCK = threading.Lock()
_ACTIVE: dict[str, Instance] = {}
CURRENT_RUN: RunRecord | None = None


def set_current_run(rec: RunRecord | None) -> None:
    global CURRENT_RUN
    CURRENT_RUN = rec


def register_active(inst: Instance) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE[inst.name] = inst


def unregister_active(name: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE.pop(name, None)


def teardown_instance(inst: Instance, proc: subprocess.Popen | None, log_fh, *, keep: bool = False) -> None:
    """Stop a VM (works for our own child or a QEMU started by another harness
    process) and remove its scratch + state. Screenshots/logs are never touched."""
    if inst.ctl.exists():
        try:
            inst.guest().close(log_fh)
        except (subprocess.TimeoutExpired, OSError) as exc:
            log_line(log_fh, f"TEARDOWN: ssh master close failed: {exc}")
    ours = inst.qemu_alive() or (proc is not None and proc.poll() is None)
    pgid = inst.pid if ours else None  # never signal a pid we cannot prove is our QEMU
    if ours:
        if inst.qmp_sock.exists():
            log_line(log_fh, "TEARDOWN: QMP quit")
            try:
                q = Qmp(inst.qmp_sock, timeout=3)
                q.quit()
                q.close()
            except (LoudFailure, OSError) as exc:
                log_line(log_fh, f"TEARDOWN: QMP quit failed ({exc}); falling back to signals")

    def gone() -> bool:
        if proc is not None:
            proc.poll()
        return not pid_alive(pgid)

    if pgid and not gone():
        kill_group(pgid, signal.SIGTERM)
        end = time.time() + STOP_WAIT_S
        while not gone() and time.time() < end:
            time.sleep(0.1)
        if not gone():
            log_line(log_fh, "TEARDOWN: SIGTERM timed out, SIGKILL")
            kill_group(pgid, signal.SIGKILL)
            end = time.time() + 5
            while not gone() and time.time() < end:
                time.sleep(0.1)
            if not gone():
                raise LoudFailure(f"could not kill QEMU pid {pgid}", EXIT_VM)
    if proc is not None:
        proc.wait()
    log_line(log_fh, f"TEARDOWN: QEMU {inst.name} stopped")
    unregister_active(inst.name)
    with _PORT_LOCK:
        _RESERVED_PORTS.discard(inst.ssh_port)
    if keep:
        (inst.sock_dir / "KEEP").write_text("kept by --keep\n")
        shutil.rmtree(inst.run_dir, ignore_errors=True)
        log_line(log_fh, f"CLEANUP: --keep set, preserving {inst.sock_dir}")
    else:
        shutil.rmtree(inst.sock_dir, ignore_errors=True)
        shutil.rmtree(inst.run_dir, ignore_errors=True)
        log_line(log_fh, "CLEANUP: removed scratch (screenshots + logs kept)")
    release_vm_lock(inst.name)  # last: nobody can claim the name before the scratch is gone


def _drop_lock_file(name: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        lock_path(name).unlink()


def reap(log_fh) -> list[str]:
    """Kill stale QEMUs whose owner harness is gone, remove their dirs, and
    sweep orphaned /dev/shm/hyprvm-* scratch. Keep every VM that is booting (its lock is held),
    every run-owned VM with a live owner, and every `up` VM with a live QEMU."""
    actions: list[str] = []
    known_shm: set[str] = set()
    now = time.time()
    for inst in list_instances():
        known_shm.add(str(inst.sock_dir))
        with reap_claim(inst.name) as lock:
            if not instance_is_stale(inst, lock):
                continue
            q = inst.qemu_alive()
            actions.append(
                f"stale VM {inst.name}: qemu {'alive -> killing' if q else 'dead'}; removing state + scratch"
            )
            teardown_instance(inst, None, log_fh)
            if lock == "free":
                _drop_lock_file(inst.name)  # still ours: a waiting claimer reopens the file
    for sf in list_unreadable():
        name = sf.parent.name
        scratch = scratch_root() / f"hyprvm-{name}"
        known_shm.add(str(scratch))
        with reap_claim(name) as lock:
            if lock == "held":
                continue  # a live process holds this name
            actions.append(f"unreadable VM {name}: state file {sf} does not load; removing state + scratch")
            for pid in pids_mentioning(str(scratch)):
                actions.append(f"unreadable VM {name}: killing pid {pid}")
                kill_group(pid, signal.SIGKILL)
            shutil.rmtree(scratch, ignore_errors=True)
            shutil.rmtree(sf.parent, ignore_errors=True)
            _drop_lock_file(name)
    for d in sorted(scratch_root().glob("hyprvm-*")):
        if str(d) in known_shm or not d.is_dir() or (d / "KEEP").exists():
            continue
        if now - d.stat().st_mtime < ORPHAN_SHM_MIN_AGE_S:
            continue
        with reap_claim(d.name.removeprefix("hyprvm-")) as lock:
            if lock == "held":
                continue  # a process is creating this VM
            for pid in pids_mentioning(str(d)):
                actions.append(f"orphan {d}: killing pid {pid}")
                kill_group(pid, signal.SIGKILL)
            actions.append(f"orphan {d}: removing")
            shutil.rmtree(d, ignore_errors=True)
    root = vms_dir()
    if root.is_dir():
        for d in root.iterdir():
            if not d.is_dir() or (d / "state.json").exists() or now - d.stat().st_mtime <= ORPHAN_SHM_MIN_AGE_S:
                continue
            with reap_claim(d.name) as lock:
                if lock == "held":
                    continue
                shutil.rmtree(d, ignore_errors=True)
                actions.append(f"removed empty runtime dir {d}")
        for f in root.glob(".*.lock"):  # lock files with no state: nobody uses the name
            name = f.name[1 : -len(".lock")]
            if (root / name / "state.json").exists():
                continue
            with reap_claim(name) as lock:
                if lock == "free":
                    f.unlink(missing_ok=True)
    for a in actions:
        log_line(log_fh, f"REAP: {a}")
    return actions


def emergency_teardown(log_fh) -> None:
    with _ACTIVE_LOCK:
        insts = list(_ACTIVE.values())
    for inst in insts:
        try:
            teardown_instance(inst, None, log_fh)
        except Exception as exc:  # last-ditch path: report, keep going
            print(f"emergency teardown of {inst.name} failed: {exc}", file=sys.stderr)


def _on_signal(signum, _frame) -> None:
    name = signal.Signals(signum).name
    print(f"\n[hyprvm] caught {name}; tearing down VMs", file=sys.stderr, flush=True)
    emergency_teardown(sys.stderr)
    if CURRENT_RUN is not None:
        CURRENT_RUN.finish(128 + signum, f"interrupted by {name}")
    os._exit(128 + signum)


def install_signal_handlers() -> None:
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, _on_signal)
    atexit.register(emergency_teardown, sys.stderr)


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Guest logs + crash detection
# --------------------------------------------------------------------------- #

_HYPR_RT = "/run/user/$(id -u)/hypr/$(ls -t /run/user/$(id -u)/hypr 2>/dev/null | head -1)"
# (file name, remote command, required). A missing log is recorded loudly in the manifest, never skipped silently.
GUEST_LOGS: list[tuple[str, str, bool]] = [
    ("hyprland.log", f'cat "{_HYPR_RT}/hyprland.log"', True),
    ("journal.log", "sudo -n journalctl -b --no-pager -o short-monotonic", False),
    ("bg.log", 'cat "$HOME/.local/state/hyprvm/bg.log"', False),
    ("crash-reports.txt", 'cat "$HOME"/.cache/hyprland/hyprlandCrashReport*.txt', False),
]


def pull_logs(inst: Instance, guest: Guest, vm: dict[str, Any] | None, log_fh: Any, tag: str = "") -> None:
    """Copy the guest logs into <run>/logs/. The latest state wins. A failure is recorded and never raises
    (this runs on failure paths too)."""
    d = inst.out_dir / "logs"
    d.mkdir(parents=True, exist_ok=True)
    info: dict[str, Any] = {}
    logs = [*GUEST_LOGS, *((n, c, False) for n, c in inst.guest_logs.items())]
    for name, cmd, required in logs:
        try:
            p = guest.run_rc(guest_env_prefix() + " " + cmd, timeout=30)
        except LoudFailure as exc:
            p = subprocess.CompletedProcess(cmd, 255, "", str(exc)[:200])
        if p.returncode == 0 and p.stdout:
            (d / name).write_text(p.stdout)
            info[name] = {"path": str(d / name), "bytes": len(p.stdout)}
        else:
            reason = f"rc={p.returncode} {p.stderr.strip()[:160]}" if p.returncode else "empty"
            info[name] = {"missing": reason, "required": required}
            log_line(
                log_fh,
                f"LOGS{' ' + tag if tag else ''}: {name} {'REQUIRED ' if required else ''}unavailable ({reason})",
            )
    if vm is not None:
        vm["guest_logs"] = info


def probe_crash(inst: Instance, guest: Guest, log_fh) -> str | None:
    """None if the compositor answers; else a description of how it is dead. A compositor
    that crashed and was started again shows up as a changed instance signature. start-hyprland starts it
    again in safe mode (it does not load the config), and the getty starts it after a clean exit."""

    def restarted() -> str | None:
        try:
            sig = hypr_sig(guest)
        except LoudFailure:
            return None
        if inst.hypr_sig and sig and sig != inst.hypr_sig:
            return (
                f"compositor was restarted behind the harness's back (sig {inst.hypr_sig} -> {sig});"
                " previous instance died"
            )
        return None

    if (why := restarted()) is not None:
        return why
    last = ""
    for _ in range(3):
        try:
            p = guest.run_rc(guest_env_prefix() + " hyprctl version", timeout=8)
        except LoudFailure as exc:
            if not inst.qemu_alive():
                return None  # VM itself died: that is a boot/ssh class failure, not a compositor crash
            last = str(exc)[:120]
            time.sleep(1.0)
            continue
        if p.returncode == 0:
            # The getty can start a new compositor while the probe retries. Then `hyprctl` answers from the new one.
            return restarted() if last else None
        last = f"rc={p.returncode} {p.stderr.strip()[:100]}"
        time.sleep(1.0)
    try:
        q = guest.run_rc(
            "(pgrep -f '[H]yprland .*--config' >/dev/null && echo proc=alive || echo proc=gone); "
            "ls \"$HOME/.cache/hyprland\" 2>/dev/null | grep -i crash | sed 's/^/crashreport=/'",
            timeout=10,
        )
        extra = q.stdout.strip().replace("\n", " ")
    except LoudFailure as exc:
        extra = f"probe failed: {str(exc)[:80]}"
    return f"hyprctl version unreachable ({last}); {extra}"


# --------------------------------------------------------------------------- #
# Minimal JSON Schema validator (stdlib only; the subset the desk schemas use)
# --------------------------------------------------------------------------- #


def hypr_sig(guest: Guest) -> str:
    p = guest.run_rc("ls -t /run/user/$(id -u)/hypr 2>/dev/null | head -1", timeout=10)
    return p.stdout.strip()


def wait_for_hyprland(guest: Guest, proc: subprocess.Popen | None, boot_timeout: float, log_fh) -> tuple[int, int]:
    """Wait for ssh (boot) then for Hyprland to answer (ready); return (boot_ms, ready_ms)."""
    t0 = time.monotonic()
    deadline = time.time() + boot_timeout
    while not guest.ensure_master():
        if proc is not None and proc.poll() is not None:
            raise LoudFailure(f"VM exited with {proc.returncode} before ssh came up", EXIT_VM)
        if time.time() > deadline:
            raise LoudFailure(f"guest ssh did not come up within {boot_timeout}s", EXIT_VM)
        time.sleep(1.0)
    boot_ms = ms_since(t0)
    t1 = time.monotonic()
    last = ""
    while time.time() < deadline:
        try:
            mons = guest.query(["monitors"], log_fh)["monitors"]
        except LoudFailure as exc:
            last = str(exc)[-200:]
            time.sleep(1.0)
            continue
        if mons:
            log_line(log_fh, f"BOOT: Hyprland is up with {len(mons)} monitor(s): {[m.get('name') for m in mons]}")
            return boot_ms, ms_since(t1)
        time.sleep(1.0)
    raise LoudFailure(f"Hyprland did not become reachable over SSH within {boot_timeout}s; last: {last!r}", EXIT_VM)


def boot_vm(inst: Instance, runner: Path, log_fh) -> subprocess.Popen:
    if inst.gpu == "virgl":  # host render node through virglrenderer (no passthrough); still headless
        gpu_opts = f"-display egl-headless,rendernode={VIRGL_RENDERNODE} -vga none -device virtio-gpu-gl-pci "
    else:
        gpu_opts = "-display none -vga none -device virtio-gpu-pci "
    qemu_opts = (
        gpu_opts + "-device virtio-tablet-pci -device virtio-keyboard-pci "
        f"-serial unix:{inst.serial_sock},server=on,wait=off "
        f"-qmp unix:{inst.qmp_sock},server=on,wait=off "
        f"-virtfs local,path={inst.share_dir},mount_tag={SHARE_TAG},"
        "security_model=none,id=hostshare"
    )
    # Cores are a launch-time override so the cached image stays constant.
    if inst.cores != DEFAULT_CORES:
        qemu_opts += f" -smp {inst.cores}"
    env = {
        **os.environ,
        "NIX_DISK_IMAGE": str(inst.qcow2),
        "TMPDIR": str(inst.sock_dir),
        "NO_COLOR": "1",
        "QEMU_NET_OPTS": f"hostfwd=tcp:127.0.0.1:{inst.ssh_port}-:22,restrict=on",
        "QEMU_OPTS": qemu_opts,
    }
    log_line(
        log_fh, f"BOOT: launching {runner} (ssh:{inst.ssh_port} qmp:{inst.qmp_sock} mem:{inst.mem} cores:{inst.cores})"
    )
    qemu_log = inst.qemu_log.open("ab")
    proc = subprocess.Popen(
        [str(runner)],
        env=env,
        cwd=str(inst.sock_dir),
        stdin=subprocess.DEVNULL,
        stdout=qemu_log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    qemu_log.close()
    inst.pid = proc.pid
    inst.save()
    register_active(inst)
    return proc


def attach_gpu_capture(qmp: Qmp, inst: Instance, guest: Guest) -> None:
    """With a GL display QMP cannot dump the screen: take PNG frames with grim in the guest, over the 9p share."""
    if inst.gpu != "virgl":
        return

    def grab(path: Path) -> None:
        tmp = inst.share_dir / "grim-shot.png"
        tmp.unlink(missing_ok=True)
        p = guest.run_rc(f"{guest_env_prefix()} grim -l 1 {MOUNT_POINT}/grim-shot.png", timeout=60)
        if p.returncode != 0 or not tmp.exists():
            raise LoudFailure(f"grim failed rc={p.returncode}: {(p.stderr or p.stdout).strip()[:200]}", EXIT_VM)
        shutil.move(str(tmp), str(path))

    qmp.guest_capture = grab

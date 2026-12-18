"""Shared constants, errors, paths, logging, and process helpers."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import threading
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

MONITOR_NAME = "Virtual-1"
DEFAULT_RESOLUTION = "1280x800"
DEFAULT_SCALE = 1.0
GPU_MODES = ("soft", "virgl")
VIRGL_RENDERNODE = "/dev/dri/renderD128"
DEFAULT_MEM_MB = 2560
DEFAULT_CORES = 2
DEFAULT_VM_NAME = "default"
GUEST_USER = "ric"
MOUNT_POINT = "/mnt/host"
SHARE_TAG = "hostshare"
LUA_USER_ENTRIES = ("main.lua", "hyprland.lua")  # entry files of a Lua config directory, in order of use
LUA_ENTRY = "_vm_entry.lua"  # generated Lua entry on the share: overrides, the config, post overrides
LUA_OVERRIDES = "_vm_overrides.lua"
LUA_POST = "_vm_post.lua"

NIX_BUILD_TIMEOUT_S = 1800
DEFAULT_BOOT_TIMEOUT_S = 120
STOP_WAIT_S = 20.0
ORPHAN_SHM_MIN_AGE_S = 60.0  # never reap a state-less /dev/shm dir younger than this
LOCK_WAIT_S = 5.0  # how long make_instance waits for the lock of a VM name

# Exit codes. The lowest code that names the root cause wins.
EXIT_OK = 0
EXIT_SETUP = 1  # bad arguments, build failure, rejected hyprctl dispatch
EXIT_VM = 2  # VM boot or SSH failure
EXIT_CONFIG = 3  # configerrors is not empty
EXIT_ASSERT = 4  # assertion failed
EXIT_READY = 5  # readiness timeout
EXIT_BLANK = 6  # blank or invisible screenshot
EXIT_CRASH = 7  # compositor unreachable or dead
EXIT_INTERNAL = 8
EXIT_TIMEOUT = 124  # `hyprvm exec`: the command ran past --timeout (the code of coreutils `timeout`)
SSH_FAILED = 255  # the exit status of an ssh client that failed

# A blank or solid screen has very few distinct colours.
MIN_DISTINCT_COLORS = 24


class LoudFailure(RuntimeError):
    """A failure that must abort loudly. It carries the exit code of its root cause."""

    def __init__(self, msg: str, code: int = EXIT_SETUP) -> None:
        super().__init__(msg)
        self.code = code
        self.step: str | None = None
        self.vm: str | None = None


def ms_since(t0: float) -> int:
    return int((time.monotonic() - t0) * 1000)


def _xdg(var: str, default: str) -> Path:
    v = os.environ.get(var)
    return Path(v) if v else Path.home() / default


def state_dir() -> Path:
    """State of hyprvm: ssh key, runs, per-VM state."""
    return _xdg("XDG_STATE_HOME", ".local/state") / "hyprvm"


def cache_dir() -> Path:
    return _xdg("XDG_CACHE_HOME", ".cache") / "hyprvm"


def scratch_root() -> Path:
    """Parent of the VM scratch dirs. Default /dev/shm keeps unix socket paths short. HYPRVM_SCRATCH replaces it."""
    return Path(os.environ.get("HYPRVM_SCRATCH") or "/dev/shm")


def runs_dir() -> Path:
    return state_dir() / "runs"


def vms_dir() -> Path:
    return state_dir() / "vms"


@contextlib.contextmanager
def file_lock(path: Path) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


_LOG_LOCK = threading.Lock()


def log_line(log_fh: Any, msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    with _LOG_LOCK:
        print(line, file=log_fh, flush=True)


def run_checked(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float | None = None,
    log_fh: Any = None,
    code: int = EXIT_SETUP,
) -> subprocess.CompletedProcess[str]:
    """Run a command and raise LoudFailure when it fails."""
    if log_fh is not None:
        log_line(log_fh, f"RUN: {' '.join(cmd)}")
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise LoudFailure(f"executable not found running {cmd!r}: {exc}", code) from exc
    except subprocess.TimeoutExpired as exc:
        raise LoudFailure(f"timed out after {timeout}s running {cmd!r}: {exc}", code) from exc
    if log_fh is not None:
        if proc.stdout.strip():
            log_line(log_fh, f"  stdout: {proc.stdout.strip()[:2000]}")
        if proc.stderr.strip():
            log_line(log_fh, f"  stderr: {proc.stderr.strip()[:2000]}")
    if proc.returncode != 0:
        raise LoudFailure(
            f"command {cmd!r} exited {proc.returncode}\nstdout: {proc.stdout}\nstderr: {proc.stderr}",
            code,
        )
    return proc


def _stat_fields(pid: int) -> list[str] | None:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError, ProcessLookupError:
        return None
    return text.rsplit(")", 1)[1].split()


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    f = _stat_fields(pid)
    return f is not None and f[0] != "Z"  # zombies are dead


def proc_starttime(pid: int) -> int | None:
    f = _stat_fields(pid)
    return int(f[19]) if f else None


def proc_cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except FileNotFoundError, ProcessLookupError, PermissionError:
        return ""


def pids_mentioning(needle: str) -> list[int]:
    out = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit() and int(d.name) != os.getpid() and needle in proc_cmdline(int(d.name)):
            out.append(int(d.name))
    return out


def kill_group(pgid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, sig)


def sha256_tree(path: Path) -> str:
    """Hash of a file, or of the names and contents of a directory tree."""
    import hashlib

    h = hashlib.sha256()
    if path.is_dir():
        for f in sorted(x for x in path.rglob("*") if x.is_file()):
            h.update(str(f.relative_to(path)).encode() + b"\0" + f.read_bytes() + b"\0")
    else:
        h.update(path.read_bytes())
    return h.hexdigest()


class RunRecord:
    """The manifest.json of one command: steps, timings, and the outcome."""

    def __init__(self, command: str, out_base: Path, run_id: str) -> None:
        self.t0 = time.monotonic()
        self.out_base = out_base
        self.path = out_base / "manifest.json"
        self.m: dict[str, Any] = {
            "run_id": run_id,
            "command": command,
            "status": "failed",
            "exit_code": EXIT_INTERNAL,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "duration_ms": 0,
            "vms": [],
            "error": None,
        }
        self.finished = False

    def finish(self, code: int, error: str | None = None) -> None:
        if self.finished:
            return
        self.finished = True
        for v in self.m["vms"]:
            for st in v["steps"]:
                if st["status"] == "running":
                    st["status"] = "failed"
                    st["error"] = error or "interrupted"
        any_ok = any(s["status"] == "ok" for v in self.m["vms"] for s in v["steps"])
        self.m["exit_code"] = code
        self.m["status"] = "ok" if code == 0 else ("partial" if any_ok else "failed")
        self.m["duration_ms"] = ms_since(self.t0)
        self.m["error"] = error
        self.out_base.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.m, indent=2, default=str))


def new_vm_rec(name: str, ssh_port: int, reused: bool, log_path: Path, qemu_log: Path) -> dict[str, Any]:
    return {
        "name": name,
        "ssh_port": ssh_port,
        "reused": reused,
        "timings_ms": {},
        "steps": [],
        "logs": {"run": str(log_path), "qemu": str(qemu_log)},
    }

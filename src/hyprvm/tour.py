"""Tours: a fixed list of steps on one VM, with a screen recording (MP4) and a PNG per checkpoint."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import traceback
from pathlib import Path
from typing import Any

from .actions import run_actions, validate_actions
from .common import (
    EXIT_INTERNAL,
    EXIT_OK,
    EXIT_SETUP,
    MOUNT_POINT,
    NIX_BUILD_TIMEOUT_S,
    LoudFailure,
    RunRecord,
    log_line,
    ms_since,
    run_checked,
)
from .config import Project
from .push import Source, boot_instance
from .vm import Guest, Instance, Qmp, attach_gpu_capture, guest_env_prefix, teardown_instance

TOUR_REC_GUEST = "$HOME/tour-rec.mkv"  # raw capture, written on the guest disk (not over 9p)
VM_KEYS = ("resolution", "scale", "cores", "mem")


def load_tour(path: str, project: Project) -> dict[str, Any]:
    """Read a tour: a JSON file, or a name under the `tours` directory of the project.

    A tour is {description, fixtures: [paths relative to the flake root], vm: {resolution, scale, cores, mem},
    steps: [action]}. A step with `checkpoint` saves <checkpoint>.png."""
    p = Path(path)
    tours = project.tours
    if not p.is_file() and tours is not None and (tours / f"{path}.json").is_file():
        p = tours / f"{path}.json"
    if not p.is_file():
        raise LoudFailure(f"tour not found: {path} (looked for {p} and {tours}/{path}.json)", EXIT_SETUP)
    try:
        tour = json.loads(p.read_text())
    except ValueError as exc:
        raise LoudFailure(f"cannot parse tour {p}: {exc}", EXIT_SETUP) from exc
    steps = tour.get("steps")
    if not isinstance(steps, list) or not steps or not all(isinstance(x, dict) for x in steps):
        raise LoudFailure(f"{p}: `steps` must be a non-empty list of action dicts", EXIT_SETUP)
    for st in steps:
        if "checkpoint" in st:  # `checkpoint` is the PNG stem; a step without it takes no shot
            st["name"] = st.pop("checkpoint")
        else:
            st["shot"] = False
        if not st.get("name"):
            raise LoudFailure(f"{p}: every step needs a `name` (or a `checkpoint`)", EXIT_SETUP)
    validate_actions(steps, str(p))
    bad = sorted(set(tour.get("vm", {})) - set(VM_KEYS))
    if bad:
        raise LoudFailure(f"{p}: unknown key(s) in `vm`: {bad}", EXIT_SETUP)
    tour["_path"] = str(p)
    return tour


def find_ffmpeg(nixpkgs: str, log_fh: Any = None) -> tuple[str, str]:
    """(ffmpeg, ffprobe): from PATH, else an ffmpeg-full in /nix/store, else built from the pinned nixpkgs."""
    ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ff and fp:
        return ff, fp
    for cand in sorted(Path("/nix/store").glob("*-ffmpeg-full-*-bin"), reverse=True):
        if (cand / "bin" / "ffmpeg").exists() and (cand / "bin" / "ffprobe").exists():
            return str(cand / "bin" / "ffmpeg"), str(cand / "bin" / "ffprobe")
    p = run_checked(
        ["nix", "build", f"{nixpkgs}#ffmpeg-full^bin", "--no-link", "--print-out-paths"],
        timeout=NIX_BUILD_TIMEOUT_S,
        log_fh=log_fh,
    )
    out = Path(p.stdout.strip().splitlines()[-1])
    return str(out / "bin" / "ffmpeg"), str(out / "bin" / "ffprobe")


def start_recorder(guest: Guest, fps: int, log_fh) -> dict[str, Any]:
    """wf-recorder in the guest (wlr-screencopy). Write an mkv on the guest disk. Return a status dict."""
    cmd = (
        f"{guest_env_prefix()} rm -f {TOUR_REC_GUEST}; "
        f"setsid wf-recorder -f {TOUR_REC_GUEST} -c libx264 -p preset=ultrafast -p crf=17 -x yuv420p -r {fps} "
        f">$HOME/wf-recorder.log 2>&1 </dev/null & echo started"
    )
    p = guest.run_rc(cmd, timeout=30)
    if p.returncode != 0:
        return {"ok": False, "error": f"start failed rc={p.returncode}: {(p.stderr or p.stdout).strip()[:200]}"}
    deadline = time.time() + 15
    while time.time() < deadline:
        # the muxer may hold its first frames: a live process with a frame (or an input size) in its log is enough
        q = guest.run_rc(
            "pgrep -x wf-recorder >/dev/null && "
            "grep -q 'Output #0\\|frame=\\|pts_time' $HOME/wf-recorder.log && echo up",
            timeout=10,
        )
        if "up" in q.stdout:
            log_line(log_fh, "RECORD: wf-recorder is running")
            return {"ok": True}
        time.sleep(0.5)
    tail = guest.run_rc("tail -5 $HOME/wf-recorder.log", timeout=10).stdout.strip()
    return {"ok": False, "error": f"wf-recorder wrote nothing in 15 s: {tail[-300:]}"}


def stop_recorder(inst: Instance, guest: Guest, log_fh) -> Path | None:
    """Stop wf-recorder (SIGINT finalises the file), copy the capture to the 9p share, return its host path."""
    guest.run_rc("pkill -INT -x wf-recorder", timeout=10)
    deadline = time.time() + 40
    while time.time() < deadline and guest.run_rc("pgrep -x wf-recorder", timeout=10).returncode == 0:
        time.sleep(0.5)
    p = guest.run_rc(f"cp {TOUR_REC_GUEST} {MOUNT_POINT}/tour-rec.mkv && sync", timeout=180)
    dst = inst.share_dir / "tour-rec.mkv"
    if p.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        log_line(log_fh, f"RECORD: no capture to copy: rc={p.returncode} {(p.stderr or '').strip()[:200]}")
        return None
    return dst


def encode_video(raw: Path, out: Path, fps: int, nixpkgs: str, log_fh: Any) -> dict[str, Any]:
    ffmpeg, ffprobe = find_ffmpeg(nixpkgs, log_fh)
    t0 = time.monotonic()
    p = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(raw),
            "-vf",
            f"fps={fps},scale=in_range=full:out_range=tv,format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-color_range",
            "tv",
            "-movflags",
            "+faststart",
            "-an",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=1800,
    )
    if p.returncode != 0:
        return {"ok": False, "error": f"ffmpeg rc={p.returncode}: {p.stderr.strip()[-300:]}"}
    q = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=codec_name,pix_fmt,width,height,avg_frame_rate,nb_read_frames:format=duration",
            "-of",
            "json",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    info: dict[str, Any] = {"ok": True, "encode_ms": ms_since(t0), "bytes": out.stat().st_size}
    try:
        j = json.loads(q.stdout)
        st = j["streams"][0]
        info.update(
            codec=st["codec_name"],
            pix_fmt=st["pix_fmt"],
            width=st["width"],
            height=st["height"],
            avg_frame_rate=st["avg_frame_rate"],
            frames=int(st["nb_read_frames"]),
            duration_s=float(j["format"]["duration"]),
        )
    except ValueError, KeyError, IndexError:
        info["probe_error"] = q.stderr.strip()[-200:]
    return info


def run_tour(
    inst: Instance,
    runner: Path,
    src: Source,
    tour: dict[str, Any],
    *,
    project: Project,
    nixpkgs: str,
    rec: RunRecord,
    vm: dict[str, Any],
    out_base: Path,
    boot_timeout: float,
    fps: int,
    record: bool,
    keep_raw: bool,
    timings: dict[str, int],
) -> tuple[int, str | None, dict[str, Any]]:
    """Boot, drive the steps, record the screen, and shut the VM down. Returns (exit code, error, run info)."""
    run: dict[str, Any] = {
        "tour": tour["_path"],
        "status": "failed",
        "steps": [],
        "video": None,
        "checkpoints": [],
        "error": None,
    }
    code, err = EXIT_OK, None
    proc: subprocess.Popen[bytes] | None = None
    recording: dict[str, Any] = {"ok": False, "error": "not started"}
    raw: Path | None = None
    with open(inst.log_path, "a") as log_fh:
        try:
            fx = inst.share_dir / "tour-files"
            fx.mkdir(exist_ok=True)
            for rel in tour.get("fixtures", []):
                f = project.root / rel
                if not f.is_file():
                    raise LoudFailure(f"tour fixture {rel} is not a file under {project.root}", EXIT_SETUP)
                shutil.copy2(f, fx / Path(rel).name)
            t0 = time.monotonic()
            proc = boot_instance(inst, runner, src, boot_timeout, vm, log_fh)
            timings["boot"] = ms_since(t0)
            guest = inst.guest()
            qmp = Qmp(inst.qmp_sock, timeout=10)
            attach_gpu_capture(qmp, inst, guest)
            try:
                if record:
                    recording = start_recorder(guest, fps, log_fh)
                    if not recording["ok"]:
                        log_line(log_fh, f"RECORD: FAILED: {recording['error']}")
                t0 = time.monotonic()
                try:
                    run_actions(out_base, tour["steps"], inst, guest, qmp, log_fh, vm["steps"], vm, logs_each=False)
                finally:
                    timings["steps"] = ms_since(t0)
            finally:
                if recording["ok"]:
                    t1 = time.monotonic()
                    raw = stop_recorder(inst, guest, log_fh)
                    timings["record_stop"] = ms_since(t1)
                qmp.close()
        except LoudFailure as exc:
            code, err = exc.code, str(exc)
            log_line(log_fh, f"FATAL: {exc}")
        except Exception as exc:
            code, err = EXIT_INTERNAL, f"{type(exc).__name__}: {exc}"
            log_line(log_fh, f"FATAL(unexpected): {exc}\n{traceback.format_exc()}")
        finally:
            run["steps"] = vm["steps"]
            run["checkpoints"] = sorted(p.name for p in out_base.glob("*.png"))
            if raw is None and recording["ok"] and (inst.share_dir / "tour-rec.mkv").exists():
                raw = inst.share_dir / "tour-rec.mkv"
            if raw is not None:
                try:
                    t1 = time.monotonic()
                    shutil.copy2(raw, out_base / "tour-raw.mkv")
                    run["video"] = encode_video(out_base / "tour-raw.mkv", out_base / "tour.mp4", fps, nixpkgs, log_fh)
                    timings["encode"] = ms_since(t1)
                    if run["video"].get("ok") and not keep_raw:
                        (out_base / "tour-raw.mkv").unlink(missing_ok=True)
                except Exception as exc:  # never lose the PNGs over the video
                    run["video"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            else:
                run["video"] = {"ok": False, "error": recording.get("error", "no capture")}
            try:
                teardown_instance(inst, proc, log_fh)
            except LoudFailure as exc:
                log_line(log_fh, f"FATAL(teardown): {exc}")
                if code == EXIT_OK:
                    code, err = exc.code, str(exc)
    failed = [x for x in run["steps"] if x["status"] != "ok"]
    if failed and code == EXIT_OK:
        code, err = EXIT_INTERNAL, f"step {failed[0]['name']} {failed[0]['status']}: {failed[0].get('error')}"
    run["status"] = "ok" if code == EXIT_OK else "failed"
    run["error"] = err
    run["failed_step"] = failed[0]["name"] if failed else None
    return code, err, run

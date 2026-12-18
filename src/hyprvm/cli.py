"""The `hyprvm` command line."""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import os
import shlex
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import typer

import hyprvm

from . import asserts
from .actions import load_actions, run_actions, validate_actions
from .common import (
    DEFAULT_BOOT_TIMEOUT_S,
    DEFAULT_VM_NAME,
    EXIT_ASSERT,
    EXIT_INTERNAL,
    EXIT_OK,
    EXIT_SETUP,
    EXIT_TIMEOUT,
    EXIT_VM,
    GPU_MODES,
    SSH_FAILED,
    LoudFailure,
    RunRecord,
    ms_since,
    new_vm_rec,
    runs_dir,
    state_dir,
    vms_dir,
)
from .common import log_line as _log_line
from .config import Project, load_project, nixpkgs_ref, parse_resolution
from .gate import InstanceResult, load_gate, run_cycle, run_gate, run_host_gate, spec_vars, uses_home
from .imgdiff import assert_nonblank, image_diff
from .keys import press, type_text
from .nixbuild import ensure_keypair, ensure_vm_image, has_home_configurations
from .pointer import Screen, check_button, click, double_click, screen_of
from .pointer import move as pointer_move
from .pointer import scroll as pointer_scroll
from .push import (
    ConfigErrors,
    Source,
    boot_instance,
    build_activation,
    default_config,
    push_source,
    resolve_hypr,
    run_pre_build,
    stage_source,
)
from .scenario import DEFAULT_FUNCTION, set_project_root
from .tour import load_tour, run_tour
from .vm import (
    Qmp,
    acquire_vm_lock,
    attach_gpu_capture,
    guest_shell,
    install_signal_handlers,
    list_instances,
    list_unreadable,
    load_instance,
    make_instance,
    pull_logs,
    reap,
    release_vm_lock,
    set_current_run,
    teardown_instance,
    unregister_active,
)

app = typer.Typer(
    name="hyprvm",
    no_args_is_help=True,
    add_completion=False,
    help="Boot a Hyprland config in a throwaway NixOS VM. Push, press keys, take screenshots, run tours and gates.",
)


@app.command()
def version() -> None:
    """Print the version of hyprvm."""
    typer.echo(hyprvm.__version__)


FlakeOpt = Annotated[
    Path, typer.Option("--flake", help="Target flake directory (hyprvm.toml and flake.lock live here).")
]
HomeAttrOpt = Annotated[str | None, typer.Option("--home-attr", help="Home configuration name. Default: detect.")]
ConfigOpt = Annotated[
    str | None,
    typer.Option("--config", help="A Lua config directory (main.lua or hyprland.lua). Default: the home."),
]
OverlayOpt = Annotated[str | None, typer.Option("--overlay", help="Directory copied over the staged Lua config.")]
NoHomeOpt = Annotated[
    bool, typer.Option("--no-home", help="Do not build the home. The PATH of the guest has no home apps.")
]
OverrideOpt = Annotated[
    list[str] | None, typer.Option("--override-input", help="NAME=URL for `nix build --override-input` (repeatable).")
]
VarOpt = Annotated[
    list[str] | None, typer.Option("--var", help="KEY=VALUE for the hooks, as HYPRVM_VAR_KEY (repeatable).")
]
NixpkgsOpt = Annotated[
    str | None, typer.Option("--nixpkgs", help="nixpkgs rev or flake ref. Default: the pin of flake.lock.")
]
NameOpt = Annotated[str, typer.Option("--name", help="VM name.")]
ResolutionOpt = Annotated[str | None, typer.Option("--resolution", help="Output size WxH.")]
ScaleOpt = Annotated[float | None, typer.Option("--scale", help="Monitor scale, for example 1.5.")]
GpuOpt = Annotated[str | None, typer.Option("--gpu", help="soft (llvmpipe) or virgl (host render node).")]
MemOpt = Annotated[int | None, typer.Option("--mem", help="Guest memory in MB.")]
CoresOpt = Annotated[int | None, typer.Option("--cores", help="Guest CPU cores.")]
BootTimeoutOpt = Annotated[float, typer.Option("--boot-timeout", help="Seconds to wait for Hyprland.")]
OutOpt = Annotated[
    Path | None, typer.Option("--out", help="Output directory. Default: the runs directory of the state dir.")
]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def parse_vars(items: list[str] | None, what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or []:
        k, sep, v = item.partition("=")
        if not sep or not k:
            raise LoudFailure(f"{what} {item!r}: expected KEY=VALUE", EXIT_SETUP)
        out[k] = v
    return out


def vm_settings(
    project: Project,
    resolution: str | None,
    scale: float | None,
    gpu: str | None,
    mem: int | None,
    cores: int | None,
    tour_vm: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Precedence: the command line, then the tour, then [defaults] of hyprvm.toml, then the built-in values."""
    tv = tour_vm or {}
    s = {
        "resolution": resolution or tv.get("resolution") or project.resolution,
        "scale": scale if scale is not None else float(tv.get("scale", project.scale)),
        "gpu": gpu or project.gpu,
        "mem": mem if mem is not None else int(tv.get("mem", project.mem)),
        "cores": cores if cores is not None else int(tv.get("cores", project.cores)),
    }
    parse_resolution(s["resolution"])
    if s["gpu"] not in GPU_MODES:
        raise LoudFailure(f"--gpu must be one of {GPU_MODES}", EXIT_SETUP)
    return s


def new_run(command: str, out: Path | None, prefix: str = "") -> tuple[Path, RunRecord, Path]:
    run_id = f"{prefix}{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    out_base = (out.expanduser() if out else runs_dir()) / run_id
    out_base.mkdir(parents=True, exist_ok=True)
    rec = RunRecord(command, out_base, run_id)
    set_current_run(rec)
    return out_base, rec, out_base / "run.log"


def tail_lines(path: Path, n: int = 5) -> list[str]:
    try:
        lines = [ln.rstrip() for ln in path.read_text(errors="replace").splitlines() if ln.strip()]
    except OSError:
        return []
    return lines[-n:]


def print_failure_block(
    rec: RunRecord, code: int, error: str | None, step: str | None, vm: str | None, log_path: Path | None
) -> None:
    cause = (error or "unknown").strip().splitlines()[0][:240]
    print(file=sys.stderr)
    print("!" * 78, file=sys.stderr)
    print(f"FAILED  exit code {code}", file=sys.stderr)
    print(f"  step:     {(vm + '/' if vm else '')}{step or '(setup/boot)'}", file=sys.stderr)
    print(f"  cause:    {cause}", file=sys.stderr)
    if log_path is not None:
        print("  last log lines:", file=sys.stderr)
        for ln in tail_lines(log_path):
            print(f"    | {ln[:200]}", file=sys.stderr)
    print(f"  manifest: {rec.path}", file=sys.stderr)
    print("!" * 78, file=sys.stderr)


def fail(
    rec: RunRecord,
    code: int,
    error: str | None,
    step: str | None = None,
    vm: str | None = None,
    log_path: Path | None = None,
) -> typer.Exit:
    rec.finish(code, error)
    print_failure_block(rec, code, error, step, vm, log_path)
    return typer.Exit(code)


def guarded(command: str, out: Path | None, vm_name: str | None, body: Callable[[Path, RunRecord, Any], None]) -> None:
    """Run `body(out_base, rec, log_fh)` with a manifest. A failure prints a block and exits with its code."""
    out_base, rec, log_path = new_run(command, out)
    with open(log_path, "a") as log_fh:
        try:
            body(out_base, rec, log_fh)
            rec.finish(EXIT_OK)
            print(f"manifest: {rec.path}")
            return
        except LoudFailure as exc:
            code, err, step = exc.code, str(exc), exc.step
        except Exception as exc:
            traceback.print_exc()
            code, err, step = EXIT_INTERNAL, f"{type(exc).__name__}: {exc}", None
        _log_line(log_fh, f"FATAL: {err}")
    raise fail(rec, code, err, step, vm_name, log_path)


def quick(body: Callable[[], None]) -> None:
    """Run a short command without a manifest. A LoudFailure prints its text and exits with its code."""
    try:
        body()
    except LoudFailure as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise typer.Exit(exc.code) from exc


def resolve_activation(
    project: Project,
    *,
    config: str | None,
    home_attr: str | None,
    no_home: bool,
    overrides: list[str],
    resolution: str,
    scale: float,
    variables: dict[str, str],
    log_fh: Any,
) -> Path | None:
    """Build the home of the flake, if the command needs it. With --config, the home only supplies the apps.
    Without a home, the pre_build hook still runs (and the stage hook runs later).
    The Lua entry check runs on the host: before the home build for --config, and before the VM image for a home."""
    if config is not None:
        resolve_hypr(config, None)
    has_flake = (project.root / "flake.nix").is_file()
    if not no_home and config is None and not has_flake:
        raise LoudFailure(f"no flake.nix in {project.root}: pass --flake DIR or --config PATH", EXIT_SETUP)
    act: Path | None = None
    if no_home or (
        config is not None
        and not (has_flake and (home_attr or project.home_attr or has_home_configurations(project.root)))
    ):
        run_pre_build(project, resolution, scale, variables, log_fh)
    else:
        act = build_activation(project, home_attr, overrides, resolution, scale, variables, log_fh)
    if config is None:
        resolve_hypr(None, act)
    return act


def prepare_image(project: Project, nixpkgs: str | None, mem: int, log_fh: Any) -> tuple[Path, Path, str, int, bool]:
    """The ssh key and the VM image: (key, runner, nixpkgs ref, build ms, cache hit)."""
    ref = nixpkgs_ref(project, nixpkgs)
    key, pub = ensure_keypair(log_fh)
    runner, image_ms, hit = ensure_vm_image(project, ref, pub, mem, log_fh)
    return key, runner, ref, image_ms, hit


def exists(name: str) -> bool:
    return (vms_dir() / name / "state.json").is_file()


# --------------------------------------------------------------------------- #
# up, push, shot, keys, down, status, reap
# --------------------------------------------------------------------------- #


@app.callback()
def main_callback() -> None:
    install_signal_handlers()


@app.command()
def up(
    flake: FlakeOpt = Path(),
    home_attr: HomeAttrOpt = None,
    config: ConfigOpt = None,
    overlay: OverlayOpt = None,
    no_home: NoHomeOpt = False,
    override_input: OverrideOpt = None,
    var: VarOpt = None,
    nixpkgs: NixpkgsOpt = None,
    name: NameOpt = DEFAULT_VM_NAME,
    resolution: ResolutionOpt = None,
    scale: ScaleOpt = None,
    gpu: GpuOpt = None,
    mem: MemOpt = None,
    cores: CoresOpt = None,
    boot_timeout: BootTimeoutOpt = DEFAULT_BOOT_TIMEOUT_S,
    out: OutOpt = None,
) -> None:
    """Boot a VM and leave it running."""
    try:
        acquire_vm_lock(name)  # reap keeps a VM whose lock is held; a second `up` of this name fails here
    except LoudFailure as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise typer.Exit(exc.code) from None
    try:
        _up(
            flake,
            home_attr,
            config,
            overlay,
            no_home,
            override_input,
            var,
            nixpkgs,
            name,
            resolution,
            scale,
            gpu,
            mem,
            cores,
            boot_timeout,
            out,
        )
    finally:
        release_vm_lock(name)  # up is done: a live QEMU now keeps the VM


def _up(
    flake,
    home_attr,
    config,
    overlay,
    no_home,
    override_input,
    var,
    nixpkgs,
    name,
    resolution,
    scale,
    gpu,
    mem,
    cores,
    boot_timeout,
    out,
) -> None:  # noqa: ANN001
    inst_box: list[Any] = []

    def body(out_base: Path, rec: RunRecord, log_fh: Any) -> None:
        reap(log_fh)
        if exists(name):
            raise LoudFailure(f"VM {name!r} already exists; run `hyprvm down --name {name}` first")
        project = load_project(flake)
        cfg = default_config(project, config)
        s = vm_settings(project, resolution, scale, gpu, mem, cores)
        act = resolve_activation(
            project,
            config=cfg,
            home_attr=home_attr,
            no_home=no_home,
            overrides=override_input or [],
            resolution=s["resolution"],
            scale=s["scale"],
            variables=parse_vars(var, "--var"),
            log_fh=log_fh,
        )
        key, runner, _ref, image_ms, hit = prepare_image(project, nixpkgs, s["mem"], log_fh)
        inst = make_instance(
            0,
            name,
            out_base / f"vm-{name}",
            key,
            resolution=s["resolution"],
            scale=s["scale"],
            mem=s["mem"],
            cores=s["cores"],
            owner=False,
            log_path=out_base / "run.log",
            gpu=s["gpu"],
            flake=str(project.root),
            guest_logs=project.guest_logs,
        )
        inst_box.append(inst)
        vm = new_vm_rec(inst.name, inst.ssh_port, False, inst.log_path, inst.qemu_log)
        vm["timings_ms"]["image_build"], vm["image_cached"] = image_ms, hit
        rec.m["vms"].append(vm)
        try:
            with stage_source(
                project,
                config=cfg,
                overlay=overlay,
                activation=act,
                resolution=s["resolution"],
                scale=s["scale"],
                variables=parse_vars(var, "--var"),
                log_fh=log_fh,
            ) as src:
                boot_instance(inst, runner, src, boot_timeout, vm, log_fh)
        except BaseException:
            with contextlib.suppress(LoudFailure):
                teardown_instance(inst, None, log_fh)
            raise
        unregister_active(inst.name)  # persistent: signals and atexit must not kill it now
        _log_line(log_fh, f"UP: {inst.name} ready (ssh port {inst.ssh_port})")
        print(f"VM {inst.name!r} is up: ssh port {inst.ssh_port}, state {inst.state_file}")

    guarded("up", out, name, body)


@app.command()
def push(
    config: ConfigOpt = None,
    overlay: OverlayOpt = None,
    rebuild: Annotated[
        bool, typer.Option("--rebuild", help="Build the home again. Default: reuse the home of `up`.")
    ] = False,
    no_app: Annotated[
        bool, typer.Option("--no-app", help="Do not build and swap the app of [app]. The guest keeps its link.")
    ] = False,
    home_attr: HomeAttrOpt = None,
    override_input: OverrideOpt = None,
    var: VarOpt = None,
    name: NameOpt = DEFAULT_VM_NAME,
    out: OutOpt = None,
) -> None:
    """Write a config to the share of a running VM and reload it. With [app], also swap and restart the app."""

    def body(out_base: Path, rec: RunRecord, log_fh: Any) -> None:
        if config is not None:
            resolve_hypr(config, None)  # fail on the host, before any build
        inst = load_instance(name)
        inst.log_path = out_base / "run.log"
        project = load_project(Path(inst.flake))
        cfg = default_config(project, config)  # `[paths] hypr` when there is no --config
        vm = new_vm_rec(inst.name, inst.ssh_port, True, inst.log_path, inst.qemu_log)
        rec.m["vms"].append(vm)
        act = Path(inst.activation) if inst.activation else None
        variables = parse_vars(var, "--var")
        if rebuild:
            act = build_activation(
                project, home_attr, override_input or [], inst.resolution, inst.scale, variables, log_fh
            )
            inst.activation = str(act)
            inst.save()
        elif act is None and project.app and not no_app:  # no home: pre_build runs before each app build
            run_pre_build(project, inst.resolution, inst.scale, variables, log_fh)
        guest = inst.guest()
        if not guest.ensure_master():
            raise LoudFailure(f"cannot reach VM {name!r} over ssh", EXIT_VM)
        with stage_source(
            project,
            config=cfg,
            overlay=overlay,
            activation=act,
            app=not no_app,
            resolution=inst.resolution,
            scale=inst.scale,
            variables=variables,
            log_fh=log_fh,
        ) as src:
            try:
                vm["timings_ms"].update(push_source(inst, guest, src, log_fh))
            except ConfigErrors as exc:
                vm["config_errors"] = exc.errors
                vm["timings_ms"].update(exc.timings)
                pull_logs(inst, guest, vm, log_fh, tag="push-config-errors")
                raise
        print(f"pushed {src.label} to {name!r}: {vm['timings_ms']}")

    guarded("push", out, name, body)


@app.command()
def shot(
    path: Annotated[
        Path | None, typer.Argument(help="PNG file, or a directory. Default: the shots directory of the state dir.")
    ] = None,
    name: NameOpt = DEFAULT_VM_NAME,
    actions: Annotated[
        str | None,
        typer.Option("--actions", help="JSON or .py (ACTIONS = [...]) file: run these actions, one shot each."),
    ] = None,
    check: Annotated[bool, typer.Option("--check/--no-check", help="Fail on a blank screenshot.")] = True,
) -> None:
    """Take a screenshot of a running VM and print its path. With --actions, run the actions and print each shot."""
    if actions:
        _shot_actions(path, name, actions)
        return

    def body() -> None:
        inst = load_instance(name)
        if path is not None and path.suffix == ".png":
            dest = path.expanduser().resolve()
        else:
            base = path.expanduser().resolve() if path is not None else state_dir() / "shots"
            dest = base / f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.png"
        dest.parent.mkdir(parents=True, exist_ok=True)
        guest = inst.guest()
        if not guest.ensure_master() and inst.gpu == "virgl":
            raise LoudFailure(f"cannot reach VM {name!r} over ssh", EXIT_VM)
        qmp = Qmp(inst.qmp_sock, timeout=10)
        try:
            attach_gpu_capture(qmp, inst, guest)
            qmp.screendump(dest)
        finally:
            qmp.close()
        for _ in range(20):  # the file is complete when the command returns; poll briefly anyway
            if dest.exists() and dest.stat().st_size > 0:
                break
            time.sleep(0.1)
        if check:
            assert_nonblank(dest, open(os.devnull, "w"))  # noqa: SIM115
        print(dest)

    quick(body)


def _shot_actions(path: Path | None, name: str, actions: str) -> None:
    def body(out_base: Path, rec: RunRecord, log_fh: Any) -> None:
        inst = load_instance(name)
        set_project_root(Path(inst.flake) if inst.flake else None)
        acts = load_actions(actions)
        inst.log_path = out_base / "run.log"
        vm = new_vm_rec(inst.name, inst.ssh_port, True, inst.log_path, inst.qemu_log)
        rec.m["vms"].append(vm)
        guest = inst.guest()
        if not guest.ensure_master():
            raise LoudFailure(f"cannot reach VM {name!r} over ssh", EXIT_VM)
        qmp = Qmp(inst.qmp_sock, timeout=10)
        attach_gpu_capture(qmp, inst, guest)
        try:
            shots = run_actions(out_base / "shots", acts, inst, guest, qmp, log_fh, vm["steps"], vm)
        finally:
            qmp.close()
        for s in shots:
            print(s)

    guarded("shot", path, name, body)


@app.command()
def keys(
    combos: Annotated[
        list[str] | None, typer.Argument(help="Key combos in order, for example super+t ctrl+shift+h.")
    ] = None,
    type_: Annotated[str | None, typer.Option("--type", help="Type this text after the combos (US layout).")] = None,
    name: NameOpt = DEFAULT_VM_NAME,
    hold_ms: Annotated[int, typer.Option("--hold-ms", help="Key hold time.")] = 80,
    gap_ms: Annotated[int, typer.Option("--gap-ms", help="Pause after each combo.")] = 250,
) -> None:
    """Send key combos, or text, to a running VM."""
    if not combos and type_ is None:
        print("ERROR: give a key combo or --type TEXT", file=sys.stderr)
        raise typer.Exit(EXIT_SETUP)

    def body() -> None:
        inst = load_instance(name)
        qmp = Qmp(inst.qmp_sock, timeout=10)
        try:
            if combos:
                press(qmp, combos, hold_ms=hold_ms, gap_ms=gap_ms)
            if type_ is not None:
                type_text(qmp, type_)
        finally:
            qmp.close()
        print(f"sent {len(combos or [])} combo(s){' and text' if type_ is not None else ''} to {name!r}")

    quick(body)


def exec_command_text(words: list[str]) -> str:
    """One word is a shell string. Several words are one command: hyprvm quotes each word."""
    if not words:
        raise LoudFailure("exec needs a command: hyprvm exec [OPTIONS] -- CMD...", EXIT_SETUP)
    return words[0] if len(words) == 1 else shlex.join(words)


@app.command(name="exec")
def exec_cmd(
    command: Annotated[
        list[str] | None,
        typer.Argument(help="The command. One word is a shell string. Several words are one command with arguments."),
    ] = None,
    name: NameOpt = DEFAULT_VM_NAME,
    root: Annotated[bool, typer.Option("--root", help="Run as root, through `sudo -n`.")] = False,
    timeout: Annotated[float, typer.Option("--timeout", help="Seconds before the command stops (exit code 124).")] = 60,
) -> None:
    """Run a shell command in a running VM. Print its output, and exit with its exit code.

    Put `--` before the command: hyprvm exec --name dev -- hyprctl -j monitors. The command runs as the
    guest user with the Wayland and Hyprland environment, like `g.run` of a scenario.
    """

    def body() -> None:
        text = exec_command_text(command or [])
        inst = load_instance(name)
        guest = inst.guest()
        if not guest.ensure_master():
            raise LoudFailure(f"cannot reach VM {name!r} over ssh", EXIT_VM)
        rc = guest.run_stream(guest_shell(text, root=root), timeout=timeout, out=sys.stdout, err=sys.stderr)
        if rc == EXIT_TIMEOUT:
            print(f"ERROR: the command timed out after {timeout:g}s", file=sys.stderr)
        elif rc == SSH_FAILED:
            print("ERROR: ssh failed, or the command exited 255", file=sys.stderr)
            rc = EXIT_VM
        raise typer.Exit(rc)

    quick(body)


@app.command(name="scenario")
def scenario_cmd(
    file: Annotated[Path, typer.Argument(help="Scenario file (Python).")],
    name: NameOpt = DEFAULT_VM_NAME,
    function: Annotated[str, typer.Option("--function", help="Function to call with the handle.")] = DEFAULT_FUNCTION,
    var: Annotated[
        list[str] | None, typer.Option("--var", help="KEY=VALUE for `g.vars` in the scenario (repeatable).")
    ] = None,
    out: OutOpt = None,
) -> None:
    """Run a scenario against a running VM. Print each check, a summary, and the run folder (shots and logs)."""

    def body(out_base: Path, rec: RunRecord, log_fh: Any) -> None:
        path = file.expanduser().resolve()
        step: dict[str, Any] = {
            "name": path.stem,
            "scenario": str(path),
            "function": function,
            "vars": parse_vars(var, "--var"),
            "shot": False,
        }
        validate_actions([step], "scenario")
        inst = load_instance(name)
        set_project_root(Path(inst.flake) if inst.flake else None)
        inst.log_path = out_base / "run.log"
        vm = new_vm_rec(inst.name, inst.ssh_port, True, inst.log_path, inst.qemu_log)
        rec.m["vms"].append(vm)
        guest = inst.guest()
        if not guest.ensure_master():
            raise LoudFailure(f"cannot reach VM {name!r} over ssh", EXIT_VM)
        qmp = Qmp(inst.qmp_sock, timeout=10)
        attach_gpu_capture(qmp, inst, guest)
        try:
            run_actions(out_base, [step], inst, guest, qmp, log_fh, vm["steps"], vm)
        finally:
            qmp.close()
            print(f"run folder: {out_base}")

    guarded("scenario", out, name, body)


def _pointer_cmd(name: str, body: Callable[[Qmp, Screen], str]) -> None:
    """Connect to the QMP socket of a running VM, run one pointer command, print its summary."""

    def run() -> None:
        inst = load_instance(name)
        screen = screen_of(inst, inst.guest())
        qmp = Qmp(inst.qmp_sock, timeout=10)
        try:
            summary = body(qmp, screen)
        finally:
            qmp.close()
        print(f"{summary} on {name!r}")

    quick(run)


@app.command("move")
def pointer_move_cmd(
    x: Annotated[float, typer.Argument(help="Logical pixel x (as in `hyprctl cursorpos`).")],
    y: Annotated[float, typer.Argument(help="Logical pixel y.")],
    name: NameOpt = DEFAULT_VM_NAME,
) -> None:
    """Move the pointer of a running VM to a logical pixel."""

    def body(qmp: Qmp, screen: Screen) -> str:
        pointer_move(qmp, screen, x, y)
        return f"moved to {x:g},{y:g}"

    _pointer_cmd(name, body)


@app.command("click")
def pointer_click_cmd(
    x: Annotated[float, typer.Argument(help="Logical pixel x (as in `hyprctl cursorpos`).")],
    y: Annotated[float, typer.Argument(help="Logical pixel y.")],
    button: Annotated[str, typer.Option("--button", help="left, right, or middle.")] = "left",
    double: Annotated[bool, typer.Option("--double", help="Click twice.")] = False,
    name: NameOpt = DEFAULT_VM_NAME,
) -> None:
    """Move the pointer to a logical pixel and click, in a running VM."""

    def body(qmp: Qmp, screen: Screen) -> str:
        check_button(button)
        pointer_move(qmp, screen, x, y)
        (double_click if double else click)(qmp, button)
        return f"{'double-clicked' if double else 'clicked'} {button} at {x:g},{y:g}"

    _pointer_cmd(name, body)


@app.command("scroll", context_settings={"ignore_unknown_options": True})
def pointer_scroll_cmd(
    steps: Annotated[int, typer.Argument(help="Wheel steps. Negative scrolls up, positive scrolls down. Example: -3.")],
    at: Annotated[
        tuple[float, float] | None, typer.Option("--at", help="Move to this logical pixel first: --at X Y.")
    ] = None,
    name: NameOpt = DEFAULT_VM_NAME,
) -> None:
    """Turn the mouse wheel in a running VM."""
    if steps == 0:
        print("ERROR: scroll needs a non-zero step count", file=sys.stderr)
        raise typer.Exit(EXIT_SETUP)

    def body(qmp: Qmp, screen: Screen) -> str:
        if at is not None:
            pointer_move(qmp, screen, at[0], at[1])
        pointer_scroll(qmp, steps)
        return f"scrolled {steps:+d}" + (f" at {at[0]:g},{at[1]:g}" if at is not None else "")

    _pointer_cmd(name, body)


@app.command()
def down(
    name: NameOpt = DEFAULT_VM_NAME,
    all_: Annotated[bool, typer.Option("--all", help="Stop every VM.")] = False,
) -> None:
    """Stop a VM and remove its scratch."""
    insts = list_instances()
    if not all_:
        insts = [i for i in insts if i.name == name]
        if not insts:
            bad = next((p for p in list_unreadable() if p.parent.name == name), None)
            if bad is not None:
                print(f"the state file {bad} does not load; run `hyprvm reap` to remove it", file=sys.stderr)
                raise typer.Exit(EXIT_SETUP)
            print(f"no VM named {name!r}", file=sys.stderr)
            raise typer.Exit(EXIT_SETUP)
    rc = EXIT_OK
    for i in insts:
        try:
            teardown_instance(i, None, sys.stdout)
        except LoudFailure as exc:
            print(f"down {i.name} failed: {exc}", file=sys.stderr)
            rc = exc.code
    raise typer.Exit(rc)


@app.command()
def status(as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False) -> None:
    """List the VMs."""
    rows = []
    for i in list_instances():
        owner = "persistent" if i.owner_pid is None else (f"pid {i.owner_pid}" + ("" if i.owner_alive() else " (dead)"))
        rows.append(
            {
                "name": i.name,
                "state": "running" if i.qemu_alive() else "STALE",
                "qemu_pid": i.pid,
                "ssh_port": i.ssh_port,
                "uptime_s": int(time.time() - i.started),
                "owner": owner,
                "flake": i.flake,
            }
        )
    bad = list_unreadable()
    if as_json:
        print(
            json.dumps(
                [*rows, *({"name": p.parent.name, "state": "UNREADABLE", "path": str(p)} for p in bad)], indent=2
            )
        )
    elif not rows and not bad:
        print("no VMs")
    else:
        for r in rows:
            print(
                f"{r['name']:<28} {r['state']:<8} pid={r['qemu_pid']} ssh={r['ssh_port']} "
                f"up={r['uptime_s']}s owner={r['owner']}"
            )
        for p in bad:
            print(f"{p.parent.name:<28} UNREADABLE {p} (run `hyprvm reap` to remove it)")


@app.command(name="reap")
def reap_cmd() -> None:
    """Kill QEMU processes whose owner died. Remove leftover scratch."""
    acts = reap(sys.stdout)
    if not acts:
        print("nothing to reap")


@app.command()
def imgdiff(
    a: Path,
    b: Path,
    threshold: Annotated[int, typer.Option(help="Channel difference that counts as a changed pixel.")] = 16,
    diff_png: Annotated[
        Path | None, typer.Option("--diff-png", help="Write an amplified difference image here.")
    ] = None,
) -> None:
    """Compare two PNG files (mean difference, percent of changed pixels)."""
    for f in (a, b):
        if not f.is_file():
            print(f"ERROR: {f} not found", file=sys.stderr)
            raise typer.Exit(EXIT_SETUP)
    d = image_diff(a, b, threshold, diff_png)
    print(json.dumps(d, indent=2))
    raise typer.Exit(EXIT_ASSERT if d.get("size_mismatch") else EXIT_OK)


# --------------------------------------------------------------------------- #
# run, tour, gate
# --------------------------------------------------------------------------- #


@app.command()
def run(
    flake: FlakeOpt = Path(),
    config: ConfigOpt = None,
    home_attr: HomeAttrOpt = None,
    no_home: NoHomeOpt = False,
    override_input: OverrideOpt = None,
    var: VarOpt = None,
    nixpkgs: NixpkgsOpt = None,
    actions: Annotated[
        str | None, typer.Option("--actions", help="JSON or .py file of actions. Default: a demo.")
    ] = None,
    parallel: Annotated[int, typer.Option("--parallel", help="Number of isolated VMs.")] = 1,
    keep: Annotated[bool, typer.Option("--keep", help="Keep the scratch of each VM.")] = False,
    resolution: ResolutionOpt = None,
    scale: ScaleOpt = None,
    gpu: GpuOpt = None,
    mem: MemOpt = None,
    cores: CoresOpt = None,
    boot_timeout: BootTimeoutOpt = DEFAULT_BOOT_TIMEOUT_S,
    out: OutOpt = None,
) -> None:
    """Boot, run actions with a shot each, tear down. --config takes a comma list: each one is pushed in turn."""
    out_base, rec, setup_log = new_run("run", out)
    results: list[InstanceResult] = []
    with contextlib.ExitStack() as stack, open(setup_log, "a") as log_fh:
        try:
            for a in reap(log_fh):
                print(f"reaped: {a}")
            project = load_project(flake)
            set_project_root(project.root)
            s = vm_settings(project, resolution, scale, gpu, mem, cores)
            variables = parse_vars(var, "--var")
            targets: list[str | None] = (
                [c.strip() for c in config.split(",") if c.strip()] if config else [default_config(project, None)]
            )
            for t in targets:
                if t:
                    resolve_hypr(t, None)
            act = resolve_activation(
                project,
                config=targets[0],
                home_attr=home_attr,
                no_home=no_home,
                overrides=override_input or [],
                resolution=s["resolution"],
                scale=s["scale"],
                variables=variables,
                log_fh=log_fh,
            )
            sources: list[Source] = [
                stack.enter_context(
                    stage_source(
                        project,
                        config=t,
                        activation=act,
                        resolution=s["resolution"],
                        scale=s["scale"],
                        variables=variables,
                        log_fh=log_fh,
                    )
                )
                for t in targets
            ]
            acts = load_actions(actions)
            key, runner, _ref, image_ms, hit = prepare_image(project, nixpkgs, s["mem"], log_fh)
            jobs = []
            for i in range(max(1, parallel)):
                vm_dir = out_base / f"vm{i:02d}"
                inst = make_instance(
                    i,
                    f"{out_base.name}-{i:02d}",
                    vm_dir,
                    key,
                    resolution=s["resolution"],
                    scale=s["scale"],
                    mem=s["mem"],
                    cores=s["cores"],
                    owner=True,
                    log_path=vm_dir / "run.log",
                    gpu=s["gpu"],
                    flake=str(project.root),
                    guest_logs=project.guest_logs,
                )
                vm = new_vm_rec(inst.name, inst.ssh_port, False, inst.log_path, inst.qemu_log)
                vm["timings_ms"]["image_build"], vm["image_cached"] = image_ms, hit
                rec.m["vms"].append(vm)
                jobs.append((inst, vm))
        except LoudFailure as exc:
            print(f"ERROR during setup: {exc}", file=sys.stderr)
            raise fail(rec, exc.code, str(exc), None, None, setup_log) from exc
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = [pool.submit(run_cycle, inst, runner, sources, acts, boot_timeout, keep, vm) for inst, vm in jobs]
            results = [f.result() for f in futures]
    print()
    for r in results:
        print(f"[{'OK' if r.ok else 'FAILED'}] vm{r.index:02d} ({r.name})  log: {r.log_path}")
        for s_ in r.screenshots:
            print(f"    {s_}")
        if not r.ok:
            print(f"    error: {(r.error or '').splitlines()[0] if r.error else ''}")
    failed = [r for r in results if not r.ok]
    if not failed:
        rec.finish(EXIT_OK)
        print(f"manifest: {rec.path}")
        return
    worst = min(failed, key=lambda r: r.code)
    raise fail(rec, worst.code, worst.error, worst.step, worst.name, worst.log_path)


@app.command()
def tour(
    tour_name: Annotated[
        str, typer.Option("--tour", help="A tour file, or a name under the tours directory.")
    ] = "default",
    flake: FlakeOpt = Path(),
    config: ConfigOpt = None,
    overlay: OverlayOpt = None,
    home_attr: HomeAttrOpt = None,
    no_home: NoHomeOpt = False,
    override_input: OverrideOpt = None,
    var: VarOpt = None,
    nixpkgs: NixpkgsOpt = None,
    name: NameOpt = DEFAULT_VM_NAME,
    resolution: ResolutionOpt = None,
    scale: ScaleOpt = None,
    gpu: GpuOpt = None,
    mem: MemOpt = None,
    cores: CoresOpt = None,
    boot_timeout: BootTimeoutOpt = DEFAULT_BOOT_TIMEOUT_S,
    record: Annotated[bool, typer.Option("--record/--no-record", help="Record the screen to tour.mp4.")] = True,
    fps: Annotated[int, typer.Option("--fps", help="Frame rate of the recording.")] = 30,
    keep_raw: Annotated[bool, typer.Option("--keep-raw", help="Keep the raw capture next to the MP4.")] = False,
    out: OutOpt = None,
) -> None:
    """Boot a VM, drive a tour, save an MP4 and a PNG per checkpoint, and shut the VM down."""
    out_base, rec, log_path = new_run("tour", out, prefix="tour-")
    timings: dict[str, int] = {}
    t_all = time.monotonic()
    with open(log_path, "a") as log_fh:
        try:
            project = load_project(flake)
            set_project_root(project.root)
            tr = load_tour(tour_name, project)
            config = default_config(project, config)
            for a in reap(log_fh):
                print(f"reaped: {a}")
            if exists(name):
                raise LoudFailure(f"VM {name!r} already exists; run `hyprvm down --name {name}` first")
            s = vm_settings(project, resolution, scale, gpu, mem, cores, tr.get("vm"))
            variables = parse_vars(var, "--var")
            t0 = time.monotonic()
            act = resolve_activation(
                project,
                config=config,
                home_attr=home_attr,
                no_home=no_home,
                overrides=override_input or [],
                resolution=s["resolution"],
                scale=s["scale"],
                variables=variables,
                log_fh=log_fh,
            )
            key, runner, ref, image_ms, hit = prepare_image(project, nixpkgs, s["mem"], log_fh)
            timings["setup"], timings["image_build"] = ms_since(t0), image_ms
            inst = make_instance(
                0,
                name,
                out_base / "vm",
                key,
                resolution=s["resolution"],
                scale=s["scale"],
                mem=s["mem"],
                cores=s["cores"],
                owner=True,
                log_path=log_path,
                gpu=s["gpu"],
                flake=str(project.root),
                guest_logs=project.guest_logs,
            )
            vm = new_vm_rec(inst.name, inst.ssh_port, False, inst.log_path, inst.qemu_log)
            rec.m["vms"].append(vm)
            with stage_source(
                project,
                config=config,
                overlay=overlay,
                activation=act,
                resolution=s["resolution"],
                scale=s["scale"],
                variables=variables,
                log_fh=log_fh,
            ) as src:
                code, err, info = run_tour(
                    inst,
                    runner,
                    src,
                    tr,
                    project=project,
                    nixpkgs=ref,
                    rec=rec,
                    vm=vm,
                    out_base=out_base,
                    boot_timeout=boot_timeout,
                    fps=fps,
                    record=record,
                    keep_raw=keep_raw,
                    timings=timings,
                )
        except LoudFailure as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            raise fail(rec, exc.code, str(exc), None, name, log_path) from exc
    timings["total"] = ms_since(t_all)
    info.update(timings_ms=timings, settings=s)
    (out_base / "run.json").write_text(json.dumps(info, indent=2, default=str))
    rec.finish(code, err)
    v = info["video"] or {}
    print(f"tour {info['status']}: {out_base}")
    print(f"  total {timings['total'] / 1000:.0f}s (steps {timings.get('steps', 0) / 1000:.0f}s)")
    print(f"  video: {out_base / 'tour.mp4' if v.get('ok') else 'none (' + str(v.get('error')) + ')'}")
    print(f"  checkpoints: {len(info['checkpoints'])} png")
    if err:
        print(f"  error: {err.splitlines()[0][:300]}")
        raise typer.Exit(code)


def _gate_paths(project: Project, specs: list[str], all_: bool) -> list[str]:
    if all_:
        if project.gates is None:
            raise LoudFailure("gate --all needs [paths] gates in hyprvm.toml", EXIT_SETUP)
        return sorted(str(p) for p in project.gates.glob("*.json"))
    return specs


@app.command()
def gate(
    specs: Annotated[list[str] | None, typer.Argument(help="Gate spec files.")] = None,
    all_: Annotated[bool, typer.Option("--all", help="Run every spec of [paths] gates.")] = False,
    parallel: Annotated[int, typer.Option("--parallel", help="Number of gates at the same time.")] = 1,
    update_baselines: Annotated[
        bool, typer.Option("--update-baselines", help="Write baseline images instead of comparing.")
    ] = False,
    flake: FlakeOpt = Path(),
    home_attr: HomeAttrOpt = None,
    override_input: OverrideOpt = None,
    nixpkgs: NixpkgsOpt = None,
    name: NameOpt = "gate",
    resolution: ResolutionOpt = None,
    scale: ScaleOpt = None,
    gpu: GpuOpt = None,
    mem: MemOpt = None,
    cores: CoresOpt = None,
    boot_timeout: BootTimeoutOpt = DEFAULT_BOOT_TIMEOUT_S,
    out: OutOpt = None,
) -> None:
    """Run gate specs, one throwaway VM per gate."""
    out_base, rec, setup_log = new_run("gate", out)
    rec.m["gates"] = []
    with open(setup_log, "a") as log_fh:
        try:
            for a in reap(log_fh):
                print(f"reaped: {a}")
            project = load_project(flake)
            set_project_root(project.root)
            asserts.SETTINGS.baselines_dir = project.baselines_dir
            asserts.SETTINGS.assets_dir = project.assets_dir
            asserts.SETTINGS.update_baselines = update_baselines
            asserts.load_plugin(project.plugin)
            paths = _gate_paths(project, specs or [], all_)
            if not paths:
                raise LoudFailure("gate: give spec file(s) or --all", EXIT_SETUP)
            loaded = [load_gate(p, project) for p in paths]
            s = vm_settings(project, resolution, scale, gpu, mem, cores)
            vm_specs = [sp for sp in loaded if sp.get("type") != "host"]
            key = runner = Path()
            image_ms, hit = 0, False
            acts: dict[str, Path | None] = {}
            if vm_specs:
                key, runner, _ref, image_ms, hit = prepare_image(project, nixpkgs, s["mem"], log_fh)
                homeless = not any(uses_home(sp) for sp in vm_specs)
                pre_done: set[str] = set()
                for sp in vm_specs:  # one home per (resolution, vars): specs share it
                    sp["_homeless"] = homeless
                    res = sp.get("resolution") or s["resolution"]
                    k = json.dumps([res, spec_vars(sp)], sort_keys=True)
                    if homeless and k not in pre_done:  # no home at all: pre_build still runs once per setting
                        pre_done.add(k)
                        run_pre_build(project, res, s["scale"], spec_vars(sp), log_fh)
                    if not uses_home(sp):
                        continue
                    if k not in acts:
                        acts[k] = build_activation(
                            project, home_attr, override_input or [], res, s["scale"], spec_vars(sp), log_fh
                        )
                    sp["_act"] = acts[k]
            jobs: list[tuple[dict[str, Any], Any, dict[str, Any] | None]] = []
            for i, spec in enumerate(loaded):
                gid = str(spec.get("gate", f"g{i}")).lower()
                if spec.get("type") == "host":
                    jobs.append((spec, None, None))
                    continue
                vm_name = f"{name}-{gid}" if len(loaded) > 1 else name
                if exists(vm_name):
                    raise LoudFailure(f"VM {vm_name!r} already exists; run `hyprvm down --name {vm_name}` first")
                vm_dir = out_base / gid
                inst = make_instance(
                    i,
                    vm_name,
                    vm_dir,
                    key,
                    resolution=spec.get("resolution") or s["resolution"],
                    scale=s["scale"],
                    mem=s["mem"],
                    cores=s["cores"],
                    owner=True,
                    log_path=vm_dir / "run.log",
                    gpu=s["gpu"],
                    flake=str(project.root),
                    guest_logs=project.guest_logs,
                )
                vm = new_vm_rec(inst.name, inst.ssh_port, False, inst.log_path, inst.qemu_log)
                vm["timings_ms"]["image_build"], vm["image_cached"] = image_ms, hit
                rec.m["vms"].append(vm)
                jobs.append((spec, inst, vm))
        except LoudFailure as exc:
            print(f"ERROR during setup: {exc}", file=sys.stderr)
            raise fail(rec, exc.code, str(exc), None, None, setup_log) from exc

    def one(job: tuple[dict[str, Any], Any, dict[str, Any] | None]) -> tuple[dict[str, Any], InstanceResult, int]:
        spec, inst, vm = job
        t0 = time.monotonic()
        if inst is None or vm is None:
            r = run_host_gate(spec, out_base / str(spec.get("gate", "host")).lower(), project)
        else:
            r = run_gate(spec, inst, runner, boot_timeout, vm, project, spec.get("_act"))
        return spec, r, ms_since(t0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(parallel, len(jobs)))) as pool:
        results = list(pool.map(one, jobs))
    print()
    for spec, r, dur in results:
        exp = r.vm.get("expected_failures") or []
        print(
            f"[{'PASS' if r.ok else 'FAIL'}] {spec.get('gate')} exit={r.code} {dur / 1000:.1f}s"
            + (f"  (expected config errors x{len(exp)})" if exp else "")
        )
        for s_ in r.screenshots:
            print(f"      - {s_}")
        if not r.ok:
            print(f"    error: {(r.error or '').splitlines()[0] if r.error else ''}")
        rec.m["gates"].append(
            {
                "gate": spec.get("gate"),
                "ok": r.ok,
                "exit_code": r.code,
                "duration_ms": dur,
                "error": r.error,
                "vm": r.name,
            }
        )
    failed = [x for x in results if not x[1].ok]
    print(f"{len(failed)}/{len(results)} gate(s) FAILED" if failed else f"all {len(results)} gate(s) passed")
    if not failed:
        rec.finish(EXIT_OK)
        print(f"manifest: {rec.path}")
        return
    _spec, worst, _d = min(failed, key=lambda x: x[1].code)
    raise fail(rec, worst.code, worst.error, worst.step, worst.name, worst.log_path)


if __name__ == "__main__":
    app()

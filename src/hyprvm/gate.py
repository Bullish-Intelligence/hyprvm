"""Gates (JSON specs with steps and assertions, one throwaway VM per gate) and the `run` cycle."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import subprocess
import time
import traceback
from pathlib import Path
from typing import Any

from .actions import guest_run_item, run_actions, validate_actions
from .common import (
    EXIT_ASSERT,
    EXIT_CONFIG,
    EXIT_INTERNAL,
    EXIT_OK,
    LoudFailure,
    log_line,
    ms_since,
)
from .config import Project
from .push import (
    ConfigErrors,
    Source,
    boot_instance,
    hypr_config_errors,
    push_source,
    real_errors,
    resolve_hypr,
    stage_source,
)
from .vm import Instance, Qmp, attach_gpu_capture, pull_logs, teardown_instance


@dataclasses.dataclass
class InstanceResult:
    index: int
    name: str
    ok: bool
    code: int
    error: str | None
    step: str | None
    screenshots: list[Path]
    out_dir: Path
    log_path: Path
    vm: dict[str, Any]


def load_gate(path: str, project: Project) -> dict[str, Any]:
    """Read and check a gate spec. A variant is {config: {src: <dir under assets> | home, ...}, steps}.
    A variant with no `src` uses the directory of `[paths] hypr`."""
    p = Path(path)
    if not p.is_file():
        raise LoudFailure(f"gate spec not found: {p}")
    try:
        spec = json.loads(p.read_text())
    except ValueError as exc:
        raise LoudFailure(f"cannot parse gate spec {p}: {exc}") from exc
    spec["_path"] = str(p)
    if spec.get("type") == "host":  # no VM: host commands
        if not isinstance(spec.get("commands"), list) or not spec["commands"]:
            raise LoudFailure(f"{p}: host gate needs a non-empty commands list")
        spec["_variants"] = []
        return spec
    declared = spec.get("vars", {})
    if not isinstance(declared, dict) or not all(isinstance(k, str) for k in declared):
        raise LoudFailure(f"{p}: vars must be an object with string keys")
    assets = project.assets_dir
    variants = spec.get("variants") or [{"config": spec.get("config"), "steps": spec.get("steps")}]
    for i, v in enumerate(variants):
        cfg = v["config"] = v.get("config") or {}
        defaulted = "src" not in cfg
        if defaulted:  # no `src`: the project default, [paths] hypr
            if project.hypr is None:
                raise LoudFailure(f"{p}: variant {i} has no config `src` and hyprvm.toml has no [paths] hypr")
            cfg["src"] = str(resolve_hypr(str(project.hypr), None, "[paths] hypr"))
        src = cfg["src"]
        if src == "home":
            if cfg.get("overlay") and not (assets / cfg["overlay"]).is_dir():
                raise LoudFailure(f"{p}: variant {i} overlay dir {assets / cfg['overlay']} missing")
        elif not defaulted and not (assets / src).joinpath(cfg.get("entry", "main.lua")).is_file():
            raise LoudFailure(
                f"{p}: variant {i} needs config {{src: <dir under {assets} with main.lua> | home}}, got {cfg}"
            )
        if not isinstance(v.get("steps"), list) or not v["steps"]:
            raise LoudFailure(f"{p}: variant {i} has no steps")
        validate_actions(v["steps"], f"{p.name}:variant{i}.steps")
    spec["_variants"] = variants
    return spec


def uses_home(spec: dict[str, Any]) -> bool:
    return any((v.get("config") or {}).get("src") == "home" for v in spec["_variants"])


def spec_vars(spec: dict[str, Any]) -> dict[str, str]:
    """Variables of a spec for the pre_build and stage hooks (env HYPRVM_VAR_<name>)."""
    return {str(k): str(v) for k, v in (spec.get("vars") or {}).items()}


def run_host_gate(spec: dict[str, Any], out_dir: Path, project: Project) -> InstanceResult:
    """A gate without a VM: run host commands and check rc and output. Each command:
    {name, run: [argv] | str, cwd, env, devenv: bool, expect_rc: int | "nonzero", stdout_contains, stdout_matches,
    timeout_s}. The placeholders {repo} {gates} {out} work in run and cwd. `devenv: true` wraps argv in
    `devenv shell --`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "run.log"
    vm: dict[str, Any] = {
        "name": spec.get("gate"),
        "gate": spec.get("gate"),
        "steps": [],
        "timings_ms": {},
        "expected_failures": [],
        "host": True,
        "logs": {"run": str(log_path)},
    }
    subst = {"repo": str(project.root), "gates": str(project.assets_dir), "out": str(out_dir)}
    code, err, step_name = EXIT_OK, None, None
    with open(log_path, "a") as log_fh:
        for i, c in enumerate(spec["commands"]):
            name = c.get("name", f"cmd{i}")
            step: dict[str, Any] = {"name": name, "status": "running", "timings_ms": {}, "shot": None, "error": None}
            vm["steps"].append(step)
            t0 = time.monotonic()
            run = c["run"]
            argv = shlex.split(run.format(**subst)) if isinstance(run, str) else [a.format(**subst) for a in run]
            if c.get("devenv"):
                argv = ["devenv", "shell", "--", *argv]
            cwd = Path(c.get("cwd", "{repo}").format(**subst))
            try:
                p = subprocess.run(
                    argv,
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    stdin=subprocess.DEVNULL,
                    timeout=float(c.get("timeout_s", 300)),
                    env={**os.environ, **c.get("env", {})},
                )
                rc, out = p.returncode, (p.stdout or "") + (p.stderr or "")
            except subprocess.TimeoutExpired:
                rc, out = 124, "timed out"
            except OSError as exc:
                rc, out = 127, f"cannot run {argv[0]}: {exc}"
            (out_dir / f"{name}.out").write_text(out)
            want = c.get("expect_rc", 0)
            rc_ok = (rc != 0) if want == "nonzero" else (rc == want)
            problems = []
            if not rc_ok:
                problems.append(f"rc={rc}, wanted {want}")
            if "stdout_contains" in c and c["stdout_contains"] not in out:
                problems.append(f"output lacks stdout_contains {c['stdout_contains']!r}")
            if "stdout_matches" in c and re.search(c["stdout_matches"], out) is None:
                problems.append(f"output lacks stdout_matches {c['stdout_matches']!r}")
            step["timings_ms"]["run"] = ms_since(t0)
            step["assertions"] = [
                {
                    "expr": json.dumps({"argv": argv, "cwd": str(cwd)}),
                    "ok": not problems,
                    "actual": {"rc": rc, "out": out.strip()[-600:], "problems": problems},
                }
            ]
            log_line(log_fh, f"HOST {name}: rc={rc} {'ok' if not problems else 'FAIL ' + '; '.join(problems)} ({argv})")
            if problems:
                step["status"], step["error"] = "failed", "; ".join(problems)
                code, err, step_name = (
                    EXIT_ASSERT,
                    f"host command {name!r}: {'; '.join(problems)}\n{out.strip()[-400:]}",
                    name,
                )
                break
            step["status"] = "ok"
    return InstanceResult(0, str(spec.get("gate")), code == EXIT_OK, code, err, step_name, [], out_dir, log_path, vm)


def run_gate(
    spec: dict[str, Any],
    inst: Instance,
    runner: Path,
    boot_timeout: float,
    vm: dict[str, Any],
    project: Project,
    activation: Path | None,
) -> InstanceResult:
    """One gate in one throwaway VM: up, then for each variant push and run the steps, then logs, then down.
    A variant with expect_config_errors passes only when configerrors is really not empty (and has the given text).
    The EXIT_CONFIG outcome is then recorded in vm["expected_failures"]."""
    screenshots: list[Path] = []
    proc: subprocess.Popen[bytes] | None = None
    code, err, step_name = EXIT_OK, None, None
    qmp: Qmp | None = None
    vm["gate"] = spec.get("gate")
    vm["expected_failures"] = []
    assets = project.assets_dir
    variables = spec_vars(spec)
    with open(inst.log_path, "a") as log_fh:
        log_line(log_fh, f"=== gate {spec.get('gate')} in VM {inst.name} ===")
        try:
            guest = inst.guest()
            for vi, variant in enumerate(spec["_variants"]):
                cfg = variant["config"]
                label = f"v{vi:02d}-{Path(cfg['src']).name}"
                is_home = cfg["src"] == "home"
                stage = stage_source(
                    project,
                    config=None if is_home else str(assets / cfg["src"]),
                    overlay=str(assets / cfg["overlay"]) if cfg.get("overlay") else None,
                    activation=activation if is_home else None,
                    homeless=bool(spec.get("_homeless", activation is None)),
                    post_lua=cfg.get("post_lua", ""),
                    files={k: assets / v for k, v in (cfg.get("files") or {}).items()},
                    resolution=inst.resolution,
                    scale=inst.scale,
                    variables=variables,
                    log_fh=log_fh,
                )
                expect = variant.get("expect_config_errors")
                tolerate = bool(expect) or bool(variant.get("tolerate_config_errors"))  # errors recorded, not fatal
                errs: list[str]
                with stage as src:
                    if vi == 0:
                        proc = boot_instance(
                            inst, runner, src, boot_timeout, vm, log_fh, tolerate_config_errors=tolerate
                        )
                        errs = vm.get("config_errors", [])
                        qmp = Qmp(inst.qmp_sock, timeout=10)
                        attach_gpu_capture(qmp, inst, guest)
                    else:
                        for item in variant.get("pre_push", []):  # for example reset a log of the guest
                            guest_run_item(item, inst, guest, log_fh)
                        try:
                            for k, v in push_source(inst, guest, src, log_fh).items():
                                vm["timings_ms"][k] = vm["timings_ms"].get(k, 0) + v
                            errs = hypr_config_errors(guest, log_fh)
                        except ConfigErrors as exc:
                            if not tolerate:
                                raise
                            errs = exc.errors
                            for k, v in exc.timings.items():
                                vm["timings_ms"][k] = vm["timings_ms"].get(k, 0) + v
                if expect:
                    joined = "\n".join(real_errors(errs))
                    want = expect.get("contains", "") if isinstance(expect, dict) else ""
                    if not joined or want not in joined:
                        raise LoudFailure(
                            f"variant {label}: expected configerrors containing {want!r}, got {errs!r}", EXIT_ASSERT
                        )
                    vm["expected_failures"].append({"variant": label, "exit_code": EXIT_CONFIG, "errors": errs})
                    log_line(log_fh, f"EXPECTED config failure ok in {label}: {joined[:200]}")
                else:
                    vm["config_errors"] = errs
                log_line(log_fh, f"PHASE {label}: {len(variant['steps'])} steps")
                assert qmp is not None
                screenshots.extend(
                    run_actions(
                        inst.out_dir / label,
                        variant["steps"],
                        inst,
                        guest,
                        qmp,
                        log_fh,
                        vm["steps"],
                        vm,
                        variables=spec.get("vars"),
                    )
                )
            pull_logs(inst, guest, vm, log_fh, tag="final")
            log_line(log_fh, "RESULT: OK")
        except LoudFailure as exc:
            code, err, step_name = exc.code, str(exc), exc.step
            log_line(log_fh, f"FATAL: {exc}")
            try:
                if inst.qemu_alive():
                    pull_logs(inst, inst.guest(), vm, log_fh, tag="fatal")
            except LoudFailure as lexc:
                log_line(log_fh, f"FATAL(logs): {lexc}")
        except Exception as exc:
            code, err = EXIT_INTERNAL, f"{type(exc).__name__}: {exc}"
            log_line(log_fh, f"FATAL(unexpected): {exc}\n{traceback.format_exc()}")
        finally:
            if qmp is not None:
                qmp.close()  # QEMU serves one QMP client: the quit of teardown would hang otherwise
            try:
                teardown_instance(inst, proc, log_fh, keep=False)
            except LoudFailure as exc:
                log_line(log_fh, f"FATAL(teardown): {exc}")
                if code == EXIT_OK:
                    code, err = exc.code, str(exc)
    return InstanceResult(
        inst.index, inst.name, code == EXIT_OK, code, err, step_name, screenshots, inst.out_dir, inst.log_path, vm
    )


def run_cycle(
    inst: Instance,
    runner: Path,
    sources: list[Source],
    actions: list[dict[str, Any]],
    boot_timeout: float,
    keep: bool,
    vm: dict[str, Any],
) -> InstanceResult:
    """The full life of one VM in `run`: boot, then for each config push and run the actions, then teardown."""
    screenshots: list[Path] = []
    proc: subprocess.Popen[bytes] | None = None
    code, err, step_name = EXIT_OK, None, None
    with open(inst.log_path, "a") as log_fh:
        log_line(log_fh, f"=== instance {inst.name} (idx {inst.index}) ===")
        try:
            guest = inst.guest()
            proc = boot_instance(inst, runner, sources[0], boot_timeout, vm, log_fh)
            qmp = Qmp(inst.qmp_sock, timeout=10)
            attach_gpu_capture(qmp, inst, guest)
            try:
                for ci, src in enumerate(sources):
                    label = f"cfg{ci:02d}-{Path(src.label).stem[:40]}"
                    if ci > 0:
                        log_line(log_fh, f"RELOAD: switching to config {label!r}")
                        for k, v in push_source(inst, guest, src, log_fh).items():
                            vm["timings_ms"][k] = vm["timings_ms"].get(k, 0) + v
                    log_line(log_fh, f"PHASE {label}: running {len(actions)} actions")
                    screenshots.extend(
                        run_actions(inst.out_dir / label, actions, inst, guest, qmp, log_fh, vm["steps"], vm)
                    )
            finally:
                qmp.close()
            log_line(log_fh, "RESULT: OK")
        except LoudFailure as exc:
            code, err, step_name = exc.code, str(exc), exc.step
            log_line(log_fh, f"FATAL: {exc}")
        except Exception as exc:
            code, err = EXIT_INTERNAL, f"{type(exc).__name__}: {exc}"
            log_line(log_fh, f"FATAL(unexpected): {exc}\n{traceback.format_exc()}")
        finally:
            try:
                teardown_instance(inst, proc, log_fh, keep=keep)
            except LoudFailure as exc:
                log_line(log_fh, f"FATAL(teardown): {exc}")
                if code == EXIT_OK:
                    code, err = exc.code, str(exc)
    return InstanceResult(
        inst.index, inst.name, code == EXIT_OK, code, err, step_name, screenshots, inst.out_dir, inst.log_path, vm
    )

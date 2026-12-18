"""Actions: scripted steps (dispatch, run, keys, wait, assert, screenshot) that run on a warm VM."""

from __future__ import annotations

import json
import re
import shlex
import time
from pathlib import Path
from typing import Any

from .asserts import (
    ACTION_MARK,
    ACTIVE_QMP,
    DEFERRED_KINDS,
    _layer_namespaces,
    assert_kinds,
    eval_baseline,
    layer_matches,
    run_asserts,
)
from .common import (
    EXIT_ASSERT,
    EXIT_BLANK,
    EXIT_CONFIG,
    EXIT_CRASH,
    EXIT_READY,
    EXIT_SETUP,
    EXIT_VM,
    LoudFailure,
    log_line,
    ms_since,
)
from .imgdiff import StableVisible, assert_nonblank, ppm_region_rows, ppm_size, resolve_region, rows_diff_pct
from .keys import run_input
from .pointer import run_pointer, screen_of, validate_pointer
from .push import ConfigErrors, hypr_config_errors, real_errors, restart_hyprland
from .scenario import PHASE_DIRS, SPEC_VARS, run_scenario_step, validate_step
from .vm import Guest, Instance, Qmp, check_dispatch_output, guest_env_prefix, probe_crash, pull_logs


def default_actions() -> list[dict[str, Any]]:
    """The built-in demo sequence. Apps start through `run` (a detached guest command).
    Only the focus changes are dispatches, written in Lua."""

    def bg(cmd: str) -> dict[str, Any]:
        return {"cmd": cmd, "background": True}

    focus_left = 'hl.dsp.focus({ direction = "left" })'
    workspace2 = "hl.dsp.focus({ workspace = 2 })"
    return [
        {
            "name": "01-tiled",
            "run": [
                bg("kitty sh /mnt/host/demo.sh 1"),
                bg("kitty sh /mnt/host/demo.sh 2"),
                bg("kitty sh /mnt/host/demo.sh 3"),
            ],
            "wait": {"clients": {"class": "kitty", "count": 3, "titled": True}, "timeout_s": 40},
            "render_ms": 2500,
        },
        {"name": "02-focus", "dispatch": focus_left, "wait": {"activewindow_changed": True}},
        {"name": "03-workspace2", "dispatch": workspace2, "render_ms": 700},
        {
            "name": "04-workspace2-terminal",
            "run": [bg("kitty sh /mnt/host/demo.sh 4")],
            "wait": {"clients": {"class": "kitty", "count": 1, "workspace": 2, "titled": True}},
            "render_ms": 1500,
        },
    ]


def validate_actions(actions: list[dict[str, Any]], where: str = "actions") -> None:
    """Static check of an action list (assert kinds, repeat shape) before any VM is booted."""
    for i, act in enumerate(actions):
        for a in act.get("assert", []):
            if a.get("kind") not in assert_kinds():
                raise LoudFailure(f"{where}[{i}]: unknown assertion kind {a.get('kind')!r}")
            if a.get("kind") in DEFERRED_KINDS and not act.get("shot", True):
                raise LoudFailure(f"{where}[{i}]: {a['kind']} assertion needs shot enabled")
        if "visible" in act:
            v = act["visible"]
            if not isinstance(v, dict) or not isinstance(v.get("layer"), str):
                raise LoudFailure(f"{where}[{i}]: visible needs an object with a `layer` regex")
            if act.get("shot", True) is False:
                raise LoudFailure(f"{where}[{i}]: visible needs shot enabled")
            bad = sorted(set(v) - set(VISIBLE_DEFAULTS) - {"layer", "inset", "nth"})
            if bad:
                raise LoudFailure(f"{where}[{i}]: unknown visible keys {bad}")
            try:
                re.compile(v["layer"])
            except re.error as exc:
                raise LoudFailure(f"{where}[{i}]: visible.layer is not a regex: {exc}") from exc
        if act.get("wait"):
            validate_wait(act["wait"], f"{where}[{i}].wait")
        if "scenario" in act:
            validate_step(act, f"{where}[{i}]")
        elif {"function", "vars"} & act.keys():
            raise LoudFailure(f"{where}[{i}]: `function` and `vars` need a `scenario` key")
        if "pointer" in act:
            validate_pointer(act["pointer"], f"{where}[{i}].pointer")
        if "repeat" in act:
            if not isinstance(act["repeat"], int) or act["repeat"] < 1 or not isinstance(act.get("do"), list):
                raise LoudFailure(f"{where}[{i}]: repeat needs an integer >= 1 and a `do` list")
            validate_actions(act["do"], f"{where}[{i}].do")


WAIT_KINDS = ("clients", "layer", "client", "activewindow_changed", "active", "hypr_ready", "cmd")
WAIT_OPTIONS = {"layer": {"exclude", "absent"}, "client": {"absent"}, "cmd": {"stdout_contains"}}  # keys next to a kind
CLIENTS_KEYS = {"class", "count", "workspace", "titled", "exact"}
ACTIVE_KEYS = {"floating", "workspace", "class", "x", "y", "w", "h"}


def _is_number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _validate_wait_condition(c: Any, where: str) -> None:
    """Check one condition of a `wait`: the kinds, their value types, and the option keys. Raise LoudFailure."""
    if not isinstance(c, dict):
        raise LoudFailure(
            f'{where}: a wait condition must be an object, for example {{"clients": {{"class": "kitty"}}}}'
        )
    kinds = [k for k in WAIT_KINDS if k in c]
    if not kinds:
        raise LoudFailure(f"{where}: no wait kind in {sorted(c)}; use one of {', '.join(WAIT_KINDS)}")
    allowed = {*WAIT_KINDS, "timeout_s", *(k for kind in kinds for k in WAIT_OPTIONS.get(kind, ()))}
    bad = sorted(set(c) - allowed)
    if bad:
        raise LoudFailure(f"{where}: unknown key(s) {bad} for the wait kind(s) {kinds}")
    if "timeout_s" in c and not (_is_number(c["timeout_s"]) and c["timeout_s"] > 0):
        raise LoudFailure(f"{where}: timeout_s must be a positive number, got {c['timeout_s']!r}")
    if "clients" in c:
        cl = c["clients"]
        if not isinstance(cl, dict) or not isinstance(cl.get("class"), str):
            raise LoudFailure(
                f"{where}: clients must be an object with a `class` string, "
                f'for example {{"class": "kitty", "count": 2}}, got {cl!r}'
            )
        bad = sorted(set(cl) - CLIENTS_KEYS)
        if bad:
            raise LoudFailure(f"{where}: unknown clients key(s) {bad}; use {sorted(CLIENTS_KEYS)}")
        for key in ("count", "workspace"):
            if key in cl and not (isinstance(cl[key], int) and not isinstance(cl[key], bool) and cl[key] >= 0):
                raise LoudFailure(f"{where}: clients.{key} must be a whole number >= 0, got {cl[key]!r}")
        for key in ("titled", "exact"):
            if key in cl and not isinstance(cl[key], bool):
                raise LoudFailure(f"{where}: clients.{key} must be true or false, got {cl[key]!r}")
    for key in ("layer", "client"):
        if key in c and not isinstance(c[key], str):
            raise LoudFailure(f"{where}: {key} must be a string, got {c[key]!r}")
    if "exclude" in c and not isinstance(c["exclude"], str):
        raise LoudFailure(f"{where}: exclude must be a string, got {c['exclude']!r}")
    for key in ("absent", "activewindow_changed", "hypr_ready"):
        if key in c and not isinstance(c[key], bool):
            raise LoudFailure(f"{where}: {key} must be true or false, got {c[key]!r}")
    if "active" in c:
        want = c["active"]
        if not isinstance(want, dict) or not want:
            raise LoudFailure(f'{where}: active must be a non-empty object, for example {{"floating": true}}')
        for k, v in want.items():
            base = k[:-4] if k.endswith(("_min", "_max")) else k
            if base not in ACTIVE_KEYS:
                raise LoudFailure(
                    f"{where}: unknown active key {k!r}; use {sorted(ACTIVE_KEYS)} (x, y, w, h take _min and _max)"
                )
            if k != base and (base not in ("x", "y", "w", "h") or not _is_number(v)):
                raise LoudFailure(f"{where}: active.{k} must be a number and only x, y, w, h take _min and _max")
    if "cmd" in c and not (isinstance(c["cmd"], str) and c["cmd"].strip()):
        raise LoudFailure(f"{where}: cmd must be a non-empty string, got {c['cmd']!r}")
    if "stdout_contains" in c and not isinstance(c["stdout_contains"], str):
        raise LoudFailure(f"{where}: stdout_contains must be a string, got {c['stdout_contains']!r}")


def validate_wait(wait: Any, where: str) -> None:
    """Static check of the `wait` key of an action: one condition, or a list of them."""
    conds = wait if isinstance(wait, list) else [wait]
    for j, c in enumerate(conds):
        _validate_wait_condition(c, where if not isinstance(wait, list) else f"{where}[{j}]")


# --------------------------------------------------------------------------- #
# Hyprland readiness + actions
# --------------------------------------------------------------------------- #


def load_actions(path: str | None) -> list[dict[str, Any]]:
    """Read an action list from a file. Without a file, return the default actions."""
    if not path:
        return default_actions()
    p = Path(path)
    if not p.is_file():
        raise LoudFailure(f"--actions file not found: {p}")
    text = p.read_text()
    try:
        if p.suffix == ".py":
            ns: dict[str, Any] = {}
            exec(compile(text, str(p), "exec"), ns)  # noqa: S102
            actions = ns.get("ACTIONS")
        else:
            actions = json.loads(text)
    except (SyntaxError, ValueError) as exc:
        raise LoudFailure(f"cannot parse actions file {p}: {exc}") from exc
    if not isinstance(actions, list) or not actions or not all(isinstance(a, dict) for a in actions):
        raise LoudFailure(f"actions in {p} must be a non-empty list of dicts")
    validate_actions(actions)
    return actions


def _needs(conds: list[dict[str, Any]]) -> list[str]:
    need: list[str] = []
    for c in conds:
        if "clients" in c or "client" in c:
            need.append("clients")
        if "layer" in c:
            need.append("layers")
        if c.get("activewindow_changed") or "active" in c:
            need.append("activewindow")
        if c.get("hypr_ready"):
            need.append("monitors")
    return sorted(set(need))


def check_condition(cond: dict[str, Any], st: dict[str, Any], before_active: str) -> tuple[bool, str]:
    """Evaluate one readiness condition against a queried hyprland state."""
    parts: list[str] = []
    ok = True
    if "clients" in cond:
        c = cond["clients"]
        n = sum(
            1
            for cl in st["clients"]
            if str(cl.get("class", "")).lower() == c["class"].lower()
            and ("workspace" not in c or cl.get("workspace", {}).get("id") == c["workspace"])
            and cl.get("mapped", True)
            and (not c.get("titled") or cl.get("title") != cl.get("initialTitle"))
        )
        want = c.get("count", 1)
        good = (n == want) if c.get("exact") else (n >= want)
        parts.append(f"clients[{c['class']}]={n} want{'==' if c.get('exact') else '>='}{want}")
        ok = ok and good
    if "layer" in cond:
        ns = layer_matches(_layer_namespaces(st["layers"]), cond["layer"], cond.get("exclude"))
        good = (not ns) if cond.get("absent") else bool(ns)
        parts.append(f"layer[{cond['layer']}] present={bool(ns)} absent_wanted={bool(cond.get('absent'))}")
        ok = ok and good
    if "client" in cond:
        cls = [cl for cl in st["clients"] if cond["client"].lower() in str(cl.get("class", "")).lower()]
        good = (not cls) if cond.get("absent") else bool(cls)
        parts.append(f"client[{cond['client']}] present={bool(cls)}")
        ok = ok and good
    if cond.get("activewindow_changed"):
        cur = st["activewindow"].get("address", "")
        parts.append(f"active {before_active!r}->{cur!r}")
        ok = ok and bool(cur) and cur != before_active
    if "active" in cond:
        # {"active": {"floating": true, "workspace": 2, "class": "kitty", "x_min": 100}}: `hyprctl activewindow -j`
        want, aw = cond["active"], st["activewindow"]
        got = {
            "floating": aw.get("floating"),
            "workspace": (aw.get("workspace") or {}).get("id"),
            "class": aw.get("class"),
            "x": (aw.get("at") or [None, None])[0],
            "y": (aw.get("at") or [None, None])[1],
            "w": (aw.get("size") or [None, None])[0],
            "h": (aw.get("size") or [None, None])[1],
        }
        bad = []
        for k, v in want.items():
            if k.endswith("_min") or k.endswith("_max"):
                base = k[:-4]
                val = got.get(base)
                if val is None or (val < v if k.endswith("_min") else val > v):
                    bad.append(f"{base}={val} !{'>=' if k.endswith('_min') else '<='}{v}")
            elif got.get(k) != v:
                bad.append(f"{k}={got.get(k)!r} != {v!r}")
        parts.append(f"active {got} " + ("ok" if not bad else "want " + ", ".join(bad)))
        ok = ok and not bad
    if cond.get("hypr_ready"):
        n = len(st.get("monitors") or [])
        parts.append(f"hypr_ready monitors={n}")
        ok = ok and n > 0
    if not parts:
        raise LoudFailure(f"unknown readiness condition keys: {sorted(cond)}")
    return ok, "; ".join(parts)


def wait_ready(wait: Any, name: str, guest: Guest, before_active: str, log_fh) -> None:
    """Poll until every condition holds. Hyprland-state conditions (clients/layer/client/
    activewindow_changed/hypr_ready) share one batched query per poll; {"cmd": "...",
    "stdout_contains"?: "..."} conditions pass when the guest command exits 0."""
    conds = wait if isinstance(wait, list) else [wait]
    if not all(isinstance(c, dict) for c in conds):
        raise LoudFailure(f"action {name!r}: wait must be a dict or list of dicts")
    timeout = max(float(c.get("timeout_s", 20)) for c in conds)
    hconds = [c for c in conds if "cmd" not in c]
    cconds = [c for c in conds if "cmd" in c]
    need = _needs(hconds)
    deadline = time.time() + timeout
    tolerant = any(c.get("hypr_ready") for c in hconds)  # compositor may still be coming up
    while True:
        results: list[tuple[bool, str]] = []
        if hconds:
            try:
                st = guest.query(need, log_fh)  # one ssh round trip for all queries
            except LoudFailure as exc:
                if not tolerant:
                    raise
                st = None
                results.append((False, f"compositor not answering: {str(exc)[:100]}"))
            if st is not None:
                results += [check_condition(c, st, before_active) for c in hconds]
        for c in cconds:
            p = guest.run_rc(f"{guest_env_prefix()} {c['cmd']}", timeout=20)
            ok = p.returncode == 0 and c.get("stdout_contains", "") in p.stdout
            results.append((ok, f"cmd[{c['cmd'][:50]}] rc={p.returncode}"))
        state = " | ".join(r[1] for r in results)
        if all(r[0] for r in results):
            log_line(log_fh, f"READY {name}: {state}")
            return
        if time.time() >= deadline:
            raise LoudFailure(f"action {name!r}: readiness not met within {timeout}s; last state: {state}", EXIT_READY)
        time.sleep(0.3)


def park_cursor_cmds(inst: Instance, w: int, h: int, *, park: bool = True) -> list[str]:
    """hyprctl --batch items that dismiss notices and park the cursor in the last pixel (logical coordinates).
    With `park=False` the batch only dismisses notices. A `pointer` action uses this: the pointer stays where it is."""
    if not park:
        return ["dismissnotify"]
    w, h = round(w / inst.scale), round(h / inst.scale)
    return ["dismissnotify", f"dispatch hl.dsp.cursor.move({{ x = {w - 1}, y = {h - 1} }})"]


def guest_run_item(item: Any, inst: Instance, guest: Guest, log_fh) -> None:
    """One entry of an action's `run` list: a shell string (foreground, must exit 0) or
    {"cmd": str, "background": bool}. Background commands are detached (setsid, no tty
    inheritance) and their output goes to ~/.local/state/hyprvm/bg.log."""
    spec = {"cmd": item} if isinstance(item, str) else dict(item)
    cmd = spec["cmd"]
    env = guest_env_prefix()
    if spec.get("background"):
        remote = (
            f'{env} mkdir -p "$HOME/.local/state/hyprvm"; '
            f'setsid sh -c {shlex.quote(cmd)} >>"$HOME/.local/state/hyprvm/bg.log" 2>&1 </dev/null & '
            f"echo started"
        )
        p = guest.run_rc(remote, timeout=20)
    else:
        p = guest.run_rc(f"{env} {cmd}", timeout=float(spec.get("timeout_s", 60)))
    log_line(log_fh, f"RUN{' (bg)' if spec.get('background') else ''}: {cmd[:160]} -> rc={p.returncode}")
    if p.returncode != 0:
        raise LoudFailure(
            f"guest command failed rc={p.returncode}: {cmd[:120]}\n{(p.stderr or p.stdout).strip()[:300]}", EXIT_SETUP
        )


def detach_client(spec: Any, guest: Guest, log_fh) -> None:
    """Kill the kitty window that hosts a pty client (the program inside may survive)."""
    cls = spec["class"] if isinstance(spec, dict) else str(spec)
    guest.run_rc(f"pkill -TERM -f '[k]itty --class {re.escape(cls)}( |$)'", timeout=10)  # rc 1 = none running
    deadline = time.time() + 15
    while time.time() < deadline:
        cl = guest.query(["clients"], log_fh)["clients"]
        if not any(str(c.get("class", "")) == cls for c in cl):
            return
        time.sleep(0.3)
    raise LoudFailure(f"client window of class {cls!r} did not go away after kill", EXIT_READY)


def exec_action(
    action: dict[str, Any],
    name: str,
    inst: Instance,
    guest: Guest,
    log_fh,
    step: dict[str, Any],
    iteration: int | None = None,
) -> None:
    """Everything an action does except the screenshot: reload, dispatch, run, detach,
    wait, sleep, repeat/do, assert. Failures raise LoudFailure with the proper code."""
    dispatch = action.get("dispatch")
    wait = action.get("wait")
    log_line(
        log_fh,
        f"ACTION {name}: " + ", ".join(f"{k}={action[k]!r}"[:120] for k in action if k not in ("name", "assert", "do")),
    )
    t0 = time.monotonic()
    before_active = ""
    if wait:
        conds = wait if isinstance(wait, list) else [wait]
        if any(isinstance(c, dict) and c.get("activewindow_changed") for c in conds):
            before_active = guest.query(["activewindow"], log_fh)["activewindow"].get("address", "")
    if action.get("reload"):
        check_dispatch_output(guest.hyprctl("reload", log_fh), "reload")
        time.sleep(0.5)
        errs = hypr_config_errors(guest, log_fh)
        step["configerrors"] = errs
        if real_errors(errs) and not action.get("expect_config_errors"):
            raise ConfigErrors(errs, {})
    if action.get("restart_hyprland"):
        restart_hyprland(inst, guest, log_fh)
    if dispatch:
        items = [d.strip() for d in (dispatch if isinstance(dispatch, list) else [dispatch])]
        items = [d[len("dispatch ") :] if d.startswith("dispatch ") else d for d in items]
        if any(";" in d for d in items):  # ';' separates --batch commands
            for d in items:
                check_dispatch_output(guest.hyprctl(f"dispatch {shlex.quote(d)}", log_fh), d)
        else:
            check_dispatch_output(guest.hyprctl_batch([f"dispatch {d}" for d in items], log_fh), " ; ".join(items))
    ACTION_MARK[inst.name] = time.monotonic()
    for item in action["run"] if isinstance(action.get("run"), list) else [action["run"]] if action.get("run") else []:
        guest_run_item(item, inst, guest, log_fh)
    if action.get("detach_client"):
        detach_client(action["detach_client"], guest, log_fh)
    if action.get("send_key"):
        spec = action["send_key"]
        if not isinstance(spec, dict) or not isinstance(spec.get("keys"), list) or not spec["keys"]:
            raise LoudFailure(f"{name}: send_key requires a non-empty keys list", EXIT_SETUP)
        qmp = ACTIVE_QMP.get(inst.name)
        if qmp is None:
            raise LoudFailure(f"{name}: QMP is not connected for this VM", EXIT_VM)
        qmp.send_key(spec["keys"], int(spec.get("hold_ms", 100)))
    if action.get("input"):
        qmp = ACTIVE_QMP.get(inst.name)
        if qmp is None:
            raise LoudFailure(f"{name}: QMP is not connected for this VM", EXIT_VM)
        run_input(action["input"], qmp, name, log_fh)
    if action.get("pointer"):
        qmp = ACTIVE_QMP.get(inst.name)
        if qmp is None:
            raise LoudFailure(f"{name}: QMP is not connected for this VM", EXIT_VM)
        run_pointer(action["pointer"], qmp, screen_of(inst, guest, log_fh), name, log_fh)
    step["timings_ms"]["dispatch"] = step["timings_ms"].get("dispatch", 0) + ms_since(t0)

    t1 = time.monotonic()
    if action.get("sleep_ms"):
        time.sleep(action["sleep_ms"] / 1000.0)
    if wait:
        wait_ready(wait, name, guest, before_active, log_fh)
        time.sleep(action.get("render_ms", 700) / 1000.0)
    elif dispatch or "settle_ms" in action:
        time.sleep(action.get("settle_ms", 800) / 1000.0)
    step["timings_ms"]["ready"] = step["timings_ms"].get("ready", 0) + ms_since(t1)

    if "repeat" in action:
        for i in range(1, action["repeat"] + 1):
            for j, sub in enumerate(action["do"]):
                exec_action(sub, f"{name}[{i}.{j}]", inst, guest, log_fh, step, iteration=i)
    if action.get("scenario"):
        qmp = ACTIVE_QMP.get(inst.name)
        if qmp is None:
            raise LoudFailure(f"{name}: QMP is not connected for this VM", EXIT_VM)
        run_scenario_step(action, name, inst, guest, qmp, PHASE_DIRS.get(inst.name, inst.out_dir), log_fh, step)
    if action.get("assert"):
        recs = run_asserts(action["assert"], inst, guest, log_fh, iteration)
        step.setdefault("assertions", []).extend(recs)
        failed = [r for r in recs if not r["ok"]]
        if failed:
            raise LoudFailure(
                f"action {name!r}: {len(failed)} assertion(s) failed: "
                + "; ".join(f"{r['expr']} -> {str(r['actual'])[:160]}" for r in failed),
                EXIT_ASSERT,
            )


# --------------------------------------------------------------------------- #
# Visible-frame gate: a panel shot is only taken once the panel is actually drawn
# --------------------------------------------------------------------------- #


VISIBLE_DEFAULTS = {
    "min_pct": 1.0,
    "stable_pct": 0.05,
    "stable_ms": 800,
    "timeout_s": 20,
    "threshold": 16,
    "attempts": 3,
    "confirm_pct": None,
}


def _visible_cfg(spec: dict[str, Any]) -> dict[str, Any]:
    cfg = {**VISIBLE_DEFAULTS, **spec}
    if "layer" not in cfg:
        raise LoudFailure("visible: needs a `layer` namespace regex", EXIT_SETUP)
    return cfg


def _ppm_dump(qmp: Qmp, path: Path) -> Path:
    ans = qmp.command("screendump", filename=str(path), format="ppm")
    if "error" in ans:
        raise LoudFailure(f"QMP screendump failed: {ans}", EXIT_VM)
    return path


def _visible_region(cfg: dict[str, Any], guest: Guest, frame: Path, log_fh) -> tuple[int, int, int, int] | None:
    hypr = guest.query(["monitors", "layers"], log_fh)
    iw, ih = ppm_size(frame)
    rect, _info = resolve_region({k: cfg[k] for k in ("layer", "inset", "nth") if k in cfg}, hypr, iw, ih)
    return rect


def wait_visible(spec: dict[str, Any], base: Path, name: str, guest: Guest, qmp: Qmp, phase_dir: Path, log_fh) -> Path:
    """Poll frames until the layer region differs from `base` and has stopped changing; returns that frame (PPM).
    Raises LoudFailure(EXIT_BLANK) on timeout, keeping the last frame as <name>.notvisible.ppm."""
    cfg = _visible_cfg(spec)
    tracker = StableVisible(cfg["min_pct"], cfg["stable_pct"], cfg["stable_ms"])
    t0 = time.monotonic()
    prev: Path | None = None
    last = "no frame"
    n = 0
    while True:
        cur = _ppm_dump(qmp, phase_dir / f"{name}.visible{n % 2}.ppm")
        rect = _visible_region(cfg, guest, cur, log_fh)
        t = (time.monotonic() - t0) * 1000
        if rect is None:
            last = "layer not mapped"
            tracker.feed(t, 0.0, None)
        else:
            vb = rows_diff_pct(ppm_region_rows(base, rect), ppm_region_rows(cur, rect), cfg["threshold"])
            vp = (
                rows_diff_pct(ppm_region_rows(prev, rect), ppm_region_rows(cur, rect), cfg["threshold"])
                if prev
                else None
            )
            last = (
                f"rect={rect} vs_base={vb:.2f}% (min {cfg['min_pct']}) "
                f"vs_prev={'-' if vp is None else f'{vp:.3f}%'} (max {cfg['stable_pct']})"
            )
            log_line(log_fh, f"  VISIBLE {name} t={t:.0f}ms {last}")
            if tracker.feed(t, vb, vp):
                log_line(log_fh, f"VISIBLE {name}: drawn and stable after {t:.0f}ms")
                return cur
        if t > cfg["timeout_s"] * 1000:
            keep = phase_dir / f"{name}.notvisible.ppm"
            cur.replace(keep)
            raise LoudFailure(
                f"action {name!r}: panel never became visible (layer {cfg['layer']!r}) within "
                f"{cfg['timeout_s']}s; last: {last}; frame kept at {keep}",
                EXIT_BLANK,
            )
        prev = cur
        n += 1  # two alternating files, so `prev` survives the next dump


def confirm_visible(
    spec: dict[str, Any], base: Path, name: str, guest: Guest, qmp: Qmp, phase_dir: Path, verified: Path, log_fh
) -> str | None:
    """After the PNG shot: one more frame must still show the panel (differs from `base`) and equal the verified frame.
    Returns None when fine, else why not (the caller re-shoots)."""
    cfg = _visible_cfg(spec)
    post = _ppm_dump(qmp, phase_dir / f"{name}.post.ppm")
    rect = _visible_region(cfg, guest, post, log_fh)
    if rect is None:
        return "layer gone after the shot"
    vb = rows_diff_pct(ppm_region_rows(base, rect), ppm_region_rows(post, rect), cfg["threshold"])
    vp = rows_diff_pct(ppm_region_rows(verified, rect), ppm_region_rows(post, rect), cfg["threshold"])
    log_line(log_fh, f"  VISIBLE-CONFIRM {name}: vs_base={vb:.2f}% vs_verified={vp:.3f}%")
    if vb < cfg["min_pct"]:
        return f"frame after the shot is blank in {rect}: {vb:.2f}% differs from before-open (min {cfg['min_pct']})"
    limit = (
        cfg["confirm_pct"] if cfg["confirm_pct"] is not None else cfg["stable_pct"]
    )  # a re-posted toast restarts its animation
    if vp > limit:
        return f"panel changed during the shot: {vp:.3f}% of {rect} differs from the verified frame (max {limit})"
    return None


def run_actions(
    phase_dir: Path,
    actions: list[dict[str, Any]],
    inst: Instance,
    guest: Guest,
    qmp: Qmp,
    log_fh,
    steps: list[dict[str, Any]],
    vm: dict[str, Any] | None = None,
    logs_each: bool = True,
    variables: dict[str, Any] | None = None,
) -> list[Path]:
    """Run the action sequence; each action appends a step record to `steps`
    (status/timings/shot/assertions/error) as it goes, so a failure leaves a partial record.
    After the work and before the screenshot: crash check, guest logs, then assertions have
    already run inside exec_action (assertions precede the shot so a failed assertion still
    leaves a failure screenshot). Guest logs are pulled after every step and on failure.
    `variables` are the `vars` of the gate spec. A scenario step gets them in `g.vars`, under its own `vars`."""
    phase_dir.mkdir(parents=True, exist_ok=True)
    SPEC_VARS[inst.name] = dict(variables or {})
    shots: list[Path] = []
    ACTIVE_QMP[inst.name] = qmp
    PHASE_DIRS[inst.name] = phase_dir
    w, h = (int(v) for v in inst.resolution.split("x"))
    for idx, action in enumerate(actions, start=1):
        name = str(action.get("name", f"{idx:02d}-action"))
        step: dict[str, Any] = {"name": name, "status": "running", "timings_ms": {}, "shot": None, "error": None}
        steps.append(step)
        try:
            vis_base: Path | None = None
            if action.get("visible") and action.get("shot", True):  # the frame before anything opens
                vis_base = _ppm_dump(qmp, phase_dir / f"{name}.baseline.ppm")
            try:
                exec_action(action, name, inst, guest, log_fh, step)
            except LoudFailure as exc:
                # A failed assertion or scenario check can follow a crash. Probe for it too.
                # A crash code needs no probe. A config error does not come from a crash.
                if exc.code not in (EXIT_CRASH, EXIT_CONFIG):
                    dead = probe_crash(inst, guest, log_fh)
                    if dead:
                        log_line(log_fh, f"CRASH during {name!r}: {dead}")
                        raise LoudFailure(
                            f"compositor crash during {name!r}: {dead} (original: {str(exc).splitlines()[0][:160]})",
                            EXIT_CRASH,
                        ) from exc
                raise
            dead = probe_crash(inst, guest, log_fh)
            if dead:
                raise LoudFailure(f"compositor crash after {name!r}: {dead}", EXIT_CRASH)

            if action.get("shot", True):
                t2 = time.monotonic()
                check_dispatch_output(
                    guest.hyprctl_batch(park_cursor_cmds(inst, w, h, park=not action.get("pointer")), log_fh),
                    "dismissnotify/movecursor",
                )
                time.sleep(action.get("cursor_ms", 400) / 1000.0)
                shot = phase_dir / f"{name}.png"
                vspec = action.get("visible")
                tries = _visible_cfg(vspec)["attempts"] if vspec else 1
                for attempt in range(1, tries + 1):
                    verified = (
                        wait_visible(vspec, vis_base, name, guest, qmp, phase_dir, log_fh)
                        if vspec and vis_base is not None
                        else None
                    )
                    qmp.screendump(shot)
                    for _ in range(10):  # file is complete when the command returns; re-poll briefly anyway
                        if shot.exists() and shot.stat().st_size > 0:
                            break
                        time.sleep(0.1)
                    if not vspec or vis_base is None or verified is None:
                        break
                    why = confirm_visible(vspec, vis_base, name, guest, qmp, phase_dir, verified, log_fh)
                    if why is None:
                        step["visible"] = {"attempts": attempt}
                        break
                    log_line(log_fh, f"VISIBLE {name}: attempt {attempt}/{tries} rejected: {why}")
                    if attempt == tries:
                        raise LoudFailure(
                            f"action {name!r}: shot not trustworthy after {tries} attempts: {why}", EXIT_BLANK
                        )
                sw, sh, colors = assert_nonblank(shot, log_fh)
                step["timings_ms"]["shot"] = ms_since(t2)
                step["shot"] = {"path": str(shot), "w": sw, "h": sh, "distinct_colors": colors, "nonblank": True}
                shots.append(shot)
                deferred = [x for x in action.get("assert", []) if x.get("kind") in DEFERRED_KINDS]
                bad = []
                for x in deferred:
                    ok, actual = eval_baseline(x, shot, log_fh)
                    step.setdefault("assertions", []).append(
                        {"expr": json.dumps(x, sort_keys=True), "ok": ok, "actual": actual}
                    )
                    if not ok:
                        bad.append(f"{x.get('scene')}: {actual}")
                if bad:
                    raise LoudFailure(f"action {name!r}: baseline mismatch: " + "; ".join(bad)[:500], EXIT_ASSERT)
            if logs_each:
                pull_logs(inst, guest, vm, log_fh, tag=name)
            step["status"] = "ok"
        except LoudFailure as exc:
            step["status"] = "failed"
            step["error"] = str(exc).splitlines()[0][:300]
            exc.step = name
            pull_logs(inst, guest, vm, log_fh, tag=f"{name}-FAILED")
            try:  # best-effort failure screenshot; the original failure is what gets reported
                qmp.screendump(phase_dir / f"{name}-FAILED.png")
            except (LoudFailure, OSError) as shot_exc:
                log_line(log_fh, f"FAILURE-SHOT: could not capture: {shot_exc}")
            raise
    return shots


# --------------------------------------------------------------------------- #
# VM launch
# --------------------------------------------------------------------------- #

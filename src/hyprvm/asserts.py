"""The assertion language of actions and gates: hyprctl state, files, commands, pixels, and baseline images."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .common import (
    EXIT_SETUP,
    EXIT_VM,
    MOUNT_POINT,
    LoudFailure,
    log_line,
)
from .imgdiff import (
    _hex_rgb,
    _hex_rgb_strict,
    image_diff,
    judge_pixel,
    ppm_region_mean,
    ppm_region_pixels,
    ppm_size,
    resolve_region,
)
from .push import hypr_config_errors, real_errors
from .vm import Guest, Instance, Qmp, guest_env_prefix


@dataclass
class AssertSettings:
    """Process-wide settings of the assertions. The CLI fills them before the first assertion runs."""

    baselines_dir: Path = Path("baselines")
    update_baselines: bool = False  # `gate --update-baselines`: write baselines instead of comparing
    plugin_kinds: dict[str, Callable[..., tuple[bool, Any, str | None]]] = field(default_factory=dict)
    assets_dir: Path = Path(".")


SETTINGS = AssertSettings()


@dataclass
class PluginContext:
    """What an assertion of a plugin gets next to its arguments and the guest."""

    assets_dir: Path
    env: str
    log_fh: Any


def load_plugin(path: Path | None) -> None:
    """Load assertion kinds from a Python file. The file defines ASSERTS = {kind: fn(a, guest, ctx)}.
    fn returns (ok, actual, warning). ctx has `assets_dir`, `env` (a guest shell prefix), and `log_fh`."""
    SETTINGS.plugin_kinds = {}
    if path is None:
        return
    if not path.is_file():
        raise LoudFailure(f"assertion plugin {path} not found")
    ns: dict[str, Any] = {"__file__": str(path), "__name__": "hyprvm_plugin"}
    exec(compile(path.read_text(), str(path), "exec"), ns)  # noqa: S102
    kinds = ns.get("ASSERTS")
    if not isinstance(kinds, dict):
        raise LoudFailure(f"assertion plugin {path} must define ASSERTS = {{kind: function}}")
    SETTINGS.plugin_kinds = kinds


def assert_kinds() -> set[str]:
    return {*ASSERT_KINDS, *SETTINGS.plugin_kinds}


ASSERT_KINDS = {
    "configerrors",
    "getoption",
    "layer",
    "no_client",
    "hypr_alive",
    "repl",
    "guest_file",
    "file_exists",
    "cmd",
    "any",
    "baseline",
    "pixel",
}
DEFERRED_KINDS = {"baseline"}  # evaluated after the step's screenshot exists
ACTIVE_QMP: dict[str, Qmp] = {}  # instance name -> its QMP connection (pixel assertions screendump live)
ACTION_MARK: dict[str, float] = {}  # instance name -> monotonic time the current action started its run items
PIXEL_LOCK = threading.Lock()
PIXEL_EXPECT: dict[tuple[str, str], tuple[int, ...]] = {}
PIXEL_CACHE: dict[
    str, float
] = {}  # instance name -> monotonic time of the last pixel screendump (shared within a poll round)
PIXEL_SAVED: dict[str, dict[str, tuple[int, ...]]] = {}  # instance name -> pixel `save_as` samples

# Lua helpers available to getoption `equals_lua`/`matches_lua` snippets (run by the GUEST's luajit with the
# pushed hypr dir on package.path, so `require("desk_palette")` reads the very data modules Hyprland loaded).
LUA_PRELUDE = r"""
package.path = "%(mount)s/hypr/?.lua;" .. package.path
local function argb(c) c = tostring(c):gsub("^#", ""):lower(); if #c == 6 then return "ff" .. c end
  if #c == 8 then return c:sub(7, 8) .. c:sub(1, 6) end return c end
local function gap(n) return "^" .. n .. "( " .. n .. " " .. n .. " " .. n .. ")?$" end
local function exact(x) return "^" .. tostring(x):gsub("%%p", "%%%%%%0") .. "$" end
"""


def guest_lua(guest: Guest, code: str, timeout: float = 20.0) -> tuple[int, str]:
    """Evaluate a Lua chunk body (`return <value>`) in the guest's luajit; returns (rc, stdout+stderr)."""
    script = (LUA_PRELUDE % {"mount": MOUNT_POINT}) + "\nio.write(tostring((function()\n" + code + "\nend)()))\n"
    p = guest.run_rc(f"{guest_env_prefix()} printf %s {shlex.quote(script)} | luajit -", timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()


def eval_baseline(a: dict[str, Any], shot: Path, log_fh) -> tuple[bool, Any]:
    """Compare a step's screenshot with scripts/desk-gates/baselines/<scene>.png (see image_diff)."""
    scene = a["scene"]
    base = SETTINGS.baselines_dir / f"{scene}.png"
    if SETTINGS.update_baselines:
        SETTINGS.baselines_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(shot, base)
        log_line(log_fh, f"BASELINE {scene}: updated from {shot}")
        return True, {"updated": str(base)}
    if not base.is_file():
        return False, f"no baseline {base} (run `gate --update-baselines` once the scene is stable)"
    d = image_diff(shot, base, int(a.get("threshold", 16)), shot.with_name(shot.stem + "-diff.png"))
    if d.get("size_mismatch"):
        return False, d
    ok = d["mean_abs_diff"] <= a.get("max_mean", 0.25) and d["pct_pixels_over"] <= a.get("max_pct", 0.2)
    d["limits"] = {"max_mean": a.get("max_mean", 0.25), "max_pct": a.get("max_pct", 0.2)}
    log_line(
        log_fh,
        f"BASELINE {scene}: mean={d['mean_abs_diff']} pct_over={d['pct_pixels_over']} -> {'ok' if ok else 'FAIL'}",
    )
    return ok, d


GUEST_JSON_LUA = r"""
local cjson = require("cjson")
local path = arg[1]:gsub("^~", os.getenv("HOME") or "~")
local fh = assert(io.open(path, "r"))
local v = cjson.decode(fh:read("*a")); fh:close()
for seg in arg[2]:gmatch("[^.]+") do
  assert(type(v) == "table", "not a table at " .. seg)
  local nv = v[seg]
  if nv == nil and tonumber(seg) then nv = v[tonumber(seg) + 1] end  -- JSON arrays are 0-based in the key path
  assert(nv ~= nil, "missing key " .. seg)
  v = nv
end
io.write(tostring(v))
"""


def guest_json_value(guest: Guest, file: str, key: str) -> tuple[int, str]:
    """Value at dotted `key` (numeric segments index arrays from 0) of a JSON file in the guest (`~` = guest $HOME)."""
    p = guest.run_rc(
        f"{guest_env_prefix()} printf %s {shlex.quote(GUEST_JSON_LUA)} | luajit - "
        f"{shlex.quote(file)} {shlex.quote(key)}",
        timeout=20,
    )
    return p.returncode, (p.stdout if p.returncode == 0 else p.stdout + p.stderr).strip()


def eval_pixel(a: dict[str, Any], inst: Instance, guest: Guest, log_fh) -> tuple[bool, Any, str | None]:
    """`pixel`: screendump now (QMP), colour of the region; compare with a colour within `tolerance` (default 10,
    per-channel max difference; `metric: "de76"` for delta E) and/or `differs_from` (a `save_as` name: distance must
    exceed tolerance). `save_as` stores the sample for later `differs_from`.
    Region: literal `x,y[,w,h]` (default 1x1), or `region_from` (live Hyprland geometry; see resolve_region).
    Colour: `equals`/`color` ("#rrggbb"), `expect_cmd` (guest command printing #rrggbb, cached per VM) or
    `color_from` {file, key} (dotted key into a guest JSON file, read on every evaluation).
    `mode`: mean (default: region channel mean), any (== `any: true`: some pixel matches), fraction (>= `min_fraction`
    of the pixels match; `max_fraction` bounds from above), dominant (the most common `bucket`-quantised colour matches;
    optional `min_share`). See judge_pixel."""
    qmp = ACTIVE_QMP.get(inst.name)
    if qmp is None:
        raise LoudFailure("pixel assertion without a live QMP connection", EXIT_SETUP)
    mode = a.get("mode") or ("any" if a.get("any") else "mean")
    need_box = mode != "mean"
    rf = a.get("region_from")
    hypr: dict[str, Any] | None = None
    if rf is not None:  # live geometry first, so the frame we grab below is at least as new as the geometry
        want_q = ["monitors", "clients" if "client" in rf else "layers"]
        hypr = guest.query(want_q, log_fh)
    shot = inst.sock_dir / "pixel-sample.ppm"
    with PIXEL_LOCK:  # one QMP client; a frame younger than 0.15s is shared between concurrent pixel assertions
        cached = PIXEL_CACHE.get(inst.name)
        if cached is None or time.monotonic() - cached > 0.15:
            shot = inst.sock_dir / "pixel-sample.ppm"
            ans = qmp.command("screendump", filename=str(shot), format="ppm")
            if "error" in ans:
                raise LoudFailure(f"QMP screendump failed: {ans}", EXIT_VM)
            PIXEL_CACHE[inst.name] = time.monotonic()
        region_info: Any = None
        if rf is not None:
            iw, ih = ppm_size(shot)
            rect, region_info = resolve_region(rf, hypr or {}, iw, ih)
            if rect is None:
                return False, region_info, None
            rx, ry, rw, rh = rect
        else:
            rx, ry, rw, rh = int(a["x"]), int(a["y"]), int(a.get("w", 1)), int(a.get("h", 1))
        got = ppm_region_mean(shot, rx, ry, rw, rh)
        box = ppm_region_pixels(shot, rx, ry, rw, rh) if need_box else None
    saved = PIXEL_SAVED.setdefault(inst.name, {})
    want = None
    if "equals" in a:
        want = _hex_rgb(a["equals"])
    elif "color" in a:
        want = _hex_rgb(a["color"])
    elif "color_from" in a:
        cf = a["color_from"]
        rc, txt = guest_json_value(guest, cf["file"], cf["key"])
        try:
            if rc != 0:
                raise ValueError(f"rc={rc}")
            want = _hex_rgb_strict(txt)
        except ValueError as exc:
            return False, f"color_from {cf} unreadable: {exc}: {txt[:200]!r}", None
    elif "expect_cmd" in a:
        key = (inst.name, a["expect_cmd"])
        want = PIXEL_EXPECT.get(key)  # expectations are constants: ask the guest once, so polling stays fast
        if want is None:
            p = guest.run_rc(f"{guest_env_prefix()} {a['expect_cmd']}", timeout=20)
            try:
                want = PIXEL_EXPECT[key] = _hex_rgb(p.stdout)
            except ValueError:
                return (
                    False,
                    f"expect_cmd rc={p.returncode} gave no colour: {(p.stdout + p.stderr).strip()[:200]!r}",
                    None,
                )
    ok, info = judge_pixel(a, got, box, want, saved)
    if isinstance(info, dict):
        info["rect"] = [rx, ry, rw, rh]
        if region_info:
            info["region_from"] = region_info
        return ok, info, None
    return False, info, None


def _opt_value(obj: dict[str, Any], field: str | None) -> Any:
    if field:
        return obj.get(field)
    for k in ("int", "float", "str", "css", "custom", "gradient", "data"):
        if k in obj:
            return obj[k]
    return None


def _as_text(v: Any) -> str:
    return v if isinstance(v, str) else json.dumps(v)


def _one_assert(a: dict[str, Any], inst: Instance, guest: Guest, log_fh) -> tuple[bool, Any, str | None]:
    """Evaluate one assertion -> (ok, actual, warn)."""
    kind = a.get("kind")
    env = guest_env_prefix()
    if kind == "configerrors":
        errs = hypr_config_errors(guest, log_fh)
        if "equals" in a:
            return errs == a["equals"], errs, None
        if a.get("nonempty"):
            joined = "\n".join(real_errors(errs))
            return bool(joined) and a.get("contains", "") in joined, errs, None
        raise LoudFailure(f"configerrors assertion needs equals or nonempty: {a}", EXIT_SETUP)
    if kind == "any":  # ok when at least one sub-assertion holds (e.g. configerrors OR a guard's logged error)
        recs = []
        for sub in a["of"]:
            ok1, actual1, _w = _one_assert(sub, inst, guest, log_fh)
            recs.append({"expr": json.dumps(sub, sort_keys=True)[:100], "ok": ok1, "actual": str(actual1)[:160]})
            if ok1:
                return True, recs, None
        return False, recs, None
    if kind == "pixel":
        return eval_pixel(a, inst, guest, log_fh)
    if kind == "baseline":
        raise LoudFailure("baseline assertions need a screenshot: the step must have shot enabled", EXIT_SETUP)
    if kind == "getoption":
        a = dict(a)
        for lk, tk in (("equals_lua", "equals"), ("matches_lua", "matches")):
            if lk in a:
                rc, lout = guest_lua(guest, a.pop(lk))
                if rc != 0 or not lout:
                    return False, f"lua expectation failed rc={rc}: {lout[:200]!r}", None
                a[tk] = lout
        out = guest.hyprctl(f"-j getoption {shlex.quote(a['option'])}", log_fh)
        try:
            obj = json.loads(out)
        except json.JSONDecodeError as exc:
            return False, f"non-JSON getoption output {out[:120]!r}: {exc}", None
        val = _opt_value(obj, a.get("field"))
        txt = None if val is None else _as_text(val)
        if "equals" in a:
            ok = val == a["equals"] or txt == _as_text(a["equals"])
        elif "matches" in a:
            ok = txt is not None and re.search(a["matches"], txt) is not None
        elif "not_matches" in a:
            ok = txt is not None and re.search(a["not_matches"], txt) is None
        elif "contains" in a:
            ok = txt is not None and a["contains"] in txt
        else:
            raise LoudFailure(f"getoption assertion needs a comparator: {a}", EXIT_SETUP)
        return ok, {"value": val, "raw": obj} if not ok else val, None
    if kind == "layer":
        ns = _layer_namespaces(guest.query(["layers"], log_fh)["layers"])
        hit = layer_matches(ns, a["namespace_contains"], a.get("namespace_excludes"))
        return bool(hit) == bool(a.get("present", True)), ns, None
    if kind == "no_client":
        cl = guest.query(["clients"], log_fh)["clients"]
        bad = [c.get("class") for c in cl if a["class_contains"].lower() in str(c.get("class", "")).lower()]
        return not bad, bad or [c.get("class") for c in cl], None
    if kind == "hypr_alive":
        p = guest.run_rc(env + " hyprctl version", timeout=10)
        return (p.returncode == 0) == bool(a.get("equals", True)), f"rc={p.returncode}", None
    if kind == "repl":
        p = guest.run_rc(f"{env} hyprctl repl {shlex.quote(a['expr'])}", timeout=15)
        txt = (p.stdout + p.stderr).strip()
        m = re.search(r"-?\d+(\.\d+)?", txt)
        if p.returncode != 0 or not m:
            ok, actual = False, f"rc={p.returncode} {txt[:160]!r}"
        elif "gte" in a:
            ok, actual = float(m.group()) >= a["gte"], txt[:160]
        elif "equals" in a:
            ok, actual = txt == str(a["equals"]) or float(m.group()) == a["equals"], txt[:160]
        else:
            ok, actual = True, txt[:160]
        warn = None
        if not ok and a.get("optional"):
            warn, ok = f"optional repl assertion not met: {actual}", True
        return ok, actual, warn
    if kind in ("guest_file", "file_exists"):
        path = a["path"]
        if kind == "file_exists":
            p = guest.run_rc(f'{env} test -e "{path}"', timeout=10)
            return p.returncode == 0, f"rc={p.returncode}", None
        p = guest.run_rc(f'{env} cat "{path}"', timeout=10)
        if p.returncode != 0:
            return False, f"cat rc={p.returncode}: {p.stderr.strip()[:120]}", None
        want = a.get("contains")
        ok = want is None or want in p.stdout
        if ok and "count_gte" in a:  # occurrences of `contains` (a line-oriented log: reload fired again)
            n = p.stdout.count(want or "")
            return n >= a["count_gte"], f"{n} occurrence(s); tail: {p.stdout[-200:]!r}", None
        return ok, p.stdout[-300:], None
    if kind == "cmd":
        p = guest.run_rc(f"{env} {a['run']}", timeout=float(a.get("timeout_s", 30)))
        out = p.stdout + p.stderr
        ok = p.returncode == a.get("rc", 0) and a.get("stdout_contains", "") in out
        return ok, {"rc": p.returncode, "out": out.strip()[:300]}, None
    if kind in SETTINGS.plugin_kinds:
        ctx = PluginContext(SETTINGS.assets_dir, env, log_fh)
        return SETTINGS.plugin_kinds[kind](a, guest, ctx)
    raise LoudFailure(f"unknown assertion kind {kind!r}", EXIT_SETUP)


def run_asserts(
    asserts: list[dict[str, Any]], inst: Instance, guest: Guest, log_fh, iteration: int | None = None
) -> list[dict[str, Any]]:
    """Evaluate every assertion (no short-circuit) and return the records."""
    recs: list[dict[str, Any]] = []
    for a in asserts:
        if a.get("kind") not in assert_kinds():
            raise LoudFailure(f"unknown assertion kind {a.get('kind')!r} in {a}", EXIT_SETUP)
    mark = ACTION_MARK.get(inst.name, time.monotonic())

    def finish(a, ok, actual, warn, attempts, extra=None):
        rec = {"expr": json.dumps(a, sort_keys=True), "ok": ok, "actual": actual}
        rec.update(extra or {})
        if attempts > 1:
            rec["attempts"] = attempts
        if warn:
            rec["warn"] = warn
        if iteration is not None:
            rec["iteration"] = iteration
        log_line(
            log_fh,
            f"ASSERT {'ok  ' if ok else 'FAIL'} {rec['expr'][:140]} -> {str(actual)[:140]}"
            + (f" [{rec['latency_ms']}ms]" if "latency_ms" in rec else ""),
        )
        return rec

    # Latency-budgeted assertions (`within_ms`) are polled by one thread each, from the action's first command, so
    # each records when it FIRST held (not when the assertions before it finished). Screendumps are serialised and
    # shared between pixel assertions (a frame younger than 0.15s is reused). Observation resolution is one
    # evaluation (~0.1-0.3s); `latency_ms` is the START of the first successful evaluation (an upper bound on
    # when it became true minus one poll).
    timed = [a for a in asserts if a.get("within_ms") is not None and a.get("kind") not in DEFERRED_KINDS]
    results: dict[int, dict[str, Any]] = {}
    if timed:

        def poll(a: dict[str, Any]) -> None:
            n, last, trace = 0, (False, "never evaluated", None), []
            deadline = mark + float(a["within_ms"]) / 1000.0 + 0.6  # grace: one more look after the budget
            try:
                while True:
                    t_try = time.monotonic()
                    last = _one_assert(a, inst, guest, log_fh)
                    n += 1
                    # observation timeline: [ms, colour | value] (pixels and getoption only)
                    seen = (
                        last[1].get("got")
                        if a.get("kind") == "pixel" and isinstance(last[1], dict)
                        else (
                            last[1].get("value") if a.get("kind") == "getoption" and isinstance(last[1], dict) else None
                        )
                    )
                    if seen is not None:
                        trace.append([round((t_try - mark) * 1000), seen])
                    if last[0] or time.monotonic() > deadline:
                        break
                    time.sleep(0.03)
            except LoudFailure as exc:
                last = (False, f"error: {exc}", None)
            ok, actual, warn = last
            extra: dict[str, Any] = {"within_ms": a["within_ms"]}
            if trace:
                extra["trace"] = trace[-12:]
            if ok:
                latency = round((t_try - mark) * 1000)
                extra["latency_ms"] = latency
                if latency > a["within_ms"]:
                    ok, actual = False, f"became true only after {latency}ms (> {a['within_ms']}ms): {actual}"
            results[id(a)] = finish(a, ok, actual, warn, n, extra)

        threads = [threading.Thread(target=poll, args=(a,), daemon=True) for a in timed]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    for a in asserts:
        if a.get("kind") in DEFERRED_KINDS:
            continue
        if id(a) in results:
            recs.append(results[id(a)])
            continue
        ok, actual, warn = _one_assert(a, inst, guest, log_fh)
        attempts = 1
        deadline_t = time.time() + float(
            a.get("retry_s", 0)
        )  # eventually-consistent state (for example a file that appears late)
        while not ok and time.time() < deadline_t:
            time.sleep(0.5)
            ok, actual, warn = _one_assert(a, inst, guest, log_fh)
            attempts += 1
        recs.append(finish(a, ok, actual, warn, attempts))
    return recs


def _layer_namespaces(layers: Any) -> list[str]:
    out: list[str] = []
    for mon in layers.values():
        for lvl in mon.get("levels", {}).values():
            out.extend(str(lay.get("namespace", "")) for lay in lvl)
    return out


def layer_matches(namespaces: list[str], contains: str, excludes: str | None = None) -> list[str]:
    """Layer namespaces containing `contains` (case-insensitive) and, when given, not containing `excludes`.
    `excludes` tells `noctalia-panel` (a floating panel) from `noctalia-panel-click-shield`, which also contains it."""
    return [x for x in namespaces if contains.lower() in x.lower() and not (excludes and excludes.lower() in x.lower())]

"""Scenarios: Python files that drive a running VM and record checks.

A gate step `{"scenario": "file.py"}` and the command `hyprvm scenario FILE` load the file
fresh, then call `run(g)`. `g` is a `Handle`. A failed check does not stop the run.
"""

from __future__ import annotations

import ast
import contextlib
import io
import itertools
import json
import re
import shlex
import sys
import time
import traceback
import types
from collections.abc import Callable, Generator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .common import EXIT_ASSERT, EXIT_OK, EXIT_SETUP, LoudFailure, log_line, ms_since
from .imgdiff import assert_nonblank
from .keys import press, type_text
from .vm import guest_env_prefix, guest_shell

if TYPE_CHECKING:
    from .vm import Guest, Instance, Qmp

DEFAULT_FUNCTION = "run"
STEP_KEYS = ("scenario", "function", "vars")
RAN_TO_END = "scenario ran to the end"  # the check that records an exception of the scenario function

# Where a relative scenario path starts. The commands set it to the project root. None means the current directory.
_ROOT: Path | None = None
# Instance name -> folder of the running action phase. `run_actions` sets it. Scenario shots go below it.
PHASE_DIRS: dict[str, Path] = {}
# Instance name -> the `vars` of the gate spec. `run_actions` sets it. A scenario step starts from these.
SPEC_VARS: dict[str, dict[str, Any]] = {}
_COUNTER = itertools.count(1)


class ScenarioFailure(LoudFailure):
    """The scenario failed. `Handle.wait` and `Handle.run_ok` raise it."""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, EXIT_ASSERT)


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = ""


def summarize(results: list[CheckResult]) -> str:
    """One line for the end of a run: `3 of 4 checks passed`."""
    passed = sum(1 for r in results if r.ok)
    return f"{passed} of {len(results)} checks passed"


# --------------------------------------------------------------------------- #
# Paths, validation, loading
# --------------------------------------------------------------------------- #


def set_project_root(root: Path | None) -> None:
    global _ROOT
    _ROOT = root.expanduser().resolve() if root else None


def resolve_path(spec: str) -> Path:
    """An absolute path stays. A relative path starts at the project root, or at the current directory."""
    p = Path(spec).expanduser()
    return p if p.is_absolute() else (_ROOT or Path.cwd()) / p


def validate_step(act: dict[str, Any], where: str) -> None:
    """Static check of a `scenario` action key before any VM boots: the shape, the file, and the syntax."""
    spec = act.get("scenario")
    if not isinstance(spec, str) or not spec:
        raise LoudFailure(f"{where}: scenario needs a file path string")
    fn = act.get("function", DEFAULT_FUNCTION)
    if not isinstance(fn, str) or not fn.isidentifier():
        raise LoudFailure(f"{where}: scenario function must be a Python name, got {fn!r}")
    variables = act.get("vars", {})
    if not isinstance(variables, dict) or not all(isinstance(k, str) for k in variables):
        raise LoudFailure(f"{where}: scenario vars must be an object with string keys")
    path = resolve_path(spec)
    if not path.is_file():
        raise LoudFailure(f"{where}: scenario file not found: {path}")
    try:
        ast.parse(path.read_text(), str(path))
    except (SyntaxError, ValueError) as exc:
        raise LoudFailure(f"{where}: scenario {path} does not parse: {exc}") from exc


@contextlib.contextmanager
def load_scenario(path: Path, function: str = DEFAULT_FUNCTION) -> Generator[Callable[[Handle], Any]]:
    """Read the file again and run it in a new module namespace. Yield the function.

    The folder of the file is on `sys.path` while the context lasts, so `import helper` works.
    Python caches a helper module, so a helper edit needs a new process.
    """
    try:
        code = compile(path.read_text(), str(path), "exec")
    except OSError as exc:
        raise LoudFailure(f"cannot read scenario {path}: {exc}", EXIT_SETUP) from exc
    except (SyntaxError, ValueError) as exc:
        raise LoudFailure(f"scenario {path} does not parse: {exc}", EXIT_SETUP) from exc
    mod_name = f"hyprvm_scenario_{next(_COUNTER)}"
    module = types.ModuleType(mod_name)
    module.__file__ = str(path)
    folder = str(path.parent)
    sys.modules[mod_name] = module
    sys.path.insert(0, folder)
    try:
        try:
            exec(code, module.__dict__)  # noqa: S102
        except Exception as exc:
            raise LoudFailure(f"scenario {path} failed to load: {type(exc).__name__}: {exc}", EXIT_SETUP) from exc
        fn = getattr(module, function, None)
        if not callable(fn):
            raise LoudFailure(f"scenario {path} has no function {function}(g)", EXIT_SETUP)
        yield fn
    finally:
        sys.modules.pop(mod_name, None)
        with contextlib.suppress(ValueError):
            sys.path.remove(folder)


# --------------------------------------------------------------------------- #
# The handle
# --------------------------------------------------------------------------- #


def take_screenshot(qmp: Qmp, dest: Path, *, check: bool = True, log_fh: Any = None) -> Path:
    """Write a PNG of the screen. With `check`, raise LoudFailure(EXIT_BLANK) on a blank frame."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    qmp.screendump(dest)
    for _ in range(20):  # the file is complete when the command returns; poll briefly anyway
        if dest.exists() and dest.stat().st_size > 0:
            break
        time.sleep(0.1)
    if check:
        assert_nonblank(dest, log_fh if log_fh is not None else io.StringIO())
    return dest


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "x"


class Handle:
    """The `g` of a scenario function. It talks to one running VM and records checks."""

    def __init__(
        self,
        inst: Instance,
        guest: Guest,
        qmp: Qmp,
        out_dir: Path,
        log_fh: Any,
        variables: dict[str, Any] | None = None,
        *,
        name: str = "scenario",
        echo: bool = True,
    ) -> None:
        self.inst = inst
        self.guest = guest
        self.qmp = qmp
        self.out_dir = out_dir
        self.vars: dict[str, Any] = dict(variables or {})
        self.name = name
        self.results: list[CheckResult] = []
        self.shots: list[Path] = []
        self.actions: list[dict[str, Any]] = []  # records of the `g.action` calls
        self.error: str | None = None  # the exception of the function, as one line
        self.error_code: int = EXIT_OK
        self._log_fh = log_fh
        self._echo = echo

    # -- output -------------------------------------------------------------

    def log(self, msg: str) -> None:
        """Write a line to the run log and to the terminal."""
        log_line(self._log_fh, f"  SCENARIO {self.name}: {msg}")
        if self._echo:
            print(msg, flush=True)

    def check(self, name: str, ok: object, detail: object = "") -> bool:
        """Record one check and go on. Print `PASS name` or `FAIL name detail`."""
        result = CheckResult(name, bool(ok), str(detail))
        self.results.append(result)
        line = f"{'PASS' if result.ok else 'FAIL'} {name} {result.detail}".rstrip()
        log_line(self._log_fh, f"  {line}")
        if self._echo:
            print(line, flush=True)
        return result.ok

    # -- guest --------------------------------------------------------------

    def run(self, cmd: str, *, root: bool = False, timeout: float = 60) -> tuple[int, str]:
        """Run a shell command in the guest. Return (exit status, stdout and stderr).

        It runs as the guest user with the Wayland and Hyprland environment. With `root`, it runs as root.
        A timeout gives status 124.
        """
        p = self.guest.run_rc(guest_shell(cmd, root=root, merge=True), timeout=float(timeout), log_fh=self._log_fh)
        out = p.stdout + (p.stderr if p.returncode == 124 else "")
        log_line(self._log_fh, f"  RUN{' (root)' if root else ''}: {cmd[:160]} -> rc={p.returncode}")
        return p.returncode, out

    def run_ok(self, cmd: str, *, root: bool = False, timeout: float = 60) -> str:
        """Like `run`, but raise ScenarioFailure on a non-zero status. Return the output."""
        rc, out = self.run(cmd, root=root, timeout=timeout)
        if rc != 0:
            raise ScenarioFailure(f"command failed ({rc}): {cmd}\n{out}")
        return out

    def hyprctl(self, *args: object) -> Any:
        """Run `hyprctl -j ARGS` in the guest and return the parsed JSON."""
        cmd = "hyprctl -j " + " ".join(shlex.quote(str(a)) for a in args)
        p = self.guest.run_rc(f"{guest_env_prefix()} {cmd}", timeout=20.0, log_fh=self._log_fh)
        if p.returncode != 0:
            raise ScenarioFailure(f"{cmd} failed ({p.returncode}): {(p.stderr or p.stdout).strip()[:300]}")
        try:
            return json.loads(p.stdout)
        except json.JSONDecodeError as exc:
            raise ScenarioFailure(f"{cmd} returned no JSON: {p.stdout.strip()[:200]!r}") from exc

    # -- input --------------------------------------------------------------

    def keys(self, *combos: str, hold_ms: int = 80, gap_ms: int = 250) -> None:
        """Press key combos in order, for example `g.keys("super+t", "ctrl+w")`."""
        press(self.qmp, list(combos), hold_ms=hold_ms, gap_ms=gap_ms, log_fh=self._log_fh)

    def type(self, text: str) -> None:
        """Type text on a US keyboard layout."""
        type_text(self.qmp, text, log_fh=self._log_fh)

    def action(self, step: dict[str, Any]) -> None:
        """Run one action step, for example `{"dispatch": "workspace 2"}` or `{"wait": {...}}`.

        The step is validated like a gate action. It takes no screenshot. A failure raises LoudFailure.
        """
        from .actions import exec_action, validate_actions  # lazy: actions imports this module

        if "scenario" in step:
            raise ScenarioFailure("g.action: a scenario step cannot hold another scenario")
        validate_actions([step], "g.action")
        name = str(step.get("name", f"{self.name}.action{len(self.actions) + 1}"))
        rec: dict[str, Any] = {"name": name, "status": "running", "timings_ms": {}}
        self.actions.append(rec)
        exec_action(step, name, self.inst, self.guest, self._log_fh, rec)
        rec["status"] = "ok"

    # -- screen and time ----------------------------------------------------

    def shot(self, name: str, *, check: bool = True, settle: float = 0.5) -> Path:
        """Take a screenshot into the output folder as `NN-name.png`. With `check`, a blank frame raises."""
        time.sleep(settle)
        dest = self.out_dir / f"{len(self.shots) + 1:02d}-{_slug(name)}.png"
        take_screenshot(self.qmp, dest, check=check, log_fh=self._log_fh)
        self.shots.append(dest)
        log_line(self._log_fh, f"  SHOT {dest}")
        return dest

    def wait(self, desc: str, fn: Callable[[], Any], timeout: float = 60, step: float = 0.25) -> Any:
        """Poll `fn` until it returns a true value, and return that value.

        An exception of `fn` counts as "not yet". On timeout, raise ScenarioFailure with the last value.
        """
        t0 = time.monotonic()
        end = t0 + timeout
        last: Any = None
        while True:
            try:
                last = fn()
                if last:
                    log_line(self._log_fh, f"  WAIT ok: {desc} ({ms_since(t0)} ms)")
                    return last
            except Exception as exc:  # a poll may fail while the app starts
                last = f"{type(exc).__name__}: {exc}"
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(step, remaining))
        raise ScenarioFailure(f"timeout after {timeout}s: {desc} (last: {last})")

    # -- result -------------------------------------------------------------

    def call(self, fn: Callable[[Handle], Any]) -> None:
        """Call the scenario function. Keep an exception as a failed check, so the check list stays whole."""
        try:
            fn(self)
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.error_code = exc.code if isinstance(exc, LoudFailure) else EXIT_ASSERT
            detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            self.check(RAN_TO_END, False, f"{type(exc).__name__}: {detail}")
            tb = traceback.format_exc()
            log_line(self._log_fh, tb)
            if self._echo:
                print(tb, flush=True)

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if not r.ok]

    @property
    def exit_code(self) -> int:
        """0 when every check passed. Else the lowest code that names the cause."""
        codes = [EXIT_ASSERT] if self.failed else []
        if self.error is not None:
            codes.append(self.error_code)
        return min(codes) if codes else EXIT_OK

    def summary(self) -> str:
        return summarize(self.results)

    def report(self) -> dict[str, Any]:
        """The record for the run manifest."""
        return {
            "name": self.name,
            "passed": len(self.results) - len(self.failed),
            "failed": len(self.failed),
            "summary": self.summary(),
            "checks": [asdict(r) for r in self.results],
            "shots": [str(p) for p in self.shots],
            "actions": self.actions,
            "error": self.error,
            "out_dir": str(self.out_dir),
        }


# --------------------------------------------------------------------------- #
# The action step
# --------------------------------------------------------------------------- #


def run_scenario_step(
    action: dict[str, Any],
    name: str,
    inst: Instance,
    guest: Guest,
    qmp: Qmp,
    out_dir: Path,
    log_fh: Any,
    step: dict[str, Any],
    *,
    echo: bool = True,
) -> None:
    """Run the `scenario` key of an action. Record the checks in `step`. Raise LoudFailure when the step fails."""
    path = resolve_path(str(action["scenario"]))
    function = str(action.get("function", DEFAULT_FUNCTION))
    log_line(log_fh, f"SCENARIO {name}: {path}::{function}")
    variables = {**SPEC_VARS.get(inst.name, {}), **(action.get("vars") or {})}  # the step wins over the spec
    g = Handle(inst, guest, qmp, out_dir / f"{_slug(name)}.scenario", log_fh, variables, name=name, echo=echo)
    t0 = time.monotonic()
    with load_scenario(path, function) as fn:
        try:
            g.call(fn)
        finally:
            rec = {"file": str(path), "function": function, **g.report()}
            step["scenario"] = rec
            step.setdefault("assertions", []).extend(
                {"expr": f"scenario check: {r.name}", "ok": r.ok, "actual": r.detail} for r in g.results
            )
            step["timings_ms"]["scenario"] = ms_since(t0)
    if echo:
        print(f"{g.summary()}; shots in {g.out_dir}", flush=True)
    log_line(log_fh, f"SCENARIO {name}: {g.summary()}")
    if g.exit_code != EXIT_OK:
        names = "; ".join(f"FAIL {r.name}" for r in g.failed)
        raise LoudFailure(f"scenario {path.name}: {g.summary()}; {names}", g.exit_code)

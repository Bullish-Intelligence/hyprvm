import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from hyprvm import scenario
from hyprvm.actions import validate_actions
from hyprvm.common import EXIT_ASSERT, EXIT_OK, EXIT_SETUP, EXIT_VM, LoudFailure
from hyprvm.scenario import CheckResult, Handle, ScenarioFailure, load_scenario, summarize


class FakeGuest:
    """Answers guest commands from a list of (returncode, stdout, stderr)."""

    def __init__(self, *replies: tuple[int, str, str]) -> None:
        self.replies = list(replies)
        self.commands: list[str] = []

    def run_rc(self, remote: str, *, timeout: float = 20.0, log_fh: Any = None) -> subprocess.CompletedProcess[str]:
        self.commands.append(remote)
        rc, out, err = self.replies.pop(0) if self.replies else (0, "", "")
        return subprocess.CompletedProcess(remote, rc, out, err)


class FakeQmp:
    def __init__(self) -> None:
        self.keys: list[list[str]] = []

    def send_key(self, keys: list[str], hold_time: int = 100) -> None:
        self.keys.append(keys)

    def screendump(self, path: Path) -> None:
        path.write_bytes(b"png")


def make(tmp_path: Path, guest: FakeGuest | None = None, **kw: Any) -> Handle:
    return Handle(
        cast(Any, SimpleNamespace(name="vm")),
        cast(Any, guest or FakeGuest()),
        cast(Any, FakeQmp()),
        tmp_path / "out",
        io.StringIO(),
        echo=False,
        **kw,
    )


def write(tmp_path: Path, text: str, name: str = "s.py") -> Path:
    p = tmp_path / name
    p.write_text(text)
    return p


def test_summarize() -> None:
    assert summarize([]) == "0 of 0 checks passed"
    assert summarize([CheckResult("a", True), CheckResult("b", False)]) == "1 of 2 checks passed"


def test_check_records_and_continues(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    g = make(tmp_path)
    g._echo = True
    assert g.check("one", True) is True
    assert g.check("two", 0, "want 1") is False
    assert g.check("three", "yes") is True
    assert [r.ok for r in g.results] == [True, False, True]
    assert capsys.readouterr().out.splitlines() == ["PASS one", "FAIL two want 1", "PASS three"]
    assert g.summary() == "2 of 3 checks passed"
    assert g.exit_code == EXIT_ASSERT


def test_exit_code_ok_when_all_pass(tmp_path: Path) -> None:
    g = make(tmp_path)
    g.check("a", True)
    assert g.exit_code == EXIT_OK


def test_call_keeps_checks_when_function_raises(tmp_path: Path) -> None:
    g = make(tmp_path)

    def fn(h: Handle) -> None:
        h.check("before", True)
        raise ScenarioFailure("boom\nmore")

    g.call(fn)
    assert [r.name for r in g.results] == ["before", scenario.RAN_TO_END]
    assert g.error == "ScenarioFailure: boom\nmore"
    assert g.exit_code == EXIT_ASSERT
    assert g.report()["failed"] == 1
    assert g.report()["checks"][1]["detail"] == "ScenarioFailure: boom"


def test_call_uses_the_code_of_a_loud_failure(tmp_path: Path) -> None:
    g = make(tmp_path)

    def fn(h: Handle) -> None:
        raise LoudFailure("ssh down", EXIT_VM)

    g.call(fn)
    assert g.exit_code == EXIT_VM


def test_call_turns_a_plain_exception_into_a_failure(tmp_path: Path) -> None:
    g = make(tmp_path)

    def fn(h: Handle) -> None:
        raise KeyError("x")

    g.call(fn)
    assert g.exit_code == EXIT_ASSERT
    assert g.error is not None and g.error.startswith("KeyError")


def test_report_is_json(tmp_path: Path) -> None:
    g = make(tmp_path)
    g.check("a", True, "d")
    rep = g.report()
    json.dumps(rep)
    assert rep["checks"] == [{"name": "a", "ok": True, "detail": "d"}]
    assert rep["passed"] == 1


def test_wait_returns_the_value(tmp_path: Path) -> None:
    g = make(tmp_path)
    calls = iter([None, 0, "ready"])
    assert g.wait("thing", lambda: next(calls), timeout=5, step=0.01) == "ready"


def test_wait_survives_a_raising_poll(tmp_path: Path) -> None:
    g = make(tmp_path)
    state = {"n": 0}

    def fn() -> bool:
        state["n"] += 1
        if state["n"] < 3:
            raise RuntimeError("not yet")
        return True

    assert g.wait("thing", fn, timeout=5, step=0.01) is True


def test_wait_times_out_with_the_last_value(tmp_path: Path) -> None:
    g = make(tmp_path)
    with pytest.raises(ScenarioFailure, match=r"timeout after 0.05s: the thing \(last: \[\]\)"):
        g.wait("the thing", lambda: [], timeout=0.05, step=0.01)


def test_wait_polls_once_with_zero_timeout(tmp_path: Path) -> None:
    g = make(tmp_path)
    assert g.wait("x", lambda: 7, timeout=0) == 7


def test_run_wraps_the_command_with_the_guest_env(tmp_path: Path) -> None:
    guest = FakeGuest((3, "out\n", ""))
    g = make(tmp_path, guest)
    assert g.run("echo hi") == (3, "out\n")
    assert "WAYLAND_DISPLAY" in guest.commands[0]
    assert "echo hi" in guest.commands[0]
    assert "sudo" not in guest.commands[0]


def test_run_as_root_uses_sudo(tmp_path: Path) -> None:
    guest = FakeGuest()
    g = make(tmp_path, guest)
    g.run("id -u", root=True)
    assert "sudo -n sh -c 'id -u'" in guest.commands[0]


def test_run_ok_raises_on_failure(tmp_path: Path) -> None:
    g = make(tmp_path, FakeGuest((1, "bad", ""), (0, "fine", "")))
    with pytest.raises(ScenarioFailure, match="command failed"):
        g.run_ok("false")
    assert g.run_ok("true") == "fine"


def test_hyprctl_parses_json_and_quotes_args(tmp_path: Path) -> None:
    guest = FakeGuest((0, '[{"class": "kitty"}]', ""))
    g = make(tmp_path, guest)
    assert g.hyprctl("clients") == [{"class": "kitty"}]
    assert guest.commands[0].endswith("hyprctl -j clients")
    g2 = make(tmp_path, FakeGuest((0, "ok", "")))
    with pytest.raises(ScenarioFailure, match="no JSON"):
        g2.hyprctl("dispatch", "exec kitty")
    g3 = make(tmp_path, FakeGuest((1, "", "no socket")))
    with pytest.raises(ScenarioFailure, match="no socket"):
        g3.hyprctl("clients")


def test_keys_and_type_use_qmp(tmp_path: Path) -> None:
    g = make(tmp_path)
    g.keys("super+t", gap_ms=0)
    g.type("a")
    qmp = cast(FakeQmp, g.qmp)
    assert qmp.keys == [["meta_l", "t"], ["a"]]


def test_shot_numbers_files(tmp_path: Path) -> None:
    g = make(tmp_path)
    a = g.shot("first window", check=False, settle=0)
    b = g.shot("two", check=False, settle=0)
    assert a.name == "01-first_window.png"
    assert b.name == "02-two.png"
    assert a.read_bytes() == b"png"
    assert g.report()["shots"] == [str(a), str(b)]


def test_action_validates_and_rejects_nesting(tmp_path: Path) -> None:
    g = make(tmp_path)
    with pytest.raises(LoudFailure, match="unknown assertion kind"):
        g.action({"assert": [{"kind": "nope"}]})
    with pytest.raises(ScenarioFailure, match="cannot hold another scenario"):
        g.action({"scenario": "x.py"})


def test_load_scenario_reads_the_file_every_time(tmp_path: Path) -> None:
    p = write(tmp_path, "X = 1\ndef run(g):\n    return X\n")
    with load_scenario(p) as fn:
        assert fn(cast(Any, None)) == 1
    p.write_text("X = 2\ndef run(g):\n    return X\n")
    with load_scenario(p) as fn2:
        assert fn2(cast(Any, None)) == 2


def test_load_scenario_uses_a_new_namespace(tmp_path: Path) -> None:
    lines = ["STATE = []", "def run(g):", "    STATE.append(1)", "    return STATE"]
    p = write(tmp_path, "\n".join(lines) + "\n")
    with load_scenario(p) as fn:
        assert fn(cast(Any, None)) == [1]
    with load_scenario(p) as fn2:
        assert fn2(cast(Any, None)) == [1]  # no state from the first load


def test_load_scenario_custom_function_and_errors(tmp_path: Path) -> None:
    p = write(tmp_path, "def other(g):\n    return 5\n")
    with load_scenario(p, "other") as fn:
        assert fn(cast(Any, None)) == 5
    with pytest.raises(LoudFailure, match=r"no function run\(g\)") as exc:
        with load_scenario(p):
            pass
    assert exc.value.code == EXIT_SETUP
    bad = write(tmp_path, "def run(:\n", "bad.py")
    with pytest.raises(LoudFailure, match="does not parse"):
        with load_scenario(bad):
            pass
    boom = write(tmp_path, "raise ValueError('x')\n", "boom.py")
    with pytest.raises(LoudFailure, match="failed to load: ValueError"):
        with load_scenario(boom):
            pass
    with pytest.raises(LoudFailure, match="cannot read"):
        with load_scenario(tmp_path / "missing.py"):
            pass


def test_load_scenario_cleans_up_sys_path(tmp_path: Path) -> None:
    import sys

    before = list(sys.path)
    p = write(tmp_path, "def run(g):\n    pass\n")
    with load_scenario(p):
        assert str(tmp_path) in sys.path
    assert sys.path == before


def test_resolve_path_uses_the_project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scenario, "_ROOT", None)
    scenario.set_project_root(tmp_path)
    try:
        assert scenario.resolve_path("a/b.py") == tmp_path.resolve() / "a/b.py"
        assert scenario.resolve_path("/abs/x.py") == Path("/abs/x.py")
    finally:
        scenario.set_project_root(None)
    monkeypatch.chdir(tmp_path)
    assert scenario.resolve_path("c.py") == tmp_path.resolve() / "c.py"


def test_validate_actions_checks_scenario_steps(tmp_path: Path) -> None:
    p = write(tmp_path, "def run(g):\n    pass\n")
    validate_actions([{"name": "s", "scenario": str(p)}])
    validate_actions([{"scenario": str(p), "function": "run", "vars": {"a": 1}}])
    with pytest.raises(LoudFailure, match="file path"):
        validate_actions([{"scenario": ""}])
    with pytest.raises(LoudFailure, match="not found"):
        validate_actions([{"scenario": str(tmp_path / "nope.py")}])
    with pytest.raises(LoudFailure, match="Python name"):
        validate_actions([{"scenario": str(p), "function": "a b"}])
    with pytest.raises(LoudFailure, match="vars must be an object"):
        validate_actions([{"scenario": str(p), "vars": ["x"]}])
    with pytest.raises(LoudFailure, match="does not parse"):
        validate_actions([{"scenario": str(write(tmp_path, "def (:\n", "bad.py"))}])
    with pytest.raises(LoudFailure, match="need a `scenario` key"):
        validate_actions([{"function": "run"}])


def test_run_scenario_step_records_into_the_step(tmp_path: Path) -> None:
    lines = [
        "def run(g):",
        "    g.check('ok one', True)",
        "    g.check('bad one', False, 'why')",
        "    g.check('ok two', g.vars['n'] == 3)",
    ]
    p = write(tmp_path, "\n".join(lines) + "\n")
    step: dict[str, Any] = {"name": "s", "timings_ms": {}}
    inst = cast(Any, SimpleNamespace(name="vm"))
    with pytest.raises(LoudFailure) as exc:
        scenario.run_scenario_step(
            {"scenario": str(p), "vars": {"n": 3}},
            "s",
            inst,
            cast(Any, FakeGuest()),
            cast(Any, FakeQmp()),
            tmp_path / "phase",
            io.StringIO(),
            step,
            echo=False,
        )
    assert exc.value.code == EXIT_ASSERT
    assert str(exc.value).splitlines()[0] == "scenario s.py: 2 of 3 checks passed; FAIL bad one"
    rec = step["scenario"]
    assert rec["passed"] == 2 and rec["failed"] == 1
    assert [c["name"] for c in rec["checks"]] == ["ok one", "bad one", "ok two"]
    assert [a["ok"] for a in step["assertions"]] == [True, False, True]
    assert step["assertions"][1]["actual"] == "why"
    assert "scenario" in step["timings_ms"]


def test_run_scenario_step_passes_when_all_checks_pass(tmp_path: Path) -> None:
    p = write(tmp_path, "def go(g):\n    g.check('a', True)\n")
    step: dict[str, Any] = {"name": "s", "timings_ms": {}}
    scenario.run_scenario_step(
        {"scenario": str(p), "function": "go"},
        "s",
        cast(Any, SimpleNamespace(name="vm")),
        cast(Any, FakeGuest()),
        cast(Any, FakeQmp()),
        tmp_path / "phase",
        io.StringIO(),
        step,
        echo=False,
    )
    assert step["scenario"]["summary"] == "1 of 1 checks passed"
    assert step["scenario"]["function"] == "go"


def run_vars_scenario(tmp_path: Path, action: dict[str, Any], spec_vars: dict[str, Any] | None) -> dict[str, Any]:
    """Run a scenario step through `run_actions` and return the `g.vars` that the scenario saw."""
    from hyprvm import actions

    seen = tmp_path / "seen.json"
    p = write(tmp_path, f"import json\n\ndef run(g):\n    open({str(seen)!r}, 'w').write(json.dumps(g.vars))\n")
    steps: list[dict[str, Any]] = []
    inst = cast(Any, SimpleNamespace(name="vm-vars", resolution="1280x800", scale=1.0, out_dir=tmp_path))
    mp = pytest.MonkeyPatch()
    mp.setattr(actions, "probe_crash", lambda *a, **k: None)
    try:
        actions.run_actions(
            tmp_path / "phase",
            [{"name": "s", "scenario": str(p), "shot": False, **action}],
            inst,
            cast(Any, FakeGuest()),
            cast(Any, FakeQmp()),
            io.StringIO(),
            steps,
            None,
            logs_each=False,
            variables=spec_vars,
        )
    finally:
        mp.undo()
    return json.loads(seen.read_text())


def test_gate_spec_vars_reach_the_scenario(tmp_path: Path) -> None:
    assert run_vars_scenario(tmp_path, {}, {"a": "spec", "b": 2}) == {"a": "spec", "b": 2}


def test_step_vars_win_over_spec_vars(tmp_path: Path) -> None:
    seen = run_vars_scenario(tmp_path, {"vars": {"b": "step", "c": 3}}, {"a": "spec", "b": "spec"})
    assert seen == {"a": "spec", "b": "step", "c": 3}


def test_spec_vars_do_not_leak_to_the_next_run(tmp_path: Path) -> None:
    run_vars_scenario(tmp_path, {}, {"a": "spec"})
    assert run_vars_scenario(tmp_path, {"vars": {"c": 1}}, None) == {"c": 1}


def test_scenario_command_vars_are_the_step_vars(tmp_path: Path) -> None:
    """`hyprvm scenario --var k=v` puts the values in the step `vars`: they win over any spec value."""
    assert run_vars_scenario(tmp_path, {"vars": {"k": "cli"}}, {"k": "spec"}) == {"k": "cli"}


def test_load_gate_rejects_bad_spec_vars(tmp_path: Path) -> None:
    from hyprvm.config import Project
    from hyprvm.gate import load_gate

    spec = tmp_path / "g.json"
    spec.write_text(json.dumps({"gate": "g", "vars": ["x"], "steps": [{"name": "a"}]}))
    with pytest.raises(LoudFailure, match="vars must be an object"):
        load_gate(str(spec), Project(root=tmp_path))

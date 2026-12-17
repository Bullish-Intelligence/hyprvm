"""A failed scenario step probes the compositor, like any other failed step."""

import io
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from hyprvm import actions
from hyprvm.common import EXIT_ASSERT, EXIT_CONFIG, EXIT_CRASH, LoudFailure

SIG = "sig-one"


class HyprGuest:
    """A guest whose compositor is alive, gone, or restarted. It answers the probe commands."""

    def __init__(self, *, alive: bool = True, sig: str = SIG, respawn: bool = False) -> None:
        self.alive = alive
        self.sig = sig
        self.respawn = respawn  # the first `hyprctl version` fails, then a new compositor answers
        self.commands: list[str] = []

    def run_rc(self, remote: str, *, timeout: float = 20.0, log_fh: Any = None) -> subprocess.CompletedProcess[str]:
        self.commands.append(remote)
        out, rc = "", 0
        if remote.startswith("ls -t /run/user"):  # hypr_sig
            out = self.sig if self.alive else ""
        elif "hyprctl version" in remote:
            rc = 0 if self.alive else 1
            if self.respawn:
                self.respawn, self.alive, self.sig, rc = False, True, "sig-two", 1
        elif "pgrep" in remote:
            out = "proc=gone"
        return subprocess.CompletedProcess(remote, rc, out, "")


class FakeQmp:
    def screendump(self, path: Path) -> None:
        path.write_bytes(b"png")


def make_inst(tmp_path: Path) -> Any:
    return SimpleNamespace(
        name="crashvm",
        resolution="1280x800",
        hypr_sig=SIG,
        out_dir=tmp_path / "run",
        guest_logs={},
        qemu_alive=lambda: True,
    )


def run_step(tmp_path: Path, guest: HyprGuest, script: str) -> tuple[LoudFailure, dict[str, Any], str]:
    scenario_file = tmp_path / "s.py"
    scenario_file.write_text(script)
    inst = make_inst(tmp_path)
    steps: list[dict[str, Any]] = []
    log = io.StringIO()
    with pytest.raises(LoudFailure) as exc:
        actions.run_actions(
            tmp_path / "phase",
            [{"name": "s", "scenario": str(scenario_file), "shot": False}],
            inst,
            cast(Any, guest),
            cast(Any, FakeQmp()),
            log,
            steps,
        )
    assert len(steps) == 1
    return exc.value, steps[0], log.getvalue()


FAILING = "def run(g):\n    g.check('ok one', True)\n    g.check('bad one', False, 'why')\n"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda s: None)


def test_failed_check_with_a_live_compositor_exits_with_the_assert_code(tmp_path: Path) -> None:
    guest = HyprGuest()
    exc, step, _ = run_step(tmp_path, guest, FAILING)
    assert exc.code == EXIT_ASSERT
    assert "scenario s.py: 1 of 2 checks passed; FAIL bad one" in str(exc)
    assert any("hyprctl version" in c for c in guest.commands)  # the probe ran
    assert step["status"] == "failed"


def test_failed_check_with_a_dead_compositor_exits_with_the_crash_code(tmp_path: Path) -> None:
    exc, step, log = run_step(tmp_path, HyprGuest(alive=False), FAILING)
    assert exc.code == EXIT_CRASH
    assert "compositor crash during 's'" in str(exc)
    assert "FAIL bad one" in str(exc)  # the original failure stays in the message
    assert "CRASH during 's'" in log
    # The check results stay in the manifest record.
    assert [c["name"] for c in step["scenario"]["checks"]] == ["ok one", "bad one"]
    assert [a["ok"] for a in step["assertions"]] == [True, False]
    assert step["status"] == "failed"
    assert "compositor crash" in step["error"]


def test_failed_check_after_a_restart_exits_with_the_crash_code(tmp_path: Path) -> None:
    exc, step, _ = run_step(tmp_path, HyprGuest(sig="sig-two"), FAILING)
    assert exc.code == EXIT_CRASH
    assert "restarted behind the harness's back" in str(exc)
    assert len(step["scenario"]["checks"]) == 2


def test_restart_during_the_probe_exits_with_the_crash_code(tmp_path: Path) -> None:
    """The old instance is dead. The new one answers while the probe retries."""
    exc, _, _ = run_step(tmp_path, HyprGuest(respawn=True), FAILING)
    assert exc.code == EXIT_CRASH
    assert "restarted behind the harness's back" in str(exc)


def test_exception_in_the_scenario_with_a_dead_compositor_exits_with_the_crash_code(tmp_path: Path) -> None:
    script = "def run(g):\n    g.check('first', True)\n    raise RuntimeError('boom')\n"
    exc, step, _ = run_step(tmp_path, HyprGuest(alive=False), script)
    assert exc.code == EXIT_CRASH
    assert [c["name"] for c in step["scenario"]["checks"]] == ["first", "scenario ran to the end"]
    assert "RuntimeError: boom" in step["scenario"]["error"]


def run_failing_exec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guest: HyprGuest, failure: LoudFailure
) -> LoudFailure:
    def fail(*_a: Any, **_k: Any) -> None:
        raise failure

    monkeypatch.setattr(actions, "exec_action", fail)
    with pytest.raises(LoudFailure) as exc:
        actions.run_actions(
            tmp_path / "phase",
            [{"name": "a", "shot": False}],
            make_inst(tmp_path),
            cast(Any, guest),
            cast(Any, FakeQmp()),
            io.StringIO(),
            [],
        )
    return exc.value


def test_failed_assertion_with_a_dead_compositor_exits_with_the_crash_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain assert step gets the same probe."""
    failure = LoudFailure("action 'a': 1 assertion(s) failed", EXIT_ASSERT)
    assert run_failing_exec(tmp_path, monkeypatch, HyprGuest(alive=False), failure).code == EXIT_CRASH


def test_config_error_does_not_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    guest = HyprGuest(alive=False)
    failure = LoudFailure("hyprland configerrors: x", EXIT_CONFIG)
    assert run_failing_exec(tmp_path, monkeypatch, guest, failure).code == EXIT_CONFIG
    assert not any("hyprctl version" in c for c in guest.commands)

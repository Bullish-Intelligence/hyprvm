"""`hyprvm exec`: the command text, the shell text of the guest, streaming, and the exit codes."""

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TextIO

import pytest
from typer.testing import CliRunner

from hyprvm import cli
from hyprvm.cli import app, exec_command_text
from hyprvm.common import EXIT_SETUP, EXIT_VM, LoudFailure
from hyprvm.vm import Guest, guest_env_prefix, guest_shell


class LocalGuest(Guest):
    """A guest whose `ssh` is a local `sh -c`. The remote text runs on this machine."""

    def __init__(self) -> None:
        super().__init__(0, Path("key"), Path("ctl"))

    def _argv(self, *extra: str) -> list[str]:
        return ["sh", "-c", 'for a; do :; done; eval "$a"', "sh", *extra]  # runs the last argument

    def run_stream(self, remote: str, *, timeout: float, out: TextIO, err: TextIO) -> int:
        return super().run_stream(remote.replace(guest_env_prefix(), "", 1), timeout=timeout, out=out, err=err)

    @property
    def _target(self) -> str:
        return ""


def test_one_word_is_a_shell_string() -> None:
    assert exec_command_text(["hyprctl -j monitors | head -1"]) == "hyprctl -j monitors | head -1"


def test_several_words_are_quoted_as_one_command() -> None:
    assert exec_command_text(["echo", "a b", "$HOME"]) == "echo 'a b' '$HOME'"


def test_no_word_is_a_usage_error() -> None:
    with pytest.raises(LoudFailure) as exc:
        exec_command_text([])
    assert exc.value.code == EXIT_SETUP


def test_guest_shell_user_and_root() -> None:
    prefix = guest_env_prefix()
    assert guest_shell("id -u") == f"{prefix} {{ id -u\n}}"
    assert guest_shell("id -u", merge=True).endswith("id -u\n} 2>&1")
    assert guest_shell("id -u", root=True) == f"{prefix} sudo -n sh -c 'id -u'"
    assert guest_shell("echo 'x'", root=True, merge=True).endswith("sudo -n sh -c 'echo '\"'\"'x'\"'\"'' 2>&1")


def test_run_stream_splits_stdout_and_stderr_and_returns_the_status() -> None:
    out, err = io.StringIO(), io.StringIO()
    rc = LocalGuest().run_stream("echo out; echo err >&2; exit 3", timeout=10, out=out, err=err)
    assert (rc, out.getvalue(), err.getvalue()) == (3, "out\n", "err\n")


def test_run_stream_timeout_gives_124() -> None:
    out, err = io.StringIO(), io.StringIO()
    assert LocalGuest().run_stream("echo start; exec sleep 30", timeout=0.5, out=out, err=err) == 124
    assert out.getvalue() == "start\n"


class FakeGuest:
    def __init__(self, rc: int = 0, reachable: bool = True) -> None:
        self.rc = rc
        self.reachable = reachable
        self.calls: list[tuple[str, float]] = []

    def ensure_master(self) -> bool:
        return self.reachable

    def run_stream(self, remote: str, *, timeout: float, out: TextIO, err: TextIO) -> int:
        self.calls.append((remote, timeout))
        out.write("hello\n")
        err.write("oops\n")
        return self.rc


def patch_vm(monkeypatch: pytest.MonkeyPatch, guest: FakeGuest) -> None:
    inst: Any = SimpleNamespace(guest=lambda: guest)
    monkeypatch.setattr(cli, "load_instance", lambda name: inst)


def test_exec_command_passes_the_exit_code_through(monkeypatch: pytest.MonkeyPatch) -> None:
    guest = FakeGuest(rc=7)
    patch_vm(monkeypatch, guest)
    result = CliRunner().invoke(app, ["exec", "--name", "vm", "--", "false", "now"])
    assert result.exit_code == 7
    assert "hello" in result.output
    assert guest.calls == [(guest_shell("false now"), 60.0)]


def test_exec_command_root_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    guest = FakeGuest()
    patch_vm(monkeypatch, guest)
    result = CliRunner().invoke(app, ["exec", "--root", "--timeout", "5", "--", "id -u"])
    assert result.exit_code == 0
    assert guest.calls == [(guest_shell("id -u", root=True), 5.0)]


def test_exec_command_timeout_exits_124(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_vm(monkeypatch, FakeGuest(rc=124))
    result = CliRunner().invoke(app, ["exec", "--timeout", "1", "--", "sleep 9"])
    assert result.exit_code == 124
    assert "timed out after 1s" in result.output


def test_exec_command_ssh_failure_exits_with_the_vm_code(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_vm(monkeypatch, FakeGuest(rc=255))
    assert CliRunner().invoke(app, ["exec", "--", "true"]).exit_code == EXIT_VM


def test_exec_command_unreachable_guest_exits_with_the_vm_code(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_vm(monkeypatch, FakeGuest(reachable=False))
    assert CliRunner().invoke(app, ["exec", "--", "true"]).exit_code == EXIT_VM


def test_exec_command_without_a_command_exits_with_the_setup_code(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_vm(monkeypatch, FakeGuest())
    assert CliRunner().invoke(app, ["exec"]).exit_code == EXIT_SETUP



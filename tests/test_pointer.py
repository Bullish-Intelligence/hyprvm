"""Pointer input: coordinate conversion, QMP payloads, action schema, and the CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import hyprvm.cli as cli
import hyprvm.pointer as pointer
from hyprvm.actions import park_cursor_cmds, validate_actions
from hyprvm.cli import app
from hyprvm.common import EXIT_SETUP, LoudFailure
from hyprvm.pointer import Screen, run_pointer, to_abs, validate_pointer
from hyprvm.vm import Qmp


class FakeQmp(Qmp):
    """Records the QMP commands that the pointer code sends. It makes no connection."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def close(self) -> None:
        pass

    def command(self, name: str, **arguments: Any) -> dict:
        self.calls.append((name, arguments))
        return {"return": {}}

    def events(self) -> list[list[dict[str, Any]]]:
        assert all(c[0] == "input-send-event" for c in self.calls)
        return [c[1]["events"] for c in self.calls]


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pointer.time, "sleep", lambda s: None)


def btn(button: str, down: bool) -> dict[str, Any]:
    return {"type": "btn", "data": {"button": button, "down": down}}


# --- coordinates ---


def test_screen_is_the_logical_size() -> None:
    assert Screen.from_instance("1280x800", 1.0) == Screen(1280.0, 800.0)
    s = Screen.from_instance("1280x800", 2.0)
    assert (s.width, s.height) == (640.0, 400.0)
    s = Screen.from_instance("1280x800", 1.5)
    assert s.width == pytest.approx(853.333, abs=0.001)
    assert s.height == pytest.approx(533.333, abs=0.001)


def test_screen_from_monitor_uses_the_real_scale() -> None:
    # Hyprland changes the scale 1.5 to 1.6 on 1280x800: the logical size is 800x500.
    assert Screen.from_monitor({"width": 1280, "height": 800, "scale": 1.6}) == Screen(800.0, 500.0)
    assert Screen.from_monitor({"width": 1280, "height": 800, "scale": 1}) == Screen(1280.0, 800.0)
    assert Screen.from_monitor({"width": 1280, "height": 800, "scale": 2.0, "transform": 1}) == Screen(400.0, 640.0)


def test_screen_from_monitor_rejects_a_bad_scale() -> None:
    with pytest.raises(LoudFailure):
        Screen.from_monitor({"width": 1280, "height": 800, "scale": -1})


def test_screen_of_reads_the_monitor_and_falls_back() -> None:
    class FakeInst:
        resolution = "1280x800"
        scale = 1.5

    class FakeGuest:
        def __init__(self, answer: Any) -> None:
            self.answer = answer

        def query(self, what: list[str], log_fh: Any = None) -> dict:
            if isinstance(self.answer, Exception):
                raise self.answer
            return {"monitors": self.answer}

    inst: Any = FakeInst()
    fallback = Screen.from_instance("1280x800", 1.5)
    good: Any = FakeGuest([{"width": 1280, "height": 800, "scale": 1.6}])
    empty: Any = FakeGuest([])
    down: Any = FakeGuest(LoudFailure("ssh down"))
    assert pointer.screen_of(inst, good) == Screen(800.0, 500.0)
    assert pointer.screen_of(inst, empty) == fallback
    assert pointer.screen_of(inst, down) == fallback


def test_screen_rejects_bad_input() -> None:
    with pytest.raises(LoudFailure):
        Screen.from_instance("big", 1.0)
    with pytest.raises(LoudFailure):
        Screen.from_instance("1280x800", 0)


def test_to_abs_uses_the_pixel_centre() -> None:
    s = Screen(1280, 800)
    assert to_abs(0, 0, s) == (12, 20)
    assert to_abs(640, 400, s) == (16396, 16404)
    assert to_abs(1279, 799, s) == (32755, 32747)


def test_to_abs_edges_stay_in_range() -> None:
    s = Screen(1280, 800)
    for x, y in [(0, 0), (1279, 799), (1279.99, 799.99)]:
        ax, ay = to_abs(x, y, s)
        assert 0 <= ax <= pointer.ABS_MAX
        assert 0 <= ay <= pointer.ABS_MAX


def test_to_abs_rejects_positions_outside_the_screen() -> None:
    s = Screen(1280, 800)
    for x, y in [(-1, 0), (0, -1), (1280, 0), (0, 800)]:
        with pytest.raises(LoudFailure, match="outside the screen"):
            to_abs(x, y, s)


def test_to_abs_at_scale_two_covers_the_logical_screen() -> None:
    s = Screen.from_instance("1280x800", 2.0)  # logical 640x400
    assert to_abs(0, 0, s) == (25, 40)
    assert to_abs(639, 399, s) == (32742, 32727)
    with pytest.raises(LoudFailure):
        to_abs(640, 0, s)  # a physical pixel, not a logical one


def test_to_abs_at_fractional_scale() -> None:
    s = Screen.from_monitor({"width": 1280, "height": 800, "scale": 1.6})  # logical 800x500
    assert to_abs(0, 0, s) == (20, 32)
    assert to_abs(799, 499, s) == (32747, 32735)
    with pytest.raises(LoudFailure):
        to_abs(800, 0, s)
    # A scale that does not divide the resolution still stays in range.
    odd = Screen.from_instance("1280x800", 1.5)
    ax, ay = to_abs(853, 533, odd)
    assert ax <= pointer.ABS_MAX and ay <= pointer.ABS_MAX


def test_abs_value_maps_back_to_the_same_pixel() -> None:
    for scale in (1.0, 1.25, 1.5, 2.0):
        s = Screen.from_instance("1280x800", scale)
        for x in (0, 1, 100, int(s.width) - 1):
            ax, _ = to_abs(x, 0, s)
            assert int(ax / (pointer.ABS_MAX + 1) * s.width) == x


# --- QMP payloads ---


def test_move_events() -> None:
    assert pointer.move_events(640, 400, Screen(1280, 800)) == [
        {"type": "abs", "data": {"axis": "x", "value": 16396}},
        {"type": "abs", "data": {"axis": "y", "value": 16404}},
    ]


def test_button_event_and_unknown_button() -> None:
    assert pointer.button_event("right", True) == btn("right", True)
    with pytest.raises(LoudFailure):
        pointer.button_event("wheel-up", True)


def test_wheel_events() -> None:
    assert pointer.wheel_events("up") == [btn("wheel-up", True), btn("wheel-up", False)]
    assert pointer.wheel_events("down") == [btn("wheel-down", True), btn("wheel-down", False)]


def test_scroll_direction() -> None:
    assert pointer.scroll_direction(-3) == ("up", 3)
    assert pointer.scroll_direction(2) == ("down", 2)


def test_click_sends_down_then_up() -> None:
    q = FakeQmp()
    pointer.click(q, "middle")
    assert q.events() == [[btn("middle", True)], [btn("middle", False)]]


def test_double_click_sends_two_clicks() -> None:
    q = FakeQmp()
    pointer.double_click(q)
    assert q.events() == [[btn("left", True)], [btn("left", False)]] * 2


def test_scroll_sends_one_wheel_step_per_count() -> None:
    q = FakeQmp()
    pointer.scroll(q, -3)
    assert q.events() == [pointer.wheel_events("up")] * 3
    q = FakeQmp()
    pointer.scroll(q, 2)
    assert q.events() == [pointer.wheel_events("down")] * 2


def test_qmp_error_is_loud() -> None:
    class Bad(FakeQmp):
        def command(self, name: str, **arguments: Any) -> dict:
            return {"error": {"desc": "no"}}

    with pytest.raises(LoudFailure, match="input-send-event"):
        pointer.click(Bad())


# --- the action ---


def test_run_pointer_moves_then_clicks() -> None:
    q = FakeQmp()
    run_pointer([{"click": [640, 400], "button": "right"}], q, Screen(1280, 800), "t")
    assert q.events() == [pointer.move_events(640, 400, Screen(1280, 800)), [btn("right", True)], [btn("right", False)]]


def test_run_pointer_down_up_and_scroll_with_at() -> None:
    q = FakeQmp()
    s = Screen(1280, 800)
    items = [{"down": "left", "at": [10, 20]}, {"move": [30, 40]}, {"up": "left"}, {"scroll": -1, "at": [50, 60]}]
    run_pointer(items, q, s, "t")
    assert q.events() == [
        pointer.move_events(10, 20, s),
        [btn("left", True)],
        pointer.move_events(30, 40, s),
        [btn("left", False)],
        pointer.move_events(50, 60, s),
        pointer.wheel_events("up"),
    ]


def test_click_true_uses_the_current_position() -> None:
    q = FakeQmp()
    run_pointer([{"click": True}, {"double": True}], q, Screen(1280, 800), "t")
    assert all(e[0]["type"] == "btn" for e in q.events())
    assert len(q.events()) == 6


def test_run_pointer_checks_position_against_the_screen() -> None:
    with pytest.raises(LoudFailure, match="outside the screen"):
        run_pointer([{"move": [2000, 5]}], FakeQmp(), Screen(1280, 800), "t")


@pytest.mark.parametrize(
    "items",
    [
        [],
        "click",
        ["click"],
        [{}],
        [{"click": [1, 2], "move": [3, 4]}],
        [{"move": [1]}],
        [{"move": [1, "a"]}],
        [{"move": True}],
        [{"click": [1, 2], "button": "wheel-up"}],
        [{"down": "side"}],
        [{"scroll": 0}],
        [{"scroll": 1.5}],
        [{"scroll": True}],
        [{"move": [1, 2], "button": "left"}],
        [{"move": [1, 2], "at": [1, 2]}],
        [{"scroll": 1, "at": [1]}],
        [{"click": [1, 2], "colour": "red"}],
        [{"click": [1, 2], "gap_ms": -1}],
        [{"sleep_ms": -5}],
    ],
)
def test_validate_pointer_rejects(items: Any) -> None:
    with pytest.raises(LoudFailure):
        validate_pointer(items)


def test_validate_pointer_accepts_every_verb() -> None:
    validate_pointer(
        [
            {"move": [1, 2]},
            {"move": [1.5, 2.5]},
            {"click": [1, 2], "button": "left", "hold_ms": 100, "gap_ms": 0},
            {"click": True, "button": "middle"},
            {"double": [1, 2]},
            {"down": "left", "at": [1, 2]},
            {"up": "left"},
            {"scroll": -3, "at": [1, 2]},
            {"scroll": 4},
            {"sleep_ms": 100},
        ]
    )


def test_validate_actions_checks_pointer_and_recurses() -> None:
    validate_actions([{"name": "a", "pointer": [{"click": [1, 2]}]}])
    with pytest.raises(LoudFailure, match=r"actions\[0\]\.pointer"):
        validate_actions([{"pointer": [{"click": "x"}]}])
    with pytest.raises(LoudFailure, match=r"do\[0\]\.pointer\[0\]"):
        validate_actions([{"repeat": 2, "do": [{"pointer": [{"scroll": 0}]}]}])


def test_pointer_actions_do_not_park_the_cursor() -> None:
    class FakeInst:
        scale = 1.0

    inst: Any = FakeInst()
    assert park_cursor_cmds(inst, 1280, 800) == ["dismissnotify", "dispatch hl.dsp.cursor.move({ x = 1279, y = 799 })"]
    assert park_cursor_cmds(inst, 1280, 800, park=False) == ["dismissnotify"]


# --- the CLI ---


class FakeInst:
    qmp_sock = Path("/nonexistent")

    def guest(self) -> None:
        return None


@pytest.fixture
def fake_vm(monkeypatch: pytest.MonkeyPatch) -> FakeQmp:
    q = FakeQmp()
    monkeypatch.setattr(cli, "load_instance", lambda name: FakeInst())
    monkeypatch.setattr(cli, "Qmp", lambda path, timeout=10: q)
    monkeypatch.setattr(cli, "screen_of", lambda inst, guest: Screen(640, 400))  # scale 2
    return q


def test_cli_move(fake_vm: FakeQmp) -> None:
    r = CliRunner().invoke(app, ["move", "100", "50", "--name", "x"])
    assert r.exit_code == 0, r.output
    assert fake_vm.events() == [pointer.move_events(100, 50, Screen(640, 400))]


def test_cli_click_with_button_and_double(fake_vm: FakeQmp) -> None:
    r = CliRunner().invoke(app, ["click", "10", "20", "--button", "right", "--double"])
    assert r.exit_code == 0, r.output
    assert fake_vm.events() == [
        pointer.move_events(10, 20, Screen(640, 400)),
        *[[btn("right", d)] for d in (True, False)] * 2,
    ]


def test_cli_click_rejects_a_bad_button(fake_vm: FakeQmp) -> None:
    r = CliRunner().invoke(app, ["click", "10", "20", "--button", "side"])
    assert r.exit_code != 0
    assert fake_vm.calls == []


def test_cli_scroll_takes_a_negative_count_and_at(fake_vm: FakeQmp) -> None:
    r = CliRunner().invoke(app, ["scroll", "-2", "--at", "5", "6"])
    assert r.exit_code == 0, r.output
    assert fake_vm.events() == [pointer.move_events(5, 6, Screen(640, 400)), *[pointer.wheel_events("up")] * 2]


def test_cli_scroll_rejects_zero(fake_vm: FakeQmp) -> None:
    assert CliRunner().invoke(app, ["scroll", "0"]).exit_code != 0


@pytest.mark.parametrize(
    "argv",
    [["move", "700", "50"], ["click", "10", "700"], ["scroll", "1", "--at", "640", "0"]],
)
def test_cli_off_screen_position_exits_with_the_setup_code(fake_vm: FakeQmp, argv: list[str]) -> None:
    r = CliRunner().invoke(app, argv)
    assert r.exit_code == EXIT_SETUP, r.output
    assert "outside the screen" in r.output
    assert fake_vm.calls == []


def test_the_pointer_action_off_screen_has_the_setup_code() -> None:
    with pytest.raises(LoudFailure, match="outside the screen") as exc:
        run_pointer([{"click": [2000, 5]}], FakeQmp(), Screen(1280, 800), "t")
    assert exc.value.code == EXIT_SETUP


# --- a scenario handle runs a pointer step ---


def test_scenario_handle_runs_a_pointer_action(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from types import SimpleNamespace

    from hyprvm.asserts import ACTIVE_QMP
    from hyprvm.scenario import Handle

    class FakeGuest:
        def query(self, what: list[str], log_fh: Any = None) -> dict:
            return {"monitors": [{"width": 1280, "height": 800, "scale": 2.0}]}

    q = FakeQmp()
    inst: Any = SimpleNamespace(name="ptr-scn", resolution="1280x800", scale=2.0)
    guest: Any = FakeGuest()
    qmp: Any = q
    g = Handle(inst, guest, qmp, tmp_path, io.StringIO(), echo=False)
    monkeypatch.setitem(ACTIVE_QMP, "ptr-scn", q)
    g.action({"pointer": [{"click": [10, 20], "button": "right"}, {"scroll": 1}]})
    screen = Screen(640, 400)
    assert q.events() == [
        pointer.move_events(10, 20, screen),
        [btn("right", True)],
        [btn("right", False)],
        pointer.wheel_events("down"),
    ]
    assert g.actions[0]["status"] == "ok"
    with pytest.raises(LoudFailure, match=r"g\.action\[0\]\.pointer"):
        g.action({"pointer": [{"click": "x"}]})

"""Mouse input through the QEMU virtio tablet. Hyprland sees real pointer events.

Coordinates are LOGICAL pixels: the same unit as `hyprctl cursorpos`, `hyprctl clients`, and the
`movecursor` dispatcher. Logical size = output resolution / scale. At scale 1 logical and physical pixels
are equal. At scale 2 the output 1280x800 has the logical size 640x400.

Hyprland can change a fractional scale to a nearby scale that gives a whole logical size. The VM scale 1.5
becomes 1.6 for 1280x800, and the logical size is 800x500. So hyprvm reads the real scale from `hyprctl monitors`
(`screen_of`). The scale of the instance is only the fallback.

The tablet is absolute. It reports 0..32767 on each axis. Hyprland maps that range to the whole layout.
With one output, `abs = (pixel + 0.5) / logical size * 32768`.
The half pixel puts the pointer in the middle of the pixel.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .common import EXIT_SETUP, EXIT_VM, LoudFailure, log_line

if TYPE_CHECKING:
    from .vm import Guest, Instance, Qmp

ABS_MAX = 32767
BUTTONS = ("left", "right", "middle")
WHEELS = {"up": "wheel-up", "down": "wheel-down"}

# Item keys. Each item holds exactly one verb. The other keys are options.
VERBS = ("move", "click", "double", "down", "up", "scroll", "sleep_ms")
OPTIONS = ("button", "at", "hold_ms", "gap_ms")

DEFAULT_HOLD_MS = 60  # a button stays down this long in a click
DEFAULT_GAP_MS = 150  # pause after an item
SETTLE_MS = 60  # pause after a move, so Hyprland updates the surface under the pointer
SCROLL_STEP_MS = 60  # pause between two wheel steps


@dataclass(frozen=True)
class Screen:
    """Logical size of the output. Built from the resolution and the scale of the VM."""

    width: float
    height: float

    @classmethod
    def from_monitor(cls, mon: dict[str, Any]) -> Screen:
        """From one entry of `hyprctl -j monitors`: physical `width` x `height` and the real `scale`."""
        w, h = float(mon["width"]), float(mon["height"])
        if int(mon.get("transform", 0)) % 2:  # rotated by 90 or 270 degrees
            w, h = h, w
        scale = float(mon.get("scale") or 1.0)
        if scale <= 0:
            raise LoudFailure(f"bad monitor scale {mon.get('scale')!r}", EXIT_VM)
        return cls(w / scale, h / scale)

    @classmethod
    def from_instance(cls, resolution: str, scale: float) -> Screen:
        w, _, h = resolution.partition("x")
        try:
            pw, ph = int(w), int(h)
        except ValueError:
            raise LoudFailure(f"bad resolution {resolution!r}: expected WxH", EXIT_SETUP) from None
        if scale <= 0:
            raise LoudFailure(f"bad scale {scale!r}: must be above 0", EXIT_SETUP)
        return cls(pw / scale, ph / scale)


def screen_of(inst: Instance, guest: Guest, log_fh: Any = None) -> Screen:
    """The logical size of the output, as Hyprland reports it. Falls back to the resolution and scale of the VM."""
    try:
        mons = guest.query(["monitors"], log_fh)["monitors"]
        if mons:
            return Screen.from_monitor(mons[0])
    except (LoudFailure, KeyError, ValueError, TypeError) as exc:
        log_line(log_fh, f"POINTER: cannot read the monitor, using the VM scale: {exc}")
    return Screen.from_instance(inst.resolution, inst.scale)


def _axis(value: float, size: float) -> int:
    return min(ABS_MAX, max(0, int((value + 0.5) / size * (ABS_MAX + 1))))


def to_abs(x: float, y: float, screen: Screen) -> tuple[int, int]:
    """Logical pixel -> QMP absolute axis values (0..32767). Raises LoudFailure outside the screen."""
    if not (0 <= x < screen.width and 0 <= y < screen.height):
        raise LoudFailure(
            f"pointer position ({x}, {y}) is outside the screen "
            f"({screen.width:.1f}x{screen.height:.1f} logical pixels)",
            EXIT_SETUP,
        )
    return _axis(x, screen.width), _axis(y, screen.height)


def move_events(x: float, y: float, screen: Screen) -> list[dict[str, Any]]:
    """The QMP `input-send-event` events that move the pointer to a logical pixel."""
    ax, ay = to_abs(x, y, screen)
    return [
        {"type": "abs", "data": {"axis": "x", "value": ax}},
        {"type": "abs", "data": {"axis": "y", "value": ay}},
    ]


def check_button(button: Any) -> str:
    if button not in BUTTONS:
        raise LoudFailure(f"unknown mouse button {button!r}: use one of {', '.join(BUTTONS)}", EXIT_SETUP)
    return str(button)


def button_event(button: str, down: bool) -> dict[str, Any]:
    return {"type": "btn", "data": {"button": check_button(button), "down": down}}


def wheel_events(direction: str) -> list[dict[str, Any]]:
    """One wheel step: the wheel button goes down and up. `direction` is `up` or `down`."""
    btn = WHEELS[direction]
    return [{"type": "btn", "data": {"button": btn, "down": d}} for d in (True, False)]


def scroll_direction(steps: int) -> tuple[str, int]:
    """A negative count scrolls up. A positive count scrolls down. Returns (direction, number of steps)."""
    return ("up", -steps) if steps < 0 else ("down", steps)


def send(qmp: Qmp, events: list[dict[str, Any]]) -> None:
    answer = qmp.command("input-send-event", events=events)
    if "error" in answer:
        raise LoudFailure(f"QMP input-send-event failed: {answer}", EXIT_VM)


def _sleep_ms(ms: float) -> None:
    time.sleep(ms / 1000.0)


def move(qmp: Qmp, screen: Screen, x: float, y: float, *, settle_ms: int = SETTLE_MS) -> None:
    send(qmp, move_events(x, y, screen))
    _sleep_ms(settle_ms)


def button_down(qmp: Qmp, button: str) -> None:
    send(qmp, [button_event(button, True)])


def button_up(qmp: Qmp, button: str) -> None:
    send(qmp, [button_event(button, False)])


def click(qmp: Qmp, button: str = "left", *, hold_ms: int = DEFAULT_HOLD_MS) -> None:
    """Press and release one button at the current pointer position."""
    button_down(qmp, button)
    _sleep_ms(hold_ms)
    button_up(qmp, button)


def double_click(qmp: Qmp, button: str = "left", *, hold_ms: int = 40, between_ms: int = 80) -> None:
    click(qmp, button, hold_ms=hold_ms)
    _sleep_ms(between_ms)
    click(qmp, button, hold_ms=hold_ms)


def scroll(qmp: Qmp, steps: int, *, step_ms: int = SCROLL_STEP_MS) -> None:
    """Turn the wheel at the current position. A negative count scrolls up. A positive count scrolls down."""
    direction, n = scroll_direction(steps)
    for i in range(n):
        send(qmp, wheel_events(direction))
        if i < n - 1:
            _sleep_ms(step_ms)


# --------------------------------------------------------------------------- #
# The `pointer` action
# --------------------------------------------------------------------------- #


def _is_num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _is_pos(v: Any) -> bool:
    return isinstance(v, list | tuple) and len(v) == 2 and all(_is_num(c) for c in v)


def validate_pointer(items: Any, where: str = "pointer") -> None:
    """Static check of a `pointer` list. Raises LoudFailure. It needs no VM."""
    if not isinstance(items, list) or not items:
        raise LoudFailure(f"{where}: pointer needs a non-empty list of items")
    for i, it in enumerate(items):
        at = f"{where}[{i}]"
        if not isinstance(it, dict):
            raise LoudFailure(f"{at}: item must be an object, got {it!r}")
        verbs = [k for k in it if k in VERBS]
        if len(verbs) != 1:
            raise LoudFailure(f"{at}: item needs exactly one of {', '.join(VERBS)}; got {sorted(it)}")
        bad = sorted(set(it) - set(VERBS) - set(OPTIONS))
        if bad:
            raise LoudFailure(f"{at}: unknown keys {bad}")
        verb = verbs[0]
        val = it[verb]
        if verb == "move" and not _is_pos(val):
            raise LoudFailure(f"{at}: move needs [x, y]")
        if verb in ("click", "double") and not (_is_pos(val) or val is True):
            raise LoudFailure(f"{at}: {verb} needs [x, y], or true for the current position")
        if verb in ("down", "up") and val not in BUTTONS:
            raise LoudFailure(f"{at}: {verb} needs a button name: {', '.join(BUTTONS)}")
        if verb == "scroll" and (not isinstance(val, int) or isinstance(val, bool) or val == 0):
            raise LoudFailure(f"{at}: scroll needs a non-zero integer (negative = up, positive = down)")
        if verb == "sleep_ms" and (not _is_num(val) or val < 0):
            raise LoudFailure(f"{at}: sleep_ms needs a number >= 0")
        if "at" in it and not _is_pos(it["at"]):
            raise LoudFailure(f"{at}: at needs [x, y]")
        if "at" in it and verb in ("move", "sleep_ms"):
            raise LoudFailure(f"{at}: at does not apply to {verb}")
        if "button" in it:
            if verb not in ("click", "double"):
                raise LoudFailure(f"{at}: button applies to click and double only")
            check_button(it["button"])
        for k in ("hold_ms", "gap_ms"):
            if k in it and (not _is_num(it[k]) or it[k] < 0):
                raise LoudFailure(f"{at}: {k} needs a number >= 0")


def run_pointer(items: list[Any], qmp: Qmp, screen: Screen, name: str, log_fh: Any = None) -> None:
    """Drive the pointer. Items (one verb each):
    {"move": [x, y]} | {"click": [x, y], "button": "left"} | {"double": [x, y]} | {"down": "left"} | {"up": "left"} |
    {"scroll": -3, "at": [x, y]} | {"sleep_ms": N}.
    `click` and `double` take `true` instead of a position to act at the current position.
    `down`, `up`, and `scroll` take an optional `at` that moves first. Options: `hold_ms`, `gap_ms`."""
    validate_pointer(items, name)
    for it in items:
        verb = next(k for k in VERBS if k in it)
        val = it[verb]
        log_line(log_fh, f"  POINTER {name}: {verb}={val!r}" + "".join(f" {k}={it[k]!r}" for k in OPTIONS if k in it))
        if verb == "sleep_ms":
            _sleep_ms(val)
            continue
        pos = val if verb in ("move", "click", "double") and val is not True else it.get("at")
        if pos is not None:
            move(qmp, screen, pos[0], pos[1])
        button = it.get("button", "left")
        hold = int(it.get("hold_ms", DEFAULT_HOLD_MS))
        if verb == "click":
            click(qmp, button, hold_ms=hold)
        elif verb == "double":
            double_click(qmp, button, hold_ms=min(hold, 40))
        elif verb == "down":
            button_down(qmp, val)
        elif verb == "up":
            button_up(qmp, val)
        elif verb == "scroll":
            scroll(qmp, val)
        _sleep_ms(it.get("gap_ms", DEFAULT_GAP_MS))

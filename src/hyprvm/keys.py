"""Keyboard input through the QEMU virtio keyboard. Hyprland sees real key events."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from .common import EXIT_SETUP, LoudFailure, log_line

if TYPE_CHECKING:
    from .vm import Qmp

_PLAIN_KEYS = {
    " ": "spc",
    "\n": "ret",
    "\t": "tab",
    "-": "minus",
    "=": "equal",
    "[": "bracket_left",
    "]": "bracket_right",
    "\\": "backslash",
    ";": "semicolon",
    "'": "apostrophe",
    "`": "grave_accent",
    ",": "comma",
    ".": "dot",
    "/": "slash",
}
_SHIFT_KEYS = {
    "_": "minus",
    "+": "equal",
    "{": "bracket_left",
    "}": "bracket_right",
    "|": "backslash",
    ":": "semicolon",
    '"': "apostrophe",
    "~": "grave_accent",
    "<": "comma",
    ">": "dot",
    "?": "slash",
    "!": "1",
    "@": "2",
    "#": "3",
    "$": "4",
    "%": "5",
    "^": "6",
    "&": "7",
    "*": "8",
    "(": "9",
    ")": "0",
}
KEY_ALIASES = {
    "super": "meta_l",
    "win": "meta_l",
    "mod4": "meta_l",
    "ctrl": "ctrl",
    "control": "ctrl",
    "enter": "ret",
    "return": "ret",
    "space": "spc",
    "escape": "esc",
    "esc": "esc",
    "alt": "alt",
    "shift": "shift",
    "tab": "tab",
    "backspace": "backspace",
    "left": "left",
    "right": "right",
    "up": "up",
    "down": "down",
}


def char_chord(ch: str) -> list[str]:
    """QMP qcodes that type one character on a US keyboard."""
    if ch in _PLAIN_KEYS:
        return [_PLAIN_KEYS[ch]]
    if ch in _SHIFT_KEYS:
        return ["shift", _SHIFT_KEYS[ch]]
    if ch.isascii() and ch.isalpha():
        return ["shift", ch.lower()] if ch.isupper() else [ch]
    if ch.isascii() and ch.isdigit():
        return [ch]
    raise LoudFailure(f"cannot type {ch!r} (US keys only)", EXIT_SETUP)


def parse_chord(spec: str) -> list[str]:
    """`"super+shift+h"` -> QMP qcodes. Names in KEY_ALIASES are mapped. Other names are qcodes (`h`, `spc`, `f2`)."""
    return [KEY_ALIASES.get(x.lower(), x.lower()) for x in spec.split("+") if x]


def run_input(items: list[Any], qmp: Qmp, name: str, log_fh) -> None:
    """Drive the keyboard. Items: {"keys": "super+Return"} (one chord) | {"keys": ["ctrl+w", "v"]} (chords in order) |
    {"type": "text"} | {"sleep_ms": N}. Every key goes through QEMU, so Hyprland sees real keyboard events."""
    for it in items:
        if not isinstance(it, dict):
            raise LoudFailure(f"{name}: input item must be a dict, got {it!r}", EXIT_SETUP)
        if "sleep_ms" in it:
            time.sleep(it["sleep_ms"] / 1000.0)
        if "keys" in it:
            chords = [it["keys"]] if isinstance(it["keys"], str) else list(it["keys"])
            for ch in chords:
                keys = parse_chord(ch)
                log_line(log_fh, f"  KEYS {name}: {'+'.join(keys)}")
                qmp.send_key(keys, int(it.get("hold_ms", 80)))
                time.sleep(it.get("gap_ms", 250) / 1000.0)
        if "type" in it:
            log_line(log_fh, f"  TYPE {name}: {it['type'][:60]!r}")
            for ch in it["type"]:
                qmp.send_key(char_chord(ch), int(it.get("hold_ms", 25)))
                time.sleep(it.get("char_ms", 40) / 1000.0)
            time.sleep(it.get("gap_ms", 250) / 1000.0)


def press(qmp: Qmp, combos: list[str], *, hold_ms: int = 80, gap_ms: int = 250, log_fh: Any = None) -> None:
    """Press each combo in order (for example `super+t`). A combo is a `+` list of key names."""
    for combo in combos:
        keys = parse_chord(combo)
        if not keys:
            raise LoudFailure(f"empty key combo {combo!r}", EXIT_SETUP)
        if log_fh is not None:
            log_line(log_fh, f"KEYS: {'+'.join(keys)}")
        qmp.send_key(keys, hold_ms)
        time.sleep(gap_ms / 1000.0)


def type_text(qmp: Qmp, text: str, *, hold_ms: int = 25, char_ms: int = 40, log_fh: Any = None) -> None:
    """Type text on a US keyboard layout."""
    if log_fh is not None:
        log_line(log_fh, f"TYPE: {text[:60]!r}")
    for ch in text:
        qmp.send_key(char_chord(ch), hold_ms)
        time.sleep(char_ms / 1000.0)

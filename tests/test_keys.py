import pytest

from hyprvm.common import LoudFailure
from hyprvm.keys import char_chord, parse_chord


def test_parse_chord_maps_aliases() -> None:
    assert parse_chord("super+t") == ["meta_l", "t"]
    assert parse_chord("Super+Shift+Return") == ["meta_l", "shift", "ret"]
    assert parse_chord("ctrl+alt+f2") == ["ctrl", "alt", "f2"]


def test_parse_chord_keeps_unknown_names_as_qcodes() -> None:
    assert parse_chord("pgup") == ["pgup"]


def test_char_chord() -> None:
    assert char_chord("a") == ["a"]
    assert char_chord("A") == ["shift", "a"]
    assert char_chord("5") == ["5"]
    assert char_chord(" ") == ["spc"]
    assert char_chord("!") == ["shift", "1"]
    assert char_chord("/") == ["slash"]


def test_char_chord_rejects_non_us() -> None:
    with pytest.raises(LoudFailure):
        char_chord("é")

import pytest

from hyprvm.actions import check_condition, default_actions, validate_actions
from hyprvm.common import LoudFailure


def test_default_actions_spell_per_flavour() -> None:
    assert default_actions(lua=False)[1]["dispatch"] == "movefocus l"
    assert "hl.dsp.focus" in default_actions(lua=True)[1]["dispatch"]


def test_check_condition_clients() -> None:
    st = {
        "clients": [{"class": "kitty", "mapped": True, "title": "t", "initialTitle": "t", "workspace": {"id": 1}}] * 2
    }
    ok, _ = check_condition({"clients": {"class": "kitty", "count": 2}}, st, "")
    assert ok
    ok, _ = check_condition({"clients": {"class": "kitty", "count": 3}}, st, "")
    assert not ok
    ok, _ = check_condition({"clients": {"class": "kitty", "count": 1, "exact": True}}, st, "")
    assert not ok
    ok, _ = check_condition({"clients": {"class": "kitty", "count": 1, "titled": True}}, st, "")
    assert not ok  # the title did not change


def test_check_condition_layer_and_active() -> None:
    st = {
        "layers": {"m": {"levels": {"2": [{"namespace": "my-bar"}]}}},
        "activewindow": {"address": "0x2", "floating": True},
    }
    assert check_condition({"layer": "bar"}, st, "")[0]
    assert not check_condition({"layer": "bar", "absent": True}, st, "")[0]
    assert check_condition({"activewindow_changed": True}, st, "0x1")[0]
    assert not check_condition({"activewindow_changed": True}, st, "0x2")[0]
    assert check_condition({"active": {"floating": True}}, st, "")[0]


def test_check_condition_rejects_unknown() -> None:
    with pytest.raises(LoudFailure):
        check_condition({"bogus": 1}, {}, "")


def test_validate_actions() -> None:
    validate_actions([{"name": "a", "assert": [{"kind": "hypr_alive"}]}])
    with pytest.raises(LoudFailure):
        validate_actions([{"name": "a", "assert": [{"kind": "nope"}]}])
    with pytest.raises(LoudFailure):
        validate_actions([{"name": "a", "repeat": 0, "do": []}])
    with pytest.raises(LoudFailure):
        validate_actions([{"name": "a", "visible": {"layer": "("}}])

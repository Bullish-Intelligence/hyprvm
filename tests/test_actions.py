from pathlib import Path

import pytest

from hyprvm.actions import check_condition, default_actions, validate_actions
from hyprvm.common import LoudFailure


def test_default_actions_are_lua() -> None:
    assert "hl.dsp.focus" in default_actions()[1]["dispatch"]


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


def wait_error(wait: object) -> str:
    with pytest.raises(LoudFailure) as exc:
        validate_actions([{"name": "w", "wait": wait}])
    return str(exc.value)


def test_validate_actions_accepts_every_wait_kind() -> None:
    validate_actions(
        [
            {
                "name": "w",
                "wait": [
                    {"clients": {"class": "kitty", "count": 2, "workspace": 1, "titled": True, "exact": False}},
                    {"layer": "bar", "exclude": "shield", "absent": True, "timeout_s": 5},
                    {"client": "kitty", "absent": False},
                    {"activewindow_changed": True},
                    {"active": {"floating": True, "workspace": 2, "class": "kitty", "x_min": 100, "w_max": 900.5}},
                    {"hypr_ready": True},
                    {"cmd": "true", "stdout_contains": "x"},
                ],
            },
            {"name": "d", "wait": {"clients": {"class": "kitty"}}},
        ]
    )
    validate_actions(default_actions())


def test_wait_clients_as_a_number_is_a_schema_error() -> None:
    msg = wait_error([{"clients": 2}])
    assert "actions[0].wait[0]: clients must be an object with a `class` string" in msg
    assert "got 2" in msg


def test_wait_clients_checks_the_inner_keys() -> None:
    assert "`class` string" in wait_error({"clients": {"count": 2}})
    assert "unknown clients key(s) ['cnt']" in wait_error({"clients": {"class": "k", "cnt": 2}})
    assert "clients.count must be a whole number" in wait_error({"clients": {"class": "k", "count": "2"}})
    assert "clients.count must be a whole number" in wait_error({"clients": {"class": "k", "count": True}})
    assert "clients.titled must be true or false" in wait_error({"clients": {"class": "k", "titled": 1}})


def test_wait_other_kinds_check_their_values() -> None:
    assert "layer must be a string" in wait_error({"layer": 3})
    assert "client must be a string" in wait_error({"client": ["kitty"]})
    assert "activewindow_changed must be true or false" in wait_error({"activewindow_changed": "yes"})
    assert "hypr_ready must be true or false" in wait_error({"hypr_ready": 1})
    assert "active must be a non-empty object" in wait_error({"active": True})
    assert "unknown active key 'color'" in wait_error({"active": {"color": 1}})
    assert "active.x_min must be a number" in wait_error({"active": {"x_min": "100"}})
    assert "only x, y, w, h take _min and _max" in wait_error({"active": {"floating_min": 1}})
    assert "cmd must be a non-empty string" in wait_error({"cmd": ""})
    assert "stdout_contains must be a string" in wait_error({"cmd": "true", "stdout_contains": 1})
    assert "timeout_s must be a positive number" in wait_error({"hypr_ready": True, "timeout_s": "5"})
    assert "absent must be true or false" in wait_error({"layer": "x", "absent": "no"})


def test_wait_rejects_bad_shapes_and_unknown_keys() -> None:
    assert "no wait kind in ['bogus']" in wait_error({"bogus": 1})
    assert "unknown key(s) ['absent']" in wait_error({"hypr_ready": True, "absent": True})
    assert "must be an object" in wait_error(["kitty"])


def test_g_action_validates_wait_too() -> None:
    from types import SimpleNamespace
    from typing import Any, cast

    from hyprvm.scenario import Handle

    g = Handle(cast(Any, SimpleNamespace(name="vm")), cast(Any, None), cast(Any, None), Path("."), None, echo=False)
    with pytest.raises(LoudFailure, match="clients must be an object"):
        g.action({"wait": [{"clients": 2}]})

"""W66 (lane-b): the Control Center's Lift HALT never pretends to un-halt mainnet while the fleet's GLOBAL_HALT holds it.

Since #665 the funded mainnet loop holds on state/paper/GLOBAL_HALT (the phone / fleet kill) as on its own state/mainnet/HALT. Lift HALT
(mainnet.halt value=false) used to remove state/mainnet/HALT and answer ok while the loop stayed held, and this panel must never remove
GLOBAL_HALT (that un-halts the whole Stage 1 fleet). Now, while GLOBAL_HALT is present (or cannot be looked at), the lift is refused with a
message naming the file and that it is fleet-wide, audited, and state/mainnet/HALT is kept. Setting HALT is never refused. View-only links
stay 403 on the action, and a viewer's /api/mainnet carries only "halt", never which file holds it.
Temporary state folders only (the test_app fixtures): nothing here touches the real state/ or the network."""
from __future__ import annotations

import json
import os

import pytest

from apex.app import controls as C
from apex.app import data as D
from apex.live import mainnet as M
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401  (pytest fixtures)

OWNER_POST = {"X-APEX-Token": TOKEN, "Content-Type": "application/json"}


def _paths(root):
    return root / "state" / "mainnet" / "HALT", root / "state" / "paper" / "GLOBAL_HALT"


def _global_halt(root):
    gh = _paths(root)[1]
    gh.parent.mkdir(parents=True, exist_ok=True)
    gh.write_text('{"scope":"GLOBAL_ALL"}\n', encoding="utf-8")
    return gh


def _audit(root) -> list[dict]:
    return [json.loads(x) for x in (root / "state" / "app" / "audit.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]


@pytest.fixture(autouse=True)
def _no_a8(monkeypatch):
    monkeypatch.delenv("APEX_A8_CONFIRM_LIFT", raising=False)


def test_lift_is_refused_and_audited_while_global_halt_holds_the_loop(root):
    halt, gh = _paths(root)
    assert C.execute("mainnet.halt", {"value": True}, client="owner")["ok"] and halt.exists()
    _global_halt(root)
    res = C.execute("mainnet.halt", {"value": False}, client="owner")
    assert res["ok"] is False and res["error"] == C.GLOBAL_HALT_LIFT_REFUSED
    assert "state/paper/GLOBAL_HALT" in res["error"] and "fleet" in res["error"] and "Stage 1" in res["error"]
    assert halt.exists() and gh.exists()                                   # nothing removed: neither the loop's HALT nor the fleet's
    last = _audit(root)[-1]
    assert last["action"] == "mainnet.halt" and last["ok"] is False and last["params"] == {"value": False}
    assert last["error"] == C.GLOBAL_HALT_LIFT_REFUSED and last["client"] == "owner"


def test_lift_with_only_global_halt_is_refused_and_writes_nothing(root):
    halt, gh = _paths(root)
    _global_halt(root)
    res = C.execute("mainnet.halt", {"value": False})
    assert res["ok"] is False and res["error"] == C.GLOBAL_HALT_LIFT_REFUSED
    assert not halt.exists() and gh.exists()


def test_setting_halt_is_never_refused_under_global_halt(root):
    halt, gh = _paths(root)
    _global_halt(root)
    res = C.execute("mainnet.halt", {"value": True})
    assert res["ok"] is True and halt.exists() and gh.exists() and res["result"]["after"] is True
    assert C.execute("mainnet.halt", {"value": True})["ok"] is True       # idempotent
    assert C.execute("mainnet.flatten", {"value": True, "confirm": "FLATTEN MAINNET"})["ok"] is True   # FLATTEN untouched too


def test_the_typed_lift_phrase_does_not_bypass_the_refusal(root, monkeypatch):
    monkeypatch.setenv("APEX_A8_CONFIRM_LIFT", "1")
    halt, gh = _paths(root)
    assert C.execute("mainnet.halt", {"value": True})["ok"]
    _global_halt(root)
    res = C.execute("mainnet.halt", {"value": False, "confirm": "LIFT HALT MAINNET"})
    assert res["ok"] is False and res["error"] == C.GLOBAL_HALT_LIFT_REFUSED and halt.exists() and gh.exists()


def test_lift_works_again_once_global_halt_is_gone(root):
    halt, gh = _paths(root)
    assert C.execute("mainnet.halt", {"value": True})["ok"]
    _global_halt(root)
    assert C.execute("mainnet.halt", {"value": False})["ok"] is False
    gh.unlink()                                                             # the owner lifted it on the host
    res = C.execute("mainnet.halt", {"value": False})
    assert res["ok"] is True and not halt.exists() and res["result"]["before"] is True


def test_an_unreadable_global_halt_path_fails_closed(root, monkeypatch):
    halt, gh = _paths(root)
    assert C.execute("mainnet.halt", {"value": True})["ok"]
    real_stat = os.stat

    def stat(p, *a, **k):
        if os.fspath(p).replace("\\", "/").endswith("state/paper/GLOBAL_HALT"):
            raise PermissionError(13, "denied")
        return real_stat(p, *a, **k)

    monkeypatch.setattr(M.os, "stat", stat)
    res = C.execute("mainnet.halt", {"value": False})
    assert res["ok"] is False and res["error"] == C.GLOBAL_HALT_LIFT_REFUSED and halt.exists()


@pytest.mark.parametrize("value", ["false", 0, None, [], "true"])
def test_non_boolean_values_are_still_refused_first(root, value):
    halt, _ = _paths(root)
    assert C.execute("mainnet.halt", {"value": True})["ok"]
    _global_halt(root)
    res = C.execute("mainnet.halt", {"value": value})
    assert res["ok"] is False and res["error"] == "value must be true or false" and halt.exists()


def test_http_owner_gets_the_refusal_and_a_view_only_link_gets_403(server, phones, root):
    R, v, tok = phones
    halt, gh = _paths(root)
    assert C.execute("mainnet.halt", {"value": True})["ok"]
    _global_halt(root)
    code, out, _ = _req(server, "/api/control", "POST", {"action": "mainnet.halt", "params": {"value": False}}, OWNER_POST)
    body = json.loads(out)
    assert code == 400 and body["ok"] is False and body["error"] == C.GLOBAL_HALT_LIFT_REFUSED      # a refused control is 400
    for params in ({"value": False}, {"value": True}):
        code, out, _ = _req(server, "/api/control", "POST", {"action": "mainnet.halt", "params": params},
                            {"X-APEX-Token": tok, "Content-Type": "application/json"})
        assert code == 403 and "view-only" in json.loads(out)["error"], params
    assert halt.exists() and gh.exists()
    assert all(e.get("client") != "viewer" or not e.get("ok") for e in _audit(root))


def test_a_viewer_mainnet_payload_says_halted_but_never_which_file(server, phones, monkeypatch):
    R, v, tok = phones
    payload = {"halt": True, "halt_own": False, "global_halt": True, "halt_by": ["state/paper/GLOBAL_HALT"], "flatten": False,
               "armed": None, "config": {"cap_usd": 5000}, "arm_phrase": "ARM MAINNET $5,000"}
    monkeypatch.setattr(D, "mainnet", lambda: dict(payload))
    code, out, _ = _req(server, "/api/mainnet", headers={"X-APEX-Token": tok})
    viewer = json.loads(out)
    assert code == 200 and viewer["halt"] is True and viewer["flatten"] is False
    for k in ("halt_own", "global_halt", "halt_by", "arm_phrase", "cap_usd"):
        assert k not in viewer and k not in viewer.get("config", {}), k
    assert "GLOBAL_HALT" not in out.decode("utf-8")
    code, out, _ = _req(server, "/api/mainnet", headers={"X-APEX-Token": TOKEN})
    owner = json.loads(out)
    assert code == 200 and owner["global_halt"] is True and owner["halt_by"] == ["state/paper/GLOBAL_HALT"]

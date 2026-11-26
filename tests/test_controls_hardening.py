"""W2-E: the Control Center's controls fail closed on NaN/Inf/bool/out-of-range input, the gear glide never writes a non-finite or
out-of-range gear, view-only links stay 403 on owner-only routes and every POST, and risk reductions are never blocked.
Temporary state folders only (the test_app fixtures): nothing here touches the real state/ or the network."""
from __future__ import annotations

import datetime as dt
import json
import math

import pytest

from apex.app import controls as C
from apex.app import data as D
from apex.app import server as S
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401  (pytest fixtures)

BAD_NUMBERS = [float("nan"), float("inf"), float("-inf"), "nan", "inf", "-Infinity", "1e309", 10 ** 400, True, False, None, [], {}, "x"]


def _gear(root) -> str:
    return (root / "state" / "testnet" / "gear.txt").read_text().strip()


def _at(h: int, m: int) -> dt.datetime:
    return dt.datetime(2026, 11, 20, h, m, tzinfo=dt.timezone.utc)


# ------------------------------------------------------------------------------------------------ gear and gear glide
@pytest.mark.parametrize("bad", BAD_NUMBERS + [0.999, 5.0001, -1, 0])
def test_gear_and_glide_refuse_non_finite_bool_and_out_of_range(root, bad):
    for action in ("testnet.gear", "testnet.gear_glide"):
        res = C.execute(action, {"value": bad})
        assert not res["ok"], (action, bad)
        assert _gear(root) == "2"
        assert not (D.TESTNET / C.GEAR_TARGET).exists() and not (D.TESTNET / "FORCE").exists()


@pytest.mark.parametrize("on_disk", ["inf", "-inf", "nan", "1e309", "7", "0", "-3", "garbage", ""])
def test_glide_step_from_a_corrupt_gear_file_writes_a_finite_gear(root, on_disk):
    (D.TESTNET / "gear.txt").write_text(on_disk + "\n", encoding="utf-8")
    res = C.execute("testnet.gear_glide", {"value": 4})
    assert res["ok"]
    g = float(_gear(root))
    assert math.isfinite(g) and g == 2.0                         # the copy reads it as 1, so the first step is 1 -> 2, never inf/nan


@pytest.mark.parametrize("target", ["inf", "nan", "-inf", "1e309", "9", "0", "true", "x"])
def test_glide_tick_drops_a_tampered_target_instead_of_walking_the_gear(root, target):
    (D.TESTNET / "gear.txt").write_text("5\n", encoding="utf-8")
    (D.TESTNET / C.GEAR_TARGET).write_text(target + "\n", encoding="utf-8")
    for h in range(6):
        assert C.gear_glide_tick(_at(h, 40)) is None
    assert _gear(root) == "5" and not (D.TESTNET / C.GEAR_TARGET).exists()


def test_glide_step_itself_refuses_a_non_finite_target(root):
    for t in (float("inf"), float("nan"), True, 6.0, 0.0, "3"):
        assert C._glide_step(_at(1, 40), t) is None
    assert _gear(root) == "2" and not (D.TESTNET / "FORCE").exists()


def test_glide_steps_stay_inside_one_to_five(root):
    (D.TESTNET / "gear.txt").write_text("4.5\n", encoding="utf-8")
    assert C.execute("testnet.gear_glide", {"value": 5})["ok"]
    assert _gear(root) == "5"
    assert C.execute("testnet.gear", {"value": "2.5"})["ok"] and _gear(root) == "2.5"     # a numeric string still sets it


# ------------------------------------------------------------------------------------------------ book commands
@pytest.mark.parametrize("bad", BAD_NUMBERS + [-0.01, 2.01])
def test_size_multiplier_refuses_non_finite_bool_and_out_of_range(root, bad):
    res = C.execute("book.command", {"target": "fund", "value": {"cmd": "size_multiplier", "value": bad}})
    assert not res["ok"], bad
    assert not list((root / "state" / "fund" / "control" / "commands").glob("*.json"))


@pytest.mark.parametrize("bad", [True, False, 2.7, float("inf"), float("nan"), "2.5", 6, -1, [], "x"])
def test_circuit_level_refuses_bool_fraction_and_non_finite_cleanly(root, bad):
    res = C.execute("book.command", {"target": "fund", "value": {"cmd": "circuit_level", "level": bad}})
    assert not res["ok"] and res["error"] == "level must be 0..5 or null", bad
    assert not list((root / "state" / "fund" / "control" / "commands").glob("*.json"))


@pytest.mark.parametrize("good,want", [(3, 3), (3.0, 3), ("4", 4), (None, None), (0, 0)])
def test_circuit_level_still_accepts_integral_levels(root, good, want):
    res = C.execute("book.command", {"target": "fund", "value": {"cmd": "circuit_level", "level": good}})
    assert res["ok"] and res["result"]["command"]["level"] == want


# ------------------------------------------------------------------------------------------------ reductions are never blocked
def test_halt_flatten_and_disarm_reductions_pass_without_extra_gates(root, monkeypatch, tmp_path):
    monkeypatch.delenv("APEX_A8_CONFIRM_LIFT", raising=False)
    d = root / "state" / "hl_core_exec" / "stack_max"
    assert C.execute("runner.halt", {"target": "stack_max", "value": True})["ok"] and (d / "HALT").exists()     # no phrase asked
    assert C.execute("runner.flatten", {"target": "stack_max", "value": True, "confirm": "FLATTEN stack_max"})["ok"]
    assert (d / "FLATTEN").exists()
    for bad in ("true", 1, None, float("nan")):                  # truthiness never sets or lifts a flag
        assert not C.execute("runner.halt", {"target": "stack_max", "value": bad})["ok"]
    assert (d / "HALT").exists()

    class FakeMainnet:
        HALT, FLATTEN = tmp_path / "mn" / "HALT", tmp_path / "mn" / "FLATTEN"
        disarmed = 0

        @staticmethod
        def disarm(by):
            FakeMainnet.disarmed += 1
            return True

    monkeypatch.setattr(C, "_mn", lambda: FakeMainnet)
    assert C.execute("mainnet.halt", {"value": True})["ok"] and FakeMainnet.HALT.exists()            # instant, no phrase
    assert C.execute("mainnet.disarm", {})["ok"] and FakeMainnet.disarmed == 1                       # no phrase, safe level
    assert C.execute("mainnet.flatten", {"value": True, "confirm": "FLATTEN MAINNET"})["ok"] and FakeMainnet.FLATTEN.exists()
    assert C.execute("book.command", {"target": "fund", "value": {"cmd": "flatten_all"}, "confirm": "FLATTEN fund"})["ok"]
    assert not C.execute("mainnet.halt", {"value": "false"})["ok"] and FakeMainnet.HALT.exists()     # a string never lifts it


# ------------------------------------------------------------------------------------------------ viewer isolation (HTTP)
def test_view_only_link_gets_403_on_every_owner_only_route_and_post(server, phones):
    R, v, tok = phones
    for path in S.OWNER_ONLY + ("/api/phone",):
        code, out, _ = _req(server, path, headers={"X-APEX-Token": tok})
        assert code == 403, path
        assert TOKEN.encode() not in out
    for path, body in (("/api/control", {"action": "mainnet.disarm", "params": {}}),
                       ("/api/control", {"action": "testnet.gear", "params": {"value": 3}}),
                       ("/api/pods/control", {"stack_id": "x", "halted": True}),
                       ("/api/shutdown", {"restart": True})):
        code, out, _ = _req(server, path, "POST", body, {"X-APEX-Token": tok, "Content-Type": "application/json"})
        assert code == 403 and "view-only" in json.loads(out)["error"], path
    assert (D.TESTNET / "gear.txt").read_text().strip() == "2"


def test_owner_preview_as_viewer_cannot_act(server):
    code, out, _ = _req(server, "/api/control", "POST", {"action": "testnet.gear", "params": {"value": 3}},
                        {"X-APEX-Token": TOKEN, "Content-Type": "application/json", "X-APEX-View-As": "viewer"})
    assert code == 403 and "read-only" in json.loads(out)["error"]
    assert (D.TESTNET / "gear.txt").read_text().strip() == "2"


def test_owner_post_with_json_infinity_is_refused_by_the_control(server):
    raw = b'{"action": "testnet.gear", "params": {"value": Infinity}}'          # json.loads accepts the token: the control must refuse it
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{server.port}/api/control", data=raw, method="POST",
                                 headers={"Host": f"127.0.0.1:{server.port}", "X-APEX-Token": TOKEN, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            code, out = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, out = e.code, e.read()
    assert code == 400 and not json.loads(out)["ok"]
    assert (D.TESTNET / "gear.txt").read_text().strip() == "2"

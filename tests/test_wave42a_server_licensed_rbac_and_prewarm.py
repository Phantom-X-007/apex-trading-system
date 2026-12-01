"""Wave 42-A: the server-enforced APEX TERMINAL (licensed) wire firewall, complete ?v= cache-busting, and the War Room / DDQ boot prewarm.

A licensed link (a team link whose viewers.json record has role "licensed" or edition "terminal") reads only the commercial GET routes,
each through for_licensed(), and can never act; any link asking for the edition (?edition=terminal / X-APEX-Edition: terminal) gets the
same projection; the owner without the edition is unchanged; and the owner's HALT, FLATTEN and disarm are never blocked by it.
"""
from __future__ import annotations

import copy
import inspect
import json
import re
import threading
import time
import types
import urllib.request

import pytest

from apex.app import apex2_data as A2
from apex.app import arsenal_data as ARD
from apex.app import client_sdk as SDK
from apex.app import controls as C
from apex.app import data as D
from apex.app import ddq_packager as DDQ_MOD
from apex.app import licensing as LIC
from apex.app import remote as R_MOD
from apex.app import server as S
from apex.app import stream as ST
from apex.app import war_room_data as WRD_MOD
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401
from tests.test_stream import Fake, _account, _poller

ADDR = "0x" + "ab12" * 10
PROPRIETARY = ("frontier_engines_v22_1", "cross_desk_alpha_bridge", "intafaced_mm_desk", "tail_hedge_plan", "internal_prop_lab",
               "live_launch_hub", "ledger", "runners", "alerts", "alert_triage", "accounts", "loops", "skew_arb_signal", "backtest_summary")
OWNER_POST = {"X-APEX-Token": TOKEN, "Content-Type": "application/json"}
RESTRICTED = ("/api/admin/control-plane", "/api/controls", "/api/services", "/api/logs", "/api/audit", "/api/account/raw", "/api/mainnet",
              "/api/war-room", "/api/ddq", "/api/arsenal", "/api/predictions", "/api/venues/connectivity", "/api/testnet", "/api/runners",
              "/api/desk", "/api/cockpit", "/api/phone", "/api/kill_status", "/api/no-such-route")


def _wait(pred, s=5.0):
    end = time.monotonic() + s
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _owner_overview(root) -> dict:
    return {
        "now": "2026-12-01T00:00:00+00:00",
        "runners": [{"name": "stack_max", "equity": 10040}],
        "testnet": {"equity": 1000, "runner": "stack_max"},
        "mainnet": {"armed": False, "cap_usd": 500, "address": ADDR},
        "alerts": [{"text": "margin"}],
        "alert_triage": {"live": [{"id": 1}]},
        "loops": [{"name": "fast_watch", "running": True}],
        "machine": {"root": str(root), "disk_free_gb": 10},
        "frontier_engines_v22_1": {"engines": 9, "cross_desk_alpha_bridge": {"edge": 1}},
        "notices": [f"see {root}/state/mainnet/book/positions.json"],
        "intel_workbench": {"alert_triage": {"live": []}, "intel_summary": {"master_desks_board": {
            "internal_prop_lab": {"x": 1}, "usd_rate_map": _rate_map_with_policy()}}},
    }


RATE_POLICY = ("allow_new_borrowing", "lend_into_spike", "sleeve_leverage_multiplier", "rate_edge_min_pct", "clears_rate_arb_bar",
               "net_rate_edge_pct", "box_stress_bp", "box_stress_regime", "cost_drag_apr_pct", "highlight", "quote_id")


def _rate_map_with_policy() -> dict:
    """The rate map as data._sanitize_master_desks_board hands it to the owner: public quotes beside the desk's own policy."""
    return {"status": "OK", "feed_backed": True, "cheapest_borrow_venue": "aave", "cheapest_borrow_instrument": "USDC",
            "cheapest_borrow_apr_pct": 4.1, "highest_yield_venue": "hyperliquid", "highest_yield_instrument": "USDC lend",
            "highest_yield_apr_pct": 9.2, "net_rate_edge_pct": 5.1, "rate_edge_min_pct": 4.0, "clears_rate_arb_bar": True,
            "box_stress_bp": 12.0, "box_stress_regime": "CALM", "allow_new_borrowing": True, "lend_into_spike": False,
            "sleeve_leverage_multiplier": 1.5, "valid_box_count": 3, "valid_rate_count": 9,
            "rows": [{"rank": 1, "quote_id": "q-internal-7", "category": "lend", "venue": "aave", "instrument": "USDC", "tenor": "open",
                      "mid_apr_pct": 4.3, "borrow_apr_pct": 4.1, "lend_carry_apr_pct": 3.9, "cost_drag_apr_pct": 0.2,
                      "available_liquidity_usd": 1e9, "is_offshore": False, "highlight": f"CHEAPEST {ADDR}"}]}


PUBLIC_RATE_MAP = {"status": "OK", "feed_backed": True, "cheapest_borrow_venue": "aave", "cheapest_borrow_instrument": "USDC",
                   "cheapest_borrow_apr_pct": 4.1, "highest_yield_venue": "hyperliquid", "highest_yield_instrument": "USDC lend",
                   "highest_yield_apr_pct": 9.2,
                   "rows": [{"rank": 1, "category": "lend", "venue": "aave", "instrument": "USDC", "tenor": "open", "mid_apr_pct": 4.3,
                             "borrow_apr_pct": 4.1, "lend_carry_apr_pct": 3.9, "available_liquidity_usd": 1e9, "is_offshore": False}]}


def _owner_apex2(root) -> dict:
    return {
        "at": "2026-12-01T00:00:00+00:00", "trials": 320, "runners": {"stack": ["stack_max"]},
        "ledger": {"head": "abc", "lines": 4}, "accounts": {"mainnet": {"address": ADDR, "equity": 1.0}},
        "stops": {"mainnet": {"error": f"refused for {ADDR}"}}, "oms_switches": {"on": []}, "intafaced_mm": {"quotes": 3},
        "evidence_sizing": {"x": 1}, "clone_groups": [["a", "b"]],
        "cross_venue_matrix": {"source": f"{root}/data/venues/funding", "venues": [{"venue": "hyperliquid", "fresh": True}], "spreads": []},
        "themes": [{"id": "apex-ember"}],
    }


def _stream_snapshot(root) -> dict:
    row = lambda px: {"prev": px, "mark": px, "vol": 1e9, "fr": 0.0001, "oi": 5.0}
    return {
        "v": 1, "ok": True, "at": 1, "seq": 7, "poll_s": 2, "app_version": "22.1.0",
        "grand_main": {"internal_prop_lab": {"x": 1}},
        "mids": {"testnet": {"SOL": 70.0}, "mainnet": {"BTC": 60000.0, "ETH": 2000.0, "PEPE": 0.00001}},
        "mids_at": {"testnet": 5, "mainnet": 6}, "ctx_at": {"testnet": 7, "mainnet": 8},
        "ctx": {"testnet": {"SOL": row(70.0)}, "mainnet": {"BTC": row(60000.0), "ETH": row(2000.0), "PEPE": row(0.00001)}},
        "movers24": {"up": [{"coin": "BTC", "ch": 0.01, "px": 60000.0, "vol": 1e9}], "down": [], "of": 2},
        "top": ["BTC", "ETH"],
        "accounts": {"mainnet": {"equity": 123.0, "open": [{"coin": "PEPE"}], "address": ADDR}},
        "alerts": [{"text": "x"}], "alert_triage_counts": {"live": 1}, "loops": [{"name": "fast_watch"}],
        "heart": {"fund": {"running": True}}, "errors": {"x": f"{root}/state/x.json"},
        "clock": {"funding_next_ms": 1_764_547_200_000, "funding_rule": "hourly",
                  "passes": [{"name": "fund", "next_ms": 1, "rule": "APEX fund task (scripts/install_all_tasks.ps1)"}]},
        "streams": 1,
    }


def _clean_json(out, root) -> str:
    s = json.dumps(out, sort_keys=True)
    assert ADDR not in s and str(root) not in s and str(root).replace("\\", "/") not in s and "state/" not in s and "state\\\\" not in s
    assert LIC.ip_firewall_violations(out, "terminal") == []
    return s


# ------------------------------------------------------------------------------------------------ the constants
def test_the_licensed_routes_and_drop_keys_keep_public_market_fields():
    assert S.LICENSED_ALLOWED_GET_PATHS == frozenset({"/api/ping", "/api/candles", "/api/depth", "/api/options", "/api/stream", "/api/apex2",
                                                      "/api/overview"})
    assert set(S.VIEWER_DROP) | set(S.GM_OWNER_ONLY) <= S.LICENSED_DROP_KEYS
    assert {"frontier_engines_v22_1", "cross_desk_alpha_bridge", "intafaced_mm_desk", "tail_hedge_plan", "ledger", "runners", "alerts",
            "testnet", "mainnet", "cap_usd", "file_path", "state_path"} <= S.LICENSED_DROP_KEYS
    public = {"mids", "movers", "movers24", "funding", "mark", "basis", "usd_rate_map", "venue_measurements", "svi", "surface",
              "surface_grid", "term_structure", "candles", "bids", "asks", "microstructure", "version", "now", "edition", "top", "coin", "at"}
    assert not public & S.LICENSED_DROP_KEYS
    assert not set(S.OWNER_ONLY) & S.LICENSED_ALLOWED_GET_PATHS
    assert all(p in S.routes() for p in S.LICENSED_ALLOWED_GET_PATHS)


# ------------------------------------------------------------------------------------------------ for_licensed (pure)
def test_for_licensed_overview_keeps_only_version_time_edition_and_the_rate_map(root):
    src = _owner_overview(root)
    before = copy.deepcopy(src)
    out = S.for_licensed("/api/overview", src)
    assert src == before                                                    # the owner's cached value is untouched
    assert set(out) == {"now", "version", "edition", "usd_rate_map"} and out["edition"] == "terminal" and out["version"] == S.VERSION
    assert out["usd_rate_map"] == PUBLIC_RATE_MAP                           # the public quotes, and nothing of the desk's policy
    s = _clean_json(out, root)
    assert not any(k in s for k in PROPRIETARY + RATE_POLICY)


def test_for_licensed_apex2_is_default_deny_and_masks_the_folder(root):
    src = _owner_apex2(root)
    before = copy.deepcopy(src)
    out = S.for_licensed("/api/apex2", src)
    assert src == before
    assert set(out) == {"at", "cross_venue_matrix", "themes", "edition"}
    assert out["cross_venue_matrix"]["source"] == "<apex>/data/venues/funding"
    s = _clean_json(out, root)
    for k in ("ledger", "accounts", "stops", "oms_switches", "intafaced_mm", "evidence_sizing", "clone_groups", "trials", "runners"):
        assert f'"{k}"' not in s, k


def test_for_licensed_stream_is_public_mainnet_market_of_the_top_list_only(root):
    src = _stream_snapshot(root)
    before = copy.deepcopy(src)
    out = S.for_licensed("/api/stream", src)
    assert src == before
    assert set(out) == {"v", "ok", "at", "seq", "poll_s", "app_version", "movers24", "top", "mids", "ctx", "mids_at", "ctx_at", "clock",
                        "edition"}
    assert out["mids"] == {"mainnet": {"BTC": 60000.0, "ETH": 2000.0}}
    assert out["mids_at"] == {"mainnet": 6} and out["ctx_at"] == {"mainnet": 8} and out["clock"] == {"funding_next_ms": 1_764_547_200_000}
    assert set(out["ctx"]["mainnet"]) == {"BTC", "ETH"} and out["ctx"]["mainnet"]["BTC"]["fr"] == 0.0001
    assert out["movers24"] == src["movers24"]
    s = _clean_json(out, root)
    assert "PEPE" not in s and "SOL" not in s and "testnet" not in s           # a held coin or the testnet is never named
    assert not any(f'"{k}"' in s for k in ("accounts", "alerts", "loops", "heart", "grand_main", "errors", "equity", "passes"))
    assert "install_all_tasks" not in s
    bad = {**src, "mids_at": {"mainnet": float("nan")}, "ctx_at": "x", "clock": {"funding_next_ms": True}}
    out = S.for_licensed("/api/stream", bad)
    assert out["mids_at"] == {"mainnet": None} and out["ctx_at"] == {"mainnet": None} and out["clock"] == {"funding_next_ms": None}


def test_for_licensed_options_is_the_public_vol_surface_without_the_fund_hedge_or_the_signal(root):
    src = ARD.build_options_surface_payload()
    before = copy.deepcopy(src)
    out = S.for_licensed("/api/options", src)
    assert src == before
    assert "surface_grid" in src and out["surface_grid"] == src["surface_grid"] and out["term_structure"] == src["term_structure"]
    assert out["live_order_capable"] is False and out["edition"] == "terminal" and out["static_arbitrage"] == src["static_arbitrage"]
    assert out["safety_invariants"] == {"paper_shadow_only": True, "live_order_capable": False, "no_mid_fills": True, "zero_network_io": True}
    s = _clean_json(out, root)
    for k in ("tail_hedge_plan", "skew_arb_signal", "backtest_summary", "portfolio_equity_usd", "available_budget_usd",
              "realized_funding_surplus_usd", "payload_sha256", "lookahead_audit", "source", "max_funding_alloc_frac",
              "zero_principal_borrowing"):
        assert f'"{k}"' not in s, k


def test_for_licensed_drops_proprietary_keys_at_any_depth_on_public_routes(root):
    src = {"ok": True, "coin": "BTC", "candles": [[1, 2, 3, 4, 5, 6]], "source": f"{root}/state/cache/candles.json", "note": ADDR,
           "extra": {"rows": [{"cross_desk_alpha_bridge": 1, "px": 2, "nested": {"internal_prop_lab": 3, "live_launch_hub": {"key": ADDR}}}]},
           "intafaced_mm_desk": {"q": 1}, "ledger": [1]}
    out = S.for_licensed("/api/candles", src)
    assert out["candles"] == [[1, 2, 3, 4, 5, 6]] and out["extra"] == {"rows": [{"px": 2, "nested": {}}]}
    assert out["source"] == "<apex>/<state>" and out["note"] == ADDR[:6] + "…" + ADDR[-4:]
    _clean_json(out, root)
    assert S.for_licensed("/api/candles", [ADDR, {"ledger": 1, "px": 2}]) == [ADDR[:6] + "…" + ADDR[-4:], {"px": 2}]


@pytest.mark.parametrize("path,make", [("/api/overview", _owner_overview), ("/api/apex2", _owner_apex2), ("/api/stream", _stream_snapshot)])
def test_for_licensed_is_idempotent_and_never_changes_its_input(root, path, make):
    src = make(root)
    before = copy.deepcopy(src)
    a, b = S.for_licensed(path, src), S.for_licensed(path, src)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert json.dumps(S.for_licensed(path, a), sort_keys=True) == json.dumps(a, sort_keys=True)     # a fixed point
    assert src == before


def test_for_viewer_overview_still_masks_addresses_and_the_folder(root):
    out = S.for_viewer("/api/overview", _owner_overview(root))
    s = json.dumps(out)
    assert ADDR not in s and str(root) not in s and "root" not in out["machine"]
    assert "runners" in out                                                 # a team link's overview is otherwise as before


# ------------------------------------------------------------------------------------------------ over HTTP
def _issue(R, name: str, **record) -> str:
    R.add_viewer(name)
    data = json.loads(R.VIEWERS.read_text(encoding="utf-8"))
    tok = ""
    for v in data["viewers"]:
        if v["name"] == name:
            v.update(record)
            tok = v["token"]
    R.VIEWERS.write_text(json.dumps(data), encoding="utf-8")
    R._cache.clear()
    return tok


@pytest.fixture()
def licensed(phones):
    R, _, _ = phones
    return _issue(R, "Acme Fund", role="licensed")


def test_a_licensed_link_is_refused_every_route_outside_the_licence(server, licensed):
    for path in RESTRICTED:
        code, out, _ = _req(server, path, headers={"X-APEX-Token": licensed})
        body = json.loads(out)
        assert code == 403 and body == {"ok": False, "error": "endpoint restricted in APEX TERMINAL licensed edition"}, path
        assert TOKEN.encode() not in out
    assert _req(server, "/api/ping", headers={"X-APEX-Token": licensed})[0] == 200


def test_a_licensed_link_never_acts(server, licensed):
    for path, body in (("/api/control", {"action": "runner.halt", "params": {"target": "paper", "value": True}}),
                       ("/api/control", {"action": "mainnet.disarm", "params": {}}),
                       ("/api/control", {"action": "testnet.gear", "params": {"value": 3}}),
                       ("/api/pods/control", {"stack_id": "x", "halted": True}),
                       ("/api/shutdown", {"restart": True})):
        code, out, _ = _req(server, path, "POST", body, {"X-APEX-Token": licensed, "Content-Type": "application/json"})
        assert code == 403 and json.loads(out) == {"ok": False, "error": "licensed edition is read-only"}, path
    assert not (D.EXEC / "paper" / "HALT").exists() and (D.TESTNET / "gear.txt").read_text().strip() == "2"
    audit = [json.loads(x) for x in C.AUDIT.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert sum(1 for a in audit if a.get("action") == "licensed.refused") == 5


def test_an_edition_terminal_record_is_licensed_too(server, phones):
    R, _, _ = phones
    tok = _issue(R, "Pro Desk", edition="terminal")
    code, out, _ = _req(server, "/api/control", "POST", {"action": "mainnet.disarm", "params": {}}, {"X-APEX-Token": tok, "Content-Type": "application/json"})
    assert code == 403 and json.loads(out)["error"] == "licensed edition is read-only"
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": tok})[0] == 403


def test_the_lp_reports_are_not_part_of_the_licence(server, licensed):
    for path in ("/tearsheet.html", "/reports/ddq.html", "/reports/monthly_lp.html"):
        code, out, _ = _req(server, path, headers={"X-APEX-Token": licensed})
        assert code == 403 and b"APEX TERMINAL" in out, path
    for path in ("/export/fills.csv", "/track_record.html", "/reports/dashboard.html"):
        assert _req(server, path, headers={"X-APEX-Token": licensed})[0] == 403, path


def test_a_licensed_page_is_the_read_only_one_and_never_carries_the_owner_token(server, licensed):
    code, body, _ = _req(server, "/", headers={"Cookie": f"{S.COOKIE}={licensed}"})
    assert code == 200 and b'content="viewer"' in body and b'content="owner"' not in body and TOKEN.encode() not in body
    assert b"Acme Fund" in body


def test_the_wire_is_scrubbed_for_a_licensed_link_and_any_terminal_request_without_touching_the_owners_cache(server, root, phones, licensed):
    _, _, team = phones
    ov, a2, snap = _owner_overview(root), _owner_apex2(root), _stream_snapshot(root)
    before = copy.deepcopy((ov, a2, snap))
    server.routes["/api/overview"] = lambda q: ov                           # the same (cached) objects every call
    server.routes["/api/apex2"] = lambda q: a2
    server.routes["/api/stream"] = lambda q: snap
    asks = ({"X-APEX-Token": licensed}, {"X-APEX-Token": licensed, "X-APEX-Edition": "terminal"},
            {"X-APEX-Token": TOKEN, "X-APEX-Edition": "terminal"}, {"X-APEX-Token": team, "X-APEX-Edition": "TERMINAL"})
    for headers in asks:
        for path, want in (("/api/overview", {"now", "version", "edition", "usd_rate_map"}),
                           ("/api/apex2", {"at", "cross_venue_matrix", "themes", "edition"})):
            code, out, _ = _req(server, path, headers=headers)
            assert code == 200 and set(json.loads(out)) == want, (path, headers)
            _clean_json(json.loads(out), root)
        code, out, _ = _req(server, "/api/stream?once=1", headers=headers)
        assert code == 200 and json.loads(out)["mids"] == {"mainnet": {"BTC": 60000.0, "ETH": 2000.0}}
    for who in (TOKEN, team):                                               # ?edition=terminal works the same as the header
        code, out, _ = _req(server, "/api/overview?edition=terminal", headers={"X-APEX-Token": who})
        assert code == 200 and set(json.loads(out)) == {"now", "version", "edition", "usd_rate_map"}
        assert _req(server, "/api/runners?edition=terminal", headers={"X-APEX-Token": who})[0] == 403
    assert (ov, a2, snap) == before
    code, out, _ = _req(server, "/api/overview", headers={"X-APEX-Token": TOKEN})                    # the owner, without the edition: as before
    full = json.loads(out)
    assert code == 200 and full["frontier_engines_v22_1"]["engines"] == 9 and full["machine"]["root"] == str(root)
    assert json.loads(_req(server, "/api/apex2", headers={"X-APEX-Token": TOKEN})[1])["ledger"] == {"head": "abc", "lines": 4}
    code, out, _ = _req(server, "/api/overview", headers={"X-APEX-Token": team})                     # a team link, without it: as before
    assert code == 200 and "runners" in json.loads(out) and ADDR not in out.decode()
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": team})[0] == 200


@pytest.mark.parametrize("route", ["candles", "depth"])
def test_licensed_candles_and_depth_are_scrubbed_and_read_on_the_viewer_quota(server, root, monkeypatch, licensed, route):
    seen = []
    payload = {"ok": True, "coin": "BTC", "candles": [[1, 2, 3, 4, 5, 6]], "bids": [[1, 2]], "asks": [[3, 4]], "microstructure": {"skew_bp": 1},
               "source": f"{root}/state/cache/{route}.json", "note": ADDR, "internal_prop_lab": {"x": 1}}
    monkeypatch.setattr(A2, route, lambda *a, role="owner": (seen.append(role), payload)[1])
    path = f"/api/{route}?coin=BTC&interval=1h"
    out = json.loads(_req(server, path, headers={"X-APEX-Token": licensed})[1])
    assert seen[-1] == "viewer"                                             # never the owner's reserved exchange quota
    assert "internal_prop_lab" not in out and out["edition"] == "terminal" and out["microstructure"] == {"skew_bp": 1}
    _clean_json(out, root)
    out = json.loads(_req(server, path, headers={"X-APEX-Token": TOKEN})[1])
    assert seen[-1] == "owner" and out["internal_prop_lab"] == {"x": 1} and "edition" not in out


# ------------------------------------------------------------------------------------------------ risk reductions are never blocked
class _FakeMainnet:
    HALT = FLATTEN = None
    disarmed = 0

    @staticmethod
    def disarm(by):
        _FakeMainnet.disarmed += 1
        return True


@pytest.fixture()
def fake_mainnet(monkeypatch, tmp_path):
    monkeypatch.setattr(_FakeMainnet, "HALT", tmp_path / "mn" / "HALT")
    monkeypatch.setattr(_FakeMainnet, "FLATTEN", tmp_path / "mn" / "FLATTEN")
    monkeypatch.setattr(_FakeMainnet, "disarmed", 0)
    monkeypatch.setattr(C, "_mn", lambda: _FakeMainnet)
    monkeypatch.delenv("APEX_A8_CONFIRM_LIFT", raising=False)
    return _FakeMainnet


REDUCTIONS = ({"action": "mainnet.halt", "params": {"value": True}},
              {"action": "mainnet.flatten", "params": {"value": True, "confirm": "FLATTEN MAINNET"}},
              {"action": "mainnet.disarm", "params": {}})


def test_the_owners_halt_flatten_and_disarm_pass_under_the_terminal_edition(server, fake_mainnet):
    for body in REDUCTIONS:
        code, out, _ = _req(server, "/api/control?edition=terminal", "POST", body, {**OWNER_POST, "X-APEX-Edition": "terminal"})
        assert code == 200 and json.loads(out)["ok"], body
    assert fake_mainnet.HALT.exists() and fake_mainnet.FLATTEN.exists() and fake_mainnet.disarmed == 1


def test_the_owners_risk_reductions_pass_on_a_kill_switch_overflow_slot_under_the_terminal_edition(root, fake_mainnet):
    srv = S.App(("127.0.0.1", 0), TOKEN, max_concurrent=2, owner_reserved=1, kill_overflow=1)
    release = threading.Event()
    srv.routes["/api/_slow_test"] = lambda _q: (release.wait(timeout=10), {"ok": True})[1]
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    slow = []
    try:
        for _ in range(2):                                                  # the owner's own slow pages hold every regular slot
            t = threading.Thread(target=lambda: _req(srv, "/api/_slow_test", headers={"X-APEX-Token": TOKEN}), daemon=True)
            t.start()
            slow.append(t)
        assert _wait(lambda: sum(1 for c in list(srv._conns.values()) if not c.pre) == 2)
        assert _req(srv, "/api/ping?edition=terminal", headers={"X-APEX-Token": TOKEN})[0] == 503     # overflow: risk reductions only
        for body in REDUCTIONS:
            assert _wait(lambda: len(srv._conns) == 2)
            code, out, _ = _req(srv, "/api/control?edition=terminal", "POST", body, {**OWNER_POST, "X-APEX-Edition": "terminal"})
            assert code == 200 and json.loads(out)["ok"], body
        assert fake_mainnet.HALT.exists() and fake_mainnet.FLATTEN.exists() and fake_mainnet.disarmed == 1
    finally:
        release.set()
        for t in slow:
            t.join(timeout=5)
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------------------------------------ ?v= cache-busting
def test_every_v2_script_and_stylesheet_is_versioned(server):
    src = (S.STATIC / "v2" / "index.html").read_text(encoding="utf-8")
    refs = re.findall(r'<(?:script\b[^>]*\bsrc|link\b[^>]*\bhref)="(/v2/[^"?]+)', src)
    assert len(refs) >= 24 and "/v2/edition_studio.js" in refs
    code, body, _ = _req(server, "/v2/", headers={"Cookie": f"{S.COOKIE}={TOKEN}"})
    page = body.decode("utf-8")
    assert code == 200
    for ref in refs:
        assert re.search(re.escape(ref) + r'\?v=[0-9A-Za-z.]+"', page), ref
    for asset in ("intel_workbench.js", "frontier_os.css", "edition_studio.js", "alert_triage.js"):
        assert f'/v2/{asset}?v={int((S.STATIC / "v2" / asset).stat().st_mtime)}"' in page, asset


# ------------------------------------------------------------------------------------------------ boot prewarm
def test_warm_research_starts_the_war_room_and_ddq_warmups_and_survives_their_failures(root, monkeypatch):
    assert S.WRD is WRD_MOD and S.DDQ is DDQ_MOD
    calls, errors = [], []
    for mod, name in ((WRD_MOD, "prewarm_go_live"), (DDQ_MOD, "prewarm_ddq"), (A2, "arsenal"), (A2, "options_surface"),
                      (A2, "predictions"), (A2, "venue_connectivity"), (A2, "warm_frontier_v20_suites")):
        monkeypatch.setattr(mod, name, lambda r, _n=name: calls.append((_n, r)) or True)
    monkeypatch.setattr(D, "note_error", lambda where, e: errors.append((where, type(e).__name__)))
    S.warm_research()
    assert [n for n, _ in calls][:2] == ["prewarm_go_live", "prewarm_ddq"] and len(calls) == 7
    assert all(r == D.ROOT for _, r in calls) and not errors
    calls.clear()

    def cold(_r):
        raise RuntimeError("cold")

    def gone(_r):
        raise SystemExit(3)

    monkeypatch.setattr(WRD_MOD, "prewarm_go_live", cold)
    monkeypatch.setattr(DDQ_MOD, "prewarm_ddq", gone)
    S.warm_research()                                                       # never raises, not even a BaseException
    assert errors == [("warm:war_room_go_live", "RuntimeError"), ("warm:ddq", "SystemExit")] and len(calls) == 5
    assert "threading.Thread(target=warm_research" in inspect.getsource(S.main)


# ------------------------------------------------------------------------------------------------ review round 1: the four P1 findings
def test_a_revoked_licensed_link_never_falls_back_to_a_team_link(server, monkeypatch, licensed):
    """P1-1: the role comes from ONE read of viewers.json. Before, a second read (is it licensed?) after the first (is it a link?) let a
    licensed link revoked in between come back as a plain team link, with the fund routes and the LP reports."""
    record = [v for v in R_MOD.viewers() if v["token"] == licensed]
    reads = []

    def flip():                                                             # every other read: the licensed record, then the revoked file
        reads.append(1)
        return list(record) if len(reads) % 2 else []

    monkeypatch.setattr(R_MOD, "viewers", flip)
    h = types.SimpleNamespace(server=types.SimpleNamespace(token=TOKEN))
    assert S.Handler._role(h, licensed) == "licensed" and len(reads) == 1     # one read decides who it is and what it may see
    assert S.Handler._role(h, licensed) is None and len(reads) == 2
    assert S.Handler._role(h, TOKEN) == "owner" and S.Handler._role(h, "") is None and len(reads) == 2
    for path in ("/api/testnet", "/api/runners", "/api/overview", "/tearsheet.html", "/reports/ddq.html", "/reports/monthly_lp.html"):
        reads.clear()
        code = _req(server, path, headers={"X-APEX-Token": licensed})[0]
        assert code in (401, 403), (path, code)


def test_for_licensed_masks_addresses_and_every_absolute_path_in_keys_and_values(root):
    src = {"ok": True, f"by {ADDR}": 1, "C:\\Users\\ops\\keys\\hl.json": "x",
           "notes": ["D:/apex-backup/state/mainnet/ARMED", "\\\\nas\\share\\fund\\ledger.csv", "/home/ops/apex/logs/run.log",
                     "/Users/ops/Library/apex.db", "/var/lib/apex/x", "Deribit/OKX fees unverified", "<apex>/data/venues/funding", "1/2"]}
    out = S.for_licensed("/api/candles", src)
    s = json.dumps(out, ensure_ascii=False)
    for leak in (ADDR, "Users", "share", "/home/", "/var/", "D:/", "ARMED", "hl.json"):
        assert leak not in s, leak
    assert out["notes"][5:] == ["Deribit/OKX fees unverified", "<apex>/data/venues/funding", "1/2"]     # plain text and relative paths stay
    assert f"by {ADDR[:6]}…{ADDR[-4:]}" in out and out["<path>"] == "x"
    assert json.dumps(S.for_licensed("/api/candles", out), ensure_ascii=False) == s


def test_licensed_errors_never_name_the_exception_or_the_missing_field(server, licensed):
    def missing(_q):
        raise KeyError("internal_prop_lab_budget")

    def broken(_q):
        raise ValueError(f"cannot read {ADDR} at C:\\Users\\ops\\state\\x.json")

    server.routes["/api/apex2"] = missing
    code, out, _ = _req(server, "/api/apex2", headers={"X-APEX-Token": licensed})
    assert code == 404 and json.loads(out) == {"error": "not found"}
    server.routes["/api/apex2"] = broken
    for headers in ({"X-APEX-Token": licensed}, {"X-APEX-Token": TOKEN, "X-APEX-Edition": "terminal"}):
        code, out, _ = _req(server, "/api/apex2", headers=headers)
        assert code == 500 and json.loads(out) == {"error": "server error"}, headers
    code, out, _ = _req(server, "/api/apex2", headers={"X-APEX-Token": TOKEN})                    # the owner keeps the (redacted) detail
    assert code == 500 and "ValueError" in json.loads(out)["error"]


def test_the_terminal_sdk_reads_the_public_rate_map_from_licensed_apex2(server, root, monkeypatch, licensed):
    """P1-3: apex2_data.page() carries no rate map, so TerminalEditionClient.get_usd_rate_map() found none; the licensed apex2 now carries
    the public projection of the overview's own source (state/intel_summary.json)."""
    server.routes["/api/apex2"] = lambda q: _owner_apex2(root)
    monkeypatch.setattr(D, "intel_summary_snapshot", lambda *a, **k: {"master_desks_board": {"usd_rate_map": _rate_map_with_policy()}})
    client = SDK.TerminalEditionClient(SDK.ApexClientConfig(base_url=f"http://127.0.0.1:{server.port}", token=licensed))
    assert client.get_usd_rate_map() == {**PUBLIC_RATE_MAP, "available": True}
    raw = json.loads(_req(server, "/api/apex2", headers={"X-APEX-Token": licensed})[1])
    assert raw["usd_rate_map"] == PUBLIC_RATE_MAP and not any(k in json.dumps(raw) for k in RATE_POLICY)
    owner = json.loads(_req(server, "/api/apex2", headers={"X-APEX-Token": TOKEN})[1])
    assert "usd_rate_map" not in owner and owner["ledger"] == {"head": "abc", "lines": 4}            # the owner's page is untouched
    monkeypatch.setattr(D, "intel_summary_snapshot", lambda *a, **k: {"ok": False, "error": "missing"})
    assert client.get_usd_rate_map() == {"available": False, "status": "MISSING", "rows": []}


class _HeldFake(Fake):
    """A mainnet account holding a coin outside the public top-volume list, beside the testnet account Fake already holds."""

    def mn(self, coins):
        return {**super().mn(coins), **({"ZZZ": 1.5} if "ZZZ" in coins else {})}

    def account(self, testnet):
        if testnet:
            return super().account(testnet)
        a = _account(eq=77_777.0)
        a["open"] = [{"coin": "ZZZ", "side": "long", "qty": 9.0, "entry": 1.0, "mark": 1.5, "value": 13.5, "upnl": 4.5}]
        a["venue"] = f"Hyperliquid mainnet {ADDR}"
        return a


def _sse(srv, tok: str) -> list:
    req = urllib.request.Request(f"http://127.0.0.1:{srv.port}/api/stream", headers={"Host": f"127.0.0.1:{srv.port}", "X-APEX-Token": tok})
    with urllib.request.urlopen(req, timeout=8) as r:
        assert r.status == 200 and r.headers["Content-Type"].startswith("text/event-stream")
        body = r.read().decode("utf-8")
    return [json.loads(f.split("data: ", 1)[1]) for f in body.split("\n\n") if "event: tick" in f and "data: " in f]


def test_a_licensed_live_stream_frame_has_public_prices_their_times_and_the_funding_clock_only(server, licensed, monkeypatch):
    """P1-4: the licensed stream dropped mids_at, ctx_at and the funding clock, so the page read NO PRICES with fresh quotes."""
    monkeypatch.setattr(ST, "POLLER", _poller(_HeldFake(), None, poll_s=0.05, mids_min_s=0.2, idle_stop_s=0.3, stream_max_s=0.8, keepalive_s=0.2))
    owner = _sse(server, TOKEN)
    assert owner and "ZZZ" in owner[-1]["mids"]["mainnet"]                     # the owner's stream names the held coin
    frames = _sse(server, licensed)
    assert frames
    snap = frames[-1]
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    assert snap["edition"] == "terminal" and set(snap["mids"]) == {"mainnet"} and snap["mids"]["mainnet"]
    assert set(snap["mids"]["mainnet"]) <= set(snap["top"]) and set(snap["ctx"]["mainnet"]) <= set(snap["top"])
    assert num(snap["mids_at"]["mainnet"]) and num(snap["ctx_at"]["mainnet"]) and set(snap["mids_at"]) == set(snap["ctx_at"]) == {"mainnet"}
    assert set(snap["clock"]) == {"funding_next_ms"} and num(snap["clock"]["funding_next_ms"]) and snap["clock"]["funding_next_ms"] > 0
    s = json.dumps(frames)
    for leak in ("ZZZ", "testnet", "77777", "accounts", "alerts", "loops", "passes", "install_all_tasks", "heart", "grand_main", ADDR):
        assert leak not in s, leak

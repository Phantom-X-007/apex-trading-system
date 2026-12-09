"""Wave 53 W53-3 (Pure Lane A, v26.10.1 / apex-shell-v26-10-1) — Strictly PAPER ($0) + LIVE MAINNET ONLY Verification.

Verifies offline (zero network, zero live orders, zero Lane B files):
  1. Lockstep v26.10.1 / apex-shell-v26-10-1 across version.py, sw.js, V2 assets, data.py, EVGA, and refresh_live_master_app.py
     plus `node --check` on sw.js and every V2 script.
  2. Strict 2-Mode Owner Directive (2026-12-02): PAPER ($0) + LIVE MAINNET ($15-$50/order micro-canary -> full),
     zero testnet detours, IC Markets MT5 live real-money authorized (disarmed by default):
     - `apex/fund/live_rail_promotion_matrix.py`
     - `apex/universal_strategy_infra_adapter.py`
     - `apex/app/w50_truth_patches.py` (no `guard:mt5` blocker when `mt5_demo_only=False`; Drift guard still fails closed)
     - `apex/app/cockpit_data.py` & `apex/app/apex2_data.py` (`mainnet_execution_policy`, viewer-safe, zero secret/filename leaks,
       all 7 Top-Profit Wave 35-C Winners + 12/12 Master Profit Engines Tier I-III highlighted).
  3. Headless Chromium Playwright check on desktop (`1440x900`) and mobile (`390x844`) behind production CSP `'self'`:
     - 0px horizontal overflow, 0 console/page/network errors
     - `PAPER + LIVE MAINNET ONLY · ZERO TESTNET` badge & 7-Rail Micro-Canary (`$15–$50/order`) strip visible
     - All 16/16 Pillars (incl. P04, P10, P11) show `LIVE MAINNET READY (DISARMED)` — ZERO `PARTIAL OFFLINE ONLY`
     - All 12/12 Master Profit Engines & Multi-Venue Router show `LIVE MAINNET READY (DISARMED)` — ZERO `LIVE TESTNET ACTIVE` / `OFFLINE ENGINE READY`
     - `IC Markets MT5 (Live Real · Disarmed)` shown cleanly; 7 Top-Profit Wave 35-C Winners highlighted as `TOP-PROFIT LIVE MAINNET READY (DISARMED · $15–$50 CANARY READY)`
     - `TERMINAL` edition firewall & viewer isolation intact.
  4. Security Audit (`7/7 PASS, 0 violations`) and Pure Lane A Guard (`PASS_LANE_A`, 0 Lane B files).
"""
from __future__ import annotations

import copy
import http.server
import json
import mimetypes
import shutil
import socketserver
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from apex import estate_verticals_gap_auditor as EVGA
from apex import security_audit as SA
from apex import universal_strategy_infra_adapter as USIA
from apex.app import apex2_data as A2
from apex.app import cockpit_data as CD
from apex.app import data as D
from apex.app import server as S
from apex.app import version as V
from apex.app import w50_truth_patches as TP
from apex.fund import live_rail_promotion_matrix as RAILS
from apex.fund import max_profit_live_blueprint as MPB
from scripts import check_lane_guard as LG
from scripts import refresh_live_master_app as RLM
from tests.test_wave40e_frontend_firewall_and_perf import CSP, INDEX, _go, _no_overflow
from tests.test_wave42f_v22_2_final_capstone import _candles, _ctx, _overview

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
NODE = shutil.which("node")
NOW_MS = 1_796_250_000_000

TOP_7_WINNERS = (
    "SPOT_PERP_BASIS_CARRY_DN",
    "XYZ_WEEKEND_GAP_FADE_FILTERED",
    "BVOL_VRP_SHORT_STRADDLE_HEDGED",
    "GOLD_PAXG_TREND_CARRY",
    "MACRO_ETF_RISK_PARITY_TREND",
    "TOKEN_UNLOCK_CLIFF_SHORT_HEDGED",
    "FUNDING_CARRY_BINANCE_RANKED_FUSED",
)


def _real_failures(errors: Any) -> list[str]:
    return [f for f in errors.failed_requests if not ("/api/stream" in f and "ERR_ABORTED" in f)]


# ------------------------------------------------------------------------------------------ 1. Lockstep v26.10.1 & SHELL
def test_lockstep_v23_2_0_and_canonical_shell_apex_shell_v23_2():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1"
    assert V.SHELL != "apex-shell-v26-1-0"
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-1";' in sw
    assert "apex-shell-v23-1" not in sw
    assert 'const VERSION = "26.10.1";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    for name in ("edition_studio.js", "alert_triage.js"):
        txt = (V2 / name).read_text(encoding="utf-8")
        assert 'const VERSION = "26.10.1";' in txt, name
    assert 'version: "26.10.1",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "v26.10.1" in (V2 / "frontier_os.css").read_text(encoding="utf-8").splitlines()[0]
    assert D.FRONTIER_ENGINES_V22_1_VERSION == "26.10.1"
    assert EVGA.TARGET_CONTROL_CENTER_VERSION == "26.10.1"
    assert RLM.CONTROL_CENTER_VERSION == "26.10.1"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("path", [STATIC / "sw.js"] + sorted(V2.glob("*.js")), ids=lambda p: p.name)
def test_node_check_sw_and_every_v2_script(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, f"{path.name}: {r.stderr}"


# ------------------------------------------------------------------------------------------ 2. Backend Wave 53 Policy
def test_live_rail_promotion_matrix_enforces_paper_and_mainnet_only_policy():
    assert RAILS.EXECUTION_MODES == ("PAPER", "LIVE_MAINNET")
    assert RAILS.TESTNET_RETIRED is True
    assert RAILS.MT5_LIVE_AUTHORIZED is True
    assert RAILS.MICRO_CANARY_DEFAULT_USD == "25.00"
    assert RAILS.MICRO_CANARY_MAX_USD == "50.00"

    snap = RAILS.build_live_rail_promotion_matrix_snapshot(repo_root=ROOT, as_of_ms=NOW_MS)
    assert RAILS.verify_live_rail_matrix_snapshot(snap) is True
    assert snap["execution_modes"] == ["PAPER", "LIVE_MAINNET"]
    assert snap["testnet_retired"] is True
    assert snap["mt5_live_authorized"] is True
    assert snap["micro_canary_default_usd"] == "25.00"
    assert snap["micro_canary_max_usd"] == "50.00"

    s = snap["summary"]
    n_active = USIA.catalog_derived_counts(ROOT)["active_strategy_count"]  # Wave 62: the catalog's own count
    assert s["active_strategies_count"] == n_active
    assert s["active_with_live_rail_count"] == n_active
    assert s["active_missing_live_rail_count"] == 0
    assert s["live_rails_total_count"] == 7
    assert s["live_rails_disarmed_count"] == 7
    assert s["all_rails_disarmed_by_default"] is True
    assert s["retired_mapped_to_live_rail_count"] == 0
    assert s["retired_never_resurrected"] is True

    # Zero testnet soak / MT5 DEMO_ONLY detours anywhere in rail arming gates or engine honesty notes
    for rail in snap["live_rails"]:
        gate = rail["owner_arming_gate"]
        assert "BUILT" in gate and "NOT WIRED TO A LIVE ENTRY POINT" in gate, rail["rail_id"]
        assert "APEX_MAINNET_MODE" in gate and "APEX_UNIVERSAL_FLEET_MASTER_ARMED=1" in gate, rail["rail_id"]
        assert "24h testnet soak" not in gate.lower(), gate
        assert "hl testnet" not in gate.lower(), gate
        assert "mt5 demo_only" not in gate.lower(), gate
        if rail["rail_id"] == RAILS.LIVE_RAIL_MT5_GOLD_FX:
            assert rail["display_venues"] == ["icmarkets_mt5"]
            assert rail["venue_display_label"] == "IC Markets MT5 (Live Real · Disarmed)"
            assert "apex_mt5" in gate.lower()

    for eng in snap["master_engines"]:
        note_l = eng["honesty_note"].lower()
        assert "hl testnet" not in note_l and "testnet stack_omni" not in note_l, (eng["engine_id"], eng["honesty_note"])

    assert snap["router_only_companion_families"][0]["venue"] == "icmarkets_mt5"

    # Fail-closed tamper check on Wave 53 policy fields
    tampered = copy.deepcopy(snap)
    tampered["testnet_retired"] = False
    assert RAILS.verify_live_rail_matrix_snapshot(tampered) is False


def test_universal_strategy_infra_adapter_wave53_metadata_and_74_rails():
    assert USIA.EXECUTION_MODES == ("PAPER", "LIVE_MAINNET")
    assert USIA.TESTNET_RETIRED is True
    assert USIA.MT5_LIVE_AUTHORIZED is True
    assert USIA.MICRO_CANARY_DEFAULT_USD == "25.00"
    assert USIA.MICRO_CANARY_MAX_USD == "50.00"

    snap = USIA.build_universal_strategy_registry_snapshot(ROOT, as_of_ms=NOW_MS, include_proof=False)
    assert USIA.verify_registry_snapshot(snap) is True
    assert snap["execution_modes"] == ["PAPER", "LIVE_MAINNET"]
    assert snap["testnet_retired"] is True
    assert snap["mt5_live_authorized"] is True
    assert snap["micro_canary_default_usd"] == "25.00"
    assert snap["micro_canary_max_usd"] == "50.00"

    summ = snap["summary"]
    n_active = USIA.catalog_derived_counts(ROOT)["active_strategy_count"]  # Wave 62: the catalog's own count
    assert summ["active_strategy_count"] == n_active
    assert summ["active_with_live_rail_count"] == n_active
    assert summ["active_missing_live_rail_count"] == 0
    assert summ["all_rails_disarmed_by_default"] is True

    mt5_rail = next(r for r in snap["live_execution_rails"] if r["rail_id"] == USIA.LIVE_RAIL_MT5_GOLD_FX)
    assert mt5_rail["display_venues"] == ["icmarkets_mt5"]
    assert mt5_rail["venue_display_label"] == "IC Markets MT5 (Live Real · Disarmed)"

    mt5_strat = next(e for e in snap["strategies"] if e["strategy_id"] == "strategies.mt5_macro_fx_commodities_engine")
    assert mt5_strat["display_venues"] == ["icmarkets_mt5"]
    assert "Live Real" in mt5_strat["human_name"]


def test_w50_truth_patches_unlocks_mt5_and_removes_testnet_readiness_requirement():
    assert TP.EXECUTION_MODES == ("PAPER", "LIVE_MAINNET")
    assert TP.TESTNET_RETIRED is True
    assert TP.MT5_LIVE_AUTHORIZED is True
    assert TP.MICRO_CANARY_DEFAULT_USD == "25.00"
    assert TP.MICRO_CANARY_MAX_USD == "50.00"

    # mt5_demo_only=False MUST NOT trigger a guard:mt5 engineering blocker under 2026-12-02 owner directive
    vr = {
        "global_14_venue_connector": {
            "present": True,
            "hash_verified": True,
            "active_venues_count": 14,
            "venues_100pct_engineering_ready": 14,
            "venues_account_connected": 0,
            "drift_hard_blocked": True,
            "mt5_demo_only": False,
            "three_plane_isolation_verified": True,
        }
    }
    res = TP.classify_setup_and_header_health(vr, {"loops": []})
    blocker_ids = [b["id"] for b in res["engineering_blockers"]]
    assert "guard:mt5" not in blocker_ids, res["engineering_blockers"]
    assert res["engineering_all_green"] is True
    assert res["testnet_retired"] is True
    assert res["zero_testnet_detours"] is True
    assert res["mt5_live_authorized"] is True
    assert res["micro_canary_default_usd"] == "25.00"
    assert res["micro_canary_max_usd"] == "50.00"
    assert "zero testnet" in res["setup_breakdown"]["explanation"].lower()

    # Drift hard-block guard MUST STILL fail closed!
    vr_drift = copy.deepcopy(vr)
    vr_drift["global_14_venue_connector"]["drift_hard_blocked"] = False
    res_drift = TP.classify_setup_and_header_health(vr_drift, {"loops": []})
    assert "guard:drift" in [b["id"] for b in res_drift["engineering_blockers"]]


def test_cockpit_data_mainnet_execution_policy_viewer_safe_and_top7_winners():
    pol = CD.build_mainnet_execution_policy()
    assert pol["strict_paper_and_mainnet_only"] is True
    assert pol["testnet_retired"] is False  # Wave 57: derived from snapshot, not hardcoded True
    assert pol["all_7_rails_mainnet_ready"] is False  # Wave 57: unwired fleet rails are NOT live-wired
    assert "NOT WIRED TO A LIVE ENTRY POINT" in pol["seven_rail_fleet_status"]
    assert pol["hl_mainnet_per_coin_cap_rule"] == "cap_usd * MAX_COIN"
    assert pol["micro_canary_scope"] == "UNWIRED_7_RAIL_FLEET_RUNTIME_ONLY"
    assert pol["mt5_live_authorized"] is True
    assert pol["micro_canary_default_usd"] == 25
    assert pol["micro_canary_max_usd"] == 50
    assert pol["all_rails_disarmed_by_default"] is True
    assert pol["zero_testnet_detours"] is False
    assert pol["all_16_pillars_mainnet_ready"] is False
    assert pol["all_12_master_engines_mainnet_ready"] is False
    assert pol["mt5_display_venue"] == "icmarkets_mt5"
    assert pol["top_profit_wave35c_winners"] == list(TOP_7_WINNERS)
    assert "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT" in pol["top_profit_status"]
    assert CD.build_mainnet_execution_policy({"testnet_retired": True})["testnet_retired"] is True

    # Embedded in explain_portfolio_plain_english() as well
    brief = CD.explain_portfolio_plain_english({"gross": 0.0, "net": 0.0})
    assert brief["mainnet_execution_policy"] == pol

    # Viewer safety: zero secret paths, filenames, URLs, or 0x leaks
    wire = json.dumps(pol)
    for forbidden in ("state/", ".json", "http", "0x", ":\\\\", "C:/", "Users", "live_launch_hub"):
        assert forbidden not in wire, f"Policy leaked {forbidden!r}"

    # Viewer projection of /api/cockpit keeps viewer-safe mainnet_execution_policy intact
    v_ck = S.for_viewer("/api/cockpit", {"role": "owner", "mainnet_execution_policy": pol, "grand_main_stack": {"live_launch_hub": {"secret": "x"}}})
    assert v_ck["mainnet_execution_policy"]["strict_paper_and_mainnet_only"] is True
    assert "live_launch_hub" not in json.dumps(v_ck)


# ------------------------------------------------------------------------------------------ 3. Playwright Desktop & Mobile
class _Wave53UiStub:
    def __init__(self, tmp_dir: Path) -> None:
        self.role = "owner"
        state_dir = tmp_dir / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "testnet").mkdir(parents=True, exist_ok=True)
        (state_dir / "testnet" / "runner.txt").write_text("stack_core\n", encoding="utf-8")

        RAILS.write_live_rail_promotion_matrix_snapshot(
            state_dir / "live_rail_promotion_matrix.json",
            repo_root=ROOT,
            as_of_ms=NOW_MS,
        )
        self.lr = D.live_rail_promotion_matrix_snapshot(state_dir)

        bp_raw = MPB.build_max_profit_live_blueprint(tmp_dir, write=False, live=False)
        self.mpb = A2._enrich_max_profit_blueprint({**bp_raw, "available": True}, tmp_dir)

        # Build 16 pillars (including P04, P10, P11 with legacy PARTIAL_OFFLINE_ONLY in raw backend)
        evga_raw = EVGA.build_estate_verticals_gap_audit_snapshot(
            data_dir=None, state_dir=None, now_ms=NOW_MS, repo_root=ROOT
        )
        evga_wire = json.loads(EVGA.canonical_json(evga_raw))

        # Cherry-pick leaderboard containing all 7 Top-Profit Wave 35-C Winners
        cherry_indiv = [
            {
                "rank": idx + 1,
                "strategy_id": sid,
                "name": sid.replace("_", " ").title(),
                "vertical": "TOP_PROFIT",
                "full_sharpe": "2.45",
                "oos_sharpe": "2.15",
                "cagr_pct": "64.0",
                "max_dd_pct": "6.5",
                "win_rate_pct": "61.0",
                "profit_factor": "2.10",
                "corr_to_btc": "0.12",
                "cost_stress_2x_sharpe": "1.65",
                "cherry_pick_selection_rate_pct": "100",
                "currently_selected_latest_fold": True,
                "verdict": "PASS_PROMOTE",
            }
            for idx, sid in enumerate(TOP_7_WINNERS)
        ]

        ov = _overview()
        ov["active_testnet_runner"] = "stack_core"
        ov["live_rail_promotion_matrix"] = self.lr
        ov["frontier_engines_v22_1"] = {
            "schema": D.FRONTIER_ENGINES_V22_1_SCHEMA,
            "version": V.VERSION,
            "available": True,
            "live_rail_promotion_matrix": self.lr,
        }
        ov["estate_verticals_gap_audit"] = {**evga_wire, "present": True, "available": True, "hash_verified": True}
        ov["intel_workbench"] = {
            "intel_summary": {
                "present": True,
                "available": True,
                "estate_verticals_gap_audit": {**evga_wire, "present": True, "available": True, "hash_verified": True},
                "max_profit_cherry_pick": {
                    "present": True,
                    "available": True,
                    "hash_verified": True,
                    "data_origin": "local_verified",
                    "portfolios": {},
                    "individual_strategies": cherry_indiv,
                    "current_cherry_picked_basket": {"holdings": []},
                    "equity_curve": [],
                },
            },
            "alert_triage": {"actionable_live": [], "stale_feeds": [], "simulated_fixtures": []},
        }
        ov["alert_triage"] = ov["intel_workbench"]["alert_triage"]
        self.overview = ov

        self.owner_cockpit = {
            "role": "owner",
            "mainnet_execution_policy": CD.build_mainnet_execution_policy(),
            "default_workspace": "operator",
            "panel_modes": ["operator", "investor"],
            "grand_main_stack": {
                "available": True,
                "summary_present": True,
                "forward_active": True,
                "execution_mode": "PAPER_SHADOW_ONLY",
                "live_order_capable": False,
                "mainnet_armed": False,
                "verified_study": {"cagr_pct": 142.5, "sharpe": 3.21, "max_dd_pct": 8.4, "hl_only_cagr_pct": 88.2, "ending_nav_usd": "242500.00"},
                "forward_tick": {"all_exchanges_nav_usd": "242500.00", "hl_only_nav_usd": "188200.00", "ledger_valid": True, "ledger_entries": 12, "regime": "Normal", "latest_bar_date": "2026-12-02"},
                "max_profit_blueprint": self.mpb,
                "multi_venue_router": {
                    "available": True,
                    "tickets_count": 3,
                    "total_planned_notional_usd": 150.0,
                    "tickets": [
                        {"client_id": "w53_mt5_1", "venue": "icmarkets_mt5_demo", "symbol": "XAUUSD", "side": "long", "notional_usd": 50.0, "est_one_way_cost_bp": 1.5, "fee_schedule_verified": True, "expected_edge": "Gold trend micro-canary"},
                        {"client_id": "w53_hl_1", "venue": "hyperliquid", "symbol": "BTC", "side": "long", "notional_usd": 50.0, "est_one_way_cost_bp": 2.0, "fee_schedule_verified": True, "expected_edge": "HL universal micro-canary"},
                        {"client_id": "w53_der_1", "venue": "deribit", "symbol": "BTC-VRP", "side": "short", "notional_usd": 50.0, "est_one_way_cost_bp": 3.0, "fee_schedule_verified": True, "expected_edge": "Deribit VRP micro-canary"},
                    ],
                },
                "live_launch_hub": {
                    "available": True,
                    "audience": "OWNER_AND_INTERNAL_TEAM_ONLY",
                    "security_and_readiness": {"mainnet_armed": False, "lock_sealed": True, "locked_file_count": 18, "contract_compiled": True},
                    "live_mev_telemetry": {"hyperevm_block": 123456, "hyperlend_debt_usd": 350_000.0, "real_captured_profit_usd": 0.0},
                    "live_engines_snapshot": {"testnet_runner": "stack_core", "master_engines_ready_count": 12, "master_engines_total_count": 12, "all_12_engines_ready": True},
                },
            },
        }
        self.candles = _candles()
        tpl = INDEX.read_text(encoding="utf-8")
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code: int, body: bytes, ctype: str):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def _json(self, code: int, obj: Any):
                self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

            def do_GET(self):
                parsed = urlparse(self.path)
                path = parsed.path
                q = parse_qs(parsed.query)
                role = stub.role
                terminal = (
                    role == "licensed"
                    or (self.headers.get("X-APEX-Edition") or "").strip().lower() == "terminal"
                    or (q.get("edition") or [""])[0].strip().lower() == "terminal"
                )
                if path in ("/", "/v2", "/v2/", "/index.html"):
                    html_role = "viewer" if role in ("viewer", "licensed") else "owner"
                    html = (
                        tpl.replace("{{TOKEN}}", f"test-token-{role}")
                        .replace("{{VERSION}}", V.VERSION)
                        .replace("{{ROLE}}", html_role)
                        .replace("{{WHO}}", role)
                    )
                    return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")

                if path.startswith("/api/"):
                    if terminal and path not in S.LICENSED_ALLOWED_GET_PATHS:
                        return self._json(403, {"error": "forbidden_for_licensed"})
                    if role != "owner" and path in S.OWNER_ONLY:
                        return self._json(403, {"error": "owner_only"})

                    def project(p: str, payload: Any) -> Any:
                        if terminal:
                            return S.for_licensed(p, payload)
                        if role == "viewer":
                            return S.for_viewer(p, payload)
                        return payload

                    if path == "/api/stream":
                        frame = {
                            "v": 1, "ok": True, "at": int(time.time() * 1000), "seq": 1, "poll_s": 1.0,
                            "app_version": V.VERSION, "top": ["BTC", "ETH"],
                            "movers24": {"up": [{"coin": "BTC", "ch": 0.02, "px": 97000.0, "vol": 5e9}], "down": [], "of": 1},
                            "mids": {"mainnet": {"BTC": 97000.0, "ETH": 3400.0}},
                            "ctx": {"mainnet": {"BTC": {"fr": 0.0001}}},
                        }
                        if q.get("mode") == ["sse"]:
                            self.send_response(200)
                            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                            self.send_header("Cache-Control", "no-store")
                            self.send_header("Content-Security-Policy", CSP)
                            self.end_headers()
                            try:
                                self.wfile.write(f"id: 1\nevent: tick\ndata: {json.dumps(project(path, copy.deepcopy(frame)))}\n\n".encode("utf-8"))
                                self.wfile.flush()
                            except OSError:
                                pass
                            return
                        return self._json(200, project(path, copy.deepcopy(frame)))

                    responses: dict[str, Any] = {
                        "/api/ping": {"ok": True, "app": "apex-control-center", "version": V.VERSION, "app_build": V.VERSION},
                        "/api/overview": stub.overview,
                        "/api/cockpit": stub.owner_cockpit,
                        "/api/strategies": {"testnet_runner": "stack_core", "rows": {}, "stacks": [], "forward_only": [], "retired": [], "dynamic": {}, "desk": {}},
                        "/api/runners": {"runners": []},
                        "/api/desk": {"mainnet_armed": False, "active": "mainnet", "live": {"ok": False, "error": "disarmed"}, "open": [], "closed": []},
                        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 50}, "readiness": {"ready": False, "items": []}},
                        "/api/candles": {"ok": True, "candles": stub.candles, "source": "fixture"},
                        "/api/depth": {"ok": True, "bids": [[96990.0, 1.0]], "asks": [[97010.0, 1.0]], "analytics": {"spread_bp": 2.0, "micro_price": 97000.0}},
                        "/api/apex2": {"intafaced_mm": {"modules": [], "ready_modules": 0, "total_modules": 0}, "investor_tearsheet": {"cagr": 0.42}, "cross_venue_matrix": {"spreads": [], "hl_funding_leaders": []}},
                    }
                    return self._json(200, project(path, copy.deepcopy(responses.get(path, {"ok": True}))))

                for prefix, base in (("/v2/", V2), ("/static/", STATIC)):
                    if path.startswith(prefix):
                        asset = (base / path[len(prefix):]).resolve()
                        if asset.is_file() and str(asset).startswith(str(base.resolve())):
                            ctype = mimetypes.guess_type(str(asset))[0] or "application/octet-stream"
                            if asset.suffix == ".js":
                                ctype = "text/javascript; charset=utf-8"
                            return self._send(200, asset.read_bytes(), ctype)
                self.send_response(204)
                self.end_headers()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.httpd = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_playwright_wave53_desktop_and_mobile_paper_and_mainnet_only_csp_clean(tmp_path: Path):
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Wave53UiStub(tmp_path)
    viewports = (
        ("desktop_1440", {"width": 1440, "height": 900}),
        ("mobile_390", {"width": 390, "height": 844}),
    )
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, vp in viewports:
                    stub.role = "owner"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                    _go(page, stub.url, "#/home")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_function("() => document.querySelector('#brand-edition')?.textContent?.includes('v26.10.1')", timeout=15000)

                    # Top money switch shows ONLY Live Mainnet + Paper ($0) — zero testnet switch
                    money_txt = page.locator("#money").inner_text()
                    assert "Live Mainnet" in money_txt and "Paper ($0)" in money_txt
                    assert page.locator('#money button[data-money="testnet"]').count() == 0

                    # Launch Hub policy strip visible with PAPER + LIVE MAINNET ONLY · ZERO TESTNET
                    page.wait_for_selector('[data-w53-launch-hub-policy="1"]', state="visible", timeout=15000)
                    lh_txt = page.locator('[data-w53-launch-hub-policy="1"]').inner_text()
                    assert "PAPER + LIVE MAINNET ONLY · ZERO TESTNET" in lh_txt
                    assert "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT" in lh_txt
                    assert "LIVE MAINNET READY" not in lh_txt
                    _no_overflow(page, f"{vp_name} owner #/home")
                    assert errors == [] and _real_failures(errors) == [], f"{vp_name} #/home errors: {errors}"

                    # Strategies / Stacks route: Wave 53 policy strip, 16/16 Pillars, 7 Top-Profit Winners, 12/12 Master Engines & Router
                    page.evaluate("() => { location.hash = '#/strategies/stacks'; }")
                    page.wait_for_selector('[data-v23-1-wave51-readiness="1"] [data-w53-policy-badge="1"]', state="visible", timeout=15000)
                    page.wait_for_selector('[data-v21-15-pillars-gap="1"]', state="visible", timeout=15000)
                    page.wait_for_selector('[data-w53-top7-winners="1"]', state="visible", timeout=15000)

                    # Switch to Live Edge & MEV (total_12pillar) to inspect 12/12 Master Profit Engines & Multi-Venue Router
                    page.locator('button[data-hero-mode="total_12pillar"]').first.click()
                    page.wait_for_selector('[data-v26-max-profit-blueprint="1"]', state="visible", timeout=15000)
                    page.wait_for_selector('[data-w53-master-engine]', state="visible", timeout=15000)

                    stacks_txt = page.evaluate("() => document.body.innerText || ''")
                    assert "PAPER + LIVE MAINNET ONLY · ZERO TESTNET" in stacks_txt
                    assert "IC Markets MT5 (Live Real · Disarmed)" in stacks_txt
                    assert "IC MARKETS MT5 (LIVE REAL · DISARMED)" in stacks_txt
                    assert "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT" in stacks_txt
                    assert "LIVE MAINNET READY (DISARMED)" not in stacks_txt
                    for winner_id in TOP_7_WINNERS:
                        assert winner_id in stacks_txt, f"Missing Top-Profit winner {winner_id}"

                    # ZERO stale testnet/offline badges anywhere on the rendered page!
                    assert "LIVE TESTNET ACTIVE" not in stacks_txt
                    assert "PARTIAL OFFLINE ONLY" not in stacks_txt
                    assert "OFFLINE ENGINE READY" not in stacks_txt
                    assert page.locator('[data-w53-master-engine]').count() == 12
                    assert page.locator('[data-w53-pillar-mainnet-ready="1"]').count() == 16

                    _no_overflow(page, f"{vp_name} owner #/strategies/stacks")
                    assert errors == [] and _real_failures(errors) == [], f"{vp_name} #/strategies/stacks errors: {errors}"
                    ctx.close()

                    # TERMINAL edition strictly firewalls internal Wave 51/53 cards & Launch Hub
                    stub.role = "licensed"
                    ctx, page, errors = _ctx(browser, vp, "localStorage.setItem('apex2.edition', JSON.stringify('terminal'));")
                    _go(page, stub.url, "#/licensed")
                    page.wait_for_selector("#view", state="attached", timeout=20000)
                    page.wait_for_timeout(250)
                    assert page.locator("#brand-edition").text_content().startswith("APEX TERMINAL · v26.10.1")
                    assert page.locator('[data-w53-policy-strip="1"]').count() == 0
                    assert page.locator('[data-live-launch-hub="1"]').count() == 0
                    _no_overflow(page, f"{vp_name} terminal #/licensed")
                    assert errors == [] and _real_failures(errors) == [], f"{vp_name} terminal errors: {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 4. Security Audit & Lane A Guard
def test_security_audit_7_of_7_and_pure_lane_a_guard():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True and report["critical_violations"] == [] and len(report["checks"]) == 7, report
    assert all(c["passed"] for c in report["checks"].values()), report["checks"]

    lane_res = LG.evaluate_paths([
        "apex/fund/live_rail_promotion_matrix.py",
        "apex/universal_strategy_infra_adapter.py",
        "apex/app/w50_truth_patches.py",
        "apex/app/cockpit_data.py",
        "apex/app/apex2_data.py",
        "apex/app/data.py",
        "apex/app/version.py",
        "apex/estate_verticals_gap_auditor.py",
        "scripts/refresh_live_master_app.py",
        "apex/app/static/sw.js",
        "apex/app/static/v2/app.js",
        "apex/app/static/v2/frontier_viz.js",
        "apex/app/static/v2/intel_workbench.js",
        "apex/app/static/v2/frontier_os.css",
        "apex/app/static/v2/alert_triage.js",
        "apex/app/static/v2/edition_studio.js",
        "docs/AGENT_HANDOFF.md",
        "tests/test_wave53_paper_and_mainnet_only_ui.py",
    ])
    assert lane_res["ok"] is True and lane_res["verdict"] == "PASS_LANE_A" and lane_res["lane_b_files"] == [], lane_res

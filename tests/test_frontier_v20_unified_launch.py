"""APEX Frontier v20.0.0 Unified Launch-Ready App tests (Workstream 4).

Covers:
  1. Version 20.0.0 / apex-shell-v20-0 wiring across server.py, stream.py, sw.js, frontier_viz.js.
  2. All 4 strictly provenance-separated, RFC-8259-validated modes in apex2_data._load_grand_main_live_cockpit:
     - Mode 1: Real-PC flagship & hl_only + $200k forward_paper_book + venue_freshness + unified_engines_status
     - Mode 2: 82-Engine Full Omnibus (Separate +61.5%, Prime Max-Prop +96.2%, 0.70x Haircut +10.5%, 2x Cost +15.4%, ENB 11.23)
     - Mode 3: 12-Pillar Total-System (all 5 profiles incl. MAX_PROP_50V +144.73% & DYNAMIC_RATCHET_TOTAL +86.39%, 12 pillars, 7/7 crises)
     - Mode 4: 6-Vector Flashloans & MEV + 8-Gate Adversarial Safety Verifier (DRY_RUN_PLAN_ONLY)
  3. Fail-closed NaN / tampered live_order_capable rejection & Viewer RBAC scrubbing.
  4. SSE stream._grand_main() live v20 ticks (forward_paper_book, unified_engines_status, 12-pillar headline, flashloan status).
  5. Headless Node VM UI verification of frontier_viz.js & app.js (3-mode switcher, allocator recalculation, 12-pillar chart,
     6-vector flashloan panel, Unified Multi-Engine Execution Strip, owner-only Tick All Engines (Paper), XSS safety, viewer RBAC).
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, Dict

import pytest

from apex.app import apex2_data as A2
from apex.app import data as D
from apex.app import server as S
from apex.app import stream as ST
from apex.app import version as V

REPO_ROOT = Path(__file__).resolve().parents[1]
V2_DIR = REPO_ROOT / "apex" / "app" / "static" / "v2"
SW_JS = REPO_ROOT / "apex" / "app" / "static" / "sw.js"
FRONTIER_JS = V2_DIR / "frontier_viz.js"
APP_JS = V2_DIR / "app.js"


def _seed_v20_state(base: Path) -> Path:
    """Seed deterministic Wave 21 + 82-Engine Omnibus + $200k Paper Book state under tmp_path."""
    gm_dir = base / "state" / "paper" / "grand_main_stack"
    gm_dir.mkdir(parents=True, exist_ok=True)
    (gm_dir / "ENABLED").write_text("enabled\n", encoding="utf-8")

    # Seed on-disk paper engine directories so unified_engines_status probes real mtimes
    for rel in (
        "state/twin_exec/status.json",
        "state/outcome_taker/status.json",
        "state/whale_exit/status.json",
        "state/crypto_book/status.json",
        "state/hl_core_exec/stack_combo/testnet/status.json",
    ):
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"ok": true}\n', encoding="utf-8")
    (base / "state" / "testnet").mkdir(parents=True, exist_ok=True)
    (base / "state" / "testnet" / "runner.txt").write_text("stack_combo\n", encoding="utf-8")

    # Seed owner mainnet config with cap_usd + full address to verify viewer RBAC scrubbing
    mn_dir = base / "state" / "mainnet"
    mn_dir.mkdir(parents=True, exist_ok=True)
    (mn_dir / "config.json").write_text(
        json.dumps({"cap_usd": 30000, "address": "0x111122223333444455556666777788889999aaaa"}),
        encoding="utf-8",
    )

    summary_payload: Dict[str, Any] = {
        "engine_version": "20.0.0",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "real_historical_market_data": True,
        "total_sleeves_loaded": 66,
        "date_range": {"start": "2024-06-01", "end": "2026-11-23", "sim_days": 906},
        "flagship_grand_stack": {
            "metrics": {"cagr": 0.4492, "sharpe": 2.15, "max_drawdown": -0.1415, "dsr_320": 0.964},
            "portfolio_telemetry": {
                "avg_enb": 6.42,
                "avg_gross_leverage": 3.45,
                "latest_regime": "TREND_EXPANSION",
                "latest_scaled_weights": {"core_hl_carry_binance_ranked": 0.45, "founder_superatr_gold_mt5_2bp": 0.35},
                "latest_venue_collateral_shares": {"hyperliquid_perp": 0.42, "ic_markets_mt5": 0.33, "binance_cex": 0.25},
            },
            "decimal_nav_accounting": {
                "starting_nav_usd": "200000.00",
                "ending_nav_usd": "414542.07",
                "conservation_residual_usd": "0.00",
                "exact_conservation_passed": True,
                "rounding_mode": "ROUND_HALF_UP",
            },
            "equity_curve_tail": [
                {"date": "2026-11-21", "nav_usd": "410100.00"},
                {"date": "2026-11-22", "nav_usd": "412300.00"},
                {"date": "2026-11-23", "nav_usd": "414542.07"},
            ],
        },
        "hyperliquid_only_flagship": {
            "eligible_sleeves": 31,
            "metrics": {"cagr": 0.2784, "sharpe": 1.84, "max_drawdown": -0.1180},
            "decimal_nav_accounting": {"ending_nav_usd": "312400.00"},
        },
        "sleeve_hygiene_summary": {
            "total_sleeves": 66,
            "active_diamonds": 12,
            "active_diversifiers": 8,
            "causally_quarantined_bleeders": 32,
        },
        "statistical_validation": {
            "purged_walk_forward_oos": {"oos_cagr_pct": 31.4, "oos_sharpe": 1.62},
            "cscv_pbo": {"pbo": 0.125},
            "lookahead_invariance": {"passed": True},
        },
        "full_system_omnibus_model": {
            "provenance_tier": "OFFLINE_FULL_SYSTEM_INFRA_MODEL",
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_order_capable": False,
            "fee_schedule_verified": False,
            "is_live_data": False,
            "live_claims": False,
            "total_sleeves": 82,
            "real_pc_sleeves_count": 66,
            "external_infra_sleeves_count": 16,
            "total_engines": 82,
            "flagship_separate_margin": {
                "profile": "DYNAMIC_RATCHET",
                "venue_mode": "ALL_EXCHANGES_SEPARATE_MARGIN",
                "eligible_sleeves": 42,
                "cagr_pct": 61.5,
                "sharpe": 2.48,
                "max_drawdown_pct": 12.9,
                "avg_enb": 11.23,
                "avg_gross_leverage": 4.1,
                "ending_nav_usd": "594200.00",
                "exact_conservation_passed": True,
            },
            "flagship_separate_margin_070_haircut": {
                "profile": "DYNAMIC_RATCHET",
                "venue_mode": "ALL_EXCHANGES_SEPARATE_MARGIN",
                "eligible_sleeves": 42,
                "cagr_pct": 10.5,
                "sharpe": 0.88,
                "max_drawdown_pct": 15.2,
                "avg_enb": 11.23,
                "ending_nav_usd": "246500.00",
                "exact_conservation_passed": True,
            },
            "flagship_separate_margin_2x_cost": {
                "profile": "DYNAMIC_RATCHET",
                "venue_mode": "ALL_EXCHANGES_SEPARATE_MARGIN",
                "eligible_sleeves": 42,
                "cagr_pct": 15.4,
                "sharpe": 1.12,
                "max_drawdown_pct": 14.4,
                "avg_enb": 11.23,
                "ending_nav_usd": "271800.00",
                "exact_conservation_passed": True,
            },
            "prime_custody_max_prop_50v": {
                "profile": "MAX_PROP_50V",
                "venue_mode": "PRIME_CUSTODY",
                "eligible_sleeves": 42,
                "cagr_pct": 96.2,
                "sharpe": 2.65,
                "max_drawdown_pct": 18.4,
                "avg_enb": 11.23,
                "ending_nav_usd": "889100.00",
                "exact_conservation_passed": True,
            },
            "pillars": {
                "carry_basis": {"pnl_contribution_usd": "145000.00", "avg_weight": 0.32, "sleeve_count": 18},
                "flashloan_mev": {"pnl_contribution_usd": "98000.00", "avg_weight": 0.18, "sleeve_count": 6},
            },
            "external_engines_roadmap": [
                {
                    "sleeve_id": "ext_hyperevm_flash_arb",
                    "engine_id": "flashloan_master",
                    "pillar": "flashloan_mev",
                    "hl_ecosystem": True,
                    "live_prerequisite": "Deploy atomic flashloan contract + private RPC",
                }
            ],
        },
    }
    (gm_dir / "grand_main_summary.json").write_text(json.dumps(summary_payload), encoding="utf-8")

    fwd_payload: Dict[str, Any] = {
        "engine_version": "20.0.0",
        "status": "ACTIVE_FORWARD_SHADOW_TICK",
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "as_of_utc": "2026-11-24T12:00:00Z",
        "latest_bar_date": "2026-11-24",
        "all_exchanges_separate_snapshot": {
            "regime": "TREND_EXPANSION",
            "gross_leverage": 3.64,
            "ending_nav_usd": "414542.07",
            "exact_conservation": True,
            "target_weights": {"core_hl_carry_binance_ranked": 0.45, "founder_superatr_gold_mt5_2bp": 0.35},
            "venue_collateral_shares": {"hyperliquid_perp": 0.42, "ic_markets_mt5": 0.33, "binance_cex": 0.25},
        },
        "hl_only_snapshot": {
            "gross_leverage": 1.95,
            "ending_nav_usd": "312400.00",
            "target_weights": {"paxg_gold_pure_hl": 0.40},
        },
        "ledger_verification": {"valid": True, "entries": 7, "head_sha256": "a" * 64},
        "forward_paper_book": {
            "starting_nav_usd": "200000.00",
            "nav_usd": "204850.25",
            "cumulative_pnl_usd": "4850.25",
            "daily_pnl_usd": "612.40",
            "return_pct": 2.43,
            "max_dd_pct": 0.85,
            "ticks": 7,
            "positions_count": 14,
            "exact_conservation": True,
            "live_order_capable": False,
        },
        "venue_freshness": {
            "hyperliquid_perp": {"label": "Hyperliquid Perp", "fresh": True, "age_hours": 0.2, "last_bar": "2026-11-24"},
            "binance_cex": {"label": "Binance USD-M", "fresh": True, "age_hours": 0.4, "last_bar": "2026-11-24"},
        },
    }
    fwd_p = gm_dir / "forward_shadow_latest.json"
    fwd_p.write_text(json.dumps(fwd_payload), encoding="utf-8")
    return fwd_p


# ------------------------------------------------------------------------------------------------ 1. Version & Shell
def test_v20_version_shell_and_assets():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    assert ST._app_version() == S.VERSION      # the stream reports the version the server runs
    sw = SW_JS.read_text(encoding="utf-8")
    assert f'const SHELL = "{V.SHELL}";' in sw
    fv = FRONTIER_JS.read_text(encoding="utf-8")
    assert f'version: "{V.VERSION}"' in fv
    assert "mountTotalSystem12PillarChart" in fv
    assert "mountFlashloanMevPanel" in fv
    assert "mountCapitalInMotionCanvas" in fv
    assert "mountIndependentStacksBoard" in fv
    assert "mountTopographicFrontierCanvas" in fv
    assert "mountEdgeCaseRadarAndOscilloscope" in fv


# ------------------------------------------------------------------------------------------------ 2. 4-Mode Real Compute & Cache
def test_v20_four_modes_real_orchestrator_and_flashloan_cache(tmp_path):
    _seed_v20_state(tmp_path)

    # First call computes real 12-Pillar Total-System (or hits warm process cache) + 6-Vector Flashloans
    gm = A2._load_grand_main_live_cockpit(tmp_path, role="owner", total_system_wait_s=None)
    assert json.dumps(gm, allow_nan=False)

    # Mode 1: Real-PC flagship & hl_only + $200k live incremental forward_paper_book + freshness + unified engines
    assert gm["flagship"]["cagr_pct"] == pytest.approx(44.92)
    assert gm["flagship"]["live_order_capable"] is False
    assert gm["hl_only"]["cagr_pct"] == pytest.approx(27.84)
    assert gm["hl_only"]["eligible_sleeves"] == 31
    fpb = gm["forward_paper_book"]
    assert fpb["available"] is True
    assert fpb["starting_nav_usd"] == "200000.00"
    assert fpb["nav_usd"] == "204850.25"
    assert fpb["cumulative_pnl_usd"] == "4850.25"
    assert fpb["return_pct"] == pytest.approx(2.43)
    assert fpb["ticks"] == 7
    assert fpb["live_order_capable"] is False
    vf = gm["venue_freshness"]
    assert vf["available"] is True and vf["fresh_count"] == 2 and vf["all_fresh"] is True
    ues = gm["unified_engines_status"]
    assert ues["total_count"] == 8
    assert {e["id"] for e in ues["engines"]} == {
        "grand_main_paper_book",
        "total_system_12pillar",
        "flashloan_mev_suite",
        "hl_testnet_stack_core",
        "hip3_twin_arb",
        "hl_outcomes_0bp",
        "whale_exit",
        "crypto_paper_book",
    }
    assert all(e["live_order_capable"] is False for e in ues["engines"])

    # Mode 2: 82-Engine Full Omnibus
    omni = gm["full_system_omnibus"]
    assert omni["available"] is True
    assert omni["provenance_tier"] == "OFFLINE_FULL_SYSTEM_INFRA_MODEL"
    assert omni["live_order_capable"] is False
    assert omni["is_live_data"] is False
    assert omni["live_claims"] is False
    assert omni["total_sleeves"] == 82
    assert omni["flagship_separate_margin"]["cagr_pct"] == pytest.approx(61.5)
    assert omni["flagship_separate_margin"]["avg_enb"] == pytest.approx(11.23)
    assert omni["prime_custody_max_prop_50v"]["cagr_pct"] == pytest.approx(96.2)
    assert omni["flagship_separate_margin_070_haircut"]["cagr_pct"] == pytest.approx(10.5)
    assert omni["flagship_separate_margin_2x_cost"]["cagr_pct"] == pytest.approx(15.4)
    assert len(omni["pillars"]) == 2

    # Mode 3: 12-Pillar Total-System (real orchestrator values!)
    ts = gm["total_system_12pillar_suite"]
    assert ts["available"] is True
    assert ts["provenance_tier"] == "OFFLINE_CALIBRATED_12PILLAR_MODEL"
    assert ts["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert ts["live_order_capable"] is False
    assert ts["is_live_data"] is False
    assert ts["live_claims"] is False
    assert len(ts["profiles"]) == 5
    assert set(ts["profiles_by_id"].keys()) == {
        "LP_10V", "BALANCED_20V", "PROP_35V", "MAX_PROP_50V", "DYNAMIC_RATCHET_TOTAL",
    }
    mp = ts["profiles_by_id"]["MAX_PROP_50V"]
    assert mp["cagr_pct"] == pytest.approx(144.73, abs=0.25)
    assert mp["sharpe"] == pytest.approx(2.92, abs=0.05)
    assert mp["max_dd_pct"] == pytest.approx(17.58, abs=0.25)
    assert mp["avg_enb"] == pytest.approx(8.13, abs=0.10)
    assert float(mp["yr1_nav_usd"]) == pytest.approx(366624.65, rel=0.01)
    assert float(mp["yr2_nav_usd"]) == pytest.approx(1197865.23, rel=0.01)
    assert float(mp["yr3_projected_nav_usd"]) == pytest.approx(2931547.56, rel=0.01)
    assert mp["all_7_crises_survived"] is True
    dr = ts["profiles_by_id"]["DYNAMIC_RATCHET_TOTAL"]
    assert dr["cagr_pct"] == pytest.approx(86.39, abs=0.25)
    assert len(ts["pillars"]) == 12
    assert ts["crises_survived"] == 7 and ts["crises_total"] == 7

    # Mode 4: 6-Vector Flashloans & MEV + 8-Gate Safety Verifier
    fl = gm["flashloan_mev_suite"]
    assert fl["available"] is True
    assert fl["mode"] == "DRY_RUN_PLAN_ONLY"
    assert fl["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert fl["provenance_tier"] == "OFFLINE_DRY_RUN_PLAN_ONLY"
    assert fl["live_order_capable"] is False
    assert fl["live_execution_enabled"] is False
    assert fl["is_live_data"] is False
    assert fl["live_claims"] is False
    assert fl["vectors_count"] == 6
    assert {v["vector_id"] for v in fl["vectors"]} == {
        "V1_ATOMIC_DEX_ARB",
        "V2_OEV_LIQUIDATION",
        "V3_PEG_MINT_REDEEM",
        "V4_ATOMIC_REFI_LOOP",
        "V5_JIT_LIQUIDITY",
        "V6_CROSS_DOMAIN_SOLVER",
    }
    sv = fl["safety_verifier"]
    assert sv["verifier_mode"] == "DRY_RUN_VERIFIER_ONLY"
    assert sv["verdict"] == "APPROVED_FOR_PRIVATE_SIM"
    assert sv["gates_passed"] == 8 and sv["gates_total"] == 8
    assert sv["sandwich_extractable_usd"] == pytest.approx(0.0)
    assert sv["adversarial_control_blocked"] is True
    assert len(sv["gates"]) == 8

    # Second call MUST hit process cache cleanly (<0.2s)
    t0 = time.perf_counter()
    gm2 = A2._load_grand_main_live_cockpit(tmp_path, role="owner", total_system_wait_s=None)
    elapsed = time.perf_counter() - t0
    # a cache hit is well under 1 s locally; the Linux Fast Gate runs this beside ~110 suites on parallel workers (3.6 s seen, W66)
    import os as _os
    assert elapsed < (10.0 if (_os.environ.get("CI") or _os.environ.get("PYTEST_XDIST_WORKER")) else 1.0)
    assert gm2["total_system_12pillar_suite"]["profiles_by_id"]["MAX_PROP_50V"]["cagr_pct"] == mp["cagr_pct"]


# ------------------------------------------------------------------------------------------------ 3. On-Disk Override, Fail-Closed & Viewer RBAC
def test_v20_disk_override_fail_closed_and_viewer_rbac(tmp_path):
    _seed_v20_state(tmp_path)
    sum_p = tmp_path / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json"
    d = json.loads(sum_p.read_text(encoding="utf-8"))

    # Tampered live_order_capable=True in total_system_12pillar_suite MUST fail closed!
    d["total_system_12pillar_suite"] = {
        "live_order_capable": True,
        "is_live_data": False,
        "live_claims": False,
        "profiles": [{"profile": "MAX_PROP_50V", "cagr_pct": 999.0}],
    }
    d["flashloan_mev_suite"] = {
        "live_order_capable": True,
        "is_live_data": False,
        "vectors": [{"vector_id": "V1_ATOMIC_DEX_ARB"}],
    }
    sum_p.write_text(json.dumps(d), encoding="utf-8")

    gm_tampered = A2._load_grand_main_live_cockpit(tmp_path, role="owner", total_system_wait_s=0.0)
    assert gm_tampered["total_system_12pillar_suite"]["available"] is False
    assert gm_tampered["total_system_12pillar_suite"]["live_order_capable"] is False
    assert gm_tampered["flashloan_mev_suite"]["available"] is False
    assert gm_tampered["flashloan_mev_suite"]["live_order_capable"] is False

    # Valid on-disk Mode 3 & Mode 4 suites + Viewer RBAC scrubbing via server.for_viewer
    d["total_system_12pillar_suite"] = {
        "live_order_capable": False,
        "is_live_data": False,
        "live_claims": False,
        "starting_capital_usd": "200000.00",
        "profiles": [
            {"profile": "LP_10V", "cagr_pct": 31.6, "sharpe": 2.4, "max_dd_pct": 4.2, "all_7_crises_survived": True},
            {"profile": "MAX_PROP_50V", "cagr_pct": 144.73, "sharpe": 2.92, "max_dd_pct": 17.58, "avg_enb": 8.13,
             "yr1_nav_usd": "366624.65", "yr2_nav_usd": "1197865.23", "yr3_projected_nav_usd": "2931547.56",
             "all_7_crises_survived": True, "cap_usd": 99999},
        ],
        "pillars": [{"pillar_id": f"p{i}", "display_name": f"Pillar {i}", "standalone_cagr_pct": 18.0} for i in range(1, 13)],
    }
    d.pop("flashloan_mev_suite", None)
    sum_p.write_text(json.dumps(d), encoding="utf-8")

    owner_gm = A2._load_grand_main_live_cockpit(tmp_path, role="owner", total_system_wait_s=0.0)
    assert owner_gm["owner_mainnet_cap_usd"] == 30000.0
    assert owner_gm["total_system_12pillar_suite"]["source"] == "grand_main_summary.json"
    assert owner_gm["total_system_12pillar_suite"]["headline"]["max_prop_50v_cagr_pct"] == pytest.approx(144.73)

    viewer_cockpit = S.for_viewer(
        "/api/cockpit",
        {
            "role": "owner",
            "grand_main_stack": {
                **owner_gm,
                "debug_wallet": "0x111122223333444455556666777788889999aaaa",
                "file_path": str(tmp_path / "secret.json"),
            },
        },
    )
    v_gm = viewer_cockpit["grand_main_stack"]
    assert "owner_mainnet_cap_usd" not in v_gm
    assert "file_path" not in v_gm
    assert "0x111122223333444455556666777788889999aaaa" not in json.dumps(v_gm)
    assert '"cap_usd"' not in json.dumps(v_gm)
    assert v_gm["debug_wallet"] == "0x1111…aaaa"


# ------------------------------------------------------------------------------------------------ 4. SSE Stream v20 Payload
def test_v20_stream_grand_main_live_tick_and_fail_closed(tmp_path, monkeypatch):
    fwd_p = _seed_v20_state(tmp_path)
    monkeypatch.setattr(D, "ROOT", tmp_path)
    with ST._GM_LOCK:
        ST._GM_CACHE["sig"] = None
        ST._GM_CACHE["val"] = None

    gm_tick = ST._grand_main()
    assert isinstance(gm_tick, dict)
    assert json.dumps(gm_tick, allow_nan=False)
    assert gm_tick["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert gm_tick["live_order_capable"] is False
    assert gm_tick["forward_paper_book"]["available"] is True
    assert gm_tick["forward_paper_book"]["nav_usd"] == "204850.25"
    assert gm_tick["forward_paper_book"]["ticks"] == 7
    assert gm_tick["unified_engines_status"]["total_count"] == 8
    assert gm_tick["total_system_12pillar_suite"]["provenance_tier"] == "OFFLINE_CALIBRATED_12PILLAR_MODEL"
    assert gm_tick["total_system_12pillar_suite"]["live_order_capable"] is False
    assert gm_tick["total_system_12pillar_suite"]["is_live_data"] is False
    assert gm_tick["flashloan_mev_suite"]["mode"] == "DRY_RUN_PLAN_ONLY"
    assert gm_tick["flashloan_mev_suite"]["vectors_count"] == 6
    assert gm_tick["flashloan_mev_suite"]["gates_passed"] == 8
    assert gm_tick["flashloan_mev_suite"]["live_order_capable"] is False

    # Tampered NaN in forward_shadow_latest.json -> fail closed None!
    fwd_p.write_text('{"status":"ACTIVE","execution_mode":"PAPER_SHADOW_ONLY","live_order_capable":false,"x":NaN}', encoding="utf-8")
    with ST._GM_LOCK:
        ST._GM_CACHE["sig"] = None
        ST._GM_CACHE["val"] = None
    assert ST._grand_main() is None


# ------------------------------------------------------------------------------------------------ 5. Node VM Frontend Tests
def test_v20_frontier_viz_allocator_12pillar_and_flashloan_node_vm(tmp_path):
    _seed_v20_state(tmp_path)
    gm = A2._load_grand_main_live_cockpit(tmp_path, role="owner", total_system_wait_s=None)
    # Inject XSS probes to verify esc() everywhere
    gm["total_system_12pillar_suite"]["pillars"][0]["display_name"] = 'Carry <img src=x onerror=alert(1)>'
    gm["flashloan_mev_suite"]["vectors"][0]["label"] = 'V1 <script>alert(2)</script>'

    gm_json = json.dumps(gm, allow_nan=False)
    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const fvCode = fs.readFileSync(process.argv[1], "utf8");
const gm = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

function makeHost() {
  const listeners = {};
  const host = {
    innerHTML: "",
    style: {},
    clientWidth: 720,
    clientHeight: 220,
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    removeEventListener(ev, fn) { listeners[ev] = (listeners[ev] || []).filter(x => x !== fn); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    _emit(ev, target) { (listeners[ev] || []).forEach(fn => fn({ target })); },
  };
  return host;
}

const sandbox = { window: {}, globalThis: {}, console, Math, Number, String, Array, Object, Date, JSON, WeakMap, Map, Set, RegExp, parseFloat, parseInt, isFinite, isNaN };
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(fvCode, sandbox);
const AF = sandbox.window.ApexFrontier;
if (AF.version !== "26.10.2") throw new Error("Expected version 26.10.2, got " + AF.version);

// 1. Capital Allocator recalculation across modes & profiles
const allocEl = makeHost();
const alloc = AF.mountCapitalAllocator(allocEl, gm, { initialCapitalUsd: 200000, cagrPct: 44.92, maxDdPct: 14.15, modeLabel: "Real-PC Main Stack" });
const st1 = alloc.getState();
alloc.setScenario({ cagrPct: 144.73, maxDdPct: 17.58, modeLabel: "12-Pillar · MAX_PROP_50V" });
const st2 = alloc.getState();
alloc.setCapital(500000);
const st3 = alloc.getState();
const allocHtml = allocEl.innerHTML;

// 2. 12-Pillar Total-System Chart
const t12El = makeHost();
let picked = null;
const t12 = AF.mountTotalSystem12PillarChart(t12El, gm.total_system_12pillar_suite, {
  selectedProfile: "MAX_PROP_50V",
  capitalUsd: 200000,
  onProfileSelect: (pid) => { picked = pid; },
});
const t12Html = t12El.innerHTML;
t12El._emit("click", { getAttribute: (k) => k === "data-fv-ts-profile" ? "DYNAMIC_RATCHET_TOTAL" : null });
const t12StateAfter = t12.getState();

// 3. 6-Vector Flashloan & MEV Panel
const flEl = makeHost();
const fl = AF.mountFlashloanMevPanel(flEl, gm.flashloan_mev_suite, {});
const flHtml = flEl.innerHTML;
const flState = fl.getState();

process.stdout.write(JSON.stringify({ st1, st2, st3, allocHtml, t12Html, picked, t12StateAfter, flHtml, flState }));
"""
    gm_file = tmp_path / "gm.json"
    gm_file.write_text(gm_json, encoding="utf-8")
    res = subprocess.run(["node", "-e", node_script, str(FRONTIER_JS), str(gm_file)], capture_output=True, text=True, encoding="utf-8", check=True, timeout=20)  # node writes UTF-8
    out = json.loads(res.stdout)

    # Allocator math verified across Real-PC -> MAX_PROP_50V -> $500k
    assert out["st1"]["annRetUsd"] == pytest.approx(200000 * 0.4492, rel=1e-4)
    assert out["st1"]["worstDdUsd"] == pytest.approx(-200000 * 0.1415, rel=1e-4)
    assert out["st2"]["annRetUsd"] == pytest.approx(200000 * 1.4473, rel=1e-4)
    assert out["st2"]["yr2NavUsd"] == pytest.approx(200000 * (2.4473 ** 2), rel=1e-4)
    assert out["st2"]["yr3NavUsd"] == pytest.approx(200000 * (2.4473 ** 3), rel=1e-4)
    assert out["st2"]["worstDdUsd"] == pytest.approx(-200000 * 0.1758, rel=1e-4)
    assert out["st3"]["capitalUsd"] == 500000
    assert out["st3"]["annRetUsd"] == pytest.approx(500000 * 1.4473, rel=1e-4)
    assert "Worst Max DD ($)" in out["allocHtml"]
    assert "Yr 1–3 Compounded NAV" in out["allocHtml"]

    # 12-Pillar Total-System Chart verified + XSS escaped
    assert "OFFLINE CALIBRATED MODEL" in out["t12Html"]
    assert "7/7 Crises Survived" in out["t12Html"]
    assert "144.73%" in out["t12Html"]
    assert "DYNAMIC_RATCHET_TOTAL" in out["t12Html"]
    assert "LP_10V" in out["t12Html"]
    assert "<img src=x" not in out["t12Html"]
    assert "&lt;img src=x" in out["t12Html"]
    assert out["picked"] == "DYNAMIC_RATCHET_TOTAL"
    assert out["t12StateAfter"]["selectedProfile"] == "DYNAMIC_RATCHET_TOTAL"
    assert out["t12StateAfter"]["profileCount"] == 5
    assert out["t12StateAfter"]["pillarCount"] == 12

    # 6-Vector Flashloan & MEV Panel verified + XSS escaped
    assert "DRY_RUN_PLAN_ONLY" in out["flHtml"]
    assert "APPROVED_FOR_PRIVATE_SIM" in out["flHtml"]
    assert "8/8 Safety Gates PASS" in out["flHtml"]
    assert "Adversarial 5%-Slip/Public Control: BLOCKED" in out["flHtml"]
    assert "<script>alert(2)</script>" not in out["flHtml"]
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in out["flHtml"]
    assert out["flState"]["vectorCount"] == 6
    assert out["flState"]["gatesPassed"] == 8


def test_v20_app_js_3mode_switcher_engines_strip_and_viewer_rbac(tmp_path):
    _seed_v20_state(tmp_path)
    gm = A2._load_grand_main_live_cockpit(tmp_path, role="owner", total_system_wait_s=None)
    gm_file = tmp_path / "gm_app.json"
    gm_file.write_text(json.dumps(gm, allow_nan=False), encoding="utf-8")

    node_script = r"""
const fs = require("fs");
const vm = require("vm");
const appCode = fs.readFileSync(process.argv[1], "utf8");
const gm = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

function runMode(role, preview, heroMode, hash) {
  const els = {};
  const mkEl = (id) => ({
    id, innerHTML: "", textContent: "", value: "", hidden: false, open: false, dataset: {},
    style: { setProperty() {} },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, setAttribute() {}, getAttribute() { return ""; },
    focus() {}, querySelector() { return null; }, querySelectorAll() { return []; },
    showModal() {}, close() {},
  });
  const metas = { "apex-token": "tok_test", "apex-role": role, "apex-who": role === "viewer" ? "LP" : "owner" };
  const body = mkEl("body");
  const view = mkEl("view");
  const document = {
    body, hidden: false, documentElement: mkEl("html"),
    querySelector(s) {
      const mm = /^meta\[name="([^"]+)"\]$/.exec(s);
      if (mm) return { content: metas[mm[1]] || "" };
      if (s === "#view") return view;
      return (els[s] = els[s] || mkEl(s));
    },
    querySelectorAll() { return []; },
    addEventListener() {}, dispatchEvent() {},
  };
  const storeMap = { "apex2.heroMode": JSON.stringify(heroMode), "apex2.money": JSON.stringify("paper") };
  const localStorage = {
    getItem: (k) => (k in storeMap ? storeMap[k] : null),
    setItem: (k, v) => { storeMap[k] = String(v); },
    removeItem: (k) => { delete storeMap[k]; },
    get length() { return Object.keys(storeMap).length; },
    key: (i) => Object.keys(storeMap)[i] || null,
  };
  const sessionStorage = {
    getItem: (k) => (preview && k === "apexPreview" ? "investor" : null),
    setItem() {}, removeItem() {},
  };
  const ctx = {
    window: {}, document, location: { hash, protocol: "http:", search: "", pathname: "/", reload() {}, replace() {} },
    history: { replaceState() {} }, navigator: {}, localStorage, sessionStorage,
    addEventListener() {}, removeEventListener() {}, scrollTo() {}, matchMedia: () => ({ matches: false }),
    fetch: () => new Promise(() => {}),
    setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
    URLSearchParams, CustomEvent: function () {}, console, Math, Date, Number, String, Array, Object, JSON, Set, Map, RegExp, encodeURIComponent, decodeURIComponent, isFinite,
  };
  ctx.window = ctx;
  vm.runInNewContext(appCode + "\nthis.__EXPORTS = { PAGES, DATA, UI, drawChrome };", ctx);
  const now = Date.now();
  ctx.__EXPORTS.DATA["/api/cockpit"] = { body: { grand_main_stack: gm, workspaces: [] }, at: now };
  ctx.__EXPORTS.DATA["/api/overview"] = { body: { health: { bad: [] }, loops: [], flags: [] }, at: now };
  ctx.__EXPORTS.DATA["/api/runners"] = { body: { runners: [{ name: "stack_combo", equity: 10500, start_equity: 10000, curve: [] }] }, at: now };
  ctx.__EXPORTS.DATA["/api/desk"] = { body: { open: [], trades: [], closed: [] }, at: now };
  ctx.__EXPORTS.DATA["/api/strategies"] = { body: { rows: {}, stacks: [], dynamic: {} }, at: now };
  const isStacks = hash.includes("strategies/stacks");
  const html = isStacks
    ? ctx.__EXPORTS.PAGES.strategies.render({ sec: "strategies", tab: "stacks", rest: [] })
    : ctx.__EXPORTS.PAGES.home.render({ sec: "home", tab: "overview", rest: [] });
  ctx.__EXPORTS.drawChrome({ sec: "home", tab: "overview" });
  return { html, tabbar: (els["#tabbar"] || {}).innerHTML || "" };
}

const out = {
  ownerRealPc: runMode("owner", false, "real_pc", "#/home/overview"),
  ownerOmnibus: runMode("owner", false, "omnibus_82", "#/home/overview"),
  ownerTotal12: runMode("owner", false, "total_12pillar", "#/home/overview"),
  ownerStacks12: runMode("owner", false, "total_12pillar", "#/strategies/stacks"),
  viewerRealPc: runMode("viewer", false, "real_pc", "#/home/overview"),
  previewRealPc: runMode("owner", true, "real_pc", "#/home/overview"),
};
process.stdout.write(JSON.stringify(out));
"""
    res = subprocess.run(["node", "-e", node_script, str(APP_JS), str(gm_file)], capture_output=True, text=True, encoding="utf-8", check=True, timeout=20)  # node writes UTF-8
    out = json.loads(res.stdout)

    # Owner Mode 1 (#/home/overview)
    h1 = out["ownerRealPc"]["html"]
    assert 'data-v20-mode-switcher="1"' in h1
    assert 'data-hero-mode="real_pc"' in h1
    assert 'data-hero-mode="omnibus_82"' in h1
    assert 'data-hero-mode="total_12pillar"' in h1
    assert 'data-realpc-view="separate"' in h1
    assert 'data-realpc-view="hl_only"' in h1
    assert 'data-v20-paper-book="1"' in h1
    assert "$204,850" in h1
    assert 'data-v20-engines-strip="1"' in h1
    for eng_name in (
        "Grand Main Paper Book",
        "12-Pillar Total System",
        "6-Vector Flashloans &amp; MEV",
        "HIP-3 Twin Arb (twin_exec)",
        "HL Outcomes (0bp)",
        "Whale Exit",
        "Crypto Paper Book",
    ):
        assert eng_name in h1
    assert "Tick All Engines (Paper)" in h1
    assert "Tick Paper Now" in h1
    assert out["ownerRealPc"]["tabbar"].count("<a ") == 6

    # Owner Mode 2 (82-Engine Full Omnibus)
    h2 = out["ownerOmnibus"]["html"]
    assert 'data-v20-omnibus-panel="1"' in h2
    assert 'data-omni-variant="separate"' in h2
    assert 'data-omni-variant="prime_max"' in h2
    assert 'data-omni-variant="haircut_070"' in h2
    assert 'data-omni-variant="cost_2x"' in h2
    assert "61.5%" in h2 and "96.2%" in h2 and "10.5%" in h2 and "15.4%" in h2
    assert "11.23" in h2
    assert "OFFLINE_FULL_SYSTEM_INFRA_MODEL" in h2

    # Owner Mode 3 (12-Pillar Total-System + Flashloans & MEV) on BOTH #/home/overview AND #/strategies/stacks
    h3 = out["ownerTotal12"]["html"]
    assert "OFFLINE CALIBRATED MODEL" in h3
    assert "DRY-RUN PLAN ONLY" in h3
    assert "144.73%" in h3
    assert 'id="fv-home-total12"' in h3
    assert 'id="fv-home-flashloan"' in h3
    assert 'id="fv-home-allocator"' in h3

    hs3 = out["ownerStacks12"]["html"]
    assert 'data-gm-hero="1"' in hs3
    assert 'data-v20-mode-switcher="1"' in hs3
    assert 'id="fv-stacks-total12"' in hs3
    assert 'id="fv-stacks-flashloan"' in hs3

    # Viewer & Owner Investor Preview RBAC: ZERO data-act=, ZERO Tick All Engines (Paper), 5-tab mobile bar
    for label in ("viewerRealPc", "previewRealPc"):
        vh = out[label]["html"]
        assert "data-act=" not in vh
        assert "Tick All Engines (Paper)" not in vh
        assert "Tick Paper Now" not in vh
        assert "data-enter-preview=" not in vh
        assert 'data-v20-engines-strip="1"' in vh
        assert out[label]["tabbar"].count("<a ") == 5

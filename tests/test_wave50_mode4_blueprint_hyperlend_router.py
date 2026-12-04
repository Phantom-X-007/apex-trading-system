"""Wave 50-3 Tests: Mode 4 Flashloan Canonical Schema, Engine #5 CLMM Live Scanner & Dynamic
Testnet Runner, HyperLend Projected Trigger Profit (Decimal), and Multi-Venue Verified VIP0 Fees."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import json
from pathlib import Path

import pytest

from apex.app import apex2_data as A2
from apex.fund import apex_grand_combined_main_stack as GM
from apex.fund import hyperlend_liquidation_indexer as HLEND
from apex.fund import max_profit_live_blueprint as MPB
from apex.fund import multi_venue_router as MVR


# ---------------------------------------------------------------------------
# 1. Mode 4 Flashloan & MEV Suite Canonical Schema + apex2_data Round-Trip
# ---------------------------------------------------------------------------
def test_mode4_flashloan_suite_8_of_8_allocated_and_apex2_roundtrip() -> None:
    raw = GM._build_flashloan_mev_suite()
    json.dumps(raw, allow_nan=False)

    # Constitutional safety & backward-compatible flat keys
    assert raw["live_order_capable"] is False
    assert raw["live_execution_enabled"] is False
    assert raw["is_live_data"] is False
    assert raw["live_claims"] is False
    assert raw["mode"] == "DRY_RUN_PLAN_ONLY"
    assert raw["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert raw["safety_gates_total"] == 8
    assert raw["safety_gates_passed"] == 8
    assert raw["verdict"] == "APPROVED_FOR_PRIVATE_SIM"
    assert raw["approved_for_private_sim"] is True
    assert len(raw["safety_gates"]) == 8

    # Canonical nested safety_verifier
    sv = raw["safety_verifier"]
    assert sv["verifier_mode"] == "DRY_RUN_VERIFIER_ONLY"
    assert sv["verdict"] == "APPROVED_FOR_PRIVATE_SIM"
    assert sv["approved_for_private_sim"] is True
    assert sv["gates_passed"] == 8
    assert sv["gates_total"] == 8
    assert sv["gates_blocked"] == 0
    assert sv["gates_warned"] == 0
    assert sv["expected_net_profit_usd"] > 0.0
    assert sv["sandwich_extractable_usd"] == pytest.approx(0.0)
    assert sv["max_worst_case_loss_usd"] == pytest.approx(0.0)
    assert sv["adversarial_control_blocked"] is True
    assert len(sv["adversarial_blocker_codes"]) >= 1
    assert len(sv["gates"]) == 8
    assert all(g["status"] == "PASS" for g in sv["gates"])

    # Canonical nested allocator_summary + per-vector allocated bool
    alloc = raw["allocator_summary"]
    assert alloc["total_candidates"] == 6
    assert alloc["executable_count"] == 6
    assert alloc["allocated_count"] >= 4
    assert alloc["total_expected_net_profit_usd"] > 0.0
    assert alloc["total_daily_expected_net_profit_usd"] > 0.0
    assert alloc["total_flashloan_notional_usd"] > 0.0
    assert alloc["total_margin_allocated_usd"] > 0.0
    assert alloc["total_gas_allocated_usd"] > 0.0
    assert alloc["portfolio_capital_velocity_multiplier"] > 0.0

    vecs = raw["vectors"]
    assert len(vecs) == 6
    assert all(isinstance(v["allocated"], bool) for v in vecs)
    assert sum(1 for v in vecs if v["allocated"]) == alloc["allocated_count"]

    # Round-trip through apex2_data._normalize_flashloan_mev_suite and _build_flashloan_mev_suite
    norm = A2._normalize_flashloan_mev_suite(raw, source="grand_main_summary.json")
    json.dumps(norm, allow_nan=False)
    assert norm["available"] is True
    assert norm["mode"] == "DRY_RUN_PLAN_ONLY"
    assert norm["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert norm["live_order_capable"] is False
    assert norm["live_execution_enabled"] is False
    assert norm["vectors_count"] == 6

    nsv = norm["safety_verifier"]
    assert nsv["verdict"] == "APPROVED_FOR_PRIVATE_SIM"
    assert nsv["approved_for_private_sim"] is True
    assert nsv["gates_passed"] == 8
    assert nsv["gates_total"] == 8
    assert nsv["gates_blocked"] == 0
    assert nsv["adversarial_control_blocked"] is True
    assert len(nsv["gates"]) == 8

    nalloc = norm["allocator_summary"]
    assert nalloc["total_candidates"] == 6
    assert nalloc["executable_count"] == 6
    assert nalloc["allocated_count"] == alloc["allocated_count"]
    assert nalloc["total_expected_net_profit_usd"] == pytest.approx(alloc["total_expected_net_profit_usd"], abs=0.01)
    assert nalloc["total_flashloan_notional_usd"] == pytest.approx(alloc["total_flashloan_notional_usd"], abs=0.01)
    assert nalloc["total_margin_allocated_usd"] == pytest.approx(alloc["total_margin_allocated_usd"], abs=0.01)

    built = A2._build_flashloan_mev_suite({"flashloan_mev_suite": raw}, direct=False)
    assert built["available"] is True
    assert built["source"] == "grand_main_summary.json"
    assert built["safety_verifier"]["gates_passed"] == 8
    assert built["allocator_summary"]["allocated_count"] == alloc["allocated_count"]


# ---------------------------------------------------------------------------
# 2. Master Profit Blueprint: 12/12 Active Engines + CLMM Live Scanner + Dynamic Runner
# ---------------------------------------------------------------------------
def test_master_blueprint_12_of_12_active_clmm_live_scanner_and_dynamic_runner(tmp_path: Path) -> None:
    # A. Missing runner.txt falls back safely to stack_core; offline baseline CLMM scanner still runs
    bp_default = MPB.build_max_profit_live_blueprint(tmp_path, write=False, live=False)
    json.dumps(bp_default, allow_nan=False)
    assert bp_default["live_order_capable"] is False
    assert bp_default["testnet_runner"] == "stack_core"
    assert bp_default["summary"]["total_master_engines"] == 12
    assert bp_default["summary"]["offline_engine_ready"] == 0
    active_total = (
        bp_default["summary"]["live_testnet_active"]
        + bp_default["summary"]["live_paper_or_scanner_active"]
        + bp_default["summary"]["dry_run_ready_for_keys"]
    )
    # Wave 57 A3 zero-data honesty (#481): an empty state folder backs no engine, so all 12 report OFFLINE, never "active"
    assert active_total == 0
    assert bp_default["summary"]["offline_engines"] == 12

    eng5 = next(e for g in bp_default["groups"] for e in g["engines"] if e["id"] == "V4_V5_CLMM_JIT_REFI")
    assert eng5["rank"] == 5
    assert eng5["status"] == "OFFLINE"
    assert eng5["live_proof"].startswith("NO DATA")
    assert eng5["clmm_scanner_metrics"]["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert eng5["clmm_scanner_metrics"]["live_order_capable"] is False
    assert eng5["clmm_scanner_metrics"]["pools_scored"] >= 3
    assert eng5["clmm_scanner_metrics"]["snapshot_source"] == "VERIFIED_BASELINE_FALLBACK"
    assert bp_default["clmm_live_scanner"]["pools_scored"] >= 3
    assert bp_default["clmm_live_scanner"]["viable_pools_count"] >= 1
    assert "stack_omni" not in bp_default["testnet_runner"]
    eng10 = next(e for g in bp_default["groups"] for e in g["engines"] if e["id"] == "STACK_OMNI_ALL_PILLARS")
    assert "stack_core" in eng10["name"]
    assert "stack_omni" not in eng10["name"]

    # B. Malicious runner.txt traversal is sanitized back to stack_core
    tn_dir = tmp_path / "state" / "testnet"
    tn_dir.mkdir(parents=True, exist_ok=True)
    (tn_dir / "runner.txt").write_text("../../etc/passwd\n", encoding="utf-8")
    bp_bad = MPB.build_max_profit_live_blueprint(tmp_path, write=False, live=False)
    assert bp_bad["testnet_runner"] == "stack_core"

    # C. Valid runner.txt + live onchain_mev snapshot upgrades CLMM snapshot_source & interpolates runner
    (tn_dir / "runner.txt").write_text("stack_combo\n", encoding="utf-8")
    (tn_dir / "gear.txt").write_text("2\n", encoding="utf-8")
    mev_dir = tmp_path / "state" / "paper" / "onchain_mev"
    mev_dir.mkdir(parents=True, exist_ok=True)
    (mev_dir / "latest.json").write_text(
        json.dumps({
            "live_order_capable": False,
            "hyperevm_chain": {"est_atomic_tx_gas_usd": 0.04, "hype_usd": 26.0},
            "hyperevm_vs_hypercore_arbs": [
                {"symbol": "UETH", "dex": "prjx", "evm_px": 2100.0, "pool_liq_usd": 1_250_000.0},
            ],
            "lst_peg_dislocations": [
                {"symbol": "KHYPE", "cheapest_dex": "nest", "cheapest_native_rate": 1.025, "total_pool_liq_usd": 4_100_000.0},
            ],
            "counts": {"hyperevm_pools_scanned": 5},
        }),
        encoding="utf-8",
    )
    bp_live = MPB.build_max_profit_live_blueprint(tmp_path, write=True, live=False)
    assert bp_live["testnet_runner"] == "stack_combo"
    assert bp_live["testnet_gear"] == "2"
    assert bp_live["summary"]["offline_engine_ready"] == 0
    assert bp_live["clmm_live_scanner"]["snapshot_source"] == "LIVE_ONCHAIN_MEV_SNAPSHOT"
    assert bp_live["clmm_live_scanner"]["pools_scored"] == 2
    eng5_live = next(e for g in bp_live["groups"] for e in g["engines"] if e["id"] == "V4_V5_CLMM_JIT_REFI")
    assert eng5_live["status"] == "LIVE_SCANNER_ACTIVE"
    assert "LIVE_ONCHAIN_MEV_SNAPSHOT" in eng5_live["live_proof"]
    eng10_live = next(e for g in bp_live["groups"] for e in g["engines"] if e["id"] == "STACK_OMNI_ALL_PILLARS")
    assert "stack_combo" in eng10_live["name"]
    # Wave 53/57: engine 10's proof names the runner only when mainnet is armed; without a live_edge_book snapshot it is honest NO DATA
    assert eng10_live["status"] == "OFFLINE" and eng10_live["live_proof"].startswith("NO DATA")
    assert "stack_combo" in bp_live["concentrated_launch_calibration"]["allocation_weights"][1]["bucket"]


# ---------------------------------------------------------------------------
# 3. HyperLend AT_RISK Exact Decimal Trigger Profit vs Honest $0 Instant Profit
# ---------------------------------------------------------------------------
def _encode_acct_words(col_usd: float, debt_usd: float, lt_bp: int, hf: float) -> str:
    words = [
        int(round(col_usd * 1e8)),
        int(round(debt_usd * 1e8)),
        0,
        int(lt_bp),
        int(lt_bp - 500),
        int(round(hf * 1e18)),
    ]
    return "0x" + "".join(hex(w)[2:].rjust(64, "0") for w in words)


def test_hyperlend_at_risk_projected_trigger_profit_and_honest_zero_instant(tmp_path: Path) -> None:
    addr_at_risk = "0x1111111111111111111111111111111111111111"
    addr_crit = "0x2222222222222222222222222222222222222222"
    addr_healthy = "0x3333333333333333333333333333333333333333"

    # AT_RISK borrower: HF = 1.20, $100,000 debt, gas = $0.08
    # Exact Decimal at HF=0.99 trigger: 50% CF ($50,000) * 6.0% bonus * 85% post-OEV - $0.08 = $2,549.92
    ev_ar = HLEND.evaluate_borrower_liquidation(
        addr_at_risk,
        {"collateral_usd": 146_341.46, "debt_usd": 100_000.0, "liquidation_threshold": 0.82, "health_factor": 1.20},
        gas_usd=0.08,
    )
    assert ev_ar["tier"] == "AT_RISK"
    assert ev_ar["instant_est_net_profit_usd"] == 0.0
    assert ev_ar["projected_trigger_net_profit_usd"] == pytest.approx(2549.92, abs=1e-6)
    assert ev_ar["trigger_net_profit_usd"] == pytest.approx(2549.92, abs=1e-6)
    assert ev_ar["est_net_profit_usd"] == pytest.approx(2549.92, abs=1e-6)
    assert ev_ar["close_factor"] == pytest.approx(0.50)
    assert ev_ar["est_repay_usd"] == pytest.approx(50_000.0)
    assert ev_ar["profit_basis"] == "PROJECTED_AT_HF_099_TRIGGER"

    # CRITICAL_WATCH borrower: HF = 1.04, $200,000 debt -> 100,000 * 0.06 * 0.85 - 0.08 = $5,099.92
    ev_crit = HLEND.evaluate_borrower_liquidation(
        addr_crit,
        {"collateral_usd": 253_658.54, "debt_usd": 200_000.0, "liquidation_threshold": 0.82, "health_factor": 1.04},
        gas_usd=0.08,
    )
    assert ev_crit["tier"] == "CRITICAL_WATCH"
    assert ev_crit["instant_est_net_profit_usd"] == 0.0
    assert ev_crit["projected_trigger_net_profit_usd"] == pytest.approx(5099.92, abs=1e-6)
    assert ev_crit["est_net_profit_usd"] == pytest.approx(5099.92, abs=1e-6)

    # HEALTHY borrower: HF = 1.85 -> $0 instant and $0 projected
    ev_ok = HLEND.evaluate_borrower_liquidation(
        addr_healthy,
        {"collateral_usd": 225_000.0, "debt_usd": 100_000.0, "liquidation_threshold": 0.82, "health_factor": 1.85},
        gas_usd=0.08,
    )
    assert ev_ok["tier"] == "HEALTHY"
    assert ev_ok["instant_est_net_profit_usd"] == 0.0
    assert ev_ok["projected_trigger_net_profit_usd"] == 0.0
    assert ev_ok["est_net_profit_usd"] == 0.0

    # End-to-end mocked scan with $1.5M AT_RISK + $200k CRITICAL + $100k HEALTHY (0 liquidatable now)
    hex_by_addr = {
        addr_at_risk: _encode_acct_words(2_200_000.0, 1_500_000.0, 8200, 1.20),
        addr_crit: _encode_acct_words(253_658.54, 200_000.0, 8200, 1.04),
        addr_healthy: _encode_acct_words(225_000.0, 100_000.0, 8200, 1.85),
    }

    def mock_rpc(url, payload, timeout_s):
        if isinstance(payload, list):
            if payload[0]["method"] == "eth_blockNumber":
                return [{"id": 1, "result": "0x31c0000"}, {"id": 2, "result": "0x5f5e100"}]
            out = []
            for p in payload:
                user_addr = "0x" + p["params"][0]["data"][-40:]
                out.append({"id": p["id"], "result": hex_by_addr[user_addr]})
            return out
        if payload.get("method") == "eth_getLogs":
            return {
                "result": [
                    {"topics": [HLEND.TOPIC_BORROW, "0x" + "0" * 64, "0x" + "0" * 24 + a[2:]]}
                    for a in hex_by_addr
                ]
            }
        return {}

    res = HLEND.run_hyperlend_liquidation_scan(tmp_path, write=True, live=False, lookback_chunks=1, rpc_post=mock_rpc)
    json.dumps(res, allow_nan=False)
    assert res["live_order_capable"] is False
    assert res["counts"]["liquidatable_now"] == 0
    assert res["counts"]["instant_liq_net_profit_usd"] == 0.0
    assert res["counts"]["at_risk_hf_le_125"] == 1
    assert res["counts"]["critical_watch_hf_le_108"] == 1
    assert res["counts"]["projected_at_risk_profit_usd"] > 38_000.0
    assert res["counts"]["critical_staged_net_profit_usd"] > 5_000.0
    assert res["counts"]["projected_watchlist_net_profit_usd"] == pytest.approx(
        res["counts"]["projected_at_risk_profit_usd"] + res["counts"]["critical_staged_net_profit_usd"],
        abs=0.01,
    )
    assert res["summary"]["projected_at_risk_profit_usd"] == res["counts"]["projected_at_risk_profit_usd"]
    assert res["summary"]["instant_liq_net_profit_usd"] == 0.0
    assert res["summary"]["closest_hf"] == pytest.approx(1.04, abs=1e-4)


# ---------------------------------------------------------------------------
# 4. Multi-Venue Router Verified VIP0 Fee Schedule Provenance & Determinism
# ---------------------------------------------------------------------------
def test_multi_venue_router_ground_truth_vip0_fee_provenance_and_determinism() -> None:
    # Exact GROUND_TRUTH.md §1.1/§1.2 VIP0 cost schedules
    expected_costs = {
        "hyperliquid": Decimal("6.50"),
        "binance": Decimal("7.00"),
        "bybit": Decimal("7.50"),
        "okx": Decimal("7.00"),
    }
    for venue, exp_bp in expected_costs.items():
        cost_bp, verified = MVR._venue_cost_bp(venue)
        assert cost_bp == exp_bp
        assert verified is True
        c2, v2, src, tier_src = MVR._venue_fee_detail(venue)
        assert c2 == exp_bp and v2 is True
        assert src == "GROUND_TRUTH_DOC_TIER0_VERIFIED"
        assert tier_src == "GROUND_TRUTH_VERIFIED_VIP0"

    # Non-tier0 venues stay honestly unverified
    for unv in ("mt5", "solana_dex", "polymarket"):
        _c, v_flag = MVR._venue_cost_bp(unv)
        assert v_flag is False

    scan = {
        "cross_venue_funding_spreads": [
            {"symbol": "BTC", "ext_venue": "Binance", "spread_ann_pct": 42.0, "breakeven_days": 2.0, "action": "short HL / long Bin"},
            {"symbol": "ETH", "ext_venue": "Bybit", "spread_ann_pct": 38.0, "breakeven_days": 2.5, "action": "short HL / long Bybit"},
            {"symbol": "SOL", "ext_venue": "OKX", "spread_ann_pct": 35.0, "breakeven_days": 3.0, "action": "short HL / long OKX"},
        ],
        "hyperliquid_spot_perp_basis": [{"symbol": "HYPE", "basis_bp": 14.0}],
        "solana_dex_arbs": [{"symbol": "WIF", "spread_bp": 35.0, "min_pool_liq_usd": 120_000.0}],
    }
    fixed_now = dt.datetime(2026, 11, 25, 14, 0, tzinfo=dt.timezone.utc)
    p1 = MVR.build_multi_venue_routing_plan(
        capital_usd=Decimal("200000.00"),
        edge_scan=scan,
        now_utc=fixed_now,
        cycle_id="w50test",
        mode="institutional",
    )
    p2 = MVR.build_multi_venue_routing_plan(
        capital_usd=Decimal("200000.00"),
        edge_scan=scan,
        now_utc=fixed_now,
        cycle_id="w50test",
        mode="institutional",
    )
    json.dumps(p1, allow_nan=False)
    assert p1["plan_sha256"] == p2["plan_sha256"]
    assert p1["live_order_capable"] is False
    assert p1["cross_venue_margin_netting"] is False
    assert p1["fee_schedule_verified"] is True
    assert p1["fee_schedule_source"] == "GROUND_TRUTH_DOC_TIER0_VERIFIED"
    assert p1["fee_schedule_tier_source"] == "GROUND_TRUTH_VERIFIED_VIP0"

    by_venue = {v["venue"]: v for v in p1["venue_summary"]}
    for venue, exp_bp in expected_costs.items():
        assert by_venue[venue]["est_one_way_cost_bp"] == pytest.approx(float(exp_bp))
        assert by_venue[venue]["fee_schedule_verified"] is True
        assert by_venue[venue]["fee_schedule_source"] == "GROUND_TRUTH_DOC_TIER0_VERIFIED"
        assert by_venue[venue]["fee_schedule_tier_source"] == "GROUND_TRUTH_VERIFIED_VIP0"

    tier0_tickets = [t for t in p1["tickets"] if t["venue"] in expected_costs]
    assert len(tier0_tickets) >= 6
    for t in tier0_tickets:
        assert t["fee_schedule_verified"] is True
        assert t["fee_schedule_source"] == "GROUND_TRUTH_DOC_TIER0_VERIFIED"
        assert t["fee_schedule_tier_source"] == "GROUND_TRUTH_VERIFIED_VIP0"
        assert t["est_one_way_cost_bp"] == pytest.approx(float(expected_costs[t["venue"]]))

    # Concentrated mode excluding MT5/OKX/Polymarket with only tier0 perp tickets reports all_tickets_fee_schedule_verified=True
    conc = MVR.build_multi_venue_routing_plan(
        capital_usd=Decimal("50000.00"),
        edge_scan={"cross_venue_funding_spreads": scan["cross_venue_funding_spreads"][:2]},
        now_utc=fixed_now,
        cycle_id="w50conc",
        mode="concentrated_max_profit",
    )
    assert conc["tickets_count"] >= 4
    assert conc["all_tickets_fee_schedule_verified"] is True

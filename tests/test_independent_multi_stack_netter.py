"""Offline verification suite for APEX Wave 22 Independent Multi-Stack & Pre-Execution Netting Engine.

Proves:
  1. Pure Python stdlib-only top-level invariant + REGISTRY_TRIALS lockstep.
  2. Constitutional safety: PAPER_SHADOW_ONLY, LIVE_ORDER_CAPABLE=False, live=True -> PermissionError.
  3. Exact Same-Account Pre-Execution Netting identities:
       - G_gross >= G_net
       - G_gross - G_net == 2 * V_crossed
       - Margin utilization strictly <= 80% cap (proportional scale-down if breached)
       - Independent stack HALT zeros only that stack and is never blocked
       - Exact Decimal fee savings >= $0.00
  4. Mandatory Lookahead Shuffling Proof (bit-for-bit prefix_sha256_16 invariance at every bar <= t
     when future bars > t are mutated or permuted) + exact $0.00 Decimal conservation residual.
  5. Strict RFC-8259 JSON serialization (allow_nan=False) across all payloads, benchmark frontier,
     and 10-vector Smart Edge-Case & Flashloan/MEV Opportunity Radar.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
import sys
from pathlib import Path
import pytest

from apex.fund import independent_multi_stack_netter as IMSN
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "apex" / "fund" / "independent_multi_stack_netter.py"


def test_pure_stdlib_and_trials_lockstep():
    tree = ast.parse(MOD_PATH.read_text(encoding="utf-8"))
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed, alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.module == "apex.trials":
                continue
            assert node.level == 0 and node.module is not None
            assert node.module.split(".")[0] in allowed, node.module
    assert IMSN.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert IMSN.LIVE_ORDER_CAPABLE is False
    assert IMSN.FEE_SCHEDULE_VERIFIED is False
    assert IMSN.ADVISORY_ONLY is True


def test_constitutional_live_guard_refuses_live_true():
    with pytest.raises(PermissionError):
        IMSN.compute_pre_execution_netting({"STACK_01_CARRY": {"BTC": 0.2}}, live=True)
    with pytest.raises(PermissionError):
        IMSN.simulate_causal_netted_series([], live=True)
    with pytest.raises(PermissionError):
        IMSN.build_independent_multi_stack_payload(live=True)


def test_same_account_pre_execution_netting_identities_and_halt_isolation():
    positions = {
        "STACK_01_CARRY": {"BTC_PERP": -0.60, "SOL_PERP": -0.40},
        "STACK_02_TREND": {"BTC_PERP": 0.50, "SOL_PERP": 0.30, "XAU_PAXG": 0.45},
        "STACK_03_EVENT_DRIVEN": {"SOL_PERP": -0.10, "ALT_BASKET": -0.35},
    }
    res = IMSN.compute_pre_execution_netting(positions, equity_usd=Decimal("200000.00"))
    # Gross = 0.60 + 0.50 (BTC=1.10) + 0.40 + 0.30 + 0.10 (SOL=0.80) + 0.45 + 0.35 = 2.70
    # Net = |-0.10| + |-0.20| + 0.45 + 0.35 = 1.10
    assert res["gross_leverage_unnetted"] == pytest.approx(2.70, abs=1e-4)
    assert res["net_leverage_market"] == pytest.approx(1.10, abs=1e-4)
    assert res["internal_crossed_weight"] == pytest.approx(0.80, abs=1e-4)  # 0.5 * (2.70 - 1.10)
    assert res["netting_compression_pct"] == pytest.approx((1.60 / 2.70) * 100.0, abs=0.05)
    assert res["margin_util_netted_pct"] < res["margin_util_unnetted_pct"]
    assert res["exact_margin_cap_respected"] is True
    assert Decimal(res["rebal_fee_saved_usd"]) > Decimal("0.00")
    assert Decimal(res["annual_fee_saved_usd"]) > Decimal("0.00")

    # Independent stack HALT isolates STACK_02_TREND without touching STACK_01 or STACK_03
    res_halted = IMSN.compute_pre_execution_netting(
        positions,
        equity_usd=Decimal("200000.00"),
        halted_stacks=("STACK_02_TREND",),
    )
    assert res_halted["halted_stacks"] == ["STACK_02_TREND"]
    assert res_halted["active_stacks_count"] == 2
    assets_after = {r["asset"]: r["net_weight"] for r in res_halted["per_asset_netting"]}
    assert "XAU_PAXG" not in assets_after
    assert assets_after["BTC_PERP"] == pytest.approx(-0.60, abs=1e-5)

    # Margin cap enforcement fails closed under extreme gross leverage
    extreme = {
        "STACK_01_CARRY": {"BTC": 4.0, "ETH": 4.0},
        "STACK_02_TREND": {"SOL": 4.0},
    }
    res_cap = IMSN.compute_pre_execution_netting(extreme, margin_rate=0.15, max_margin_util=0.80)
    assert res_cap["exact_margin_cap_respected"] is True
    assert res_cap["margin_util_netted_pct"] <= 80.0
    assert res_cap["margin_cap_scale_applied"] < 1.0


def test_causal_lookahead_shuffling_prefix_invariance_and_decimal_conservation():
    base_bars = [
        {
            "bar_date": "2026-11-01",
            "stack_weights": {
                "STACK_01_CARRY": {"BTC": -0.40, "ETH": -0.20},
                "STACK_02_TREND": {"BTC": 0.35, "SOL": 0.30},
            },
            "asset_returns": {"BTC": 0.02, "ETH": 0.01, "SOL": 0.04},
        },
        {
            "bar_date": "2026-11-02",
            "stack_weights": {
                "STACK_01_CARRY": {"BTC": -0.30, "ETH": -0.25},
                "STACK_02_TREND": {"BTC": 0.45, "SOL": 0.20},
            },
            "asset_returns": {"BTC": -0.015, "ETH": -0.01, "SOL": 0.025},
        },
        {
            "bar_date": "2026-11-03",
            "stack_weights": {
                "STACK_01_CARRY": {"BTC": -0.50, "ETH": -0.10},
                "STACK_02_TREND": {"BTC": 0.20, "SOL": 0.40},
            },
            "asset_returns": {"BTC": 0.03, "ETH": 0.02, "SOL": -0.02},
        },
        {
            "bar_date": "2026-11-04",
            "stack_weights": {
                "STACK_01_CARRY": {"BTC": -0.20, "ETH": -0.30},
                "STACK_02_TREND": {"BTC": 0.50, "SOL": 0.15},
            },
            "asset_returns": {"BTC": 0.01, "ETH": -0.03, "SOL": 0.05},
        },
    ]
    mutated_bars = [dict(b) for b in base_bars]
    # Arbitrarily mutate future bars > index 1 (indices 2 and 3)
    mutated_bars[2] = {
        "bar_date": "2026-11-03",
        "stack_weights": {"STACK_01_CARRY": {"BTC": 0.99}, "STACK_02_TREND": {"SOL": -0.88}},
        "asset_returns": {"BTC": -0.45, "ETH": 0.60, "SOL": -0.35},
    }
    mutated_bars[3] = {
        "bar_date": "2026-11-04",
        "stack_weights": {"STACK_01_CARRY": {"BTC": -0.90}},
        "asset_returns": {"BTC": 0.80, "ETH": -0.50, "SOL": 0.90},
    }

    r_base = IMSN.simulate_causal_netted_series(base_bars)
    r_mut = IMSN.simulate_causal_netted_series(mutated_bars)

    # Bit-for-bit prefix invariance at every bar <= t=1
    assert r_base["prefix_hashes"][0] == r_mut["prefix_hashes"][0]
    assert r_base["prefix_hashes"][1] == r_mut["prefix_hashes"][1]
    assert r_base["prefix_hashes"][2] != r_mut["prefix_hashes"][2]

    # Exact $0.00 Decimal conservation residual
    assert r_base["exact_conservation_passed"] is True
    assert r_base["conservation_residual_usd"] == "0.00"
    assert r_mut["exact_conservation_passed"] is True
    assert r_mut["conservation_residual_usd"] == "0.00"
    assert Decimal(r_base["cum_netting_cost_saved_usd"]) > Decimal("0.00")


def test_full_payload_benchmark_frontier_and_edge_radar_strict_json():
    payload = IMSN.build_independent_multi_stack_payload(
        summary_data={
            "flagship_grand_stack": {
                "metrics": {"cagr": 0.3705, "sharpe": 2.17, "max_drawdown": -0.1285},
                "portfolio_telemetry": {"avg_enb": 6.58},
            },
            "sleeve_hygiene_summary": {
                "top_active_diamonds": [
                    {"sleeve_id": "spot_basis_notices_combined", "pillar": "SPOT_BASIS_DELIST_NOTICES", "avg_weight": 0.10, "standalone_sharpe": 2.65, "pnl_contribution_usd": "150022.78"},
                    {"sleeve_id": "hl_native_paxg_gold_trend", "pillar": "MT5_MACRO_FX_GOLD", "avg_weight": 0.05, "standalone_sharpe": 1.72, "pnl_contribution_usd": "27624.16"},
                    {"sleeve_id": "l2mm_post_only_maker_rebate_harvest", "pillar": "MICRO_L2_MM_FLOW", "avg_weight": 0.08, "standalone_sharpe": 3.98, "pnl_contribution_usd": "14420.89"},
                ]
            },
        }
    )
    raw = IMSN.dumps_strict_json(payload)
    parsed = json.loads(raw)
    assert parsed["live_order_capable"] is False
    assert parsed["registry_trials"] == REGISTRY_TRIALS
    assert len(parsed["stacks"]) == 6
    assert len(parsed["edge_case_radar"]["opportunities"]) == 10
    tiers = parsed["benchmark_frontier"]["tiers"]
    assert len(tiers) == 5
    # Allocation Brief $50k @ 80% annual quarterly compounding exact milestone match
    ms = parsed["benchmark_frontier"]["allocation_brief_50k_quarterly"]
    assert len(ms) == 4
    assert ms[0]["profit_usd"] == pytest.approx(7914.61, abs=0.05)
    assert ms[1]["profit_usd"] == pytest.approx(17082.04, abs=0.05)
    assert ms[2]["profit_usd"] == pytest.approx(27700.60, abs=0.05)
    assert ms[3]["profit_usd"] == pytest.approx(40000.00, abs=0.05)

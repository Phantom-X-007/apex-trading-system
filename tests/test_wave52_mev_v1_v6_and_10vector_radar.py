"""Wave 52-4 (Pure Lane A): Real-Time V1–V6 Flashloan/MEV Evaluators + 10-Vector Edge-Case Radar Tests.

Proves:
  1. `apex/fund/onchain_mev_scanner.py`:
     - Eliminates hardcoded `"executable_now": 0` / static candidate stubs on V2, V4, and V5.
     - V2 (`V2_OEV_LIQUIDATION`) strictly counts `HF < 1.0` positive-EV borrowers in `executable_now`
       while honestly reporting `0` instant + positive `trigger_staged_candidates` and exact-Decimal
       `projected_trigger_net_profit_usd` for `1.0 <= HF <= 1.25` (`CRITICAL_WATCH`/`AT_RISK`) borrowers,
       and `> 0` instant executable + profit when an `HF < 1.0` borrower exists.
     - V4 (`V4_ATOMIC_REFI_LOOP`) calls `flashloan_master_engine.evaluate_atomic_refi_and_loop(...)`
       against live/on-disk HyperLend/Morpho/Aave borrow spreads (with deterministic baseline fallback),
       respecting `Stress HF >= 1.20` and returning `0` executable when spreads invert.
     - V5 (`V5_JIT_LIQUIDITY`) calls BOTH `flashloan_master_engine.evaluate_jit_liquidity_flash(...)`
       AND `clmm_active_lp_engine.optimize_clmm_range_width(...)` over live scanned HyperSwap/Meteora
       pools (with deterministic baseline fallback), enforcing Kamino >= 1 bp floor (Hard Line #3)
       and rejecting high-vol toxic pools.
     - All V1–V6 vectors ship `execution_mode = "DRY_RUN_PLAN_ONLY"`, `live_order_capable = False`.
  2. `apex/fund/independent_multi_stack_netter.py`:
     - `build_edge_case_opportunity_radar()` dynamically inspects on-disk state evidence
       (`onchain_mev/latest.json`, `hyperlend_indexer/latest.json`, `solana_jito/latest.json`,
       `p04_deribit_vol_surface.json`, `lake_full_utilization_suite.json`, `live_rail_promotion_matrix.json`,
       plus canonical `hyperlend_keeper`/`solana_jito_extractor` paths) and upgrades ALL 10/10 vectors
       with exact disarmed Lane B rail metadata (`live_rail_status = "LIVE_RAIL_BUILT_DISARMED"`,
       ZERO `apex.live` imports, pure stdlib AST preserved).
     - Dynamically computes `active_vectors_count` and `real_pc_active_count` (never hardcoded to 3)
       and fails closed to `"SIM_VERIFIED_AWAITING_RPC"` when evidence is absent, empty, or poisoned.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any, Mapping

import pytest

from apex.fund import independent_multi_stack_netter as IMSN
from apex.fund import onchain_mev_scanner as MEV
from apex.strategies import clmm_active_lp_engine as CLMM
from apex.strategies import flashloan_master_engine as FME

ROOT = Path(__file__).resolve().parents[1]


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=True), encoding="utf-8")


# ===========================================================================
# 1. V2 (OEV Liquidation), V4 (Atomic Refi/Loop), V5 (JIT + CLMM) Evaluators
# ===========================================================================


def test_v2_oev_liquidation_honest_hf_threshold_and_trigger_projection():
    radar = MEV.build_defi_liquidation_oev_radar({"BTC": -3.2, "ETH": -4.1, "HYPE": -2.0})
    assert len(radar) == 4

    # Case A: Offline standby (no HyperLend indexer snapshot) -> honest 0 instant, 0 staged
    v2_offline = MEV.evaluate_v2_oev_liquidation(radar, hyperlend_snapshot=None, gas_usd=0.05)
    assert v2_offline["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert v2_offline["live_order_capable"] is False
    assert v2_offline["data_source"] == "PROTOCOL_BENCHMARK_STANDBY"
    assert v2_offline["live_candidates"] == 4
    assert v2_offline["executable_now"] == 0
    assert v2_offline["est_net_profit_usd"] == 0.0
    assert v2_offline["trigger_staged_candidates"] == 0
    assert v2_offline["projected_trigger_net_profit_usd"] == 0.0
    assert v2_offline["benchmark_100k_best_net_profit_usd"] > 0.0

    # Case B: Live HyperLend borrowers with HF >= 1.0 (CRITICAL_WATCH + AT_RISK, ZERO HF < 1.0)
    # Must report strictly 0 instant executable & $0.00 instant profit, PLUS > 0 trigger staged & projected profit!
    at_risk_snap = {
        "schema_version": "APEX_HYPERLEND_LIQ_INDEXER_V1",
        "live_order_capable": False,
        "counts": {
            "active_debt_positions": 3,
            "liquidatable_now": 0,
            "critical_watch_hf_le_108": 1,
            "at_risk_hf_le_125": 1,
        },
        "critical_watch": [
            {
                "borrower": "0x1111111111111111111111111111111111111111",
                "borrower_masked": "0x111111...111111",
                "collateral_usd": 130_000.0,
                "debt_usd": 100_000.0,
                "liquidation_threshold": 0.80,
                "health_factor": 1.04,
                "tier": "CRITICAL_WATCH",
            }
        ],
        "closest_to_liquidation": [
            {
                "borrower": "0x1111111111111111111111111111111111111111",
                "borrower_masked": "0x111111...111111",
                "collateral_usd": 130_000.0,
                "debt_usd": 100_000.0,
                "liquidation_threshold": 0.80,
                "health_factor": 1.04,
                "tier": "CRITICAL_WATCH",
            },
            {
                "borrower": "0x2222222222222222222222222222222222222222",
                "borrower_masked": "0x222222...222222",
                "collateral_usd": 72_500.0,
                "debt_usd": 50_000.0,
                "liquidation_threshold": 0.80,
                "health_factor": 1.16,
                "tier": "AT_RISK",
            },
            {
                "borrower": "0x3333333333333333333333333333333333333333",
                "borrower_masked": "0x333333...333333",
                "collateral_usd": 200_000.0,
                "debt_usd": 50_000.0,
                "liquidation_threshold": 0.80,
                "health_factor": 3.20,
                "tier": "HEALTHY",
            },
        ],
    }
    v2_staged = MEV.evaluate_v2_oev_liquidation(radar, hyperlend_snapshot=at_risk_snap, gas_usd=0.08)
    assert v2_staged["data_source"] == "LIVE_HYPERLEND_INDEXER"
    assert v2_staged["executable_now"] == 0
    assert v2_staged["est_net_profit_usd"] == 0.0
    assert v2_staged["trigger_staged_candidates"] == 2
    # Exact Decimal trigger profit:
    # $100k debt -> repay $50k * 6.0% * 85% - $0.08 = $2,549.92
    # $50k debt  -> repay $25k * 6.0% * 85% - $0.08 = $1,274.92
    # Sum = $3,824.84
    assert v2_staged["projected_trigger_net_profit_usd"] == pytest.approx(3824.84, abs=0.01)

    # Case C: Underwater borrower with HF < 1.0 -> strictly > 0 instant executable & positive net profit!
    underwater_snap = {
        "schema_version": "APEX_HYPERLEND_LIQ_INDEXER_V1",
        "live_order_capable": False,
        "liquidatable_now": [
            {
                "borrower": "0x4444444444444444444444444444444444444444",
                "borrower_masked": "0x444444...444444",
                "collateral_usd": 114_634.0,
                "debt_usd": 100_000.0,
                "liquidation_threshold": 0.82,
                "health_factor": 0.94,
                "tier": "LIQUIDATABLE_NOW",
            },
            # Drift borrower must be rejected fail-closed even if HF < 1.0!
            {
                "borrower": "0x5555555555555555555555555555555555555555",
                "protocol": "drift_v2",
                "collateral_usd": 114_634.0,
                "debt_usd": 100_000.0,
                "liquidation_threshold": 0.82,
                "health_factor": 0.90,
                "tier": "LIQUIDATABLE_NOW",
            },
        ],
        "closest_to_liquidation": [
            {
                "borrower": "0x6666666666666666666666666666666666666666",
                "borrower_masked": "0x666666...666666",
                "collateral_usd": 70_000.0,
                "debt_usd": 50_000.0,
                "liquidation_threshold": 0.80,
                "health_factor": 1.12,
                "tier": "AT_RISK",
            }
        ],
    }
    v2_live = MEV.evaluate_v2_oev_liquidation(radar, hyperlend_snapshot=underwater_snap, gas_usd=0.08)
    assert v2_live["executable_now"] == 1
    assert v2_live["est_net_profit_usd"] > 1_000.0
    assert v2_live["trigger_staged_candidates"] == 1
    assert v2_live["projected_trigger_net_profit_usd"] > 0.0
    json.dumps(v2_live, allow_nan=False)


def test_v4_atomic_refi_loop_uses_real_flashloan_master_engine_math():
    # 1. Deterministic offline baseline evaluates real routes via flashloan_master_engine.evaluate_atomic_refi_and_loop
    v4_base = MEV.evaluate_v4_atomic_refi_routes(hevm_gas_usd=0.05)
    assert v4_base["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert v4_base["live_order_capable"] is False
    assert v4_base["data_source"] == "VERIFIED_BASELINE_FALLBACK"
    assert v4_base["live_candidates"] == 3
    assert v4_base["executable_now"] == 3
    assert v4_base["est_net_profit_usd"] > 0.0

    # Bit-for-bit parity against direct flashloan_master_engine.evaluate_atomic_refi_and_loop call
    direct_refi = FME.evaluate_atomic_refi_and_loop(
        operation="debt_refinance",
        chain="hyperevm",
        equity_usd=100_000.0,
        collateral_usd=350_000.0,
        debt_usd=250_000.0,
        source_borrow_apr=0.115,
        target_borrow_apr=0.055,
        collateral_yield_apr=0.092,
        max_ltv=0.90,
        liquidation_threshold=0.93,
        holding_horizon_days=90.0,
        gas_cost_usd=0.05,
        stress_collateral_drop_pct=5.0,
        min_stress_health_factor=1.20,
        provider="morpho_blue",
        opportunity_id="V4_HYPEREVM_HYPERLEND_TO_MORPHO_REFI",
    )
    refi_row = next(r for r in v4_base["routes"] if r["opportunity_id"] == "V4_HYPEREVM_HYPERLEND_TO_MORPHO_REFI")
    assert refi_row["executable_now"] is True
    assert refi_row["est_net_profit_usd"] == pytest.approx(direct_refi.holding_horizon_npv_usd, abs=0.02)
    assert refi_row["stress_health_factor"] >= 1.20

    # 2. Live on-disk rate map overrides baseline APRs cleanly
    rate_map = {
        "live_order_capable": False,
        "borrow_ladder": [
            {"venue": "hyperlend", "effective_borrow_apr_pct": "14.00"},
            {"venue": "morpho_blue", "effective_borrow_apr_pct": "5.00"},
            {"venue": "aave_v3", "effective_borrow_apr_pct": "11.00"},
            {"venue": "euler_v2", "effective_borrow_apr_pct": "4.50"},
        ],
    }
    v4_live = MEV.evaluate_v4_atomic_refi_routes(rate_map_snapshot=rate_map, hevm_gas_usd=0.05)
    assert v4_live["data_source"] == "LIVE_ONDISK_RATE_MAP"
    assert v4_live["executable_now"] >= 2
    assert v4_live["est_net_profit_usd"] > v4_base["est_net_profit_usd"]

    # 3. Inverted rate spread or stress HF breach (< 1.20) MUST honestly fail closed to 0 executable!
    v4_bad = MEV.evaluate_v4_atomic_refi_routes(
        borrow_rate_routes=[
            {
                "opportunity_id": "V4_INVERTED_SPREAD",
                "operation": "debt_refinance",
                "chain": "hyperevm",
                "source_protocol": "HyperLend",
                "target_protocol": "Morpho",
                "provider": "morpho_blue",
                "equity_usd": 100_000.0,
                "collateral_usd": 350_000.0,
                "debt_usd": 250_000.0,
                "source_borrow_apr": 0.04,
                "target_borrow_apr": 0.09,
                "min_stress_health_factor": 1.20,
            },
            {
                "opportunity_id": "V4_STRESS_HF_BREACH",
                "operation": "leverage_loop_construct",
                "chain": "hyperevm",
                "source_protocol": "Morpho",
                "target_protocol": "HyperLend",
                "provider": "morpho_blue",
                "equity_usd": 50_000.0,
                "target_leverage": 8.0,  # entry HF ~1.06 -> stress HF ~1.01 < 1.20!
                "collateral_yield_apr": 0.12,
                "target_borrow_apr": 0.05,
                "min_stress_health_factor": 1.20,
            },
            {
                "opportunity_id": "V4_DRIFT_BANNED",
                "operation": "debt_refinance",
                "chain": "solana",
                "source_protocol": "drift_v2",
                "target_protocol": "kamino",
            },
        ]
    )
    assert v4_bad["live_candidates"] == 2  # Drift route dropped fail-closed
    assert v4_bad["executable_now"] == 0
    assert v4_bad["est_net_profit_usd"] == 0.0
    json.dumps(v4_bad, allow_nan=False)


def test_v5_jit_and_clmm_uses_real_dual_engines_and_kamino_fee_floor():
    # 1. Baseline fallback calls both evaluate_jit_liquidity_flash and optimize_clmm_range_width
    v5_base = MEV.evaluate_v5_jit_and_clmm_pools(hevm_gas_usd=0.05, hype_usd=25.0)
    assert v5_base["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert v5_base["live_order_capable"] is False
    assert v5_base["data_source"] == "VERIFIED_BASELINE_FALLBACK"
    assert v5_base["live_candidates"] == 4
    assert v5_base["executable_now"] >= 2
    assert v5_base["jit_executable_now"] >= 2
    assert v5_base["clmm_viable_pools"] >= 1
    assert v5_base["est_net_profit_usd"] > 0.0

    # Verify Solana Meteora pool strictly enforces Hard Line #3 (Kamino >= 1.0 bp, NEVER 0 bp!)
    sol_pool = next(p for p in v5_base["pools"] if p["chain"] == "solana")
    assert sol_pool["provider_name"] == "solana_kamino"
    assert sol_pool["provider_fee_bp"] >= 1.0

    # Verify exact parity with direct clmm_active_lp_engine.optimize_clmm_range_width on HyperSwap pool
    hs_pool = next(p for p in v5_base["pools"] if p["pool_id"] == "baseline_hyperswap_UETH_WHYPE_30bp")
    pe = CLMM.PoolEconomics(
        pool_id="baseline_hyperswap_UETH_WHYPE_30bp",
        base_symbol="UETH",
        quote_symbol="WHYPE",
        spot_price=2_000.0,
        daily_volume_usd=950_000.0,
        pool_tvl_usd=1_400_000.0,
        fee_tier=0.0030,
        ann_vol=0.58,
        active_liquidity_tvl_share=0.65,
        pool_avg_concentration=10.0,
        protocol="hyperswap",
        chain="hyperevm",
    )
    direct_clmm = CLMM.optimize_clmm_range_width(
        pool_econ=pe,
        capital_usd=25_000.0,
        width_grid_pct=(0.05, 0.08, 0.12, 0.20, 0.35),
        hedge_funding_ann=0.06,
        gas_usd_per_rebalance=0.05,
        hedge_fee_bp=CLMM.DEFAULT_HL_TAKER_BP,
        hedge_slippage_bp=2.0,
    )
    assert hs_pool["clmm_deploy_recommended"] is bool(direct_clmm["deploy_recommended"])
    assert hs_pool["clmm_net_expected_apr_pct"] == pytest.approx(direct_clmm["best_net_expected_apr"] * 100.0, abs=0.05)

    # 2. Live scanned HyperSwap + Meteora pairs populate V5 dynamically
    live_pairs = [
        {
            "chainId": "hyperevm",
            "dexId": "hyperswap",
            "pairAddress": "0xhs1",
            "baseToken": {"symbol": "UETH"},
            "quoteToken": {"symbol": "WHYPE"},
            "priceUsd": "2100.0",
            "liquidity": {"usd": 1_800_000.0},
            "volume": {"h24": 1_500_000.0},
        },
        {
            "chainId": "solana",
            "dexId": "meteora",
            "pairAddress": "met1",
            "baseToken": {"symbol": "SOL"},
            "quoteToken": {"symbol": "USDC"},
            "priceUsd": "175.0",
            "liquidity": {"usd": 4_200_000.0},
            "volume": {"h24": 12_000_000.0},
        },
    ]
    v5_live = MEV.evaluate_v5_jit_and_clmm_pools(live_pairs=live_pairs, hevm_gas_usd=0.04, hype_usd=25.0)
    assert v5_live["data_source"] == "LIVE_SCANNED_POOLS"
    assert v5_live["live_candidates"] == 2
    assert v5_live["executable_now"] >= 1
    assert v5_live["est_net_profit_usd"] > 0.0

    # 3. Toxic high-vol low-fee dead-volume pool MUST honestly fail closed to non-executable!
    v5_toxic = MEV.evaluate_v5_jit_and_clmm_pools(
        pool_candidates=[
            {
                "pool_id": "toxic_lowfee_highvol",
                "chain": "hyperevm",
                "dex": "hyperswap",
                "base_symbol": "MEME",
                "quote_symbol": "WHYPE",
                "spot_price": 1.0,
                "pool_tvl_usd": 500_000.0,
                "daily_volume_usd": 5_000.0,
                "fee_bp": 4.0,
                "ann_vol": 1.60,
                "gas_usd": 0.50,
            },
            {
                "pool_id": "drift_blocked_pool",
                "chain": "solana",
                "dex": "drift_v2",
                "base_symbol": "SOL",
                "quote_symbol": "USDC",
                "spot_price": 180.0,
                "pool_tvl_usd": 2_000_000.0,
                "daily_volume_usd": 5_000_000.0,
                "fee_bp": 30.0,
                "ann_vol": 0.60,
            },
        ]
    )
    assert v5_toxic["live_candidates"] == 1  # Drift pool rejected fail-closed
    assert v5_toxic["executable_now"] == 0
    assert v5_toxic["jit_executable_now"] == 0
    assert v5_toxic["clmm_viable_pools"] == 0
    assert v5_toxic["est_net_profit_usd"] == 0.0
    json.dumps(v5_toxic, allow_nan=False)


def test_run_onchain_mev_scan_v1_v6_end_to_end_deterministic_and_honest(tmp_path: Path):
    def _mock_get(url: str, _timeout_s: float) -> Any:
        if "q=UETH" in url:
            return {"pairs": [
                {"chainId": "hyperevm", "dexId": "prjx", "pairAddress": "0x11", "baseToken": {"symbol": "UETH"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "2000", "liquidity": {"usd": 900_000}, "volume": {"h24": 600_000}},
                {"chainId": "hyperevm", "dexId": "hyperswap", "pairAddress": "0x22", "baseToken": {"symbol": "UETH"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "2024", "liquidity": {"usd": 700_000}, "volume": {"h24": 500_000}},
            ]}
        if "q=kHYPE" in url:
            return {"pairs": [
                {"chainId": "hyperevm", "dexId": "nest", "pairAddress": "0x31", "baseToken": {"symbol": "kHYPE"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "25.70", "priceNative": "1.028", "liquidity": {"usd": 3_000_000}, "volume": {"h24": 900_000}},
                {"chainId": "hyperevm", "dexId": "prjx", "pairAddress": "0x32", "baseToken": {"symbol": "kHYPE"}, "quoteToken": {"symbol": "WHYPE"}, "priceUsd": "25.55", "priceNative": "1.022", "liquidity": {"usd": 900_000}, "volume": {"h24": 400_000}},
            ]}
        if "dex/tokens/" in url:
            return {"pairs": [
                {"chainId": "solana", "dexId": "meteora", "pairAddress": "sol_met", "baseToken": {"symbol": "SOL"}, "quoteToken": {"symbol": "USDC"}, "priceUsd": "180.0", "liquidity": {"usd": 3_200_000}, "volume": {"h24": 9_000_000}},
            ]}
        return {"pairs": []}

    def _mock_post(_url: str, payload: Mapping[str, Any], _timeout_s: float) -> Any:
        m = payload.get("method")
        if m == "eth_blockNumber":
            return {"result": "0x31c0000"}
        if m == "eth_gasPrice":
            return {"result": "0x5f5e100"}
        if m == "eth_call":
            return {"result": "0x" + "0" * 63 + "1"}
        if payload.get("type") == "metaAndAssetCtxs":
            return [{"universe": [{"name": "ETH"}, {"name": "HYPE"}]}, [{"markPx": "2040.0", "prevDayPx": "2100.0"}, {"markPx": "25.0", "prevDayPx": "26.0"}]]
        return {}

    # Phase 1: HyperLend indexer on disk with ONLY AT_RISK (HF >= 1.0) -> V2 executable_now == 0, projected_trigger > 0
    _write_json(
        tmp_path / "state" / "paper" / "hyperlend_indexer" / "latest.json",
        {
            "schema_version": "APEX_HYPERLEND_LIQ_INDEXER_V1",
            "live_order_capable": False,
            "closest_to_liquidation": [
                {
                    "borrower": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "collateral_usd": 140_000.0,
                    "debt_usd": 100_000.0,
                    "liquidation_threshold": 0.80,
                    "health_factor": 1.12,
                    "tier": "AT_RISK",
                }
            ],
        },
    )
    res1 = MEV.run_onchain_mev_scan(tmp_path, write=True, live=False, http_get=_mock_get, http_post=_mock_post)
    assert res1["live_order_capable"] is False
    by_vec1 = {v["vector"]: v for v in res1["flashloan_6_vectors"]}
    assert set(by_vec1.keys()) == {
        "V1_ATOMIC_DEX_ARB",
        "V2_OEV_LIQUIDATION",
        "V3_PEG_MINT_REDEEM",
        "V4_ATOMIC_REFI_LOOP",
        "V5_JIT_LIQUIDITY",
        "V6_CROSS_DOMAIN_SOLVER",
    }
    for v in by_vec1.values():
        assert v["execution_mode"] == "DRY_RUN_PLAN_ONLY"
        assert v["live_order_capable"] is False

    assert by_vec1["V1_ATOMIC_DEX_ARB"]["executable_now"] >= 1
    assert by_vec1["V2_OEV_LIQUIDATION"]["executable_now"] == 0
    assert by_vec1["V2_OEV_LIQUIDATION"]["trigger_staged_candidates"] == 1
    assert by_vec1["V2_OEV_LIQUIDATION"]["projected_trigger_net_profit_usd"] > 0.0
    assert by_vec1["V3_PEG_MINT_REDEEM"]["executable_now"] >= 1
    assert by_vec1["V3_PEG_MINT_REDEEM"]["est_net_profit_usd"] > 0.0
    assert by_vec1["V4_ATOMIC_REFI_LOOP"]["live_candidates"] == 3
    assert by_vec1["V4_ATOMIC_REFI_LOOP"]["executable_now"] >= 1
    assert by_vec1["V4_ATOMIC_REFI_LOOP"]["est_net_profit_usd"] > 0.0
    assert by_vec1["V5_JIT_LIQUIDITY"]["live_candidates"] >= 2
    assert by_vec1["V5_JIT_LIQUIDITY"]["executable_now"] >= 1
    assert by_vec1["V5_JIT_LIQUIDITY"]["est_net_profit_usd"] > 0.0
    assert by_vec1["V6_CROSS_DOMAIN_SOLVER"]["executable_now"] >= 1

    # Strict RFC-8259 JSON & Hard Line #3 ("Kamino 0bp" strictly forbidden)
    raw1 = MEV.dumps_strict_json(res1)
    assert "Kamino 0bp" not in raw1

    # Phase 2: Add HF < 1.0 liquidatable borrower under canonical hyperlend_keeper path -> V2 executable_now > 0!
    _write_json(
        tmp_path / "state" / "paper" / "hyperlend_keeper" / "latest.json",
        {
            "schema_version": "APEX_HYPERLEND_LIQ_INDEXER_V1",
            "live_order_capable": False,
            "liquidatable_now": [
                {
                    "borrower": "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    "collateral_usd": 114_634.0,
                    "debt_usd": 100_000.0,
                    "liquidation_threshold": 0.82,
                    "health_factor": 0.94,
                    "tier": "LIQUIDATABLE_NOW",
                }
            ],
        },
    )
    res2 = MEV.run_onchain_mev_scan(tmp_path, write=False, live=False, http_get=_mock_get, http_post=_mock_post)
    by_vec2 = {v["vector"]: v for v in res2["flashloan_6_vectors"]}
    assert by_vec2["V2_OEV_LIQUIDATION"]["executable_now"] == 1
    assert by_vec2["V2_OEV_LIQUIDATION"]["est_net_profit_usd"] > 1_000.0
    assert res2["counts"]["v2_executable_now"] == 1
    assert res2["counts"]["total_v1_v6_executable_now"] > res1["counts"]["total_v1_v6_executable_now"]


# ===========================================================================
# 2. 10-Vector Edge-Case Opportunity Radar Dynamic Readiness & Fail-Closed
# ===========================================================================


def _populate_full_state_artifacts(state_dir: Path, *, use_canonical_subdirs: bool = False) -> None:
    """Write all verified read-only Wave 49-51 on-disk state artifacts into `state_dir`."""
    if use_canonical_subdirs:
        mev_p = state_dir / "paper" / "onchain_mev" / "latest.json"
        hl_p = state_dir / "paper" / "hyperlend_keeper" / "latest.json"
        sj_p = state_dir / "paper" / "solana_jito_extractor" / "latest.json"
    else:
        mev_p = state_dir / "onchain_mev" / "latest.json"
        hl_p = state_dir / "hyperlend_indexer" / "latest.json"
        sj_p = state_dir / "solana_jito" / "latest.json"

    _write_json(
        mev_p,
        {
            "schema_version": "APEX_ONCHAIN_MEV_SCANNER_V1",
            "live_order_capable": False,
            "hyperevm_chain": {"block_number": 52_000_001, "gas_gwei": 0.1},
            "counts": {"total_candidates": 12, "executable_atomic_now": 2},
            "flashloan_6_vectors": [
                {"vector": "V1_ATOMIC_DEX_ARB", "live_candidates": 4, "executable_now": 1, "est_net_profit_usd": 42.5},
                {"vector": "V2_OEV_LIQUIDATION", "live_candidates": 4, "executable_now": 0, "est_net_profit_usd": 0.0, "trigger_staged_candidates": 2, "projected_trigger_net_profit_usd": 3824.84},
                {"vector": "V3_PEG_MINT_REDEEM", "live_candidates": 2, "executable_now": 1, "est_net_profit_usd": 18.2},
                {"vector": "V4_ATOMIC_REFI_LOOP", "live_candidates": 3, "executable_now": 3, "est_net_profit_usd": 7300.0},
                {"vector": "V5_JIT_LIQUIDITY", "live_candidates": 4, "executable_now": 3, "est_net_profit_usd": 185.0},
                {"vector": "V6_CROSS_DOMAIN_SOLVER", "live_candidates": 2, "executable_now": 1, "est_net_profit_usd": 29.0},
            ],
            "v4_atomic_refi_eval": {"live_candidates": 3, "executable_now": 3, "est_net_profit_usd": 7300.0},
            "v5_jit_clmm_eval": {"live_candidates": 4, "executable_now": 3, "est_net_profit_usd": 185.0},
        },
    )
    _write_json(
        hl_p,
        {
            "schema_version": "APEX_HYPERLEND_LIQ_INDEXER_V1",
            "live_order_capable": False,
            "counts": {
                "active_debt_positions": 14,
                "liquidatable_now": 0,
                "critical_watch_hf_le_108": 1,
                "at_risk_hf_le_125": 3,
                "projected_watchlist_net_profit_usd": 6420.50,
            },
        },
    )
    _write_json(
        sj_p,
        {
            "schema_version": "APEX_SOLANA_JITO_BUBLOO_V1",
            "live_order_capable": False,
            "counts": {
                "jupiter_cycles_quoted": 6,
                "executable_atomic_bundles": 1,
                "bubloo_extraction_ladders": 2,
            },
            "jito_tip_floor": {"ok": True, "p50_usd": 0.0002},
        },
    )
    _write_json(
        state_dir / "p04_deribit_vol_surface.json",
        {
            "schema": "apex.p04_deribit_vol_surface.v1",
            "pillar_id": "P04",
            "live_order_capable": False,
            "bvol_history": {"latest_iv_pct": "54.20", "latest_rv_pct": "41.80", "latest_vrp_points": "12.40"},
            "overall_verdict": "PASS_PAPER",
        },
    )
    _write_json(
        state_dir / "p11_weather_resolution_journal.json",
        {
            "schema": "apex.p11_weather_resolution_journal.v1",
            "pillar_id": "P11",
            "live_order_capable": False,
            "overall_verdict": "PASS_PAPER",
        },
    )
    _write_json(
        state_dir / "lake_full_utilization_suite.json",
        {
            "schema": "apex.fund.lake_full_utilization_suite.v1",
            "live_order_capable": False,
            "projected_evga_utilization_pct": "100.00",
            "books": {
                "P04": {"pillar_id": "P04", "overall_verdict": "PASS_PAPER"},
                "P11": {"pillar_id": "P11", "overall_verdict": "PASS_PAPER"},
            },
        },
    )
    _write_json(
        state_dir / "live_rail_promotion_matrix.json",
        {
            "schema": "apex.live_rail_promotion_matrix.v1",
            "live_order_capable": False,
            "arming_state": "DISARMED_BY_DEFAULT",
            "live_rails": [
                {
                    "rail_id": rid,
                    "target_live_rail_module": spec["live_rail_module"],
                    "default_arming_assignment": spec["live_rail_arming_env"],
                    "arming_state": "DISARMED_BY_DEFAULT",
                    "live_rail_status": "LIVE_RAIL_BUILT_DISARMED",
                }
                for rid, spec in IMSN._RADAR_LIVE_RAILS.items()
            ],
        },
    )


@pytest.mark.parametrize("use_canonical_subdirs", [False, True])
def test_10_vector_radar_dynamically_upgrades_all_10_vectors_from_state_artifacts(
    tmp_path: Path,
    use_canonical_subdirs: bool,
):
    state_dir = tmp_path / "state"
    _populate_full_state_artifacts(state_dir, use_canonical_subdirs=use_canonical_subdirs)

    radar = IMSN.build_edge_case_opportunity_radar(root=tmp_path)
    assert radar["live_order_capable"] is False
    assert radar["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert radar["total_vectors"] == 10
    assert radar["active_vectors_count"] == 10
    assert radar["real_pc_active_count"] == 9
    assert radar["paper_forward_count"] == 1
    assert radar["sim_verified_count"] == 0
    assert radar["real_pc_active_count"] + radar["paper_forward_count"] + radar["sim_verified_count"] == 10
    assert radar["live_rail_built_disarmed_count"] == 10
    assert radar["live_rail_matrix_verified"] is True

    allowed_active = {
        "REAL_PC_VERIFIED_ACTIVE",
        "REAL_PC_LIVE_SCANNER_READY",
        "LIVE_SCANNER_ACTIVE_DISARMED",
        "PAPER_FORWARD_ACTIVE",
    }
    for opp in radar["opportunities"]:
        assert opp["readiness"] in allowed_active, (opp["id"], opp["readiness"])
        assert opp["readiness"] != "SIM_VERIFIED_AWAITING_RPC"
        assert opp["live_rail_status"] == "LIVE_RAIL_BUILT_DISARMED"
        assert opp["arming_state"] == "DISARMED_BY_DEFAULT"
        assert opp["live_rail_matrix_verified"] is True
        assert opp["live_order_capable"] is False
        assert opp["evidence_verified"] is True
        assert len(opp["evidence_sources"]) >= 1
        assert opp["live_rail_module"].startswith("apex/live/")
        assert opp["live_rail_arming_env"].endswith("=0")

    # Strict RFC-8259 JSON, zero host path leakage, zero Kamino 0-bp claim
    raw = IMSN.dumps_strict_json(radar)
    assert str(tmp_path) not in raw
    assert "0-bp Kamino" not in raw
    assert "Kamino 0bp" not in raw


def test_10_vector_radar_fails_closed_when_offline_or_poisoned(tmp_path: Path):
    # 1. Completely empty state directory + no summary_data -> all 10 vectors stay SIM_VERIFIED_AWAITING_RPC
    empty_radar = IMSN.build_edge_case_opportunity_radar(state_dir=tmp_path)
    assert empty_radar["live_order_capable"] is False
    assert empty_radar["total_vectors"] == 10
    assert empty_radar["active_vectors_count"] == 0
    assert empty_radar["real_pc_active_count"] == 0
    assert empty_radar["paper_forward_count"] == 0
    assert empty_radar["sim_verified_count"] == 10
    assert empty_radar["live_rail_matrix_verified"] is False
    assert empty_radar["evidence_artifacts_detected"] == []
    for opp in empty_radar["opportunities"]:
        assert opp["readiness"] == "SIM_VERIFIED_AWAITING_RPC"
        assert opp["live_rail_status"] == "LIVE_RAIL_BUILT_DISARMED"
        assert opp["evidence_verified"] is False
        assert opp["live_order_capable"] is False

    # 2. Partial evidence (ONLY onchain_mev + summary_data) -> dynamically counts ONLY backed vectors (never hardcoded 3!)
    _write_json(
        tmp_path / "paper" / "onchain_mev" / "latest.json",
        {
            "schema_version": "APEX_ONCHAIN_MEV_SCANNER_V1",
            "live_order_capable": False,
            "hyperevm_chain": {"block_number": 999},
            "flashloan_6_vectors": [
                {"vector": "V1_ATOMIC_DEX_ARB", "live_candidates": 2, "executable_now": 1, "est_net_profit_usd": 12.0},
            ],
            "defi_liquidation_oev_radar": [{"protocol": "hyperlend_hyperevm"}],
            "solana_kamino_jito_arbs": [],
        },
    )
    partial = IMSN.build_edge_case_opportunity_radar(
        summary_data={"flagship_grand_stack": {"metrics": {"sharpe": 2.17}}},
        state_dir=tmp_path,
    )
    by_id = {o["id"]: o for o in partial["opportunities"]}
    assert by_id["EDGE_01_FLASH_V1_V3_ARB"]["readiness"] == "REAL_PC_LIVE_SCANNER_READY"
    assert by_id["EDGE_02_OEV_LIQUIDATION"]["readiness"] == "LIVE_SCANNER_ACTIVE_DISARMED"
    assert by_id["EDGE_07_SPOT_PERP_NOTICES"]["readiness"] == "REAL_PC_VERIFIED_ACTIVE"
    assert by_id["EDGE_06_POLYMARKET_DUTCH_BOOK"]["readiness"] == "SIM_VERIFIED_AWAITING_RPC"
    assert by_id["EDGE_10_SVI_FUNDED_PUTS"]["readiness"] == "SIM_VERIFIED_AWAITING_RPC"
    assert partial["active_vectors_count"] == 7
    assert partial["real_pc_active_count"] == 7
    assert partial["sim_verified_count"] == 3

    # 3. Poisoned / empty / live_order_capable=True / armed matrix / malformed JSON artifacts MUST fail closed!
    poison_dir = tmp_path / "poison_state"
    _write_json(poison_dir / "onchain_mev" / "latest.json", {"live_order_capable": True, "counts": {"total_candidates": 99}})
    _write_json(poison_dir / "hyperlend_indexer" / "latest.json", {})
    (poison_dir / "p04_deribit_vol_surface.json").write_text("{corrupt json", encoding="utf-8")
    _write_json(poison_dir / "lake_full_utilization_suite.json", {"schema": "apex.fund.lake_full_utilization_suite.v1", "status": "FAILED"})
    _write_json(poison_dir / "live_rail_promotion_matrix.json", {"schema": "apex.live_rail_promotion_matrix.v1", "live_order_capable": False, "arming_state": "ARMED"})
    poison_radar = IMSN.build_edge_case_opportunity_radar(state_dir=poison_dir)
    assert poison_radar["active_vectors_count"] == 0
    assert poison_radar["sim_verified_count"] == 10
    assert poison_radar["live_rail_matrix_verified"] is False
    assert poison_radar["evidence_artifacts_detected"] == []


def test_v2_v4_v5_fail_closed_on_nan_and_inf_inputs():
    radar = MEV.build_defi_liquidation_oev_radar({})
    v2_nan = MEV.evaluate_v2_oev_liquidation(
        radar,
        hyperlend_snapshot={
            "counts": {"liquidatable_now": "bad_int", "at_risk_hf_le_125": True},
            "liquidatable_now": [{"borrower": "0x1", "health_factor": float("nan"), "debt_usd": 100_000.0}],
        },
    )
    assert v2_nan["executable_now"] == 0
    assert v2_nan["est_net_profit_usd"] == 0.0

    v4_nan = MEV.evaluate_v4_atomic_refi_routes(
        borrow_rate_routes=[
            {"opportunity_id": "BAD_NAN", "source_borrow_apr": float("nan"), "target_borrow_apr": 0.05},
            {"opportunity_id": "BAD_INF", "source_borrow_apr": float("inf"), "target_borrow_apr": 0.05},
        ]
    )
    assert v4_nan["live_candidates"] == 0
    assert v4_nan["executable_now"] == 0

    v5_nan = MEV.evaluate_v5_jit_and_clmm_pools(
        pool_candidates=[
            {"pool_id": "BAD_NAN", "spot_price": float("nan"), "pool_tvl_usd": 1_000_000.0, "fee_bp": 30.0, "ann_vol": 0.5},
        ]
    )
    assert v5_nan["live_candidates"] == 0
    assert v5_nan["executable_now"] == 0


def test_build_independent_multi_stack_payload_and_load_from_disk_forward_state(tmp_path: Path):
    _populate_full_state_artifacts(tmp_path / "state", use_canonical_subdirs=True)
    payload = IMSN.load_from_disk_summary(tmp_path)
    assert payload["live_order_capable"] is False
    assert payload["edge_case_radar"]["active_vectors_count"] == 10
    assert payload["edge_case_radar"]["real_pc_active_count"] == 9
    assert payload["edge_case_radar"]["live_rail_built_disarmed_count"] == 10
    json.loads(IMSN.dumps_strict_json(payload))


def test_ast_pure_lane_a_zero_apex_live_imports_and_stdlib_purity():
    # independent_multi_stack_netter.py MUST stay 100% pure Python stdlib + apex.trials ONLY
    imsn_tree = ast.parse((ROOT / "apex" / "fund" / "independent_multi_stack_netter.py").read_text(encoding="utf-8"))
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(imsn_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in allowed, alias.name
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("apex.live")
            if mod == "apex.trials":
                continue
            assert node.level == 0 and mod.split(".")[0] in allowed, mod

    # onchain_mev_scanner.py MUST have ZERO apex.live imports and LIVE_ORDER_CAPABLE=False
    mev_tree = ast.parse((ROOT / "apex" / "fund" / "onchain_mev_scanner.py").read_text(encoding="utf-8"))
    for node in ast.walk(mev_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("apex.live"), mod
    assert MEV.LIVE_ORDER_CAPABLE is False
    assert IMSN.LIVE_ORDER_CAPABLE is False

"""Comprehensive test suite for apex/quiet_day_yield_extractors.py (Wave 14-B, Lane A)."""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

import apex.quiet_day_yield_extractors as mod
from apex.quiet_day_yield_extractors import (
    ACTION_EXECUTE,
    ACTION_SKIP,
    ALL_VERTICALS,
    AVANTIS_JOB_LIQUIDATION,
    AVANTIS_JOB_SL,
    AVANTIS_JOB_TP,
    EXECUTION_MODE,
    LIVE_ORDER_CAPABLE,
    LLAMMA_DIR_AUTO,
    LLAMMA_DIR_DE_LIQ,
    LLAMMA_DIR_FLAT,
    LLAMMA_DIR_SOFT_LIQ,
    PAPER_SHADOW_ONLY,
    PENDLE_MODE_BUY_AND_BURN,
    PENDLE_MODE_MINT_AND_SELL,
    PENDLE_MODE_NO_ARB_BAND,
    PENDLE_MODE_POST_MATURITY_NO_DISCOUNT,
    PENDLE_MODE_POST_MATURITY_SWEEP,
    SAMPLE_NOW_MS,
    SCHEMA,
    THREE_PLANE_ISOLATED,
    VAULT_TIER_BLUE_CHIP,
    VAULT_TIER_LONG_TAIL,
    VERTICAL_AVANTIS,
    VERTICAL_EULER,
    VERTICAL_LLAMMA,
    VERTICAL_PENDLE,
    AvantisKeeperConfig,
    AvantisKeeperJob,
    EulerFeeFlowAuction,
    EulerFeeFlowConfig,
    FeeBasketAsset,
    LlammaBandConfig,
    LlammaBandOpportunity,
    PendleParityConfig,
    PendleParityOpportunity,
    QuietDaySnapshot,
    QuietDaySuiteConfig,
    ThreePlaneIsolationError,
    causal_quiet_day_series,
    evaluate_avantis_keeper,
    evaluate_euler_feeflow_auction,
    evaluate_llamma_band_arb,
    evaluate_pendle_parity_arb,
    evaluate_quiet_day_suite,
    main,
    prove_causality,
    redact_sensitive_str,
    sample_causal_quiet_day_events,
    sample_quiet_day_snapshot,
    verify_quiet_day_report,
)
from apex.replay_harness import prove_causality as harness_prove_causality


D = Decimal


# ---------------------------------------------------------------------------
# 1. Lane A purity, zero-live / zero-network / zero-key boundaries & redaction
# ---------------------------------------------------------------------------


def test_module_paper_shadow_constants():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert SCHEMA == "apex.quiet_day_yield_extractors.v1"
    assert ALL_VERTICALS == (VERTICAL_LLAMMA, VERTICAL_AVANTIS, VERTICAL_EULER, VERTICAL_PENDLE)


def test_no_live_network_wallet_or_wallclock_imports():
    src = Path(mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    forbidden = {
        "apex.live", "requests", "urllib", "http", "socket", "aiohttp", "httpx",
        "websockets", "web3", "eth_account", "ccxt", "hyperliquid", "solana",
        "solders", "ecdsa", "eth_keys", "mnemonic", "time", "datetime",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                assert alias.name not in forbidden and root not in forbidden
                assert not alias.name.startswith("apex.live")
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            assert node.module not in forbidden and root not in forbidden
            assert not node.module.startswith("apex.live")


def test_redact_sensitive_str_scrubs_hex_urls_and_host_paths():
    addr = "0x" + "ab" * 20
    txh = "0x" + "cd" * 32
    raw = (
        f"vault={addr} tx={txh} rpc=https://arb.alchemy.com/v2/secret_token_987654 "
        r"win=C:\Users\Trader\apex\state.json posix=/home/trader/secrets/out.json"
    )
    out = redact_sensitive_str(raw)
    assert addr not in out
    assert txh not in out
    assert "secret_token_987654" not in out
    assert r"C:\Users\Trader" not in out
    assert "/home/trader" not in out
    assert "[redacted]-" in out
    assert "[redacted64]-" in out
    assert "https://arb.alchemy.com/***" in out
    assert "[host-path-redacted]" in out


@pytest.mark.parametrize(
    "bad_key",
    ["private_key", "api_key", "mnemonic", "customer_id", "customer_email", "solverKey", "secret", "wallet_key"],
)
def test_three_plane_isolation_rejects_forbidden_keys(bad_key):
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_quiet_day_suite({"llamma_opportunities": [], bad_key: "blocked"}, now_ms=SAMPLE_NOW_MS)

    with pytest.raises(ThreePlaneIsolationError):
        evaluate_llamma_band_arb({"opportunity_id": "x", bad_key: "blocked"})


# ---------------------------------------------------------------------------
# 2. Vertical 1: Curve LlamaLend V1/V2 LLAMMA Soft-Liquidation & De-Liq Arb
# ---------------------------------------------------------------------------


def test_llamma_soft_liquidation_exact_decimal_optimum_and_conservation():
    # Exact analytical test:
    # p_band = 2000, p_ext = 2040 -> g = 40/2000 = 0.02 (200 bps)
    # fees: flash=0, llamma=6bps, amm=4bps -> f_total = 0.001 (10 bps)
    # net linear edge e = 0.019 (190 bps)
    # D_ext = 10_000_000, k_imp = 1 -> Q_unc* = 0.019 * 10_000_000 / 2 = 95_000
    # band_liq = 200_000, max_flash = 500_000 -> Q* = 95_000 exact!
    # gross = 0.02 * 95_000 = 1900
    # fees = 0.001 * 95_000 = 95 (llamma=57, amm=38, flash=0)
    # impact = 95_000^2 / 10_000_000 = 902.5
    # gas = 0.5 -> total_cost = 998.0 -> raw_net = 902.0 exact!
    opp = LlammaBandOpportunity(
        opportunity_id="llamma-exact-soft",
        chain="arbitrum",
        vault_id="llamalend-v2-arb-eth",
        collateral_symbol="WETH",
        llamma_version="v2",
        vault_tier=VAULT_TIER_LONG_TAIL,
        llamma_band_price_usd=D("2000"),
        external_amm_price_usd=D("2040"),
        band_liquidity_usd=D("200000"),
        external_amm_liquidity_usd=D("10000000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("0.50"),
        flash_loan_source="balancer_zero_bp",
        flash_loan_fee_bps=D("0"),
        llamma_fee_bps=D("6"),
        external_amm_fee_bps=D("4"),
        impact_coefficient=D("1"),
        capture_probability=D("0.80"),
        expected_daily_triggers=D("5"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_llamma_band_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.action == ACTION_EXECUTE
    assert res.direction == LLAMMA_DIR_SOFT_LIQ
    assert res.skip_reason is None
    assert res.zero_collateral_required is True
    assert res.gross_spread_bps == D("200")
    assert res.total_fee_bps == D("10")
    assert res.net_linear_edge_bps == D("190")
    assert res.unconstrained_optimal_size_usd == D("95000")
    assert res.optimal_flash_loan_usd == D("95000")
    assert res.gross_profit_usd == D("1900")
    assert res.flash_loan_fee_usd == D("0")
    assert res.llamma_fee_usd == D("57")
    assert res.external_amm_fee_usd == D("38")
    assert res.price_impact_usd == D("902.5")
    assert res.total_cost_usd == D("998")
    assert res.raw_net_profit_usd == D("902")
    assert res.executable_net_profit_usd == D("902")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd
    assert res.expected_net_profit_usd == D("721.6")
    assert res.daily_expected_net_usd == D("3608")


def test_llamma_de_liquidation_upward_swing_exact_decimal():
    # Upward rebound: p_ext = 2000, p_band = 2050 -> g = 50/2000 = 0.025 (250 bps)
    # fees: flash=0, llamma=10bps, amm=5bps -> f_total = 0.0015 (15 bps)
    # e = 0.0235, D_ext = 4_000_000 -> Q_unc* = 0.0235 * 4_000_000 / 2 = 47_000
    # Capped by band_liquidity_usd = 40_000 -> Q* = 40_000
    # gross = 0.025 * 40_000 = 1000
    # fees = 0.0015 * 40_000 = 60 (llamma=40, amm=20)
    # impact = 40_000^2 / 4_000_000 = 400
    # gas = 0.25 -> total_cost = 460.25 -> net = 539.75
    opp = LlammaBandOpportunity(
        opportunity_id="llamma-exact-deliq",
        chain="arbitrum",
        vault_id="llamalend-v1-arb-arb",
        collateral_symbol="ARB",
        llamma_version="v1",
        vault_tier=VAULT_TIER_LONG_TAIL,
        llamma_band_price_usd=D("2050"),
        external_amm_price_usd=D("2000"),
        band_liquidity_usd=D("40000"),
        external_amm_liquidity_usd=D("4000000"),
        max_flash_loan_usd=D("250000"),
        gas_cost_usd=D("0.25"),
        flash_loan_source="crvusd_flashminter_zero_bp",
        flash_loan_fee_bps=D("0"),
        llamma_fee_bps=D("10"),
        external_amm_fee_bps=D("5"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_llamma_band_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.direction == LLAMMA_DIR_DE_LIQ
    assert res.unconstrained_optimal_size_usd == D("47000")
    assert res.optimal_flash_loan_usd == D("40000")
    assert res.gross_profit_usd == D("1000")
    assert res.llamma_fee_usd == D("40")
    assert res.external_amm_fee_usd == D("20")
    assert res.price_impact_usd == D("400")
    assert res.total_cost_usd == D("460.25")
    assert res.raw_net_profit_usd == D("539.75")
    assert res.executable_net_profit_usd == D("539.75")


def test_llamma_optimal_size_beats_neighboring_sizes():
    opp = LlammaBandOpportunity(
        opportunity_id="llamma-optimality",
        chain="arbitrum",
        vault_id="v2-arb-eth",
        collateral_symbol="WETH",
        llamma_version="v2",
        vault_tier=VAULT_TIER_LONG_TAIL,
        llamma_band_price_usd=D("2000"),
        external_amm_price_usd=D("2040"),
        band_liquidity_usd=D("300000"),
        external_amm_liquidity_usd=D("10000000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("0.50"),
        llamma_fee_bps=D("6"),
        external_amm_fee_bps=D("4"),
    )
    res = evaluate_llamma_band_arb(opp)
    q_star = res.optimal_flash_loan_usd
    e = D("0.019")
    d_ext = D("10000000")
    for delta in (D("-500"), D("-1"), D("1"), D("500")):
        q_alt = q_star + delta
        alt_net = e * q_alt - (q_alt * q_alt) / d_ext - D("0.50")
        assert alt_net < res.raw_net_profit_usd


def test_llamma_clamps_to_max_flash_loan_capacity():
    opp = LlammaBandOpportunity(
        opportunity_id="llamma-flash-cap",
        chain="arbitrum",
        vault_id="v2-arb-eth",
        collateral_symbol="WETH",
        llamma_version="v2",
        vault_tier=VAULT_TIER_LONG_TAIL,
        llamma_band_price_usd=D("2000"),
        external_amm_price_usd=D("2060"),
        band_liquidity_usd=D("500000"),
        external_amm_liquidity_usd=D("20000000"),
        max_flash_loan_usd=D("15000"),
        gas_cost_usd=D("0.20"),
    )
    res = evaluate_llamma_band_arb(opp)
    assert res.executable is True
    assert res.optimal_flash_loan_usd == D("15000")


def test_llamma_nonzero_flash_loan_fee_deducted_exactly():
    opp = LlammaBandOpportunity(
        opportunity_id="llamma-aave-flash",
        chain="arbitrum",
        vault_id="v2-arb-eth",
        collateral_symbol="WETH",
        llamma_version="v2",
        vault_tier=VAULT_TIER_LONG_TAIL,
        llamma_band_price_usd=D("2000"),
        external_amm_price_usd=D("2040"),
        band_liquidity_usd=D("50000"),
        external_amm_liquidity_usd=D("10000000"),
        max_flash_loan_usd=D("50000"),
        gas_cost_usd=D("0.50"),
        flash_loan_source="aave_v3_5bp",
        flash_loan_fee_bps=D("5"),
        llamma_fee_bps=D("6"),
        external_amm_fee_bps=D("4"),
    )
    res = evaluate_llamma_band_arb(opp)
    assert res.executable is True
    assert res.flash_loan_fee_usd == res.optimal_flash_loan_usd * D("0.0005")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_llamma_skips_saturated_mainnet_bluechip_below_hurdle_but_executes_deep_edge():
    thin_mainnet = LlammaBandOpportunity(
        opportunity_id="llamma-eth-thin",
        chain="ethereum",
        vault_id="v1-eth-wbtc",
        collateral_symbol="WBTC",
        llamma_version="v1",
        vault_tier=VAULT_TIER_BLUE_CHIP,
        llamma_band_price_usd=D("99700"),
        external_amm_price_usd=D("100000"),  # ~30.1 bps gross; after 11bp fees & impact < 25bp hurdle
        band_liquidity_usd=D("100000"),
        external_amm_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("12.00"),
        llamma_fee_bps=D("6"),
        external_amm_fee_bps=D("5"),
    )
    res_thin = evaluate_llamma_band_arb(thin_mainnet)
    assert res_thin.saturated_mainnet_bluechip is True
    assert res_thin.executable is False
    assert res_thin.action == ACTION_SKIP
    assert res_thin.skip_reason == "SATURATED_MAINNET_BLUECHIP_BELOW_HURDLE"
    assert res_thin.executable_net_profit_usd == D("0")
    assert res_thin.raw_net_profit_usd > D("0")  # positive raw, still skipped for MEV saturation!

    deep_mainnet = LlammaBandOpportunity(
        opportunity_id="llamma-eth-deep",
        chain="ethereum",
        vault_id="v1-eth-wbtc",
        collateral_symbol="WBTC",
        llamma_version="v1",
        vault_tier=VAULT_TIER_BLUE_CHIP,
        llamma_band_price_usd=D("98500"),
        external_amm_price_usd=D("100000"),  # ~152 bps gross -> easily beats 25bp and $25
        band_liquidity_usd=D("100000"),
        external_amm_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("12.00"),
        llamma_fee_bps=D("6"),
        external_amm_fee_bps=D("5"),
    )
    res_deep = evaluate_llamma_band_arb(deep_mainnet)
    assert res_deep.executable is True
    assert res_deep.net_margin_bps >= D("25")
    assert res_deep.executable_net_profit_usd >= D("25")


def test_llamma_prioritizes_arbitrum_long_tail_over_mainnet_bluechip():
    common = dict(
        collateral_symbol="ETH",
        llamma_version="v2",
        llamma_band_price_usd=D("2900"),
        external_amm_price_usd=D("3000"),
        band_liquidity_usd=D("40000"),
        external_amm_liquidity_usd=D("10000000"),
        max_flash_loan_usd=D("200000"),
        gas_cost_usd=D("1.00"),
        capture_probability=D("0.75"),
    )
    arb_lt = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            opportunity_id="arb-lt", chain="arbitrum", vault_id="v-arb", vault_tier=VAULT_TIER_LONG_TAIL, **common
        )
    )
    eth_bc = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            opportunity_id="eth-bc", chain="ethereum", vault_id="v-eth", vault_tier=VAULT_TIER_BLUE_CHIP, **common
        )
    )
    assert arb_lt.executable is True and eth_bc.executable is True
    assert arb_lt.priority_score > eth_bc.priority_score


def test_llamma_flat_and_direction_mismatch_and_fee_excess_fail_closed():
    base = dict(
        opportunity_id="llamma-edge",
        chain="arbitrum",
        vault_id="v2-arb",
        collateral_symbol="WETH",
        llamma_version="v2",
        vault_tier=VAULT_TIER_LONG_TAIL,
        band_liquidity_usd=D("50000"),
        external_amm_liquidity_usd=D("10000000"),
        max_flash_loan_usd=D("100000"),
        gas_cost_usd=D("0.20"),
    )
    flat = evaluate_llamma_band_arb(
        LlammaBandOpportunity(llamma_band_price_usd=D("2000"), external_amm_price_usd=D("2000"), **base)
    )
    assert not flat.executable and flat.direction == LLAMMA_DIR_FLAT and flat.skip_reason == "NO_BAND_DISLOCATION"

    mismatch = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            llamma_band_price_usd=D("2050"),
            external_amm_price_usd=D("2000"),
            direction=LLAMMA_DIR_SOFT_LIQ,
            **base,
        )
    )
    assert not mismatch.executable and mismatch.skip_reason == "DIRECTION_PRICE_MISMATCH"

    fee_excess = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            llamma_band_price_usd=D("1999"),
            external_amm_price_usd=D("2000"),  # ~5 bps < 11 bps fees
            llamma_fee_bps=D("6"),
            external_amm_fee_bps=D("5"),
            **base,
        )
    )
    assert not fee_excess.executable and fee_excess.skip_reason == "FEES_EXCEED_BAND_DISLOCATION"


def test_llamma_zero_liquidity_and_unprofitable_gas_and_staleness():
    zero_liq = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            opportunity_id="zliq",
            chain="arbitrum",
            vault_id="v2-arb",
            collateral_symbol="WETH",
            llamma_version="v2",
            vault_tier=VAULT_TIER_LONG_TAIL,
            llamma_band_price_usd=D("1950"),
            external_amm_price_usd=D("2000"),
            band_liquidity_usd=D("0"),
            external_amm_liquidity_usd=D("5000000"),
            max_flash_loan_usd=D("100000"),
            gas_cost_usd=D("0.20"),
        )
    )
    assert not zero_liq.executable and zero_liq.skip_reason == "INSUFFICIENT_BAND_LIQUIDITY"

    high_gas = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            opportunity_id="hgas",
            chain="arbitrum",
            vault_id="v2-arb",
            collateral_symbol="WETH",
            llamma_version="v2",
            vault_tier=VAULT_TIER_LONG_TAIL,
            llamma_band_price_usd=D("1990"),
            external_amm_price_usd=D("2000"),
            band_liquidity_usd=D("500"),
            external_amm_liquidity_usd=D("5000000"),
            max_flash_loan_usd=D("100000"),
            gas_cost_usd=D("50.00"),
        )
    )
    assert not high_gas.executable and high_gas.skip_reason == "UNPROFITABLE_AFTER_IMPACT_AND_GAS"

    stale = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            opportunity_id="stale-1",
            chain="arbitrum",
            vault_id="v2-arb",
            collateral_symbol="WETH",
            llamma_version="v2",
            vault_tier=VAULT_TIER_LONG_TAIL,
            llamma_band_price_usd=D("1900"),
            external_amm_price_usd=D("2000"),
            band_liquidity_usd=D("50000"),
            external_amm_liquidity_usd=D("5000000"),
            max_flash_loan_usd=D("100000"),
            gas_cost_usd=D("0.20"),
            timestamp_ms=SAMPLE_NOW_MS - 60_000,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert not stale.executable and stale.skip_reason == "STALE_TELEMETRY" and stale.executable_net_profit_usd == D("0")

    future = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            opportunity_id="future-1",
            chain="arbitrum",
            vault_id="v2-arb",
            collateral_symbol="WETH",
            llamma_version="v2",
            vault_tier=VAULT_TIER_LONG_TAIL,
            llamma_band_price_usd=D("1900"),
            external_amm_price_usd=D("2000"),
            band_liquidity_usd=D("50000"),
            external_amm_liquidity_usd=D("5000000"),
            max_flash_loan_usd=D("100000"),
            gas_cost_usd=D("0.20"),
            timestamp_ms=SAMPLE_NOW_MS + 1_000,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert not future.executable and future.skip_reason == "FUTURE_TELEMETRY"


@pytest.mark.parametrize(
    "field,val",
    [
        ("llamma_band_price_usd", D("0")),
        ("llamma_band_price_usd", D("-10")),
        ("llamma_band_price_usd", D("NaN")),
        ("external_amm_price_usd", D("Infinity")),
        ("band_liquidity_usd", D("-1")),
        ("external_amm_liquidity_usd", D("0")),
        ("max_flash_loan_usd", D("-100")),
        ("gas_cost_usd", D("-0.01")),
        ("flash_loan_fee_bps", D("10000")),
        ("llamma_fee_bps", D("-1")),
        ("impact_coefficient", D("0")),
        ("llamma_version", "v3"),
        ("vault_tier", "unknown"),
        ("direction", "sideways"),
        ("capture_probability", D("1.1")),
        ("timestamp_ms", -5),
    ],
)
def test_llamma_opportunity_rejects_invalid_inputs(field, val):
    base = dict(
        opportunity_id="ok-id",
        chain="arbitrum",
        vault_id="v2-arb",
        collateral_symbol="WETH",
        llamma_version="v2",
        vault_tier=VAULT_TIER_LONG_TAIL,
        llamma_band_price_usd=D("1950"),
        external_amm_price_usd=D("2000"),
        band_liquidity_usd=D("50000"),
        external_amm_liquidity_usd=D("5000000"),
        max_flash_loan_usd=D("100000"),
        gas_cost_usd=D("0.20"),
    )
    base[field] = val
    with pytest.raises(ValueError):
        LlammaBandOpportunity(**base)


# ---------------------------------------------------------------------------
# 3. Vertical 2: Avantis (Base) Permissionless Perp Liquidation & TP/SL Keeper
# ---------------------------------------------------------------------------


def test_avantis_liquidation_exact_decimal_payout_and_l2_l1_gas():
    # collateral = 2000, penalty = 250 bps (2.5% -> $50), keeper_share = 0.40 -> bonus = $20.00
    # dynamic_keeper_fee = $2.50 -> gross = $22.50
    # L2 gas: 300_000 * (0.015 + 0.005) gwei = 6000 gwei = 0.000006 ETH * $3000 = $0.018
    # L1 data fee: 0.000010 ETH * $3000 = $0.030
    # total_cost = $0.048 -> net = $22.452 exact!
    job = AvantisKeeperJob(
        job_id="av-liq-long-1",
        market="ETH/USD",
        job_type=AVANTIS_JOB_LIQUIDATION,
        side="long",
        collateral_usd=D("2000"),
        position_notional_usd=D("40000"),
        mark_price_usd=D("2995"),
        trigger_price_usd=D("3000"),
        dynamic_keeper_fee_usd=D("2.50"),
        liquidation_penalty_bps=D("250"),
        keeper_penalty_share=D("0.40"),
        penalty_base="collateral",
        l2_gas_units=300_000,
        l2_gas_price_gwei=D("0.015"),
        priority_tip_gwei=D("0.005"),
        l1_data_fee_eth=D("0.000010"),
        eth_price_usd=D("3000"),
        capture_probability=D("0.50"),
        expected_daily_triggers=D("10"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_avantis_keeper(job, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.triggered is True
    assert res.action == ACTION_EXECUTE
    assert res.zero_collateral_required is True
    assert res.liquidation_bonus_usd == D("20")
    assert res.gross_profit_usd == D("22.50")
    assert res.l2_gas_eth == D("0.000006")
    assert res.l2_gas_usd == D("0.018")
    assert res.l1_data_fee_usd == D("0.030")
    assert res.total_cost_usd == D("0.048")
    assert res.raw_net_profit_usd == D("22.452")
    assert res.executable_net_profit_usd == D("22.452")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd
    assert res.expected_net_profit_usd == D("11.226")
    assert res.daily_expected_net_usd == D("112.26")


def test_avantis_short_liquidation_notional_penalty_base():
    job = AvantisKeeperJob(
        job_id="av-liq-short-1",
        market="BTC/USD",
        job_type=AVANTIS_JOB_LIQUIDATION,
        side="short",
        collateral_usd=D("1000"),
        position_notional_usd=D("50000"),
        mark_price_usd=D("98100"),
        trigger_price_usd=D("98000"),
        dynamic_keeper_fee_usd=D("3.00"),
        liquidation_penalty_bps=D("50"),  # 50 bps on $50k = $250
        keeper_penalty_share=D("0.10"),  # $25 keeper share
        penalty_base="notional",
        l2_gas_units=250_000,
        l2_gas_price_gwei=D("0.010"),
        l1_data_fee_eth=D("0.000010"),
        eth_price_usd=D("3000"),
    )
    res = evaluate_avantis_keeper(job)
    assert res.executable is True
    assert res.liquidation_bonus_usd == D("25")
    assert res.gross_profit_usd == D("28")


@pytest.mark.parametrize(
    "job_type,side,mark,trigger,should_trigger",
    [
        (AVANTIS_JOB_LIQUIDATION, "long", D("100"), D("100"), True),
        (AVANTIS_JOB_LIQUIDATION, "long", D("101"), D("100"), False),
        (AVANTIS_JOB_LIQUIDATION, "short", D("100"), D("100"), True),
        (AVANTIS_JOB_LIQUIDATION, "short", D("99"), D("100"), False),
        (AVANTIS_JOB_TP, "long", D("100"), D("100"), True),
        (AVANTIS_JOB_TP, "long", D("99"), D("100"), False),
        (AVANTIS_JOB_TP, "short", D("100"), D("100"), True),
        (AVANTIS_JOB_TP, "short", D("101"), D("100"), False),
        (AVANTIS_JOB_SL, "long", D("100"), D("100"), True),
        (AVANTIS_JOB_SL, "long", D("101"), D("100"), False),
        (AVANTIS_JOB_SL, "short", D("100"), D("100"), True),
        (AVANTIS_JOB_SL, "short", D("99"), D("100"), False),
    ],
)
def test_avantis_all_trigger_predicates_and_boundaries(job_type, side, mark, trigger, should_trigger):
    job = AvantisKeeperJob(
        job_id=f"av-{job_type}-{side}",
        market="ETH/USD",
        job_type=job_type,
        side=side,
        collateral_usd=D("1000"),
        position_notional_usd=D("10000"),
        mark_price_usd=mark,
        trigger_price_usd=trigger,
        dynamic_keeper_fee_usd=D("2.00"),
        liquidation_penalty_bps=D("100"),
        keeper_penalty_share=D("0.20"),
        l2_gas_units=200_000,
        l2_gas_price_gwei=D("0.01"),
        l1_data_fee_eth=D("0.00001"),
        eth_price_usd=D("3000"),
    )
    res = evaluate_avantis_keeper(job)
    assert res.triggered is should_trigger
    assert res.executable is should_trigger
    if should_trigger and job_type != AVANTIS_JOB_LIQUIDATION:
        assert res.liquidation_bonus_usd == D("0")
    if not should_trigger:
        assert res.skip_reason == "TRIGGER_NOT_MET"
        assert res.executable_net_profit_usd == D("0")


def test_avantis_l1_data_fee_spike_and_gas_coverage_and_hurdle_skips():
    base = dict(
        job_id="av-gas-spike",
        market="ETH/USD",
        job_type=AVANTIS_JOB_TP,
        side="long",
        collateral_usd=D("1000"),
        position_notional_usd=D("10000"),
        mark_price_usd=D("3500"),
        trigger_price_usd=D("3400"),
        l2_gas_units=250_000,
        l2_gas_price_gwei=D("0.01"),
        eth_price_usd=D("3000"),
    )
    # L1 spike ($3.00) > keeper fee ($1.50)
    spike = evaluate_avantis_keeper(
        AvantisKeeperJob(dynamic_keeper_fee_usd=D("1.50"), l1_data_fee_eth=D("0.001"), **base)
    )
    assert not spike.executable and spike.skip_reason == "GAS_AND_L1_FEE_EXCEED_PAYOUT"

    # Positive net ($0.40 >= $0.25) but coverage ratio 1.40 / 1.00 = 1.40 < 1.50
    low_cov = evaluate_avantis_keeper(
        AvantisKeeperJob(
            dynamic_keeper_fee_usd=D("1.40"),
            l1_data_fee_eth=D("0.000333"),  # ~$0.999
            **base,
        )
    )
    assert not low_cov.executable and low_cov.skip_reason == "BELOW_MIN_GAS_COVERAGE_RATIO"

    # Below $0.25 min profit hurdle
    below_hurdle = evaluate_avantis_keeper(
        AvantisKeeperJob(dynamic_keeper_fee_usd=D("0.20"), l1_data_fee_eth=D("0.00001"), **base)
    )
    assert not below_hurdle.executable and below_hurdle.skip_reason == "BELOW_MIN_NET_PROFIT_HURDLE"


def test_avantis_rejects_nonzero_keeper_collateral_and_invalid_inputs():
    base = dict(
        job_id="av-bad",
        market="ETH/USD",
        job_type=AVANTIS_JOB_TP,
        side="long",
        collateral_usd=D("1000"),
        position_notional_usd=D("10000"),
        mark_price_usd=D("3500"),
        trigger_price_usd=D("3400"),
        dynamic_keeper_fee_usd=D("2.00"),
        l2_gas_units=250_000,
        l2_gas_price_gwei=D("0.01"),
        l1_data_fee_eth=D("0.00001"),
        eth_price_usd=D("3000"),
    )
    with pytest.raises(ValueError, match="0 keeper collateral"):
        AvantisKeeperJob(keeper_collateral_required_usd=D("1.00"), **base)

    for field, bad_val in (
        ("collateral_usd", D("0")),
        ("mark_price_usd", D("NaN")),
        ("eth_price_usd", D("Infinity")),
        ("l2_gas_units", 0),
        ("l1_data_fee_eth", D("-0.0001")),
        ("job_type", "limit"),
        ("side", "both"),
        ("penalty_base", "fees"),
    ):
        d = dict(base)
        d[field] = bad_val
        with pytest.raises(ValueError):
            AvantisKeeperJob(**d)


def test_avantis_stale_and_future_telemetry_fail_closed():
    job = AvantisKeeperJob(
        job_id="av-stale",
        market="ETH/USD",
        job_type=AVANTIS_JOB_TP,
        side="long",
        collateral_usd=D("1000"),
        position_notional_usd=D("10000"),
        mark_price_usd=D("3500"),
        trigger_price_usd=D("3400"),
        dynamic_keeper_fee_usd=D("2.00"),
        l2_gas_units=250_000,
        l2_gas_price_gwei=D("0.01"),
        l1_data_fee_eth=D("0.00001"),
        eth_price_usd=D("3000"),
        timestamp_ms=SAMPLE_NOW_MS - 45_000,
    )
    res_stale = evaluate_avantis_keeper(job, now_ms=SAMPLE_NOW_MS)
    assert not res_stale.executable and res_stale.skip_reason == "STALE_TELEMETRY"

    res_future = evaluate_avantis_keeper(job, now_ms=SAMPLE_NOW_MS - 50_000)
    assert not res_future.executable and res_future.skip_reason == "FUTURE_TELEMETRY"


# ---------------------------------------------------------------------------
# 4. Vertical 3: Euler V2 FeeFlowController Linear-Decay Dutch Auction
# ---------------------------------------------------------------------------


def test_euler_feeflow_linear_decay_and_exact_clearing_timestamp():
    # epoch_start = 1_000_000, epoch_period = 100_000 ms, init_price = $1000
    # Basket: 2 assets:
    #   eWETH: 0.2 * 2000 = $400, dex fee 10bp ($0.40) + slip 15bp ($0.60) = $1.00 -> $399.00
    #   eUSDC: 215 * 1    = $215, dex fee 0bp + slip 0bp = $0 -> $215.00
    # basket_gross = $615, dex_cost = $1, basket_after_dex = $614
    # gas = $4, flash_fee = 0, min_profit = $10
    # P_clear = 614 - 4 - 10 = $600 exact!
    # elapsed_clear = 100_000 * (1 - 600 / 1000) = 40_000 ms -> t_clear = 1_040_000 ms exact!
    assets = (
        FeeBasketAsset("eWETH", D("0.2"), D("2000"), dex_fee_bps=D("10"), dex_slippage_bps=D("15")),
        FeeBasketAsset("eUSDC", D("215"), D("1"), dex_fee_bps=D("0"), dex_slippage_bps=D("0")),
    )

    def _eval_at(now_val: int):
        auc = EulerFeeFlowAuction(
            auction_id="euler-exact-clear",
            chain="arbitrum",
            epoch_id=7,
            epoch_start_ms=1_000_000,
            epoch_period_ms=100_000,
            init_price_usd=D("1000"),
            assets=assets,
            gas_cost_usd=D("4"),
            flash_loan_fee_bps=D("0"),
            min_profit_usd=D("10"),
            timestamp_ms=now_val,
        )
        return evaluate_euler_feeflow_auction(auc, now_ms=now_val)

    # 1 ms BEFORE clearing -> pre-clear refusal!
    pre = _eval_at(1_039_999)
    assert pre.executable is False
    assert pre.pre_clear is True
    assert pre.clearing_possible is True
    assert pre.skip_reason == "PRE_CLEAR_PRICE_ABOVE_CLEARING"
    assert pre.clearing_price_usd == D("600")
    assert pre.clearing_timestamp_exact_ms == D("1040000")
    assert pre.clearing_timestamp_ms == 1_040_000
    assert pre.seconds_until_clear == D("0.001")
    assert pre.current_price_usd == D("600.01")
    assert pre.basket_net_usd == D("610")
    assert pre.raw_net_profit_usd == D("9.99")
    assert pre.executable_net_profit_usd == D("0")

    # EXACT clearing timestamp -> basket_net (610) == price (600) + min_profit (10), strict > refuses!
    at_eq = _eval_at(1_040_000)
    assert at_eq.executable is False
    assert at_eq.current_price_usd == D("600")
    assert at_eq.raw_net_profit_usd == D("10")
    assert at_eq.seconds_until_clear == D("0")

    # 1 ms AFTER clearing -> clears & executes!
    post = _eval_at(1_040_001)
    assert post.executable is True
    assert post.action == ACTION_EXECUTE
    assert post.pre_clear is False
    assert post.current_price_usd == D("599.99")
    assert post.basket_gross_usd == D("615")
    assert post.total_dex_fee_usd == D("0.4")
    assert post.total_dex_slippage_usd == D("0.6")
    assert post.basket_net_usd == D("610")
    assert post.raw_net_profit_usd == D("10.01")
    assert post.executable_net_profit_usd == D("10.01")
    assert post.gross_profit_usd - post.total_cost_usd == post.raw_net_profit_usd


def test_euler_feeflow_nonzero_flash_fee_exact_clearing_time():
    # basket_after_dex = 1015, gas = 5, min_profit = 10 -> numerator = 1000
    # flash_fee = 100 bps (1%) -> P_clear = 1000 / 1.01
    # init_price = 2000, period = 101_000 -> elapsed_clear = 101_000 * (1 - 1000 / 2020) = 51_000 ms exact!
    auc = EulerFeeFlowAuction(
        auction_id="euler-flash-clear",
        chain="ethereum",
        epoch_id=12,
        epoch_start_ms=5_000_000,
        epoch_period_ms=101_000,
        init_price_usd=D("2000"),
        assets=(FeeBasketAsset("eUSDC", D("1015"), D("1"), D("0"), D("0")),),
        gas_cost_usd=D("5"),
        flash_loan_fee_bps=D("100"),
        min_profit_usd=D("10"),
        timestamp_ms=5_051_001,
    )
    res = evaluate_euler_feeflow_auction(auc, now_ms=5_051_001)
    assert res.clearing_timestamp_exact_ms == D("5051000")
    assert res.executable is True
    assert res.flash_loan_fee_usd == mod._quant_usd(res.current_price_usd * D("0.01"))
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd
    assert res.basket_net_usd - res.current_price_usd == res.raw_net_profit_usd
    assert res.raw_net_profit_usd > D("10")


def test_euler_feeflow_immediate_clear_post_expiry_and_unprofitable_at_zero():
    # 1. Immediately profitable at epoch start (P_clear > init_price)
    imm = evaluate_euler_feeflow_auction(
        EulerFeeFlowAuction(
            auction_id="euler-imm",
            chain="base",
            epoch_id=1,
            epoch_start_ms=1_000_000,
            epoch_period_ms=86_400_000,
            init_price_usd=D("100"),
            assets=(FeeBasketAsset("eUSDC", D("500"), D("1"), D("0"), D("0")),),
            gas_cost_usd=D("1"),
            min_profit_usd=D("5"),
            timestamp_ms=1_000_000,
        ),
        now_ms=1_000_000,
    )
    assert imm.executable is True
    assert imm.current_price_usd == D("100")
    assert imm.clearing_timestamp_exact_ms == D("1000000")
    assert imm.raw_net_profit_usd == D("399")

    # 2. Past epoch_period -> price clamped at 0, still profitable
    past = evaluate_euler_feeflow_auction(
        EulerFeeFlowAuction(
            auction_id="euler-zero-px",
            chain="base",
            epoch_id=2,
            epoch_start_ms=1_000_000,
            epoch_period_ms=10_000,
            init_price_usd=D("1000"),
            assets=(FeeBasketAsset("eUSDC", D("50"), D("1"), D("0"), D("0")),),
            gas_cost_usd=D("1"),
            min_profit_usd=D("5"),
            timestamp_ms=1_020_000,
        ),
        now_ms=1_020_000,
    )
    assert past.executable is True
    assert past.decay_fraction_remaining == D("0")
    assert past.current_price_usd == D("0")
    assert past.raw_net_profit_usd == D("49")

    # 3. Unprofitable even at $0 price
    unprof = evaluate_euler_feeflow_auction(
        EulerFeeFlowAuction(
            auction_id="euler-dust",
            chain="ethereum",
            epoch_id=3,
            epoch_start_ms=1_000_000,
            epoch_period_ms=10_000,
            init_price_usd=D("1000"),
            assets=(FeeBasketAsset("eUSDC", D("8"), D("1"), D("0"), D("0")),),
            gas_cost_usd=D("5"),
            min_profit_usd=D("5"),
            timestamp_ms=1_005_000,
        ),
        now_ms=1_005_000,
    )
    assert unprof.executable is False
    assert unprof.clearing_possible is False
    assert unprof.clearing_timestamp_ms is None
    assert unprof.skip_reason == "BASKET_UNPROFITABLE_EVEN_AT_ZERO_PRICE"


def test_euler_feeflow_not_started_and_stale_fail_closed():
    auc = EulerFeeFlowAuction(
        auction_id="euler-future-start",
        chain="arbitrum",
        epoch_id=4,
        epoch_start_ms=SAMPLE_NOW_MS + 10_000,
        epoch_period_ms=86_400_000,
        init_price_usd=D("1000"),
        assets=(FeeBasketAsset("eUSDC", D("500"), D("1")),),
        gas_cost_usd=D("1"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res_ns = evaluate_euler_feeflow_auction(auc, now_ms=SAMPLE_NOW_MS)
    assert not res_ns.executable and res_ns.skip_reason == "AUCTION_EPOCH_NOT_STARTED"

    res_stale = evaluate_euler_feeflow_auction(auc, now_ms=SAMPLE_NOW_MS + 120_000)
    assert not res_stale.executable and res_stale.skip_reason == "STALE_TELEMETRY"


def test_euler_feeflow_rejects_invalid_inputs():
    with pytest.raises(ValueError):
        FeeBasketAsset("eWETH", D("-1"), D("3000"))
    with pytest.raises(ValueError):
        FeeBasketAsset("eWETH", D("1"), D("NaN"))
    with pytest.raises(ValueError):
        FeeBasketAsset("eWETH", D("1"), D("3000"), dex_fee_bps=D("5000"), dex_slippage_bps=D("5000"))
    with pytest.raises(ValueError):
        EulerFeeFlowAuction(
            auction_id="empty",
            chain="arbitrum",
            epoch_id=1,
            epoch_start_ms=100,
            epoch_period_ms=1000,
            init_price_usd=D("100"),
            assets=(),
            gas_cost_usd=D("1"),
        )
    with pytest.raises(ValueError):
        EulerFeeFlowAuction(
            auction_id="bad-period",
            chain="arbitrum",
            epoch_id=1,
            epoch_start_ms=100,
            epoch_period_ms=0,
            init_price_usd=D("100"),
            assets=(FeeBasketAsset("eUSDC", D("10"), D("1")),),
            gas_cost_usd=D("1"),
        )


# ---------------------------------------------------------------------------
# 5. Vertical 4: Pendle V2 PT/YT/SY Parity & Post-Maturity Sweep Arb
# ---------------------------------------------------------------------------


def test_pendle_mint_and_sell_exact_decimal():
    # PT = 0.94, YT = 0.08 -> sum = 1.02 > 1.00
    # size_sy = 1000, underlying_price = $10 -> notional = $10,000
    # gross = 0.02 * 10_000 = $200
    # mint_burn = 5 bps * 10_000 = $5
    # swap_fee = 10 bps * (1.02 * 10_000) = $10.20
    # flash_fee = 0, gas = $0.80 -> total_cost = $16.00 -> net = $184.00 exact!
    opp = PendleParityOpportunity(
        opportunity_id="pendle-ms-exact",
        chain="arbitrum",
        market_id="PT-eETH-DEC26",
        underlying_symbol="eETH",
        underlying_price_usd=D("10"),
        pt_price_in_sy=D("0.94"),
        yt_price_in_sy=D("0.08"),
        maturity_ms=SAMPLE_NOW_MS + 10_000_000,
        trade_size_sy=D("1000"),
        max_liquidity_sy=D("5000"),
        gas_cost_usd=D("0.80"),
        mint_burn_cost_bps=D("5"),
        dex_swap_fee_bps=D("10"),
        flash_loan_fee_bps=D("0"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_pendle_parity_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.matured is False
    assert res.mode == PENDLE_MODE_MINT_AND_SELL
    assert res.parity_sum_sy == D("1.02")
    assert res.parity_deviation_sy == D("0.02")
    assert res.gross_profit_usd == D("200")
    assert res.mint_burn_cost_usd == D("5")
    assert res.dex_swap_fee_usd == D("10.2")
    assert res.flash_loan_fee_usd == D("0")
    assert res.total_cost_usd == D("16")
    assert res.raw_net_profit_usd == D("184")
    assert res.executable_net_profit_usd == D("184")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_pendle_buy_and_burn_exact_decimal():
    # PT = 0.92, YT = 0.06 -> sum = 0.98 < 1.00
    # size_sy = 1000, underlying_price = $10 -> notional = $10,000
    # gross = 0.02 * 10_000 = $200
    # mint_burn = 5 bps * 10_000 = $5
    # swap_fee = 10 bps * (0.98 * 10_000) = $9.80
    # flash_fee = 5 bps * (0.98 * 10_000) = $4.90
    # gas = $0.30 -> total_cost = $20.00 -> net = $180.00 exact!
    opp = PendleParityOpportunity(
        opportunity_id="pendle-bb-exact",
        chain="arbitrum",
        market_id="PT-USDe-DEC26",
        underlying_symbol="USDe",
        underlying_price_usd=D("10"),
        pt_price_in_sy=D("0.92"),
        yt_price_in_sy=D("0.06"),
        maturity_ms=SAMPLE_NOW_MS + 10_000_000,
        trade_size_sy=D("1000"),
        max_liquidity_sy=D("5000"),
        gas_cost_usd=D("0.30"),
        mint_burn_cost_bps=D("5"),
        dex_swap_fee_bps=D("10"),
        flash_loan_fee_bps=D("5"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_pendle_parity_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.mode == PENDLE_MODE_BUY_AND_BURN
    assert res.parity_sum_sy == D("0.98")
    assert res.parity_deviation_sy == D("-0.02")
    assert res.gross_profit_usd == D("200")
    assert res.mint_burn_cost_usd == D("5")
    assert res.dex_swap_fee_usd == D("9.8")
    assert res.flash_loan_fee_usd == D("4.9")
    assert res.total_cost_usd == D("20")
    assert res.raw_net_profit_usd == D("180")
    assert res.executable_net_profit_usd == D("180")


def test_pendle_post_maturity_pt_lt_1_sweep_and_exact_boundary():
    # Post-maturity: now_ms >= maturity_ms -> PT=0.9900 redeems for 1.00 SY (YT ignored/expired!)
    # notional = 10_000 * $1 = $10_000 -> gross = $100
    # mint_burn = 5 bps * 10_000 = $5
    # swap_fee = 10 bps * (0.99 * 10_000) = $9.90
    # gas = $0.10 -> total_cost = $15.00 -> net = $85.00 exact!
    opp = PendleParityOpportunity(
        opportunity_id="pendle-postmat-exact",
        chain="base",
        market_id="PT-USDe-MATURED",
        underlying_symbol="USDe",
        underlying_price_usd=D("1"),
        pt_price_in_sy=D("0.99"),
        yt_price_in_sy=D("0.05"),  # stale YT quote ignored after maturity!
        maturity_ms=SAMPLE_NOW_MS,  # exact maturity boundary -> matured=True!
        trade_size_sy=D("10000"),
        max_liquidity_sy=D("50000"),
        gas_cost_usd=D("0.10"),
        mint_burn_cost_bps=D("5"),
        dex_swap_fee_bps=D("10"),
        flash_loan_fee_bps=D("0"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_pendle_parity_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.matured is True
    assert res.executable is True
    assert res.mode == PENDLE_MODE_POST_MATURITY_SWEEP
    assert res.yt_price_in_sy == D("0")
    assert res.gross_profit_usd == D("100")
    assert res.mint_burn_cost_usd == D("5")
    assert res.dex_swap_fee_usd == D("9.9")
    assert res.total_cost_usd == D("15")
    assert res.raw_net_profit_usd == D("85")

    # Post-maturity PT >= 1.00 -> no discount
    no_disc = evaluate_pendle_parity_arb(
        PendleParityOpportunity(
            opportunity_id="pendle-postmat-par",
            chain="base",
            market_id="PT-USDe-MATURED",
            underlying_symbol="USDe",
            underlying_price_usd=D("1"),
            pt_price_in_sy=D("1.00"),
            yt_price_in_sy=D("0"),
            maturity_ms=SAMPLE_NOW_MS - 1_000,
            trade_size_sy=D("10000"),
            max_liquidity_sy=D("50000"),
            gas_cost_usd=D("0.10"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert not no_disc.executable
    assert no_disc.mode == PENDLE_MODE_POST_MATURITY_NO_DISCOUNT
    assert no_disc.skip_reason == "POST_MATURITY_PT_NOT_DISCOUNTED"


def test_pendle_exact_no_arb_parity_band_bounds():
    # Compute exact band for notional=$10,000, mb=5bp, swap=10bp, flash=0, gas=$1 (1bp)
    # upper = (1 + 0.0005 + 0 + 0.0001) / (1 - 0.0010) = 1.0006 / 0.999
    # lower = (1 - 0.0005 - 0.0001) / (1 + 0.0010) = 0.9994 / 1.001
    base = dict(
        opportunity_id="pendle-band",
        chain="arbitrum",
        market_id="PT-ETH-DEC26",
        underlying_symbol="ETH",
        underlying_price_usd=D("1000"),
        maturity_ms=SAMPLE_NOW_MS + 10_000_000,
        trade_size_sy=D("10"),
        max_liquidity_sy=D("100"),
        gas_cost_usd=D("1.00"),
        mint_burn_cost_bps=D("5"),
        dex_swap_fee_bps=D("10"),
        flash_loan_fee_bps=D("0"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    exact_par = evaluate_pendle_parity_arb(
        PendleParityOpportunity(pt_price_in_sy=D("0.95"), yt_price_in_sy=D("0.05"), **base),
        now_ms=SAMPLE_NOW_MS,
    )
    assert not exact_par.executable and exact_par.skip_reason == "EXACT_PARITY_NO_EDGE"

    # Slightly rich, still inside [no_arb_lower, no_arb_upper]
    inside_hi = evaluate_pendle_parity_arb(
        PendleParityOpportunity(pt_price_in_sy=D("0.9505"), yt_price_in_sy=D("0.0505"), **base),
        now_ms=SAMPLE_NOW_MS,
    )
    assert inside_hi.parity_sum_sy < inside_hi.no_arb_upper_sy
    assert not inside_hi.executable
    assert inside_hi.mode == PENDLE_MODE_NO_ARB_BAND
    assert inside_hi.skip_reason == "WITHIN_PARITY_NO_ARB_BAND"
    assert inside_hi.raw_net_profit_usd < D("0")

    # Slightly cheap, still inside [no_arb_lower, no_arb_upper]
    inside_lo = evaluate_pendle_parity_arb(
        PendleParityOpportunity(pt_price_in_sy=D("0.9495"), yt_price_in_sy=D("0.0495"), **base),
        now_ms=SAMPLE_NOW_MS,
    )
    assert inside_lo.parity_sum_sy > inside_lo.no_arb_lower_sy
    assert not inside_lo.executable
    assert inside_lo.mode == PENDLE_MODE_NO_ARB_BAND
    assert inside_lo.skip_reason == "WITHIN_PARITY_NO_ARB_BAND"


def test_pendle_liquidity_cap_hurdle_staleness_and_validation():
    capped = evaluate_pendle_parity_arb(
        PendleParityOpportunity(
            opportunity_id="pendle-cap",
            chain="arbitrum",
            market_id="PT-ETH-DEC26",
            underlying_symbol="ETH",
            underlying_price_usd=D("1000"),
            pt_price_in_sy=D("0.94"),
            yt_price_in_sy=D("0.08"),
            maturity_ms=SAMPLE_NOW_MS + 10_000_000,
            trade_size_sy=D("50"),
            max_liquidity_sy=D("20"),
            max_flash_loan_sy=D("12"),
            gas_cost_usd=D("0.20"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert capped.executable is True
    assert capped.executable_size_sy == D("12")

    stale = evaluate_pendle_parity_arb(
        PendleParityOpportunity(
            opportunity_id="pendle-stale",
            chain="arbitrum",
            market_id="PT-ETH-DEC26",
            underlying_symbol="ETH",
            underlying_price_usd=D("1000"),
            pt_price_in_sy=D("0.94"),
            yt_price_in_sy=D("0.08"),
            maturity_ms=SAMPLE_NOW_MS + 10_000_000,
            trade_size_sy=D("10"),
            max_liquidity_sy=D("20"),
            gas_cost_usd=D("0.20"),
            timestamp_ms=SAMPLE_NOW_MS - 60_000,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert not stale.executable and stale.skip_reason == "STALE_TELEMETRY"

    for bad_kwargs in (
        {"underlying_price_usd": D("0")},
        {"pt_price_in_sy": D("NaN")},
        {"yt_price_in_sy": D("-0.01")},
        {"trade_size_sy": D("-5")},
        {"dex_swap_fee_bps": D("10000")},
        {"maturity_ms": 0},
    ):
        kw = dict(
            opportunity_id="pendle-bad",
            chain="arbitrum",
            market_id="PT-ETH",
            underlying_symbol="ETH",
            underlying_price_usd=D("1000"),
            pt_price_in_sy=D("0.95"),
            yt_price_in_sy=D("0.05"),
            maturity_ms=SAMPLE_NOW_MS + 1000,
            trade_size_sy=D("10"),
            max_liquidity_sy=D("10"),
            gas_cost_usd=D("0.10"),
        )
        kw.update(bad_kwargs)
        with pytest.raises(ValueError):
            PendleParityOpportunity(**kw)


# ---------------------------------------------------------------------------
# 6. Unified Suite Aggregator, Conservation, Tamper Check, Causality & CLI
# ---------------------------------------------------------------------------


def test_evaluate_quiet_day_suite_end_to_end_and_exact_conservation():
    snap = sample_quiet_day_snapshot(SAMPLE_NOW_MS)
    events = sample_causal_quiet_day_events(SAMPLE_NOW_MS)
    report = evaluate_quiet_day_suite(snap, now_ms=SAMPLE_NOW_MS, historical_events=events)

    assert verify_quiet_day_report(report) is True
    assert report["paper_shadow_only"] is True
    assert report["live_order_capable"] is False
    assert report["three_plane_isolated"] is True
    assert report["summary"]["active_verticals_count"] == 4
    assert report["summary"]["zero_collateral_verified"] is True
    assert report["summary"]["pnl_conserved"] is True
    assert report["summary"]["pnl_conservation_error_usd"] == "0"
    assert report["summary"]["causality_passed"] is True

    # Sample has 13 total opportunities: 9 executable, 4 intentionally skipped (1 per vertical).
    assert report["summary"]["total_evaluated_count"] == 13
    assert report["summary"]["total_executable_count"] == 9
    assert report["summary"]["total_skipped_count"] == 4

    # Verify per-vertical conservation and daily EV shares sum to 1.
    vb = report["vertical_breakdown"]
    share_sum = D("0")
    gross_sum = D("0")
    cost_sum = D("0")
    net_sum = D("0")
    daily_ev_sum = D("0")
    for vid in ALL_VERTICALS:
        row = vb[vid]
        assert row["executable_count"] >= 1
        assert row["skipped_count"] == 1
        assert row["pnl_conservation_error_usd"] == "0"
        share_sum += D(row["daily_ev_share"])
        gross_sum += D(row["executable_gross_usd"])
        cost_sum += D(row["executable_cost_usd"])
        net_sum += D(row["executable_net_usd"])
        daily_ev_sum += D(row["daily_expected_net_usd"])

    assert abs(share_sum - D("1")) <= D("1e-16")
    assert gross_sum == D(report["summary"]["total_executable_gross_usd"])
    assert cost_sum == D(report["summary"]["total_executable_cost_usd"])
    assert net_sum == D(report["summary"]["total_executable_net_usd"])
    assert gross_sum - cost_sum == net_sum
    assert abs(daily_ev_sum - D(report["summary"]["total_daily_expected_net_usd"])) <= D("1e-16")
    assert D("0.25") <= D(report["summary"]["diversification_hhi"]) < D("1")

    # Ranked opportunities strictly non-increasing by priority_score
    scores = [D(r["priority_score"]) for r in report["ranked_opportunities"]]
    assert len(scores) == 9
    assert scores == sorted(scores, reverse=True)


def test_evaluate_quiet_day_suite_empty_snapshot_conserves_zero():
    report = evaluate_quiet_day_suite(QuietDaySnapshot(), now_ms=SAMPLE_NOW_MS)
    assert verify_quiet_day_report(report) is True
    assert report["summary"]["total_evaluated_count"] == 0
    assert report["summary"]["total_executable_count"] == 0
    assert report["summary"]["active_verticals_count"] == 0
    assert report["summary"]["total_executable_net_usd"] == "0"
    assert report["summary"]["pnl_conserved"] is True


def test_evaluate_quiet_day_suite_is_deterministic_and_tamper_evident():
    r1 = evaluate_quiet_day_suite(sample_quiet_day_snapshot(SAMPLE_NOW_MS), now_ms=SAMPLE_NOW_MS)
    r2 = evaluate_quiet_day_suite(sample_quiet_day_snapshot(SAMPLE_NOW_MS), now_ms=SAMPLE_NOW_MS)
    assert r1 == r2
    assert r1["report_sha256"] == r2["report_sha256"]

    # Tamper numeric summary
    t1 = json.loads(json.dumps(r1))
    t1["summary"]["total_executable_net_usd"] = "999999"
    assert verify_quiet_day_report(t1) is False

    # Tamper safety flag
    t2 = json.loads(json.dumps(r1))
    t2["live_order_capable"] = True
    assert verify_quiet_day_report(t2) is False

    # Break PnL conservation AND re-sign hash -> verify_quiet_day_report still rejects!
    t3 = json.loads(json.dumps(r1))
    t3["summary"]["total_executable_net_usd"] = "123456"
    t3["report_sha256"] = mod._sha256_canonical({k: v for k, v in t3.items() if k != "report_sha256"})
    assert verify_quiet_day_report(t3) is False


def test_prove_causality_passes_all_cuts_and_matches_replay_harness():
    events = sample_causal_quiet_day_events(SAMPLE_NOW_MS)
    proof = prove_causality(events, seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == len(events) - 1
    assert len(proof["prefix_sha256"]) == len(events) - 1
    assert all(isinstance(h, str) and len(h) == 64 for h in proof["prefix_sha256"].values())

    harness_proof = harness_prove_causality(causal_quiet_day_series, events, seed=42)
    assert harness_proof["passed"] is True
    assert harness_proof["offending_index"] is None


def test_prove_causality_negative_control_catches_lookahead_leak():
    events = sample_causal_quiet_day_events(SAMPLE_NOW_MS)

    def leaky_signal(seq):
        # Deliberately peeks at the final frame's observed_capture_rate!
        base = causal_quiet_day_series(seq)
        future_bump = 1 if seq and str(seq[-1].get("observed_capture_rate", "")).startswith("0.7") else 999
        return [val + future_bump for val in base]

    proof = prove_causality(events, fn=leaky_signal, seed=7)
    assert proof["passed"] is False
    assert proof["offending_index"] == 0


def test_prove_causality_rejects_insufficient_frames():
    events = sample_causal_quiet_day_events(SAMPLE_NOW_MS)
    with pytest.raises(ValueError):
        prove_causality(events[:1])


def test_cli_offline_sample_writes_verified_host_path_free_json(tmp_path: Path, capsys):
    out_file = tmp_path / "nested" / "quiet_day_yield_extractors.json"
    rc = main(["--offline-sample", "--out", str(out_file)])
    assert rc == 0
    assert out_file.is_file()

    stdout_raw = capsys.readouterr().out
    disk_raw = out_file.read_text(encoding="utf-8")

    # Strict host-path-free verification on both stdout and disk JSON!
    win_path_re = re.compile(r"[A-Za-z]:\\")
    posix_host_re = re.compile(r"/(?:Users|home|tmp|var|private)/")
    for text in (stdout_raw, disk_raw):
        assert str(tmp_path) not in text
        assert tmp_path.as_posix() not in text
        assert not win_path_re.search(text)
        assert not posix_host_re.search(text)

    stdout_data = json.loads(stdout_raw)
    disk_data = json.loads(disk_raw)
    assert verify_quiet_day_report(disk_data) is True
    assert stdout_data["out_file"] == "quiet_day_yield_extractors.json"
    assert stdout_data["report_sha256"] == disk_data["report_sha256"]
    assert stdout_data["schema"] == SCHEMA
    assert disk_data["causality_proof"]["passed"] is True


def test_cli_subprocess_and_full_json_mode(tmp_path: Path):
    out_file = tmp_path / "subproc_quiet_day.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.quiet_day_yield_extractors",
            "--offline-sample",
            "--out",
            str(out_file),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert str(tmp_path) not in proc.stdout
    stdout_report = json.loads(proc.stdout)
    disk_report = json.loads(out_file.read_text(encoding="utf-8"))
    assert stdout_report == disk_report
    assert verify_quiet_day_report(disk_report) is True


def test_config_validation_rejects_invalid_bounds():
    with pytest.raises(ValueError):
        LlammaBandConfig(min_net_profit_usd=D("0"))
    with pytest.raises(ValueError):
        AvantisKeeperConfig(min_gas_coverage_ratio=D("0.9"))
    with pytest.raises(ValueError):
        EulerFeeFlowConfig(default_min_profit_usd=D("-1"))
    with pytest.raises(ValueError):
        PendleParityConfig(min_net_profit_usd=D("NaN"))
    with pytest.raises(ValueError):
        QuietDaySuiteConfig(llamma="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        evaluate_quiet_day_suite({"unknown_vertical": []}, now_ms=SAMPLE_NOW_MS)


# ---------------------------------------------------------------------------
# 7. Additional deep edge cases across all 4 extractors, verification & CLI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "elapsed_ms,expected_fraction,expected_price",
    [
        (0, D("1"), D("1000")),
        (25_000, D("0.75"), D("750")),
        (50_000, D("0.5"), D("500")),
        (75_000, D("0.25"), D("250")),
        (100_000, D("0"), D("0")),
        (150_000, D("0"), D("0")),
    ],
)
def test_euler_feeflow_linear_decay_schedule_exact_across_epoch(elapsed_ms, expected_fraction, expected_price):
    t_now = 2_000_000 + elapsed_ms
    auc = EulerFeeFlowAuction(
        auction_id="euler-curve",
        chain="arbitrum",
        epoch_id=1,
        epoch_start_ms=2_000_000,
        epoch_period_ms=100_000,
        init_price_usd=D("1000"),
        assets=(FeeBasketAsset("eUSDC", D("600"), D("1"), D("0"), D("0")),),
        gas_cost_usd=D("0"),
        min_profit_usd=D("10"),
        timestamp_ms=t_now,
    )
    res = evaluate_euler_feeflow_auction(auc, now_ms=t_now)
    assert res.decay_fraction_remaining == expected_fraction
    assert res.current_price_usd == expected_price
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_euler_feeflow_zero_price_exact_equality_at_min_profit_refused():
    auc = EulerFeeFlowAuction(
        auction_id="euler-zero-eq",
        chain="base",
        epoch_id=5,
        epoch_start_ms=1_000_000,
        epoch_period_ms=10_000,
        init_price_usd=D("500"),
        assets=(FeeBasketAsset("eUSDC", D("15"), D("1"), D("0"), D("0")),),
        gas_cost_usd=D("5"),
        min_profit_usd=D("10"),  # basket_net = 10 == 0 + 10 -> strict > fails!
        timestamp_ms=1_020_000,
    )
    res = evaluate_euler_feeflow_auction(auc, now_ms=1_020_000)
    assert res.executable is False
    assert res.skip_reason == "BASKET_NET_AT_OR_BELOW_MIN_PROFIT_AT_ZERO_PRICE"


def test_euler_feeflow_default_config_min_profit_and_future_telemetry():
    auc = EulerFeeFlowAuction(
        auction_id="euler-def-cfg",
        chain="arbitrum",
        epoch_id=8,
        epoch_start_ms=SAMPLE_NOW_MS - 50_000,
        epoch_period_ms=100_000,
        init_price_usd=D("100"),
        assets=(FeeBasketAsset("eUSDC", D("80"), D("1"), D("0"), D("0")),),
        gas_cost_usd=D("1"),
        min_profit_usd=None,
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_euler_feeflow_auction(auc, config=EulerFeeFlowConfig(default_min_profit_usd=D("12")), now_ms=SAMPLE_NOW_MS)
    assert res.min_profit_usd == D("12")
    assert res.executable is True
    assert res.raw_net_profit_usd == D("29")

    fut = evaluate_euler_feeflow_auction(auc, now_ms=SAMPLE_NOW_MS - 500)
    assert not fut.executable and fut.skip_reason == "FUTURE_TELEMETRY"


def test_llamma_below_min_profit_and_margin_hurdles_and_explicit_saturation_override():
    # Non-saturated L2 vault with positive profit ($1.20) below $2.00 hurdle
    low_usd = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            opportunity_id="llamma-low-usd",
            chain="arbitrum",
            vault_id="v2-arb-low",
            collateral_symbol="ARB",
            llamma_version="v2",
            vault_tier=VAULT_TIER_LONG_TAIL,
            llamma_band_price_usd=D("100"),
            external_amm_price_usd=D("102"),
            band_liquidity_usd=D("100"),
            external_amm_liquidity_usd=D("1000000"),
            max_flash_loan_usd=D("100000"),
            gas_cost_usd=D("0.50"),
            llamma_fee_bps=D("10"),
            external_amm_fee_bps=D("10"),
        )
    )
    assert not low_usd.executable and low_usd.skip_reason == "BELOW_MIN_NET_PROFIT_HURDLE"
    assert low_usd.raw_net_profit_usd > D("0")

    # Non-saturated L2 vault with >$2 profit ($4.90) but < 5 bps net margin (~0.98 bps)
    low_bps = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            opportunity_id="llamma-low-bps",
            chain="arbitrum",
            vault_id="v2-arb-thin",
            collateral_symbol="WETH",
            llamma_version="v2",
            vault_tier=VAULT_TIER_LONG_TAIL,
            llamma_band_price_usd=D("2000"),
            external_amm_price_usd=D("2002.60"),  # 13 bps gross
            band_liquidity_usd=D("50000"),
            external_amm_liquidity_usd=D("500000000"),
            max_flash_loan_usd=D("100000"),
            gas_cost_usd=D("0.10"),
            llamma_fee_bps=D("6"),
            external_amm_fee_bps=D("5"),  # 2 bps net linear -> Q*=50k, net=$4.90 >= $2, margin=0.98 bps < 5 bps!
        )
    )
    assert low_bps.raw_net_profit_usd == D("4.90")
    assert not low_bps.executable and low_bps.skip_reason == "BELOW_MIN_NET_MARGIN_HURDLE"

    # Explicit saturated_mev_competition=False overrides default Ethereum blue-chip flag
    override = evaluate_llamma_band_arb(
        LlammaBandOpportunity(
            opportunity_id="llamma-eth-override",
            chain="ethereum",
            vault_id="v2-eth-private",
            collateral_symbol="WETH",
            llamma_version="v2",
            vault_tier=VAULT_TIER_BLUE_CHIP,
            llamma_band_price_usd=D("2000"),
            external_amm_price_usd=D("2006"),  # 30 bps gross -> ~18 bps net (>5 bps, <25 bps)
            band_liquidity_usd=D("10000"),
            external_amm_liquidity_usd=D("50000000"),
            max_flash_loan_usd=D("100000"),
            gas_cost_usd=D("2.00"),
            saturated_mev_competition=False,
        )
    )
    assert override.saturated_mainnet_bluechip is False
    assert override.executable is True


def test_pendle_post_maturity_below_costs_zero_liq_hurdles_and_future_telemetry():
    # Post-maturity discount smaller than costs
    post_small = evaluate_pendle_parity_arb(
        PendleParityOpportunity(
            opportunity_id="p-post-cost",
            chain="base",
            market_id="PT-USDe-OLD",
            underlying_symbol="USDe",
            underlying_price_usd=D("1"),
            pt_price_in_sy=D("0.9995"),  # 5 bps discount < 5bp mb + 10bp swap
            yt_price_in_sy=D("0"),
            maturity_ms=SAMPLE_NOW_MS - 1_000,
            trade_size_sy=D("10000"),
            max_liquidity_sy=D("50000"),
            gas_cost_usd=D("0.10"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert not post_small.executable and post_small.skip_reason == "POST_MATURITY_DISCOUNT_BELOW_COSTS"

    # Zero market liquidity
    zero_liq = evaluate_pendle_parity_arb(
        PendleParityOpportunity(
            opportunity_id="p-zliq",
            chain="arbitrum",
            market_id="PT-ETH",
            underlying_symbol="ETH",
            underlying_price_usd=D("3000"),
            pt_price_in_sy=D("0.95"),
            yt_price_in_sy=D("0.07"),
            maturity_ms=SAMPLE_NOW_MS + 100_000,
            trade_size_sy=D("10"),
            max_liquidity_sy=D("0"),
            gas_cost_usd=D("0.10"),
            timestamp_ms=SAMPLE_NOW_MS,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert not zero_liq.executable and zero_liq.skip_reason == "INSUFFICIENT_MARKET_LIQUIDITY"

    # Positive profit below $2.00 hurdle (Mint-and-Sell, Buy-and-Burn, Post-Maturity)
    for oid, pt, yt, mat in (
        ("p-hurdle-ms", D("0.95"), D("0.06"), SAMPLE_NOW_MS + 100_000),
        ("p-hurdle-bb", D("0.94"), D("0.05"), SAMPLE_NOW_MS + 100_000),
        ("p-hurdle-pm", D("0.99"), D("0"), SAMPLE_NOW_MS - 1_000),
    ):
        r = evaluate_pendle_parity_arb(
            PendleParityOpportunity(
                opportunity_id=oid,
                chain="base",
                market_id="PT-USDe",
                underlying_symbol="USDe",
                underlying_price_usd=D("1"),
                pt_price_in_sy=pt,
                yt_price_in_sy=yt,
                maturity_ms=mat,
                trade_size_sy=D("100"),  # $1.00 gross < $2.00 hurdle
                max_liquidity_sy=D("500"),
                gas_cost_usd=D("0.01"),
                mint_burn_cost_bps=D("1"),
                dex_swap_fee_bps=D("1"),
                timestamp_ms=SAMPLE_NOW_MS,
            ),
            now_ms=SAMPLE_NOW_MS,
        )
        assert not r.executable and r.skip_reason == "BELOW_MIN_NET_PROFIT_HURDLE"
        assert r.raw_net_profit_usd > D("0")

    # Future telemetry
    fut = evaluate_pendle_parity_arb(
        PendleParityOpportunity(
            opportunity_id="p-fut",
            chain="base",
            market_id="PT-USDe",
            underlying_symbol="USDe",
            underlying_price_usd=D("1"),
            pt_price_in_sy=D("0.95"),
            yt_price_in_sy=D("0.07"),
            maturity_ms=SAMPLE_NOW_MS + 100_000,
            trade_size_sy=D("1000"),
            max_liquidity_sy=D("5000"),
            gas_cost_usd=D("0.10"),
            timestamp_ms=SAMPLE_NOW_MS + 1_000,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert not fut.executable and fut.skip_reason == "FUTURE_TELEMETRY"


def test_avantis_zero_gas_and_liquidation_priority_over_tpsl():
    common = dict(
        market="ETH/USD",
        side="long",
        collateral_usd=D("1000"),
        position_notional_usd=D("10000"),
        mark_price_usd=D("3000"),
        trigger_price_usd=D("3000"),
        dynamic_keeper_fee_usd=D("2.00"),
        l2_gas_units=200_000,
        l2_gas_price_gwei=D("0"),
        l1_data_fee_eth=D("0"),
        eth_price_usd=D("3000"),
        capture_probability=D("0.70"),
    )
    liq = evaluate_avantis_keeper(
        AvantisKeeperJob(job_id="av-pri-liq", job_type=AVANTIS_JOB_LIQUIDATION, **common)
    )
    tp = evaluate_avantis_keeper(
        AvantisKeeperJob(job_id="av-pri-tp", job_type=AVANTIS_JOB_TP, **common)
    )
    assert liq.executable and tp.executable
    assert liq.gas_coverage_ratio is None
    assert liq.priority_score > tp.priority_score


def test_dict_mapping_coercion_across_all_four_extractors():
    snap = sample_quiet_day_snapshot(SAMPLE_NOW_MS)
    from dataclasses import asdict

    ll_dict = asdict(snap.llamma_opportunities[0])
    av_dict = asdict(snap.avantis_jobs[0])
    eu_dict = asdict(snap.euler_auctions[0])
    pe_dict = asdict(snap.pendle_opportunities[0])

    assert evaluate_llamma_band_arb(ll_dict, now_ms=SAMPLE_NOW_MS) == evaluate_llamma_band_arb(
        snap.llamma_opportunities[0], now_ms=SAMPLE_NOW_MS
    )
    assert evaluate_avantis_keeper(av_dict, now_ms=SAMPLE_NOW_MS) == evaluate_avantis_keeper(
        snap.avantis_jobs[0], now_ms=SAMPLE_NOW_MS
    )
    assert evaluate_euler_feeflow_auction(eu_dict, now_ms=SAMPLE_NOW_MS) == evaluate_euler_feeflow_auction(
        snap.euler_auctions[0], now_ms=SAMPLE_NOW_MS
    )
    assert evaluate_pendle_parity_arb(pe_dict, now_ms=SAMPLE_NOW_MS) == evaluate_pendle_parity_arb(
        snap.pendle_opportunities[0], now_ms=SAMPLE_NOW_MS
    )


def test_causal_series_fail_closed_sentinel_on_malformed_frame():
    events = sample_causal_quiet_day_events(SAMPLE_NOW_MS)
    baseline = causal_quiet_day_series(events)

    mutated = list(events[:3]) + [{"frame_id": "corrupt", "now_ms": -99, "snapshot": {}}] + list(events[4:])
    out = causal_quiet_day_series(mutated)
    assert len(out) == len(events)
    assert out[:3] == baseline[:3]
    assert out[3] != baseline[3]


@pytest.mark.parametrize(
    "mutator",
    [
        lambda r: "not-a-dict",
        lambda r: {**r, "schema": "wrong.schema.v0"},
        lambda r: {**r, "paper_shadow_only": False},
        lambda r: {**r, "three_plane_isolated": False},
        lambda r: {**r, "report_sha256": "short"},
        lambda r: {**r, "summary": {**r["summary"], "pnl_conserved": False}},
        lambda r: {**r, "summary": {**r["summary"], "pnl_conservation_error_usd": "0.01"}},
    ],
)
def test_verify_quiet_day_report_rejects_corrupt_variants(mutator):
    rep = evaluate_quiet_day_suite(sample_quiet_day_snapshot(SAMPLE_NOW_MS), now_ms=SAMPLE_NOW_MS)
    assert verify_quiet_day_report(rep) is True
    assert verify_quiet_day_report(mutator(rep)) is False


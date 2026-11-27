"""Comprehensive test suite for apex/oracle_lag_and_rebase_arb_engine.py (Wave 15-C, Lane A)."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

import pytest

import apex.oracle_lag_and_rebase_arb_engine as mod
from apex.oracle_lag_and_rebase_arb_engine import (
    ACTION_EXECUTE,
    ACTION_SKIP,
    ALL_VERTICALS,
    COMPOUND_V3_SUPPORTED_CHAINS,
    ERC4626_DIR_BUY_POOL_REDEEM,
    ERC4626_DIR_DEPOSIT_SELL_POOL,
    ERC4626_DIR_FLAT,
    EXECUTION_MODE,
    LIVE_ORDER_CAPABLE,
    LST_DIR_AUTO,
    LST_DIR_FLAT,
    LST_DIR_INSTANT_MINT,
    LST_DIR_INSTANT_REDEEM,
    PAPER_SHADOW_ONLY,
    PT_CLIFF_CURRENTLY_LIQUIDATABLE,
    PT_CLIFF_HEALTHY,
    PT_CLIFF_PRE_LIQUIDATION,
    PT_ORACLE_MODE_LINEAR_DISCOUNT,
    PT_ORACLE_MODE_TWAP,
    SAMPLE_NOW_MS,
    SCHEMA,
    SUBSTRATEGY_CDP_REDEMPTION,
    SUBSTRATEGY_COMPOUND_V3,
    THREE_PLANE_ISOLATED,
    VERTICAL_ERC4626_REBASE,
    VERTICAL_LST_BUFFER,
    VERTICAL_PEG_AND_COMPOUND,
    VERTICAL_PT_ORACLE_LAG,
    CdpRedemptionOpportunity,
    CompoundV3AbsorptionOpportunity,
    Erc4626RebaseConfig,
    Erc4626RebaseOpportunity,
    LstBufferConfig,
    LstBufferOpportunity,
    PegAndCompoundConfig,
    PtOracleLagConfig,
    PtOracleLagPosition,
    RedeemableTrove,
    StateTransitionSnapshot,
    StateTransitionSuiteConfig,
    ThreePlaneIsolationError,
    causal_state_transition_series,
    evaluate_cdp_redemption_loop,
    evaluate_compound_v3_absorption,
    evaluate_erc4626_rebase_arb,
    evaluate_lst_buffer_arb,
    evaluate_peg_and_compound_absorption,
    evaluate_pt_oracle_lag_position,
    evaluate_pt_oracle_lag_queue,
    evaluate_state_transition_suite,
    main,
    pool_rate_from_sqrt_price_x96,
    prove_causality,
    redact_sensitive_str,
    sample_causal_state_transition_events,
    sample_state_transition_snapshot,
    sqrt_price_x96_from_rate,
    verify_state_transition_report,
)
from apex.replay_harness import prove_causality as harness_prove_causality

D = Decimal


# ---------------------------------------------------------------------------
# 1. Lane A purity, zero-live / zero-network / zero-key & redaction
# ---------------------------------------------------------------------------


def test_module_paper_shadow_constants():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert SCHEMA == "apex.oracle_lag_and_rebase_arb_engine.v1"
    assert ALL_VERTICALS == (
        VERTICAL_ERC4626_REBASE,
        VERTICAL_PT_ORACLE_LAG,
        VERTICAL_LST_BUFFER,
        VERTICAL_PEG_AND_COMPOUND,
    )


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


def test_redact_sensitive_str_scrubs_addresses_hashes_urls_and_host_paths():
    addr = "0x" + "ab" * 20
    txh = "0x" + "ef" * 32
    raw = (
        f"pool={addr} hash={txh} rpc=https://base.alchemy.com/v2/secret_token_999999 "
        r"win=C:\Users\Trader\apex\state.json posix=/home/trader/work/out.json"
    )
    out = redact_sensitive_str(raw)
    assert addr not in out
    assert txh not in out
    assert "secret_token_999999" not in out
    assert r"C:\Users\Trader" not in out
    assert "/home/trader" not in out
    assert "[redacted]-" in out
    assert "[redacted64]-" in out
    assert "https://base.alchemy.com/***" in out
    assert "[host-path-redacted]" in out


@pytest.mark.parametrize(
    "bad_key",
    ["private_key", "api_key", "mnemonic", "customer_id", "customer_wallet", "solverKey", "secret", "wallet_key"],
)
def test_three_plane_isolation_rejects_forbidden_keys(bad_key):
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_state_transition_suite({"erc4626_opportunities": [], bad_key: "blocked"}, now_ms=SAMPLE_NOW_MS)

    with pytest.raises(ThreePlaneIsolationError):
        evaluate_erc4626_rebase_arb({"opportunity_id": "x", bad_key: "blocked"})

    with pytest.raises(ThreePlaneIsolationError):
        evaluate_lst_buffer_arb({"opportunity_id": "x", bad_key: "blocked"})

    with pytest.raises(ThreePlaneIsolationError):
        evaluate_peg_and_compound_absorption({"opportunity_id": "x", bad_key: "blocked"})


# ---------------------------------------------------------------------------
# 2. Vertical 1: ERC-4626 Rebase & Yield-Drip Single-Block Jump Arb
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rate", "dec0", "dec1", "is_t0"),
    [
        (D("1.1842"), 18, 18, True),
        (D("1.0625"), 18, 18, False),
        (D("1.091234"), 18, 6, True),
        (D("1.091234"), 6, 18, False),
    ],
)
def test_sqrt_price_x96_round_trip_precision(rate, dec0, dec1, is_t0):
    sp = sqrt_price_x96_from_rate(rate, token0_decimals=dec0, token1_decimals=dec1, vault_is_token0=is_t0)
    assert isinstance(sp, int) and sp > 0
    decoded = pool_rate_from_sqrt_price_x96(sp, token0_decimals=dec0, token1_decimals=dec1, vault_is_token0=is_t0)
    rel_err = abs(decoded - rate) / rate
    assert rel_err < D("1e-22")


def test_erc4626_rebase_exact_analytical_optimum_and_conservation():
    # Exact analytical construction:
    # pool_rate = 1.0000 (exact Q96: sqrtPriceX96 = 2^96 -> pool_rate == 1 exactly!)
    # new_rate  = 1.0100 (+100 bps step jump) -> g = 0.01 (100 bps)
    # fees: flash=0, dex=10 bps, vault=0 -> f = 0.001 (10 bps) -> e = 0.009 (90 bps)
    # D_dex = 10_000_000, k_imp = 1 -> Q_unc* = 0.009 * 10_000_000 / 2 = 45_000 exact!
    # gross = 45_000 * 0.01 = 450
    # dex_fee = 45_000 * 0.001 = 45
    # impact = 45_000^2 / 10_000_000 = 202.5
    # gas = 2.5 -> total_cost = 250.0 -> raw_net = 200.0 exact!
    opp = Erc4626RebaseOpportunity(
        opportunity_id="erc-exact-opt",
        chain="base",
        vault_protocol="sky_susds",
        vault_symbol="sUSDS",
        asset_symbol="USDS",
        asset_price_usd=D("1.00"),
        prev_convert_to_assets_1e18=1_000_000_000_000_000_000,
        new_convert_to_assets_1e18=1_010_000_000_000_000_000,
        pool_sqrt_price_x96=1 << 96,
        dex_pool_liquidity_usd=D("10000000"),
        vault_instant_capacity_usd=D("200000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("2.50"),
        blocks_since_rebase=0,
        flash_loan_source="morpho_zero_bp",
        flash_loan_fee_bps=D("0"),
        dex_fee_bps=D("10"),
        vault_fee_bps=D("0"),
        capture_probability=D("0.80"),
        expected_daily_triggers=D("2"),
    )
    res = evaluate_erc4626_rebase_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.action == ACTION_EXECUTE
    assert res.direction == ERC4626_DIR_BUY_POOL_REDEEM
    assert res.zero_collateral_required is True
    assert res.rebase_step_bps == D("100")
    assert res.gross_spread_bps == D("100")
    assert res.net_linear_edge_bps == D("90")
    assert res.unconstrained_optimal_size_usd == D("45000")
    assert res.optimal_flash_loan_usd == D("45000")
    assert res.gross_profit_usd == D("450")
    assert res.dex_fee_usd == D("45")
    assert res.price_impact_usd == D("202.5")
    assert res.gas_cost_usd == D("2.5")
    assert res.total_cost_usd == D("250")
    assert res.raw_net_profit_usd == D("200")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd
    assert res.expected_net_profit_usd == D("160")
    assert res.daily_expected_net_usd == D("320")


def test_erc4626_downward_rebase_or_overbid_pool_direction():
    # Pool at 1.0100 (overpriced) while vault dropped to 1.0000 -> deposit into vault & sell pool!
    opp = Erc4626RebaseOpportunity(
        opportunity_id="erc-down-rebase",
        chain="ethereum",
        vault_protocol="lido_wsteth",
        vault_symbol="wstETH",
        asset_symbol="WETH",
        asset_price_usd=D("3200"),
        prev_convert_to_assets_1e18=1_010_000_000_000_000_000,
        new_convert_to_assets_1e18=1_000_000_000_000_000_000,
        pool_sqrt_price_x96=sqrt_price_x96_from_rate(D("1.0100")),
        dex_pool_liquidity_usd=D("50000000"),
        vault_instant_capacity_usd=D("500000"),
        max_flash_loan_usd=D("1000000"),
        gas_cost_usd=D("10"),
        dex_fee_bps=D("5"),
        blocks_since_rebase=1,
    )
    res = evaluate_erc4626_rebase_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.direction == ERC4626_DIR_DEPOSIT_SELL_POOL
    assert res.rebase_step_bps < D("0")
    assert res.gross_spread_bps > D("99")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_erc4626_no_arb_inside_fee_band_and_flat_rate():
    # +4 bps jump with 5 bps DEX fee -> strictly inside no-arb fee band!
    inside = Erc4626RebaseOpportunity(
        opportunity_id="erc-in-band",
        chain="arbitrum",
        vault_protocol="aave_sgho",
        vault_symbol="sGHO",
        asset_symbol="GHO",
        asset_price_usd=D("1"),
        prev_convert_to_assets_1e18=1_000_000_000_000_000_000,
        new_convert_to_assets_1e18=1_000_400_000_000_000_000,  # +4 bps
        pool_sqrt_price_x96=1 << 96,
        dex_pool_liquidity_usd=D("20000000"),
        vault_instant_capacity_usd=D("200000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("0.10"),
        dex_fee_bps=D("5"),
    )
    r_in = evaluate_erc4626_rebase_arb(inside, now_ms=SAMPLE_NOW_MS)
    assert r_in.executable is False
    assert r_in.action == ACTION_SKIP
    assert r_in.skip_reason == "INSIDE_NO_ARB_FEE_BAND"
    assert r_in.optimal_flash_loan_usd == D("0")
    assert r_in.executable_net_profit_usd == D("0")

    # Exact flat rate: new == pool == 1.0
    flat = Erc4626RebaseOpportunity(
        opportunity_id="erc-flat",
        chain="base",
        vault_protocol="sky_susds",
        vault_symbol="sUSDS",
        asset_symbol="USDS",
        asset_price_usd=D("1"),
        prev_convert_to_assets_1e18=1_000_000_000_000_000_000,
        new_convert_to_assets_1e18=1_000_000_000_000_000_000,
        pool_sqrt_price_x96=1 << 96,
        dex_pool_liquidity_usd=D("10000000"),
        vault_instant_capacity_usd=D("100000"),
        max_flash_loan_usd=D("100000"),
        gas_cost_usd=D("0.10"),
    )
    r_flat = evaluate_erc4626_rebase_arb(flat, now_ms=SAMPLE_NOW_MS)
    assert r_flat.executable is False
    assert r_flat.direction == ERC4626_DIR_FLAT
    assert r_flat.skip_reason == "NO_RATE_DISLOCATION"


def test_erc4626_repricing_window_blocks_and_priority_decay():
    base_kw = dict(
        chain="hyperevm",
        vault_protocol="kinetiq_khype",
        vault_symbol="kHYPE",
        asset_symbol="WHYPE",
        asset_price_usd=D("28"),
        prev_convert_to_assets_1e18=1_000_000_000_000_000_000,
        new_convert_to_assets_1e18=1_005_000_000_000_000_000,  # +50 bps
        pool_sqrt_price_x96=1 << 96,
        dex_pool_liquidity_usd=D("15000000"),
        vault_instant_capacity_usd=D("250000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("0.05"),
        dex_fee_bps=D("5"),
        repricing_window_blocks=5,
    )
    r0 = evaluate_erc4626_rebase_arb(Erc4626RebaseOpportunity(opportunity_id="b0", blocks_since_rebase=0, **base_kw))
    r3 = evaluate_erc4626_rebase_arb(Erc4626RebaseOpportunity(opportunity_id="b3", blocks_since_rebase=3, **base_kw))
    r5 = evaluate_erc4626_rebase_arb(Erc4626RebaseOpportunity(opportunity_id="b5", blocks_since_rebase=5, **base_kw))
    r6 = evaluate_erc4626_rebase_arb(Erc4626RebaseOpportunity(opportunity_id="b6", blocks_since_rebase=6, **base_kw))
    assert r0.executable and r3.executable and r5.executable
    assert r0.priority_score > r3.priority_score > r5.priority_score > D("0")
    assert r6.executable is False
    assert r6.skip_reason == "REPRICING_WINDOW_EXPIRED"


def test_erc4626_capacity_clamping_zero_caps_and_hurdles():
    base_kw = dict(
        chain="base",
        vault_protocol="sky_susds",
        vault_symbol="sUSDS",
        asset_symbol="USDS",
        asset_price_usd=D("1"),
        prev_convert_to_assets_1e18=1_000_000_000_000_000_000,
        new_convert_to_assets_1e18=1_005_000_000_000_000_000,
        pool_sqrt_price_x96=1 << 96,
        dex_pool_liquidity_usd=D("50000000"),
        dex_fee_bps=D("5"),
        gas_cost_usd=D("0.10"),
    )
    # Vault capacity clamps size below Q_unc
    clamped = evaluate_erc4626_rebase_arb(
        Erc4626RebaseOpportunity(
            opportunity_id="erc-clamp",
            vault_instant_capacity_usd=D("10000"),
            max_flash_loan_usd=D("500000"),
            **base_kw,
        )
    )
    assert clamped.executable and clamped.optimal_flash_loan_usd == D("10000")
    assert clamped.unconstrained_optimal_size_usd > D("10000")

    # Zero vault capacity -> fail closed
    z_vault = evaluate_erc4626_rebase_arb(
        Erc4626RebaseOpportunity(
            opportunity_id="erc-zv",
            vault_instant_capacity_usd=D("0"),
            max_flash_loan_usd=D("500000"),
            **base_kw,
        )
    )
    assert not z_vault.executable and z_vault.skip_reason == "ZERO_VAULT_CAPACITY"

    # Zero flash loan capacity -> fail closed
    z_fl = evaluate_erc4626_rebase_arb(
        Erc4626RebaseOpportunity(
            opportunity_id="erc-zfl",
            vault_instant_capacity_usd=D("10000"),
            max_flash_loan_usd=D("0"),
            **base_kw,
        )
    )
    assert not z_fl.executable and z_fl.skip_reason == "ZERO_FLASH_LOAN_CAPACITY"

    # High gas -> NON_POSITIVE_NET_PROFIT
    hi_gas = evaluate_erc4626_rebase_arb(
        Erc4626RebaseOpportunity(
            opportunity_id="erc-gas",
            vault_instant_capacity_usd=D("1000"),
            max_flash_loan_usd=D("1000"),
            **{**base_kw, "gas_cost_usd": D("50")},
        )
    )
    assert not hi_gas.executable and hi_gas.skip_reason == "NON_POSITIVE_NET_PROFIT"

    # Small profit below hurdle -> BELOW_MIN_NET_PROFIT_HURDLE
    low_usd = evaluate_erc4626_rebase_arb(
        Erc4626RebaseOpportunity(
            opportunity_id="erc-low",
            vault_instant_capacity_usd=D("300"),
            max_flash_loan_usd=D("300"),
            **base_kw,
        )
    )
    assert not low_usd.executable and low_usd.skip_reason == "BELOW_MIN_NET_PROFIT_HURDLE"


def test_erc4626_margin_hurdle_and_stale_future_telemetry():
    # Edge just barely above fees so net > $2 but net_margin < 1.0 bps
    thin = Erc4626RebaseOpportunity(
        opportunity_id="erc-thin",
        chain="base",
        vault_protocol="sky_susds",
        vault_symbol="sUSDS",
        asset_symbol="USDS",
        asset_price_usd=D("1"),
        prev_convert_to_assets_1e18=1_000_000_000_000_000_000,
        new_convert_to_assets_1e18=1_000_250_000_000_000_000,  # +2.5 bps
        pool_sqrt_price_x96=1 << 96,
        dex_pool_liquidity_usd=D("5000000000"),
        vault_instant_capacity_usd=D("50000"),
        max_flash_loan_usd=D("50000"),
        gas_cost_usd=D("0.10"),
        dex_fee_bps=D("1.8"),  # net linear = 0.7 bps -> net ~ $3.40, margin ~ 0.68 bps < 1.0 bps!
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_thin = evaluate_erc4626_rebase_arb(thin, now_ms=SAMPLE_NOW_MS)
    assert r_thin.raw_net_profit_usd > D("2.00")
    assert not r_thin.executable and r_thin.skip_reason == "BELOW_MIN_NET_MARGIN_HURDLE"

    stale = evaluate_erc4626_rebase_arb(thin, now_ms=SAMPLE_NOW_MS + 60_000)
    assert not stale.executable and stale.skip_reason == "STALE_TELEMETRY"

    future = evaluate_erc4626_rebase_arb(thin, now_ms=SAMPLE_NOW_MS - 500)
    assert not future.executable and future.skip_reason == "FUTURE_TELEMETRY"


# ---------------------------------------------------------------------------
# 3. Vertical 2: Pendle PT Linear-Discount / TWAP Oracle-Lag Pre-Liq Queue
# ---------------------------------------------------------------------------


def test_pt_twap_pre_liquidation_cliff_exact_lead_time_and_pnl():
    # Exact analytical test:
    # tau = 1.0 year exact (maturity_ms = now + 365 * 86_400_000)
    # spot_implied_apy = 0.25 -> spot_pt_price = 1 / 1.25 = 0.80 EXACT!
    # current_oracle_pt_price = 0.90 EXACT!
    # collateral_pt = 1000, underlying_price = 100, lltv = 0.80 -> denom = 80_000
    # debt_usd = 68_000 -> liquidation_trigger_pt_price = 68_000 / 80_000 = 0.85 EXACT!
    # current_hf = 0.90 / 0.85 > 1 (healthy now), spot_hf = 0.80 / 0.85 < 1 (cliff!)
    # twap_window = 1800s -> raw_cross = 1800 * (0.90 - 0.85) / (0.90 - 0.80) = 900.0s EXACT!
    # At cliff tick (900s), exec_oracle_px = 0.85 exact!
    # liq_bonus = 10% (1000 bps): unwind_gross / repay = 1.10 * (0.80 / 0.85) = 88/85 > 1!
    pos = PtOracleLagPosition(
        position_id="pt-exact-twap",
        chain="arbitrum",
        lending_protocol="morpho_blue",
        market_id="PT-eETH-EXACT",
        pt_symbol="PT-eETH",
        underlying_symbol="WETH",
        underlying_price_usd=D("100"),
        collateral_pt_amount=D("1000"),
        debt_usd=D("68000"),
        lltv=D("0.80"),
        liquidation_bonus_bps=D("1000"),
        spot_implied_apy=D("0.25"),
        maturity_ms=SAMPLE_NOW_MS + 365 * 86_400_000,
        oracle_mode=PT_ORACLE_MODE_TWAP,
        current_oracle_pt_price_in_underlying=D("0.90"),
        twap_window_seconds=1_800,
        oracle_tick_interval_seconds=0,
        seconds_until_next_tick=0,
        pt_amm_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("200000"),
        gas_cost_usd=D("0.50"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_pt_oracle_lag_position(pos, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.cliff_state == PT_CLIFF_PRE_LIQUIDATION
    assert res.time_to_maturity_years == D("1")
    assert res.spot_pt_price_in_underlying == D("0.8")
    assert res.liquidation_trigger_pt_price_in_underlying == D("0.85")
    assert res.lead_time_seconds == D("900")
    assert res.execution_oracle_pt_price_in_underlying == D("0.85")
    assert res.current_health_factor > D("1")
    assert res.spot_health_factor < D("1")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd
    assert res.raw_net_profit_usd > D("0")


def test_pt_twap_discrete_tick_snapping():
    # Continuous crossing is 900s, next tick in 100s, tick interval 300s -> ticks at 100, 400, 700, 1000 -> snaps to 1000s!
    pos = PtOracleLagPosition(
        position_id="pt-discrete-tick",
        chain="arbitrum",
        lending_protocol="morpho_blue",
        market_id="PT-eETH-TICK",
        pt_symbol="PT-eETH",
        underlying_symbol="WETH",
        underlying_price_usd=D("100"),
        collateral_pt_amount=D("1000"),
        debt_usd=D("68000"),
        lltv=D("0.80"),
        liquidation_bonus_bps=D("1000"),
        spot_implied_apy=D("0.25"),
        maturity_ms=SAMPLE_NOW_MS + 365 * 86_400_000,
        oracle_mode=PT_ORACLE_MODE_TWAP,
        current_oracle_pt_price_in_underlying=D("0.90"),
        twap_window_seconds=1_800,
        oracle_tick_interval_seconds=300,
        seconds_until_next_tick=100,
        pt_amm_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("200000"),
        gas_cost_usd=D("0.50"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_pt_oracle_lag_position(pos, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.lead_time_seconds == D("1000")
    assert res.execution_oracle_pt_price_in_underlying < D("0.85")


def test_pt_linear_discount_oracle_cliff_and_projected_healthy_skip():
    # tau = 0.5 yr, oracle_base_discount_rate = 0.10 -> linear oracle price = 1 - 0.05 = 0.95 exact!
    # spot_implied_apy = 0.44 -> (1.44)^(-0.5) = 1 / 1.2 = 0.833333...
    base = dict(
        chain="hyperevm",
        lending_protocol="hyperlend",
        market_id="PT-kHYPE",
        pt_symbol="PT-kHYPE",
        underlying_symbol="WHYPE",
        underlying_price_usd=D("100"),
        collateral_pt_amount=D("1000"),
        debt_usd=D("72000"),  # trigger_px = 72000 / (1000*100*0.80) = 0.90
        lltv=D("0.80"),
        liquidation_bonus_bps=D("500"),
        spot_implied_apy=D("0.44"),
        maturity_ms=SAMPLE_NOW_MS + 365 * 43_200_000,  # exactly 0.5 year
        oracle_mode=PT_ORACLE_MODE_LINEAR_DISCOUNT,
        oracle_base_discount_rate=D("0.10"),
        seconds_until_next_tick=240,
        pt_amm_liquidity_usd=D("40000000"),
        max_flash_loan_usd=D("200000"),
        gas_cost_usd=D("0.10"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_cliff = evaluate_pt_oracle_lag_position(PtOracleLagPosition(position_id="pt-lin-cliff", **base), now_ms=SAMPLE_NOW_MS)
    assert r_cliff.executable is True
    assert r_cliff.cliff_state == PT_CLIFF_PRE_LIQUIDATION
    assert r_cliff.current_oracle_pt_price_in_underlying == D("0.95")
    assert r_cliff.lead_time_seconds == D("240")
    assert r_cliff.gross_profit_usd - r_cliff.total_cost_usd == r_cliff.raw_net_profit_usd

    # If projected next tick only drops oracle to 0.92 (> 0.90 trigger) -> still healthy!
    r_safe_tick = evaluate_pt_oracle_lag_position(
        PtOracleLagPosition(
            position_id="pt-lin-safe-tick",
            projected_oracle_pt_price_in_underlying=D("0.92"),
            **base,
        ),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_safe_tick.executable is False
    assert r_safe_tick.skip_reason == "PROJECTED_TICK_STILL_HEALTHY"


def test_pt_oracle_lag_queue_orders_imminent_cliffs_and_immediate_first():
    common = dict(
        chain="arbitrum",
        lending_protocol="morpho_blue",
        market_id="PT-sUSDe",
        pt_symbol="PT-sUSDe",
        underlying_symbol="USDe",
        underlying_price_usd=D("100"),
        collateral_pt_amount=D("1000"),
        lltv=D("0.80"),
        liquidation_bonus_bps=D("1500"),
        spot_implied_apy=D("0.25"),
        maturity_ms=SAMPLE_NOW_MS + 365 * 86_400_000,
        oracle_mode=PT_ORACLE_MODE_TWAP,
        current_oracle_pt_price_in_underlying=D("0.90"),
        twap_window_seconds=1_800,
        pt_amm_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("200000"),
        gas_cost_usd=D("0.30"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    # 1. Slow cliff (trigger 0.82 -> lead_time = 1440s)
    p_slow = PtOracleLagPosition(position_id="p-slow", debt_usd=D("65600"), **common)
    # 2. Fast cliff (trigger 0.88 -> lead_time = 360s)
    p_fast = PtOracleLagPosition(position_id="p-fast", debt_usd=D("70400"), **common)
    # 3. Already liquidatable (trigger 0.92 > 0.90 -> lead_time = 0s!)
    p_now = PtOracleLagPosition(position_id="p-now", debt_usd=D("73600"), **common)
    # 4. Healthy position (trigger 0.50 -> skipped!)
    p_safe = PtOracleLagPosition(position_id="p-safe", debt_usd=D("40000"), **common)

    q = evaluate_pt_oracle_lag_queue([p_slow, p_safe, p_fast, p_now], now_ms=SAMPLE_NOW_MS)
    assert q.evaluated_count == 4
    assert q.currently_liquidatable_count == 1
    assert q.pre_liquidation_cliff_count == 2
    assert q.executable_count == 3
    assert q.skipped_count == 1
    assert q.pnl_conserved is True
    assert q.pnl_conservation_error_usd == D("0")

    # Queue strictly ordered by lead_time ascending: p-now (0s) -> p-fast (360s) -> p-slow (1440s)!
    assert [r.position_id for r in q.imminent_queue] == ["p-now", "p-fast", "p-slow"]
    assert [r.queue_rank for r in q.imminent_queue] == [1, 2, 3]
    assert q.positions[-1].position_id == "p-safe"
    assert q.positions[-1].queue_rank is None
    assert q.positions[-1].skip_reason == "POSITION_HEALTHY_AT_SPOT"


def test_pt_toxic_oracle_lag_unwind_haircut_rejected():
    # Spot PT = 0.80, oracle = 0.90, already liquidatable (debt=73600 -> trigger 0.92),
    # liquidation bonus = only 5% (500 bps): 1.05 * (0.80 / 0.90) = 0.9333 < 1 -> TOXIC BAD DEBT!
    toxic = PtOracleLagPosition(
        position_id="pt-toxic-haircut",
        chain="arbitrum",
        lending_protocol="morpho_blue",
        market_id="PT-TOXIC",
        pt_symbol="PT-TOXIC",
        underlying_symbol="USDe",
        underlying_price_usd=D("100"),
        collateral_pt_amount=D("1000"),
        debt_usd=D("73600"),
        lltv=D("0.80"),
        liquidation_bonus_bps=D("500"),
        spot_implied_apy=D("0.25"),
        maturity_ms=SAMPLE_NOW_MS + 365 * 86_400_000,
        oracle_mode=PT_ORACLE_MODE_TWAP,
        current_oracle_pt_price_in_underlying=D("0.90"),
        twap_window_seconds=1_800,
        pt_amm_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("200000"),
        gas_cost_usd=D("0.30"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_pt_oracle_lag_position(toxic, now_ms=SAMPLE_NOW_MS)
    assert res.executable is False
    assert res.skip_reason == "UNWIND_HAIRCUT_EXCEEDS_BONUS"
    assert res.executable_net_profit_usd == D("0")


def test_pt_beyond_horizon_and_single_item_queue_wrapper():
    pos = PtOracleLagPosition(
        position_id="pt-far-horizon",
        chain="base",
        lending_protocol="morpho_blue",
        market_id="PT-FAR",
        pt_symbol="PT-FAR",
        underlying_symbol="USDe",
        underlying_price_usd=D("100"),
        collateral_pt_amount=D("1000"),
        debt_usd=D("68000"),
        lltv=D("0.80"),
        liquidation_bonus_bps=D("1000"),
        spot_implied_apy=D("0.25"),
        maturity_ms=SAMPLE_NOW_MS + 365 * 86_400_000,
        oracle_mode=PT_ORACLE_MODE_TWAP,
        current_oracle_pt_price_in_underlying=D("0.90"),
        twap_window_seconds=10_000,  # crossing at 5000s > 3600s default max_lead_time_seconds
        pt_amm_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("200000"),
        gas_cost_usd=D("0.30"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    q = evaluate_pt_oracle_lag_queue(pos, now_ms=SAMPLE_NOW_MS)
    assert q.evaluated_count == 1
    assert q.executable_count == 0
    assert q.positions[0].skip_reason == "CLIFF_BEYOND_LEAD_TIME_HORIZON"

    with pytest.raises(ValueError):
        evaluate_pt_oracle_lag_queue("bad-string")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 4. Vertical 3: LST Deposit-Pool & Instant-Redemption Buffer Window Arb
# ---------------------------------------------------------------------------


def test_lst_buffer_instant_redeem_exact_zero_revert_cap():
    # RocketPool rETH instant redeem:
    # protocol_rate = 1.10, amm_rate = 1.00 -> g = 0.10 (1000 bps)
    # fees = 0 -> e = 0.10
    # amm_liquidity = 10_000_000 -> optimal_amm_size = 500_000
    # available_buffer = 10 ETH @ $3000 = $30,000 -> MUCH smaller than optimal_amm_size!
    # To guarantee ZERO excess revert, buffer outflow Q * (1.10 / 1.00) <= $30,000
    # => effective_buffer_input_cap_usd = 30_000 * (1.00 / 1.10) = 27272.7272... < $30,000!
    opp = LstBufferOpportunity(
        opportunity_id="lst-reth-exact-cap",
        chain="ethereum",
        protocol="rocketpool_reth",
        lst_symbol="rETH",
        underlying_symbol="ETH",
        underlying_price_usd=D("3000"),
        protocol_exchange_rate=D("1.10"),
        amm_spot_rate=D("1.00"),
        available_buffer_underlying=D("10"),
        amm_liquidity_usd=D("10000000"),
        max_flash_loan_usd=D("1000000"),
        gas_cost_usd=D("10"),
        buffer_direction=LST_DIR_INSTANT_REDEEM,
        amm_fee_bps=D("0"),
        protocol_buffer_fee_bps=D("0"),
        flash_loan_fee_bps=D("0"),
    )
    res = evaluate_lst_buffer_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.direction == LST_DIR_INSTANT_REDEEM
    assert res.buffer_capped is True
    assert res.zero_excess_revert_guaranteed is True
    assert res.optimal_flash_trade_usd <= min(res.available_buffer_usd, res.optimal_amm_size_usd)
    assert res.buffer_consumed_usd <= res.available_buffer_usd
    assert (res.available_buffer_usd - res.buffer_consumed_usd) < D("1e-17")
    assert D("0.999999999999999") < res.buffer_utilization_ratio <= D("1")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_lst_buffer_instant_mint_and_safety_haircut():
    # LST trades at a premium on AMM -> instant_mint consumes exact Q of deposit pool cap!
    opp = LstBufferOpportunity(
        opportunity_id="lst-mint-haircut",
        chain="hyperevm",
        protocol="behype_overseer",
        lst_symbol="beHYPE",
        underlying_symbol="HYPE",
        underlying_price_usd=D("25"),
        protocol_exchange_rate=D("1.00"),
        amm_spot_rate=D("1.02"),  # +200 bps premium
        available_buffer_underlying=D("400"),  # $10,000 buffer
        buffer_safety_haircut_bps=D("500"),  # 5% safety haircut -> $9,500 usable
        amm_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("1000000"),
        gas_cost_usd=D("0.10"),
        buffer_direction=LST_DIR_AUTO,
        amm_fee_bps=D("5"),
        protocol_buffer_fee_bps=D("5"),
    )
    res = evaluate_lst_buffer_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.direction == LST_DIR_INSTANT_MINT
    assert res.available_buffer_usd == D("10000")
    assert res.usable_buffer_usd == D("9500")
    assert res.optimal_flash_trade_usd == D("9500")
    assert res.buffer_consumed_usd == D("9500")
    assert res.buffer_utilization_ratio == D("0.95")
    assert res.zero_excess_revert_guaranteed is True


def test_lst_buffer_zero_buffer_and_paused_fail_closed():
    common = dict(
        chain="sui",
        protocol="sui_afsui_instant",
        lst_symbol="afSUI",
        underlying_symbol="SUI",
        underlying_price_usd=D("3.80"),
        protocol_exchange_rate=D("1.06"),
        amm_spot_rate=D("1.04"),
        amm_liquidity_usd=D("10000000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("0.01"),
    )
    zero_buf = evaluate_lst_buffer_arb(
        LstBufferOpportunity(opportunity_id="lst-zbuf", available_buffer_underlying=D("0"), **common)
    )
    assert zero_buf.executable is False
    assert zero_buf.skip_reason == "ZERO_AVAILABLE_BUFFER"
    assert zero_buf.optimal_flash_trade_usd == D("0")
    assert zero_buf.zero_excess_revert_guaranteed is True

    paused = evaluate_lst_buffer_arb(
        LstBufferOpportunity(opportunity_id="lst-paused", available_buffer_underlying=D("5000"), buffer_paused=True, **common)
    )
    assert paused.executable is False
    assert paused.skip_reason == "BUFFER_PAUSED"


@pytest.mark.parametrize("buf_units", [D("0"), D("0.5"), D("10"), D("500"), D("50000")])
@pytest.mark.parametrize("amm_rate", [D("1.01"), D("1.03"), D("1.07"), D("1.09")])
def test_lst_buffer_cap_never_exceeds_min_buffer_or_optimal_amm_size(buf_units, amm_rate):
    opp = LstBufferOpportunity(
        opportunity_id="lst-inv-grid",
        chain="hyperevm",
        protocol="sthype_overseer",
        lst_symbol="stHYPE",
        underlying_symbol="HYPE",
        underlying_price_usd=D("28"),
        protocol_exchange_rate=D("1.05"),
        amm_spot_rate=amm_rate,
        available_buffer_underlying=buf_units,
        amm_liquidity_usd=D("5000000"),
        max_flash_loan_usd=D("250000"),
        gas_cost_usd=D("0.02"),
        buffer_direction=LST_DIR_AUTO,
    )
    res = evaluate_lst_buffer_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.zero_excess_revert_guaranteed is True
    assert res.buffer_consumed_usd <= res.available_buffer_usd
    assert res.optimal_flash_trade_usd <= res.available_buffer_usd
    if res.executable:
        assert res.optimal_flash_trade_usd <= min(res.available_buffer_usd, res.optimal_amm_size_usd)
        assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_lst_buffer_direction_mismatch_flat_and_fee_band():
    common = dict(
        chain="ethereum",
        protocol="rocketpool_reth",
        lst_symbol="rETH",
        underlying_symbol="ETH",
        underlying_price_usd=D("3200"),
        protocol_exchange_rate=D("1.10"),
        available_buffer_underlying=D("100"),
        amm_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("5"),
        amm_fee_bps=D("5"),
        protocol_buffer_fee_bps=D("5"),
    )
    mismatch = evaluate_lst_buffer_arb(
        LstBufferOpportunity(
            opportunity_id="lst-mis",
            amm_spot_rate=D("1.12"),
            buffer_direction=LST_DIR_INSTANT_REDEEM,
            **common,
        )
    )
    assert not mismatch.executable and mismatch.skip_reason == "DIRECTION_MISMATCH_NO_EDGE"

    flat = evaluate_lst_buffer_arb(
        LstBufferOpportunity(opportunity_id="lst-flat", amm_spot_rate=D("1.10"), **common)
    )
    assert not flat.executable and flat.direction == LST_DIR_FLAT and flat.skip_reason == "NO_RATE_DISLOCATION"

    in_band = evaluate_lst_buffer_arb(
        LstBufferOpportunity(opportunity_id="lst-band", amm_spot_rate=D("1.0995"), **common)
    )
    assert not in_band.executable and in_band.skip_reason == "INSIDE_NO_ARB_FEE_BAND"


# ---------------------------------------------------------------------------
# 5. Vertical 4: CDP Redemption Loop & Compound V3 absorb()+buyCollateral()
# ---------------------------------------------------------------------------


def test_cdp_redemption_below_0994_executes_and_0999_skips():
    base = dict(
        chain="hyperevm",
        protocol="felix_feusd",
        stablecoin_symbol="feUSD",
        collateral_symbol="WHYPE",
        stable_dex_liquidity_usd=D("15000000"),
        collateral_dex_liquidity_usd=D("25000000"),
        max_flash_loan_usd=D("500000"),
        gas_cost_usd=D("0.05"),
        base_rate_bps=D("50"),
        redemption_fee_floor_bps=D("50"),
        stable_dex_fee_bps=D("1"),
        collateral_dex_fee_bps=D("5"),
        redeemable_trove_debt_usd=D("100000"),
    )
    # Discounted < $0.994 (at $0.9900) -> profitable atomic redemption!
    r_exec = evaluate_peg_and_compound_absorption(
        CdpRedemptionOpportunity(opportunity_id="cdp-0990", stablecoin_price_usd=D("0.9900"), **base),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_exec.executable is True
    assert r_exec.sub_strategy == SUBSTRATEGY_CDP_REDEMPTION
    assert r_exec.breakeven_price_usd is not None
    assert D("0.994") < r_exec.breakeven_price_usd < D("0.995")
    assert r_exec.raw_net_profit_usd > D("0")
    assert r_exec.gross_profit_usd - r_exec.total_cost_usd == r_exec.raw_net_profit_usd

    # Near peg ($0.9990 > $0.9944 breakeven) -> cleanly skipped!
    r_skip = evaluate_peg_and_compound_absorption(
        CdpRedemptionOpportunity(opportunity_id="cdp-0999", stablecoin_price_usd=D("0.9990"), **base),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_skip.executable is False
    assert r_skip.skip_reason == "PRICE_ABOVE_REDEMPTION_BREAKEVEN"
    assert r_skip.executable_net_profit_usd == D("0")

    # Above peg ($1.0010) -> STABLECOIN_NOT_BELOW_PEG!
    r_above = evaluate_cdp_redemption_loop(
        CdpRedemptionOpportunity(opportunity_id="cdp-1001", stablecoin_price_usd=D("1.0010"), **base),
        now_ms=SAMPLE_NOW_MS,
    )
    assert r_above.executable is False
    assert r_above.skip_reason == "STABLECOIN_NOT_BELOW_PEG"


def test_cdp_redemption_targets_lowest_interest_rate_troves_first():
    # Intentionally unsorted troves: engine MUST redeem 250 bps -> 400 bps -> 750 bps!
    troves = (
        RedeemableTrove("trove-high", D("750"), D("80000")),
        RedeemableTrove("trove-low", D("250"), D("10000")),
        RedeemableTrove("trove-mid", D("400"), D("20000")),
    )
    opp = CdpRedemptionOpportunity(
        opportunity_id="cdp-trove-order",
        chain="ethereum",
        protocol="liquity_v2_bold",
        stablecoin_symbol="BOLD",
        collateral_symbol="WETH",
        stablecoin_price_usd=D("0.9880"),
        stable_dex_liquidity_usd=D("50000000"),
        collateral_dex_liquidity_usd=D("50000000"),
        max_flash_loan_usd=D("22000"),  # redeems ~22,265 face -> exhausts trove-low (10k) + partial trove-mid!
        gas_cost_usd=D("8.00"),
        lowest_rate_troves=troves,
        base_rate_bps=D("50"),
        redemption_fee_floor_bps=D("50"),
    )
    res = evaluate_cdp_redemption_loop(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert [t.trove_id for t in res.troves_targeted] == ["trove-low", "trove-mid"]
    assert res.troves_targeted[0].redeemed_debt_usd == D("10000")
    assert D("0") < res.troves_targeted[1].redeemed_debt_usd < D("20000")
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_cdp_redemption_paused_zero_debt_and_fee_floor_cap():
    base = dict(
        chain="base",
        protocol="blast_usdb",
        stablecoin_symbol="USDB",
        collateral_symbol="WETH",
        stablecoin_price_usd=D("0.9850"),
        stable_dex_liquidity_usd=D("10000000"),
        collateral_dex_liquidity_usd=D("10000000"),
        max_flash_loan_usd=D("200000"),
        gas_cost_usd=D("0.20"),
    )
    paused = evaluate_cdp_redemption_loop(
        CdpRedemptionOpportunity(opportunity_id="cdp-p", redeemable_trove_debt_usd=D("50000"), redemptions_paused=True, **base)
    )
    assert not paused.executable and paused.skip_reason == "REDEMPTIONS_PAUSED"

    z_debt = evaluate_cdp_redemption_loop(
        CdpRedemptionOpportunity(opportunity_id="cdp-zd", redeemable_trove_debt_usd=D("0"), **base)
    )
    assert not z_debt.executable and z_debt.skip_reason == "ZERO_REDEEMABLE_DEBT"

    # Floor applies when base_rate_bps < floor; cap applies when base_rate_bps > cap
    r_floor = evaluate_cdp_redemption_loop(
        CdpRedemptionOpportunity(
            opportunity_id="cdp-fl",
            redeemable_trove_debt_usd=D("50000"),
            base_rate_bps=D("10"),
            redemption_fee_floor_bps=D("50"),
            **base,
        )
    )
    assert r_floor.applied_redemption_fee_bps == D("50")

    r_cap = evaluate_cdp_redemption_loop(
        CdpRedemptionOpportunity(
            opportunity_id="cdp-cap",
            redeemable_trove_debt_usd=D("50000"),
            base_rate_bps=D("500"),
            redemption_fee_floor_bps=D("50"),
            redemption_fee_cap_bps=D("100"),
            **base,
        )
    )
    assert r_cap.applied_redemption_fee_bps == D("100")


@pytest.mark.parametrize("chain", sorted(COMPOUND_V3_SUPPORTED_CHAINS))
def test_compound_v3_absorb_and_buy_collateral_all_supported_chains(chain):
    opp = CompoundV3AbsorptionOpportunity(
        opportunity_id=f"comet-{chain}-weth",
        chain=chain,
        comet_market=f"cUSDCv3-{chain}",
        base_symbol="USDC",
        collateral_symbol="WETH",
        oracle_price_usd=D("3200"),
        store_front_price_factor=D("0.50"),
        liquidation_factor=D("0.92"),  # 4.0% storefront discount!
        existing_collateral_reserves_usd=D("10000"),
        absorbable_collateral_usd=D("20000"),
        base_reserves_usd=D("100000"),
        target_reserves_usd=D("1000000"),
        dex_liquidity_usd=D("40000000"),
        max_flash_loan_usd=D("500000"),
        buy_and_unwind_gas_cost_usd=D("1.00"),
        absorb_gas_cost_usd=D("0.50"),
        needs_absorb=True,
        borrower_underwater=True,
    )
    res = evaluate_peg_and_compound_absorption(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.sub_strategy == SUBSTRATEGY_COMPOUND_V3
    assert res.effective_storefront_discount_bps == D("400")
    assert res.gas_cost_usd == D("1.5")
    assert res.zero_collateral_required is True
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_compound_v3_gas_slippage_cutoff_reserves_and_oracle_lag_guards():
    base = dict(
        chain="ethereum",
        comet_market="cUSDCv3-eth",
        base_symbol="USDC",
        collateral_symbol="WETH",
        oracle_price_usd=D("3200"),
        store_front_price_factor=D("0.50"),
        liquidation_factor=D("0.93"),  # 3.5% storefront discount -> storefront price $3088
        existing_collateral_reserves_usd=D("500"),
        absorbable_collateral_usd=D("0"),
        base_reserves_usd=D("200000"),
        target_reserves_usd=D("1000000"),
        dex_liquidity_usd=D("25000000"),
        max_flash_loan_usd=D("500000"),
        buy_and_unwind_gas_cost_usd=D("35.00"),  # $35 gas > ~$17 gross on $500 reserves!
        needs_absorb=False,
        borrower_underwater=False,
    )
    # Gas cutoff -> NON_POSITIVE_NET_PROFIT
    r_gas = evaluate_compound_v3_absorption(CompoundV3AbsorptionOpportunity(opportunity_id="c-gas", **base))
    assert not r_gas.executable and r_gas.skip_reason == "NON_POSITIVE_NET_PROFIT"

    # Slippage cutoff on tiny DEX liquidity -> NON_POSITIVE_NET_PROFIT
    r_slip = evaluate_compound_v3_absorption(
        CompoundV3AbsorptionOpportunity(
            opportunity_id="c-slip",
            **{
                **base,
                "existing_collateral_reserves_usd": D("10000"),
                "dex_liquidity_usd": D("5000"),
                "buy_and_unwind_gas_cost_usd": D("10"),
            },
        )
    )
    assert not r_slip.executable and r_slip.skip_reason == "NON_POSITIVE_NET_PROFIT"

    # Comet baseReserves >= targetReserves -> buyCollateral disabled!
    r_tgt = evaluate_compound_v3_absorption(
        CompoundV3AbsorptionOpportunity(
            opportunity_id="c-tgt",
            **{**base, "base_reserves_usd": D("1000000"), "buy_and_unwind_gas_cost_usd": D("0.10")},
        )
    )
    assert not r_tgt.executable and r_tgt.skip_reason == "COMET_RESERVES_AT_OR_ABOVE_TARGET"

    # No existing reserves AND borrower healthy -> nothing to absorb or buy!
    r_none = evaluate_compound_v3_absorption(
        CompoundV3AbsorptionOpportunity(
            opportunity_id="c-none",
            **{
                **base,
                "existing_collateral_reserves_usd": D("0"),
                "absorbable_collateral_usd": D("25000"),
                "needs_absorb": True,
                "borrower_underwater": False,
                "buy_and_unwind_gas_cost_usd": D("0.10"),
            },
        )
    )
    assert not r_none.executable and r_none.skip_reason == "NO_ABSORBABLE_OR_RESERVE_COLLATERAL"

    # DEX spot crashed below storefront price ($3088) -> STOREFRONT_DISCOUNT_BELOW_ORACLE_LAG!
    r_lag = evaluate_compound_v3_absorption(
        CompoundV3AbsorptionOpportunity(
            opportunity_id="c-lag",
            **{
                **base,
                "existing_collateral_reserves_usd": D("25000"),
                "dex_spot_price_usd": D("3050"),
                "buy_and_unwind_gas_cost_usd": D("0.10"),
            },
        )
    )
    assert not r_lag.executable and r_lag.skip_reason == "STOREFRONT_DISCOUNT_BELOW_ORACLE_LAG"


# ---------------------------------------------------------------------------
# 6. NaN / Inf / Negative / Zero / Bool / Malformed Fail-Closed Guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_num", [D("NaN"), D("Infinity"), D("-Infinity"), float("nan"), float("inf"), True, False, None, ""])
def test_nan_inf_bool_none_rejected_fail_closed(bad_num):
    with pytest.raises(ValueError):
        Erc4626RebaseOpportunity(
            opportunity_id="bad-erc",
            chain="base",
            vault_protocol="sky_susds",
            vault_symbol="sUSDS",
            asset_symbol="USDS",
            asset_price_usd=bad_num,  # type: ignore[arg-type]
            prev_convert_to_assets_1e18=10**18,
            new_convert_to_assets_1e18=10**18,
            pool_sqrt_price_x96=1 << 96,
            dex_pool_liquidity_usd=D("1000"),
            vault_instant_capacity_usd=D("1000"),
            max_flash_loan_usd=D("1000"),
            gas_cost_usd=D("1"),
        )
    with pytest.raises(ValueError):
        LstBufferOpportunity(
            opportunity_id="bad-lst",
            chain="sui",
            protocol="sui_afsui_instant",
            lst_symbol="afSUI",
            underlying_symbol="SUI",
            underlying_price_usd=D("3.8"),
            protocol_exchange_rate=bad_num,  # type: ignore[arg-type]
            amm_spot_rate=D("1.0"),
            available_buffer_underlying=D("100"),
            amm_liquidity_usd=D("10000"),
            max_flash_loan_usd=D("10000"),
            gas_cost_usd=D("0.1"),
        )
    with pytest.raises(ValueError):
        CdpRedemptionOpportunity(
            opportunity_id="bad-cdp",
            chain="hyperevm",
            protocol="felix_feusd",
            stablecoin_symbol="feUSD",
            collateral_symbol="WHYPE",
            stablecoin_price_usd=bad_num,  # type: ignore[arg-type]
            stable_dex_liquidity_usd=D("10000"),
            collateral_dex_liquidity_usd=D("10000"),
            max_flash_loan_usd=D("10000"),
            gas_cost_usd=D("0.1"),
            redeemable_trove_debt_usd=D("10000"),
        )
    with pytest.raises(ValueError):
        CompoundV3AbsorptionOpportunity(
            opportunity_id="bad-comet",
            chain="base",
            comet_market="cUSDCv3-base",
            base_symbol="USDC",
            collateral_symbol="WETH",
            oracle_price_usd=bad_num,  # type: ignore[arg-type]
            store_front_price_factor=D("0.5"),
            liquidation_factor=D("0.93"),
            existing_collateral_reserves_usd=D("1000"),
            absorbable_collateral_usd=D("0"),
            base_reserves_usd=D("100"),
            target_reserves_usd=D("1000"),
            dex_liquidity_usd=D("100000"),
            max_flash_loan_usd=D("100000"),
            buy_and_unwind_gas_cost_usd=D("0.1"),
        )


@pytest.mark.parametrize("bad_val", [D("-1"), D("0")])
def test_non_positive_prices_and_liquidity_rejected_fail_closed(bad_val):
    with pytest.raises(ValueError):
        sqrt_price_x96_from_rate(bad_val)
    with pytest.raises(ValueError):
        pool_rate_from_sqrt_price_x96(bad_val)
    with pytest.raises(ValueError):
        Erc4626RebaseConfig(min_net_profit_usd=bad_val)
    with pytest.raises(ValueError):
        PtOracleLagConfig(min_net_profit_usd=bad_val)
    with pytest.raises(ValueError):
        LstBufferConfig(min_net_profit_usd=bad_val)
    with pytest.raises(ValueError):
        PegAndCompoundConfig(min_net_profit_usd=bad_val)


def test_negative_buffers_gas_and_invalid_chain_rejected():
    with pytest.raises(ValueError):
        LstBufferOpportunity(
            opportunity_id="neg-buf",
            chain="ethereum",
            protocol="rocketpool_reth",
            lst_symbol="rETH",
            underlying_symbol="ETH",
            underlying_price_usd=D("3200"),
            protocol_exchange_rate=D("1.1"),
            amm_spot_rate=D("1.09"),
            available_buffer_underlying=D("-5"),
            amm_liquidity_usd=D("100000"),
            max_flash_loan_usd=D("100000"),
            gas_cost_usd=D("1"),
        )
    with pytest.raises(ValueError):
        CompoundV3AbsorptionOpportunity(
            opportunity_id="bad-chain",
            chain="solana",
            comet_market="cUSDCv3-sol",
            base_symbol="USDC",
            collateral_symbol="SOL",
            oracle_price_usd=D("200"),
            store_front_price_factor=D("0.5"),
            liquidation_factor=D("0.9"),
            existing_collateral_reserves_usd=D("1000"),
            absorbable_collateral_usd=D("0"),
            base_reserves_usd=D("100"),
            target_reserves_usd=D("1000"),
            dex_liquidity_usd=D("100000"),
            max_flash_loan_usd=D("100000"),
            buy_and_unwind_gas_cost_usd=D("0.1"),
        )


def test_dict_mapping_coercion_across_all_four_extractors():
    snap = sample_state_transition_snapshot(SAMPLE_NOW_MS)
    assert evaluate_erc4626_rebase_arb(asdict(snap.erc4626_opportunities[0]), now_ms=SAMPLE_NOW_MS) == evaluate_erc4626_rebase_arb(
        snap.erc4626_opportunities[0], now_ms=SAMPLE_NOW_MS
    )
    assert evaluate_pt_oracle_lag_queue([asdict(p) for p in snap.pt_oracle_lag_positions], now_ms=SAMPLE_NOW_MS) == evaluate_pt_oracle_lag_queue(
        snap.pt_oracle_lag_positions, now_ms=SAMPLE_NOW_MS
    )
    assert evaluate_lst_buffer_arb(asdict(snap.lst_buffer_opportunities[0]), now_ms=SAMPLE_NOW_MS) == evaluate_lst_buffer_arb(
        snap.lst_buffer_opportunities[0], now_ms=SAMPLE_NOW_MS
    )
    assert evaluate_peg_and_compound_absorption(asdict(snap.cdp_redemption_opportunities[0]), now_ms=SAMPLE_NOW_MS) == evaluate_peg_and_compound_absorption(
        snap.cdp_redemption_opportunities[0], now_ms=SAMPLE_NOW_MS
    )
    assert evaluate_peg_and_compound_absorption(asdict(snap.compound_v3_opportunities[0]), now_ms=SAMPLE_NOW_MS) == evaluate_peg_and_compound_absorption(
        snap.compound_v3_opportunities[0], now_ms=SAMPLE_NOW_MS
    )


# ---------------------------------------------------------------------------
# 7. Suite Aggregator, PnL Conservation & Tamper Verification
# ---------------------------------------------------------------------------


def test_state_transition_suite_sample_conservation_and_determinism():
    snap = sample_state_transition_snapshot(SAMPLE_NOW_MS)
    events = sample_causal_state_transition_events(SAMPLE_NOW_MS)
    rep1 = evaluate_state_transition_suite(snap, now_ms=SAMPLE_NOW_MS, historical_events=events)
    rep2 = evaluate_state_transition_suite(snap, now_ms=SAMPLE_NOW_MS, historical_events=events)

    assert rep1 == rep2
    assert rep1["report_sha256"] == rep2["report_sha256"]
    assert verify_state_transition_report(rep1) is True

    s = rep1["summary"]
    assert s["active_verticals_count"] == 4
    assert s["total_executable_count"] >= 10
    assert s["total_skipped_count"] >= 4
    assert s["zero_collateral_verified"] is True
    assert s["zero_excess_revert_verified"] is True
    assert s["pnl_conserved"] is True
    assert s["pnl_conservation_error_usd"] == "0"
    assert s["causality_passed"] is True
    assert D(s["total_executable_gross_usd"]) - D(s["total_executable_cost_usd"]) == D(s["total_executable_net_usd"])
    assert D(s["total_executable_net_usd"]) > D("0")
    assert D("0") < D(s["diversification_hhi"]) < D("1")

    for vid in ALL_VERTICALS:
        vb = rep1["vertical_breakdown"][vid]
        assert vb["executable_count"] >= 1
        assert vb["pnl_conservation_error_usd"] == "0"
        assert vb["zero_collateral_verified"] is True


@pytest.mark.parametrize(
    "mutator",
    [
        lambda r: "not-a-dict",
        lambda r: {**r, "schema": "wrong.schema.v0"},
        lambda r: {**r, "paper_shadow_only": False},
        lambda r: {**r, "live_order_capable": True},
        lambda r: {**r, "execution_mode": "LIVE"},
        lambda r: {**r, "three_plane_isolated": False},
        lambda r: {**r, "report_sha256": "short"},
        lambda r: {**r, "summary": {**r["summary"], "pnl_conserved": False}},
        lambda r: {**r, "summary": {**r["summary"], "pnl_conservation_error_usd": "0.01"}},
        lambda r: {**r, "summary": {**r["summary"], "total_executable_net_usd": "99999999"}},
    ],
)
def test_verify_state_transition_report_rejects_tampered_variants(mutator):
    rep = evaluate_state_transition_suite(sample_state_transition_snapshot(SAMPLE_NOW_MS), now_ms=SAMPLE_NOW_MS)
    assert verify_state_transition_report(rep) is True
    assert verify_state_transition_report(mutator(rep)) is False


def test_empty_snapshot_and_unknown_snapshot_keys():
    rep = evaluate_state_transition_suite(StateTransitionSnapshot(), now_ms=SAMPLE_NOW_MS)
    assert verify_state_transition_report(rep) is True
    assert rep["summary"]["total_evaluated_count"] == 0
    assert rep["summary"]["total_executable_net_usd"] == "0"

    with pytest.raises(ValueError):
        evaluate_state_transition_suite({"unknown_field": []}, now_ms=SAMPLE_NOW_MS)


# ---------------------------------------------------------------------------
# 8. Causality Proof (prefix_sha256 across 5 counterfactuals + negative test)
# ---------------------------------------------------------------------------


def test_prove_causality_passes_all_five_counterfactuals_and_replay_harness():
    events = sample_causal_state_transition_events(SAMPLE_NOW_MS)
    proof = prove_causality(events)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == len(events) - 1
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert all(len(h) == 64 for h in proof["prefix_sha256"].values())

    # Cross-check with apex.replay_harness.prove_causality!
    h_proof = harness_prove_causality(causal_state_transition_series, events)
    assert h_proof["passed"] is True


def test_prove_causality_negative_lookahead_detection():
    events = sample_causal_state_transition_events(SAMPLE_NOW_MS)

    def leaky_signal(rows):
        base = causal_state_transition_series(rows)
        # Deliberate lookahead bug: mix last frame's digest into index 0!
        if len(base) >= 2:
            base[0] = base[0] ^ base[-1]
        return base

    res = prove_causality(events, fn=leaky_signal)
    assert res["passed"] is False
    assert res["offending_index"] == 0
    assert res["perturbation"] in ("truncate", "shuffle", "reverse", "negate", "perturb")


def test_causal_series_fail_closed_sentinel_on_malformed_suffix():
    events = sample_causal_state_transition_events(SAMPLE_NOW_MS)
    baseline = causal_state_transition_series(events)

    mutated = list(events[:3]) + [{"frame_id": "corrupt", "now_ms": -5, "snapshot": {}}] + list(events[4:])
    out = causal_state_transition_series(mutated)
    assert len(out) == len(events)
    assert out[:3] == baseline[:3]
    assert out[3] != baseline[3]


# ---------------------------------------------------------------------------
# 9. Atomic, Host-Path-Free CLI Verification
# ---------------------------------------------------------------------------


def test_cli_main_and_subprocess_atomic_host_path_free(tmp_path, capsys):
    out_file = tmp_path / "nested" / "oracle_lag_rebase_arb.json"
    rc = main(["--offline-sample", "--out", str(out_file), "--now-ms", str(SAMPLE_NOW_MS)])
    assert rc == 0
    assert out_file.is_file()

    # No leftover temp files in directory
    assert [p.name for p in out_file.parent.iterdir()] == [out_file.name]

    stdout = capsys.readouterr().out
    stdout_obj = json.loads(stdout)
    assert stdout_obj["out_file"] == out_file.name
    assert str(tmp_path) not in stdout
    assert "C:\\" not in stdout and "/Users/" not in stdout and "/home/" not in stdout

    raw_text = out_file.read_text(encoding="utf-8")
    assert str(tmp_path) not in raw_text
    assert "C:\\" not in raw_text and "/Users/" not in raw_text and "/home/" not in raw_text

    loaded = json.loads(raw_text)
    assert verify_state_transition_report(loaded) is True
    assert loaded["summary"]["causality_passed"] is True

    # Real subprocess check (`python -m apex.oracle_lag_and_rebase_arb_engine`)
    sub_out = tmp_path / "sub_out.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.oracle_lag_and_rebase_arb_engine",
            "--offline-sample",
            "--out",
            str(sub_out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert sub_out.is_file()
    sub_report = json.loads(sub_out.read_text(encoding="utf-8"))
    assert verify_state_transition_report(sub_report) is True
    assert sub_report["report_sha256"] == loaded["report_sha256"]


def test_cli_full_json_flag_emits_verified_report(tmp_path, capsys):
    out_file = tmp_path / "full_json.json"
    rc = main(["--offline-sample", "--out", str(out_file), "--now-ms", str(SAMPLE_NOW_MS), "--json"])
    assert rc == 0
    stdout = capsys.readouterr().out
    rep = json.loads(stdout)
    assert verify_state_transition_report(rep) is True
    assert str(tmp_path) not in stdout


# ---------------------------------------------------------------------------
# 10. Additional Edge-Case Coverage Across All 4 Extractors
# ---------------------------------------------------------------------------


def test_pt_matured_close_factor_collateral_cap_and_telemetry_guards():
    # Post-maturity: tau == 0 -> spot_pt_price == 1.0 exact!
    matured = PtOracleLagPosition(
        position_id="pt-matured",
        chain="arbitrum",
        lending_protocol="morpho_blue",
        market_id="PT-MAT",
        pt_symbol="PT-MAT",
        underlying_symbol="USDe",
        underlying_price_usd=D("1"),
        collateral_pt_amount=D("10000"),
        debt_usd=D("9500"),
        lltv=D("0.90"),
        liquidation_bonus_bps=D("500"),
        spot_implied_apy=D("0.20"),
        maturity_ms=SAMPLE_NOW_MS - 1_000,
        oracle_mode=PT_ORACLE_MODE_TWAP,
        current_oracle_pt_price_in_underlying=D("1.00"),
        twap_window_seconds=1_800,
        close_factor=D("0.50"),
        pt_amm_liquidity_usd=D("20000000"),
        max_flash_loan_usd=D("100000"),
        gas_cost_usd=D("0.20"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_mat = evaluate_pt_oracle_lag_position(matured, now_ms=SAMPLE_NOW_MS)
    assert r_mat.executable is True
    assert r_mat.time_to_maturity_years == D("0")
    assert r_mat.spot_pt_price_in_underlying == D("1")
    assert r_mat.repay_debt_usd == D("4750")  # exact 50% close factor!

    # Collateral-capped liquidation (undercollateralized bad debt where close_factor=1 exceeds collateral/(1+bonus))
    coll_cap = PtOracleLagPosition(
        position_id="pt-coll-cap",
        chain="arbitrum",
        lending_protocol="morpho_blue",
        market_id="PT-CAP",
        pt_symbol="PT-CAP",
        underlying_symbol="USDe",
        underlying_price_usd=D("1"),
        collateral_pt_amount=D("10000"),
        debt_usd=D("20000"),
        lltv=D("0.90"),
        liquidation_bonus_bps=D("500"),
        spot_implied_apy=D("0.00"),
        maturity_ms=SAMPLE_NOW_MS - 1_000,
        oracle_mode=PT_ORACLE_MODE_TWAP,
        current_oracle_pt_price_in_underlying=D("1.00"),
        twap_window_seconds=1_800,
        close_factor=D("1.0"),
        pt_amm_liquidity_usd=D("20000000"),
        max_flash_loan_usd=D("100000"),
        gas_cost_usd=D("0.20"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_cap = evaluate_pt_oracle_lag_position(coll_cap, now_ms=SAMPLE_NOW_MS)
    assert r_cap.executable is True
    assert r_cap.seized_pt_amount == D("10000")
    assert r_cap.repay_debt_usd < D("10000")

    # Stale & future telemetry fail-closed
    assert evaluate_pt_oracle_lag_position(matured, now_ms=SAMPLE_NOW_MS + 60_000).skip_reason == "STALE_TELEMETRY"
    assert evaluate_pt_oracle_lag_position(matured, now_ms=SAMPLE_NOW_MS - 500).skip_reason == "FUTURE_TELEMETRY"


def test_lst_buffer_amm_limited_not_buffer_capped_and_telemetry_guards():
    # Huge buffer ($10M) vs shallow AMM ($200k) -> AMM-optimal size limits trade, NOT buffer!
    opp = LstBufferOpportunity(
        opportunity_id="lst-amm-limited",
        chain="ethereum",
        protocol="rocketpool_reth",
        lst_symbol="rETH",
        underlying_symbol="ETH",
        underlying_price_usd=D("3000"),
        protocol_exchange_rate=D("1.11"),
        amm_spot_rate=D("1.10"),
        available_buffer_underlying=D("3500"),  # $10.5M buffer
        amm_liquidity_usd=D("1000000"),
        max_flash_loan_usd=D("1000000"),
        gas_cost_usd=D("2.00"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_lst_buffer_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.buffer_capped is False
    assert res.optimal_flash_trade_usd == res.optimal_amm_size_usd
    assert res.optimal_flash_trade_usd < res.available_buffer_usd
    assert res.zero_excess_revert_guaranteed is True

    assert evaluate_lst_buffer_arb(opp, now_ms=SAMPLE_NOW_MS + 60_000).skip_reason == "STALE_TELEMETRY"
    assert evaluate_lst_buffer_arb(opp, now_ms=SAMPLE_NOW_MS - 500).skip_reason == "FUTURE_TELEMETRY"


def test_cdp_and_compound_negative_reserves_zero_flash_and_telemetry_guards():
    cdp = CdpRedemptionOpportunity(
        opportunity_id="cdp-edge",
        chain="hyperevm",
        protocol="felix_feusd",
        stablecoin_symbol="feUSD",
        collateral_symbol="WHYPE",
        stablecoin_price_usd=D("0.9900"),
        stable_dex_liquidity_usd=D("12000000"),
        collateral_dex_liquidity_usd=D("20000000"),
        max_flash_loan_usd=D("0"),
        gas_cost_usd=D("0.05"),
        redeemable_trove_debt_usd=D("50000"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    assert evaluate_cdp_redemption_loop(cdp, now_ms=SAMPLE_NOW_MS).skip_reason == "ZERO_FLASH_LOAN_CAPACITY"
    assert evaluate_cdp_redemption_loop(cdp, now_ms=SAMPLE_NOW_MS + 60_000).skip_reason == "STALE_TELEMETRY"
    assert evaluate_cdp_redemption_loop(cdp, now_ms=SAMPLE_NOW_MS - 500).skip_reason == "FUTURE_TELEMETRY"

    # Compound V3 Comet can legitimately have NEGATIVE base_reserves_usd during stress!
    comet = CompoundV3AbsorptionOpportunity(
        opportunity_id="comet-neg-reserves",
        chain="base",
        comet_market="cUSDCv3-base",
        base_symbol="USDC",
        collateral_symbol="WETH",
        oracle_price_usd=D("3200"),
        store_front_price_factor=D("0.50"),
        liquidation_factor=D("0.93"),
        existing_collateral_reserves_usd=D("25000"),
        absorbable_collateral_usd=D("0"),
        base_reserves_usd=D("-50000"),
        target_reserves_usd=D("2000000"),
        dex_liquidity_usd=D("30000000"),
        max_flash_loan_usd=D("500000"),
        buy_and_unwind_gas_cost_usd=D("0.20"),
        needs_absorb=False,
        borrower_underwater=False,
        timestamp_ms=SAMPLE_NOW_MS,
    )
    r_neg = evaluate_compound_v3_absorption(comet, now_ms=SAMPLE_NOW_MS)
    assert r_neg.executable is True
    assert r_neg.raw_net_profit_usd > D("0")

    assert evaluate_compound_v3_absorption(comet, now_ms=SAMPLE_NOW_MS + 60_000).skip_reason == "STALE_TELEMETRY"
    assert evaluate_compound_v3_absorption(comet, now_ms=SAMPLE_NOW_MS - 500).skip_reason == "FUTURE_TELEMETRY"


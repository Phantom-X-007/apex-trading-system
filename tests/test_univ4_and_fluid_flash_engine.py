"""Comprehensive test suite for apex/univ4_and_fluid_flash_engine.py (Wave 15-B, Lane A)."""
from __future__ import annotations

import ast
import copy
import json
import re
import subprocess
import sys
from decimal import Context, Decimal, localcontext
from pathlib import Path

import pytest

import apex.univ4_and_fluid_flash_engine as mod
from apex.replay_harness import prove_causality as harness_prove_causality
from apex.univ4_and_fluid_flash_engine import (
    AAVE_V4_VENUE_CATALOG,
    ACTION_EXECUTE,
    ACTION_SKIP,
    ACTION_WAIT_REVERSE_DUTCH,
    ALL_ENGINES,
    ENGINE_AAVE_V4,
    ENGINE_FLUID,
    ENGINE_UNIV4,
    EXECUTION_MODE,
    FLUID_VAULT_SMART_BOTH,
    FLUID_VAULT_SMART_COL,
    FLUID_VAULT_SMART_DEBT,
    FLUID_VAULT_STANDARD,
    FLUID_VENUE_CATALOG,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    SAMPLE_NOW_MS,
    SCHEMA,
    THREE_PLANE_ISOLATED,
    UNIV4_VENUE_CATALOG,
    AaveV4SpokeConfig,
    AaveV4SpokePosition,
    FluidLiquidatableTick,
    FluidTickConfig,
    FluidTickLiquidationOpportunity,
    NextGenMicrostructureConfig,
    NextGenMicrostructureSnapshot,
    ThreePlaneIsolationError,
    UniV4Hop,
    UniV4SingletonConfig,
    UniV4SingletonOpportunity,
    causal_nextgen_series,
    compute_aave_v4_reverse_dutch_bonus,
    compute_aave_v4_thf_debt_to_cover,
    evaluate_aave_v4_spoke_liquidation,
    evaluate_fluid_tick_liquidation,
    evaluate_nextgen_microstructure,
    evaluate_univ4_singleton_arb,
    main,
    phase2_v3_contract_spec_summary,
    prove_causality,
    redact_sensitive_str,
    sample_causal_nextgen_events,
    sample_nextgen_snapshot,
    verify_nextgen_report,
)


D = Decimal


# ---------------------------------------------------------------------------
# Helpers for concise, readable fixture construction
# ---------------------------------------------------------------------------


def _make_univ4_2hop(
    *,
    opp_id: str = "univ4-2hop-test",
    chain: str = "robinhood_chain",
    p1: Decimal = D("0.0003150"),
    p2: Decimal = D("3200"),
    liq1: Decimal = D("8000000"),
    liq2: Decimal = D("2500"),
    is_dyn: bool = True,
    base_fee1: Decimal = D("30"),
    before_fee1: Decimal | None = D("4"),
    after_fee1: Decimal = D("0"),
    neighbor_fee1: Decimal | None = D("30"),
    lag_blocks: int = 3,
    before_gas: int = 12_000,
    after_gas: int = 0,
    fee2: Decimal = D("5"),
    max_flash: Decimal = D("500000"),
    gas_gwei: Decimal = D("0.08"),
    tip_gwei: Decimal = D("0.01"),
    native_px: Decimal = D("3200"),
    l1_fee: Decimal = D("0"),
    bribe: Decimal = D("0"),
    fixed_in: Decimal | None = None,
    min_profit_tok: Decimal | None = None,
    ts_ms: int = SAMPLE_NOW_MS,
) -> UniV4SingletonOpportunity:
    return UniV4SingletonOpportunity(
        opportunity_id=opp_id,
        chain=chain,
        settlement_token="USDC",
        settlement_token_price_usd=D("1"),
        hops=(
            UniV4Hop(
                hop_id="h1",
                pool_id="pool-usdc-weth",
                token_in="USDC",
                token_out="WETH",
                spot_price_out_per_in=p1,
                pool_liquidity_in_units=liq1,
                base_lp_fee_bps=base_fee1,
                is_dynamic_fee_hook=is_dyn,
                before_swap_fee_bps=before_fee1 if is_dyn else None,
                after_swap_fee_bps=after_fee1,
                neighbor_static_fee_bps=neighbor_fee1,
                hook_lag_blocks=lag_blocks,
                before_swap_gas_overhead=before_gas,
                after_swap_gas_overhead=after_gas,
            ),
            UniV4Hop(
                hop_id="h2",
                pool_id="pool-weth-usdc",
                token_in="WETH",
                token_out="USDC",
                spot_price_out_per_in=p2,
                pool_liquidity_in_units=liq2,
                base_lp_fee_bps=fee2,
            ),
        ),
        max_flash_amount_token=max_flash,
        gas_price_gwei=gas_gwei,
        priority_tip_gwei=tip_gwei,
        native_token_price_usd=native_px,
        l1_data_fee_usd=l1_fee,
        mev_priority_bribe_usd=bribe,
        fixed_input_amount_token=fixed_in,
        min_profit_token=min_profit_tok,
        timestamp_ms=ts_ms,
    )


def _make_fluid_opp(
    *,
    opp_id: str = "fluid-test",
    chain: str = "arbitrum",
    vault_type: str = FLUID_VAULT_SMART_COL,
    lt: Decimal = D("0.85"),
    pen_bps: Decimal = D("300"),
    ticks: tuple[FluidLiquidatableTick, ...] | None = None,
    dex_liq: Decimal = D("8000000"),
    max_flash: Decimal = D("500000"),
    gas_gwei: Decimal = D("0.02"),
    native_px: Decimal = D("3200"),
    dex_fee: Decimal = D("5"),
    rebate: Decimal = D("3"),
    flash_fee: Decimal = D("0"),
    unwind_cap: Decimal | None = None,
    ts_ms: int = SAMPLE_NOW_MS,
) -> FluidTickLiquidationOpportunity:
    if ticks is None:
        ticks = (
            FluidLiquidatableTick(101, 1, 6, D("40000"), D("45000"), D("0.8888")),
            FluidLiquidatableTick(102, 1, 5, D("30000"), D("34500"), D("0.8695")),
        )
    return FluidTickLiquidationOpportunity(
        opportunity_id=opp_id,
        chain=chain,
        vault_id="fluid-vault-test",
        vault_type=vault_type,
        collateral_symbol="wstETH",
        debt_symbol="USDC",
        liquidation_threshold_ltv=lt,
        liquidation_penalty_bps=pen_bps,
        branch_ticks=ticks,
        dex_unwind_liquidity_usd=dex_liq,
        max_flash_loan_usd=max_flash,
        gas_price_gwei=gas_gwei,
        native_token_price_usd=native_px,
        dex_swap_fee_bps=dex_fee,
        smart_liquidity_fee_rebate_bps=rebate if vault_type != FLUID_VAULT_STANDARD else D("0"),
        flash_loan_fee_bps=flash_fee,
        max_unwind_share_of_dex=unwind_cap,
        timestamp_ms=ts_ms,
    )


def _make_aave_v4_pos(
    *,
    opp_id: str = "aavev4-test",
    chain: str = "arc",
    col: Decimal = D("120000"),
    debt: Decimal = D("100000"),
    lt: Decimal = D("0.80"),
    thf: Decimal = D("1.05"),
    base_b: Decimal = D("150"),
    max_b: Decimal = D("900"),
    slope: Decimal = D("0.60"),
    hub_fl: Decimal = D("2000000"),
    dex_liq: Decimal = D("12000000"),
    gas: Decimal = D("0.20"),
    dust: Decimal = D("500"),
    hub_fee: Decimal = D("0"),
    dex_fee: Decimal = D("5"),
    svr_share: Decimal = D("0"),
    rival_fixed: Decimal = D("0"),
    rival_gas: Decimal = D("0.25"),
    rival_extra: Decimal = D("5"),
    rival_trig: Decimal = D("40"),
    drift: Decimal = D("5"),
    ts_ms: int = SAMPLE_NOW_MS,
) -> AaveV4SpokePosition:
    return AaveV4SpokePosition(
        opportunity_id=opp_id,
        chain=chain,
        hub_id="hub-test",
        spoke_id="spoke-test",
        collateral_symbol="cirBTC",
        debt_symbol="USDC",
        collateral_usd=col,
        debt_usd=debt,
        liquidation_threshold=lt,
        target_health_factor=thf,
        base_bonus_bps=base_b,
        max_bonus_bps=max_b,
        bonus_slope_per_hf_unit=slope,
        hub_available_flash_usd=hub_fl,
        dex_unwind_liquidity_usd=dex_liq,
        gas_cost_usd=gas,
        dust_debt_threshold_usd=dust,
        hub_flash_fee_bps=hub_fee,
        dex_swap_fee_bps=dex_fee,
        svr_auction_tax_share=svr_share,
        rival_fixed_bid_usd=rival_fixed,
        rival_gas_cost_usd=rival_gas,
        rival_unwind_extra_bps=rival_extra,
        rival_trigger_profit_usd=rival_trig,
        collateral_price_drift_bps_per_sec=drift,
        timestamp_ms=ts_ms,
    )


# ---------------------------------------------------------------------------
# 1. Lane A purity, boundaries, venue catalogs, redaction & three-plane checks
# ---------------------------------------------------------------------------


def test_module_lane_a_safety_constants():
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert THREE_PLANE_ISOLATED is True
    assert SCHEMA == "apex.univ4_and_fluid_flash_engine.v1"
    assert ALL_ENGINES == (ENGINE_UNIV4, ENGINE_FLUID, ENGINE_AAVE_V4)


def test_venue_catalogs_capture_verified_2026_targets():
    assert UNIV4_VENUE_CATALOG["robinhood_chain"]["daily_univ4_volume_usd"] == D("187000000")
    assert UNIV4_VENUE_CATALOG["polygon"]["daily_univ4_volume_usd"] == D("20000000")
    assert UNIV4_VENUE_CATALOG["monad"]["daily_univ4_volume_usd"] == D("12000000")
    assert UNIV4_VENUE_CATALOG["x_layer"]["daily_univ4_volume_usd"] == D("6000000")
    assert "base" in UNIV4_VENUE_CATALOG and "ethereum" in UNIV4_VENUE_CATALOG

    assert FLUID_VENUE_CATALOG["arbitrum"]["borrow_book_usd"] == D("97000000")
    assert FLUID_VENUE_CATALOG["plasma"]["borrow_book_usd"] == D("17000000")
    assert FLUID_VENUE_CATALOG["sui"]["borrow_book_usd"] == D("10000000")
    assert "ethereum" in FLUID_VENUE_CATALOG

    assert AAVE_V4_VENUE_CATALOG["arc"]["hub_liquidity_usd"] == D("93800000")
    assert AAVE_V4_VENUE_CATALOG["avalanche"]["hub_liquidity_usd"] == D("17900000")
    assert AAVE_V4_VENUE_CATALOG["ethereum"]["hub_liquidity_usd"] == D("526000000")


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


def test_source_contains_no_hex64_literals():
    src = Path(mod.__file__).read_text(encoding="utf-8")
    assert re.search(r"\b0x[0-9a-fA-F]{64}\b", src) is None


def test_redact_sensitive_str_scrubs_addresses_hashes_urls_and_paths():
    addr = "0x" + "12" * 20
    txh = "0x" + "34" * 32
    raw = (
        f"pool={addr} hash={txh} rpc=https://eth.alchemy.com/v2/secret_token_999999 "
        r"win=C:\Users\Alice\apex\out.json posix=/home/alice/secrets/run.json"
    )
    out = redact_sensitive_str(raw)
    assert addr not in out
    assert txh not in out
    assert "secret_token_999999" not in out
    assert r"C:\Users\Alice" not in out
    assert "/home/alice" not in out
    assert "[redacted]-" in out
    assert "[redacted64]-" in out
    assert "https://eth.alchemy.com/***" in out
    assert "[host-path-redacted]" in out


def test_redact_sensitive_str_rejects_non_string():
    with pytest.raises(ValueError, match="text must be a str"):
        redact_sensitive_str(12345)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_key",
    ["private_key", "api_key", "mnemonic", "customer_id", "customer_orders", "wallet_key", "secret", "bearer_token"],
)
def test_three_plane_isolation_rejects_forbidden_keys_everywhere(bad_key):
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_nextgen_microstructure({"univ4_opportunities": [], bad_key: "x"}, now_ms=SAMPLE_NOW_MS)
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_univ4_singleton_arb({"opportunity_id": "u", bad_key: "x"})
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_fluid_tick_liquidation({"opportunity_id": "f", bad_key: "x"})
    with pytest.raises(ThreePlaneIsolationError):
        evaluate_aave_v4_spoke_liquidation({"opportunity_id": "a", bad_key: "x"})


# ---------------------------------------------------------------------------
# 2. Engine 1: Uniswap V4 Singleton unlock() Flash Accounting & Hook Lag
# ---------------------------------------------------------------------------


def test_univ4_2hop_exact_transient_delta_conservation_and_zero_flash_fee():
    opp = _make_univ4_2hop()
    res = evaluate_univ4_singleton_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.action == ACTION_EXECUTE
    assert res.skip_reason is None
    assert res.zero_collateral_required is True
    assert res.flash_accounting_fee_bps == D("0")
    assert res.flash_accounting_fee_usd == D("0")
    assert res.intermediate_erc20_transfers == 0
    assert res.settlement_take_transfers == 1
    assert res.intermediate_deltas_zero is True
    assert res.post_take_nonzero_delta_count == 0
    assert res.net_currency_deltas["WETH"] == D("0")
    assert res.net_currency_deltas["USDC"] == res.profit_delta_token
    assert res.profit_delta_token > D("0")
    assert res.executable_gross_usd - res.executable_cost_usd == res.executable_net_profit_usd


def test_univ4_3hop_and_4hop_intermediate_deltas_exact_zero():
    opp_4hop = UniV4SingletonOpportunity(
        opportunity_id="univ4-4hop-cycle",
        chain="robinhood_chain",
        settlement_token="USDC",
        settlement_token_price_usd=D("1"),
        hops=(
            UniV4Hop("h1", "p1", "USDC", "WETH", D("0.000315"), D("9000000"), D("5")),
            UniV4Hop("h2", "p2", "WETH", "WBTC", D("0.0340"), D("3000"), D("5")),
            UniV4Hop("h3", "p3", "WBTC", "WSOL", D("480"), D("100"), D("5")),
            UniV4Hop("h4", "p4", "WSOL", "USDC", D("198.5"), D("50000"), D("5")),
        ),
        max_flash_amount_token=D("500000"),
        gas_price_gwei=D("0.05"),
        native_token_price_usd=D("3200"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_univ4_singleton_arb(opp_4hop, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.hop_count == 4
    assert res.intermediate_deltas_zero is True
    assert res.post_take_nonzero_delta_count == 0
    assert res.net_currency_deltas["WETH"] == D("0")
    assert res.net_currency_deltas["WBTC"] == D("0")
    assert res.net_currency_deltas["WSOL"] == D("0")
    assert res.net_currency_deltas["USDC"] == res.profit_delta_token
    # Each hop's output equals next hop's input identically
    for idx in range(3):
        assert res.hop_deltas[idx].amount_out == res.hop_deltas[idx + 1].amount_in


def test_univ4_mobius_analytical_optimum_beats_neighboring_sizes():
    opp = _make_univ4_2hop(max_flash=D("10000000"))
    opt_res = evaluate_univ4_singleton_arb(opp, now_ms=SAMPLE_NOW_MS)
    q_star = opt_res.optimal_input_token
    assert q_star == opt_res.unconstrained_optimal_input_token
    assert q_star > D("0")

    for factor in (D("0.80"), D("0.98"), D("1.02"), D("1.20")):
        neighbor = _make_univ4_2hop(max_flash=D("10000000"), fixed_in=q_star * factor)
        n_res = evaluate_univ4_singleton_arb(neighbor, now_ms=SAMPLE_NOW_MS)
        assert opt_res.profit_delta_token > n_res.profit_delta_token


def test_univ4_gas_savings_vs_v3_in_45_to_59_pct_band():
    # Hookless 2-hop (~47.9%) and 3-hop (~55.0%)
    opp_2 = _make_univ4_2hop(is_dyn=False, base_fee1=D("5"), before_gas=0)
    res_2 = evaluate_univ4_singleton_arb(opp_2, now_ms=SAMPLE_NOW_MS)
    assert D("45") <= res_2.gas_savings_pct <= D("52")
    assert res_2.v4_total_gas_units < res_2.v3_equivalent_gas_units
    assert res_2.gas_saved_units == res_2.v3_equivalent_gas_units - res_2.v4_total_gas_units

    snap = sample_nextgen_snapshot(SAMPLE_NOW_MS)
    res_3 = evaluate_univ4_singleton_arb(snap.univ4_opportunities[0], now_ms=SAMPLE_NOW_MS)
    assert res_3.hop_count == 3
    assert D("48") <= res_3.gas_savings_pct <= D("56")
    assert res_3.gas_savings_usd > D("0")


def test_univ4_unlock_exclusivity_edge_beats_v3_under_high_gas():
    # On Ethereum mainnet gas (31 gwei total, ETH=$3200), a ~$29 gross arb clears V4 gas (~$17.3)
    # with >$11 net profit, while V3 multi-hop gas (~$33.2) makes V3 strictly unprofitable!
    opp = _make_univ4_2hop(
        chain="ethereum",
        p1=D("0.0003140"),
        p2=D("3200"),
        liq1=D("15000000"),
        liq2=D("4500"),
        is_dyn=False,
        base_fee1=D("4"),
        fee2=D("4"),
        before_gas=0,
        gas_gwei=D("30"),
        tip_gwei=D("1"),
        native_px=D("3200"),
    )
    res = evaluate_univ4_singleton_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.v4_unlock_exclusivity_edge is True
    assert res.raw_net_profit_usd >= D("1.50")
    assert res.v3_equivalent_net_profit_usd < D("1.50")
    assert res.raw_net_profit_usd - res.v3_equivalent_net_profit_usd == res.gas_savings_usd


def test_univ4_dynamic_fee_hook_lag_creates_profitable_window_vs_static_neighbor():
    # Dynamic hook lagged at 4 bps (neighbor static fee is 30 bps -> +26 bps lag advantage!)
    opp_lag = _make_univ4_2hop(
        p1=D("0.0003132"),
        p2=D("3200"),
        is_dyn=True,
        base_fee1=D("30"),
        before_fee1=D("4"),
        after_fee1=D("0"),
        neighbor_fee1=D("30"),
        lag_blocks=5,
        fee2=D("5"),
    )
    # Same prices if pool charged full 30 bps static fee (35 bps total > 22.4 bps spot edge!)
    opp_static = _make_univ4_2hop(
        p1=D("0.0003132"),
        p2=D("3200"),
        is_dyn=False,
        base_fee1=D("30"),
        before_gas=0,
        neighbor_fee1=D("30"),
        fee2=D("5"),
    )
    res_lag = evaluate_univ4_singleton_arb(opp_lag, now_ms=SAMPLE_NOW_MS)
    res_static = evaluate_univ4_singleton_arb(opp_static, now_ms=SAMPLE_NOW_MS)
    assert res_lag.executable is True
    assert res_lag.dynamic_fee_hook_hops == 1
    assert res_lag.total_hook_fee_lag_bps == D("26")
    assert res_lag.max_hook_lag_blocks == 5
    assert res_static.executable is False
    assert res_static.skip_reason == "NO_POSITIVE_CYCLIC_EDGE"


def test_univ4_after_swap_fee_reduces_net_profit_and_can_block_arb():
    low_after = _make_univ4_2hop(before_fee1=D("4"), after_fee1=D("2"))
    high_after = _make_univ4_2hop(before_fee1=D("4"), after_fee1=D("80"))
    r_low = evaluate_univ4_singleton_arb(low_after, now_ms=SAMPLE_NOW_MS)
    r_high = evaluate_univ4_singleton_arb(high_after, now_ms=SAMPLE_NOW_MS)
    assert r_low.executable is True
    assert r_high.executable is False
    assert r_high.skip_reason == "NO_POSITIVE_CYCLIC_EDGE"


def test_univ4_max_flash_cap_clamps_input():
    opp = _make_univ4_2hop(max_flash=D("5000"))
    res = evaluate_univ4_singleton_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.unconstrained_optimal_input_token > D("5000")
    assert res.optimal_input_token == D("5000")


def test_univ4_min_profit_token_gate_blocks_small_surplus():
    opp = _make_univ4_2hop(max_flash=D("1000"), min_profit_tok=D("50"))
    res = evaluate_univ4_singleton_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is False
    assert res.skip_reason == "BELOW_MIN_PROFIT_DELTA_TOKEN"
    assert res.executable_net_profit_usd == D("0")


def test_univ4_below_min_net_profit_usd_skips_cleanly():
    opp = _make_univ4_2hop(max_flash=D("100"), min_profit_tok=D("0"))
    res = evaluate_univ4_singleton_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is False
    assert res.skip_reason == "BELOW_MIN_NET_PROFIT_USD"
    assert res.executable_gross_usd == D("0")
    assert res.executable_cost_usd == D("0")


def test_univ4_stale_and_future_telemetry_fail_closed():
    stale_opp = _make_univ4_2hop(ts_ms=SAMPLE_NOW_MS - 30_000)
    res_stale = evaluate_univ4_singleton_arb(stale_opp, now_ms=SAMPLE_NOW_MS)
    assert res_stale.executable is False
    assert res_stale.skip_reason == "STALE_TELEMETRY"
    assert res_stale.telemetry_age_ms == 30_000

    future_opp = _make_univ4_2hop(ts_ms=SAMPLE_NOW_MS + 5_000)
    res_fut = evaluate_univ4_singleton_arb(future_opp, now_ms=SAMPLE_NOW_MS)
    assert res_fut.executable is False
    assert res_fut.skip_reason == "FUTURE_TELEMETRY"


def test_univ4_rejects_broken_cycle_and_invalid_hops():
    # Single hop rejected
    with pytest.raises(ValueError, match="at least 2 hops"):
        UniV4SingletonOpportunity(
            "bad-1hop", "polygon", "USDC", D("1"),
            hops=(UniV4Hop("h1", "p1", "USDC", "WETH", D("0.0003"), D("1000")),),
            max_flash_amount_token=D("1000"), gas_price_gwei=D("1"), native_token_price_usd=D("1"),
        )
    # Non-contiguous chain rejected
    with pytest.raises(ValueError, match="non-contiguous"):
        UniV4SingletonOpportunity(
            "bad-contig", "polygon", "USDC", D("1"),
            hops=(
                UniV4Hop("h1", "p1", "USDC", "WETH", D("0.0003"), D("1000")),
                UniV4Hop("h2", "p2", "WBTC", "USDC", D("95000"), D("10")),
            ),
            max_flash_amount_token=D("1000"), gas_price_gwei=D("1"), native_token_price_usd=D("1"),
        )
    # Open cycle (last token_out != settlement_token) rejected
    with pytest.raises(ValueError, match="last hop token_out"):
        UniV4SingletonOpportunity(
            "bad-open", "polygon", "USDC", D("1"),
            hops=(
                UniV4Hop("h1", "p1", "USDC", "WETH", D("0.0003"), D("1000")),
                UniV4Hop("h2", "p2", "WETH", "WBTC", D("0.03"), D("100")),
            ),
            max_flash_amount_token=D("1000"), gas_price_gwei=D("1"), native_token_price_usd=D("1"),
        )
    # Self-swap token_in == token_out rejected
    with pytest.raises(ValueError, match="must differ"):
        UniV4Hop("h1", "p1", "USDC", "USDC", D("1"), D("1000"))
    # Duplicate hop_id rejected
    with pytest.raises(ValueError, match="duplicate hop_id"):
        UniV4SingletonOpportunity(
            "bad-dup", "polygon", "USDC", D("1"),
            hops=(
                UniV4Hop("dup", "p1", "USDC", "WETH", D("0.0003"), D("1000")),
                UniV4Hop("dup", "p2", "WETH", "USDC", D("3200"), D("100")),
            ),
            max_flash_amount_token=D("1000"), gas_price_gwei=D("1"), native_token_price_usd=D("1"),
        )
    # Dynamic hook missing before_swap_fee_bps rejected
    with pytest.raises(ValueError, match="requires before_swap_fee_bps"):
        UniV4Hop("h1", "p1", "USDC", "WETH", D("0.0003"), D("1000"), is_dynamic_fee_hook=True)
    # Non-dynamic hook with non-zero before_swap_fee_bps rejected
    with pytest.raises(ValueError, match="without is_dynamic_fee_hook"):
        UniV4Hop("h1", "p1", "USDC", "WETH", D("0.0003"), D("1000"), is_dynamic_fee_hook=False, before_swap_fee_bps=D("5"))


def test_univ4_accepts_mapping_input_and_rejects_unknown_keys():
    opp_dict = {
        "opportunity_id": "u4-map",
        "chain": "monad",
        "settlement_token": "USDC",
        "settlement_token_price_usd": "1",
        "hops": [
            {"hop_id": "h1", "pool_id": "p1", "token_in": "USDC", "token_out": "WMON", "spot_price_out_per_in": "0.405", "pool_liquidity_in_units": "3000000", "base_lp_fee_bps": "5"},
            {"hop_id": "h2", "pool_id": "p2", "token_in": "WMON", "token_out": "USDC", "spot_price_out_per_in": "2.495", "pool_liquidity_in_units": "1200000", "base_lp_fee_bps": "5"},
        ],
        "max_flash_amount_token": "200000",
        "gas_price_gwei": "2",
        "native_token_price_usd": "2.5",
        "timestamp_ms": SAMPLE_NOW_MS,
    }
    res = evaluate_univ4_singleton_arb(opp_dict, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.chain == "monad"

    opp_dict["bogus_field"] = 123
    with pytest.raises(ValueError, match="unknown UniV4SingletonOpportunity keys"):
        evaluate_univ4_singleton_arb(opp_dict)


# ---------------------------------------------------------------------------
# 3. Engine 2: Fluid Tick-Based Batch Liquidation & Smart Col/Debt
# ---------------------------------------------------------------------------


def test_fluid_tick_batch_absorbs_multiple_ticks_and_beats_single_user_gas():
    opp = _make_fluid_opp(
        ticks=(
            FluidLiquidatableTick(101, 7, 8, D("45000"), D("50000"), D("0.90")),
            FluidLiquidatableTick(102, 7, 6, D("35000"), D("40000"), D("0.875")),
            FluidLiquidatableTick(103, 7, 4, D("20000"), D("23300"), D("0.858")),
            FluidLiquidatableTick(104, 7, 5, D("40000"), D("55000"), D("0.727")),  # healthy
        )
    )
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.action == ACTION_EXECUTE
    assert res.total_branch_ticks == 4
    assert res.underwater_ticks_count == 3
    assert res.underwater_positions_count == 18
    assert res.absorbed_ticks_count == 3
    assert res.absorbed_positions_count == 18
    assert res.optimal_absorbed_debt_usd == D("100000")
    assert res.binding_constraint == "branch_absorbable_debt"
    # Single batch call (165k + 2*18k = 201k) vs 18 * 240k = 4,320,000 gas (>21x more efficient!)
    assert res.batch_gas_units == 201_000
    assert res.single_user_loop_gas_units == 4_320_000
    assert res.gas_efficiency_multiple > D("21")
    assert res.gas_savings_pct > D("95")
    assert res.batch_gas_units_per_usd_liquidated < res.single_user_gas_units_per_usd_liquidated
    assert res.batch_gas_usd_per_usd_liquidated < res.single_user_gas_usd_per_usd_liquidated
    assert res.executable_gross_usd - res.executable_cost_usd == res.executable_net_profit_usd


def test_fluid_ethereum_high_gas_tick_batch_wins_while_single_user_loop_loses():
    # 20 small underwater borrowers ($2,000 debt each = $40k total) on Ethereum at 45 gwei, ETH=$3200
    # Batch gas: 183k * 45e-9 * 3200 = ~$26.35 (very profitable on 3% = $1,200 gross bonus!)
    # Single-user loop: 20 * 240k = 4.8M gas -> ~$691.20 gas (huge drag)
    # Make it even tighter: $800/user * 20 = $16,000 debt, 2.5% bonus = $400 gross:
    # Batch gas ~$26 -> Net > $360! Single-user loop gas ~$691 -> Net < -$290!
    opp = _make_fluid_opp(
        chain="ethereum",
        vault_type=FLUID_VAULT_STANDARD,
        pen_bps=D("250"),
        ticks=(
            FluidLiquidatableTick(1, 1, 12, D("9600"), D("11000"), D("0.8727")),
            FluidLiquidatableTick(2, 1, 8, D("6400"), D("7400"), D("0.8648")),
        ),
        gas_gwei=D("45"),
        native_px=D("3200"),
    )
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.raw_net_profit_usd > D("300")
    assert res.single_user_loop_net_profit_usd < D("0")


def test_fluid_shallow_dex_optimal_slippage_caps_size_and_beats_neighbors():
    # Huge branch debt ($500k) vs shallow DEX ($300k), unwind share cap=1.0 so slippage curve binds!
    opp = _make_fluid_opp(
        ticks=(FluidLiquidatableTick(1, 1, 10, D("500000"), D("560000"), D("0.892")),),
        dex_liq=D("300000"),
        max_flash=D("1000000"),
        unwind_cap=D("1.0"),
        pen_bps=D("400"),  # 4% bonus
        dex_fee=D("5"),
        rebate=D("0"),
    )
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.binding_constraint == "shallow_dex_optimal_slippage"
    assert D("0") < res.optimal_absorbed_debt_usd < D("500000")

    # Verify analytical optimality: pre-gas profit at Q* beats Q* * 0.90 and Q* * 1.10
    q = res.optimal_absorbed_debt_usd
    b = D("0.04")
    f_dex = D("0.0005")
    d_dex = D("300000")

    def pre_gas_profit(size: Decimal) -> Decimal:
        col = size * (D("1") + b)
        post = col * (D("1") - f_dex)
        out = post / (D("1") + post / d_dex)
        return out - size

    assert pre_gas_profit(q) > pre_gas_profit(q * D("0.90"))
    assert pre_gas_profit(q) > pre_gas_profit(q * D("1.10"))


def test_fluid_shallow_dex_share_cap_binds_before_slippage_optimum():
    opp = _make_fluid_opp(
        ticks=(FluidLiquidatableTick(1, 1, 10, D("200000"), D("230000"), D("0.87")),),
        dex_liq=D("200000"),  # 1% share cap ($2000 seized) < ~2.4% concave optimum!
        max_flash=D("500000"),
        unwind_cap=D("0.01"),
        pen_bps=D("500"),
    )
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.binding_constraint == "shallow_dex_share_cap"
    expected_cap = (D("0.01") * D("200000")) / D("1.05")
    assert abs(res.optimal_absorbed_debt_usd - expected_cap) < D("1e-12")


def test_fluid_flash_loan_cap_binds():
    opp = _make_fluid_opp(max_flash=D("15000"))
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.binding_constraint == "flash_loan_cap"
    assert res.optimal_absorbed_debt_usd == D("15000")


def test_fluid_bad_debt_collateral_shortfall_is_safely_capped():
    # Tick has $50,000 debt but only $48,000 collateral (undercollateralized bad debt!)
    # At 3% bonus, max safely absorbable debt is 48000 / 1.03 = 46601.9417...
    opp = _make_fluid_opp(
        pen_bps=D("300"),
        ticks=(FluidLiquidatableTick(1, 1, 4, D("50000"), D("48000"), D("1.0416")),),
    )
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.bad_debt_capped_usd > D("3398")
    assert res.seized_collateral_usd <= D("48000") + D("1e-12")


def test_fluid_smart_collateral_rebate_improves_net_profit_vs_standard():
    std = _make_fluid_opp(vault_type=FLUID_VAULT_STANDARD, dex_fee=D("8"), rebate=D("0"))
    smart = _make_fluid_opp(vault_type=FLUID_VAULT_SMART_BOTH, dex_fee=D("8"), rebate=D("5"))
    r_std = evaluate_fluid_tick_liquidation(std, now_ms=SAMPLE_NOW_MS)
    r_smart = evaluate_fluid_tick_liquidation(smart, now_ms=SAMPLE_NOW_MS)
    assert r_smart.effective_dex_fee_bps == D("3")
    assert r_std.effective_dex_fee_bps == D("8")
    assert r_smart.raw_net_profit_usd > r_std.raw_net_profit_usd
    assert r_smart.dex_swap_fee_usd < r_std.dex_swap_fee_usd


def test_fluid_no_underwater_ticks_skips_with_zero_gas():
    opp = _make_fluid_opp(
        lt=D("0.85"),
        ticks=(FluidLiquidatableTick(1, 1, 5, D("25000"), D("35000"), D("0.714")),),
    )
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is False
    assert res.skip_reason == "NO_UNDERWATER_TICKS"
    assert res.batch_gas_units == 0
    assert res.single_user_loop_gas_units == 0
    assert res.executable_net_profit_usd == D("0")


def test_fluid_validation_errors_and_staleness():
    # Standard vault cannot claim smart rebate
    with pytest.raises(ValueError, match="standard Fluid vault"):
        FluidTickLiquidationOpportunity(
            "f-bad", "arbitrum", "v", FLUID_VAULT_STANDARD, "WETH", "USDC",
            D("0.85"), D("300"), (FluidLiquidatableTick(1, 1, 1, D("1000"), D("1150"), D("0.87")),),
            D("100000"), D("100000"), D("0.1"), D("3200"),
            dex_swap_fee_bps=D("5"), smart_liquidity_fee_rebate_bps=D("2"),
        )
    # Rebate > dex_swap_fee rejected
    with pytest.raises(ValueError, match="cannot exceed dex_swap_fee_bps"):
        _make_fluid_opp(vault_type=FLUID_VAULT_SMART_DEBT, dex_fee=D("5"), rebate=D("6"))
    # Duplicate (branch_id, tick_id) rejected
    with pytest.raises(ValueError, match="duplicate"):
        _make_fluid_opp(
            ticks=(
                FluidLiquidatableTick(10, 1, 2, D("10000"), D("11500"), D("0.87")),
                FluidLiquidatableTick(10, 1, 3, D("12000"), D("13800"), D("0.87")),
            )
        )
    # Invalid vault_type rejected
    with pytest.raises(ValueError, match="vault_type"):
        _make_fluid_opp(vault_type="exotic_vault")
    # Empty ticks rejected
    with pytest.raises(ValueError, match="at least 1 tick"):
        _make_fluid_opp(ticks=())
    # Stale & future telemetry fail closed
    r_stale = evaluate_fluid_tick_liquidation(_make_fluid_opp(ts_ms=SAMPLE_NOW_MS - 30_000), now_ms=SAMPLE_NOW_MS)
    assert r_stale.executable is False and r_stale.skip_reason == "STALE_TELEMETRY"
    r_fut = evaluate_fluid_tick_liquidation(_make_fluid_opp(ts_ms=SAMPLE_NOW_MS + 1_000), now_ms=SAMPLE_NOW_MS)
    assert r_fut.executable is False and r_fut.skip_reason == "FUTURE_TELEMETRY"


# ---------------------------------------------------------------------------
# 4. Engine 3: Aave V4 Hub-and-Spoke Variable THF & Dynamic Reverse-Dutch
# ---------------------------------------------------------------------------


def test_aave_v4_reverse_dutch_bonus_exact_formula_and_monotonicity():
    hfs = [D("0.999"), D("0.98"), D("0.95"), D("0.92"), D("0.88"), D("0.85"), D("0.80")]
    bonuses = [
        compute_aave_v4_reverse_dutch_bonus(
            h,
            base_bonus_bps=D("150"),
            max_bonus_bps=D("900"),
            bonus_slope_per_hf_unit=D("0.60"),
        )
        for h in hfs
    ]
    # Monotonic non-decreasing as HF drops
    for i in range(len(bonuses) - 1):
        assert bonuses[i + 1] >= bonuses[i]
    # Exact analytical check at HF = 0.95: 0.015 + 0.60 * 0.05 = 0.045
    assert bonuses[2] == D("0.045")
    # Clamped at max_bonus = 0.09 once 0.015 + 0.60*(1 - HF) >= 0.09 (i.e. HF <= 0.875)
    assert bonuses[-2] == D("0.09")
    assert bonuses[-1] == D("0.09")
    # Safe position (HF >= 1.0) returns exact 0 bonus
    assert compute_aave_v4_reverse_dutch_bonus(
        D("1.00"), base_bonus_bps=D("150"), max_bonus_bps=D("900"), bonus_slope_per_hf_unit=D("0.60")
    ) == D("0")
    assert compute_aave_v4_reverse_dutch_bonus(
        D("1.25"), base_bonus_bps=D("150"), max_bonus_bps=D("900"), bonus_slope_per_hf_unit=D("0.60")
    ) == D("0")


def test_aave_v4_thf_exact_debt_to_cover_restores_target_health_factor():
    # C = 120,000, D = 100,000, LT = 0.80 -> HF = 0.96, THF = 1.05, B = 0.04
    # x_THF = 100,000 * (1.05 - 0.96) / (1.05 - 1.04 * 0.80) = 9000 / 0.218
    x, post_hf, dust_close, reason = compute_aave_v4_thf_debt_to_cover(
        D("120000"), D("100000"), D("0.80"), D("1.05"), D("0.04"), dust_debt_threshold_usd=D("500")
    )
    with localcontext(Context(prec=60)):
        expected_x = D("100000") * (D("1.05") - D("0.96")) / (D("1.05") - D("1.04") * D("0.80"))
    assert x == expected_x
    assert abs(post_hf - D("1.05")) < D("1e-50")
    assert dust_close is False
    assert reason == "exact_thf_target"


def test_aave_v4_thf_differs_from_fixed_v3_close_factor():
    # At HF = 0.99 (just barely underwater), V3 fixed 50% close factor would liquidate $50,000,
    # whereas Aave V4 variable THF=1.05 liquidates only the exact partial amount (~$26,574)!
    x, post_hf, _, reason = compute_aave_v4_thf_debt_to_cover(
        D("123750"), D("100000"), D("0.80"), D("1.05"), D("0.02")
    )
    assert reason == "exact_thf_target"
    assert D("20000") < x < D("30000")
    assert abs(post_hf - D("1.05")) < D("1e-50")


def test_aave_v4_thf_dust_threshold_triggers_full_close():
    # Remaining debt after exact THF would be small (< dust=$5000) -> promotes to full close!
    x, post_hf, dust_close, reason = compute_aave_v4_thf_debt_to_cover(
        D("110000"), D("100000"), D("0.80"), D("1.05"), D("0.04"), dust_debt_threshold_usd=D("30000")
    )
    assert dust_close is True
    assert reason == "dust_threshold_full_close"
    assert x == D("100000")
    assert post_hf == D("999999")


def test_aave_v4_thf_deep_underwater_caps_at_collateral_limit():
    # Deep insolvency: C = 90,000, D = 100,000, B = 0.05 -> max debt repayable = 90,000 / 1.05
    x, _, _, reason = compute_aave_v4_thf_debt_to_cover(
        D("90000"), D("100000"), D("0.80"), D("1.05"), D("0.05")
    )
    assert reason == "full_close_collateral_or_debt_cap"
    with localcontext(Context(prec=60)):
        expected_cap = D("90000") / D("1.05")
        assert abs(x - expected_cap) < D("1e-50")


def test_aave_v4_thf_hub_liquidity_cap():
    x, _, dust_close, reason = compute_aave_v4_thf_debt_to_cover(
        D("120000"), D("100000"), D("0.80"), D("1.05"), D("0.04"),
        hub_available_flash_usd=D("10000"),
    )
    assert x == D("10000")
    assert dust_close is False
    assert reason == "hub_liquidity_cap"


def test_aave_v4_spoke_execution_exact_conservation_and_curve_monotonicity():
    pos = _make_aave_v4_pos(col=D("120000"), debt=D("100000"), lt=D("0.80"), thf=D("1.05"))
    res = evaluate_aave_v4_spoke_liquidation(pos, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.action == ACTION_EXECUTE
    assert res.current_health_factor == D("0.96")
    # bonus = 150 bps + 0.60 * 0.04 * 10000 = 150 + 240 = 390 bps
    assert res.current_bonus_bps == D("390")
    assert abs(res.post_liquidation_health_factor - D("1.05")) < D("1e-50")
    assert res.reverse_dutch_bonus_monotonic is True
    assert len(res.reverse_dutch_curve) >= 5
    # Verify exact additive PnL conservation
    assert (
        res.dex_swap_fee_usd
        + res.dex_slippage_usd
        + res.hub_flash_fee_usd
        + res.gas_cost_usd
        + res.rival_svr_bid_usd
        == res.total_cost_usd
    )
    assert res.gross_liquidation_bonus_usd - res.total_cost_usd == res.raw_net_profit_usd
    assert res.executable_gross_usd - res.executable_cost_usd == res.executable_net_profit_usd


def test_aave_v4_svr_tax_erodes_ethereum_net_vs_non_svr_arc():
    pos_arc = _make_aave_v4_pos(chain="arc", svr_share=D("0"), rival_fixed=D("0"))
    pos_eth = _make_aave_v4_pos(chain="ethereum", svr_share=D("0.80"), rival_fixed=D("15"))
    r_arc = evaluate_aave_v4_spoke_liquidation(pos_arc, now_ms=SAMPLE_NOW_MS)
    r_eth = evaluate_aave_v4_spoke_liquidation(pos_eth, now_ms=SAMPLE_NOW_MS)
    assert r_arc.rival_svr_bid_usd == D("0")
    assert r_eth.rival_svr_bid_usd > D("0")
    assert r_arc.raw_net_profit_usd > r_eth.raw_net_profit_usd


def test_aave_v4_safe_position_returns_wait_reverse_dutch_with_exact_timestamp():
    # HF = 130,000 * 0.80 / 100,000 = 1.04 > 1.0 -> safe now, watch reverse-Dutch trigger!
    pos = _make_aave_v4_pos(col=D("130000"), debt=D("100000"), lt=D("0.80"), drift=D("5"))
    res = evaluate_aave_v4_spoke_liquidation(pos, now_ms=SAMPLE_NOW_MS)
    assert res.executable is False
    assert res.action == ACTION_WAIT_REVERSE_DUTCH
    assert res.skip_reason == "HEALTH_FACTOR_SAFE"
    assert res.current_health_factor == D("1.04")
    assert res.optimal_execution_hf is not None and res.optimal_execution_hf < D("1.0")
    assert res.optimal_wait_seconds is not None and res.optimal_wait_seconds > D("0")
    assert res.optimal_execution_timestamp_ms is not None and res.optimal_execution_timestamp_ms > SAMPLE_NOW_MS
    assert res.executable_net_profit_usd == D("0")


def test_aave_v4_allow_wait_for_higher_ev_mode_waits_for_optimal_dutch_hf():
    # Barely underwater (HF = 0.998) with high gas & low base bonus:
    # Immediate profit barely clears min_net_profit, but waiting for slightly lower HF yields higher EV
    pos = _make_aave_v4_pos(
        col=D("124750"),  # HF = 124750 * 0.80 / 100000 = 0.998
        debt=D("100000"),
        lt=D("0.80"),
        base_b=D("50"),
        max_b=D("900"),
        slope=D("0.90"),
        gas=D("10"),
        rival_gas=D("10"),
        rival_trig=D("2000"),  # rivals slow to enter
        drift=D("5"),
    )
    cfg_wait = AaveV4SpokeConfig(allow_wait_for_higher_ev=True, min_net_profit_usd=D("5"))
    res = evaluate_aave_v4_spoke_liquidation(pos, config=cfg_wait, now_ms=SAMPLE_NOW_MS)
    assert res.optimal_execution_hf is not None and res.optimal_execution_hf < res.current_health_factor
    assert res.action == ACTION_WAIT_REVERSE_DUTCH
    assert res.skip_reason in {"WAIT_HIGHER_REVERSE_DUTCH_EV", "WAIT_REVERSE_DUTCH_BONUS"}


def test_aave_v4_zero_drift_returns_none_wait_when_optimal_hf_below_current():
    pos = _make_aave_v4_pos(col=D("130000"), debt=D("100000"), lt=D("0.80"), drift=D("0"))
    res = evaluate_aave_v4_spoke_liquidation(pos, now_ms=SAMPLE_NOW_MS)
    assert res.optimal_execution_hf is not None
    assert res.optimal_wait_seconds is None
    assert res.optimal_execution_timestamp_ms is None


def test_aave_v4_validation_errors_and_staleness():
    with pytest.raises(ValueError, match="strictly > 1.0"):
        _make_aave_v4_pos(thf=D("1.0"))
    with pytest.raises(ValueError, match="max_bonus_bps"):
        _make_aave_v4_pos(base_b=D("500"), max_b=D("200"))
    with pytest.raises(ValueError, match="must be < 1"):
        _make_aave_v4_pos(svr_share=D("1.0"))
    r_stale = evaluate_aave_v4_spoke_liquidation(_make_aave_v4_pos(ts_ms=SAMPLE_NOW_MS - 40_000), now_ms=SAMPLE_NOW_MS)
    assert r_stale.executable is False and r_stale.skip_reason == "STALE_TELEMETRY"
    r_fut = evaluate_aave_v4_spoke_liquidation(_make_aave_v4_pos(ts_ms=SAMPLE_NOW_MS + 5_000), now_ms=SAMPLE_NOW_MS)
    assert r_fut.executable is False and r_fut.skip_reason == "FUTURE_TELEMETRY"


# ---------------------------------------------------------------------------
# 5. Fail-Closed Non-Finite (NaN/sNaN/Inf), Negative & Out-of-Bounds Checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_num", [D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"), float("nan"), float("inf"), float("-inf"), "NaN", "inf", "", True, None])
def test_fail_closed_non_finite_and_invalid_numeric_inputs(bad_num):
    with pytest.raises(ValueError):
        UniV4Hop("h1", "p1", "USDC", "WETH", bad_num, D("1000"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        FluidLiquidatableTick(1, 1, 1, bad_num, D("1000"), D("0.88"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        compute_aave_v4_reverse_dutch_bonus(
            bad_num, base_bonus_bps=D("100"), max_bonus_bps=D("500"), bonus_slope_per_hf_unit=D("0.5")  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("bad_neg", [D("-1"), D("-0.0001")])
def test_fail_closed_negative_amounts(bad_neg):
    with pytest.raises(ValueError):
        _make_univ4_2hop(max_flash=bad_neg)
    with pytest.raises(ValueError):
        _make_univ4_2hop(gas_gwei=bad_neg)
    with pytest.raises(ValueError):
        _make_fluid_opp(dex_liq=bad_neg)
    with pytest.raises(ValueError):
        _make_fluid_opp(gas_gwei=bad_neg)
    with pytest.raises(ValueError):
        _make_aave_v4_pos(col=bad_neg)
    with pytest.raises(ValueError):
        _make_aave_v4_pos(debt=bad_neg)
    with pytest.raises(ValueError):
        _make_aave_v4_pos(gas=bad_neg)


def test_fail_closed_out_of_bounds_bps_and_configs():
    with pytest.raises(ValueError):
        UniV4Hop("h1", "p1", "USDC", "WETH", D("1"), D("1000"), base_lp_fee_bps=D("10000"))
    with pytest.raises(ValueError):
        UniV4Hop("h1", "p1", "USDC", "WETH", D("1"), D("1000"), is_dynamic_fee_hook=True, before_swap_fee_bps=D("6000"), after_swap_fee_bps=D("4000"))
    with pytest.raises(ValueError):
        FluidTickConfig(max_unwind_share_of_dex=D("0"))
    with pytest.raises(ValueError):
        FluidTickConfig(max_unwind_share_of_dex=D("1.01"))
    with pytest.raises(ValueError):
        AaveV4SpokeConfig(dutch_grid_step_hf=D("0.25"))
    with pytest.raises(ValueError):
        UniV4SingletonConfig(tx_base_gas_units=10_000)
    with pytest.raises(ValueError):
        NextGenMicrostructureConfig(univ4="not-a-config")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        evaluate_nextgen_microstructure({"unknown_section": []})


# ---------------------------------------------------------------------------
# 6. Unified Evaluator, Phase-2 v3 Spec, Tamper Verification, Causality & CLI
# ---------------------------------------------------------------------------


def test_unified_sample_report_conserves_pnl_and_verifies_cleanly():
    snap = sample_nextgen_snapshot(SAMPLE_NOW_MS)
    events = sample_causal_nextgen_events(SAMPLE_NOW_MS)
    report = evaluate_nextgen_microstructure(snap, now_ms=SAMPLE_NOW_MS, historical_events=events)

    assert verify_nextgen_report(report) is True
    assert report["schema"] == SCHEMA
    assert report["paper_shadow_only"] is True
    assert report["live_order_capable"] is False
    assert report["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert report["three_plane_isolated"] is True

    summary = report["summary"]
    assert summary["active_engines_count"] == 3
    assert summary["total_evaluated_count"] == 10
    assert summary["total_executable_count"] == 8  # 3 UniV4 + 3 Fluid + 2 Aave V4
    assert summary["total_skipped_count"] == 2  # 1 X Layer zero-edge + 1 ETH healthy watch
    assert summary["zero_collateral_verified"] is True
    assert summary["univ4_intermediate_deltas_all_zero"] is True
    assert summary["aave_v4_dutch_curves_all_monotonic"] is True
    assert summary["pnl_conserved"] is True
    assert summary["pnl_conservation_error_usd"] == "0"
    assert summary["causality_passed"] is True
    assert summary["univ4_gas_saved_units"] > 0
    assert summary["fluid_batch_gas_saved_units"] > 0

    # Cross-check exact Decimal additive conservation across all 3 engines
    gross = D(summary["total_executable_gross_usd"])
    cost = D(summary["total_executable_cost_usd"])
    net = D(summary["total_executable_net_usd"])
    assert gross > D("0") and net > D("0")
    assert gross - cost == net

    sum_g = sum((D(report["engine_breakdown"][e]["executable_gross_usd"]) for e in ALL_ENGINES), D("0"))
    sum_c = sum((D(report["engine_breakdown"][e]["executable_cost_usd"]) for e in ALL_ENGINES), D("0"))
    sum_n = sum((D(report["engine_breakdown"][e]["executable_net_usd"]) for e in ALL_ENGINES), D("0"))
    assert sum_g == gross and sum_c == cost and sum_n == net


def test_phase2_v3_contract_spec_summary_is_strictly_disarmed():
    spec = phase2_v3_contract_spec_summary()
    assert spec["target_contract"] == "ApexAtomicFlashExecutorV3"
    assert spec["sealed_v2_untouched"] is True
    assert spec["governance_lane_required"] == "lane-b"
    assert spec["deployment_armed"] is False
    assert spec["mev_live_armed"] is False
    assert spec["external_audit_required"] is True
    assert spec["owner_signoff_required"] is True
    mod_ids = [m["module_id"] for m in spec["modules"]]
    assert mod_ids == [
        "univ4_singleton_unlock_adapter",
        "fluid_tick_batch_liquidation_adapter",
        "aave_v4_hub_spoke_dutch_adapter",
    ]


def test_verify_nextgen_report_catches_every_tamper_vector():
    report = evaluate_nextgen_microstructure(sample_nextgen_snapshot(SAMPLE_NOW_MS), now_ms=SAMPLE_NOW_MS)
    assert verify_nextgen_report(report) is True

    # 1. Tampered net profit
    t1 = copy.deepcopy(report)
    t1["summary"]["total_executable_net_usd"] = "9999999"
    assert verify_nextgen_report(t1) is False

    # 2. Tampered live_order_capable flag
    t2 = copy.deepcopy(report)
    t2["live_order_capable"] = True
    assert verify_nextgen_report(t2) is False

    # 3. Tampered phase2_v3_contract_spec deployment_armed
    t3 = copy.deepcopy(report)
    t3["phase2_v3_contract_spec"]["deployment_armed"] = True
    assert verify_nextgen_report(t3) is False

    # 4. Tampered report_sha256 digest
    t4 = copy.deepcopy(report)
    t4["report_sha256"] = "0" * 64
    assert verify_nextgen_report(t4) is False

    # 5. Tampered engine breakdown value (even if sha were invalid/valid)
    t5 = copy.deepcopy(report)
    t5["engine_breakdown"][ENGINE_UNIV4]["executable_net_usd"] = "0"
    assert verify_nextgen_report(t5) is False

    # 6. Non-mapping or missing schema fails cleanly without raising
    assert verify_nextgen_report(None) is False  # type: ignore[arg-type]
    assert verify_nextgen_report({"schema": "wrong"}) is False


def test_prove_causality_passes_all_5_counterfactuals_and_matches_replay_harness():
    events = sample_causal_nextgen_events(SAMPLE_NOW_MS)
    proof = prove_causality(events, seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == len(events) - 1
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert len(proof["prefix_sha256"]) == len(events) - 1

    # Deterministic repeatability across runs
    proof_repeat = prove_causality(events, seed=42)
    assert proof["prefix_sha256"] == proof_repeat["prefix_sha256"]

    # Cross-check directly with apex.replay_harness.prove_causality!
    h_proof = harness_prove_causality(causal_nextgen_series, events, seed=7)
    assert h_proof["passed"] is True
    assert h_proof["offending_index"] is None


def test_prove_causality_negative_lookahead_test_detects_future_leak():
    events = sample_causal_nextgen_events(SAMPLE_NOW_MS)

    def leaky_lookahead_signal(rows):
        # Intentionally peeks at the LAST frame's observed_capture_rate for every index!
        tail_val = rows[-1].get("observed_capture_rate", D("0"))
        if not isinstance(tail_val, Decimal):
            tail_val = D(str(tail_val))
        return [tail_val + D(i) for i in range(len(rows))]

    result = prove_causality(events, seed=0, fn=leaky_lookahead_signal)
    assert result["passed"] is False
    assert result["offending_index"] == 0
    assert result["perturbation"] in {"truncate", "shuffle", "reverse", "negate", "perturb"}


def test_prove_causality_rejects_short_series():
    with pytest.raises(ValueError, match="at least 2"):
        prove_causality(sample_causal_nextgen_events(SAMPLE_NOW_MS)[:1])


def test_causal_series_fails_closed_on_malformed_suffix_without_mutating_prefix():
    events = sample_causal_nextgen_events(SAMPLE_NOW_MS)
    prefix = events[:4]
    clean_digests = causal_nextgen_series(prefix)
    corrupted = [*prefix, {"frame_id": "bad", "now_ms": -5, "snapshot": {}}, "not-a-dict"]
    corrupted_digests = causal_nextgen_series(corrupted)
    assert corrupted_digests[:4] == clean_digests
    assert corrupted_digests[4] == corrupted_digests[5]


def test_cli_offline_sample_atomic_write_and_host_path_free(tmp_path, capsys):
    out_file = tmp_path / "nested" / "univ4_fluid_flash_engine.json"
    rc = main(["--offline-sample", "--out", str(out_file), "--now-ms", str(SAMPLE_NOW_MS)])
    assert rc == 0
    assert out_file.is_file()

    stdout_text = capsys.readouterr().out
    stdout_obj = json.loads(stdout_text)
    assert stdout_obj["out_file"] == "univ4_fluid_flash_engine.json"
    assert stdout_obj["schema"] == SCHEMA
    assert len(stdout_obj["report_sha256"]) == 64

    # Host-path-free verification on both stdout and disk JSON
    disk_text = out_file.read_text(encoding="utf-8")
    for text in (stdout_text, disk_text):
        assert str(tmp_path) not in text
        assert re.search(r"[A-Za-z]:\\", text) is None
        assert re.search(r"/(?:Users|home|tmp|var|private)/", text) is None
        assert re.search(r"\b0x[0-9a-fA-F]{40}\b", text) is None
        assert re.search(r"\b0x[0-9a-fA-F]{64}\b", text) is None

    loaded = json.loads(disk_text)
    assert verify_nextgen_report(loaded) is True
    assert loaded["report_sha256"] == stdout_obj["report_sha256"]


def test_cli_full_json_flag_and_subprocess_invocation(tmp_path):
    out_file = tmp_path / "report_full.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.univ4_and_fluid_flash_engine",
            "--offline-sample",
            "--out",
            str(out_file),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    stdout_report = json.loads(proc.stdout)
    disk_report = json.loads(out_file.read_text(encoding="utf-8"))
    assert stdout_report == disk_report
    assert verify_nextgen_report(disk_report) is True


def test_cli_rejects_negative_now_ms(tmp_path):
    out_file = tmp_path / "should_not_exist.json"
    with pytest.raises(SystemExit) as excinfo:
        main(["--offline-sample", "--out", str(out_file), "--now-ms", "-1"])
    assert excinfo.value.code != 0
    assert not out_file.exists()


# ---------------------------------------------------------------------------
# 7. Extended Venue Coverage, Microstructure Edge Cases & Determinism Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "chain",
    ["robinhood_chain", "polygon", "monad", "x_layer", "base", "ethereum"],
)
def test_univ4_all_six_target_venues_execute_and_conserve_deltas(chain):
    opp = _make_univ4_2hop(opp_id=f"u4-{chain}", chain=chain)
    res = evaluate_univ4_singleton_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.chain == chain
    assert res.intermediate_deltas_zero is True
    assert res.post_take_nonzero_delta_count == 0
    assert res.flash_accounting_fee_bps == D("0")
    assert res.executable_gross_usd - res.executable_cost_usd == res.executable_net_profit_usd


def test_univ4_non_usd_settlement_token_weth_exact_conversion():
    opp = UniV4SingletonOpportunity(
        opportunity_id="univ4-weth-settled",
        chain="base",
        settlement_token="WETH",
        settlement_token_price_usd=D("3200"),
        hops=(
            UniV4Hop("h1", "p1", "WETH", "USDC", D("3230"), D("3000"), D("5")),
            UniV4Hop("h2", "p2", "USDC", "WETH", D("0.0003125"), D("9600000"), D("5")),
        ),
        max_flash_amount_token=D("200"),
        gas_price_gwei=D("0.02"),
        native_token_price_usd=D("3200"),
        l1_data_fee_usd=D("0.01"),
        mev_priority_bribe_usd=D("2.50"),
        timestamp_ms=SAMPLE_NOW_MS,
    )
    res = evaluate_univ4_singleton_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.settlement_token == "WETH"
    assert res.net_currency_deltas["USDC"] == D("0")
    assert res.net_currency_deltas["WETH"] == res.profit_delta_token
    assert res.mev_priority_bribe_usd == D("2.5")
    assert res.v4_gas_cost_usd + res.flash_accounting_fee_usd + res.mev_priority_bribe_usd == res.total_cost_usd
    assert res.gross_profit_usd - res.total_cost_usd == res.raw_net_profit_usd


def test_univ4_negative_hook_lag_when_dynamic_fee_exceeds_static_neighbor():
    opp = _make_univ4_2hop(
        is_dyn=True,
        before_fee1=D("40"),
        after_fee1=D("5"),
        neighbor_fee1=D("30"),
        lag_blocks=2,
    )
    res = evaluate_univ4_singleton_arb(opp, now_ms=SAMPLE_NOW_MS)
    assert res.total_hook_fee_lag_bps == D("-15")
    assert res.hop_deltas[0].effective_fee_bps == D("45")


def test_univ4_zero_flash_capacity_and_zero_fixed_input_skip_cleanly():
    r_zero_cap = evaluate_univ4_singleton_arb(_make_univ4_2hop(max_flash=D("0")), now_ms=SAMPLE_NOW_MS)
    assert r_zero_cap.executable is False
    assert r_zero_cap.skip_reason == "NO_POSITIVE_CYCLIC_EDGE"
    assert r_zero_cap.optimal_input_token == D("0")

    r_zero_fixed = evaluate_univ4_singleton_arb(_make_univ4_2hop(fixed_in=D("0")), now_ms=SAMPLE_NOW_MS)
    assert r_zero_fixed.executable is False
    assert r_zero_fixed.skip_reason == "NO_POSITIVE_CYCLIC_EDGE"


@pytest.mark.parametrize("chain", ["arbitrum", "plasma", "sui", "ethereum"])
def test_fluid_all_four_target_venues_execute_and_conserve_pnl(chain):
    opp = _make_fluid_opp(opp_id=f"fl-{chain}", chain=chain)
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.chain == chain
    assert res.gas_efficiency_multiple > D("1")
    assert res.executable_gross_usd - res.executable_cost_usd == res.executable_net_profit_usd


def test_fluid_partial_branch_absorption_prioritizes_highest_ltv_ticks_first():
    opp = _make_fluid_opp(
        ticks=(
            FluidLiquidatableTick(1, 1, 3, D("30000"), D("34800"), D("0.862")),
            FluidLiquidatableTick(2, 1, 5, D("40000"), D("44500"), D("0.899")),
            FluidLiquidatableTick(3, 1, 4, D("35000"), D("39900"), D("0.877")),
        ),
        max_flash=D("55000"),  # absorbs all of tick 2 ($40k) + partial tick 3 ($15k), skipping tick 1!
    )
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.binding_constraint == "flash_loan_cap"
    assert res.underwater_ticks_count == 3
    assert res.absorbed_ticks_count == 2
    assert res.absorbed_positions_count == 5 + 2  # 5 full from tick 2 + ceil(15/35 * 4)=2 from tick 3


def test_fluid_nonzero_flash_loan_fee_reduces_net_profit_vs_zero_bp():
    r_zero = evaluate_fluid_tick_liquidation(_make_fluid_opp(flash_fee=D("0")), now_ms=SAMPLE_NOW_MS)
    r_fee = evaluate_fluid_tick_liquidation(_make_fluid_opp(flash_fee=D("9")), now_ms=SAMPLE_NOW_MS)
    assert r_zero.flash_loan_fee_usd == D("0")
    assert r_fee.flash_loan_fee_usd > D("0")
    assert r_zero.raw_net_profit_usd > r_fee.raw_net_profit_usd
    assert r_fee.executable_gross_usd - r_fee.executable_cost_usd == r_fee.executable_net_profit_usd


def test_fluid_negative_marginal_edge_when_fees_exceed_penalty():
    opp = _make_fluid_opp(pen_bps=D("10"), dex_fee=D("15"), rebate=D("0"), flash_fee=D("5"))
    res = evaluate_fluid_tick_liquidation(opp, now_ms=SAMPLE_NOW_MS)
    assert res.executable is False
    assert res.binding_constraint == "negative_marginal_edge"
    assert res.skip_reason == "NO_ABSORBABLE_PROFITABLE_DEBT"
    assert res.optimal_absorbed_debt_usd == D("0")


def test_fluid_accepts_mapping_input_and_rejects_unknown_keys():
    raw = {
        "opportunity_id": "fl-map",
        "chain": "plasma",
        "vault_id": "v1",
        "vault_type": FLUID_VAULT_SMART_COL,
        "collateral_symbol": "sUSDe",
        "debt_symbol": "USDT",
        "liquidation_threshold_ltv": "0.90",
        "liquidation_penalty_bps": "200",
        "branch_ticks": [
            {"tick_id": 1, "branch_id": 1, "position_count": 4, "tick_debt_usd": "30000", "tick_collateral_usd": "32500", "tick_ratio_ltv": "0.923"}
        ],
        "dex_unwind_liquidity_usd": "4000000",
        "max_flash_loan_usd": "300000",
        "gas_price_gwei": "0.001",
        "native_token_price_usd": "1.0",
        "smart_liquidity_fee_rebate_bps": "2",
        "timestamp_ms": SAMPLE_NOW_MS,
    }
    res = evaluate_fluid_tick_liquidation(raw, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True

    raw["unexpected_key"] = 1
    with pytest.raises(ValueError, match="unknown FluidTickLiquidationOpportunity keys"):
        evaluate_fluid_tick_liquidation(raw)


@pytest.mark.parametrize("chain", ["arc", "avalanche", "ethereum"])
def test_aave_v4_all_three_target_venues_execute_and_conserve_pnl(chain):
    pos = _make_aave_v4_pos(opp_id=f"av4-{chain}", chain=chain)
    res = evaluate_aave_v4_spoke_liquidation(pos, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True
    assert res.chain == chain
    assert res.reverse_dutch_bonus_monotonic is True
    assert res.executable_gross_usd - res.executable_cost_usd == res.executable_net_profit_usd


def test_aave_v4_thf_nonpositive_denominator_triggers_full_close():
    # LT = 0.96, B = 0.08 -> (1 + B) * LT = 1.0368 >= THF = 1.02 -> denominator <= 0!
    x, _, _, reason = compute_aave_v4_thf_debt_to_cover(
        D("100000"), D("98000"), D("0.96"), D("1.02"), D("0.08")
    )
    assert reason == "full_close_denominator_nonpositive"
    with localcontext(Context(prec=60)):
        assert abs(x - (D("100000") / D("1.08"))) < D("1e-50")


def test_aave_v4_thf_safe_position_helper_returns_zero_debt():
    x, post_hf, dust_close, reason = compute_aave_v4_thf_debt_to_cover(
        D("150000"), D("100000"), D("0.80"), D("1.05"), D("0.04")
    )
    assert x == D("0")
    assert post_hf == D("1.2")
    assert dust_close is False
    assert reason == "health_factor_safe"


def test_aave_v4_zero_hub_liquidity_skips_cleanly():
    pos = _make_aave_v4_pos(hub_fl=D("0"))
    res = evaluate_aave_v4_spoke_liquidation(pos, now_ms=SAMPLE_NOW_MS)
    assert res.executable is False
    assert res.skip_reason == "ZERO_DEBT_TO_COVER"
    assert res.current_debt_to_cover_usd == D("0")


def test_aave_v4_accepts_mapping_input_and_rejects_unknown_keys():
    raw = {
        "opportunity_id": "av4-map",
        "chain": "avalanche",
        "hub_id": "hub-avax",
        "spoke_id": "spoke-wavax",
        "collateral_symbol": "WAVAX",
        "debt_symbol": "USDC",
        "collateral_usd": "60000",
        "debt_usd": "50000",
        "liquidation_threshold": "0.80",
        "target_health_factor": "1.05",
        "base_bonus_bps": "200",
        "max_bonus_bps": "900",
        "bonus_slope_per_hf_unit": "0.60",
        "hub_available_flash_usd": "1000000",
        "dex_unwind_liquidity_usd": "6000000",
        "gas_cost_usd": "0.05",
        "timestamp_ms": SAMPLE_NOW_MS,
    }
    res = evaluate_aave_v4_spoke_liquidation(raw, now_ms=SAMPLE_NOW_MS)
    assert res.executable is True

    raw["extra_unknown"] = "bad"
    with pytest.raises(ValueError, match="unknown AaveV4SpokePosition keys"):
        evaluate_aave_v4_spoke_liquidation(raw)


def test_unified_empty_snapshot_conserves_pnl_and_verifies():
    report = evaluate_nextgen_microstructure(NextGenMicrostructureSnapshot(), now_ms=SAMPLE_NOW_MS)
    assert verify_nextgen_report(report) is True
    assert report["summary"]["total_evaluated_count"] == 0
    assert report["summary"]["total_executable_count"] == 0
    assert report["summary"]["total_executable_net_usd"] == "0"
    assert report["summary"]["pnl_conserved"] is True
    assert report["summary"]["diversification_hhi"] == "0"
    assert report["ranked_opportunities"] == []


def test_unified_ranked_opportunities_sorted_by_priority_descending():
    report = evaluate_nextgen_microstructure(sample_nextgen_snapshot(SAMPLE_NOW_MS), now_ms=SAMPLE_NOW_MS)
    ranked = report["ranked_opportunities"]
    assert len(ranked) == 8
    scores = [D(item["priority_score"]) for item in ranked]
    assert scores == sorted(scores, reverse=True)
    assert [item["rank"] for item in ranked] == list(range(1, 9))


def test_unified_report_sha256_is_deterministic_across_dict_key_orders():
    snap_a = {
        "univ4_opportunities": [
            {
                "opportunity_id": "det-u4",
                "chain": "robinhood_chain",
                "settlement_token": "USDC",
                "settlement_token_price_usd": "1",
                "hops": [
                    {"hop_id": "h1", "pool_id": "p1", "token_in": "USDC", "token_out": "WETH", "spot_price_out_per_in": "0.000315", "pool_liquidity_in_units": "8000000", "base_lp_fee_bps": "5"},
                    {"hop_id": "h2", "pool_id": "p2", "token_in": "WETH", "token_out": "USDC", "spot_price_out_per_in": "3200", "pool_liquidity_in_units": "2500", "base_lp_fee_bps": "5"},
                ],
                "max_flash_amount_token": "200000",
                "gas_price_gwei": "0.08",
                "native_token_price_usd": "3200",
                "timestamp_ms": SAMPLE_NOW_MS,
            }
        ],
        "fluid_opportunities": [],
        "aave_v4_positions": [],
    }
    snap_b = {
        "aave_v4_positions": [],
        "fluid_opportunities": [],
        "univ4_opportunities": [dict(reversed(list(snap_a["univ4_opportunities"][0].items())))],
    }
    r1 = evaluate_nextgen_microstructure(snap_a, now_ms=SAMPLE_NOW_MS)
    r2 = evaluate_nextgen_microstructure(snap_b, now_ms=SAMPLE_NOW_MS)
    assert r1["report_sha256"] == r2["report_sha256"]
    assert verify_nextgen_report(r1) is True


def test_unified_rejects_bad_snapshot_and_bad_config():
    with pytest.raises(ValueError, match="unsupported snapshot type"):
        evaluate_nextgen_microstructure("not-a-snapshot")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="NextGenMicrostructureConfig"):
        evaluate_nextgen_microstructure(NextGenMicrostructureSnapshot(), config="bad")  # type: ignore[arg-type]

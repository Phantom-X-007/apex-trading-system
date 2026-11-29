"""Comprehensive test suite for Wave 23-B: Real Two-Sided MM (H3) & Speed Holes (H14-H16)."""
from __future__ import annotations

import ast
import copy
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import apex.real_mm_and_speed_holes as mod
from apex.real_mm_and_speed_holes import (
    EXECUTION_MODE,
    H16_ALLOWED_VISIBILITY,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    SAMPLE_DECISION_TS_MS,
    SCHEMA,
    H3FillRecord,
    H3MarketState,
    H3QuoterConfig,
    H14BackrunConfig,
    H14BackrunOpportunity,
    H15CrossChainGapEvent,
    H15GapConfig,
    H16MarketBookQuote,
    H16OfficialFeedObservation,
    H16SpeedConfig,
    MMSpeedHolesValidationError,
    build_mm_and_speed_holes_snapshot,
    build_offline_sample_timeline,
    causal_snapshot_series,
    compute_h3_two_sided_quotes,
    evaluate_h14_backrun_arb,
    evaluate_h15_cross_chain_gap,
    evaluate_h16_slow_prediction_market,
    prove_causality,
    verify_snapshot_sha256,
)

D = Decimal
NOW = SAMPLE_DECISION_TS_MS
MOD_PATH = Path(mod.__file__).resolve()


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _mk_h3(**overrides: Any) -> H3MarketState:
    base: dict[str, Any] = {
        "symbol": "BTC",
        "venue": "hyperliquid_perp",
        "profile": "leadlag_mm",
        "best_bid": D("95000"),
        "best_ask": D("95002"),
        "tick_size": D("1"),
        "lot_size": D("0.001"),
        "sigma_per_sqrt_s": D("0.0002"),
        "kappa": D("4000"),
        "inventory_units": D("0"),
        "maker_fee_bp": D("1.5"),
        "taker_fee_bp": D("4.5"),
        "quote_ts_ms": NOW - 200,
        "min_notional_usd": D("10"),
        "lead_venue_move_bp": D("0"),
        "jump_vol_ratio": D("1"),
        "vpin_toxicity": D("0.20"),
    }
    base.update(overrides)
    return H3MarketState(**base)


def _mk_h14_cpmm(**overrides: Any) -> H14BackrunOpportunity:
    base: dict[str, Any] = {
        "opportunity_id": "cpmm_cheap_01",
        "chain": "solana",
        "pool_address": "RaydiumSOLUSDC_01",
        "pool_type": "CPMM",
        "pair": "SOL/USDC",
        "post_swap_base_reserve": D("1000"),
        "post_swap_quote_reserve": D("196000"),  # pool_price = 196 vs cex 200 (-2%)
        "cex_ref_mid": D("200"),
        "pool_fee_bp": D("25"),
        "cex_hedge_fee_bp": D("5"),
        "base_gas_usd": D("0.05"),
        "trigger_swap_tx_hash": "5BackrunTriggerHash0001",
        "pool_ts_ms": NOW - 120,
        "cex_ts_ms": NOW - 80,
        "flash_loan_fee_bp": D("0"),
        "is_backrun_only": True,
    }
    base.update(overrides)
    return H14BackrunOpportunity(**base)


def _mk_h14_clmm(**overrides: Any) -> H14BackrunOpportunity:
    base: dict[str, Any] = {
        "opportunity_id": "clmm_cheap_01",
        "chain": "solana",
        "pool_address": "OrcaWhirlpoolSOLUSDC_01",
        "pool_type": "CLMM",
        "pair": "SOL/USDC",
        "clmm_liquidity": D("500000"),
        "post_swap_pool_price": D("196"),
        "clmm_price_lower": D("180"),
        "clmm_price_upper": D("220"),
        "cex_ref_mid": D("200"),
        "pool_fee_bp": D("5"),
        "cex_hedge_fee_bp": D("5"),
        "base_gas_usd": D("0.05"),
        "trigger_swap_tx_hash": "5BackrunTriggerClmm0001",
        "pool_ts_ms": NOW - 100,
        "cex_ts_ms": NOW - 90,
        "flash_loan_fee_bp": D("0"),
        "is_backrun_only": True,
    }
    base.update(overrides)
    return H14BackrunOpportunity(**base)


def _mk_h15(**overrides: Any) -> H15CrossChainGapEvent:
    base: dict[str, Any] = {
        "event_id": "bridge_gap_01",
        "asset": "USDC",
        "event_kind": "stablecoin_bridge",
        "venue_a": "ethereum",
        "venue_b": "arbitrum",
        "venue_a_bid": D("0.9998"),
        "venue_a_ask": D("1.0000"),
        "venue_b_bid": D("1.0045"),
        "venue_b_ask": D("1.0048"),
        "venue_a_fee_bp": D("1.0"),
        "venue_b_fee_bp": D("1.0"),
        "venue_a_depth_usd": D("100000"),
        "venue_b_depth_usd": D("80000"),
        "bridge_delay_min": D("60"),
        "bridge_fee_bp": D("5.0"),
        "bridge_fixed_fee_usd": D("2.50"),
        "annual_funding_cost_pct": D("8"),
        "trailing_basis_bp": D("0"),
        "venue_a_ts_ms": NOW - 2_000,
        "venue_b_ts_ms": NOW - 1_500,
        "bridge_paused": False,
    }
    base.update(overrides)
    return H15CrossChainGapEvent(**base)


def _mk_h16_obs(**overrides: Any) -> H16OfficialFeedObservation:
    base: dict[str, Any] = {
        "observation_id": "noaa_obs_01",
        "market_id": "KNYC_HIGH_75F_20261129",
        "feed_category": "OFFICIAL_WEATHER_STATION",
        "source_name": "NOAA_ASOS_KNYC",
        "source_visibility": H16_ALLOWED_VISIBILITY,
        "fair_yes_prob": D("0.94"),
        "source_published_ts_ms": NOW - 1_000,
        "source_observed_ts_ms": NOW - 700,
        "is_publicly_verifiable": True,
    }
    base.update(overrides)
    return H16OfficialFeedObservation(**base)


def _mk_h16_quote(**overrides: Any) -> H16MarketBookQuote:
    base: dict[str, Any] = {
        "market_id": "KNYC_HIGH_75F_20261129",
        "venue": "polymarket",
        "yes_bid": D("0.72"),
        "yes_ask": D("0.75"),
        "no_bid": D("0.23"),
        "no_ask": D("0.27"),
        "yes_ask_liquidity_usd": D("2000"),
        "no_ask_liquidity_usd": D("2000"),
        "venue_fee_per_share": D("0.01"),
        "slippage_per_share": D("0.005"),
        "book_ts_ms": NOW - 1_500,
    }
    base.update(overrides)
    return H16MarketBookQuote(**base)


def _assert_no_floats(obj: Any, path: str = "root") -> None:
    assert not isinstance(obj, float), f"float found at {path}: {obj!r}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _assert_no_floats(v, f"{path}[{i}]")


# ===========================================================================
# 1. Module safety boundaries & AST static guarantees
# ===========================================================================


def test_module_lane_a_flags() -> None:
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert SCHEMA == "apex.real_mm_and_speed_holes.w23b.v1"


def test_ast_zero_live_network_key_imports() -> None:
    tree = ast.parse(MOD_PATH.read_text(encoding="utf-8"))
    forbidden = {
        "apex.live", "ccxt", "web3", "eth_account", "solana", "solders",
        "requests", "httpx", "aiohttp", "urllib", "http", "socket",
        "subprocess", "keyring", "ecdsa", "nacl", "hyperliquid",
    }
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    for mod_name in imported:
        top = mod_name.split(".")[0]
        assert top not in forbidden, f"forbidden import {mod_name}"
        assert not mod_name.startswith("apex.live"), f"forbidden apex.live import {mod_name}"


def test_ast_zero_wall_clock_calls() -> None:
    src = MOD_PATH.read_text(encoding="utf-8")
    for banned in ("time.time", "time.time_ns", "datetime.now", "datetime.utcnow"):
        assert banned not in src, f"wall-clock call {banned} found in pure module"


# ===========================================================================
# 2. Exact Decimal validation (fail-closed across all strategies)
# ===========================================================================


@pytest.mark.parametrize("bad_val", [1.5, float("nan"), float("inf"), float("-inf"), True, False, "", "   ", "NaN", "Infinity", "-Infinity", "1e1500", None])
def test_h3_rejects_bad_decimal_inputs(bad_val: Any) -> None:
    with pytest.raises(MMSpeedHolesValidationError):
        compute_h3_two_sided_quotes(_mk_h3(best_bid=bad_val), NOW)


@pytest.mark.parametrize("bad_val", [0.25, float("nan"), float("inf"), True, "", "NaN", "Inf"])
def test_h14_rejects_bad_decimal_inputs(bad_val: Any) -> None:
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h14_backrun_arb(_mk_h14_cpmm(cex_ref_mid=bad_val), NOW)


@pytest.mark.parametrize("bad_val", [1.005, float("nan"), True, "", "Infinity"])
def test_h15_rejects_bad_decimal_inputs(bad_val: Any) -> None:
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h15_cross_chain_gap(_mk_h15(venue_b_bid=bad_val), NOW)


@pytest.mark.parametrize("bad_val", [0.95, float("nan"), False, "", "NaN"])
def test_h16_rejects_bad_decimal_inputs(bad_val: Any) -> None:
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h16_slow_prediction_market(_mk_h16_obs(fair_yes_prob=bad_val), _mk_h16_quote(), NOW)


def test_non_int_timestamps_rejected() -> None:
    with pytest.raises(MMSpeedHolesValidationError):
        compute_h3_two_sided_quotes(_mk_h3(), float(NOW))  # type: ignore[arg-type]
    with pytest.raises(MMSpeedHolesValidationError):
        compute_h3_two_sided_quotes(_mk_h3(), True)  # type: ignore[arg-type]


# ===========================================================================
# 3. H3 Real Two-Sided Market-Making
# ===========================================================================


@pytest.mark.parametrize("profile", ["xyz_mm", "leadlag_mm", "maker_46_243", "pumpswap_raydium_mm"])
def test_h3_all_profiles_produce_valid_two_sided_quotes(profile: str) -> None:
    res = compute_h3_two_sided_quotes(_mk_h3(profile=profile), NOW)
    assert res["profile"] == profile
    assert res["bid_active"] is True
    assert res["ask_active"] is True
    assert res["bid_price"] < res["ask_price"]
    assert res["bid_price"] < D("95002")
    assert res["ask_price"] > D("95000")
    assert res["post_only"] is True
    assert res["no_wash_self_match"] is True
    assert res["strict_bid_lt_ask"] is True
    assert res["guard_action"] == "QUOTE_TWO_SIDED"
    _assert_no_floats(res)


def test_h3_unknown_profile_fails_closed() -> None:
    with pytest.raises(MMSpeedHolesValidationError):
        compute_h3_two_sided_quotes(_mk_h3(profile="wash_volume_mm"), NOW)


def test_h3_zero_inventory_symmetric_reservation_price() -> None:
    res = compute_h3_two_sided_quotes(_mk_h3(inventory_units=D("0")), NOW)
    assert res["reservation_price"] == res["mid_price"]
    assert res["reservation_skew_bp"] == D("0")


def test_h3_long_inventory_skews_reservation_and_quotes_down() -> None:
    flat = compute_h3_two_sided_quotes(_mk_h3(inventory_units=D("0"), sigma_per_sqrt_s=D("0.001")), NOW)
    long_inv = compute_h3_two_sided_quotes(_mk_h3(inventory_units=D("0.15"), sigma_per_sqrt_s=D("0.001")), NOW)
    assert long_inv["reservation_price"] < flat["reservation_price"]
    assert long_inv["reservation_skew_bp"] < D("0")
    assert long_inv["bid_price"] < flat["bid_price"]
    assert long_inv["ask_price"] <= flat["ask_price"]
    assert long_inv["bid_price"] < long_inv["ask_price"]


def test_h3_short_inventory_skews_reservation_and_quotes_up() -> None:
    flat = compute_h3_two_sided_quotes(_mk_h3(inventory_units=D("0"), sigma_per_sqrt_s=D("0.001")), NOW)
    short_inv = compute_h3_two_sided_quotes(_mk_h3(inventory_units=D("-0.15"), sigma_per_sqrt_s=D("0.001")), NOW)
    assert short_inv["reservation_price"] > flat["reservation_price"]
    assert short_inv["reservation_skew_bp"] > D("0")
    assert short_inv["ask_price"] > flat["ask_price"]
    assert short_inv["bid_price"] >= flat["bid_price"]
    assert short_inv["bid_price"] < short_inv["ask_price"]


def test_h3_strict_bid_lt_ask_on_one_tick_book() -> None:
    st = _mk_h3(
        best_bid=D("100.00"),
        best_ask=D("100.01"),
        tick_size=D("0.01"),
        lot_size=D("0.1"),
        sigma_per_sqrt_s=D("0.00001"),
        kappa=D("100000"),
        maker_fee_bp=D("0"),
    )
    cfg = H3QuoterConfig(min_half_spread_bp=D("0"))
    res = compute_h3_two_sided_quotes(st, NOW, cfg=cfg)
    assert res["bid_price"] < res["ask_price"]
    assert res["bid_price"] <= D("100.00")
    assert res["ask_price"] >= D("100.01")


def test_h3_strict_bid_lt_ask_on_sub_tick_input_spread() -> None:
    st = _mk_h3(best_bid=D("100.000"), best_ask=D("100.004"), tick_size=D("0.01"), lot_size=D("0.1"))
    res = compute_h3_two_sided_quotes(st, NOW)
    assert res["bid_price"] < res["ask_price"]
    assert res["bid_price"] < D("100.004")
    assert res["ask_price"] > D("100.000")


def test_h3_prevents_self_cross_against_resting_own_orders() -> None:
    st = _mk_h3(
        best_bid=D("100.00"),
        best_ask=D("100.20"),
        tick_size=D("0.01"),
        lot_size=D("0.1"),
        resting_own_bid=D("100.08"),
        resting_own_ask=D("100.12"),
    )
    res = compute_h3_two_sided_quotes(st, NOW)
    assert res["bid_price"] < D("100.12")
    assert res["ask_price"] > D("100.08")
    assert res["bid_price"] < res["ask_price"]
    assert res["no_wash_self_match"] is True


def test_h3_crossed_resting_own_orders_fails_closed() -> None:
    with pytest.raises(MMSpeedHolesValidationError, match="self-cross"):
        compute_h3_two_sided_quotes(
            _mk_h3(best_bid=D("100.00"), best_ask=D("100.20"), resting_own_bid=D("100.12"), resting_own_ask=D("100.12")),
            NOW,
        )


def test_h3_crossed_input_book_fails_closed() -> None:
    with pytest.raises(MMSpeedHolesValidationError, match="crossed"):
        compute_h3_two_sided_quotes(_mk_h3(best_bid=D("100.05"), best_ask=D("100.00")), NOW)


def test_h3_enforce_post_only_false_rejected() -> None:
    with pytest.raises(MMSpeedHolesValidationError, match="enforce_post_only"):
        compute_h3_two_sided_quotes(_mk_h3(), NOW, cfg=H3QuoterConfig(enforce_post_only=False))


def test_h3_hard_long_inventory_cap_pulls_bid_only() -> None:
    # mid = 95001, max_inventory_usd = 25000 -> inv = 0.30 BTC (~$28,500) >= cap
    res = compute_h3_two_sided_quotes(_mk_h3(inventory_units=D("0.30")), NOW)
    assert res["bid_active"] is False
    assert res["bid_price"] is None
    assert res["bid_size_units"] == D("0")
    assert res["ask_active"] is True
    assert res["ask_price"] is not None
    assert res["ask_size_units"] > D("0")
    assert res["guard_action"] == "PULL_BID"
    assert "HARD_LONG_INVENTORY_CAP" in res["guard_reasons"]
    assert res["reference_bid_price"] < res["reference_ask_price"]


def test_h3_hard_short_inventory_cap_pulls_ask_only() -> None:
    res = compute_h3_two_sided_quotes(_mk_h3(inventory_units=D("-0.30")), NOW)
    assert res["ask_active"] is False
    assert res["ask_price"] is None
    assert res["ask_size_units"] == D("0")
    assert res["bid_active"] is True
    assert res["bid_price"] is not None
    assert res["bid_size_units"] > D("0")
    assert res["guard_action"] == "PULL_ASK"
    assert "HARD_SHORT_INVENTORY_CAP" in res["guard_reasons"]


def test_h3_soft_inventory_taper_reduces_risk_increasing_side_only() -> None:
    # max_inventory_usd = 10000, soft = 0.60 -> inv = 8000 (0.80) => 50% taper on bid
    cfg = H3QuoterConfig(max_inventory_usd=D("10000"), soft_inventory_frac=D("0.60"), base_quote_notional_usd=D("2000"))
    st = _mk_h3(best_bid=D("99.95"), best_ask=D("100.05"), tick_size=D("0.01"), lot_size=D("0.1"), inventory_units=D("80"))
    res = compute_h3_two_sided_quotes(st, NOW, cfg=cfg)
    assert res["bid_active"] is True and res["ask_active"] is True
    assert "SOFT_LONG_INVENTORY_TAPER" in res["guard_reasons"]
    assert res["bid_notional_usd"] < res["ask_notional_usd"]
    assert res["bid_notional_usd"] <= D("1010")
    assert res["ask_notional_usd"] >= D("1980")


def test_h3_jump_volatility_widens_spread_monotonically() -> None:
    calm = compute_h3_two_sided_quotes(_mk_h3(jump_vol_ratio=D("1.0")), NOW)
    elevated = compute_h3_two_sided_quotes(_mk_h3(jump_vol_ratio=D("2.5")), NOW)
    high = compute_h3_two_sided_quotes(_mk_h3(jump_vol_ratio=D("3.5")), NOW)
    assert elevated["guard_action"] == "WIDEN_QUOTES"
    assert "JUMP_VOL_WIDEN" in elevated["guard_reasons"]
    assert calm["effective_half_spread_bp"] < elevated["effective_half_spread_bp"] < high["effective_half_spread_bp"]
    assert calm["quoted_spread_bp"] < high["quoted_spread_bp"]


def test_h3_extreme_jump_volatility_pulls_both_sides() -> None:
    res = compute_h3_two_sided_quotes(_mk_h3(jump_vol_ratio=D("4.5")), NOW)
    assert res["bid_active"] is False and res["ask_active"] is False
    assert res["guard_action"] == "PULL_BOTH"
    assert "JUMP_VOL_PULL_BOTH" in res["guard_reasons"]


def test_h3_vpin_toxicity_widens_then_pulls_both() -> None:
    calm = compute_h3_two_sided_quotes(_mk_h3(vpin_toxicity=D("0.20")), NOW)
    warn = compute_h3_two_sided_quotes(_mk_h3(vpin_toxicity=D("0.70")), NOW)
    toxic = compute_h3_two_sided_quotes(_mk_h3(vpin_toxicity=D("0.85")), NOW)
    assert warn["effective_half_spread_bp"] > calm["effective_half_spread_bp"]
    assert "VPIN_TOXICITY_WIDEN" in warn["guard_reasons"]
    assert toxic["guard_action"] == "PULL_BOTH"
    assert "VPIN_TOXICITY_PULL_BOTH" in toxic["guard_reasons"]


def test_h3_leadlag_up_pulls_ask_and_down_pulls_bid() -> None:
    up = compute_h3_two_sided_quotes(_mk_h3(profile="leadlag_mm", lead_venue_move_bp=D("2.5")), NOW)
    assert up["ask_active"] is False and up["bid_active"] is True
    assert up["guard_action"] == "PULL_ASK"
    assert "LEAD_LAG_UP_PULL_ASK" in up["guard_reasons"]

    down = compute_h3_two_sided_quotes(_mk_h3(profile="leadlag_mm", lead_venue_move_bp=D("-2.5")), NOW)
    assert down["bid_active"] is False and down["ask_active"] is True
    assert down["guard_action"] == "PULL_BID"
    assert "LEAD_LAG_DOWN_PULL_BID" in down["guard_reasons"]


def test_h3_leadlag_moderate_move_widens_quotes() -> None:
    calm = compute_h3_two_sided_quotes(_mk_h3(lead_venue_move_bp=D("0")), NOW)
    mod_lead = compute_h3_two_sided_quotes(_mk_h3(lead_venue_move_bp=D("1.5")), NOW)
    assert mod_lead["bid_active"] is True and mod_lead["ask_active"] is True
    assert mod_lead["effective_half_spread_bp"] > calm["effective_half_spread_bp"]
    assert "LEAD_LAG_WIDEN" in mod_lead["guard_reasons"]


def test_h3_xyz_mm_growth_vs_standard_fee_buffer() -> None:
    growth = compute_h3_two_sided_quotes(
        _mk_h3(profile="xyz_mm", venue="hyperliquid_xyz", maker_fee_bp=D("0.3"), taker_fee_bp=D("0.9"), sigma_per_sqrt_s=D("0.00005"), kappa=D("10000")),
        NOW,
    )
    std = compute_h3_two_sided_quotes(
        _mk_h3(profile="xyz_mm", venue="hyperliquid_xyz", maker_fee_bp=D("3.0"), taker_fee_bp=D("9.0"), sigma_per_sqrt_s=D("0.00005"), kappa=D("10000")),
        NOW,
    )
    assert std["effective_half_spread_bp"] > growth["effective_half_spread_bp"]


def test_h3_vip_maker_rebate_pnl_attribution_exact() -> None:
    fills = (
        H3FillRecord(
            fill_id="f1",
            side="BUY",
            qty=D("10"),
            fill_price=D("99.90"),
            ref_mid=D("100.00"),
            markout_mid=D("99.95"),
            maker_fee_bp=D("-0.3"),  # VIP maker rebate!
            fill_ts_ms=NOW - 40_000,
            markout_ts_ms=NOW - 10_000,
        ),
        H3FillRecord(
            fill_id="f2",
            side="SELL",
            qty=D("10"),
            fill_price=D("100.10"),
            ref_mid=D("100.00"),
            markout_mid=D("100.02"),
            maker_fee_bp=D("-0.3"),
            fill_ts_ms=NOW - 35_000,
            markout_ts_ms=NOW - 5_000,
        ),
    )
    res = compute_h3_two_sided_quotes(_mk_h3(recent_fills=fills), NOW)
    attr = res["pnl_attribution"]
    assert attr["fill_count"] == 2
    # f1: spread_cap = +1.00, markout = -0.50; f2: spread_cap = +1.00, markout = -0.20
    assert attr["spread_capture_usd"] == D("2.00")
    assert attr["markout_pnl_usd"] == D("-0.70")
    assert attr["adverse_selection_cost_usd"] == D("0.70")
    assert attr["maker_fee_rebate_pnl_usd"] > D("0")  # positive rebate
    assert attr["net_pnl_usd"] == attr["spread_capture_usd"] + attr["markout_pnl_usd"] + attr["maker_fee_rebate_pnl_usd"]
    assert attr["no_wash_self_match_verified"] is True


def test_h3_rejects_self_matched_wash_fill() -> None:
    wash = (
        H3FillRecord(
            fill_id="wash_01",
            side="BUY",
            qty=D("1"),
            fill_price=D("100"),
            ref_mid=D("100"),
            markout_mid=D("100"),
            maker_fee_bp=D("0"),
            fill_ts_ms=NOW - 10_000,
            markout_ts_ms=NOW - 1_000,
            counterparty_is_self=True,
        ),
    )
    with pytest.raises(MMSpeedHolesValidationError, match="Hard Line 1"):
        compute_h3_two_sided_quotes(_mk_h3(recent_fills=wash), NOW)


def test_h3_rejects_future_markout_or_duplicate_fill_id() -> None:
    future_fill = (
        H3FillRecord(
            fill_id="f_future",
            side="BUY",
            qty=D("1"),
            fill_price=D("100"),
            ref_mid=D("100"),
            markout_mid=D("101"),
            maker_fee_bp=D("1.5"),
            fill_ts_ms=NOW - 1_000,
            markout_ts_ms=NOW + 1_000,
        ),
    )
    with pytest.raises(MMSpeedHolesValidationError, match="causal"):
        compute_h3_two_sided_quotes(_mk_h3(recent_fills=future_fill), NOW)

    dup_fill = H3FillRecord(
        fill_id="dup",
        side="BUY",
        qty=D("1"),
        fill_price=D("100"),
        ref_mid=D("100"),
        markout_mid=D("100"),
        maker_fee_bp=D("1.5"),
        fill_ts_ms=NOW - 5_000,
        markout_ts_ms=NOW - 1_000,
    )
    with pytest.raises(MMSpeedHolesValidationError, match="duplicate"):
        compute_h3_two_sided_quotes(_mk_h3(recent_fills=(dup_fill, dup_fill)), NOW)


def test_h3_stale_or_future_quote_fails_closed() -> None:
    with pytest.raises(MMSpeedHolesValidationError, match="stale"):
        compute_h3_two_sided_quotes(_mk_h3(quote_ts_ms=NOW - 10_000), NOW)
    with pytest.raises(MMSpeedHolesValidationError, match="lookahead"):
        compute_h3_two_sided_quotes(_mk_h3(quote_ts_ms=NOW + 1), NOW)


def test_h3_below_min_notional_deactivates_quotes() -> None:
    st = _mk_h3(best_bid=D("100"), best_ask=D("101"), tick_size=D("1"), lot_size=D("1"), min_notional_usd=D("5000"))
    cfg = H3QuoterConfig(base_quote_notional_usd=D("500"))
    res = compute_h3_two_sided_quotes(st, NOW, cfg=cfg)
    assert res["bid_active"] is False and res["ask_active"] is False
    assert res["guard_action"] == "PULL_BOTH"


# ===========================================================================
# 4. H14 Post-Swap Backrun Arbitrage
# ===========================================================================


def test_h14_cpmm_cheap_pool_optimal_backrun_sizing() -> None:
    opp = _mk_h14_cpmm()
    res = evaluate_h14_backrun_arb(opp, NOW)
    assert res["action"] == "EXECUTE_BACKRUN"
    assert res["direction"] == "BUY_DEX_SELL_CEX"
    assert res["capital_required_usd"] == D("0")
    assert res["is_backrun_only"] is True
    assert res["gross_arb_profit_usd"] > res["pre_tip_profit_usd"] > res["net_profit_usd"] > D("0")
    assert res["tip_usd"] > D("0")
    # Numerical optimality check: perturbing dy by +/-5% must yield strictly lower gross profit
    x, y = D("1000"), D("196000")
    phi = D("1") - D("25") / D("10000")
    p_eff = D("200") * (D("1") - D("5") / D("10000"))
    dy_opt = res["optimal_notional_usd"]

    def _profit(dy: Decimal) -> Decimal:
        dx = (x * phi * dy) / (y + phi * dy)
        return dx * p_eff - dy

    assert _profit(dy_opt) > _profit(dy_opt * D("0.95"))
    assert _profit(dy_opt) > _profit(dy_opt * D("1.05"))
    _assert_no_floats(res)


def test_h14_cpmm_rich_pool_optimal_backrun_sizing() -> None:
    # pool_price = 204 vs cex 200 (+2%)
    opp = _mk_h14_cpmm(opportunity_id="cpmm_rich_01", post_swap_base_reserve=D("1000"), post_swap_quote_reserve=D("204000"))
    res = evaluate_h14_backrun_arb(opp, NOW)
    assert res["action"] == "EXECUTE_BACKRUN"
    assert res["direction"] == "SELL_DEX_BUY_CEX"
    assert res["signed_dislocation_bp"] == D("200")
    assert res["net_profit_usd"] > D("0")
    # Verify numerical optimality
    x, y = D("1000"), D("204000")
    phi = D("1") - D("25") / D("10000")
    p_eff = D("200") * (D("1") + D("5") / D("10000"))
    dx_opt = res["optimal_base_size"]

    def _profit(dx: Decimal) -> Decimal:
        dy = (y * phi * dx) / (x + phi * dx)
        return dy - dx * p_eff

    assert _profit(dx_opt) > _profit(dx_opt * D("0.95"))
    assert _profit(dx_opt) > _profit(dx_opt * D("1.05"))


def test_h14_clmm_cheap_pool_backrun_restores_to_no_arb_boundary() -> None:
    opp = _mk_h14_clmm()
    res = evaluate_h14_backrun_arb(opp, NOW)
    assert res["action"] == "EXECUTE_BACKRUN"
    assert res["direction"] == "BUY_DEX_SELL_CEX"
    assert res["tick_boundary_capped"] is False
    # Post-backrun price should equal phi * p_eff_sell = 0.9995 * (200 * 0.9995) = 199.80005
    expected_px = (D("1") - D("0.0005")) * D("200") * (D("1") - D("0.0005"))
    assert abs(res["post_backrun_pool_price"] - expected_px) < D("0.0001")
    assert res["net_profit_usd"] > D("0")


def test_h14_clmm_rich_pool_backrun() -> None:
    opp = _mk_h14_clmm(opportunity_id="clmm_rich_01", post_swap_pool_price=D("204"))
    res = evaluate_h14_backrun_arb(opp, NOW)
    assert res["action"] == "EXECUTE_BACKRUN"
    assert res["direction"] == "SELL_DEX_BUY_CEX"
    expected_px = (D("200") * (D("1") + D("0.0005"))) / (D("1") - D("0.0005"))
    assert abs(res["post_backrun_pool_price"] - expected_px) < D("0.0001")
    assert res["net_profit_usd"] > D("0")


def test_h14_clmm_tick_boundary_caps_backrun_size() -> None:
    opp = _mk_h14_clmm(clmm_price_upper=D("197.5"))
    res = evaluate_h14_backrun_arb(opp, NOW)
    assert res["tick_boundary_capped"] is True
    assert res["post_backrun_pool_price"] == D("197.5")
    assert res["net_profit_usd"] > D("0")


def test_h14_max_notional_cap_enforced() -> None:
    cfg = H14BackrunConfig(max_notional_usd=D("500"))
    res_cpmm = evaluate_h14_backrun_arb(_mk_h14_cpmm(), NOW, cfg=cfg)
    assert res_cpmm["notional_capped"] is True
    assert res_cpmm["optimal_notional_usd"] == D("500.00")

    res_clmm = evaluate_h14_backrun_arb(_mk_h14_clmm(), NOW, cfg=cfg)
    assert res_clmm["notional_capped"] is True
    assert res_clmm["optimal_notional_usd"] == D("500.00")


def test_h14_small_dislocation_inside_fee_band_rejected_negative_ev() -> None:
    # 10 bp dislocation vs 25 bp pool fee + 5 bp hedge fee -> unprofitable
    opp = _mk_h14_cpmm(post_swap_quote_reserve=D("199800"))
    res = evaluate_h14_backrun_arb(opp, NOW)
    assert res["action"] == "REJECT_NEGATIVE_EV"
    assert res["direction"] == "NONE"
    assert res["optimal_notional_usd"] == D("0")
    assert res["reject_reason"] == "DISLOCATION_INSIDE_FEE_BAND"


def test_h14_gas_exceeds_gross_arb_rejected_negative_ev() -> None:
    opp = _mk_h14_cpmm(base_gas_usd=D("500"))
    res = evaluate_h14_backrun_arb(opp, NOW)
    assert res["action"] == "REJECT_NEGATIVE_EV"
    assert res["reject_reason"] == "GAS_EXCEEDS_GROSS_ARB"
    assert res["tip_usd"] == D("0")
    assert res["net_profit_usd"] < D("0")


def test_h14_min_tip_exceeds_pre_tip_profit_rejected_negative_ev() -> None:
    cfg = H14BackrunConfig(min_tip_usd=D("100"), max_tip_usd=D("500"))
    res = evaluate_h14_backrun_arb(_mk_h14_cpmm(), NOW, cfg=cfg)
    assert res["action"] == "REJECT_NEGATIVE_EV"
    assert res["reject_reason"] == "TIP_EXCEEDS_PRE_TIP_PROFIT"


def test_h14_jito_pga_max_tip_cap_enforced() -> None:
    # Large deep pool -> huge profit -> tip hits max_tip_usd cap
    opp = _mk_h14_cpmm(post_swap_base_reserve=D("50000"), post_swap_quote_reserve=D("9600000"))
    cfg = H14BackrunConfig(tip_share_bps=D("6000"), max_tip_usd=D("25"), max_notional_usd=D("200000"))
    res = evaluate_h14_backrun_arb(opp, NOW, cfg=cfg)
    assert res["action"] == "EXECUTE_BACKRUN"
    assert res["tip_capped"] is True
    assert res["tip_usd"] == D("25.00")


def test_h14_flash_loan_fee_reduces_net_profit_monotonically() -> None:
    zero_flash = evaluate_h14_backrun_arb(_mk_h14_cpmm(flash_loan_fee_bp=D("0")), NOW)
    with_flash = evaluate_h14_backrun_arb(_mk_h14_cpmm(flash_loan_fee_bp=D("9")), NOW)
    assert with_flash["flash_loan_fee_usd"] > D("0")
    assert with_flash["net_profit_usd"] < zero_flash["net_profit_usd"]
    assert with_flash["capital_required_usd"] == D("0")


def test_h14_below_min_net_profit_threshold_rejected() -> None:
    cfg = H14BackrunConfig(min_net_profit_usd=D("50"))
    res = evaluate_h14_backrun_arb(_mk_h14_cpmm(), NOW, cfg=cfg)
    assert res["action"] == "REJECT_BELOW_THRESHOLD"
    assert res["reject_reason"] == "NET_PROFIT_BELOW_MIN_USD"


def test_h14_non_backrun_frontrun_flag_fails_closed() -> None:
    with pytest.raises(MMSpeedHolesValidationError, match="is_backrun_only"):
        evaluate_h14_backrun_arb(_mk_h14_cpmm(is_backrun_only=False), NOW)


def test_h14_invalid_clmm_bounds_or_stale_ts_fail_closed() -> None:
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h14_backrun_arb(_mk_h14_clmm(clmm_price_lower=D("220"), clmm_price_upper=D("180")), NOW)
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h14_backrun_arb(_mk_h14_clmm(post_swap_pool_price=D("250")), NOW)
    with pytest.raises(MMSpeedHolesValidationError, match="stale"):
        evaluate_h14_backrun_arb(_mk_h14_cpmm(pool_ts_ms=NOW - 5_000), NOW)
    with pytest.raises(MMSpeedHolesValidationError, match="lookahead"):
        evaluate_h14_backrun_arb(_mk_h14_cpmm(cex_ts_ms=NOW + 10), NOW)


# ===========================================================================
# 5. H15 Cross-Chain Bridge-Congestion Gap (incl. dex_twins #276)
# ===========================================================================


def test_h15_profitable_congestion_gap_net_of_bridge_and_capital_cost() -> None:
    res = evaluate_h15_cross_chain_gap(_mk_h15(), NOW)
    assert res["action"] == "TRADE_CONGESTION_GAP"
    assert res["buy_venue"] == "ethereum"
    assert res["sell_venue"] == "arbitrum"
    assert res["gross_spread_bp"] == D("45")
    assert res["trade_fees_bp"] == D("2")
    # bridge 5 bp + fixed $2.50 / $10k (2.5 bp) + buffer 2 bp = 9.5 bp
    assert res["rebalance_fee_bp"] == D("9.5")
    assert res["dual_leg_capital_locked_usd"] == D("20000.00")
    assert res["dual_leg_capital_cost_bp"] > D("0")
    assert res["net_spread_bp"] == res["gross_spread_bp"] - res["total_cost_bp"]
    assert res["net_profit_usd"] > D("30")
    assert res["annualized_net_spread_pct"] > D("15")
    _assert_no_floats(res)


def test_h15_reverse_direction_buy_b_sell_a() -> None:
    ev = _mk_h15(venue_a_bid=D("1.0050"), venue_a_ask=D("1.0052"), venue_b_bid=D("0.9998"), venue_b_ask=D("1.0000"))
    res = evaluate_h15_cross_chain_gap(ev, NOW)
    assert res["action"] == "TRADE_CONGESTION_GAP"
    assert res["buy_venue"] == "arbitrum"
    assert res["sell_venue"] == "ethereum"
    assert res["gross_spread_bp"] == D("50")


def test_h15_higher_bridge_delay_increases_capital_cost_and_lowers_net_spread() -> None:
    fast = evaluate_h15_cross_chain_gap(_mk_h15(bridge_delay_min=D("30")), NOW)
    slow = evaluate_h15_cross_chain_gap(_mk_h15(bridge_delay_min=D("600")), NOW)
    assert slow["dual_leg_capital_cost_bp"] > fast["dual_leg_capital_cost_bp"]
    assert slow["dual_leg_capital_cost_usd"] > fast["dual_leg_capital_cost_usd"]
    assert slow["net_spread_bp"] < fast["net_spread_bp"]
    assert slow["annualized_net_spread_pct"] < fast["annualized_net_spread_pct"]


def test_h15_high_bridge_fee_flips_gap_to_negative_ev() -> None:
    res = evaluate_h15_cross_chain_gap(_mk_h15(bridge_fee_bp=D("50")), NOW)
    assert res["action"] == "REJECT_NEGATIVE_EV"
    assert res["reject_reason"] == "COSTS_EXCEED_GROSS_GAP"
    assert res["net_spread_bp"] < D("0")
    assert res["net_profit_usd"] < D("0")


def test_h15_bridge_paused_fails_closed_reject() -> None:
    res = evaluate_h15_cross_chain_gap(_mk_h15(bridge_paused=True), NOW)
    assert res["action"] == "REJECT_BRIDGE_PAUSED"
    assert res["reject_reason"] == "BRIDGE_CONGESTION_PAUSED"


def test_h15_excessive_bridge_delay_rejected() -> None:
    res = evaluate_h15_cross_chain_gap(_mk_h15(bridge_delay_min=D("1440")), NOW)
    assert res["action"] == "REJECT_EXCESSIVE_CONGESTION"
    assert res["reject_reason"] == "BRIDGE_DELAY_EXCEEDS_MAX"


def test_h15_dex_twins_trailing_basis_adjustment() -> None:
    # xyz:NVDA vs io:NVDA with 35 bp gross gap, 10 bp standing trailing basis -> 25 bp abnormal gap
    ev = _mk_h15(
        event_id="dex_twins_nvda",
        asset="NVDA",
        event_kind="dex_twins",
        venue_a="xyz",
        venue_b="io",
        venue_a_bid=D("139.98"),
        venue_a_ask=D("140.00"),
        venue_b_bid=D("140.49"),
        venue_b_ask=D("140.52"),
        venue_a_fee_bp=D("0.9"),
        venue_b_fee_bp=D("0.9"),
        bridge_delay_min=D("5"),
        bridge_fee_bp=D("0"),
        bridge_fixed_fee_usd=D("0"),
        trailing_basis_bp=D("10"),
    )
    res = evaluate_h15_cross_chain_gap(ev, NOW)
    assert res["event_kind"] == "dex_twins"
    assert res["action"] == "TRADE_CONGESTION_GAP"
    assert res["gross_spread_bp"] == D("25")


def test_h15_depth_cap_constrains_notional() -> None:
    ev = _mk_h15(venue_a_depth_usd=D("4000"), venue_b_depth_usd=D("100000"))
    cfg = H15GapConfig(target_notional_usd=D("10000"), max_depth_take_frac=D("0.50"))
    res = evaluate_h15_cross_chain_gap(ev, NOW, cfg=cfg)
    assert res["notional_usd"] == D("2000.00")
    assert res["dual_leg_capital_locked_usd"] == D("4000.00")


def test_h15_below_min_net_spread_threshold() -> None:
    ev = _mk_h15(venue_b_bid=D("1.0015"), venue_b_ask=D("1.0018"))
    res = evaluate_h15_cross_chain_gap(ev, NOW)
    assert res["net_spread_bp"] > D("0")
    assert res["action"] == "REJECT_BELOW_THRESHOLD"
    assert res["reject_reason"] == "NET_SPREAD_BELOW_MIN_BP"


def test_h15_invalid_inputs_fail_closed() -> None:
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h15_cross_chain_gap(_mk_h15(venue_a="ethereum", venue_b="ethereum"), NOW)
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h15_cross_chain_gap(_mk_h15(venue_a_bid=D("1.01"), venue_a_ask=D("1.00")), NOW)
    with pytest.raises(MMSpeedHolesValidationError, match="stale"):
        evaluate_h15_cross_chain_gap(_mk_h15(venue_a_ts_ms=NOW - 45_000), NOW)
    with pytest.raises(MMSpeedHolesValidationError, match="lookahead"):
        evaluate_h15_cross_chain_gap(_mk_h15(venue_b_ts_ms=NOW + 50), NOW)
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h15_cross_chain_gap(_mk_h15(event_kind="unknown_kind"), NOW)


# ===========================================================================
# 6. H16 Slow Prediction Markets (Strictly PUBLIC_OFFICIAL Sources Only)
# ===========================================================================


def test_h16_public_official_polymarket_buy_yes() -> None:
    res = evaluate_h16_slow_prediction_market(_mk_h16_obs(), _mk_h16_quote(), NOW)
    assert res["action"] == "BUY_YES"
    assert res["venue"] == "polymarket"
    assert res["source_visibility"] == "PUBLIC_OFFICIAL"
    assert res["hard_line_1_public_only_verified"] is True
    assert res["book_lag_ms"] == 500
    assert res["selected_net_edge"] > D("0.15")
    assert res["size_usd"] > D("0")
    assert res["size_usd"] <= D("500.00")
    assert res["expected_net_profit_usd"] > D("0")
    _assert_no_floats(res)


def test_h16_public_official_kalshi_buy_no() -> None:
    obs = _mk_h16_obs(
        feed_category="OFFICIAL_SPORTS_FEED",
        source_name="OFFICIAL_LEAGUE_BOXSCORE",
        fair_yes_prob=D("0.08"),  # NO fair = 0.92 vs no_ask 0.65
    )
    q = _mk_h16_quote(
        venue="kalshi",
        yes_bid=D("0.32"),
        yes_ask=D("0.35"),
        no_bid=D("0.63"),
        no_ask=D("0.65"),
    )
    res = evaluate_h16_slow_prediction_market(obs, q, NOW)
    assert res["action"] == "BUY_NO"
    assert res["venue"] == "kalshi"
    assert res["selected_net_edge"] > D("0.20")
    assert res["expected_net_profit_usd"] > D("0")


@pytest.mark.parametrize(
    "bad_visibility",
    [
        "NON_PUBLIC",
        "LEAKED",
        "INSIDER",
        "UNVERIFIED",
        "RUMOR",
        "PRIVATE_CHAT",
        "SOCIAL_UNVERIFIED",
        "public_official",
        "PUBLIC",
        "",
        None,
    ],
)
def test_h16_hard_line_1_rejects_non_public_or_unverified_sources(bad_visibility: Any) -> None:
    obs = _mk_h16_obs(source_visibility=bad_visibility)
    with pytest.raises(MMSpeedHolesValidationError, match="Hard Line 1"):
        evaluate_h16_slow_prediction_market(obs, _mk_h16_quote(), NOW)


def test_h16_hard_line_1_rejects_unverifiable_flag() -> None:
    obs = _mk_h16_obs(is_publicly_verifiable=False)
    with pytest.raises(MMSpeedHolesValidationError, match="Hard Line 1"):
        evaluate_h16_slow_prediction_market(obs, _mk_h16_quote(), NOW)


def test_h16_latency_decay_erodes_edge_monotonically() -> None:
    fast = evaluate_h16_slow_prediction_market(
        _mk_h16_obs(source_published_ts_ms=NOW - 500, source_observed_ts_ms=NOW - 300),
        _mk_h16_quote(),
        NOW,
    )
    slower = evaluate_h16_slow_prediction_market(
        _mk_h16_obs(source_published_ts_ms=NOW - 10_000, source_observed_ts_ms=NOW - 5_000),
        _mk_h16_quote(),
        NOW,
    )
    assert slower["latency_decay_cost"] > fast["latency_decay_cost"]
    assert slower["selected_net_edge"] < fast["selected_net_edge"]


def test_h16_small_edge_after_fee_and_decay_returns_no_trade() -> None:
    obs = _mk_h16_obs(fair_yes_prob=D("0.77"))  # yes_ask 0.75 + fee 0.01 + slip 0.005 + decay -> < min_net_edge 0.03
    res = evaluate_h16_slow_prediction_market(obs, _mk_h16_quote(), NOW)
    assert res["action"] == "NO_TRADE"
    assert res["reject_reason"] == "NET_EDGE_BELOW_MIN"
    assert res["size_usd"] == D("0")
    assert res["expected_net_profit_usd"] == D("0")


def test_h16_insufficient_liquidity_returns_no_trade() -> None:
    res = evaluate_h16_slow_prediction_market(
        _mk_h16_obs(),
        _mk_h16_quote(yes_ask_liquidity_usd=D("20")),
        NOW,
    )
    assert res["action"] == "NO_TRADE"
    assert res["reject_reason"] == "INSUFFICIENT_LIQUIDITY"
    assert res["size_usd"] == D("0")


def test_h16_liquidity_take_and_per_event_caps_enforced() -> None:
    cfg = H16SpeedConfig(bankroll_usd=D("500000"), per_event_cap_usd=D("300"), max_liquidity_take_frac=D("0.50"))
    cap_res = evaluate_h16_slow_prediction_market(_mk_h16_obs(), _mk_h16_quote(yes_ask_liquidity_usd=D("5000")), NOW, cfg=cfg)
    assert cap_res["size_usd"] == D("300.00")

    liq_res = evaluate_h16_slow_prediction_market(_mk_h16_obs(), _mk_h16_quote(yes_ask_liquidity_usd=D("200")), NOW, cfg=cfg)
    assert liq_res["size_usd"] == D("100.00")


def test_h16_causal_timestamps_and_staleness_fail_closed() -> None:
    with pytest.raises(MMSpeedHolesValidationError, match="causal"):
        evaluate_h16_slow_prediction_market(
            _mk_h16_obs(source_published_ts_ms=NOW - 500, source_observed_ts_ms=NOW - 600),
            _mk_h16_quote(),
            NOW,
        )
    with pytest.raises(MMSpeedHolesValidationError, match="lookahead"):
        evaluate_h16_slow_prediction_market(
            _mk_h16_obs(source_published_ts_ms=NOW + 100, source_observed_ts_ms=NOW + 200),
            _mk_h16_quote(),
            NOW,
        )
    with pytest.raises(MMSpeedHolesValidationError, match="stale"):
        evaluate_h16_slow_prediction_market(
            _mk_h16_obs(source_published_ts_ms=NOW - 60_000, source_observed_ts_ms=NOW - 1_000),
            _mk_h16_quote(),
            NOW,
        )
    with pytest.raises(MMSpeedHolesValidationError, match="stale"):
        evaluate_h16_slow_prediction_market(_mk_h16_obs(), _mk_h16_quote(book_ts_ms=NOW - 20_000), NOW)


def test_h16_invalid_market_venue_book_or_prob_fails_closed() -> None:
    with pytest.raises(MMSpeedHolesValidationError, match="mismatch"):
        evaluate_h16_slow_prediction_market(_mk_h16_obs(market_id="A"), _mk_h16_quote(market_id="B"), NOW)
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h16_slow_prediction_market(_mk_h16_obs(), _mk_h16_quote(venue="unlicensed_book"), NOW)
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h16_slow_prediction_market(_mk_h16_obs(), _mk_h16_quote(yes_bid=D("0.80"), yes_ask=D("0.75")), NOW)
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h16_slow_prediction_market(_mk_h16_obs(fair_yes_prob=D("1.05")), _mk_h16_quote(), NOW)
    with pytest.raises(MMSpeedHolesValidationError):
        evaluate_h16_slow_prediction_market(_mk_h16_obs(feed_category="PRIVATE_TIP"), _mk_h16_quote(), NOW)


# ===========================================================================
# 7. Unified Snapshot, Determinism & prefix_sha256 Causality Proof
# ===========================================================================


def test_unified_snapshot_deterministic_and_float_free() -> None:
    s1 = build_mm_and_speed_holes_snapshot(
        NOW,
        h3_markets=[_mk_h3(), _mk_h3(symbol="xyz:NVDA", venue="hyperliquid_xyz", profile="xyz_mm")],
        h14_opportunities=[_mk_h14_cpmm(), _mk_h14_clmm()],
        h15_events=[_mk_h15()],
        h16_pairs=[(_mk_h16_obs(), _mk_h16_quote())],
    )
    s2 = build_mm_and_speed_holes_snapshot(
        NOW,
        h3_markets=[_mk_h3(symbol="xyz:NVDA", venue="hyperliquid_xyz", profile="xyz_mm"), _mk_h3()],
        h14_opportunities=[_mk_h14_clmm(), _mk_h14_cpmm()],
        h15_events=[_mk_h15()],
        h16_pairs=[(_mk_h16_obs(), _mk_h16_quote())],
    )
    assert s1["snapshot_sha256"] == s2["snapshot_sha256"]
    assert len(s1["snapshot_sha256"]) == 64
    assert verify_snapshot_sha256(s1) is True
    assert s1["paper_shadow_only"] is True
    assert s1["live_order_capable"] is False
    assert all(s1["hard_line_1_invariants"].values())
    assert s1["summary"]["h3_markets_count"] == 2
    assert s1["summary"]["h14_actionable_count"] == 2
    assert s1["summary"]["h15_actionable_count"] == 1
    assert s1["summary"]["h16_actionable_count"] == 1
    _assert_no_floats(s1)


def test_verify_snapshot_sha256_detects_tampering() -> None:
    snap = build_mm_and_speed_holes_snapshot(
        NOW,
        h3_markets=[_mk_h3()],
        h14_opportunities=[_mk_h14_cpmm()],
        h15_events=[_mk_h15()],
        h16_pairs=[(_mk_h16_obs(), _mk_h16_quote())],
    )
    assert verify_snapshot_sha256(snap) is True

    tampered = copy.deepcopy(snap)
    tampered["summary"]["h14_actionable_count"] = 99
    assert verify_snapshot_sha256(tampered) is False

    bad_sig = copy.deepcopy(snap)
    bad_sig["snapshot_sha256"] = "0" * 64
    assert verify_snapshot_sha256(bad_sig) is False

    short_sig = copy.deepcopy(snap)
    short_sig["snapshot_sha256"] = "abc"
    assert verify_snapshot_sha256(short_sig) is False


def test_prove_causality_passes_on_default_timeline() -> None:
    proof = prove_causality()
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == 5
    assert proof["perturbations_checked"] == ("truncate", "shuffle", "reverse", "negate", "perturb")
    assert len(proof["prefix_sha256"]) == 5
    for cut, digest in proof["prefix_sha256"].items():
        assert isinstance(cut, int)
        assert isinstance(digest, str) and len(digest) == 64


def test_prove_causality_deterministic_across_seeds_and_cuts() -> None:
    p1 = prove_causality(cuts=[1, 3, 5], seed=42)
    p2 = prove_causality(cuts=[1, 3, 5], seed=99)
    assert p1["passed"] is True and p2["passed"] is True
    assert p1["prefix_sha256"] == p2["prefix_sha256"]


def test_prove_causality_detects_future_leaking_signal() -> None:
    timeline = build_offline_sample_timeline()

    def leaky_fn(seq: list[dict[str, Any]]) -> list[str]:
        base = causal_snapshot_series(seq)
        # Deliberately leak last frame's hash into frame 0!
        leaked = list(base)
        leaked[0] = f"{base[0]}|{base[-1]}"
        return leaked

    proof = prove_causality(timeline, cuts=[2, 4], seed=7, fn=leaky_fn)
    assert proof["passed"] is False
    assert proof["cut"] == 2
    assert proof["offending_index"] == 0
    assert proof["perturbation"] in ("truncate", "shuffle", "reverse", "negate", "perturb")


def test_causal_snapshot_series_rejects_empty_and_non_monotonic() -> None:
    with pytest.raises(MMSpeedHolesValidationError):
        causal_snapshot_series([])
    tl = build_offline_sample_timeline()
    inverted = [tl[1], tl[0]]
    with pytest.raises(MMSpeedHolesValidationError, match="non-decreasing"):
        causal_snapshot_series(inverted)

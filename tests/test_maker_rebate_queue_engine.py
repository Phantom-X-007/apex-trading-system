"""Comprehensive offline test suite for APEX Wave 13 Engine #2:
`apex.micro.maker_rebate_queue_engine`.

Covers:
  1. Static AST purity audit (pure Python stdlib only, zero network/file I/O,
     zero signing/key primitives) and constitutional PAPER_SHADOW_ONLY guards
     (`live=True` raises `PermissionError` everywhere).
  2. Venue maker/taker fee & VIP rebate profile honesty (`fee_schedule_verified`
     True ONLY for HL verified base tier; False for HL VIP & all non-HL CEX/Intafaced).
  3. Stoikov L1/L2 depth-weighted microprice & imbalance exact boundary identities
     and fail-closed rejections (empty, crossed, locked, NaN/Inf, unordered).
  4. Avellaneda-Stoikov post-only quoting: exact Decimal tick/lot rounding, strict
     non-crossing invariant (`quote_bid < best_ask`, `quote_ask > best_bid`),
     inventory skew direction, toxicity widening, $10 minimum notional, and
     inventory-cap reduce-only mode.
  5. Adverse-Selection Cancel Shield & fail-closed guards (VPIN >= 0.72,
     Hawkes >= 0.70, crossed book, NaN/Inf, UNKNOWN_TIMESTAMP, UNARRIVED_DATA,
     STALE_BOOK).
  6. Realistic FIFO queue-position fill simulator & markout decomposition
     (zero mid fills, zero fantasy 100% passive fills, queue-ahead & behind-touch
     monotonicity, latency cancel-before-sweep sensitivity, and strict monotonic
     PnL degradation under `cost_mult` and `toxicity_mult`).
  7. Mandatory GROUND_TRUTH §6.5 bit-for-bit prefix invariance lookahead
     shuffling test across backtest, quote series, truncation, and intrabar flows.
  8. Full `$200k` institutional summary: multi-venue comparison, 1x/1.5x/2x/3x
     stress ladders, `$100k -> $250M` queue-crowding + Almgren-Chriss capacity
     saturation, Purged WF OOS, DSR (`N=320`, `FIRM_SR_SD=0.91`), CSCV PBO,
     all 7 crypto crises shielded vs unshielded, and strict RFC-8259 `allow_nan=False`.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
import math
from pathlib import Path
from typing import List, Tuple

import pytest

from apex.micro.maker_rebate_queue_engine import (
    CANDIDATE_STATUS,
    CANONICAL_SEVEN_CRISES,
    EXECUTION_MODE,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    LIVE_ORDER_CAPABLE,
    MODE_ACTIVE_TWO_SIDED,
    MODE_CANCEL_TOXIC,
    MODE_REDUCE_ONLY_CAP,
    MODE_WIDENED_CAUTION,
    PAPER_SHADOW_ONLY,
    VENUE_MAKER_PROFILES,
    MakerBar,
    MakerQuoteConfig,
    annualize_funding_rate,
    build_maker_rebate_summary,
    compute_microprice_and_imbalance,
    compute_post_only_quote_series_causal,
    compute_post_only_quotes_causal,
    dumps_strict_json,
    get_venue_maker_profile,
    hl_tick,
    live_order_capable,
    make_synthetic_maker_bars,
    quantize_lot_size,
    quantize_post_only_price,
    require_paper_shadow_mode,
    run_lookahead_shuffling_test,
    run_maker_rebate_backtest,
    simulate_queue_fill_step,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "micro" / "maker_rebate_queue_engine.py"

ALLOWED_STDLIB_MODULES = frozenset(
    {
        "__future__",
        "dataclasses",
        "decimal",
        "hashlib",
        "itertools",
        "json",
        "math",
        "statistics",
        "typing",
    }
)


def _sample_book(
    mid: float = 3_000.0,
    half_spread: float = 1.0,
    tick: float = 0.01,
    bid_sizes: Tuple[float, ...] = (20.0, 25.0, 30.0),
    ask_sizes: Tuple[float, ...] = (20.0, 25.0, 30.0),
) -> Tuple[Tuple[Tuple[float, float], ...], Tuple[Tuple[float, float], ...]]:
    bb = round(mid - half_spread, 6)
    ba = round(mid + half_spread, 6)
    bids = tuple((round(bb - i * tick, 6), q) for i, q in enumerate(bid_sizes))
    asks = tuple((round(ba + i * tick, 6), q) for i, q in enumerate(ask_sizes))
    return bids, asks


# ---------------------------------------------------------------------------
# 1. Static Purity & Constitutional Safety
# ---------------------------------------------------------------------------


def test_module_is_strictly_pure_stdlib_with_zero_io_or_signing():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in {"open", "eval", "exec", "compile", "__import__"}

    assert imported <= ALLOWED_STDLIB_MODULES, f"unexpected non-stdlib imports: {imported - ALLOWED_STDLIB_MODULES}"
    assert "http://" not in source and "https://" not in source
    assert "PRIVATE_KEY" not in source and "HL_MAINNET_AGENT_KEY" not in source


def test_constitutional_constants_and_live_permission_error():
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert FIRM_REGISTRY_TRIALS == 320
    assert FIRM_SR_SD == pytest.approx(0.91)

    require_paper_shadow_mode(live=False)
    with pytest.raises(PermissionError):
        require_paper_shadow_mode(live=True)

    bids, asks = _sample_book()
    with pytest.raises(PermissionError):
        compute_post_only_quotes_causal(bids, asks, live=True)

    bars = make_synthetic_maker_bars(n_bars=24, seed=7)
    with pytest.raises(PermissionError):
        compute_post_only_quote_series_causal(bars, live=True)

    q = compute_post_only_quotes_causal(bids, asks)
    with pytest.raises(PermissionError):
        simulate_queue_fill_step(
            q,
            agg_buy_vol_usd=100_000.0,
            agg_sell_vol_usd=100_000.0,
            bid_queue_ahead_usd=50_000.0,
            ask_queue_ahead_usd=50_000.0,
            post_fill_mid_px=3_000.0,
            live=True,
        )

    with pytest.raises(PermissionError):
        run_maker_rebate_backtest(bars, live=True)

    with pytest.raises(PermissionError):
        build_maker_rebate_summary(200_000.0, n_bars=40, live=True)


# ---------------------------------------------------------------------------
# 2. Venue Fee & Rebate Profile Honesty
# ---------------------------------------------------------------------------


def test_venue_maker_profiles_honesty_and_funding_normalization():
    required_keys = {"hyperliquid", "hyperliquid_vip", "binance", "bybit", "okx", "intafaced"}
    assert required_keys <= set(VENUE_MAKER_PROFILES.keys())

    hl_base = VENUE_MAKER_PROFILES["hyperliquid"]
    assert hl_base.maker_fee_bp == pytest.approx(1.5)
    assert hl_base.taker_fee_bp == pytest.approx(4.5)
    assert hl_base.maker_rebate_bp == pytest.approx(-1.5)
    assert hl_base.roundtrip_taker_fee_drag_bp == pytest.approx(9.0)
    assert hl_base.fee_schedule_verified is True
    assert hl_base.vip_fee_schedule_verified is False
    assert hl_base.funding_interval_h == 1.0

    # Hyperliquid VIP & ALL non-HL CEX/Intafaced VIP rebate tiers MUST be explicitly unverified!
    for key in ("hyperliquid_vip", "binance", "bybit", "okx", "intafaced"):
        prof = get_venue_maker_profile(key)
        assert prof.fee_schedule_verified is False, f"{key} must be marked fee_schedule_verified=False"
        assert prof.vip_fee_schedule_verified is False
        assert prof.maker_fee_bp < 0.0, f"{key} VIP profile should carry negative fee (positive rebate)"
        assert prof.maker_rebate_bp == pytest.approx(-prof.maker_fee_bp)
        assert prof.min_order_usd >= 10.0

    for cex in ("binance", "bybit", "okx", "intafaced"):
        assert VENUE_MAKER_PROFILES[cex].order_path == "none"

    # Funding annualization matches GROUND_TRUTH §1.2: 0.0000125/hr (HL) == 0.0001/8h (Binance)
    assert annualize_funding_rate(0.0000125, 1.0) == pytest.approx(annualize_funding_rate(0.0001, 8.0))
    assert annualize_funding_rate(0.0000125, 1.0) == pytest.approx(0.1095)


# ---------------------------------------------------------------------------
# 3. Stoikov L1/L2 Microprice & Imbalance
# ---------------------------------------------------------------------------


def test_microprice_and_imbalance_identities_and_fail_closed_validation():
    # Balanced book -> I == 0, microprice == mid
    snap_bal = compute_microprice_and_imbalance(((99.90, 50.0),), ((100.10, 50.0),))
    assert snap_bal.imbalance == pytest.approx(0.0)
    assert snap_bal.microprice == pytest.approx(100.00)
    assert snap_bal.spread_bp == pytest.approx(20.0)

    # All bid liquidity -> I == +1, microprice == best_ask
    snap_pos = compute_microprice_and_imbalance(((99.90, 50.0),), ((100.10, 0.0),))
    assert snap_pos.imbalance == pytest.approx(1.0)
    assert snap_pos.microprice == pytest.approx(100.10)

    # All ask liquidity -> I == -1, microprice == best_bid
    snap_neg = compute_microprice_and_imbalance(((99.90, 0.0),), ((100.10, 50.0),))
    assert snap_neg.imbalance == pytest.approx(-1.0)
    assert snap_neg.microprice == pytest.approx(99.90)

    # Asymmetric L1: V_b=75, V_a=25 -> I=+0.5 -> microprice = 100.05
    snap_asym = compute_microprice_and_imbalance(((99.90, 75.0),), ((100.10, 25.0),))
    assert snap_asym.l1_imbalance == pytest.approx(0.5)
    assert snap_asym.microprice == pytest.approx(100.05)

    # L2 depth tilt shifts microprice upward even when L1 is balanced
    snap_l2 = compute_microprice_and_imbalance(
        ((99.90, 20.0), (99.80, 120.0), (99.70, 100.0)),
        ((100.10, 20.0), (100.20, 10.0), (100.30, 10.0)),
    )
    assert snap_l2.l1_imbalance == pytest.approx(0.0)
    assert snap_l2.l2_imbalance > 0.35
    assert snap_l2.mid_px < snap_l2.microprice <= snap_l2.best_ask

    # Fail-closed rejections
    invalid_cases = [
        ((), ((100.10, 10.0),)),  # empty bids
        (((99.90, 10.0),), ()),  # empty asks
        (((100.10, 10.0),), ((100.00, 10.0),)),  # crossed book
        (((100.00, 10.0),), ((100.00, 10.0),)),  # locked book
        (((float("nan"), 10.0),), ((100.10, 10.0),)),  # NaN price
        (((99.90, float("inf")),), ((100.10, 10.0),)),  # Inf size
        (((99.90, -5.0),), ((100.10, 10.0),)),  # negative size
        (((99.90, 0.0),), ((100.10, 0.0),)),  # zero liquidity
        (((99.80, 10.0), (99.90, 10.0)), ((100.10, 10.0),)),  # unordered bids
        (((99.90, 10.0),), ((100.20, 10.0), (100.10, 10.0))),  # unordered asks
    ]
    for bad_b, bad_a in invalid_cases:
        with pytest.raises(ValueError):
            compute_microprice_and_imbalance(bad_b, bad_a)


# ---------------------------------------------------------------------------
# 4. Post-Only Non-Crossing, Exact Tick/Lot Rounding & Inventory Reduce-Only Cap
# ---------------------------------------------------------------------------


def test_post_only_non_crossing_exact_tick_lot_and_inventory_skew():
    tick = 0.05
    lot = 0.01
    # Test tight 1-tick spread AND normal spread across extreme inventory skews
    for spread_ticks in (1, 2, 10, 40):
        bb = 3_000.00
        ba = round(bb + spread_ticks * tick, 4)
        bids = ((bb, 30.0), (bb - tick, 40.0))
        asks = ((ba, 30.0), (ba + tick, 40.0))
        for inv in (-65_000.0, -35_000.0, 0.0, 35_000.0, 65_000.0):
            dec = compute_post_only_quotes_causal(
                bids,
                asks,
                inventory_usd=inv,
                max_inventory_usd=70_000.0,
                quote_size_usd=15_000.0,
                vpin=0.22,
                hawkes_intensity=0.18,
                tick_size=tick,
                lot_size=lot,
            )
            assert dec.mode in (MODE_ACTIVE_TWO_SIDED, MODE_WIDENED_CAUTION)
            assert dec.bid_active and dec.ask_active
            assert dec.quote_bid_px is not None and dec.quote_ask_px is not None
            # Strict post-only non-crossing invariants
            assert dec.quote_bid_px < ba
            assert dec.quote_ask_px > bb
            assert dec.quote_bid_px < dec.quote_ask_px
            # Exact Decimal tick & lot divisibility (zero floating drift)
            t_dec = Decimal(str(tick))
            l_dec = Decimal(str(lot))
            assert Decimal(str(dec.quote_bid_px)) % t_dec == Decimal("0")
            assert Decimal(str(dec.quote_ask_px)) % t_dec == Decimal("0")
            assert Decimal(str(dec.bid_size_base)) % l_dec == Decimal("0")
            assert Decimal(str(dec.ask_size_base)) % l_dec == Decimal("0")

    # Avellaneda-Stoikov inventory skew direction
    bids, asks = _sample_book(mid=3_000.0, half_spread=1.5, tick=0.01)
    q_flat = compute_post_only_quotes_causal(bids, asks, inventory_usd=0.0, max_inventory_usd=60_000.0, tick_size=0.01)
    q_long = compute_post_only_quotes_causal(bids, asks, inventory_usd=45_000.0, max_inventory_usd=60_000.0, tick_size=0.01)
    q_short = compute_post_only_quotes_causal(bids, asks, inventory_usd=-45_000.0, max_inventory_usd=60_000.0, tick_size=0.01)
    assert q_long.reservation_price < q_flat.reservation_price < q_short.reservation_price
    assert q_long.quote_bid_px <= q_flat.quote_bid_px <= q_short.quote_bid_px
    assert q_long.quote_ask_px <= q_flat.quote_ask_px <= q_short.quote_ask_px

    # Toxicity widening monotonicity (VPIN & Hawkes)
    q_calm = compute_post_only_quotes_causal(bids, asks, vpin=0.15, hawkes_intensity=0.10, tick_size=0.01)
    q_mid = compute_post_only_quotes_causal(bids, asks, vpin=0.45, hawkes_intensity=0.35, tick_size=0.01)
    q_high = compute_post_only_quotes_causal(bids, asks, vpin=0.65, hawkes_intensity=0.60, tick_size=0.01)
    assert q_calm.optimal_half_spread_bp < q_mid.optimal_half_spread_bp < q_high.optimal_half_spread_bp
    assert q_high.mode == MODE_WIDENED_CAUTION

    # Direct quantizer edge tests & HL 5-sig-fig tick rule
    assert hl_tick(3_000.0) == pytest.approx(0.1)
    assert hl_tick(95_000.0) == pytest.approx(1.0)
    assert quantize_post_only_price("bid", 100.15, 100.00, 100.05, 0.01) == pytest.approx(100.04)
    assert quantize_post_only_price("ask", 99.95, 100.00, 100.05, 0.01) == pytest.approx(100.01)
    assert quantize_lot_size(1.2399, 0.01) == pytest.approx(1.23)


def test_inventory_cap_breach_enforces_reduce_only_side():
    bids, asks = _sample_book(mid=3_000.0, half_spread=1.0, tick=0.01)

    # Long cap breach -> bid pulled, ONLY reduce-only ask active
    long_cap = compute_post_only_quotes_causal(
        bids,
        asks,
        inventory_usd=65_000.0,
        max_inventory_usd=60_000.0,
        quote_size_usd=20_000.0,
        vpin=0.25,
        hawkes_intensity=0.20,
        tick_size=0.01,
    )
    assert long_cap.mode == MODE_REDUCE_ONLY_CAP
    assert long_cap.cancel_reason == "INVENTORY_CAP_LONG"
    assert long_cap.bid_active is False
    assert long_cap.quote_bid_px is None
    assert long_cap.bid_size_base == 0.0
    assert long_cap.ask_active is True
    assert long_cap.ask_reduce_only is True
    assert long_cap.quote_ask_px is not None and long_cap.quote_ask_px > long_cap.best_bid
    assert long_cap.ask_notional_usd <= 20_000.0 + 1e-6

    # Short cap breach -> ask pulled, ONLY reduce-only bid active
    short_cap = compute_post_only_quotes_causal(
        bids,
        asks,
        inventory_usd=-60_000.0,
        max_inventory_usd=60_000.0,
        quote_size_usd=20_000.0,
        vpin=0.25,
        hawkes_intensity=0.20,
        tick_size=0.01,
    )
    assert short_cap.mode == MODE_REDUCE_ONLY_CAP
    assert short_cap.cancel_reason == "INVENTORY_CAP_SHORT"
    assert short_cap.ask_active is False
    assert short_cap.quote_ask_px is None
    assert short_cap.ask_size_base == 0.0
    assert short_cap.bid_active is True
    assert short_cap.bid_reduce_only is True
    assert short_cap.quote_bid_px is not None and short_cap.quote_bid_px < short_cap.best_ask

    # Below $10 minimum notional pulls quote safely
    dust = compute_post_only_quotes_causal(
        bids,
        asks,
        inventory_usd=0.0,
        max_inventory_usd=60_000.0,
        quote_size_usd=5.0,
        tick_size=0.01,
    )
    assert dust.mode == MODE_CANCEL_TOXIC
    assert dust.bid_active is False and dust.ask_active is False


# ---------------------------------------------------------------------------
# 5. Adverse-Selection Cancel Shield & Fail-Closed Guards
# ---------------------------------------------------------------------------


def test_toxic_cancel_shield_and_fail_closed_edge_cases():
    bids, asks = _sample_book(mid=3_000.0, half_spread=1.0, tick=0.01)

    # High VPIN >= 0.72 -> CANCEL_TOXIC
    c_vpin = compute_post_only_quotes_causal(bids, asks, vpin=0.72, hawkes_intensity=0.20)
    assert c_vpin.mode == MODE_CANCEL_TOXIC
    assert c_vpin.cancel_reason == "TOXIC_VPIN"
    assert not c_vpin.bid_active and not c_vpin.ask_active
    assert c_vpin.bid_size_base == 0.0 and c_vpin.ask_size_base == 0.0

    # High Hawkes >= 0.70 -> CANCEL_TOXIC
    c_hawkes = compute_post_only_quotes_causal(bids, asks, vpin=0.30, hawkes_intensity=0.70)
    assert c_hawkes.mode == MODE_CANCEL_TOXIC
    assert c_hawkes.cancel_reason == "TOXIC_HAWKES"
    assert not c_hawkes.bid_active and not c_hawkes.ask_active

    # Both high VPIN + inventory cap breach -> toxic shield takes priority (pulls BOTH sides!)
    c_both = compute_post_only_quotes_causal(
        bids, asks, inventory_usd=80_000.0, max_inventory_usd=60_000.0, vpin=0.80, hawkes_intensity=0.85
    )
    assert c_both.mode == MODE_CANCEL_TOXIC
    assert c_both.cancel_reason == "TOXIC_VPIN_AND_HAWKES"
    assert not c_both.bid_active and not c_both.ask_active

    # Crossed book (spread_bp <= 0) -> CANCEL_TOXIC
    crossed_b = ((3_002.0, 20.0),)
    crossed_a = ((3_000.0, 20.0),)
    c_cross = compute_post_only_quotes_causal(crossed_b, crossed_a)
    assert c_cross.mode == MODE_CANCEL_TOXIC
    assert not c_cross.bid_active and not c_cross.ask_active

    # NaN / Inf inputs -> fail-closed CANCEL_TOXIC + still strict RFC-8259 JSON serializable
    for kwargs in (
        {"vpin": float("nan")},
        {"hawkes_intensity": float("inf")},
        {"inventory_usd": float("nan")},
        {"volatility": float("-inf")},
    ):
        c_nan = compute_post_only_quotes_causal(bids, asks, **kwargs)
        assert c_nan.mode == MODE_CANCEL_TOXIC
        assert c_nan.cancel_reason == "NON_FINITE_INPUT"
        assert not c_nan.bid_active and not c_nan.ask_active
        json.dumps(c_nan.to_dict(), allow_nan=False)

    # Non-monotonic timestamp / unarrived / stale quote -> fail-closed
    c_nonmono = compute_post_only_quotes_causal(bids, asks, event_ms=1000, prev_event_ms=2000)
    assert c_nonmono.mode == MODE_CANCEL_TOXIC and c_nonmono.cancel_reason == "UNKNOWN_TIMESTAMP"

    c_unarrived = compute_post_only_quotes_causal(bids, asks, event_ms=1000, recv_ms=1500, decision_ms=1200)
    assert c_unarrived.mode == MODE_CANCEL_TOXIC and c_unarrived.cancel_reason == "UNARRIVED_DATA"

    c_stale = compute_post_only_quotes_causal(bids, asks, event_ms=1000, recv_ms=1020, decision_ms=60_000)
    assert c_stale.mode == MODE_CANCEL_TOXIC and c_stale.cancel_reason == "STALE_BOOK"


# ---------------------------------------------------------------------------
# 6. Realistic FIFO Queue-Position Fill Simulator & Markout Monotonicity
# ---------------------------------------------------------------------------


def test_fifo_queue_fills_no_mid_fills_and_realistic_adverse_selection():
    bids, asks = _sample_book(mid=3_000.0, half_spread=1.2, tick=0.01)
    quote = compute_post_only_quotes_causal(
        bids,
        asks,
        inventory_usd=0.0,
        max_inventory_usd=60_000.0,
        quote_size_usd=20_000.0,
        vpin=0.22,
        hawkes_intensity=0.18,
        venue="hyperliquid_vip",
        tick_size=0.01,
    )
    assert quote.bid_active and quote.ask_active

    # Zero aggressive volume -> ZERO passive fills (no fantasy 100% fills!)
    empty_fill = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=0.0,
        bid_queue_ahead_usd=80_000.0,
        ask_queue_ahead_usd=80_000.0,
        post_fill_mid_px=3_000.0,
    )
    assert empty_fill.total_fill_usd == 0.0
    assert not empty_fill.bid_filled and not empty_fill.ask_filled

    # Volume well below queue ahead (< 55% of eff_queue_ahead) -> ZERO fills!
    small_vol = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=10_000.0,
        agg_sell_vol_usd=10_000.0,
        bid_queue_ahead_usd=100_000.0,
        ask_queue_ahead_usd=100_000.0,
        post_fill_mid_px=3_000.0,
    )
    assert small_vol.total_fill_usd == 0.0

    # Sufficient aggressive volume clears queue ahead -> passive fill strictly at quote_px (NEVER mid!)
    fill_flat = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=250_000.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=3_000.0,
        venue="hyperliquid_vip",
    )
    assert fill_flat.bid_filled and fill_flat.ask_filled
    assert fill_flat.bid_fill_px == quote.quote_bid_px
    assert fill_flat.ask_fill_px == quote.quote_ask_px
    assert fill_flat.bid_fill_px < quote.mid_px < fill_flat.ask_fill_px
    assert fill_flat.spread_capture_bp > 0.0
    assert fill_flat.maker_rebate_bp == pytest.approx(0.30)
    assert fill_flat.adverse_selection_markout_bp > 0.0
    assert fill_flat.net_edge_bp == pytest.approx(
        fill_flat.spread_capture_bp
        + fill_flat.maker_rebate_bp
        - fill_flat.adverse_selection_markout_bp
        - fill_flat.infra_friction_bp,
        abs=1e-3,
    )

    # Adverse price drop right after bid fill incurs strictly higher adverse-selection markout!
    fill_adverse = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=2_970.0,
        intrabar_low_px=2_965.0,
        venue="hyperliquid_vip",
    )
    fill_calm_bid = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=3_000.0,
        venue="hyperliquid_vip",
    )
    assert fill_adverse.adverse_selection_markout_bp > fill_calm_bid.adverse_selection_markout_bp
    assert fill_adverse.net_edge_bp < fill_calm_bid.net_edge_bp

    # Higher latency strictly lowers cancel-before-sweep probability and worsens adverse selection
    fast = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=250_000.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=3_000.0,
        latency_ms=5.0,
    )
    slow = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=250_000.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=3_000.0,
        latency_ms=120.0,
    )
    assert fast.cancel_before_sweep_prob > slow.cancel_before_sweep_prob
    assert slow.adverse_selection_markout_bp > fast.adverse_selection_markout_bp

    # NaN / Inf rejection in fill simulator
    with pytest.raises(ValueError):
        simulate_queue_fill_step(
            quote,
            agg_buy_vol_usd=float("nan"),
            agg_sell_vol_usd=100_000.0,
            bid_queue_ahead_usd=50_000.0,
            ask_queue_ahead_usd=50_000.0,
            post_fill_mid_px=3_000.0,
        )


def test_cost_mult_and_toxicity_mult_monotonically_degrade_net_pnl():
    bars = make_synthetic_maker_bars(n_bars=240, seed=20261122)

    # Monotonic degradation across cost_mult on BOTH rebate tier (hyperliquid_vip) AND fee tier (hyperliquid)
    for venue_id in ("hyperliquid_vip", "hyperliquid"):
        pnls = [
            run_maker_rebate_backtest(bars, venue=venue_id, cost_mult=m)["capital"]["net_pnl_usd"]
            for m in (1.0, 1.5, 2.0, 3.0)
        ]
        assert pnls[0] > pnls[1] > pnls[2] > pnls[3], f"cost_mult not strictly degrading on {venue_id}: {pnls}"

    # Monotonic degradation across toxicity_mult
    tox_results = [
        run_maker_rebate_backtest(bars, venue="hyperliquid_vip", toxicity_mult=t)
        for t in (1.0, 1.5, 2.0, 3.0)
    ]
    tox_pnls = [r["capital"]["net_pnl_usd"] for r in tox_results]
    tox_as_bp = [r["markout_decomposition"]["adverse_selection_markout_bp"] for r in tox_results]
    assert tox_pnls[0] > tox_pnls[1] > tox_pnls[2] > tox_pnls[3]
    assert tox_as_bp[0] < tox_as_bp[1] < tox_as_bp[2] < tox_as_bp[3]


# ---------------------------------------------------------------------------
# 7. Mandatory Bit-for-Bit Lookahead Shuffling Invariance Proof
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cutoff_frac", [0.25, 0.50, 0.75])
def test_lookahead_shuffling_bit_for_bit_prefix_invariance(cutoff_frac: float):
    bars = make_synthetic_maker_bars(n_bars=120, seed=99)
    cut = int(len(bars) * cutoff_frac)
    audit = run_lookahead_shuffling_test(bars, venue="hyperliquid_vip", cutoff_idx=cut, seed=12345)

    assert audit["passed"] is True
    assert audit["backtest_shuffle_mismatches"] == 0
    assert audit["backtest_truncation_mismatches"] == 0
    assert audit["quote_shuffle_mismatches"] == 0
    assert audit["intrabar_quote_mismatch"] == 0
    assert audit["total_mismatches"] == 0
    assert audit["checked_prefix_bars"] == cut + 1
    assert len(audit["prefix_sha256_16"]) == 16


# ---------------------------------------------------------------------------
# 8. Backtest Resilience, Full Summary, Capacity, DSR/PBO, 7 Crises & Strict JSON
# ---------------------------------------------------------------------------


def test_backtest_fails_closed_on_corrupted_bars_without_nan_leak():
    bars = make_synthetic_maker_bars(n_bars=40, seed=55)
    # Inject 3 corrupted bars: NaN VPIN, crossed book, and non-monotonic timestamp
    b10 = bars[10]
    bars[10] = MakerBar(
        bar_open_ms=b10.bar_open_ms,
        bar_duration_ms=b10.bar_duration_ms,
        arrival_ms=b10.arrival_ms,
        bids=b10.bids,
        asks=b10.asks,
        vpin=float("nan"),
        hawkes_intensity=b10.hawkes_intensity,
        bid_queue_ahead_usd=b10.bid_queue_ahead_usd,
        ask_queue_ahead_usd=b10.ask_queue_ahead_usd,
        agg_buy_vol_usd=b10.agg_buy_vol_usd,
        agg_sell_vol_usd=b10.agg_sell_vol_usd,
        close_mid_px=b10.close_mid_px,
        high_px=b10.high_px,
        low_px=b10.low_px,
    )
    b15 = bars[15]
    bars[15] = MakerBar(
        bar_open_ms=b15.bar_open_ms,
        bar_duration_ms=b15.bar_duration_ms,
        arrival_ms=b15.arrival_ms,
        bids=((3_005.0, 20.0),),
        asks=((3_000.0, 20.0),),
        vpin=0.20,
        hawkes_intensity=0.15,
        bid_queue_ahead_usd=b15.bid_queue_ahead_usd,
        ask_queue_ahead_usd=b15.ask_queue_ahead_usd,
        agg_buy_vol_usd=b15.agg_buy_vol_usd,
        agg_sell_vol_usd=b15.agg_sell_vol_usd,
        close_mid_px=b15.close_mid_px,
        high_px=b15.high_px,
        low_px=b15.low_px,
    )
    b20 = bars[20]
    bars[20] = MakerBar(
        bar_open_ms=bars[19].bar_open_ms - 1_000,
        bar_duration_ms=b20.bar_duration_ms,
        arrival_ms=bars[19].bar_open_ms - 960,
        bids=b20.bids,
        asks=b20.asks,
        vpin=0.20,
        hawkes_intensity=0.15,
        bid_queue_ahead_usd=b20.bid_queue_ahead_usd,
        ask_queue_ahead_usd=b20.ask_queue_ahead_usd,
        agg_buy_vol_usd=b20.agg_buy_vol_usd,
        agg_sell_vol_usd=b20.agg_sell_vol_usd,
        close_mid_px=b20.close_mid_px,
        high_px=b20.high_px,
        low_px=b20.low_px,
    )

    res = run_maker_rebate_backtest(bars, venue="hyperliquid_vip")
    for idx in (10, 15, 20):
        rec = res["records"][idx]
        assert rec["mode"] == MODE_CANCEL_TOXIC
        assert rec["bid_fill_usd"] == 0.0 and rec["ask_fill_usd"] == 0.0

    # Entire result serializes strictly with allow_nan=False
    serialized = json.dumps(res, allow_nan=False)
    assert "NaN" not in serialized and "Infinity" not in serialized


def test_full_maker_rebate_summary_benchmark_and_strict_json():
    summary = build_maker_rebate_summary(starting_capital_usd=200_000.0)
    summary_repeat = build_maker_rebate_summary(starting_capital_usd=200_000.0)

    # Bit-for-bit deterministic replay
    assert summary["summary_sha256"] == summary_repeat["summary_sha256"]
    assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary["live_order_capable"] is False

    # Governance honesty flags
    gov = summary["governance_invariants"]
    assert gov["pure_stdlib_only"] is True
    assert gov["no_mid_fills"] is True
    assert gov["no_fantasy_100pct_passive_fills"] is True
    assert gov["vip_fee_schedules_explicitly_unverified"] is True
    assert gov["hl_base_tier_verified"] is True

    # Baseline beats taker counterfactual & stays realistic (no unproven Sharpe >= 3.0)
    base = summary["baseline_backtest"]
    assert base["capital"]["net_pnl_usd"] > 0.0
    assert base["capital"]["net_pnl_usd"] > base["capital"]["taker_counterfactual_net_pnl_usd"]
    assert base["capital"]["taker_counterfactual_net_pnl_usd"] < 0.0
    assert base["markout_decomposition"]["net_edge_bp"] > 0.0
    assert base["markout_decomposition"]["adverse_selection_markout_bp"] > 0.0
    assert base["microstructure_telemetry"]["fill_rate"] < 0.90
    assert base["sharpe_skepticism_flag"] is False

    # Verified HL base (+1.5 bp maker fee) strictly underperforms unverified VIP rebate tiers
    vc = summary["venue_comparison"]
    assert vc["hyperliquid"]["fee_schedule_verified"] is True
    assert vc["hyperliquid_vip"]["fee_schedule_verified"] is False
    assert vc["hyperliquid_vip"]["net_pnl_usd"] > vc["hyperliquid"]["net_pnl_usd"]
    assert vc["binance"]["net_edge_bp"] > vc["hyperliquid"]["net_edge_bp"]

    # Stress ladders strictly monotonic
    c_ladder = summary["cost_stress_ladder"]
    assert [x["cost_mult"] for x in c_ladder] == [1.0, 1.5, 2.0, 3.0]
    assert c_ladder[0]["net_pnl_usd"] > c_ladder[1]["net_pnl_usd"] > c_ladder[2]["net_pnl_usd"] > c_ladder[3]["net_pnl_usd"]

    t_ladder = summary["toxicity_stress_ladder"]
    assert [x["toxicity_mult"] for x in t_ladder] == [1.0, 1.5, 2.0, 3.0]
    assert t_ladder[0]["net_pnl_usd"] > t_ladder[1]["net_pnl_usd"] > t_ladder[2]["net_pnl_usd"] > t_ladder[3]["net_pnl_usd"]

    # Realistic AUM capacity saturation ($100k -> $250M)
    tiers = summary["capacity_scaling"]["tiers"]
    assert tiers[0]["aum_usd"] == 100_000.0
    assert tiers[-1]["aum_usd"] == 250_000_000.0
    for i in range(len(tiers) - 1):
        assert tiers[i]["queue_fill_efficiency"] > tiers[i + 1]["queue_fill_efficiency"]
        assert tiers[i]["almgren_chriss_impact_bp"] < tiers[i + 1]["almgren_chriss_impact_bp"]
    assert tiers[-1]["net_sharpe"] < tiers[0]["net_sharpe"]
    assert tiers[-1]["above_target_sharpe"] is False

    # Purged WF OOS, DSR (N=320, FIRM_SR_SD=0.91), CSCV PBO
    wf = summary["purged_walk_forward_oos"]
    assert wf["n_folds"] == 5
    assert wf["embargo_bars"] == 6
    assert wf["mean_oos_sharpe"] > 0.0

    dsr = summary["dsr_discipline"]
    assert dsr["n_trials"] == 320.0
    assert dsr["firm_sr_sd"] == pytest.approx(0.91)
    assert 0.0 <= dsr["dsr"] <= 1.0
    assert 0.0 <= dsr["psr"] <= 1.0

    pbo = summary["cscv_pbo"]
    assert pbo["n_combinations"] == 70
    assert 0.0 <= pbo["pbo"] <= 1.0

    # All 7 historical crypto crises strictly protected by Cancel Shield
    crises = summary["seven_crisis_stress"]
    assert crises["n_crises"] == 7
    assert set(crises["crises"].keys()) == set(CANONICAL_SEVEN_CRISES)
    assert crises["all_crises_protected"] is True
    for cid in CANONICAL_SEVEN_CRISES:
        c = crises["crises"][cid]
        assert c["cancel_shield_effective"] is True
        assert c["shielded_cancel_toxic_bars"] > 0
        assert c["shielded_max_drawdown"] < c["unshielded_max_drawdown"]

    # Lookahead audit passed
    assert summary["lookahead_audit"]["passed"] is True
    assert summary["lookahead_audit"]["total_mismatches"] == 0

    # Strict RFC-8259 allow_nan=False JSON check (positive + negative test)
    raw_json = dumps_strict_json(summary)
    parsed = json.loads(raw_json)
    assert parsed["summary_sha256"] == summary["summary_sha256"]
    with pytest.raises(ValueError):
        dumps_strict_json({"bad": float("nan")})
    with pytest.raises(ValueError):
        dumps_strict_json({"bad": float("inf")})

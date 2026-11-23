"""Comprehensive offline test suite for APEX Wave 13 Engine #2:
`apex.micro.maker_rebate_queue_engine`.

Covers:
  1. Static AST purity audit (pure Python stdlib only, zero network/file I/O,
     zero signing/key primitives) and constitutional PAPER_SHADOW_ONLY guards
     (`live=True` raises `PermissionError` everywhere).
  2. Venue maker/taker fee & VIP rebate profile honesty (`fee_schedule_verified`
     False across ALL venues including Hyperliquid base tier per GROUND_TRUTH.md §1.1
     and `apex/venue_profiles.py`, as well as HL VIP & all non-HL CEX/Intafaced).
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
from apex.trials import REGISTRY_TRIALS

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
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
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
    assert FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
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
    assert hl_base.fee_schedule_verified is False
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
        intrabar_low_px=2_990.0,
        intrabar_high_px=3_010.0,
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
        intrabar_high_px=3_002.0,
        venue="hyperliquid_vip",
    )
    fill_calm_bid = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=3_000.0,
        intrabar_low_px=2_990.0,
        intrabar_high_px=3_002.0,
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
        intrabar_low_px=2_990.0,
        intrabar_high_px=3_010.0,
        latency_ms=5.0,
    )
    slow = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=250_000.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=3_000.0,
        intrabar_low_px=2_990.0,
        intrabar_high_px=3_010.0,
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
    assert gov["all_fee_schedules_explicitly_unverified"] is True
    assert gov["hl_base_tier_verified"] is False

    # Baseline beats taker counterfactual & stays realistic (no unproven Sharpe >= 3.0)
    base = summary["baseline_backtest"]
    assert base["capital"]["net_pnl_usd"] > 0.0
    assert base["capital"]["net_pnl_usd"] > base["capital"]["taker_counterfactual_net_pnl_usd"]
    assert base["capital"]["taker_counterfactual_net_pnl_usd"] < 0.0
    assert base["markout_decomposition"]["net_edge_bp"] > 0.0
    assert base["markout_decomposition"]["adverse_selection_markout_bp"] > 0.0
    assert base["microstructure_telemetry"]["fill_rate"] < 0.90
    assert base["sharpe_skepticism_flag"] is False

    # Unverified HL base (+1.5 bp maker fee) strictly underperforms unverified VIP rebate tiers
    vc = summary["venue_comparison"]
    assert vc["hyperliquid"]["fee_schedule_verified"] is False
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
    assert dsr["n_trials"] == REGISTRY_TRIALS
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


# ---------------------------------------------------------------------------
# 9. Standalone Audit Regression Tests (Findings #4, #5, #20)
# ---------------------------------------------------------------------------


def test_regression_finding20_hl_base_fee_schedule_unverified_matches_canonical_profiles():
    from apex import venue_profiles as canonical_vp

    # Canonical apex/venue_profiles.py has no verified fee entry for hyperliquid
    hl_unverified_fields = canonical_vp.unverified("hyperliquid")
    assert "maker_bp" in hl_unverified_fields
    assert "taker_bp" in hl_unverified_fields

    # Maker engine profile MUST agree: fee_schedule_verified is False for HL base and all tiers
    hl_prof = VENUE_MAKER_PROFILES["hyperliquid"]
    assert hl_prof.fee_schedule_verified is False
    assert hl_prof.vip_fee_schedule_verified is False
    for name, prof in VENUE_MAKER_PROFILES.items():
        assert prof.fee_schedule_verified is False, f"{name} must have fee_schedule_verified=False"


def test_regression_finding4_close_mid_drop_never_retroactively_cancels_maker_fills():
    bids, asks = _sample_book(mid=3_000.0, half_spread=1.2, tick=0.01)
    cfg = MakerQuoteConfig(cancel_before_sweep_enabled=True)

    # Test BOTH calm (vpin=0.20) AND elevated-caution (vpin=0.60, hawkes=0.58) bars —
    # previously elevated-caution inspected `close_mid` to shrink fills on adverse drops!
    for vpin_val, hawkes_val in ((0.20, 0.15), (0.60, 0.58)):
        quote = compute_post_only_quotes_causal(
            bids,
            asks,
            inventory_usd=0.0,
            max_inventory_usd=60_000.0,
            quote_size_usd=20_000.0,
            vpin=vpin_val,
            hawkes_intensity=hawkes_val,
            venue="hyperliquid_vip",
            cfg=cfg,
            tick_size=0.01,
        )
        assert quote.bid_active and quote.ask_active

        # Evaluate across flat, mild drop, -15% crash, and +15% rally close_mid values
        # holding the traded range [intrabar_low_px, intrabar_high_px] fixed
        # (both in full-excess FIFO regime AND in partial queue-churn regime!)
        for agg_sell, agg_buy in ((220_000.0, 220_000.0), (50_000.0, 50_000.0)):
            ref = simulate_queue_fill_step(
                quote,
                agg_buy_vol_usd=agg_buy,
                agg_sell_vol_usd=agg_sell,
                bid_queue_ahead_usd=60_000.0,
                ask_queue_ahead_usd=60_000.0,
                post_fill_mid_px=3_000.0,
                intrabar_low_px=2_550.0,
                intrabar_high_px=3_450.0,
                venue="hyperliquid_vip",
                cfg=cfg,
            )
            for alt_close in (2_970.0, 2_550.0, 3_450.0):
                alt = simulate_queue_fill_step(
                    quote,
                    agg_buy_vol_usd=agg_buy,
                    agg_sell_vol_usd=agg_sell,
                    bid_queue_ahead_usd=60_000.0,
                    ask_queue_ahead_usd=60_000.0,
                    post_fill_mid_px=alt_close,
                    intrabar_low_px=2_550.0,
                    intrabar_high_px=3_450.0,
                    venue="hyperliquid_vip",
                    cfg=cfg,
                )
                assert alt.bid_fill_qty == ref.bid_fill_qty
                assert alt.ask_fill_qty == ref.ask_fill_qty
                assert alt.bid_fill_usd == ref.bid_fill_usd
                assert alt.ask_fill_usd == ref.ask_fill_usd
                assert alt.bid_fill_prob == ref.bid_fill_prob
                assert alt.ask_fill_prob == ref.ask_fill_prob

    # Explicit timestamped cancel-ack race on elevated toxicity:
    # trade arriving BEFORE cancel ack MUST stand; cancel ack BEFORE trade cancels cleanly.
    q_elev = compute_post_only_quotes_causal(
        bids,
        asks,
        inventory_usd=0.0,
        max_inventory_usd=60_000.0,
        quote_size_usd=20_000.0,
        vpin=0.60,
        hawkes_intensity=0.58,
        venue="hyperliquid_vip",
        cfg=cfg,
        tick_size=0.01,
    )
    uncancelled_cfg = MakerQuoteConfig(cancel_before_sweep_enabled=False)
    full_fill = simulate_queue_fill_step(
        q_elev,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=220_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=2_550.0,
        intrabar_low_px=2_550.0,
        intrabar_high_px=3_002.0,
        cfg=uncancelled_cfg,
        latency_ms=35.0,
    )
    fill_before_ack = simulate_queue_fill_step(
        q_elev,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=220_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=2_550.0,
        intrabar_low_px=2_550.0,
        intrabar_high_px=3_002.0,
        cfg=cfg,
        latency_ms=35.0,
        cancel_send_ms=1_000,
        trade_arrival_ms=1_020,  # 1020 <= cancel_ack (1035) -> fill MUST stand!
    )
    cancel_before_trade = simulate_queue_fill_step(
        q_elev,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=220_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=2_550.0,
        intrabar_low_px=2_550.0,
        intrabar_high_px=3_002.0,
        cfg=cfg,
        latency_ms=35.0,
        cancel_send_ms=1_000,
        trade_arrival_ms=1_050,  # cancel_ack (1035) < 1050 -> cancelled before trade arrival!
    )
    assert fill_before_ack.bid_fill_qty == full_fill.bid_fill_qty
    assert fill_before_ack.bid_fill_qty > 0.0
    assert cancel_before_trade.bid_fill_qty == 0.0
    assert cancel_before_trade.bid_filled is False

    # Backtest-level check:
    # (1) Mutating bar k's close_mid within the same trade range leaves fills bit-identical.
    # (2) A -15% crash through the resting bid NEVER retroactively shrinks/cancels bid_fill_usd.
    bars = make_synthetic_maker_bars(n_bars=30, seed=42)
    target_idx = 14  # elevated caution bar in cycle (14 % 64 == 14)
    bt_base = run_maker_rebate_backtest(bars, venue="hyperliquid_vip", cfg=cfg)
    b_t = bars[target_idx]
    bars_same_range = list(bars)
    bars_same_range[target_idx] = MakerBar(**{**b_t.__dict__, "close_mid_px": b_t.low_px})
    bt_same_range = run_maker_rebate_backtest(bars_same_range, venue="hyperliquid_vip", cfg=cfg)
    assert bt_same_range["records"][target_idx]["bid_fill_usd"] == bt_base["records"][target_idx]["bid_fill_usd"]
    assert bt_same_range["records"][target_idx]["ask_fill_usd"] == bt_base["records"][target_idx]["ask_fill_usd"]

    bars_crash = list(bars)
    bars_crash[target_idx] = MakerBar(
        **{**b_t.__dict__, "close_mid_px": round(b_t.close_mid_px * 0.85, 4), "low_px": round(b_t.close_mid_px * 0.84, 4)}
    )
    bt_crash = run_maker_rebate_backtest(bars_crash, venue="hyperliquid_vip", cfg=cfg)
    assert bt_crash["records"][target_idx]["bid_fill_usd"] >= bt_base["records"][target_idx]["bid_fill_usd"]
    assert bt_crash["records"][target_idx]["bid_fill_usd"] > 0.0


def test_regression_finding5_bid_fill_followed_by_15pct_drop_books_full_mtm_loss_and_reconciles():
    # Single-step test: bid fills near $100, then close_mid crashes -15% to $85!
    bids = ((99.95, 500.0), (99.90, 500.0))
    asks = ((100.25, 500.0), (100.30, 500.0))
    cfg_zero_fric = MakerQuoteConfig(
        as_base_bp=0.0,
        as_vpin_bp=0.0,
        as_hawkes_bp=0.0,
        base_infra_friction_bp=0.0,
    )
    quote = compute_post_only_quotes_causal(
        bids,
        asks,
        inventory_usd=0.0,
        max_inventory_usd=50_000.0,
        quote_size_usd=10_000.0,
        vpin=0.20,
        hawkes_intensity=0.15,
        venue="hyperliquid_vip",
        cfg=cfg_zero_fric,
        tick_size=0.01,
        lot_size=0.01,
    )
    assert quote.bid_active and quote.quote_bid_px is not None
    crash_close = round(quote.quote_bid_px * 0.85, 4)

    step = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=20_000.0,
        ask_queue_ahead_usd=20_000.0,
        post_fill_mid_px=crash_close,
        intrabar_low_px=crash_close,
        venue="hyperliquid_vip",
        cfg=cfg_zero_fric,
    )
    assert step.bid_filled is True and step.ask_filled is False
    expected_mtm = step.bid_fill_qty * (crash_close - step.bid_fill_px)
    assert expected_mtm < -1_400.0  # Full ~-$1,500 loss on ~$10,000 fill!
    assert step.bid_fill_mtm_usd == pytest.approx(expected_mtm, abs=1e-6)
    assert step.new_fill_mtm_usd == pytest.approx(expected_mtm, abs=1e-6)
    # Zero double-counting with pre-fill spread: net_edge == fill_mtm + rebate (when frictions=0)
    assert step.net_fill_edge_usd == pytest.approx(expected_mtm + step.maker_rebate_usd, abs=1e-6)
    assert step.spread_capture_usd - step.adverse_selection_usd == pytest.approx(expected_mtm, abs=1e-6)

    # Full backtest reconciliation across a -15% crash bar + subsequent close-out bar
    base_ts = 1_760_000_000_000
    hour_ms = 3_600_000
    crash_bars = [
        MakerBar(
            bar_open_ms=base_ts,
            bar_duration_ms=hour_ms,
            arrival_ms=base_ts + 20,
            bids=bids,
            asks=asks,
            vpin=0.20,
            hawkes_intensity=0.15,
            bid_queue_ahead_usd=20_000.0,
            ask_queue_ahead_usd=20_000.0,
            agg_buy_vol_usd=0.0,
            agg_sell_vol_usd=250_000.0,
            close_mid_px=85.00,
            high_px=100.30,
            low_px=84.90,
            funding_rate_interval=0.0001,
            tick_size=0.01,
            lot_size=0.01,
        ),
        MakerBar(
            bar_open_ms=base_ts + hour_ms,
            bar_duration_ms=hour_ms,
            arrival_ms=base_ts + hour_ms + 20,
            bids=((84.95, 500.0), (84.90, 500.0)),
            asks=((85.15, 500.0), (85.20, 500.0)),
            vpin=0.20,
            hawkes_intensity=0.15,
            bid_queue_ahead_usd=20_000.0,
            ask_queue_ahead_usd=20_000.0,
            agg_buy_vol_usd=250_000.0,
            agg_sell_vol_usd=0.0,
            close_mid_px=90.00,
            high_px=90.20,
            low_px=84.90,
            funding_rate_interval=0.0001,
            tick_size=0.01,
            lot_size=0.01,
        ),
    ]
    for test_cfg in (cfg_zero_fric, MakerQuoteConfig()):
        bt = run_maker_rebate_backtest(
            crash_bars,
            venue="hyperliquid_vip",
            cfg=test_cfg,
            starting_capital_usd=100_000.0,
        )
        r0 = bt["records"][0]
        assert r0["bid_fill_usd"] > 9_000.0
        # Full -15% drop MTM MUST be booked right on bar 0!
        expected_bar0_mtm = r0["inventory_base"] * (85.00 - r0["quote_bid_px"])
        assert r0["new_fill_mtm_usd"] == pytest.approx(expected_bar0_mtm, abs=1e-2)
        assert r0["net_pnl_usd"] < -0.14 * r0["bid_fill_usd"]

        # Exact equity reconciliation: end_equity == start_equity + realized_and_mtm_pnl + rebates_minus_fees + funding
        cap = bt["capital"]
        reconciled = (
            cap["starting_capital_usd"]
            + cap["realized_and_mtm_pnl_usd"]
            + cap["rebates_minus_fees_usd"]
            + cap["funding_usd"]
        )
        assert cap["final_equity_usd"] == pytest.approx(reconciled, abs=0.02)
        assert abs(cap["reconciliation_diff_usd"]) < 1e-4

    # Also verify exact equity reconciliation over a full 240-bar multi-regime backtest
    synth_bars = make_synthetic_maker_bars(n_bars=240, seed=20261122)
    bt_full = run_maker_rebate_backtest(synth_bars, venue="hyperliquid_vip", starting_capital_usd=200_000.0)
    cap_f = bt_full["capital"]
    assert cap_f["final_equity_usd"] == pytest.approx(
        cap_f["starting_capital_usd"]
        + cap_f["realized_and_mtm_pnl_usd"]
        + cap_f["rebates_minus_fees_usd"]
        + cap_f["funding_usd"],
        abs=0.02,
    )
    assert abs(cap_f["reconciliation_diff_usd"]) < 1e-4


def test_regression_finding_h3_unreached_quote_fills_zero_and_partial_overlap_bounds_flow():
    """Audit A Finding H3: Resting quotes the market never reached MUST receive strictly $0.00
    fills, and partial trade-range overlap conservatively bounds price-qualified aggressive flow."""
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
    assert quote.quote_bid_px is not None and quote.quote_bid_px == pytest.approx(2_998.63, abs=0.05)
    assert quote.quote_ask_px is not None and quote.quote_ask_px == pytest.approx(3_001.37, abs=0.05)

    # 1. Exact Audit A reproduction: resting bid (~2998.63) with trade range [3001, 3007]
    #    (trade_low 3001.0 > quote_bid_px) -> MUST book strictly $0.00 bid fill!
    unreached_bid = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=500_000.0,
        bid_queue_ahead_usd=20_000.0,
        ask_queue_ahead_usd=20_000.0,
        post_fill_mid_px=3_005.0,
        intrabar_low_px=3_001.0,
        intrabar_high_px=3_007.0,
        venue="hyperliquid_vip",
    )
    assert unreached_bid.bid_filled is False
    assert unreached_bid.bid_fill_px is None
    assert unreached_bid.bid_fill_qty == 0.0
    assert unreached_bid.bid_fill_usd == 0.0
    assert unreached_bid.bid_fill_prob == 0.0
    assert unreached_bid.total_fill_usd == 0.0

    # 2. Symmetric unreached ask: resting ask (~3001.37) with trade range [2993, 2999]
    #    (trade_high 2999.0 < quote_ask_px) -> MUST book strictly $0.00 ask fill!
    unreached_ask = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=500_000.0,
        agg_sell_vol_usd=0.0,
        bid_queue_ahead_usd=20_000.0,
        ask_queue_ahead_usd=20_000.0,
        post_fill_mid_px=2_995.0,
        intrabar_low_px=2_993.0,
        intrabar_high_px=2_999.0,
        venue="hyperliquid_vip",
    )
    assert unreached_ask.ask_filled is False
    assert unreached_ask.ask_fill_px is None
    assert unreached_ask.ask_fill_qty == 0.0
    assert unreached_ask.ask_fill_usd == 0.0
    assert unreached_ask.ask_fill_prob == 0.0
    assert unreached_ask.total_fill_usd == 0.0

    # 3. Partial overlap vs full trade-through: shallow dip just below bid ([2998.50, 3007.00])
    #    conservatively bounds qualified flow (zero fill when bounded flow < queue ahead),
    #    while full trade-through ([2990.00, 2998.50]) qualifies 100% of aggressive sell flow!
    shallow_overlap = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=3_005.0,
        intrabar_low_px=2_998.50,
        intrabar_high_px=3_007.00,
        venue="hyperliquid_vip",
    )
    full_cross = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=250_000.0,
        bid_queue_ahead_usd=60_000.0,
        ask_queue_ahead_usd=60_000.0,
        post_fill_mid_px=2_994.0,
        intrabar_low_px=2_990.00,
        intrabar_high_px=2_998.50,
        venue="hyperliquid_vip",
    )
    assert shallow_overlap.bid_fill_usd == 0.0
    assert full_cross.bid_filled is True
    assert full_cross.bid_fill_usd > shallow_overlap.bid_fill_usd

    # 4. Backtest replay check: single bar with trade range [3001, 3007] books $0.00 bid fill
    base_ts = 1_760_000_000_000
    bar_unreached = MakerBar(
        bar_open_ms=base_ts,
        bar_duration_ms=3_600_000,
        arrival_ms=base_ts + 20,
        bids=bids,
        asks=asks,
        vpin=0.22,
        hawkes_intensity=0.18,
        bid_queue_ahead_usd=20_000.0,
        ask_queue_ahead_usd=20_000.0,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=500_000.0,
        close_mid_px=3_005.0,
        high_px=3_007.0,
        low_px=3_001.0,
        tick_size=0.01,
        lot_size=0.001,
    )
    bt_unreached = run_maker_rebate_backtest([bar_unreached], venue="hyperliquid_vip")
    assert bt_unreached["records"][0]["quote_bid_px"] < 3_001.0
    assert bt_unreached["records"][0]["bid_fill_usd"] == 0.0

    # 5. Inverted range (intrabar_high_px < intrabar_low_px) fails closed with ValueError
    with pytest.raises(ValueError, match="intrabar_high_px"):
        simulate_queue_fill_step(
            quote,
            agg_buy_vol_usd=100_000.0,
            agg_sell_vol_usd=100_000.0,
            bid_queue_ahead_usd=20_000.0,
            ask_queue_ahead_usd=20_000.0,
            post_fill_mid_px=3_000.0,
            intrabar_low_px=3_005.0,
            intrabar_high_px=2_995.0,
        )


def test_audit_a2_h3_omitted_intrabar_range_fails_closed_with_zero_fifo_fill():
    """Audit A2 Finding H3: Omitting `intrabar_low_px` for a resting bid OR omitting
    `intrabar_high_px` for a resting ask MUST fail closed and book strictly $0.00 FIFO fill
    (never assuming price reached the resting quote without explicit trade-range evidence)."""
    from dataclasses import replace as dc_replace

    bids, asks = _sample_book(mid=3_000.0, half_spread=1.2, tick=0.01)
    base_quote = compute_post_only_quotes_causal(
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
    quote = dc_replace(base_quote, quote_bid_px=2_998.59)
    assert quote.bid_active and quote.ask_active
    assert quote.quote_bid_px == pytest.approx(2_998.59)

    # 1. Exact Audit A2 H3 repro: bid=2998.59, $500k aggressive sell vol, intrabar_low_px=None -> $0.00 fill!
    no_low = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=0.0,
        agg_sell_vol_usd=500_000.0,
        bid_queue_ahead_usd=20_000.0,
        ask_queue_ahead_usd=20_000.0,
        post_fill_mid_px=3_000.0,
        intrabar_low_px=None,
        intrabar_high_px=3_010.0,
        venue="hyperliquid_vip",
    )
    assert no_low.bid_filled is False
    assert no_low.bid_fill_px is None
    assert no_low.bid_fill_qty == 0.0
    assert no_low.bid_fill_usd == 0.0
    assert no_low.bid_fill_prob == 0.0
    assert no_low.total_fill_usd == 0.0

    # 2. Symmetric ask case: $500k aggressive buy vol, intrabar_high_px=None -> $0.00 fill!
    no_high = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=500_000.0,
        agg_sell_vol_usd=0.0,
        bid_queue_ahead_usd=20_000.0,
        ask_queue_ahead_usd=20_000.0,
        post_fill_mid_px=3_000.0,
        intrabar_low_px=2_990.0,
        intrabar_high_px=None,
        venue="hyperliquid_vip",
    )
    assert no_high.ask_filled is False
    assert no_high.ask_fill_px is None
    assert no_high.ask_fill_qty == 0.0
    assert no_high.ask_fill_usd == 0.0
    assert no_high.ask_fill_prob == 0.0
    assert no_high.total_fill_usd == 0.0

    # 3. Both omitted on two-sided aggressive flow -> strictly $0.00 total fill!
    neither = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=500_000.0,
        agg_sell_vol_usd=500_000.0,
        bid_queue_ahead_usd=20_000.0,
        ask_queue_ahead_usd=20_000.0,
        post_fill_mid_px=3_000.0,
        venue="hyperliquid_vip",
    )
    assert neither.bid_filled is False and neither.ask_filled is False
    assert neither.total_fill_usd == 0.0

    # 4. Partial range isolation: only intrabar_high_px supplied -> ask fills, bid strictly $0.00
    only_high = simulate_queue_fill_step(
        quote,
        agg_buy_vol_usd=500_000.0,
        agg_sell_vol_usd=500_000.0,
        bid_queue_ahead_usd=20_000.0,
        ask_queue_ahead_usd=20_000.0,
        post_fill_mid_px=3_005.0,
        intrabar_low_px=None,
        intrabar_high_px=3_015.0,
        venue="hyperliquid_vip",
    )
    assert only_high.bid_filled is False and only_high.bid_fill_usd == 0.0
    assert only_high.ask_filled is True and only_high.ask_fill_usd > 0.0

"""Comprehensive deterministic test suite for apex.micro.orderbook_microprice_alpha.

Covers:
  1. Exact Stoikov weighted mid & imbalance boundary identities (I=+1, I=-1, I=0)
     and causal Markov microprice continuation vs mean-reversion & crossing flags.
  2. Causal rolling Kyle's lambda exact synthetic slope recovery (OLS & EWMA)
     and regime transitions (LIQUID -> THIN -> TOXIC_IMPACT).
  3. Multi-level Cont-Kukanov-Stoikov OFI (L1-L5) directional sign invariants
     for bid/ask additions and cancellations plus bounded composite scores.
  4. FIFO queue-position fill-probability monotonicity and optimal maker offset
     behavior across calm touch quoting, moderate widening, and toxic PULL_QUOTE.
  5. Causal L2 queue-priority maker replay: FIFO queue drainage, tid replay
     deduplication, $10 minimum notional rejection, ALO post-only pricing,
     realized markouts (+1s, +5s), and net PnL / adverse-selection improvement
     over naive touch-quoting.
  6. Mandatory GROUND_TRUTH.md §0.6 bit-for-bit causal lookahead shuffling
     invariance on all four causal functions plus shuffled-label null control.
  7. Strict json.dumps(..., allow_nan=False) serialization and AST static purity
     audit (zero network, signing, keys, or file I/O).
"""

from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import re
from typing import List, Tuple

import numpy as np
import pytest

from apex.micro.orderbook_microprice_alpha import (
    L2OrderBookTick,
    MakerOffsetDecision,
    MicrostructureState,
    compute_kyles_lambda_causal,
    compute_microstructure_states_causal,
    compute_multilevel_ofi_causal,
    compute_weighted_mid_and_imbalance,
    estimate_markov_microprice_causal,
    hl_tick,
    optimize_maker_quote_offset,
    quantize_passive_price,
    simulate_microprice_maker_causal,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "micro" / "orderbook_microprice_alpha.py"


def _make_l2_tick(
    event_ms: int,
    mid: float,
    half_spread: float = 0.05,
    tick_sz: float = 0.01,
    bid_sizes: Tuple[float, ...] = (20.0, 25.0, 30.0, 35.0, 40.0),
    ask_sizes: Tuple[float, ...] = (20.0, 25.0, 30.0, 35.0, 40.0),
    *,
    recv_ms: int | None = None,
    trade_signed_vol: float = 0.0,
    trade_px: float | None = None,
    trade_buy_vol: float = 0.0,
    trade_sell_vol: float = 0.0,
    tid: int | None = None,
) -> L2OrderBookTick:
    best_bid = round(mid - half_spread, 6)
    best_ask = round(mid + half_spread, 6)
    bids = tuple((round(best_bid - i * tick_sz, 6), float(q)) for i, q in enumerate(bid_sizes))
    asks = tuple((round(best_ask + i * tick_sz, 6), float(q)) for i, q in enumerate(ask_sizes))
    return L2OrderBookTick(
        event_ms=event_ms,
        bids=bids,
        asks=asks,
        recv_ms=recv_ms,
        trade_signed_vol=trade_signed_vol,
        trade_px=trade_px,
        trade_buy_vol=trade_buy_vol,
        trade_sell_vol=trade_sell_vol,
        tid=tid,
        tick_size=tick_sz,
    )


def _build_mixed_regime_tape(seed: int = 42) -> List[L2OrderBookTick]:
    """Synthetic deterministic L2 tape alternating calm balanced flow with informed sweeps.

    - Calm blocks: wide 6 bp full spread (half_spread=0.03 on 100.0, 3 bp),
      two-sided uninformed flow, tiny Kyle's lambda, balanced L1-L5 depth.
    - Toxic sweep blocks: sharp directional informed sweeps with heavy one-sided
      imbalance, strong ML-OFI, high Kyle's lambda, and sustained adverse drift.
    """
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000
    ticks: List[L2OrderBookTick] = []
    mid = 100.0
    tick_sz = 0.01
    tid_counter = 1

    # 300 ticks at 500 ms spacing (150 seconds total, ample room for +1s and +5s markouts)
    for k in range(300):
        ev = t0 + k * 500
        # Toxic informed sweeps in [70..115) (down-sweep) and [180..225) (up-sweep)
        in_down_sweep = 70 <= k < 115
        in_up_sweep = 180 <= k < 225

        if in_down_sweep:
            # Informed sellers smash bids repeatedly with high permanent impact
            sell_v = float(rng.uniform(22.0, 36.0))
            buy_v = 0.0
            sv = -sell_v
            mid = round(mid + 0.0022 * sv, 4)  # strong permanent Kyle impact (~0.0022/unit)
            half_sp = 0.02
            bid_szs = (6.0, 7.0, 8.0, 9.0, 10.0)
            ask_szs = (55.0, 60.0, 65.0, 70.0, 75.0)
            tpx = round(mid - half_sp - tick_sz, 4)  # trades through bid
        elif in_up_sweep:
            # Informed buyers lift asks repeatedly with high permanent impact
            buy_v = float(rng.uniform(22.0, 36.0))
            sell_v = 0.0
            sv = buy_v
            mid = round(mid + 0.0022 * sv, 4)
            half_sp = 0.02
            bid_szs = (55.0, 60.0, 65.0, 70.0, 75.0)
            ask_szs = (6.0, 7.0, 8.0, 9.0, 10.0)
            tpx = round(mid + half_sp + tick_sz, 4)  # trades through ask
        else:
            # Calm liquid regime: two-sided uninformed flow, low impact, 6 bp spread (3 bp half)
            half_sp = 0.03
            side = 1 if (k % 2 == 0) else -1
            vol = float(rng.uniform(18.0, 28.0))
            sv = side * vol
            buy_v = vol if side > 0 else 0.0
            sell_v = vol if side < 0 else 0.0
            # Tiny permanent impact + mild mean reversion around anchor
            mid = round(mid + 0.00005 * sv + float(rng.normal(0.0, 0.002)), 4)
            jitter_b = float(rng.uniform(-2.0, 2.0))
            jitter_a = float(rng.uniform(-2.0, 2.0))
            bid_szs = (12.0 + jitter_b, 20.0, 25.0, 30.0, 35.0)
            ask_szs = (12.0 + jitter_a, 20.0, 25.0, 30.0, 35.0)
            tpx = round(mid + (half_sp if side > 0 else -half_sp), 4)

        ticks.append(
            _make_l2_tick(
                event_ms=ev,
                recv_ms=ev + 15,
                mid=mid,
                half_spread=half_sp,
                tick_sz=tick_sz,
                bid_sizes=bid_szs,
                ask_sizes=ask_szs,
                trade_signed_vol=sv,
                trade_px=tpx,
                trade_buy_vol=buy_v,
                trade_sell_vol=sell_v,
                tid=tid_counter,
            )
        )
        tid_counter += 1

    return ticks


# ---------------------------------------------------------------------------
# 1. Stoikov Weighted Mid & Causal Markov Microprice
# ---------------------------------------------------------------------------


def test_weighted_mid_and_imbalance_exact_boundary_identities():
    # I = +1 (V_b > 0, V_a = 0) -> P_wm == best_ask
    tick_pos = L2OrderBookTick(event_ms=1000, bids=((99.90, 50.0),), asks=((100.10, 0.0),))
    wm_pos, imb_pos = compute_weighted_mid_and_imbalance(tick_pos)
    assert imb_pos == pytest.approx(1.0, abs=1e-12)
    assert wm_pos == pytest.approx(100.10, abs=1e-12)

    # I = -1 (V_b = 0, V_a > 0) -> P_wm == best_bid
    tick_neg = L2OrderBookTick(event_ms=2000, bids=((99.90, 0.0),), asks=((100.10, 50.0),))
    wm_neg, imb_neg = compute_weighted_mid_and_imbalance(tick_neg)
    assert imb_neg == pytest.approx(-1.0, abs=1e-12)
    assert wm_neg == pytest.approx(99.90, abs=1e-12)

    # I = 0 (V_b == V_a) -> P_wm == mid
    tick_bal = L2OrderBookTick(event_ms=3000, bids=((99.90, 25.0),), asks=((100.10, 25.0),))
    wm_bal, imb_bal = compute_weighted_mid_and_imbalance(tick_bal)
    assert imb_bal == pytest.approx(0.0, abs=1e-12)
    assert wm_bal == pytest.approx(100.00, abs=1e-12)

    # Empty touch sizes (0, 0) degrade safely to mid and 0 imbalance (no NaN)
    tick_zero = L2OrderBookTick(event_ms=4000, bids=((99.90, 0.0),), asks=((100.10, 0.0),))
    wm_zero, imb_zero = compute_weighted_mid_and_imbalance(tick_zero)
    assert imb_zero == 0.0
    assert wm_zero == pytest.approx(100.00, abs=1e-12)

    # Asymmetric interior point: V_b=75, V_a=25 -> I=+0.5 -> P_wm = 100.0 + 0.5*0.10 = 100.05
    tick_mid = L2OrderBookTick(event_ms=5000, bids=((99.90, 75.0),), asks=((100.10, 25.0),))
    wm_mid, imb_mid = compute_weighted_mid_and_imbalance(tick_mid)
    assert imb_mid == pytest.approx(0.5, abs=1e-12)
    assert wm_mid == pytest.approx(100.05, abs=1e-12)

    # Crossed book rejected cleanly
    crossed = L2OrderBookTick(event_ms=6000, bids=((100.10, 10.0),), asks=((100.00, 10.0),))
    with pytest.raises(ValueError):
        compute_weighted_mid_and_imbalance(crossed)


def test_markov_microprice_learns_continuation_and_flags_touch_crossing():
    t0 = 1_700_000_000_000
    # Strong continuation regime: whenever imbalance is strongly positive (I = +0.8),
    # the next mid jumps UP by +1.5 * spread (persistent sweep continuation).
    ticks: List[L2OrderBookTick] = []
    mid = 100.0
    for k in range(60):
        ticks.append(
            _make_l2_tick(
                event_ms=t0 + k * 1_000,
                mid=mid,
                half_spread=0.05,  # spread = 0.10
                tick_sz=0.01,
                bid_sizes=(90.0, 50.0, 50.0),
                ask_sizes=(10.0, 50.0, 50.0),  # I = +0.8
            )
        )
        mid = round(mid + 0.15, 4)  # +1.5 * spread continuation each step!

    clipped = estimate_markov_microprice_causal(ticks, n_imbalance_bins=5, clip_to_touch=True)
    unclipped = estimate_markov_microprice_causal(ticks, n_imbalance_bins=5, clip_to_touch=False)

    # At t=0 (zero transitions observed), Markov microprice equals weighted mid exactly
    assert clipped[0].markov_microprice == pytest.approx(clipped[0].weighted_mid, abs=1e-12)
    assert clipped[0].transitions_observed == 0

    # After observing persistent continuation transitions, raw microprice crosses best_ask!
    last_c = clipped[-1]
    last_u = unclipped[-1]
    assert last_c.transitions_observed == 59
    assert last_c.crossed_touch is True
    assert last_c.markov_microprice_raw > last_c.best_ask
    # Clipped mode stays strictly within [best_bid, best_ask]
    assert last_c.best_bid <= last_c.markov_microprice <= last_c.best_ask
    assert last_c.markov_microprice == pytest.approx(last_c.best_ask, abs=1e-12)
    # Unclipped mode exposes full continuation overshoot above best_ask
    assert last_u.crossed_touch is True
    assert last_u.markov_microprice > last_u.best_ask

    # Contrast with spoofing / mean-reverting imbalance (I = +0.8, mid never moves!):
    spoof_ticks = [
        _make_l2_tick(
            event_ms=t0 + k * 1_000,
            mid=100.0,
            half_spread=0.05,
            tick_sz=0.01,
            bid_sizes=(90.0, 50.0),
            ask_sizes=(10.0, 50.0),
        )
        for k in range(60)
    ]
    spoof_est = estimate_markov_microprice_causal(spoof_ticks, n_imbalance_bins=5)
    # Learned Markov microprice dampens strictly below naive static weighted mid!
    assert spoof_est[-1].markov_microprice < spoof_est[-1].weighted_mid
    assert spoof_est[-1].crossed_touch is False

    # Rolling window and EWMA forgetting modes remain strictly finite and well-bounded
    rolling_est = estimate_markov_microprice_causal(ticks, n_imbalance_bins=5, window=20, ewma_decay=0.95)
    assert len(rolling_est) == len(ticks)
    assert all(e.valid and e.best_bid <= e.markov_microprice <= e.best_ask for e in rolling_est)


# ---------------------------------------------------------------------------
# 2. Causal Rolling Kyle's Lambda
# ---------------------------------------------------------------------------


def test_kyles_lambda_recovers_exact_synthetic_slope_and_detects_liquidity_shocks():
    rng = np.random.default_rng(7)
    # Segment 1 (0..79): LIQUID regime, lambda = 0.0010 + tiny noise
    # Segment 2 (80..139): THIN regime, lambda = 0.0026 + tiny noise (2.6x baseline)
    # Segment 3 (140..199): TOXIC_IMPACT regime, lambda = 0.0080 + tiny noise (8x baseline)
    n1, n2, n3 = 80, 60, 60
    v1 = rng.normal(0.0, 20.0, size=n1)
    v2 = rng.normal(0.0, 20.0, size=n2)
    v3 = rng.normal(0.0, 20.0, size=n3)

    p1 = 0.0010 * v1 + rng.normal(0.0, 0.0005, size=n1)
    p2 = 0.0026 * v2 + rng.normal(0.0, 0.0008, size=n2)
    p3 = 0.0080 * v3 + rng.normal(0.0, 0.0010, size=n3)

    vols = np.concatenate([v1, v2, v3])
    dp = np.concatenate([p1, p2, p3])

    est = compute_kyles_lambda_causal(vols, dp, window=40)
    assert len(est) == len(vols)
    # Warmup entries invalid and safe
    assert est[0].valid is False and est[0].regime == "LIQUID"

    # Exact slope recovery within tight tolerance in each segment tail
    assert est[79].kyles_lambda == pytest.approx(0.0010, rel=0.05)
    assert est[79].regime == "LIQUID"
    assert est[79].t_stat > 5.0

    assert est[139].kyles_lambda == pytest.approx(0.0026, rel=0.05)
    assert est[139].regime == "THIN"
    assert est[139].impact_ratio > 2.0

    assert est[199].kyles_lambda == pytest.approx(0.0080, rel=0.05)
    assert est[199].regime == "TOXIC_IMPACT"
    assert est[199].impact_ratio > 4.0

    # Exact noiseless synthetic slope recovery (OLS and EWMA) without Inf/NaN
    v_exact = np.linspace(-10.0, 10.0, 30)
    dp_exact = 0.0045 * v_exact
    ols_exact = compute_kyles_lambda_causal(v_exact, dp_exact, window=20)
    ewma_exact = compute_kyles_lambda_causal(v_exact, dp_exact, window=20, ewma_halflife=8.0)
    assert ols_exact[-1].kyles_lambda == pytest.approx(0.0045, abs=1e-12)
    assert ewma_exact[-1].kyles_lambda == pytest.approx(0.0045, abs=1e-12)
    assert ols_exact[-1].r_squared == pytest.approx(1.0, abs=1e-12)
    assert math.isfinite(ols_exact[-1].t_stat) and ols_exact[-1].t_stat > 100.0

    # Explicit threshold mode classifies deterministically without regime history
    explicit = compute_kyles_lambda_causal(
        v_exact, dp_exact, window=20, thin_lambda_threshold=0.002, toxic_lambda_threshold=0.004
    )
    assert explicit[-1].regime == "TOXIC_IMPACT"
    explicit_thin = compute_kyles_lambda_causal(
        v_exact, dp_exact, window=20, thin_lambda_threshold=0.002, toxic_lambda_threshold=0.010
    )
    assert explicit_thin[-1].regime == "THIN"


# ---------------------------------------------------------------------------
# 3. Multi-Level Cont-Kukanov-Stoikov OFI (L1-L5)
# ---------------------------------------------------------------------------


def test_multilevel_ofi_signs_across_l1_to_l5_additions_and_cancellations():
    t0 = 1_700_000_000_000
    base_bids = (10.0, 10.0, 10.0, 10.0, 10.0)
    base_asks = (10.0, 10.0, 10.0, 10.0, 10.0)

    # Tick 0: baseline
    tk0 = _make_l2_tick(t0, 100.0, bid_sizes=base_bids, ask_sizes=base_asks)
    # Tick 1: Bid additions across L1..L5 (+5 on each level) -> strictly POSITIVE on every level
    tk1 = _make_l2_tick(t0 + 1_000, 100.0, bid_sizes=(15.0, 15.0, 15.0, 15.0, 15.0), ask_sizes=base_asks)
    # Tick 2: Ask cancellations across L1..L5 (-4 on each level) -> strictly POSITIVE on every level
    tk2 = _make_l2_tick(t0 + 2_000, 100.0, bid_sizes=(15.0, 15.0, 15.0, 15.0, 15.0), ask_sizes=(6.0, 6.0, 6.0, 6.0, 6.0))
    # Tick 3: Ask additions across L1..L5 (+12 on each level) -> strictly NEGATIVE on every level
    tk3 = _make_l2_tick(t0 + 3_000, 100.0, bid_sizes=(15.0, 15.0, 15.0, 15.0, 15.0), ask_sizes=(18.0, 18.0, 18.0, 18.0, 18.0))
    # Tick 4: Bid cancellations across L1..L5 (-10 on each level) -> strictly NEGATIVE on every level
    tk4 = _make_l2_tick(t0 + 4_000, 100.0, bid_sizes=(5.0, 5.0, 5.0, 5.0, 5.0), ask_sizes=(18.0, 18.0, 18.0, 18.0, 18.0))

    ofis = compute_multilevel_ofi_causal([tk0, tk1, tk2, tk3, tk4], levels=5, decay=0.6, rolling_window=1)
    assert ofis[0].level_ofi == (0.0, 0.0, 0.0, 0.0, 0.0)
    assert ofis[0].composite_score == 0.0

    # Bid additions -> +5.0 at every level L1..L5
    assert ofis[1].level_ofi == pytest.approx((5.0, 5.0, 5.0, 5.0, 5.0), abs=1e-12)
    assert ofis[1].weighted_ofi == pytest.approx(5.0, abs=1e-12)
    assert ofis[1].composite_score > 0.0

    # Ask cancellations -> +4.0 at every level L1..L5
    assert ofis[2].level_ofi == pytest.approx((4.0, 4.0, 4.0, 4.0, 4.0), abs=1e-12)
    assert ofis[2].weighted_ofi == pytest.approx(4.0, abs=1e-12)
    assert ofis[2].composite_score > 0.0

    # Ask additions -> -12.0 at every level L1..L5
    assert ofis[3].level_ofi == pytest.approx((-12.0, -12.0, -12.0, -12.0, -12.0), abs=1e-12)
    assert ofis[3].weighted_ofi == pytest.approx(-12.0, abs=1e-12)
    assert ofis[3].composite_score < 0.0

    # Bid cancellations -> -10.0 at every level L1..L5
    assert ofis[4].level_ofi == pytest.approx((-10.0, -10.0, -10.0, -10.0, -10.0), abs=1e-12)
    assert ofis[4].weighted_ofi == pytest.approx(-10.0, abs=1e-12)
    assert ofis[4].composite_score < 0.0

    # Verify exponential depth decay: L1 addition carries strictly higher weight than L5 addition
    l1_only = _make_l2_tick(t0 + 1_000, 100.0, bid_sizes=(20.0, 10.0, 10.0, 10.0, 10.0), ask_sizes=base_asks)
    l5_only = _make_l2_tick(t0 + 1_000, 100.0, bid_sizes=(10.0, 10.0, 10.0, 10.0, 20.0), ask_sizes=base_asks)
    w_l1 = compute_multilevel_ofi_causal([tk0, l1_only], levels=5, decay=0.6)[1].weighted_ofi
    w_l5 = compute_multilevel_ofi_causal([tk0, l5_only], levels=5, decay=0.6)[1].weighted_ofi
    assert w_l1 > w_l5 > 0.0
    assert w_l5 / w_l1 == pytest.approx(0.6 ** 4, abs=1e-12)


# ---------------------------------------------------------------------------
# 4. Optimal Maker Quote Offset & FIFO Fill Probability
# ---------------------------------------------------------------------------


def test_optimize_maker_quote_offset_calm_widen_and_toxic_pull():
    # Balanced book with 6 bp full spread (half_spread = 3.0 bp), tick = 0.01 (1.0 bp)
    tick = _make_l2_tick(1_700_000_000_000, mid=100.0, half_spread=0.03, tick_sz=0.01)

    # 1. Calm balanced market: tightens to touch (offset = 0 on both sides)
    calm = optimize_maker_quote_offset(
        tick=tick,
        microprice_edge_bp=0.0,
        kyles_lambda=0.00002,
        queue_ahead_base=5.0,
        order_qty_base=1.0,
        maker_fee_bp=1.5,
    )
    assert isinstance(calm, MakerOffsetDecision)
    assert calm.action == "QUOTE_BOTH"
    assert calm.bid_offset_ticks == 0
    assert calm.ask_offset_ticks == 0
    assert calm.bid_price == pytest.approx(99.97, abs=1e-9)
    assert calm.ask_price == pytest.approx(100.03, abs=1e-9)
    assert calm.bid_expected_pnl_bp > 0.0 and calm.ask_expected_pnl_bp > 0.0

    # Verify FIFO fill probability decreases strictly with offset k = 0..5
    bid_probs = [c["fill_prob"] for c in calm.bid_candidates]
    ask_probs = [c["fill_prob"] for c in calm.ask_candidates]
    assert len(bid_probs) == 6
    assert all(bid_probs[i] > bid_probs[i + 1] for i in range(5))
    assert all(ask_probs[i] > ask_probs[i + 1] for i in range(5))

    # 2. Moderate asymmetric adverse selection (microprice plunging -2.8 bp):
    #    bid widens behind touch (k >= 1) while ask stays tighter!
    asym = optimize_maker_quote_offset(
        tick=tick,
        microprice_edge_bp=-2.8,
        kyles_lambda=0.0001,
        queue_ahead_base=5.0,
        order_qty_base=1.0,
        maker_fee_bp=1.5,
    )
    assert asym.ask_action == "QUOTE" and asym.ask_offset_ticks == 0
    assert asym.bid_action == "PULL_QUOTE" or (asym.bid_offset_ticks is not None and asym.bid_offset_ticks >= 1)
    if asym.bid_offset_ticks is not None:
        assert asym.bid_offset_ticks > asym.ask_offset_ticks

    # 3. Moderate elevated Kyle's lambda: both sides widen behind touch (offset > 0)
    widened = optimize_maker_quote_offset(
        tick=tick,
        microprice_edge_bp=0.0,
        kyles_lambda=0.006,  # ~2.1 bp Kyle impact on 3.5 effective sweep qty
        queue_ahead_base=5.0,
        order_qty_base=1.0,
        maker_fee_bp=1.5,
        liquidity_regime="THIN",
    )
    assert widened.action == "QUOTE_BOTH"
    assert widened.bid_offset_ticks is not None and widened.bid_offset_ticks >= 1
    assert widened.ask_offset_ticks is not None and widened.ask_offset_ticks >= 1

    # 4. Extreme toxic Kyle's lambda (adverse selection >> half-spread + 5 ticks): PULL_QUOTE!
    toxic = optimize_maker_quote_offset(
        tick=tick,
        microprice_edge_bp=0.0,
        kyles_lambda=0.05,  # ~17.5 bp permanent impact!
        queue_ahead_base=5.0,
        order_qty_base=1.0,
        maker_fee_bp=1.5,
        liquidity_regime="TOXIC_IMPACT",
    )
    assert toxic.action == "PULL_QUOTE"
    assert toxic.bid_action == "PULL_QUOTE" and toxic.ask_action == "PULL_QUOTE"
    assert toxic.bid_offset_ticks is None and toxic.ask_offset_ticks is None
    assert toxic.bid_price is None and toxic.ask_price is None

    # 5. Inventory cap blocks risk-increasing side while keeping reducing side open
    capped_long = optimize_maker_quote_offset(
        tick=tick,
        microprice_edge_bp=0.0,
        kyles_lambda=0.00002,
        queue_ahead_base=5.0,
        order_qty_base=1.0,
        maker_fee_bp=1.5,
        inventory_base=10.0,
        max_inventory_base=10.0,
    )
    assert capped_long.action == "QUOTE_ASK_ONLY"
    assert capped_long.bid_action == "PULL_QUOTE"
    assert capped_long.ask_action == "QUOTE"

    # 6. Stale book always forces PULL_QUOTE
    stale = optimize_maker_quote_offset(
        tick=tick,
        microprice_edge_bp=0.0,
        kyles_lambda=0.0,
        queue_ahead_base=1.0,
        order_qty_base=1.0,
        is_stale=True,
    )
    assert stale.action == "PULL_QUOTE"

    # 7. Post-only ALO tick safety across Hyperliquid price scales
    for px in (0.12345, 2.3456, 100.0, 3456.7, 94500.0):
        t = hl_tick(px)
        b_px = quantize_passive_price(+1, px - t, px - t, px + t, t)
        a_px = quantize_passive_price(-1, px + t, px - t, px + t, t)
        assert b_px < px + t
        assert a_px > px - t


# ---------------------------------------------------------------------------
# 5. Strictly Causal L2 Queue-Priority Maker Replay
# ---------------------------------------------------------------------------


def test_simulate_microprice_maker_beats_naive_touch_and_enforces_fifo_realism():
    tape = _build_mixed_regime_tape(seed=42)
    comp = simulate_microprice_maker_causal(
        tape,
        order_qty_base=1.0,
        maker_fee_bp=1.5,
        max_inventory_base=15.0,
        queue_ahead_frac=0.5,
        kyle_window=25,
    )

    smart = comp.smart_maker
    naive = comp.naive_touch_maker

    assert smart.fill_count > 0
    assert naive.fill_count > 0
    assert smart.quotes_pulled > naive.quotes_pulled  # actively pulls during toxic sweeps!
    # Smart maker materially reduces adverse selection and improves net PnL vs naive touch
    assert smart.mean_adverse_selection_1s_bp < naive.mean_adverse_selection_1s_bp
    assert smart.mean_adverse_selection_5s_bp < naive.mean_adverse_selection_5s_bp
    assert smart.mean_markout_1s_bp > naive.mean_markout_1s_bp
    assert smart.mean_markout_5s_bp > naive.mean_markout_5s_bp
    assert smart.net_pnl_usd > naive.net_pnl_usd
    assert comp.net_pnl_improvement_usd > 0.0
    assert smart.max_abs_inventory_base <= 15.0 + 1.0 + 1e-9

    # Verify strict FIFO queue drainage, duplicate tid filtering, and $10 min notional
    t0 = 1_700_000_000_000
    fifo_tape = [
        # Tick 0: post resting bid at 99.97 with 100 base ahead (queue_ahead_frac=0.5 -> 50 ahead)
        _make_l2_tick(t0, mid=100.0, half_spread=0.03, bid_sizes=(100.0, 100.0), ask_sizes=(100.0, 100.0)),
        # Tick 1: aggressive sell 40 at 99.97 -> drains 40 of 50 ahead, ZERO fill!
        _make_l2_tick(
            t0 + 1_000, mid=100.0, half_spread=0.03, bid_sizes=(100.0, 100.0), ask_sizes=(100.0, 100.0),
            trade_signed_vol=-40.0, trade_px=99.97, trade_sell_vol=40.0, tid=9001,
        ),
        # Tick 2: aggressive sell 15 at 99.97 -> drains last 10 ahead, fills our full 2.0 order!
        _make_l2_tick(
            t0 + 2_000, mid=100.0, half_spread=0.03, bid_sizes=(100.0, 100.0), ask_sizes=(100.0, 100.0),
            trade_signed_vol=-15.0, trade_px=99.97, trade_sell_vol=15.0, tid=9002,
        ),
        # Tick 3: reconnect replay with DUPLICATE tid=9002 -> MUST NOT double-fill!
        _make_l2_tick(
            t0 + 2_500, mid=100.0, half_spread=0.03, bid_sizes=(100.0, 100.0), ask_sizes=(100.0, 100.0),
            trade_signed_vol=-15.0, trade_px=99.97, trade_sell_vol=15.0, tid=9002,
        ),
    ]
    fifo_res = simulate_microprice_maker_causal(
        fifo_tape, order_qty_base=2.0, maker_fee_bp=1.5, queue_ahead_frac=0.5
    )
    bid_fills = [tr.fill_qty_bid for tr in fifo_res.naive_trace]
    assert bid_fills == pytest.approx([0.0, 0.0, 2.0, 0.0], abs=1e-12)
    assert fifo_res.naive_touch_maker.duplicate_tids_skipped == 1
    assert fifo_res.smart_maker.duplicate_tids_skipped == 1

    # Sub-$10 dust order must be rejected (zero fills)
    dust_res = simulate_microprice_maker_causal(
        fifo_tape, order_qty_base=0.05, min_order_usd=10.0  # 0.05 * 100 = $5 < $10
    )
    assert dust_res.naive_touch_maker.fill_count == 0
    assert dust_res.naive_touch_maker.rejected_orders > 0


# ---------------------------------------------------------------------------
# 6. Mandatory GROUND_TRUTH.md §0.6 Causal Lookahead Shuffling Invariance
# ---------------------------------------------------------------------------


def test_ground_truth_causal_lookahead_shuffling_invariance_all_engines():
    """Altering or shuffling all ticks strictly after ``cutoff`` must leave every
    output at indices ``0..cutoff`` BIT-FOR-BIT identical across all four causal
    functions:
      - estimate_markov_microprice_causal
      - compute_kyles_lambda_causal
      - compute_multilevel_ofi_causal
      - simulate_microprice_maker_causal
    """
    tape_a = _build_mixed_regime_tape(seed=101)
    cutoff = 140
    rng = np.random.default_rng(999)

    # Construct tape_b: identical on 0..cutoff, heavily shuffled & perturbed after cutoff
    tail = list(tape_a[cutoff + 1 :])
    perm = rng.permutation(len(tail))
    tape_b: List[L2OrderBookTick] = list(tape_a[: cutoff + 1])
    for idx_pos, src_idx in enumerate(perm):
        src = tail[int(src_idx)]
        shock = float(rng.uniform(0.85, 1.15))
        new_mid = round(src.mid_px * shock, 4)
        tape_b.append(
            _make_l2_tick(
                event_ms=tape_a[cutoff + 1 + idx_pos].event_ms,
                recv_ms=tape_a[cutoff + 1 + idx_pos].event_ms + 15,
                mid=new_mid,
                half_spread=0.04,
                tick_sz=0.01,
                bid_sizes=tuple(float(q * rng.uniform(0.2, 3.0)) for _, q in src.bids),
                ask_sizes=tuple(float(q * rng.uniform(0.2, 3.0)) for _, q in src.asks),
                trade_signed_vol=float(-src.trade_signed_vol * 2.5),
                trade_px=round(new_mid - 0.05, 4),
                trade_buy_vol=max(-src.trade_signed_vol * 2.5, 0.0),
                trade_sell_vol=max(src.trade_signed_vol * 2.5, 0.0),
                tid=50_000 + idx_pos,
            )
        )

    # 1. Markov microprice: bit-for-bit invariant on 0..cutoff, diverges after cutoff
    mk_a = estimate_markov_microprice_causal(tape_a, n_imbalance_bins=5)
    mk_b = estimate_markov_microprice_causal(tape_b, n_imbalance_bins=5)
    assert mk_a[: cutoff + 1] == mk_b[: cutoff + 1]
    assert mk_a[cutoff + 1 :] != mk_b[cutoff + 1 :]

    # 2. Causal rolling Kyle's lambda: bit-for-bit invariant on 0..cutoff, diverges after cutoff
    sv_a = [tk.trade_signed_vol for tk in tape_a]
    dp_a = [0.0] + [tape_a[i].mid_px - tape_a[i - 1].mid_px for i in range(1, len(tape_a))]
    sv_b = [tk.trade_signed_vol for tk in tape_b]
    dp_b = [0.0] + [tape_b[i].mid_px - tape_b[i - 1].mid_px for i in range(1, len(tape_b))]
    ky_a = compute_kyles_lambda_causal(sv_a, dp_a, window=40)
    ky_b = compute_kyles_lambda_causal(sv_b, dp_b, window=40)
    assert ky_a[: cutoff + 1] == ky_b[: cutoff + 1]
    assert ky_a[cutoff + 1 :] != ky_b[cutoff + 1 :]

    # 3. Multi-level OFI: bit-for-bit invariant on 0..cutoff, diverges after cutoff
    ofi_a = compute_multilevel_ofi_causal(tape_a, levels=5, decay=0.6)
    ofi_b = compute_multilevel_ofi_causal(tape_b, levels=5, decay=0.6)
    assert ofi_a[: cutoff + 1] == ofi_b[: cutoff + 1]
    assert ofi_a[cutoff + 1 :] != ofi_b[cutoff + 1 :]

    # 4. Causal maker replay: microstructure states & per-step decision/PnL traces bit-for-bit invariant!
    sim_a = simulate_microprice_maker_causal(tape_a, kyle_window=25)
    sim_b = simulate_microprice_maker_causal(tape_b, kyle_window=25)
    assert sim_a.microstructure_states[: cutoff + 1] == sim_b.microstructure_states[: cutoff + 1]
    assert sim_a.smart_trace[: cutoff + 1] == sim_b.smart_trace[: cutoff + 1]
    assert sim_a.naive_trace[: cutoff + 1] == sim_b.naive_trace[: cutoff + 1]
    assert sim_a.smart_trace[cutoff + 1 :] != sim_b.smart_trace[cutoff + 1 :]


def test_shuffled_label_null_control():
    """Shuffling future mid returns against causal microprice edge yields ~0 correlation."""
    rng = np.random.default_rng(271828)
    tape = _build_mixed_regime_tape(seed=77)
    states = compute_microstructure_states_causal(tape)
    edges = np.array([s.microprice_edge_bp for s in states[:-1]], dtype=np.float64)
    mids = np.array([s.mid_px for s in states], dtype=np.float64)
    fwd_ret = np.diff(mids) / mids[:-1]

    corrs = []
    for _ in range(200):
        shuf = rng.permutation(fwd_ret)
        corrs.append(float(np.corrcoef(edges, shuf)[0, 1]))
    assert abs(float(np.mean(corrs))) < 0.03


# ---------------------------------------------------------------------------
# 7. Strict JSON Safety (allow_nan=False) & AST Static Purity Audit
# ---------------------------------------------------------------------------


def test_strict_json_allow_nan_false_serialization():
    tape = _build_mixed_regime_tape(seed=13)
    # Include a stale tick and an invalid crossed tick to verify safe finite degradation
    stale_tick = _make_l2_tick(
        event_ms=tape[-1].event_ms + 500,
        recv_ms=tape[-1].event_ms + 45_000,  # > 30s stale on arrival
        mid=100.0,
    )
    crossed_tick = L2OrderBookTick(
        event_ms=tape[-1].event_ms + 1_000,
        bids=((101.0, 5.0),),
        asks=((100.0, 5.0),),
    )
    full_tape = tape[:60] + [stale_tick, crossed_tick]

    sim = simulate_microprice_maker_causal(full_tape, kyle_window=20)
    decision = optimize_maker_quote_offset(
        full_tape[10],
        sim.microstructure_states[10].microprice_edge_bp,
        sim.microstructure_states[10].kyles_lambda,
        queue_ahead_base=5.0,
        order_qty_base=1.0,
    )
    assert isinstance(sim.microstructure_states[10], MicrostructureState)
    assert sim.microstructure_states[-2].is_stale is True
    assert sim.microstructure_states[-2].valid is False
    assert sim.microstructure_states[-1].valid is False

    payload = {
        "tick": full_tape[0].to_dict(),
        "weighted_mid": compute_weighted_mid_and_imbalance(full_tape[0]).to_dict(),
        "decision": decision.to_dict(),
        "simulation": sim.to_dict(),
    }
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["simulation"]["smart_maker"]["quotes_posted"] >= 0


def test_ast_static_purity_zero_network_signing_or_io():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_imports = {
        "__future__",
        "collections",
        "dataclasses",
        "math",
        "typing",
        "numpy",
    }
    forbidden_modules = {
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "http",
        "socket",
        "ssl",
        "websockets",
        "ccxt",
        "web3",
        "eth_account",
        "eth_keys",
        "eth_utils",
        "solders",
        "solana",
        "subprocess",
        "os",
        "pathlib",
        "shutil",
        "time",
        "datetime",
        "pandas",
        "io",
        "json",
    }

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".")[0])

    assert imported_roots.isdisjoint(forbidden_modules), (
        f"Forbidden imports found: {imported_roots & forbidden_modules}"
    )
    assert imported_roots <= allowed_top_imports, (
        f"Unexpected non-pure imports found: {imported_roots - allowed_top_imports}"
    )

    forbidden_calls = {"open", "eval", "exec", "__import__", "compile", "input"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_calls, (
                f"Forbidden builtin call {node.func.id!r} found in {MODULE_PATH}"
            )

    forbidden_patterns = (
        r"\bweb3\b",
        r"\beth_account\b",
        r"\bprivate_key\b",
        r"\bmnemonic\b",
        r"\bsign_transaction\b",
        r"\bsend_raw_transaction\b",
        r"\bWallet\b",
        r"https?://",
        r"wss?://",
    )
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden safety token matched {pat!r} in {MODULE_PATH}"
        )

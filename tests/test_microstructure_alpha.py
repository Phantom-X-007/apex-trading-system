"""Offline verification suite for apex/strategies/microstructure_alpha.py.

Covers:
  1. Exact multi-level Cont-Kukanov-Stoikov OFI (`compute_ofi`) sign & magnitude on bid
     additions, cancellations, price improvements, depletions, and ask lifts across L1/L3/L5.
  2. Incremental `CausalVPIN` convergence toward 1.0 under one-sided informed sweeps vs.
     remaining low under balanced flow, multi-bucket trade splitting, and `tid` deduplication.
  3. Multi-horizon `microprice_alpha_signal` directional bounds `[-1, +1]`, toxicity flags,
     event-time vs. receipt-time clock separation, and stale-quote exclusion (`> 30_000 ms`).
  4. Queue-position fill realism (never instant top-of-book fill), strict post-only ALO tick
     safety, pick-off widen/skew defense, and `defer` abort mode.
  5. `adverse_protected_maker` strictly cutting right-tail adverse-selection loss vs.
     `naive_chasing_maker` on toxic-drift tapes (both buy & sell) while capturing maker
     savings on balanced / mean-reverting tapes.
  6. HIP-3 growth-mode (`0.3 / 0.9 bp`) vs. Hyperliquid perp (`1.5 / 4.5 bp`) fee-schedule
     sensitivity & Intafaced house MM quoting plug-in (`compute_mm_quote_guidance`).
  7. Bit-for-bit lookahead perturbation invariance across `CausalVPIN`,
     `compute_microstructure_series`, and `simulate_smart_passive_execution`, plus
     shuffled-label null control (`docs/GROUND_TRUTH.md` §6.5).
  8. AST static safety invariant: pure `stdlib + numpy` only, zero network/signing/key/I/O.
"""
from __future__ import annotations

import ast
import math
from pathlib import Path
import re
from typing import List

import numpy as np
import pytest

from apex.strategies.microstructure_alpha import (
    BBOSnapshot,
    CausalVPIN,
    FEE_SCHEDULES,
    HIP3_GROWTH_FEES,
    HL_PERP_FEES,
    INTAFACED_HOUSE_MM_FEES,
    OrderBookSnapshot,
    SmartPassiveConfig,
    SmartPassiveExecutor,
    TapeEvent,
    TradeEvent,
    compute_microstructure_series,
    compute_ofi,
    hl_tick,
    microprice_alpha_signal,
    passive_limit_price,
    simulate_smart_passive_execution,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "microstructure_alpha.py"


def _make_l5_book(
    event_ms: int,
    bid_pxs: List[float],
    bid_szs: List[float],
    ask_pxs: List[float],
    ask_szs: List[float],
    *,
    recv_ms: int | None = None,
) -> OrderBookSnapshot:
    return OrderBookSnapshot(
        event_ms=event_ms,
        recv_ms=recv_ms,
        bids=tuple(zip(bid_pxs, bid_szs)),
        asks=tuple(zip(ask_pxs, ask_szs)),
    )


# ---------------------------------------------------------------------------
# 1. Exact Multi-Level Cont-Kukanov-Stoikov OFI (`compute_ofi`)
# ---------------------------------------------------------------------------


def test_compute_ofi_exact_signs_and_magnitudes_all_cases():
    base = _make_l5_book(
        1_000,
        [100.00, 99.99, 99.98, 99.97, 99.96],
        [10.0, 20.0, 30.0, 40.0, 50.0],
        [100.01, 100.02, 100.03, 100.04, 100.05],
        [12.0, 22.0, 32.0, 42.0, 52.0],
    )

    # Case A: Bid addition at unchanged L1 (+15) -> exact OFI_L1 = +15
    bid_add = _make_l5_book(
        2_000,
        [100.00, 99.99, 99.98, 99.97, 99.96],
        [25.0, 20.0, 30.0, 40.0, 50.0],
        [100.01, 100.02, 100.03, 100.04, 100.05],
        [12.0, 22.0, 32.0, 42.0, 52.0],
    )
    res_add = compute_ofi(base, bid_add, levels=5)
    assert res_add.ofi_l1 == pytest.approx(15.0, abs=1e-12)
    assert res_add.ofi_l3 == pytest.approx(15.0, abs=1e-12)
    assert res_add.ofi_l5 == pytest.approx(15.0, abs=1e-12)
    assert res_add.bid_flow == (15.0, 0.0, 0.0, 0.0, 0.0)
    assert res_add.ask_flow == (0.0, 0.0, 0.0, 0.0, 0.0)
    assert 0.0 < res_add.normalized_ofi <= 1.0

    # Case B: Bid cancellation at unchanged L1 (-7) -> exact OFI_L1 = -7
    bid_cancel = _make_l5_book(
        2_000,
        [100.00, 99.99, 99.98, 99.97, 99.96],
        [3.0, 20.0, 30.0, 40.0, 50.0],
        [100.01, 100.02, 100.03, 100.04, 100.05],
        [12.0, 22.0, 32.0, 42.0, 52.0],
    )
    res_cxl = compute_ofi(base, bid_cancel, levels=5)
    assert res_cxl.ofi_l1 == pytest.approx(-7.0, abs=1e-12)
    assert res_cxl.normalized_ofi < 0.0

    # Case C: Ask fully lifted (L1 ask steps UP 100.01 -> 100.02 with new size 35)
    # Cont-Kukanov-Stoikov: ask price rose -> e_a = -q_prev_ask = -12 -> OFI = -(-12) = +12!
    ask_lift = _make_l5_book(
        2_000,
        [100.00, 99.99, 99.98, 99.97, 99.96],
        [10.0, 20.0, 30.0, 40.0, 50.0],
        [100.02, 100.03, 100.04, 100.05, 100.06],
        [35.0, 32.0, 42.0, 52.0, 60.0],
    )
    res_lift = compute_ofi(base, ask_lift, levels=5)
    assert res_lift.ofi_l1 == pytest.approx(12.0, abs=1e-12)
    # Every ask level stepped up, so e_a = (-12, -22, -32, -42, -52) -> positive buying OFI!
    assert res_lift.ask_flow == pytest.approx((-12.0, -22.0, -32.0, -42.0, -52.0), abs=1e-12)
    assert res_lift.ofi_l3 == pytest.approx(12.0 + 22.0 + 32.0, abs=1e-12)
    assert res_lift.ofi_l5 == pytest.approx(12.0 + 22.0 + 32.0 + 42.0 + 52.0, abs=1e-12)

    # Case D: Multi-level simultaneous event:
    # L1 bid steps UP to 100.005 (q=18 -> e_b = +18); L2 bid unchanged (+0);
    # L3 bid drops to 99.975 (e_b = -30); L4 ask steps DOWN to 100.035 (q=14 -> e_a = +14 -> OFI = -14);
    # L5 ask partially lifted at same price 100.05 (52 -> 40 -> e_a = -12 -> OFI = +12).
    multi = _make_l5_book(
        2_000,
        [100.005, 99.99, 99.975, 99.97, 99.96],
        [18.0, 20.0, 100.0, 40.0, 50.0],
        [100.01, 100.02, 100.03, 100.035, 100.05],
        [12.0, 22.0, 32.0, 14.0, 40.0],
    )
    res_m = compute_ofi(base, multi, levels=5)
    assert res_m.level_ofi == pytest.approx((18.0, 0.0, -30.0, -14.0, 12.0), abs=1e-12)
    assert res_m.ofi_l1 == pytest.approx(18.0, abs=1e-12)
    assert res_m.ofi_l3 == pytest.approx(18.0 - 30.0, abs=1e-12)
    assert res_m.ofi_l5 == pytest.approx(18.0 - 30.0 - 14.0 + 12.0, abs=1e-12)
    assert -1.0 <= res_m.normalized_ofi <= 1.0

    # Dict and BBOSnapshot inputs work identically to OrderBookSnapshot for L1
    bbo0 = BBOSnapshot(1_000, 100.00, 10.0, 100.01, 12.0)
    bbo1 = BBOSnapshot(2_000, 100.00, 25.0, 100.01, 12.0)
    res_bbo = compute_ofi(bbo0, bbo1, levels=5)
    res_dict = compute_ofi(
        {"bids": [(100.00, 10.0)], "asks": [(100.01, 12.0)]},
        {"bids": [(100.00, 25.0)], "asks": [(100.01, 12.0)]},
        levels=5,
    )
    assert res_bbo.ofi_l1 == pytest.approx(15.0)
    assert res_bbo.normalized_ofi == pytest.approx(res_dict.normalized_ofi, abs=1e-12)
    # Single-level normalization cancels L1 weight identically regardless of levels=1 vs 5
    res_l1_only = compute_ofi(bbo0, bbo1, levels=1)
    assert res_bbo.normalized_ofi == pytest.approx(res_l1_only.normalized_ofi, abs=1e-12)


# ---------------------------------------------------------------------------
# 2. Causal VPIN Estimator (`CausalVPIN`)
# ---------------------------------------------------------------------------


def test_causal_vpin_informed_sweep_vs_balanced_and_splitting_dedupe():
    # One-sided informed buy sweep -> VPIN converges strictly to 1.0
    vpin_toxic = CausalVPIN(bucket_vol=20.0, n_buckets=10)
    assert vpin_toxic.vpin == 0.0
    for i in range(40):
        vpin_toxic.update(5.0, +1, price=100.0 + 0.01 * i, event_ms=1_000 + i * 100, tid=i)
    assert vpin_toxic.is_warm is True
    assert vpin_toxic.completed_buckets == 10
    assert vpin_toxic.vpin == pytest.approx(1.0, abs=1e-12)
    assert vpin_toxic.signed_imbalance == pytest.approx(1.0, abs=1e-12)

    # One-sided informed sell sweep -> VPIN = 1.0, signed_imbalance = -1.0
    vpin_sell = CausalVPIN(bucket_vol=20.0, n_buckets=10)
    # Single massive trade spanning 12.5 buckets tests exact multi-bucket carry-over
    vpin_sell.update(250.0, -1, price=99.0, event_ms=2_000, tid=999)
    assert vpin_sell.completed_buckets == 12
    assert vpin_sell.vpin == pytest.approx(1.0, abs=1e-12)
    assert vpin_sell.signed_imbalance == pytest.approx(-1.0, abs=1e-12)

    # Duplicate tid replay must be ignored completely (no double-counting!)
    vpin_dup = CausalVPIN(bucket_vol=10.0, n_buckets=5)
    vpin_dup.update(10.0, +1, tid=42)
    assert vpin_dup.completed_buckets == 1
    assert vpin_dup.vpin == pytest.approx(1.0)
    # Replay same tid=42 as sell (or buy): must NOT alter state!
    vpin_dup.update(10.0, -1, tid=42)
    assert vpin_dup.completed_buckets == 1
    assert vpin_dup.total_volume == pytest.approx(10.0)
    assert vpin_dup.vpin == pytest.approx(1.0)

    # Balanced alternating flow -> VPIN stays at 0.0
    vpin_bal = CausalVPIN(bucket_vol=20.0, n_buckets=10)
    for i in range(40):
        side = +1 if i % 2 == 0 else -1
        vpin_bal.update(10.0, side, price=100.0, event_ms=1_000 + i * 100, tid=1000 + i)
    assert vpin_bal.is_warm is True
    assert vpin_bal.vpin == pytest.approx(0.0, abs=1e-12)
    assert vpin_bal.signed_imbalance == pytest.approx(0.0, abs=1e-12)

    # Regime transition: balanced -> sudden informed sweep rises monotonically toward 1.0
    prev = vpin_bal.vpin
    for i in range(10):
        curr = vpin_bal.update(20.0, +1, tid=2000 + i)
        assert curr >= prev - 1e-12
        prev = curr
    assert vpin_bal.vpin == pytest.approx(1.0, abs=1e-12)


# ---------------------------------------------------------------------------
# 3. Micro-Price Alpha Signal, Stale Exclusion & Clock Separation
# ---------------------------------------------------------------------------


def test_microprice_alpha_signal_bounds_direction_and_stale_exclusion():
    t0 = 1_700_000_000_000

    # Bullish sequence: bid depth builds, ask lifts, buy trades sweep
    bull_quotes = [
        BBOSnapshot(t0 + 0, 99.99, 20.0, 100.01, 20.0),
        BBOSnapshot(t0 + 2_000, 99.99, 55.0, 100.01, 12.0),
        BBOSnapshot(t0 + 4_000, 100.00, 75.0, 100.02, 8.0),
        BBOSnapshot(t0 + 6_000, 100.01, 90.0, 100.03, 5.0),
    ]
    bull_trades = [
        TradeEvent(t0 + 1_000 + i * 500, 100.01 + 0.002 * i, 15.0, +1, tid=i)
        for i in range(10)
    ]
    sig_bull = microprice_alpha_signal(
        bull_quotes, bull_trades, max_age_ms=30_000, vpin_bucket_vol=15.0, vpin_n_buckets=5
    )
    assert sig_bull.valid is True
    assert sig_bull.is_stale is False
    assert 0.5 < sig_bull.alpha_score <= 1.0
    assert sig_bull.microprice > sig_bull.mid
    assert sig_bull.microprice_skew > 0.5
    assert sig_bull.ofi_multi > 0.3
    assert sig_bull.vpin == pytest.approx(1.0, abs=1e-12)
    assert sig_bull.toxic_flag is True
    assert sig_bull.toxicity_regime == "toxic"

    # Symmetric bearish sequence produces negative alpha_score in [-1, 0)
    bear_quotes = [
        BBOSnapshot(t0 + 0, 99.99, 20.0, 100.01, 20.0),
        BBOSnapshot(t0 + 2_000, 99.99, 12.0, 100.01, 55.0),
        BBOSnapshot(t0 + 4_000, 99.98, 8.0, 100.00, 75.0),
        BBOSnapshot(t0 + 6_000, 99.97, 5.0, 99.99, 90.0),
    ]
    bear_trades = [
        TradeEvent(t0 + 1_000 + i * 500, 99.99 - 0.002 * i, 15.0, -1, tid=100 + i)
        for i in range(10)
    ]
    sig_bear = microprice_alpha_signal(
        bear_quotes, bear_trades, max_age_ms=30_000, vpin_bucket_vol=15.0, vpin_n_buckets=5
    )
    assert sig_bear.valid is True
    assert -1.0 <= sig_bear.alpha_score < -0.5
    assert sig_bear.microprice < sig_bear.mid
    assert sig_bear.vpin == pytest.approx(1.0, abs=1e-12)
    assert sig_bear.vpin_signed == pytest.approx(-1.0, abs=1e-12)

    # Stale-quote exclusion (> 30_000 ms): as_of_ms is 35s after latest quote event_ms
    sig_stale = microprice_alpha_signal(
        bull_quotes,
        bull_trades,
        max_age_ms=30_000,
        as_of_ms=t0 + 6_000 + 30_001,
    )
    assert sig_stale.valid is False
    assert sig_stale.is_stale is True
    assert sig_stale.alpha_score == 0.0
    assert sig_stale.toxic_flag is True
    assert sig_stale.toxicity_regime == "stale"
    assert sig_stale.quote_age_ms == 30_001

    # Exactly at boundary (30_000 ms) is still fresh
    sig_boundary = microprice_alpha_signal(
        bull_quotes,
        bull_trades,
        max_age_ms=30_000,
        as_of_ms=t0 + 6_000 + 30_000,
    )
    assert sig_boundary.valid is True
    assert sig_boundary.is_stale is False

    # Clock separation: quote whose event_ms <= as_of_ms but recv_ms > as_of_ms is UNARRIVED!
    late_arriving = [
        BBOSnapshot(event_ms=t0, recv_ms=t0 + 100, bid=99.99, bid_sz=20.0, ask=100.01, ask_sz=20.0),
        # Exchange event at t0 + 1_000, but network delivered at t0 + 5_000!
        BBOSnapshot(event_ms=t0 + 1_000, recv_ms=t0 + 5_000, bid=105.00, bid_sz=500.0, ask=105.02, ask_sz=1.0),
    ]
    sig_before_recv = microprice_alpha_signal(late_arriving, [], max_age_ms=30_000, as_of_ms=t0 + 2_000)
    assert sig_before_recv.valid is True
    assert sig_before_recv.mid == pytest.approx(100.00)
    assert sig_before_recv.n_fresh_quotes == 1

    # Stale upon arrival: recv_ms - event_ms = 35_000 > 30_000 -> excluded even at recv_ms!
    stale_on_arrival = [
        BBOSnapshot(event_ms=t0, recv_ms=t0 + 35_000, bid=99.99, bid_sz=20.0, ask=100.01, ask_sz=20.0),
    ]
    sig_arr_stale = microprice_alpha_signal(stale_on_arrival, [], max_age_ms=30_000)
    assert sig_arr_stale.valid is False
    assert sig_arr_stale.is_stale is True
    assert sig_arr_stale.alpha_score == 0.0


# ---------------------------------------------------------------------------
# 4. Execution Realism: Queue-Position Fills, Toxic Drift vs Balanced Tapes
# ---------------------------------------------------------------------------


def _build_toxic_drift_tape(
    side: int,
    *,
    n_steps: int = 60,
    drift_per_step_bp: float = 1.5,
    half_spread_bp: float = 1.0,
    trade_sz: float = 15.0,
    touch_sz: float = 40.0,
    t0: int = 1_700_000_000_000,
) -> List[TapeEvent]:
    """Synthetic informed runaway sweep moving steadily AGAINST `side` with zero opposing fills."""
    events: List[TapeEvent] = []
    for k in range(n_steps):
        mid = 100.0 * (1.0 + side * (drift_per_step_bp * k) / 10_000.0)
        hs = mid * (half_spread_bp / 10_000.0)
        bid = round(mid - hs, 6)
        ask = round(mid + hs, 6)
        # Informed aggressors sweep in `side` direction (lifting ask for buy, hitting bid for sell)
        t_px = ask if side > 0 else bid
        # Book skew aligns with sweep (heavy chasing side, thin opposing touch)
        b_sz = touch_sz * (1.5 if side > 0 else 0.4)
        a_sz = touch_sz * (0.4 if side > 0 else 1.5)
        events.append(
            TapeEvent(
                event_ms=t0 + k * 1_000,
                recv_ms=t0 + k * 1_000 + 25,
                bid=bid,
                bid_sz=b_sz,
                ask=ask,
                ask_sz=a_sz,
                trade_px=t_px if k > 0 else None,
                trade_sz=trade_sz if k > 0 else 0.0,
                trade_side=side if k > 0 else 0,
                tid=10_000 + k if k > 0 else None,
            )
        )
    return events


def _build_balanced_tape(
    *,
    n_steps: int = 60,
    half_spread_bp: float = 2.0,
    touch_sz: float = 40.0,
    trade_sz: float = 8.0,
    t0: int = 1_700_000_000_000,
) -> List[TapeEvent]:
    """Synthetic balanced / mean-reverting two-sided tape on valid HL 5-sig-fig ticks."""
    events: List[TapeEvent] = []
    tick = hl_tick(100.0)  # 0.01
    hs_ticks = max(1, int(round((100.0 * half_spread_bp / 10_000.0) / tick)))
    for k in range(n_steps):
        # Gentle +-1 tick mean-reverting oscillation quantized strictly to venue tick grid
        shift = tick * (1 if (k % 6 in (1, 2)) else (-1 if (k % 6 in (4, 5)) else 0))
        mid = 100.0 + shift
        bid = round(mid - hs_ticks * tick, 4)
        ask = round(mid + hs_ticks * tick, 4)
        # Perfectly balanced alternating buy/sell prints at the touches
        t_side = -1 if (k % 2 == 1) else +1
        t_px = bid if t_side < 0 else ask
        events.append(
            TapeEvent(
                event_ms=t0 + k * 1_000,
                recv_ms=t0 + k * 1_000 + 20,
                bid=bid,
                bid_sz=touch_sz,
                ask=ask,
                ask_sz=touch_sz,
                trade_px=t_px if k > 0 else None,
                trade_sz=trade_sz if k > 0 else 0.0,
                trade_side=t_side if k > 0 else 0,
                tid=20_000 + k if k > 0 else None,
            )
        )
    return events


def test_adverse_protected_cuts_toxic_tail_and_captures_balanced_maker_savings():
    # 1. Toxic runaway drift (both buy and sell sides):
    #    naive_chasing_maker chases all the way up/down (~88 bp loss);
    #    adverse_protected_maker aborts early at fee-differential threshold (~4 bp)!
    for side in (+1, -1):
        toxic_tape = _build_toxic_drift_tape(side, n_steps=60, drift_per_step_bp=1.5)
        comp = simulate_smart_passive_execution(
            target_side=side,
            target_qty=50.0,
            tape_events=toxic_tape,
            maker_fee_bp=1.5,
            taker_fee_bp=4.5,
            max_adverse_drift_bp=12.0,
            vpin_abort=0.75,
            queue_ahead_frac=0.5,
        )
        prot = comp.adverse_protected_maker
        naive = comp.naive_chasing_maker
        imm = comp.immediate_taker

        assert prot.aborted is True
        assert prot.abort_reason == "vpin_fee_diff_abort"
        assert prot.peak_vpin >= 0.75
        # Protected loss vs immediate taker is tightly bounded near fee_diff_threshold (~4-6 bp),
        # while naive chaser bleeds > 70 bp!
        assert prot.is_bp < imm.is_bp + 8.0
        assert naive.is_bp > imm.is_bp + 70.0
        assert comp.protected_vs_naive_bp > 65.0
        assert naive.reprices >= 10
        assert prot.reprices <= 2

    # 2. Balanced / mean-reverting tape (both buy and sell sides):
    #    adverse_protected_maker stays calm (low VPIN), drains queue realistically,
    #    fills 100% passively as ALO maker, and beats immediate taker by > 5 bp!
    bal_tape = _build_balanced_tape(n_steps=60, half_spread_bp=1.5, touch_sz=40.0, trade_sz=8.0)
    for side in (+1, -1):
        comp_bal = simulate_smart_passive_execution(
            target_side=side,
            target_qty=40.0,
            tape_events=bal_tape,
            maker_fee_bp=1.5,
            taker_fee_bp=4.5,
            max_adverse_drift_bp=12.0,
            vpin_abort=0.75,
            queue_ahead_frac=0.5,
        )
        prot_b = comp_bal.adverse_protected_maker
        assert prot_b.aborted is False
        assert prot_b.maker_fill_ratio == pytest.approx(1.0, abs=1e-9)
        assert prot_b.peak_vpin < 0.35
        assert comp_bal.protected_vs_taker_bp > 5.0
        assert prot_b.is_bp < comp_bal.immediate_taker.is_bp


def test_queue_position_realism_alo_safety_pickoff_widen_and_defer_mode():
    t0 = 1_700_000_000_000
    # Strict queue-position test: touch_sz = 100, queue_ahead_frac = 0.5 -> 50 ahead of us!
    # Trade 1 sells 40 at 99.99 -> MUST fill 0 (only drains 40 of 50 queue).
    # Trade 2 sells 25 at 99.99 -> drains final 10 queue, fills exactly 15!
    # Trade 3 is a duplicate tid replay of Trade 2 -> MUST fill 0!
    # Trade 4 sells 50 through p_lim at 99.98 -> fills remaining 35 at p_lim (99.99)!
    q_tape = [
        TapeEvent(t0 + 0, 99.99, 100.0, 100.01, 100.0),
        TapeEvent(t0 + 1_000, 99.99, 100.0, 100.01, 100.0, trade_px=99.99, trade_sz=40.0, trade_side=-1, tid=1),
        TapeEvent(t0 + 2_000, 99.99, 100.0, 100.01, 100.0, trade_px=99.99, trade_sz=25.0, trade_side=-1, tid=2),
        TapeEvent(t0 + 2_500, 99.99, 100.0, 100.01, 100.0, trade_px=99.99, trade_sz=25.0, trade_side=-1, tid=2),  # replay
        TapeEvent(t0 + 3_000, 99.98, 100.0, 100.00, 100.0, trade_px=99.98, trade_sz=50.0, trade_side=-1, tid=3),
    ]
    comp_q = simulate_smart_passive_execution(
        +1, 50.0, q_tape, queue_ahead_frac=0.5, vpin_bucket_vol=200.0
    )
    prot_q = comp_q.adverse_protected_maker
    # Verify step-by-step remaining qty matches exact FIFO queue math (50 -> 50 -> 35 -> 35 -> 0)
    rems = [d.remaining_qty for d in prot_q.decision_trace]
    assert rems == pytest.approx([50.0, 50.0, 35.0, 35.0, 0.0], abs=1e-9)
    assert prot_q.maker_fill_ratio == pytest.approx(1.0)
    assert prot_q.avg_raw_px == pytest.approx(99.99, abs=1e-9)

    # ALO tick safety across price magnitudes (Hyperliquid 5-sig-fig rule)
    for px in (0.12345, 2.3456, 99.99, 3456.7, 94500.0):
        t = hl_tick(px)
        bid = px - t
        ask = px + t
        buy_lim = passive_limit_price(+1, bid, ask)
        sell_lim = passive_limit_price(-1, bid, ask)
        assert buy_lim < ask
        assert sell_lim > bid
        assert passive_limit_price(+1, bid, ask, offset_bp=5.0) <= buy_lim
        assert passive_limit_price(-1, bid, ask, offset_bp=5.0) >= sell_lim

    # Pick-off widen/skew defense: informed sellers hammer bid queue at 99.99 before breakdown
    pickoff_tape: List[TapeEvent] = [
        TapeEvent(t0 + 0, 99.99, 100.0, 100.01, 100.0),  # queue_ahead = 50 at 99.99
        # First two aggressive sells eat into queue at 99.99 while bid thins & ask stacks
        TapeEvent(
            t0 + 1_000, 99.99, 60.0, 100.01, 130.0,
            trade_px=99.99, trade_sz=20.0, trade_side=-1, tid=501,
        ),
        TapeEvent(
            t0 + 2_000, 99.99, 20.0, 100.01, 160.0,
            trade_px=99.99, trade_sz=20.0, trade_side=-1, tid=502,
        ),
    ]
    for k in range(3, 20):
        mid = 100.0 - 0.01 * (k - 2)  # breakdown after bid queue swept
        bid = round(mid - 0.01, 4)
        ask = round(mid + 0.01, 4)
        pickoff_tape.append(
            TapeEvent(
                t0 + k * 1_000,
                bid=bid,
                bid_sz=15.0,
                ask=ask,
                ask_sz=140.0,
                trade_px=bid,
                trade_sz=20.0,
                trade_side=-1,
                tid=500 + k,
            )
        )
    comp_po = simulate_smart_passive_execution(
        +1, 40.0, pickoff_tape, vpin_bucket_vol=15.0, queue_ahead_frac=0.5
    )
    assert comp_po.adverse_protected_maker.widen_events >= 1
    assert comp_po.adverse_protected_maker.aborted is False
    assert comp_po.adverse_protected_maker.maker_fill_ratio == pytest.approx(1.0)
    # Stepping back behind touch avoids pick-off at 99.99 and achieves strictly better fill price
    assert comp_po.adverse_protected_maker.is_bp < comp_po.naive_chasing_maker.is_bp

    # Defer mode on toxic runaway tape pulls quote instead of crossing immediately
    toxic_buy = _build_toxic_drift_tape(+1, n_steps=25, drift_per_step_bp=1.5)
    comp_def = simulate_smart_passive_execution(
        +1, 50.0, toxic_buy, abort_action="defer"
    )
    assert comp_def.adverse_protected_maker.aborted is True
    assert comp_def.adverse_protected_maker.filled_taker == 0.0
    assert comp_def.adverse_protected_maker.unfilled_qty == pytest.approx(50.0)
    assert any(d.action == "abort_defer" for d in comp_def.adverse_protected_maker.decision_trace)


# ---------------------------------------------------------------------------
# 5. HIP-3 Growth-Mode (0.3 / 0.9 bp) Fee Sensitivity & Intafaced MM Plug-In
# ---------------------------------------------------------------------------


def test_hip3_growth_mode_fee_sensitivity_and_intafaced_mm_guidance():
    assert HL_PERP_FEES.maker_fee_bp == 1.5 and HL_PERP_FEES.taker_fee_bp == 4.5
    assert HIP3_GROWTH_FEES.maker_fee_bp == 0.3 and HIP3_GROWTH_FEES.taker_fee_bp == 0.9
    assert FEE_SCHEDULES["hyperliquid_hip3_growth"] == HIP3_GROWTH_FEES

    # Gradual toxic drift (+0.8 bp per step, half_spread = 1.0 bp):
    #   HIP-3 growth fee_diff_threshold = (0.9 - 0.3) + 1.0 = 1.6 bp -> aborts EARLY (~step 2-3)!
    #   HL perp fee_diff_threshold      = (4.5 - 1.5) + 1.0 = 4.0 bp -> stays patient until ~step 5!
    gradual_toxic = _build_toxic_drift_tape(
        +1, n_steps=40, drift_per_step_bp=0.8, half_spread_bp=1.0, trade_sz=25.0
    )
    comp_hl = simulate_smart_passive_execution(
        +1,
        50.0,
        gradual_toxic,
        maker_fee_bp=HL_PERP_FEES.maker_fee_bp,
        taker_fee_bp=HL_PERP_FEES.taker_fee_bp,
        taker_slip_bp=HL_PERP_FEES.taker_slip_bp,
        vpin_bucket_vol=20.0,
    )
    comp_hip3 = simulate_smart_passive_execution(
        +1,
        50.0,
        gradual_toxic,
        maker_fee_bp=HIP3_GROWTH_FEES.maker_fee_bp,
        taker_fee_bp=HIP3_GROWTH_FEES.taker_fee_bp,
        taker_slip_bp=HIP3_GROWTH_FEES.taker_slip_bp,
        vpin_bucket_vol=20.0,
    )

    assert comp_hip3.fee_diff_threshold_bp == pytest.approx(1.6, abs=0.05)
    assert comp_hl.fee_diff_threshold_bp == pytest.approx(4.0, abs=0.05)
    assert comp_hip3.adverse_protected_maker.aborted is True
    assert comp_hl.adverse_protected_maker.aborted is True
    assert comp_hip3.adverse_protected_maker.abort_event_ms is not None
    assert comp_hl.adverse_protected_maker.abort_event_ms is not None
    # HIP-3 growth MUST abort strictly earlier and at strictly smaller adverse drift than HL perp!
    assert comp_hip3.adverse_protected_maker.abort_event_ms < comp_hl.adverse_protected_maker.abort_event_ms
    assert comp_hip3.adverse_protected_maker.abort_drift_bp < comp_hl.adverse_protected_maker.abort_drift_bp
    # And HIP-3 total IS is materially lower thanks to 0.9 bp vs 4.5 bp taker fee + earlier abort
    assert comp_hip3.adverse_protected_maker.is_bp < comp_hl.adverse_protected_maker.is_bp

    # On a balanced tape, HL perp earns larger maker-vs-taker fee savings than HIP-3 growth
    bal = _build_balanced_tape(n_steps=60, half_spread_bp=1.5, touch_sz=40.0, trade_sz=8.0)
    bal_hl = simulate_smart_passive_execution(
        +1, 40.0, bal, maker_fee_bp=1.5, taker_fee_bp=4.5, taker_slip_bp=2.0
    )
    bal_hip3 = simulate_smart_passive_execution(
        +1, 40.0, bal, maker_fee_bp=0.3, taker_fee_bp=0.9, taker_slip_bp=2.0
    )
    assert bal_hl.adverse_protected_maker.maker_fill_ratio == pytest.approx(1.0)
    assert bal_hip3.adverse_protected_maker.maker_fill_ratio == pytest.approx(1.0)
    # Exact 2.4 bp fee-differential gap between (4.5 - 1.5 = 3.0) and (0.9 - 0.3 = 0.6)
    assert (bal_hl.protected_vs_taker_bp - bal_hip3.protected_vs_taker_bp) == pytest.approx(
        2.4, abs=0.05
    )

    # Intafaced House MM plug-in guidance check across calm / elevated / toxic / stale regimes
    t0 = 1_700_000_000_000
    sig_calm = microprice_alpha_signal(
        [BBOSnapshot(t0, 99.99, 50.0, 100.01, 50.0)], [], max_age_ms=30_000
    )
    g_calm = SmartPassiveExecutor.compute_mm_quote_guidance(
        sig_calm, inventory=0.0, max_inventory=10.0, fee_schedule=INTAFACED_HOUSE_MM_FEES
    )
    assert g_calm.toxic_halt is False
    assert g_calm.recommended_action == "quote_normal"
    assert g_calm.spread_multiplier == pytest.approx(1.0)

    # Elevated toxicity + bullish alpha -> widen and defend vulnerable ask side
    sig_elev = microprice_alpha_signal(
        [
            BBOSnapshot(t0, 99.99, 20.0, 100.01, 20.0),
            BBOSnapshot(t0 + 1_000, 99.99, 80.0, 100.01, 10.0),
        ],
        [
            TradeEvent(t0 + 200, 100.01, 16.0, +1, tid=1),
            TradeEvent(t0 + 400, 99.99, 4.0, -1, tid=2),
        ],
        vpin_bucket_vol=20.0,
        vpin_n_buckets=5,
        vpin_toxic_threshold=0.75,
    )
    assert 0.45 <= sig_elev.vpin < 0.75
    g_elev = SmartPassiveExecutor.compute_mm_quote_guidance(
        sig_elev, inventory=0.0, max_inventory=10.0, fee_schedule=INTAFACED_HOUSE_MM_FEES
    )
    assert g_elev.toxic_halt is False
    assert g_elev.spread_multiplier > 1.0
    assert g_elev.ask_offset_bp > g_elev.bid_offset_bp
    assert g_elev.reservation_skew_bp > 0.0

    # Stale signal forces immediate halt_stale
    sig_stale = microprice_alpha_signal(
        [BBOSnapshot(t0, 99.99, 50.0, 100.01, 50.0)], [], max_age_ms=30_000, as_of_ms=t0 + 40_000
    )
    g_stale = SmartPassiveExecutor.compute_mm_quote_guidance(sig_stale)
    assert g_stale.toxic_halt is True
    assert g_stale.recommended_action == "halt_stale"


def test_stale_quotes_skipped_during_execution():
    t0 = 1_700_000_000_000
    tape = [
        # Stale arrival packet (recv 45s after event_ms) -> MUST be skipped!
        TapeEvent(t0, 50.0, 100.0, 50.02, 100.0, recv_ms=t0 + 45_000),
        # First fresh arrival packet -> true arrival_mid = 100.00
        TapeEvent(t0 + 46_000, 99.99, 40.0, 100.01, 40.0, recv_ms=t0 + 46_050),
        # Stale mid-stream spike packet (event_ms 40s stale) -> MUST NOT trigger false abort!
        TapeEvent(t0 + 47_000, 150.0, 40.0, 150.02, 40.0, recv_ms=t0 + 87_000),
        # Fresh fill print at 99.98 -> fills passively at 99.99!
        TapeEvent(
            t0 + 88_000, 99.98, 40.0, 100.00, 40.0, recv_ms=t0 + 88_050,
            trade_px=99.98, trade_sz=30.0, trade_side=-1, tid=77,
        ),
    ]
    comp = simulate_smart_passive_execution(+1, 20.0, tape, max_age_ms=30_000)
    prot = comp.adverse_protected_maker
    assert comp.arrival_mid == pytest.approx(100.00)
    assert prot.stale_events_skipped == 2
    assert prot.aborted is False
    assert prot.maker_fill_ratio == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 6. Bit-for-Bit Lookahead Perturbation Invariance & Shuffled-Label Control
# ---------------------------------------------------------------------------


def test_bit_for_bit_lookahead_perturbation_invariance():
    """Mutating EVERY event strictly after `cutoff` must leave ALL outputs `<= cutoff`
    bit-for-bit identical across CausalVPIN, compute_microstructure_series, and
    simulate_smart_passive_execution!
    """
    rng = np.random.default_rng(20261122)
    t0 = 1_700_000_000_000
    n = 80
    cutoff = 39

    mids = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.00008, size=n)))
    bbo_clean: List[BBOSnapshot] = []
    trades_clean: List[TradeEvent] = []
    tape_clean: List[TapeEvent] = []

    for i in range(n):
        m = float(mids[i])
        b_sz = float(rng.uniform(20.0, 80.0))
        a_sz = float(rng.uniform(20.0, 80.0))
        bid = round(m - 0.01, 4)
        ask = round(m + 0.01, 4)
        t_side = 1 if (i % 2 == 0) else -1
        t_sz = float(rng.uniform(2.0, 10.0))
        t_px = ask if t_side > 0 else bid
        ev_ms = t0 + i * 1_000
        rc_ms = ev_ms + int(rng.integers(5, 40))

        bbo_clean.append(BBOSnapshot(ev_ms, bid, b_sz, ask, a_sz, recv_ms=rc_ms))
        trades_clean.append(TradeEvent(ev_ms, t_px, t_sz, t_side, recv_ms=rc_ms, tid=i + 1))
        tape_clean.append(
            TapeEvent(
                ev_ms, bid, b_sz, ask, a_sz, recv_ms=rc_ms,
                trade_px=t_px, trade_sz=t_sz, trade_side=t_side, tid=i + 1,
            )
        )

    # Adversarially perturb EVERYTHING strictly after `cutoff`
    bbo_mut = list(bbo_clean[: cutoff + 1])
    trades_mut = list(trades_clean[: cutoff + 1])
    tape_mut = list(tape_clean[: cutoff + 1])
    for i in range(cutoff + 1, n):
        ev_ms = t0 + i * 1_000
        rc_ms = ev_ms + 10
        # Massive 5x price explosion + extreme one-sided sweep
        bid = round(500.0 + i * 2.0, 4)
        ask = round(bid + 0.50, 4)
        bbo_mut.append(BBOSnapshot(ev_ms, bid, 9_000.0, ask, 1.0, recv_ms=rc_ms))
        trades_mut.append(TradeEvent(ev_ms, ask, 500.0, +1, recv_ms=rc_ms, tid=i + 1))
        tape_mut.append(
            TapeEvent(
                ev_ms, bid, 9_000.0, ask, 1.0, recv_ms=rc_ms,
                trade_px=ask, trade_sz=500.0, trade_side=+1, tid=i + 1,
            )
        )

    # 1. CausalVPIN bit-for-bit lookahead invariance
    v1 = CausalVPIN(bucket_vol=25.0, n_buckets=10).update_batch(trades_clean)
    v2 = CausalVPIN(bucket_vol=25.0, n_buckets=10).update_batch(trades_mut)
    assert np.array_equal(v1[: cutoff + 1], v2[: cutoff + 1])
    assert not np.array_equal(v1[cutoff + 1 :], v2[cutoff + 1 :])

    # 2. Multi-horizon microprice_alpha_signal / series bit-for-bit invariance
    s1 = compute_microstructure_series(bbo_clean, trades_clean, max_age_ms=30_000, vpin_bucket_vol=25.0)
    s2 = compute_microstructure_series(bbo_mut, trades_mut, max_age_ms=30_000, vpin_bucket_vol=25.0)
    assert s1[: cutoff + 1] == s2[: cutoff + 1]
    assert s1[cutoff + 1 :] != s2[cutoff + 1 :]

    # 3. SmartPassiveExecutor / simulate_smart_passive_execution bit-for-bit invariance
    #    Use a large target_qty so execution stays active well past cutoff, verifying ALL steps <= cutoff!
    c1 = simulate_smart_passive_execution(
        +1, 500.0, tape_clean, max_adverse_drift_bp=12.0, vpin_abort=0.75, queue_ahead_frac=0.5
    )
    c2 = simulate_smart_passive_execution(
        +1, 500.0, tape_mut, max_adverse_drift_bp=12.0, vpin_abort=0.75, queue_ahead_frac=0.5
    )
    t1 = c1.adverse_protected_maker.decision_trace
    t2 = c2.adverse_protected_maker.decision_trace
    assert len(t1) > cutoff + 1
    assert len(t2) > cutoff + 1
    assert t1[: cutoff + 1] == t2[: cutoff + 1]
    assert t1[cutoff + 1 :] != t2[cutoff + 1 :]
    assert c1.adverse_protected_maker.is_bp != c2.adverse_protected_maker.is_bp


def test_shuffled_label_null_control():
    """Shuffling future returns against causal `alpha_score` yields near-zero correlation."""
    rng = np.random.default_rng(314159)
    t0 = 1_700_000_000_000
    n = 240
    mids = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.0005, size=n)))
    quotes = [
        BBOSnapshot(
            t0 + i * 1_000,
            round(float(mids[i]) - 0.01, 4),
            float(rng.uniform(10.0, 90.0)),
            round(float(mids[i]) + 0.01, 4),
            float(rng.uniform(10.0, 90.0)),
        )
        for i in range(n)
    ]
    trades = [
        TradeEvent(
            t0 + i * 1_000,
            round(float(mids[i]), 4),
            float(rng.uniform(1.0, 15.0)),
            1 if rng.random() > 0.5 else -1,
            tid=i + 1,
        )
        for i in range(n)
    ]
    series = compute_microstructure_series(quotes, trades, max_age_ms=30_000, vpin_bucket_vol=30.0)
    alphas = np.array([s.alpha_score for s in series[:-1]], dtype=np.float64)
    fwd_ret = np.diff(mids) / mids[:-1]

    corrs = []
    for _ in range(200):
        shuf = rng.permutation(fwd_ret)
        corrs.append(float(np.corrcoef(alphas, shuf)[0, 1]))
    assert abs(float(np.mean(corrs))) < 0.03


# ---------------------------------------------------------------------------
# 7. AST Static Safety Invariant (Zero Network / Signing / Keys / File I/O)
# ---------------------------------------------------------------------------


def test_ast_static_safety_zero_network_signing_or_io():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_imports = {
        "__future__",
        "bisect",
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

    forbidden_calls = {"open", "eval", "exec", "__import__"}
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

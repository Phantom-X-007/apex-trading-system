"""Offline deterministic unit, execution-realism, causality, and static-safety tests
for Edge #11: Cross-Exchange Price-Discovery Lead-Lag Micro-Alpha & Colocation Latency
Threshold Simulator (`apex/strategies/lead_lag_micro_alpha.py`).
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import re
from typing import Any, List, Sequence, Tuple

import numpy as np
import pytest

from apex.strategies.lead_lag_micro_alpha import (
    BookSnapshot,
    LatencyFrontierConfig,
    TickEvent,
    compute_price_discovery_share,
    detect_lead_lag_signal_causal,
    evaluate_lead_lag_stream_causal,
    hayashi_yoshida_lag_profile,
    simulate_latency_frontier,
    walk_l2_book,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "lead_lag_micro_alpha.py"


# ---------------------------------------------------------------------------
# Deterministic synthetic tape builders
# ---------------------------------------------------------------------------


def _make_l2_book(
    event_ms: int,
    recv_ms: int,
    mid: float,
    *,
    half_spread_bp: float = 1.0,
    level_step_bp: float = 1.0,
    level_usd: float = 20_000.0,
    n_levels: int = 5,
    venue: str = "hyperliquid",
    symbol: str = "BTC-PERP",
) -> BookSnapshot:
    half_sp = mid * (half_spread_bp / 10_000.0)
    step = mid * (level_step_bp / 10_000.0)
    bids = []
    asks = []
    for k in range(n_levels):
        b_px = round(mid - half_sp - k * step, 6)
        a_px = round(mid + half_sp + k * step, 6)
        b_sz = round(level_usd / b_px, 6)
        a_sz = round(level_usd / a_px, 6)
        bids.append((b_px, b_sz))
        asks.append((a_px, a_sz))
    return BookSnapshot(
        event_ms=event_ms,
        recv_ms=recv_ms,
        bids=tuple(bids),
        asks=tuple(asks),
        venue=venue,
        symbol=symbol,
    )


def _generate_irregular_lead_lag_ticks(
    *,
    true_lag_ms: int = 100,
    duration_ms: int = 30_000,
    mean_leader_dt_ms: float = 25.0,
    mean_follower_dt_ms: float = 35.0,
    noise_bp: float = 0.25,
    seed: int = 20261122,
) -> Tuple[List[TickEvent], List[TickEvent]]:
    """Generate two asynchronous irregular Poisson tick streams from a latent random walk
    where `follower(t) = leader(t - true_lag_ms) + noise` (if `true_lag_ms >= 0`) or
    vice versa if `true_lag_ms < 0`.
    """
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000

    # Underlying fine 1ms latent log-price process
    pad = abs(true_lag_ms) + 200
    n_ms = duration_ms + 2 * pad
    latent_log_px = math.log(100.0) + np.cumsum(rng.normal(0.0, 0.00018, size=n_ms))

    # Irregular exponential inter-arrival times (non-synchronous)
    leader_rel: List[int] = [0]
    while leader_rel[-1] < duration_ms:
        dt = max(1, int(round(rng.exponential(mean_leader_dt_ms))))
        nxt = leader_rel[-1] + dt
        if nxt <= duration_ms:
            leader_rel.append(nxt)
        else:
            break

    follower_rel: List[int] = [int(rng.integers(3, 19))]
    while follower_rel[-1] < duration_ms:
        dt = max(1, int(round(rng.exponential(mean_follower_dt_ms))))
        nxt = follower_rel[-1] + dt
        if nxt <= duration_ms:
            follower_rel.append(nxt)
        else:
            break

    leader_ticks: List[TickEvent] = []
    for idx, rel in enumerate(leader_rel):
        lp = float(latent_log_px[pad + rel])
        px = math.exp(lp)
        ev_ms = t0 + rel
        rc_ms = ev_ms + int(rng.integers(1, 5))
        leader_ticks.append(
            TickEvent(ev_ms, rc_ms, px, size=1.0, side=1, venue="binance", symbol="BTC", tid=idx + 1)
        )

    follower_ticks: List[TickEvent] = []
    for idx, rel in enumerate(follower_rel):
        # follower observes latent state shifted by true_lag_ms:
        # true_lag_ms = +100 -> follower(t) = latent(t - 100), so leader leads by 100ms
        lp = float(latent_log_px[pad + rel - true_lag_ms]) + float(
            rng.normal(0.0, noise_bp / 10_000.0)
        )
        px = math.exp(lp)
        ev_ms = t0 + rel
        rc_ms = ev_ms + int(rng.integers(1, 5))
        follower_ticks.append(
            TickEvent(
                ev_ms, rc_ms, px, size=1.0, side=1, venue="hyperliquid", symbol="BTC", tid=idx + 1
            )
        )

    return leader_ticks, follower_ticks


def _generate_shock_repricing_tape(
    *,
    n_shocks: int = 12,
    shock_bp: float = 24.0,
    reprice_ramp_ms: Tuple[Tuple[int, float], ...] = (
        (5, 0.05),
        (10, 0.20),
        (20, 0.45),
        (35, 0.72),
        (55, 0.90),
        (80, 1.00),
    ),
    half_spread_bp: float = 1.0,
    level_usd: float = 10_000.0,
) -> Tuple[List[TickEvent], List[BookSnapshot]]:
    """Build a realistic multi-shock cross-exchange repricing tape.

    At each shock `k`:
      - Leader jumps abruptly by `±shock_bp` at `ts` (`recv_ms = ts + 1`).
      - Follower L2 orderbook is still at pre-shock price at `ts`, then progressively
        reprices along `reprice_ramp_ms` (partial at 5–35ms, fully repriced by 80ms),
        so colocation orders (`rtt = 2, 10ms`) capture the stale book while slow orders
        (`rtt = 100, 200ms`) arrive after repricing and eat spread + taker fees!
    """
    t0 = 1_700_000_000_000
    leader_tape: List[TickEvent] = []
    follower_books: List[BookSnapshot] = []
    base_px = 100.0
    tid = 1

    for k in range(n_shocks):
        ts = t0 + k * 2_000
        sign = +1.0 if (k % 2 == 0) else -1.0
        target_px = base_px * (1.0 + sign * shock_bp / 10_000.0)

        # Pre-shock equilibrium quote 20ms before shock
        leader_tape.append(
            TickEvent(ts - 20, ts - 19, base_px, size=2.0, side=0, venue="binance", tid=tid)
        )
        tid += 1
        follower_books.append(
            _make_l2_book(
                ts - 20,
                ts - 19,
                base_px,
                half_spread_bp=half_spread_bp,
                level_usd=level_usd,
            )
        )

        # Leader sharp sweep at `ts`
        leader_tape.append(
            TickEvent(ts, ts + 1, target_px, size=10.0, side=int(sign), venue="binance", tid=tid)
        )
        tid += 1

        # Follower progressively reprices across `(delay_ms, fraction)` steps
        for delay_ms, frac in reprice_ramp_ms:
            f_mid = base_px + frac * (target_px - base_px)
            follower_books.append(
                _make_l2_book(
                    ts + delay_ms,
                    ts + delay_ms + 1,
                    f_mid,
                    half_spread_bp=half_spread_bp,
                    level_usd=level_usd,
                )
            )

        # Post-shock settled follower book for exit
        follower_books.append(
            _make_l2_book(
                ts + 700,
                ts + 701,
                target_px,
                half_spread_bp=half_spread_bp,
                level_usd=level_usd,
            )
        )
        base_px = target_px

    return leader_tape, follower_books


def _assert_strict_json_safe(obj: Any) -> None:
    """Assert `obj` serializes strictly with `allow_nan=False` and contains only native JSON types."""
    raw = json.dumps(obj, allow_nan=False)
    parsed = json.loads(raw)
    assert parsed is not None

    def _walk(v: Any) -> None:
        if v is None or isinstance(v, (bool, int, float, str)):
            if isinstance(v, float):
                assert math.isfinite(v)
            return
        if isinstance(v, list):
            for item in v:
                _walk(item)
            return
        if isinstance(v, dict):
            for k, val in v.items():
                assert isinstance(k, str)
                _walk(val)
            return
        raise AssertionError(f"Non-JSON-native object leaked into output: {type(v)!r}")

    _walk(obj)


# ---------------------------------------------------------------------------
# 1. Exact Hayashi-Yoshida Asynchronous Lead-Lag Tests
# ---------------------------------------------------------------------------


def test_hayashi_yoshida_matches_bruteforce_double_sum_exactly():
    """Verify O(n_X log n_Y) prefix-sum HY estimator matches O(n_X * n_Y) definition bit-for-bit."""
    rng = np.random.default_rng(1337)
    t0 = 1_700_000_000_000
    t_x = t0 + np.cumsum(rng.integers(5, 45, size=60))
    t_y = t0 + np.cumsum(rng.integers(5, 45, size=55))
    p_x = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.001, size=60)))
    p_y = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.001, size=55)))

    leader = [TickEvent(int(t), int(t) + 2, float(p)) for t, p in zip(t_x, p_x)]
    follower = [TickEvent(int(t), int(t) + 2, float(p)) for t, p in zip(t_y, p_y)]

    lags = (-100, -25, 0, 25, 100)
    res = hayashi_yoshida_lag_profile(leader, follower, lag_grid_ms=lags, min_overlap_pairs=1)
    _assert_strict_json_safe(res)

    r_x = np.diff(np.log(p_x))
    r_y = np.diff(np.log(p_y))
    denom = math.sqrt(float(np.dot(r_x, r_x)) * float(np.dot(r_y, r_y)))

    for row in res["profile"]:
        lag = row["lag_ms"]
        brute_cov = 0.0
        brute_pairs = 0
        for i in range(len(r_x)):
            a, b = int(t_x[i]) + lag, int(t_x[i + 1]) + lag
            for j in range(len(r_y)):
                c, d = int(t_y[j]), int(t_y[j + 1])
                if max(a, c) < min(b, d):
                    brute_cov += float(r_x[i] * r_y[j])
                    brute_pairs += 1
        assert row["overlap_pairs"] == brute_pairs
        assert row["hy_cov"] == pytest.approx(brute_cov, rel=1e-11, abs=1e-14)
        assert row["raw_corr"] == pytest.approx(brute_cov / denom, rel=1e-11, abs=1e-12)


def test_hayashi_yoshida_detects_synthetic_100ms_lead_lag_on_irregular_timestamps():
    """Hayashi-Yoshida recovers exact +100ms leader peak, -100ms reverse peak, and 0ms sync."""
    # Positive +100ms: leader leads follower by 100ms
    leader_pos, follower_pos = _generate_irregular_lead_lag_ticks(
        true_lag_ms=100, duration_ms=40_000, seed=101
    )
    res_pos = hayashi_yoshida_lag_profile(leader_pos, follower_pos)
    _assert_strict_json_safe(res_pos)
    assert res_pos["valid"] is True
    assert res_pos["peak_lag_ms"] == 100
    assert res_pos["peak_corr"] > 0.70
    assert res_pos["peak_corr"] > res_pos["zero_lag_corr"] + 0.30
    assert res_pos["direction"] == "LEADER_LEADS"
    assert res_pos["lead_lag_ratio"] > 5.0
    assert res_pos["leader_hy_share"] > 0.80

    # Negative -100ms: follower actually leads leader by 100ms
    leader_neg, follower_neg = _generate_irregular_lead_lag_ticks(
        true_lag_ms=-100, duration_ms=40_000, seed=202
    )
    res_neg = hayashi_yoshida_lag_profile(leader_neg, follower_neg)
    assert res_neg["valid"] is True
    assert res_neg["peak_lag_ms"] == -100
    assert res_neg["peak_corr"] > 0.70
    assert res_neg["direction"] == "FOLLOWER_LEADS"
    assert res_neg["leader_hy_share"] < 0.20

    # Synchronous 0ms
    leader_sync, follower_sync = _generate_irregular_lead_lag_ticks(
        true_lag_ms=0, duration_ms=40_000, seed=303
    )
    res_sync = hayashi_yoshida_lag_profile(leader_sync, follower_sync)
    assert res_sync["valid"] is True
    assert res_sync["peak_lag_ms"] == 0
    assert res_sync["peak_corr"] > 0.70
    assert res_sync["direction"] == "SYNCHRONOUS"


def test_hayashi_yoshida_deduplicates_tid_replays_and_handles_empty_inputs():
    leader, follower = _generate_irregular_lead_lag_ticks(true_lag_ms=100, duration_ms=10_000, seed=7)
    res_clean = hayashi_yoshida_lag_profile(leader, follower)
    # Inject duplicate reconnect replays with identical tid but corrupted prices
    corrupted_replays = [
        TickEvent(ev.event_ms + 50, ev.recv_ms + 50, ev.price * 2.5, tid=ev.tid)
        for ev in leader[:20]
    ]
    res_with_replays = hayashi_yoshida_lag_profile(leader + corrupted_replays, follower)
    assert res_with_replays["peak_lag_ms"] == res_clean["peak_lag_ms"]
    assert res_with_replays["peak_corr"] == pytest.approx(res_clean["peak_corr"], abs=1e-12)

    empty = hayashi_yoshida_lag_profile([], [])
    _assert_strict_json_safe(empty)
    assert empty["valid"] is False
    assert empty["direction"] == "INCONCLUSIVE"


# ---------------------------------------------------------------------------
# 2. Hasbrouck Information Share & Gonzalo-Granger Component Share Tests
# ---------------------------------------------------------------------------


def test_hasbrouck_price_discovery_share_identifies_true_leader():
    leader, follower = _generate_irregular_lead_lag_ticks(
        true_lag_ms=100, duration_ms=120_000, noise_bp=0.20, seed=404
    )
    pd_res = compute_price_discovery_share(leader, follower, grid_ms=100, vecm_lags=2)
    _assert_strict_json_safe(pd_res)
    assert pd_res["valid"] is True
    assert pd_res["dominant_venue"] == "LEADER"
    assert pd_res["leader_is_mid"] > 0.90
    assert pd_res["leader_component_share"] > 0.85
    assert pd_res["leader_is_mid"] + pd_res["follower_is_mid"] == pytest.approx(1.0, abs=1e-9)
    assert pd_res["leader_is_lower"] <= pd_res["leader_is_mid"] <= pd_res["leader_is_upper"]

    # Reverse leader and follower -> follower becomes dominant
    pd_rev = compute_price_discovery_share(follower, leader, grid_ms=100, vecm_lags=2)
    _assert_strict_json_safe(pd_rev)
    assert pd_rev["valid"] is True
    assert pd_rev["dominant_venue"] == "FOLLOWER"
    assert pd_rev["follower_is_mid"] > 0.90
    assert pd_rev["follower_component_share"] > 0.85


# ---------------------------------------------------------------------------
# 3. Strictly Causal Signal & Defensive Maker Quote-Pull Tests
# ---------------------------------------------------------------------------


def test_detect_lead_lag_signal_causal_directions_and_defensive_maker_pull():
    t0 = 1_700_000_000_000
    f_book = _make_l2_book(t0, t0 + 2, mid=100.00, half_spread_bp=1.0)

    # 1. Leader surges +15 bp -> LONG_FOLLOWER & pull ASK for Intafaced House MM
    leader_up = [
        TickEvent(t0 - 100, t0 - 98, 100.00, tid=1),
        TickEvent(t0 + 10, t0 + 12, 100.15, tid=2),
        # Future event strictly after now_recv_ms -> MUST BE IGNORED
        TickEvent(t0 + 50, t0 + 52, 80.00, tid=3),
    ]
    sig_up = detect_lead_lag_signal_causal(
        leader_up, f_book, now_recv_ms=t0 + 20, threshold_bp=8.0, max_quote_age_ms=500.0
    )
    _assert_strict_json_safe(sig_up)
    assert sig_up["valid"] is True
    assert sig_up["direction"] == "LONG_FOLLOWER"
    assert sig_up["dislocation_bp"] == pytest.approx(15.0, abs=0.05)
    assert sig_up["n_causal_leader_events"] == 2
    assert sig_up["maker_quote_pull"] is True
    assert sig_up["pull_side"] == "ASK"

    # 2. Leader drops -14 bp -> SHORT_FOLLOWER & pull BID
    leader_dn = [
        TickEvent(t0 - 100, t0 - 98, 100.00, tid=1),
        TickEvent(t0 + 10, t0 + 12, 99.86, tid=2),
    ]
    sig_dn = detect_lead_lag_signal_causal(
        leader_dn, f_book, now_recv_ms=t0 + 20, threshold_bp=8.0, max_quote_age_ms=500.0
    )
    assert sig_dn["direction"] == "SHORT_FOLLOWER"
    assert sig_dn["dislocation_bp"] == pytest.approx(-14.0, abs=0.05)
    assert sig_dn["maker_quote_pull"] is True
    assert sig_dn["pull_side"] == "BID"

    # 3. Moderate +5 bp move: below 8 bp taker bar (FLAT), BUT above 4 bp maker pull bar -> pull ASK!
    leader_mild = [TickEvent(t0 + 10, t0 + 12, 100.05, tid=1)]
    sig_mild = detect_lead_lag_signal_causal(
        leader_mild, f_book, now_recv_ms=t0 + 20, threshold_bp=8.0, max_quote_age_ms=500.0
    )
    assert sig_mild["direction"] == "FLAT"
    assert sig_mild["maker_quote_pull"] is True
    assert sig_mild["pull_side"] == "ASK"

    # 4. Quiet +1 bp move -> FLAT and no maker pull
    leader_quiet = [TickEvent(t0 + 10, t0 + 12, 100.01, tid=1)]
    sig_quiet = detect_lead_lag_signal_causal(
        leader_quiet, f_book, now_recv_ms=t0 + 20, threshold_bp=8.0, max_quote_age_ms=500.0
    )
    assert sig_quiet["direction"] == "FLAT"
    assert sig_quiet["maker_quote_pull"] is False
    assert sig_quiet["pull_side"] == "NONE"

    # 5. Stale follower book (> max_quote_age_ms) -> fail-safe FLAT & pull BOTH
    stale_book = _make_l2_book(t0 - 900, t0 - 898, mid=100.00)
    sig_stale = detect_lead_lag_signal_causal(
        leader_up, stale_book, now_recv_ms=t0 + 20, threshold_bp=8.0, max_quote_age_ms=500.0
    )
    assert sig_stale["valid"] is False
    assert sig_stale["is_stale"] is True
    assert sig_stale["direction"] == "FLAT"
    assert sig_stale["maker_quote_pull"] is True
    assert sig_stale["pull_side"] == "BOTH"

    # 6. Wide follower spread (24 bp spread = 12 bp half-spread) with +10 bp leader move -> inside spread!
    wide_book = _make_l2_book(t0, t0 + 2, mid=100.00, half_spread_bp=12.0)
    sig_wide = detect_lead_lag_signal_causal(
        [TickEvent(t0 + 10, t0 + 12, 100.10)],
        wide_book,
        now_recv_ms=t0 + 20,
        threshold_bp=8.0,
    )
    assert sig_wide["direction"] == "FLAT"
    assert sig_wide["signal_reason"] == "inside_follower_spread"

    # 7. Basis offset adjustment: steady +12 bp cross-venue basis is removed cleanly
    sig_basis = detect_lead_lag_signal_causal(
        [TickEvent(t0 + 10, t0 + 12, 100.12)],
        f_book,
        now_recv_ms=t0 + 20,
        threshold_bp=8.0,
        basis_offset_bp=12.0,
    )
    assert sig_basis["direction"] == "FLAT"
    assert abs(sig_basis["dislocation_bp"]) < 0.05
    assert sig_basis["maker_quote_pull"] is False

    # 8. Extreme >= 2x threshold dislocation -> pull BOTH sides for Intafaced House MM
    sig_extreme = detect_lead_lag_signal_causal(
        [TickEvent(t0 + 10, t0 + 12, 100.25)],
        f_book,
        now_recv_ms=t0 + 20,
        threshold_bp=8.0,
    )
    assert sig_extreme["direction"] == "LONG_FOLLOWER"
    assert sig_extreme["maker_quote_pull"] is True
    assert sig_extreme["pull_side"] == "BOTH"


def test_book_snapshot_validation_rejects_crossed_unsorted_and_nonfinite():
    t0 = 1_700_000_000_000
    crossed = BookSnapshot(t0, t0, bids=((100.01, 10.0),), asks=((100.00, 10.0),))
    locked = BookSnapshot(t0, t0, bids=((100.00, 10.0),), asks=((100.00, 10.0),))
    unsorted_bids = BookSnapshot(
        t0, t0, bids=((99.98, 10.0), (99.99, 10.0)), asks=((100.01, 10.0),)
    )
    nan_book = BookSnapshot(t0, t0, bids=((float("nan"), 10.0),), asks=((100.01, 10.0),))
    zero_sz = BookSnapshot(t0, t0, bids=((99.99, 0.0),), asks=((100.01, 10.0),))

    for bad in (crossed, locked, unsorted_bids, nan_book, zero_sz):
        assert bad.is_valid is False
        res = detect_lead_lag_signal_causal([TickEvent(t0, t0, 100.20)], bad, now_recv_ms=t0 + 1)
        assert res["valid"] is False
        assert res["direction"] == "FLAT"
        assert res["maker_quote_pull"] is True
        assert res["pull_side"] == "BOTH"


def test_latency_frontier_md_delay_and_exact_breakeven_interpolation():
    """Explicit md_delay_ms and couple_md_delay_to_rtt degrade PnL and tighten max_viable_rtt_ms."""
    leader_tape, follower_books = _generate_shock_repricing_tape()
    base = simulate_latency_frontier(
        leader_tape,
        follower_books,
        rtt_grid_ms=(2, 10, 25, 50, 100, 200),
        taker_fee_bp=4.5,
        trade_usd=5000.0,
    )
    coupled = simulate_latency_frontier(
        leader_tape,
        follower_books,
        rtt_grid_ms=(2, 10, 25, 50, 100, 200),
        taker_fee_bp=4.5,
        trade_usd=5000.0,
        config={"couple_md_delay_to_rtt": True, "md_delay_ms": 5.0, "match_ms": 3.0},
    )
    _assert_strict_json_safe(coupled)
    assert coupled["max_viable_rtt_ms"] < base["max_viable_rtt_ms"]
    assert coupled["frontier"][0]["effective_md_delay_ms"] == pytest.approx(6.0)
    assert coupled["frontier"][0]["total_action_latency_ms"] == pytest.approx(10.0)

    # Verify exact piecewise-linear interpolation between the crossing pair
    rows = base["frontier"]
    for i in range(len(rows) - 1):
        p0, p1 = rows[i]["net_pnl_usd"], rows[i + 1]["net_pnl_usd"]
        if p0 > 0.0 and p1 <= 0.0:
            r0, r1 = rows[i]["rtt_ms"], rows[i + 1]["rtt_ms"]
            expected_be = r0 + (r1 - r0) * (p0 / (p0 - p1))
            assert base["max_viable_rtt_ms"] == pytest.approx(expected_be, rel=1e-9)
            break
    else:
        pytest.fail("Expected a positive-to-nonpositive zero-crossing on base frontier")


# ---------------------------------------------------------------------------
# 4. Colocation Latency Frontier & Execution-Realism Tests
# ---------------------------------------------------------------------------


def test_latency_frontier_strict_monotonic_pnl_decay_colocation_vs_residential():
    """PnL must strictly decay across RTT (`2ms > 25ms > 200ms`), proving colocation
    succeeds where residential PC latency (`120-250ms`) loses money after fees and spread.
    """
    leader_tape, follower_books = _generate_shock_repricing_tape()
    res = simulate_latency_frontier(
        leader_tape,
        follower_books,
        rtt_grid_ms=(2, 10, 25, 50, 100, 200),
        taker_fee_bp=4.5,
        trade_usd=5000.0,
        config=LatencyFrontierConfig(threshold_bp=8.0, hold_ms=500.0, max_quote_age_ms=500.0),
    )
    _assert_strict_json_safe(res)

    by_rtt = {int(row["rtt_ms"]): row for row in res["frontier"]}
    pnl_2 = by_rtt[2]["net_pnl_usd"]
    pnl_10 = by_rtt[10]["net_pnl_usd"]
    pnl_25 = by_rtt[25]["net_pnl_usd"]
    pnl_50 = by_rtt[50]["net_pnl_usd"]
    pnl_100 = by_rtt[100]["net_pnl_usd"]
    pnl_200 = by_rtt[200]["net_pnl_usd"]

    # Strict monotonic decay: colocation profitable, residential PC fails
    assert res["pnl_monotonic_non_increasing"] is True
    assert pnl_2 > pnl_10 > pnl_25 > pnl_50 > pnl_100 >= pnl_200
    assert pnl_2 > 0.0
    assert pnl_10 > 0.0
    assert pnl_100 < 0.0
    assert pnl_200 < 0.0

    # Exact breakeven threshold separates Tokyo VPS (~5-15ms) from residential PC (~120-250ms)
    assert 15.0 < res["max_viable_rtt_ms"] < 120.0
    assert res["tokyo_vps_viable"] is True
    assert res["residential_pc_viable"] is False
    assert res["colocation_verdict"] in ("colocation_only_tokyo_vps", "regional_vps_required")

    # Every latency tier reports fill rate, win rate, and defensive maker quote-pull counts
    assert by_rtt[2]["fill_rate"] == pytest.approx(1.0)
    assert by_rtt[2]["win_rate"] == pytest.approx(1.0)
    assert by_rtt[200]["win_rate"] == pytest.approx(0.0)
    assert by_rtt[2]["maker_pull_summary"]["total_alerts"] >= 12


def test_simulator_never_fills_at_decision_price_or_mid_and_walks_l2_depth():
    """Verify arrival-time L2 book lookup, exact multi-level depth walking, IOC rejection,
    minimum $10 order rule, and md_delay_ms / match_ms latency sensitivity.
    """
    t0 = 1_700_000_000_000
    # Decision-time book at t0: mid=100.00, bid=99.99, ask=100.01
    book_decision = BookSnapshot(
        event_ms=t0,
        recv_ms=t0,
        bids=((99.99, 50.0), (99.98, 50.0)),
        asks=((100.01, 20.0), (100.03, 50.0)),
    )
    # Book moves at t0 + 10ms BEFORE a 30ms-RTT order arrives (arrival_ms = t0 + 15ms)!
    # L1 ask is only 20 units (~$2001.20) so a $5000 order MUST walk into L2 ask at 100.09!
    book_arrival = BookSnapshot(
        event_ms=t0 + 10,
        recv_ms=t0 + 10,
        bids=((100.04, 50.0), (100.02, 50.0)),
        asks=((100.06, 20.0), (100.09, 100.0)),
    )
    # Exit book at t0 + 600ms: mid=100.20, bid=100.19 (exit MUST hit bids, never mid!)
    book_exit = BookSnapshot(
        event_ms=t0 + 600,
        recv_ms=t0 + 600,
        bids=((100.19, 100.0), (100.17, 100.0)),
        asks=((100.21, 100.0), (100.23, 100.0)),
    )

    leader_tape = [TickEvent(t0, t0, 100.20, size=5.0, side=1, tid=1)]
    res = simulate_latency_frontier(
        leader_tape,
        [book_decision, book_arrival, book_exit],
        rtt_grid_ms=(4, 30),
        taker_fee_bp=4.5,
        trade_usd=5000.0,
        config=LatencyFrontierConfig(threshold_bp=8.0, hold_ms=600.0, max_slippage_bp=50.0),
    )
    by_rtt = {int(r["rtt_ms"]): r for r in res["frontier"]}

    # At rtt=4ms (arrival_ms = t0 + 2ms): hits `book_decision` asks (NOT mid 100.00!)
    tr_fast = by_rtt[4]["trades"][0]
    assert tr_fast["entry_book_event_ms"] == t0
    assert tr_fast["entry_vwap"] > book_decision.best_ask  # walked L1 (100.01) + L2 (100.03)
    assert tr_fast["entry_vwap"] > book_decision.mid
    assert tr_fast["exit_vwap"] == pytest.approx(100.19)  # hit exit bid, NOT exit mid 100.20

    # At rtt=30ms (arrival_ms = t0 + 15ms): MUST execute on `book_arrival` (100.06 + 100.09),
    # NEVER on `book_decision` (100.01) and NEVER at mid (100.05)!
    tr_slow = by_rtt[30]["trades"][0]
    assert tr_slow["entry_book_event_ms"] == t0 + 10
    expected_l1_usd = 20.0 * 100.06
    expected_l2_qty = (5000.0 - expected_l1_usd) / 100.09
    expected_vwap = 5000.0 / (20.0 + expected_l2_qty)
    assert tr_slow["entry_vwap"] == pytest.approx(expected_vwap, rel=1e-9)
    assert tr_slow["entry_vwap"] > book_arrival.mid
    assert tr_slow["entry_vwap"] > book_decision.best_ask

    # Adding match_ms=10ms shifts rtt=4ms arrival from t0+2 to t0+12 -> hits `book_arrival`!
    res_match = simulate_latency_frontier(
        leader_tape,
        [book_decision, book_arrival, book_exit],
        rtt_grid_ms=(4,),
        taker_fee_bp=4.5,
        trade_usd=5000.0,
        config=LatencyFrontierConfig(threshold_bp=8.0, hold_ms=600.0, match_ms=10.0),
    )
    assert res_match["frontier"][0]["trades"][0]["entry_book_event_ms"] == t0 + 10

    # Tight IOC slippage band (3 bp) rejects the stale order at rtt=30ms (`iocCancelRejected`)!
    res_ioc = simulate_latency_frontier(
        leader_tape,
        [book_decision, book_arrival, book_exit],
        rtt_grid_ms=(30,),
        taker_fee_bp=4.5,
        trade_usd=5000.0,
        config=LatencyFrontierConfig(threshold_bp=8.0, hold_ms=600.0, max_slippage_bp=3.0),
    )
    assert res_ioc["frontier"][0]["orders_rejected"] == 1
    assert res_ioc["frontier"][0]["fill_rate"] == 0.0
    assert res_ioc["frontier"][0]["trades"][0]["reject_reason"] == "iocCancelRejected"

    # Minimum order notional ($10) & partial fill verification via `walk_l2_book`
    below_min = walk_l2_book(book_decision, side=+1, target_usd=5.0)
    assert below_min["filled"] is False
    assert below_min["reject_reason"] == "below_min_order"

    thin_book = BookSnapshot(
        event_ms=t0,
        recv_ms=t0,
        bids=((99.99, 5.0),),
        asks=((100.01, 10.0),),  # only ~$1,000.10 available
    )
    partial = walk_l2_book(thin_book, side=+1, target_usd=5000.0)
    assert partial["filled"] is True
    assert partial["is_partial"] is True
    assert partial["filled_usd"] == pytest.approx(1000.10)
    assert partial["fill_ratio"] == pytest.approx(1000.10 / 5000.0)


# ---------------------------------------------------------------------------
# 5. MANDATORY GROUND_TRUTH.md §0.6 / §6.5 Lookahead Shuffling & Null Controls
# ---------------------------------------------------------------------------


def test_mandatory_lookahead_shuffling_bit_for_bit_invariance():
    """GROUND_TRUTH.md §0.2 / §6.5: Scrambling ALL leader ticks and follower books strictly
    after `t0` must leave ALL causal decisions `<= t0` and ALL trades completing `<= t0`
    bit-for-bit identical!
    """
    leader_clean, books_clean = _generate_shock_repricing_tape(n_shocks=10)
    # Pick cutoff `t0` strictly mid-tape after 5 shocks have fully completed and exited
    t0 = leader_clean[0].recv_ms + 5 * 2_000 - 200

    # Violently scramble ALL future ticks and books strictly > t0
    rng = np.random.default_rng(999999)
    leader_scrambled: List[TickEvent] = []
    for ev in leader_clean:
        if ev.recv_ms <= t0 and ev.event_ms <= t0:
            leader_scrambled.append(ev)
        else:
            crazy_px = float(ev.price * rng.uniform(0.25, 4.5))
            leader_scrambled.append(
                TickEvent(
                    event_ms=ev.event_ms,
                    recv_ms=ev.recv_ms,
                    price=crazy_px,
                    size=ev.size * 50.0,
                    side=-ev.side,
                    venue=ev.venue,
                    symbol=ev.symbol,
                    tid=ev.tid,
                )
            )

    books_scrambled: List[BookSnapshot] = []
    for bk in books_clean:
        if bk.recv_ms <= t0 and bk.event_ms <= t0:
            books_scrambled.append(bk)
        else:
            crazy_mid = float(bk.mid * rng.uniform(0.25, 4.5))
            books_scrambled.append(_make_l2_book(bk.event_ms, bk.recv_ms, crazy_mid))

    # 1. Pointwise causal detector bit-for-bit invariance at every timestamp <= t0
    for ev in leader_clean:
        if ev.recv_ms <= t0:
            fb_c = max(
                (b for b in books_clean if b.recv_ms <= ev.recv_ms),
                key=lambda b: b.recv_ms,
                default=None,
            )
            fb_s = max(
                (b for b in books_scrambled if b.recv_ms <= ev.recv_ms),
                key=lambda b: b.recv_ms,
                default=None,
            )
            s_clean = detect_lead_lag_signal_causal(leader_clean, fb_c, now_recv_ms=ev.recv_ms)
            s_scram = detect_lead_lag_signal_causal(leader_scrambled, fb_s, now_recv_ms=ev.recv_ms)
            assert s_clean == s_scram

    # 2. Streaming causal evaluator bit-for-bit invariance <= t0 (and diverges > t0)
    stream_clean = evaluate_lead_lag_stream_causal(leader_clean, books_clean)
    stream_scram = evaluate_lead_lag_stream_causal(leader_scrambled, books_scrambled)
    pre_clean = [s for s in stream_clean if s["now_recv_ms"] <= t0]
    pre_scram = [s for s in stream_scram if s["now_recv_ms"] <= t0]
    post_clean = [s for s in stream_clean if s["now_recv_ms"] > t0]
    post_scram = [s for s in stream_scram if s["now_recv_ms"] > t0]
    assert len(pre_clean) >= 8
    assert pre_clean == pre_scram
    assert post_clean != post_scram

    # 3. Full latency frontier simulator bit-for-bit invariance <= t0
    cfg = LatencyFrontierConfig(threshold_bp=8.0, hold_ms=500.0, cooldown_ms=200.0)
    f_clean = simulate_latency_frontier(leader_clean, books_clean, rtt_grid_ms=(2, 25, 200), config=cfg)
    f_scram = simulate_latency_frontier(
        leader_scrambled, books_scrambled, rtt_grid_ms=(2, 25, 200), config=cfg
    )

    for row_c, row_s in zip(f_clean["frontier"], f_scram["frontier"]):
        trace_c = [d for d in row_c["decision_trace"] if d["decision_recv_ms"] <= t0]
        trace_s = [d for d in row_s["decision_trace"] if d["decision_recv_ms"] <= t0]
        assert len(trace_c) >= 8
        assert trace_c == trace_s

        trades_c = [
            tr
            for tr in row_c["trades"]
            if tr["decision_recv_ms"] <= t0
            and (tr["exit_arrival_ms"] is None or tr["exit_arrival_ms"] <= t0)
        ]
        trades_s = [
            tr
            for tr in row_s["trades"]
            if tr["decision_recv_ms"] <= t0
            and (tr["exit_arrival_ms"] is None or tr["exit_arrival_ms"] <= t0)
        ]
        assert len(trades_c) >= 4
        assert trades_c == trades_s

    # Confirm post-t0 scrambling actually changed total PnL
    assert f_clean["frontier"][0]["net_pnl_usd"] != f_scram["frontier"][0]["net_pnl_usd"]


def test_shuffled_returns_null_control_has_no_spurious_lead_lag():
    """Shuffling follower return increments destroys lead-lag correlation (null control)."""
    leader, follower = _generate_irregular_lead_lag_ticks(
        true_lag_ms=100, duration_ms=25_000, seed=555
    )
    rng = np.random.default_rng(777)
    log_p = np.log(np.array([ev.price for ev in follower], dtype=np.float64))
    rets = np.diff(log_p)

    peak_corrs = []
    for _ in range(30):
        shuf_rets = rng.permutation(rets)
        shuf_px = np.exp(np.concatenate([[log_p[0]], log_p[0] + np.cumsum(shuf_rets)]))
        shuf_follower = [
            TickEvent(ev.event_ms, ev.recv_ms, float(px), tid=ev.tid)
            for ev, px in zip(follower, shuf_px)
        ]
        hy = hayashi_yoshida_lag_profile(leader, shuf_follower, lag_grid_ms=(-100, 0, 100))
        peak_corrs.append(hy["peak_corr"])

    assert abs(float(np.mean(peak_corrs))) < 0.12


# ---------------------------------------------------------------------------
# 6. Strict JSON Safety Across Edge Cases
# ---------------------------------------------------------------------------


def test_strict_json_safety_edge_cases():
    """Every public output must pass `json.dumps(..., allow_nan=False)` even on degenerate data."""
    t0 = 1_700_000_000_000
    flat_ticks = [TickEvent(t0 + i * 50, t0 + i * 50, 100.0) for i in range(5)]
    _assert_strict_json_safe(hayashi_yoshida_lag_profile(flat_ticks, flat_ticks))
    _assert_strict_json_safe(compute_price_discovery_share(flat_ticks, flat_ticks))
    _assert_strict_json_safe(detect_lead_lag_signal_causal([], None, now_recv_ms=t0))
    _assert_strict_json_safe(
        simulate_latency_frontier(
            flat_ticks,
            [_make_l2_book(t0, t0, 100.0)],
            rtt_grid_ms=(2, 25, 200),
        )
    )


# ---------------------------------------------------------------------------
# 7. AST Static Safety Audit (Zero Network / Signing / Keys / Disk I/O)
# ---------------------------------------------------------------------------


def test_ast_static_safety_zero_network_signing_or_io():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_imports = {
        "__future__",
        "bisect",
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
        "json",
        "pickle",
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

    forbidden_calls = {"open", "eval", "exec", "__import__", "compile"}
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

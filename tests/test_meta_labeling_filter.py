"""Offline deterministic verification suite for `apex/strategies/meta_labeling_filter.py`
(`docs/pending/STRAT_META_LABELING_FILTER.md`, Marcos Lopez de Prado AFML Ch. 3, 7 & 10).

Covers:
  1. Exact triple-barrier scanning (`PT`, `SL`, `TIME`) for both long and short primary signals,
     dynamic volatility scaling, exact roundtrip fee/slippage deduction, net-of-cost binary labels,
     and right-censored truncation marking.
  2. Strict barrier-resolution purging & embargoing law (`exit_idx + embargo_bars <= t`): an open
     trade whose barrier resolves strictly after `t` (or is truncated) is NEVER admitted to training
     at bar `t` — verified both at unit level and end-to-end inside `apply_causal_meta_filter`.
  3. Pure-NumPy L2-regularized Newton-Raphson / IRLS logistic classifier (`fit_l2_logistic` &
     `predict_proba_l2_logistic`): convergence, affine scale/shift invariance under training-fold
     standardization, constant-feature & single-class Jeffreys calibration guards, and L2 shrinkage.
  4. Smooth bet-sizing function (`meta_probability_to_size`): exact `[0, 1]` bounds, threshold cut
     below `min_prob`, saturation above `max_prob`, monotonicity, power/smoothstep shapes, and NaN safety.
  5. MANDATORY `docs/GROUND_TRUTH.md §0.6` bit-for-bit lookahead shuffling test proving `p_hat`,
     `meta_size`, `sized_signals`, and full `timeseries` at `<= t0` are BIT-FOR-BIT INVARIANT
     (`check_exact=True`) when all prices, primary signals, and features strictly after `t0` are
     aggressively scrambled — PLUS prefix-truncation bit-for-bit equivalence (`[:t0+1]`).
  6. Synthetic economic demonstration:
     - Informative causal regime/vol/crowding features allow the purged meta-filter to strictly
       improve OOS Sharpe, Profit Factor, and Max Drawdown while cutting false-positive trades and
       beating climatology Brier score.
     - Pure random noise features & shuffled-label null control stay honest and shrunk toward zero
       (no fabricated alpha or overconfident probabilities).
  7. Strict RFC-8259 JSON serializability (`allow_nan=False`), edge-case / validation hygiene, and
     static AST zero-I/O, zero-network, zero-signing audit.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
from typing import Tuple

import numpy as np
import pandas as pd
import pytest

from apex.strategies import meta_labeling_filter as MLF


# ------------------------------------------------------------------------------------------------ Synthetic Data Helpers
def _synth_regime_meta_dataset(
    *,
    n_bars: int = 720,
    block_len: int = 40,
    signal_every: int = 4,
    seed: int = 202611,
) -> Tuple[pd.Series, pd.Series, pd.DataFrame, pd.Series]:
    """Generate a deterministic two-regime dataset for testing causal meta-labeling.

    Regimes alternate every `block_len` bars (known causally at bar `t` via microstructure/vol/regime
    features observable at bar `t` close):
      - Favorable trend/low-chop regime (`good == 1`): primary directional signal aligns with positive
        subsequent drift -> high probability of hitting PT net of 12 bp roundtrip cost.
      - Hostile whipsaw/high-crowding regime (`good == 0`): primary directional signal is inverted /
        whipsawed -> high probability of hitting SL, dragging unfiltered Sharpe & drawdown down.
    """
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-01 00:00:00", periods=n_bars, freq="h")

    # Alternating regimes across blocks (0 = hostile, 1 = favorable)
    block_ids = (np.arange(n_bars) // block_len) % 2
    # Start with balanced alternation so warmup sees both winners and losers early
    is_good = (block_ids == 1).astype(float)

    # Primary signal emits directional pulses every `signal_every` bars
    primary = np.zeros(n_bars, dtype=float)
    signal_bars = np.arange(16, n_bars - 1, signal_every)
    directions = rng.choice([-1.0, 1.0], size=len(signal_bars))
    primary[signal_bars] = directions

    # Construct close returns driven by regime-dependent directional edge over the next few bars
    # Base noise around ~1.0% per bar so PT (+2*sigma ~ 2%) / SL (-1.5*sigma ~ -1.5%) resolve in ~2-6 bars
    rets = rng.normal(0.0, 0.0085, size=n_bars)
    for b, d in zip(signal_bars, directions):
        if b + 4 >= n_bars:
            continue
        if is_good[b] > 0.5:
            # Favorable regime: strong clean follow-through in signal direction
            rets[b + 1] += d * 0.0115
            rets[b + 2] += d * 0.0115
            rets[b + 3] += d * 0.0070
        else:
            # Hostile whipsaw regime: sharp adverse move against primary signal
            rets[b + 1] -= d * 0.0110
            rets[b + 2] -= d * 0.0105

    closes = 100.0 * np.exp(np.cumsum(rets))
    close_s = pd.Series(closes, index=idx, name="close")
    primary_s = pd.Series(primary, index=idx, name="primary_signal")

    # Strictly causal features observed at bar `t`:
    #   - regime_trend_quality: high in favorable regime, low in hostile regime (plus noise)
    #   - funding_crowding: low in favorable regime, elevated in hostile regime (plus noise)
    #   - vol_ratio_z: benign in favorable regime, elevated whipsaw in hostile regime
    #   - decoy_noise: irrelevant standard normal noise (should get shrunk toward 0)
    regime_feat = (2.0 * is_good - 1.0) * 1.6 + rng.normal(0.0, 0.55, size=n_bars)
    crowding_feat = (1.0 - 2.0 * is_good) * 1.2 + rng.normal(0.0, 0.65, size=n_bars)
    vol_chop_feat = (1.0 - 2.0 * is_good) * 0.9 + rng.normal(0.0, 0.75, size=n_bars)
    decoy_noise = rng.normal(0.0, 1.0, size=n_bars)

    features_df = pd.DataFrame(
        {
            "regime_trend_quality": regime_feat,
            "funding_crowding": crowding_feat,
            "vol_chop_z": vol_chop_feat,
            "decoy_noise": decoy_noise,
        },
        index=idx,
    )
    regime_s = pd.Series(is_good, index=idx, name="is_good_regime")
    return close_s, primary_s, features_df, regime_s


# ------------------------------------------------------------------------------------------------ 1. Triple-Barrier Labeling
def test_triple_barrier_exact_pt_sl_time_hits_short_side_and_fee_deduction():
    idx = pd.date_range("2026-06-01 00:00:00", periods=16, freq="h")
    # Constant sigma = 0.01 -> pt_mult=2.0 (+2.0%), sl_mult=1.5 (-1.5%), cost=12 bp (0.0012)
    vol = pd.Series(0.01, index=idx)

    # Craft exact price trajectory testing:
    #   bar 0 (LONG): bar 1=+1%, bar 2=+2.5% -> hits PT at bar 2!
    #   bar 3 (LONG): px=100, bar 4=99.0 (-1%), bar 5=98.4 (-1.6% <= -1.5%) -> hits SL at bar 5!
    #   bar 6 (SHORT): px=100, bar 7=99.0 (+1% short), bar 8=97.8 (+2.2% short >= +2.0%) -> hits PT at bar 8!
    #   bar 9 (LONG): px=100, bars 10..12 stay at 100.5 (+0.5%, inside barriers) -> hits TIME at bar 12 (hold=3)!
    #   bar 13 (LONG): px=100, bars 14..15 at 100.05 (+5 bp < 12 bp cost) -> TIME truncated (13+3=16 > 15), net < 0 -> label 0!
    prices = [
        100.0, 101.0, 102.5,       # 0..2
        100.0, 99.0, 98.4,         # 3..5
        100.0, 99.0, 97.8,         # 6..8
        100.0, 100.2, 100.4, 100.5,  # 9..12
        100.0, 100.05, 100.05,     # 13..15
    ]
    close = pd.Series(prices, index=idx)
    signals = pd.Series(0.0, index=idx)
    signals.iloc[0] = 1.0
    signals.iloc[3] = 1.0
    signals.iloc[6] = -1.0
    signals.iloc[9] = 1.0
    signals.iloc[13] = 1.0
    signals.iloc[15] = 1.0  # terminal bar: no future bar -> skipped cleanly

    events = MLF.compute_triple_barrier_labels(
        close_series=close,
        primary_signals=signals,
        vol_series=vol,
        pt_mult=2.0,
        sl_mult=1.5,
        max_hold_bars=3,
        roundtrip_cost_bp=12.0,
    )
    assert len(events) == 5

    # Event 0: LONG PT hit at bar 2
    e0 = events[0]
    assert e0.entry_idx == 0 and e0.exit_idx == 2
    assert e0.entry_bar == idx[0] and e0.exit_bar == idx[2]
    assert e0.side == 1 and e0.barrier_hit == MLF.BARRIER_PT
    assert e0.truncated is False and e0.hold_bars == 2
    assert e0.gross_return == pytest.approx(0.025, abs=1e-12)
    assert e0.cost == pytest.approx(0.0012, abs=1e-12)
    assert e0.net_return == pytest.approx(0.025 - 0.0012, abs=1e-12)
    assert e0.label == 1

    # Event 1: LONG SL hit at bar 5
    e1 = events[1]
    assert e1.entry_idx == 3 and e1.exit_idx == 5
    assert e1.barrier_hit == MLF.BARRIER_SL and e1.truncated is False
    assert e1.gross_return == pytest.approx(-0.016, abs=1e-12)
    assert e1.net_return == pytest.approx(-0.016 - 0.0012, abs=1e-12)
    assert e1.label == 0

    # Event 2: SHORT PT hit at bar 8
    e2 = events[2]
    assert e2.entry_idx == 6 and e2.exit_idx == 8
    assert e2.side == -1 and e2.barrier_hit == MLF.BARRIER_PT and e2.truncated is False
    assert e2.gross_return == pytest.approx(0.022, abs=1e-12)
    assert e2.net_return == pytest.approx(0.022 - 0.0012, abs=1e-12)
    assert e2.label == 1

    # Event 3: LONG TIME expiration at bar 12 with net_return > 0 -> label 1
    e3 = events[3]
    assert e3.entry_idx == 9 and e3.exit_idx == 12
    assert e3.barrier_hit == MLF.BARRIER_TIME and e3.truncated is False and e3.hold_bars == 3
    assert e3.gross_return == pytest.approx(0.005, abs=1e-12)
    assert e3.net_return == pytest.approx(0.005 - 0.0012, abs=1e-12)
    assert e3.label == 1

    # Event 4: Right-censored TIME truncation at bar 15 (13 + 3 > 15), gross +5 bp < 12 bp cost -> label 0!
    e4 = events[4]
    assert e4.entry_idx == 13 and e4.exit_idx == 15
    assert e4.barrier_hit == MLF.BARRIER_TIME and e4.truncated is True
    assert e4.gross_return == pytest.approx(0.0005, abs=1e-12)
    assert e4.net_return == pytest.approx(0.0005 - 0.0012, abs=1e-12)
    assert e4.label == 0

    # Low-vol fee dominance check: even a PT touch loses money net of fees -> label MUST be 0!
    tiny_vol = pd.Series(0.0002, index=idx)  # +2 * 2 bp = +4 bp < 12 bp cost
    low_vol_events = MLF.compute_triple_barrier_labels(
        close_series=pd.Series([100.0, 100.05, 100.05] + [100.05] * 13, index=idx),
        primary_signals=pd.Series([1.0] + [0.0] * 15, index=idx),
        vol_series=tiny_vol,
        pt_mult=2.0,
        sl_mult=1.5,
        max_hold_bars=3,
        roundtrip_cost_bp=12.0,
    )
    assert len(low_vol_events) == 1
    assert low_vol_events[0].barrier_hit == MLF.BARRIER_PT
    assert low_vol_events[0].gross_return == pytest.approx(0.0005, abs=1e-12)
    assert low_vol_events[0].net_return == pytest.approx(0.0005 - 0.0012, abs=1e-12)
    assert low_vol_events[0].label == 0


# ------------------------------------------------------------------------------------------------ 2. Strict Purging & Embargo
def test_strict_barrier_resolution_purging_and_embargo_law():
    idx = pd.date_range("2026-06-01 00:00:00", periods=30, freq="h")
    # Build events with carefully staggered resolution bars:
    #   ev_fast:   entry=2, exit=4  (resolved early)
    #   ev_slow:   entry=3, exit=18 (entered BEFORE bar 10, resolves AFTER bar 10!)
    #   ev_border: entry=5, exit=10 (resolves exactly AT bar 10)
    #   ev_trunc:  entry=6, exit=10, truncated=True (right-censored -> MUST be excluded!)
    ev_fast = MLF.TripleBarrierEvent(
        entry_idx=2, exit_idx=4, entry_bar=idx[2], exit_bar=idx[4], side=1, signal_strength=1.0,
        entry_price=100.0, exit_price=103.0, sigma=0.01, pt_threshold=0.02, sl_threshold=-0.015,
        gross_return=0.03, cost=0.0012, net_return=0.0288, label=1, barrier_hit=MLF.BARRIER_PT,
        hold_bars=2, truncated=False,
    )
    ev_slow = MLF.TripleBarrierEvent(
        entry_idx=3, exit_idx=18, entry_bar=idx[3], exit_bar=idx[18], side=1, signal_strength=1.0,
        entry_price=100.0, exit_price=98.0, sigma=0.01, pt_threshold=0.02, sl_threshold=-0.015,
        gross_return=-0.02, cost=0.0012, net_return=-0.0212, label=0, barrier_hit=MLF.BARRIER_SL,
        hold_bars=15, truncated=False,
    )
    ev_border = MLF.TripleBarrierEvent(
        entry_idx=5, exit_idx=10, entry_bar=idx[5], exit_bar=idx[10], side=1, signal_strength=1.0,
        entry_price=100.0, exit_price=102.5, sigma=0.01, pt_threshold=0.02, sl_threshold=-0.015,
        gross_return=0.025, cost=0.0012, net_return=0.0238, label=1, barrier_hit=MLF.BARRIER_PT,
        hold_bars=5, truncated=False,
    )
    ev_trunc = MLF.TripleBarrierEvent(
        entry_idx=6, exit_idx=10, entry_bar=idx[6], exit_bar=idx[10], side=1, signal_strength=1.0,
        entry_price=100.0, exit_price=100.5, sigma=0.01, pt_threshold=0.02, sl_threshold=-0.015,
        gross_return=0.005, cost=0.0012, net_return=0.0038, label=1, barrier_hit=MLF.BARRIER_TIME,
        hold_bars=4, truncated=True,
    )
    all_events = [ev_fast, ev_slow, ev_border, ev_trunc]

    # At t = 10 with embargo_bars = 0: ev_fast (exit 4) & ev_border (exit 10) included;
    # ev_slow (exit 18 > 10) and ev_trunc (truncated=True) STRICTLY EXCLUDED!
    sel_e0 = MLF.select_purged_training_events(all_events, current_idx=10, embargo_bars=0)
    assert [e.entry_idx for e in sel_e0] == [2, 5]

    # At t = 10 with embargo_bars = 1: ev_border has exit_idx + 1 = 11 > 10 -> STRICTLY EXCLUDED!
    sel_e1_t10 = MLF.select_purged_training_events(all_events, current_idx=10, embargo_bars=1)
    assert [e.entry_idx for e in sel_e1_t10] == [2]

    # At t = 11 with embargo_bars = 1: ev_border now clears (10 + 1 <= 11); ev_slow STILL excluded!
    sel_e1_t11 = MLF.select_purged_training_events(all_events, current_idx=11, embargo_bars=1)
    assert [e.entry_idx for e in sel_e1_t11] == [2, 5]

    # At t = 19 with embargo_bars = 2: ev_slow has 18 + 2 = 20 > 19 -> STILL excluded!
    sel_e2_t19 = MLF.select_purged_training_events(all_events, current_idx=19, embargo_bars=2)
    assert [e.entry_idx for e in sel_e2_t19] == [2, 5]

    # At t = 20 with embargo_bars = 2: ev_slow finally clears (18 + 2 <= 20), ev_trunc NEVER enters!
    sel_e2_t20 = MLF.select_purged_training_events(all_events, current_idx=20, embargo_bars=2)
    assert [e.entry_idx for e in sel_e2_t20] == [2, 3, 5]

    # End-to-end verification inside apply_causal_meta_filter:
    # A long-horizon open event (max_hold_bars=20) whose outcome flips at bar 29 must NOT alter
    # `n_train_events` or `p_hat` at bar 20!
    n = 60
    idx2 = pd.date_range("2026-06-01 00:00:00", periods=n, freq="h")
    # Flat prices up to bar 28, with quick barrier hits only for bars 0..5, then a slow trade at bar 10
    p_base = np.full(n, 100.0, dtype=float)
    # Bars 0..9 oscillate sharply so signals at 0,2,4,6,8 resolve quickly within 1 bar!
    p_base[1] = 103.0
    p_base[2] = 100.0
    p_base[3] = 97.5
    p_base[4] = 100.0
    p_base[5] = 103.0
    p_base[6] = 100.0
    p_base[7] = 97.5
    p_base[8] = 100.0
    p_base[9] = 103.0
    p_base[10:] = 100.0  # stays flat from 10..28 so trade opened at 10 stays OPEN until bar 29!

    p_win = p_base.copy()
    p_win[29:] = 104.0  # bar-10 trade resolves PT (label=1) at bar 29

    p_lose = p_base.copy()
    p_lose[29:] = 96.0  # bar-10 trade resolves SL (label=0) at bar 29

    sigs = pd.Series(0.0, index=idx2)
    for b in (0, 2, 4, 6, 8, 10, 20):
        sigs.iloc[b] = 1.0
    vol2 = pd.Series(0.01, index=idx2)
    feats = pd.DataFrame({"x": np.linspace(-1.0, 1.0, n)}, index=idx2)
    cfg = MLF.MetaFilterConfig(
        pt_mult=2.0,
        sl_mult=1.5,
        max_hold_bars=25,
        embargo_bars=2,
        min_train_events=4,
    )
    r_win = MLF.apply_causal_meta_filter(pd.Series(p_win, index=idx2), sigs, feats, config=cfg, vol_series=vol2)
    r_lose = MLF.apply_causal_meta_filter(pd.Series(p_lose, index=idx2), sigs, feats, config=cfg, vol_series=vol2)

    # Through bar 30 (exit_idx=29 + embargo=2 = 31 > 30!), BOTH runs must be BIT-FOR-BIT identical!
    assert r_win["summary"]["max_purging_violation"] == 0
    assert r_lose["summary"]["max_purging_violation"] == 0
    # At bars 20..30, only the 5 fast events (exits 1,3,5,7,9) are eligible; bar-10 and bar-20 (exits 29) are NOT!
    assert int(r_win["timeseries"]["n_train_events"].iloc[20]) == 5
    assert int(r_win["timeseries"]["n_train_events"].iloc[30]) == 5
    # At bar 31 (29 + 2 <= 31), both bar-10 and bar-20 events clear embargo and enter training (5 + 2 = 7)!
    assert int(r_win["timeseries"]["n_train_events"].iloc[31]) == 7
    pd.testing.assert_series_equal(r_win["p_hat"].iloc[:31], r_lose["p_hat"].iloc[:31], check_exact=True)
    # Once bar 31 arrives, the flipped labels of bar-10 and bar-20 DO shift the OOS probability!
    assert float(r_win["p_hat"].iloc[31]) != float(r_lose["p_hat"].iloc[31])


# ------------------------------------------------------------------------------------------------ 3. L2 Logistic Regression
def test_l2_logistic_accuracy_scale_invariance_shrinkage_and_edge_cases():
    rng = np.random.default_rng(42)
    n = 400
    X = rng.normal(0.0, 1.0, size=(n, 3))
    logits = 2.0 * X[:, 0] - 1.5 * X[:, 1] + 0.0 * X[:, 2] + 0.3
    probs_true = 1.0 / (1.0 + np.exp(-logits))
    y = (rng.uniform(0.0, 1.0, size=n) < probs_true).astype(float)

    coef, intercept = MLF.fit_l2_logistic(X, y, l2_reg=1.0, max_iter=30)
    assert coef.shape == (3,)
    assert coef[0] > 1.0 and coef[1] < -0.75 and abs(coef[2]) < 0.35

    p_hat = MLF.predict_proba_l2_logistic(X, coef, intercept)
    assert p_hat.shape == (n,)
    assert np.all((p_hat > 0.0) & (p_hat < 1.0))
    # High separation accuracy & low Brier score
    acc = float(np.mean((p_hat >= 0.5) == (y == 1.0)))
    brier = float(np.mean((p_hat - y) ** 2))
    assert acc > 0.80
    assert brier < 0.14

    # Affine scale & shift invariance: scaling column 0 by 10_000 and shifting by +50_000 must leave
    # predicted probabilities identical (proving L2 acts in training-fold standardized coordinates!)
    X_aff = X.copy()
    X_aff[:, 0] = X[:, 0] * 10_000.0 + 50_000.0
    X_aff[:, 1] = X[:, 1] * 1e-4 - 2.5
    coef_aff, intercept_aff = MLF.fit_l2_logistic(X_aff, y, l2_reg=1.0, max_iter=30)
    p_hat_aff = MLF.predict_proba_l2_logistic(X_aff, coef_aff, intercept_aff)
    np.testing.assert_allclose(p_hat_aff, p_hat, atol=1e-9, rtol=1e-9)

    # Stronger L2 penalty strictly shrinks coefficient norm
    coef_strong, _ = MLF.fit_l2_logistic(X, y, l2_reg=50.0, max_iter=30)
    assert float(np.linalg.norm(coef_strong)) < float(np.linalg.norm(coef))

    # Constant feature column gets exact 0.0 weight (no division-by-zero / NaN)
    X_const = np.column_stack([X, np.full(n, 7.5)])
    coef_c, intercept_c = MLF.fit_l2_logistic(X_const, y, l2_reg=1.0)
    assert coef_c[3] == 0.0
    assert math.isfinite(intercept_c)

    # Single-class degenerate labels (all 1s / all 0s) stay finite & calibrated via Jeffreys prior
    coef_all1, int_all1 = MLF.fit_l2_logistic(X[:10], np.ones(10), l2_reg=1.0)
    assert np.all(coef_all1 == 0.0)
    p_all1 = MLF.predict_proba_l2_logistic(X[:3], coef_all1, int_all1)
    np.testing.assert_allclose(p_all1, 10.5 / 11.0, atol=1e-12)

    coef_all0, int_all0 = MLF.fit_l2_logistic(X[:10], np.zeros(10), l2_reg=1.0)
    assert np.all(coef_all0 == 0.0)
    p_all0 = MLF.predict_proba_l2_logistic(X[:3], coef_all0, int_all0)
    np.testing.assert_allclose(p_all0, 0.5 / 11.0, atol=1e-12)

    # 1D single-sample prediction works cleanly
    p_single = MLF.predict_proba_l2_logistic(X[0], coef, intercept)
    assert p_single.shape == (1,) and p_single[0] == pytest.approx(p_hat[0], abs=1e-12)


# ------------------------------------------------------------------------------------------------ 4. Bet Sizing Function
def test_meta_probability_to_size_bounds_monotonicity_and_methods():
    # Exact boundary behavior
    assert MLF.meta_probability_to_size(0.0, min_prob=0.52, max_prob=0.80, power=1.0) == 0.0
    assert MLF.meta_probability_to_size(0.519, min_prob=0.52, max_prob=0.80, power=1.0) == 0.0
    assert MLF.meta_probability_to_size(0.52, min_prob=0.52, max_prob=0.80, power=1.0) == 0.0
    assert MLF.meta_probability_to_size(0.66, min_prob=0.52, max_prob=0.80, power=1.0) == pytest.approx(0.5, abs=1e-12)
    assert MLF.meta_probability_to_size(0.80, min_prob=0.52, max_prob=0.80, power=1.0) == 1.0
    assert MLF.meta_probability_to_size(0.99, min_prob=0.52, max_prob=0.80, power=1.0) == 1.0
    assert MLF.meta_probability_to_size(float("nan"), min_prob=0.52, max_prob=0.80) == 0.0

    # Curvature exponent `power`
    s_lin = MLF.meta_probability_to_size(0.66, min_prob=0.52, max_prob=0.80, power=1.0)
    s_conv = MLF.meta_probability_to_size(0.66, min_prob=0.52, max_prob=0.80, power=2.0)
    s_conc = MLF.meta_probability_to_size(0.66, min_prob=0.52, max_prob=0.80, power=0.5)
    assert s_conv == pytest.approx(0.25, abs=1e-12)
    assert s_conc == pytest.approx(math.sqrt(0.5), abs=1e-12)
    assert 0.0 < s_conv < s_lin < s_conc < 1.0

    # Vectorized Series & smoothstep monotonicity
    grid = pd.Series(np.linspace(0.0, 1.0, 101))
    s_vec = MLF.meta_probability_to_size(grid, min_prob=0.52, max_prob=0.80, power=1.0)
    s_smooth = MLF.meta_probability_to_size(grid, min_prob=0.52, max_prob=0.80, power=1.0, method="smoothstep")
    assert isinstance(s_vec, pd.Series) and isinstance(s_smooth, pd.Series)
    assert (s_vec >= 0.0).all() and (s_vec <= 1.0).all()
    assert (s_smooth >= 0.0).all() and (s_smooth <= 1.0).all()
    assert (s_vec.diff().dropna() >= -1e-15).all()
    assert (s_smooth.diff().dropna() >= -1e-15).all()


# ------------------------------------------------------------------------------------------------ 5. MANDATORY Lookahead Test
def test_mandatory_ground_truth_0_6_bit_for_bit_lookahead_shuffling_invariance():
    """MANDATORY `docs/GROUND_TRUTH.md §0.6` lookahead shuffling test.

    Scrambling ALL close prices, primary signals, and features strictly after cutoff `t0` must
    leave `p_hat`, `meta_size`, `sized_signals`, and every column of `timeseries` at `<= t0`
    BIT-FOR-BIT IDENTICAL (`check_exact=True`), AND matching a strictly prefix-truncated run `[:t0+1]`.
    """
    close_s, primary_s, features_df, _ = _synth_regime_meta_dataset(n_bars=480, seed=909)
    cfg = MLF.MetaFilterConfig(
        pt_mult=2.0,
        sl_mult=1.5,
        max_hold_bars=18,
        roundtrip_cost_bp=12.0,
        embargo_bars=2,
        min_train_events=20,
        l2_reg=1.5,
    )

    t0_pos = 300
    t0 = close_s.index[t0_pos]
    fut_mask = close_s.index > t0
    n_fut = int(fut_mask.sum())

    # Aggressively scramble & shock ALL prices, signals, and features strictly after `t0`
    rng = np.random.default_rng(1337)
    perm = rng.permutation(n_fut)

    close_mut = close_s.copy()
    primary_mut = primary_s.copy()
    features_mut = features_df.copy()

    close_mut.loc[fut_mask] = close_s.loc[fut_mask].to_numpy()[perm] * rng.uniform(0.25, 3.5, size=n_fut)
    primary_mut.loc[fut_mask] = rng.choice([-1.0, 0.0, 1.0], size=n_fut)
    features_mut.loc[fut_mask] = rng.normal(5.0, 10.0, size=(n_fut, features_df.shape[1]))

    res_orig = MLF.apply_causal_meta_filter(close_s, primary_s, features_df, config=cfg)
    res_mut = MLF.apply_causal_meta_filter(close_mut, primary_mut, features_mut, config=cfg)
    res_pref = MLF.apply_causal_meta_filter(
        close_s.loc[:t0], primary_s.loc[:t0], features_df.loc[:t0], config=cfg
    )

    # Confirm OOS meta-filter actually ran well before `t0` so the invariance check is non-trivial!
    assert 0 <= res_orig["summary"]["oos_start_idx"] < t0_pos - 50
    assert res_orig["p_hat"].loc[:t0].notna().sum() > 100
    assert res_orig["summary"]["max_purging_violation"] == 0

    # 1. Bit-for-bit invariance against scrambled future (`> t0`)
    pd.testing.assert_series_equal(res_orig["p_hat"].loc[:t0], res_mut["p_hat"].loc[:t0], check_exact=True)
    pd.testing.assert_series_equal(res_orig["meta_size"].loc[:t0], res_mut["meta_size"].loc[:t0], check_exact=True)
    pd.testing.assert_series_equal(res_orig["sized_signals"].loc[:t0], res_mut["sized_signals"].loc[:t0], check_exact=True)
    pd.testing.assert_frame_equal(res_orig["timeseries"].loc[:t0], res_mut["timeseries"].loc[:t0], check_exact=True)

    # 2. Bit-for-bit equivalence against strictly prefix-truncated slice `[:t0+1]` (tests right-censoring!)
    pd.testing.assert_series_equal(res_orig["p_hat"].loc[:t0], res_pref["p_hat"], check_exact=True)
    pd.testing.assert_series_equal(res_orig["meta_size"].loc[:t0], res_pref["meta_size"], check_exact=True)
    pd.testing.assert_series_equal(res_orig["sized_signals"].loc[:t0], res_pref["sized_signals"], check_exact=True)
    # Note: on `res_pref`, `t0` is the final bar so an open trade closes out its exit half-cost at `t0`;
    # check all signal/probability/training columns across `<= t0` and MTM columns strictly `< t0`.
    causal_cols = ["close", "primary_signal", "vol", "p_hat", "meta_size", "sized_signal", "n_train_events", "oos_active"]
    pd.testing.assert_frame_equal(
        res_orig["timeseries"].loc[:t0, causal_cols], res_pref["timeseries"][causal_cols], check_exact=True
    )
    pd.testing.assert_frame_equal(
        res_orig["timeseries"].iloc[:t0_pos], res_pref["timeseries"].iloc[:t0_pos], check_exact=True
    )


# ------------------------------------------------------------------------------------------------ 6. Informative vs Noise Demo
def test_informative_regime_feature_strictly_improves_sharpe_pf_and_max_dd():
    close_s, primary_s, features_df, regime_s = _synth_regime_meta_dataset(n_bars=720, seed=202611)
    cfg = MLF.MetaFilterConfig(
        pt_mult=2.0,
        sl_mult=1.5,
        max_hold_bars=18,
        roundtrip_cost_bp=12.0,
        embargo_bars=1,
        min_train_events=24,
        l2_reg=2.0,
        min_prob=0.52,
        max_prob=0.80,
        power=1.0,
    )
    res = MLF.apply_causal_meta_filter(close_s, primary_s, features_df, config=cfg)

    comp = res["comparison"]
    prim = comp["primary_unfiltered"]
    meta = comp["meta_filtered"]
    cls = res["classification"]

    # Purging invariant strictly satisfied
    assert res["summary"]["max_purging_violation"] == 0
    assert cls["n_oos_events"] >= 80
    assert prim["trade_count"] >= 40
    assert meta["trade_count"] >= 15

    # Strict head-to-head improvement on Sharpe, Profit Factor & Max Drawdown while cutting false positives!
    assert meta["sharpe"] > prim["sharpe"] + 1.0
    assert meta["profit_factor"] > prim["profit_factor"] + 0.5
    assert meta["max_drawdown"] < prim["max_drawdown"]
    assert meta["trade_count"] < prim["trade_count"]
    assert comp["delta"]["sharpe_delta"] > 1.0
    assert comp["delta"]["max_drawdown_reduction"] > 0.0

    # Calibration & classification uplift over base rate
    assert cls["brier_score"] < cls["brier_climatology"]
    assert cls["brier_skill_score"] > 0.15
    assert cls["precision"] > cls["base_rate"] + 0.12
    assert cls["recall"] > 0.50

    # Model learned positive weight on `regime_trend_quality`, negative on `funding_crowding`,
    # and kept `decoy_noise` small relative to true drivers!
    std_coefs = dict(zip(res["model_state"]["feature_names"], res["model_state"]["std_coef"]))
    assert std_coefs["regime_trend_quality"] > 0.50
    assert std_coefs["funding_crowding"] < -0.25
    assert abs(std_coefs["decoy_noise"]) < 0.35 * abs(std_coefs["regime_trend_quality"])

    # Out-of-sample `p_hat` clearly separates favorable vs hostile regimes
    oos_mask = res["timeseries"]["oos_active"]
    p_good = float(res["p_hat"].loc[oos_mask & (regime_s > 0.5)].mean())
    p_bad = float(res["p_hat"].loc[oos_mask & (regime_s < 0.5)].mean())
    assert p_good > 0.65 and p_bad < 0.40 and (p_good - p_bad) > 0.30


def test_random_noise_features_and_shuffled_labels_stay_honest_and_shrunk():
    """Statistical skepticism check: pure noise features and shuffled labels must NOT hallucinate edge."""
    rng = np.random.default_rng(7777)
    n_bars = 640
    idx = pd.date_range("2026-01-01 00:00:00", periods=n_bars, freq="h")

    # Zero-alpha random walk closes + random primary signals (net negative after 12 bp cost!)
    rets = rng.normal(0.0, 0.008, size=n_bars)
    close_s = pd.Series(100.0 * np.exp(np.cumsum(rets)), index=idx)
    primary = np.zeros(n_bars, dtype=float)
    sig_bars = np.arange(20, n_bars - 1, 4)
    primary[sig_bars] = rng.choice([-1.0, 1.0], size=len(sig_bars))
    primary_s = pd.Series(primary, index=idx)

    # Pure independent Gaussian noise features
    noise_df = pd.DataFrame(
        {f"noise_{k}": rng.normal(0.0, 1.0, size=n_bars) for k in range(5)},
        index=idx,
    )
    cfg = MLF.MetaFilterConfig(
        pt_mult=2.0,
        sl_mult=1.5,
        max_hold_bars=18,
        roundtrip_cost_bp=12.0,
        embargo_bars=1,
        min_train_events=25,
        l2_reg=5.0,
        min_prob=0.52,
        max_prob=0.80,
    )
    res_noise = MLF.apply_causal_meta_filter(close_s, primary_s, noise_df, config=cfg)
    cls = res_noise["classification"]

    assert cls["n_oos_events"] >= 80
    # Honest calibration: Brier skill score cannot meaningfully beat climatology on pure noise
    assert cls["brier_skill_score"] < 0.05
    # Mean predicted probability stays honest near empirical base rate
    assert abs(cls["mean_p_hat"] - cls["base_rate"]) < 0.12
    # Standardized weights stay shrunk toward zero under L2 penalty
    max_abs_std_coef = max(abs(v) for v in res_noise["model_state"]["std_coef"])
    assert max_abs_std_coef < 0.50

    # Shuffled-label null control on the informative dataset: shuffling labels destroys predictive skill!
    close_inf, primary_inf, feats_inf, _ = _synth_regime_meta_dataset(n_bars=480, seed=5151)
    vol_inf = MLF.compute_causal_volatility(close_inf, window=24, min_periods=8)
    events_inf = [
        ev
        for ev in MLF.compute_triple_barrier_labels(close_inf, primary_inf, vol_inf, max_hold_bars=18)
        if not ev.truncated
    ]
    X_ev = feats_inf.iloc[[ev.entry_idx for ev in events_inf]].to_numpy(dtype=float)
    y_ev = np.array([ev.label for ev in events_inf], dtype=float)
    split = len(y_ev) // 2

    # Real labels beat climatology strongly OOS
    c_real, b_real = MLF.fit_l2_logistic(X_ev[:split], y_ev[:split], l2_reg=2.0)
    p_real = MLF.predict_proba_l2_logistic(X_ev[split:], c_real, b_real)
    brier_real = float(np.mean((p_real - y_ev[split:]) ** 2))
    clim_oos = float(np.mean(y_ev[split:]) * (1.0 - np.mean(y_ev[split:])))
    assert brier_real < clim_oos - 0.04

    # Across 30 deterministic label shuffles, average OOS Brier skill score <= 0 and weights shrink!
    null_bss = []
    for d in range(30):
        g = np.random.default_rng(9000 + d)
        y_shuf = y_ev[g.permutation(len(y_ev))]
        c_s, b_s = MLF.fit_l2_logistic(X_ev[:split], y_shuf[:split], l2_reg=2.0)
        p_s = MLF.predict_proba_l2_logistic(X_ev[split:], c_s, b_s)
        bs_s = float(np.mean((p_s - y_shuf[split:]) ** 2))
        cl_s = float(np.mean(y_shuf[split:]) * (1.0 - np.mean(y_shuf[split:])))
        null_bss.append(1.0 - bs_s / cl_s if cl_s > 1e-12 else 0.0)
    assert float(np.mean(null_bss)) <= 0.02


# ------------------------------------------------------------------------------------------------ 7. JSON Safety & Edge Cases
def test_strict_json_safety_and_edge_cases():
    close_s, primary_s, features_df, _ = _synth_regime_meta_dataset(n_bars=260, seed=31415)
    # Inject a few NaNs in features to verify training-fold imputation produces zero NaN probabilities
    feats_nan = features_df.copy()
    feats_nan.iloc[5, 0] = np.nan
    feats_nan.iloc[180, 1] = np.nan
    feats_nan["const_zero"] = 0.0

    res = MLF.apply_causal_meta_filter(
        close_s,
        primary_s,
        feats_nan,
        config={"min_train_events": 16, "max_hold_bars": 12, "embargo_bars": 1},
    )
    oos_mask = res["timeseries"]["oos_active"]
    assert res["p_hat"].loc[oos_mask].notna().all()
    assert np.isfinite(res["p_hat"].loc[oos_mask].to_numpy()).all()

    # Strict RFC-8259 JSON serialization (`allow_nan=False`) on summary, comparison, classification, and full dict
    s_summary = json.dumps(res["summary"], allow_nan=False)
    s_comp = json.dumps(res["comparison"], allow_nan=False)
    s_cls = json.dumps(res["classification"], allow_nan=False)
    s_full = json.dumps(
        MLF.result_to_json_dict(res, include_timeseries=True, include_events=True),
        allow_nan=False,
    )
    assert len(s_summary) > 100 and len(s_comp) > 100 and len(s_cls) > 50 and len(s_full) > 500

    # Short / zero-signal / empty-safe behavior
    empty_idx = pd.DatetimeIndex([])
    empty_res = MLF.apply_causal_meta_filter(
        pd.Series(dtype=float, index=empty_idx),
        pd.Series(dtype=float, index=empty_idx),
        pd.DataFrame({"f0": pd.Series(dtype=float, index=empty_idx)}),
    )
    assert empty_res["summary"]["n_bars"] == 0
    assert json.dumps(MLF.result_to_json_dict(empty_res, include_timeseries=True), allow_nan=False)

    # Validation guards
    bad_idx = pd.DatetimeIndex(["2026-06-01 02:00:00", "2026-06-01 01:00:00"])
    with pytest.raises(ValueError):
        MLF.compute_causal_volatility(pd.Series([100.0, 101.0], index=bad_idx))
    with pytest.raises(ValueError):
        MLF.MetaFilterConfig(min_prob=0.80, max_prob=0.50)
    with pytest.raises(ValueError):
        MLF.MetaFilterConfig(embargo_bars=-1)
    with pytest.raises(ValueError):
        MLF.MetaFilterConfig(max_hold_bars=0)
    with pytest.raises(ValueError):
        MLF.fit_l2_logistic(np.ones((5, 2)), np.array([0, 1, 2, 0, 1]))


def test_rolling_train_window_passthrough_warmup_refit_cadence_and_single_barrier_modes():
    close_s, primary_s, features_df, _ = _synth_regime_meta_dataset(n_bars=320, seed=4242)

    # 1. Rolling train_window_events strictly bounds training sample size & refit_every_bars reduces refits
    cfg_roll = MLF.MetaFilterConfig(
        max_hold_bars=12,
        embargo_bars=1,
        min_train_events=16,
        train_window_events=24,
        refit_every_bars=8,
        warmup_mode="passthrough",
    )
    res_roll = MLF.apply_causal_meta_filter(close_s, primary_s, features_df, config=cfg_roll)
    assert res_roll["model_state"]["fitted"] is True
    assert res_roll["model_state"]["n_train_events"] == 24
    assert res_roll["summary"]["max_purging_violation"] == 0

    # During warmup under passthrough mode, meta_size == 1.0 and sized_signals == primary_signals
    oos_start = res_roll["summary"]["oos_start_idx"]
    assert oos_start > 16
    assert (res_roll["meta_size"].iloc[:oos_start] == 1.0).all()
    pd.testing.assert_series_equal(
        res_roll["sized_signals"].iloc[:oos_start].rename("primary_signal"),
        primary_s.iloc[:oos_start],
        check_exact=True,
    )

    # 2. Single-barrier / vertical-only modes (`pt_mult=0.0`, `sl_mult=0.0`) emit TIME exits with None thresholds
    idx = pd.date_range("2026-06-01 00:00:00", periods=10, freq="h")
    c_up = pd.Series([100.0 + i * 2.0 for i in range(10)], index=idx)
    sigs = pd.Series([1.0] + [0.0] * 9, index=idx)
    vol = pd.Series(0.01, index=idx)
    evs_time_only = MLF.compute_triple_barrier_labels(
        c_up, sigs, vol, pt_mult=0.0, sl_mult=0.0, max_hold_bars=4, roundtrip_cost_bp=12.0
    )
    assert len(evs_time_only) == 1
    assert evs_time_only[0].barrier_hit == MLF.BARRIER_TIME
    assert evs_time_only[0].exit_idx == 4
    assert evs_time_only[0].pt_threshold is None and evs_time_only[0].sl_threshold is None
    assert evs_time_only[0].label == 1
    assert json.dumps(evs_time_only[0].to_dict(), allow_nan=False)


# ------------------------------------------------------------------------------------------------ 8. Static AST Audit
def test_ast_zero_io_network_signing_audit():
    mod_path = Path(MLF.__file__).resolve()
    src = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    allowed_imports = {"__future__", "dataclasses", "math", "typing", "numpy", "pandas"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])

    assert imported <= allowed_imports, f"Disallowed imports found: {imported - allowed_imports}"

    forbidden_builtins = {"open", "exec", "eval", "__import__", "compile", "input", "print"}
    forbidden_attrs = {
        "read_csv",
        "to_csv",
        "read_parquet",
        "to_parquet",
        "read_json",
        "to_json",
        "read_pickle",
        "to_pickle",
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "system",
        "popen",
        "urlopen",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_builtins:
                raise AssertionError(f"Forbidden builtin call {node.func.id!r} in pure strategy module")
            if isinstance(node.func, ast.Attribute) and node.func.attr in forbidden_attrs:
                raise AssertionError(f"Forbidden I/O attribute call .{node.func.attr}() in pure strategy module")

    # Strip module docstring before scanning executable code for banned tokens
    lines = src.splitlines()
    doc_end = tree.body[0].end_lineno if (tree.body and isinstance(tree.body[0], ast.Expr)) else 0
    code_only = "\n".join(lines[doc_end:])
    for banned in (
        "requests",
        "urllib",
        "http",
        "socket",
        "subprocess",
        "ccxt",
        "pathlib",
        "shutil",
        "os.",
        "sys.",
        "private_key",
        "mnemonic",
        "wallet",
        "eth_account",
        "web3",
        "sign_transaction",
        "HL_EDGE.md",
        "trials.py",
        "state/",
        "data/",
    ):
        assert banned not in code_only, f"Forbidden token {banned!r} found in executable code"

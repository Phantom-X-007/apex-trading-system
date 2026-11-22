"""Offline deterministic tests for APEX Regime-Switching Meta-Allocator & Multi-Sleeve Combiner.

Covers every requirement in `docs/pending/STRAT_REGIME_META_ALLOCATOR.md` and `docs/GROUND_TRUTH.md` §0, §4, §5, §6:
  1. MANDATORY Lookahead Shuffling Test (§0.6 / §6.5): bit-for-bit equality (`np.testing.assert_array_equal`)
     for every bar `<= t0` across `classify_market_regime_causal`, `compute_meta_weights`, and
     `simulate_meta_portfolio` after scrambling ALL future sleeve and market returns.
  2. Causal 4-state regime classifier accuracy across calm low-vol, strong trend, choppy mean-revert,
     and vol-spike crisis segments + simplex probability invariants.
  3. Cross-sleeve correlation-spike diversification guard strictly reducing gross allocation when
     sleeves collapse to correlation ~1.0.
  4. Smooth drawdown de-risking ladder strictly reducing gross leverage during prolonged drawdown
     and recovering safely without leverage jumps.
  5. Unbreakable hard caps (per-sleeve max weight, non-negativity, total gross cap, turnover cap)
     under normal and adversarial inputs.
  6. Outperformance vs Naive Equal-Weight on realistic multi-regime specialized sleeves, exact
     lagged execution & fee accounting, fee-sensitivity monotonicity, and shuffled-label honesty control.
  7. Strict JSON-safety (`json.dumps(..., allow_nan=False)`) and input/config validation.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from apex.strategies import regime_meta_allocator as rma


# ---------------------------------------------------------------------------
# Deterministic Synthetic World Generators
# ---------------------------------------------------------------------------

def _make_hourly_index(n: int, start: str = "2025-01-01") -> pd.DatetimeIndex:
    return pd.date_range(start=start, periods=n, freq="1h")


def _build_four_regime_market(seed: int = 20261122) -> tuple[pd.Series, dict[str, slice]]:
    """Construct a deterministic 4-regime BTC hourly return series with known ground-truth segments."""
    rng = np.random.default_rng(seed)

    # 1. Calm low-vol carry regime (240 bars)
    n_calm = 240
    r_calm = rng.normal(0.0, 0.0028, size=n_calm)

    # 2. Strong directional uptrend (180 bars, moderate vol)
    n_trend = 180
    r_trend = 0.0032 + rng.normal(0.0, 0.0030, size=n_trend)

    # 3. Choppy mean-reverting whipsaw (160 bars, strong negative AR(1) autocorrelation)
    n_chop = 160
    r_chop = np.zeros(n_chop, dtype=float)
    eps = rng.normal(0.0, 0.0036, size=n_chop)
    for i in range(n_chop):
        r_chop[i] = (-0.70 * r_chop[i - 1] if i > 0 else 0.0) + eps[i]

    # 4. Vol-spike liquidation crisis (120 bars, ~7x vol + negative crash drift)
    n_stress = 120
    r_stress = -0.0035 + rng.normal(0.0, 0.020, size=n_stress)

    all_r = np.concatenate([r_calm, r_trend, r_chop, r_stress])
    idx = _make_hourly_index(len(all_r))
    segments = {
        rma.REGIME_CALM_CARRY: slice(0, n_calm),
        rma.REGIME_TRENDING_MOMENTUM: slice(n_calm, n_calm + n_trend),
        rma.REGIME_CHOPPY_MEAN_REVERT: slice(n_calm + n_trend, n_calm + n_trend + n_chop),
        rma.REGIME_STRESS_LIQUIDATION: slice(n_calm + n_trend + n_chop, len(all_r)),
    }
    return pd.Series(all_r, index=idx, name="btc_ret"), segments


def _build_multi_regime_specialized_world(seed: int = 424242) -> tuple[pd.DataFrame, pd.Series, list[str]]:
    """Multi-cycle synthetic world with 4 realistic regime-specialized APEX alpha sleeves."""
    rng = np.random.default_rng(seed)

    # Two full cycles across all 4 regimes (1040 hourly bars)
    schedule = [
        (rma.REGIME_CALM_CARRY, 180),
        (rma.REGIME_TRENDING_MOMENTUM, 140),
        (rma.REGIME_CHOPPY_MEAN_REVERT, 120),
        (rma.REGIME_STRESS_LIQUIDATION, 80),
        (rma.REGIME_CALM_CARRY, 180),
        (rma.REGIME_TRENDING_MOMENTUM, 140),
        (rma.REGIME_CHOPPY_MEAN_REVERT, 120),
        (rma.REGIME_STRESS_LIQUIDATION, 80),
    ]
    mkt_chunks: list[np.ndarray] = []
    true_regimes: list[str] = []
    carry_chunks: list[np.ndarray] = []
    xs_ml_chunks: list[np.ndarray] = []
    liq_chunks: list[np.ndarray] = []
    statarb_chunks: list[np.ndarray] = []

    for reg, length in schedule:
        true_regimes.extend([reg] * length)
        if reg == rma.REGIME_CALM_CARRY:
            mkt = rng.normal(0.0, 0.0026, size=length)
            c_r = 0.0011 + rng.normal(0.0, 0.0020, size=length)
            m_r = -0.0001 + rng.normal(0.0, 0.0032, size=length)
            l_r = -0.0003 + rng.normal(0.0, 0.0022, size=length)
            s_r = 0.0002 + rng.normal(0.0, 0.0022, size=length)
        elif reg == rma.REGIME_TRENDING_MOMENTUM:
            mkt = 0.0030 + rng.normal(0.0, 0.0028, size=length)
            c_r = 0.0001 + rng.normal(0.0, 0.0025, size=length)
            m_r = 0.0014 + rng.normal(0.0, 0.0028, size=length)
            l_r = -0.0002 + rng.normal(0.0, 0.0025, size=length)
            s_r = -0.0006 + rng.normal(0.0, 0.0028, size=length)
        elif reg == rma.REGIME_CHOPPY_MEAN_REVERT:
            mkt = np.zeros(length, dtype=float)
            eps = rng.normal(0.0, 0.0034, size=length)
            for i in range(length):
                mkt[i] = (-0.70 * mkt[i - 1] if i > 0 else 0.0) + eps[i]
            c_r = 0.0000 + rng.normal(0.0, 0.0026, size=length)
            m_r = -0.0007 + rng.normal(0.0, 0.0032, size=length)
            l_r = -0.0001 + rng.normal(0.0, 0.0024, size=length)
            s_r = 0.0013 + rng.normal(0.0, 0.0024, size=length)
        else:  # STRESS_LIQUIDATION
            mkt = -0.0038 + rng.normal(0.0, 0.019, size=length)
            c_r = -0.0032 + rng.normal(0.0, 0.0080, size=length)
            m_r = -0.0014 + rng.normal(0.0, 0.0065, size=length)
            l_r = 0.0028 + rng.normal(0.0, 0.0042, size=length)
            s_r = -0.0008 + rng.normal(0.0, 0.0055, size=length)

        mkt_chunks.append(mkt)
        carry_chunks.append(c_r)
        xs_ml_chunks.append(m_r)
        liq_chunks.append(l_r)
        statarb_chunks.append(s_r)

    n = len(true_regimes)
    idx = _make_hourly_index(n)
    mkt_series = pd.Series(np.concatenate(mkt_chunks), index=idx, name="btc_ret")
    sleeves_df = pd.DataFrame(
        {
            "carry": np.concatenate(carry_chunks),
            "xs_ml": np.concatenate(xs_ml_chunks),
            "liquidation_cascade": np.concatenate(liq_chunks),
            "stat_arb_pca": np.concatenate(statarb_chunks),
        },
        index=idx,
    )
    return sleeves_df, mkt_series, true_regimes


# ---------------------------------------------------------------------------
# 1. MANDATORY GROUND_TRUTH.md §0.6 Lookahead Shuffling Test
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cutoff_t0", [0, 25, 120, 310, 500])
def test_mandatory_lookahead_shuffling_bit_for_bit_invariance(cutoff_t0: int):
    """GROUND_TRUTH.md §0.6 / §6.5: scrambling ALL sleeve and market returns strictly after t0
    must leave classify_market_regime_causal, compute_meta_weights, and simulate_meta_portfolio
    BIT-FOR-BIT identical for every bar <= t0."""
    sleeves, mkt, _ = _build_multi_regime_specialized_world(seed=1337)
    sleeves = sleeves.iloc[:600]
    mkt = mkt.iloc[:600]
    cfg = rma.MetaAllocatorConfig(no_trade_band=0.001)

    base_reg = rma.classify_market_regime_causal(mkt)
    base_w = rma.compute_meta_weights(sleeves, mkt, config=cfg)
    base_sim = rma.simulate_meta_portfolio(sleeves, mkt, sleeve_rebalance_cost_bp=5.0, config=cfg)

    # Adversarially scramble EVERY row strictly after cutoff_t0 (permute + sign-flip + shocks + NaNs)
    rng = np.random.default_rng(99900 + cutoff_t0)
    tail_len = len(mkt) - (cutoff_t0 + 1)

    mkt_mut = mkt.copy(deep=True)
    tail_m = rng.permutation(mkt_mut.iloc[cutoff_t0 + 1 :].to_numpy(dtype=float))
    tail_m = -4.5 * tail_m + rng.normal(0.0, 0.12, size=tail_len)
    if tail_len >= 5:
        tail_m[2] = np.nan
    mkt_mut.iloc[cutoff_t0 + 1 :] = tail_m

    sleeves_mut = sleeves.copy(deep=True)
    for col in sleeves_mut.columns:
        tail_s = rng.permutation(sleeves_mut[col].iloc[cutoff_t0 + 1 :].to_numpy(dtype=float))
        tail_s = -3.7 * tail_s + rng.normal(0.0, 0.09, size=tail_len)
        if tail_len >= 6:
            tail_s[3] = np.nan
        sleeves_mut.iloc[cutoff_t0 + 1 :, sleeves_mut.columns.get_loc(col)] = tail_s

    after_reg = rma.classify_market_regime_causal(mkt_mut)
    after_w = rma.compute_meta_weights(sleeves_mut, mkt_mut, config=cfg)
    after_sim = rma.simulate_meta_portfolio(sleeves_mut, mkt_mut, sleeve_rebalance_cost_bp=5.0, config=cfg)

    # Bit-for-bit equality on every bar <= cutoff_t0
    np.testing.assert_array_equal(
        base_reg["regime"].iloc[: cutoff_t0 + 1].to_numpy(),
        after_reg["regime"].iloc[: cutoff_t0 + 1].to_numpy(),
    )
    num_reg_cols = [c for c in base_reg.columns if c != "regime"]
    np.testing.assert_array_equal(
        base_reg[num_reg_cols].iloc[: cutoff_t0 + 1].to_numpy(),
        after_reg[num_reg_cols].iloc[: cutoff_t0 + 1].to_numpy(),
    )
    np.testing.assert_array_equal(
        base_w.iloc[: cutoff_t0 + 1].to_numpy(),
        after_w.iloc[: cutoff_t0 + 1].to_numpy(),
    )
    np.testing.assert_array_equal(
        np.array(base_sim["equity_curve"][: cutoff_t0 + 1]),
        np.array(after_sim["equity_curve"][: cutoff_t0 + 1]),
    )
    np.testing.assert_array_equal(
        np.array(base_sim["net_returns"][: cutoff_t0 + 1]),
        np.array(after_sim["net_returns"][: cutoff_t0 + 1]),
    )
    for col in sleeves.columns:
        np.testing.assert_array_equal(
            np.array(base_sim["weights"][col][: cutoff_t0 + 1]),
            np.array(after_sim["weights"][col][: cutoff_t0 + 1]),
        )


# ---------------------------------------------------------------------------
# 2. Causal 4-State Regime Detector Accuracy & Simplex Invariants
# ---------------------------------------------------------------------------

def test_regime_classifier_identifies_calm_trend_choppy_and_crisis_causally():
    mkt, segs = _build_four_regime_market(seed=20261122)
    reg_df = rma.classify_market_regime_causal(
        mkt, realized_vol_window=24, trend_window=72, stress_vol_z=2.0
    )

    assert len(reg_df) == len(mkt)
    assert list(reg_df.index) == list(mkt.index)
    assert set(reg_df["regime"].unique()).issubset(set(rma.REGIMES))

    # Probabilities lie in [0, 1] and sum strictly to 1.0 on every single bar
    probs = reg_df[list(rma.PROB_COLUMNS)].to_numpy(dtype=float)
    assert np.all(np.isfinite(probs))
    assert np.all(probs >= 0.0) and np.all(probs <= 1.0)
    np.testing.assert_allclose(probs.sum(axis=1), 1.0, atol=1e-12)

    # Check causal classification accuracy inside each regime after realistic transition warmup
    calm_sl = slice(segs[rma.REGIME_CALM_CARRY].start + 40, segs[rma.REGIME_CALM_CARRY].stop)
    trend_sl = slice(segs[rma.REGIME_TRENDING_MOMENTUM].start + 50, segs[rma.REGIME_TRENDING_MOMENTUM].stop)
    chop_sl = slice(segs[rma.REGIME_CHOPPY_MEAN_REVERT].start + 55, segs[rma.REGIME_CHOPPY_MEAN_REVERT].stop)
    stress_sl = slice(segs[rma.REGIME_STRESS_LIQUIDATION].start + 15, segs[rma.REGIME_STRESS_LIQUIDATION].stop)

    calm_acc = float((reg_df["regime"].iloc[calm_sl] == rma.REGIME_CALM_CARRY).mean())
    trend_acc = float((reg_df["regime"].iloc[trend_sl] == rma.REGIME_TRENDING_MOMENTUM).mean())
    chop_acc = float((reg_df["regime"].iloc[chop_sl] == rma.REGIME_CHOPPY_MEAN_REVERT).mean())
    stress_acc = float((reg_df["regime"].iloc[stress_sl] == rma.REGIME_STRESS_LIQUIDATION).mean())

    assert calm_acc >= 0.85, f"calm accuracy too low: {calm_acc:.3f}"
    assert trend_acc >= 0.80, f"trend accuracy too low: {trend_acc:.3f}"
    assert chop_acc >= 0.70, f"choppy accuracy too low: {chop_acc:.3f}"
    assert stress_acc >= 0.90, f"stress crisis accuracy too low: {stress_acc:.3f}"

    # Raising stress_vol_z strictly reduces (or keeps equal) stress probability during moderate vol bumps
    low_thresh = rma.classify_market_regime_causal(mkt, stress_vol_z=1.2)
    high_thresh = rma.classify_market_regime_causal(mkt, stress_vol_z=4.5)
    assert float(low_thresh["prob_STRESS_LIQUIDATION"].mean()) > float(
        high_thresh["prob_STRESS_LIQUIDATION"].mean()
    )


# ---------------------------------------------------------------------------
# 3. Correlation-Spike Diversification Guard
# ---------------------------------------------------------------------------

def test_correlation_spike_guard_strictly_reduces_gross_allocation():
    """When orthogonal sleeves collapse to correlation ~1.0 (with IDENTICAL marginal volatility),
    the correlation-spike guard must strictly shrink gross exposure."""
    rng = np.random.default_rng(777)
    n_pre = 140
    n_spike = 140
    n = n_pre + n_spike
    idx = _make_hourly_index(n)

    # Calm market throughout so regime gross scale stays constant
    mkt = pd.Series(rng.normal(0.0, 0.0025, size=n), index=idx)

    # Pre-spike: 4 independent sleeves with identical marginal std = 0.003
    pre_mat = rng.normal(0.0, 0.003, size=(n_pre, 4))

    # Spike phase: SAME marginal std = 0.003, but correlation ~0.99 across all 4 sleeves!
    common = rng.normal(0.0, 0.003, size=(n_spike, 1))
    idio = rng.normal(0.0, 0.0003, size=(n_spike, 4))
    spike_mat = (common + idio) / np.sqrt(1.0 + 0.1 ** 2)

    # Orthogonal control with identical marginal vol across all n bars
    ortho_control = pd.DataFrame(
        np.vstack([pre_mat, rng.normal(0.0, 0.003, size=(n_spike, 4))]),
        index=idx,
        columns=["s1", "s2", "s3", "s4"],
    )
    corr_spike_df = pd.DataFrame(
        np.vstack([pre_mat, spike_mat]),
        index=idx,
        columns=["s1", "s2", "s3", "s4"],
    )

    # Test A: Isolate correlation guard by setting high target_ann_vol (so g_vol stays pinned at max)
    # and high dd_start (so DD ladder stays inactive at 1.0)
    isolated_cfg = rma.MetaAllocatorConfig(
        target_ann_vol=2.5,
        max_vol_scale=1.0,
        min_vol_scale=1.0,
        dd_start=0.50,
        dd_hard=0.80,
        corr_window=36,
        corr_threshold=0.45,
        corr_ceiling=0.90,
        corr_min_scale=0.35,
        max_gross=1.0,
        max_sleeve_weight=0.50,
    )
    w_ortho = rma.compute_meta_weights(ortho_control, mkt, config=isolated_cfg)
    w_spike = rma.compute_meta_weights(corr_spike_df, mkt, config=isolated_cfg)

    gross_pre = float(w_spike.iloc[50:n_pre].sum(axis=1).mean())
    gross_post_spike = float(w_spike.iloc[n_pre + 45 :].sum(axis=1).mean())
    gross_post_ortho = float(w_ortho.iloc[n_pre + 45 :].sum(axis=1).mean())

    assert gross_pre > 0.90
    assert gross_post_ortho > 0.90
    assert gross_post_spike < 0.45, f"expected sharp gross reduction under corr~1, got {gross_post_spike:.3f}"
    assert gross_post_spike < gross_pre * 0.50
    assert gross_post_spike < gross_post_ortho * 0.50

    # Test B: Also holds under default full config (vol targeting + correlation guard + DD ladder)
    w_spike_def = rma.compute_meta_weights(corr_spike_df, mkt)
    w_ortho_def = rma.compute_meta_weights(ortho_control, mkt)
    assert float(w_spike_def.iloc[n_pre + 45 :].sum(axis=1).mean()) < float(
        w_ortho_def.iloc[n_pre + 45 :].sum(axis=1).mean()
    ) * 0.55


# ---------------------------------------------------------------------------
# 4. Smooth Drawdown De-Risking Ladder & Safe Recovery
# ---------------------------------------------------------------------------

def test_drawdown_derisking_ladder_reduces_leverage_and_recovers_safely():
    """During prolonged drawdown, gross leverage must strictly scale down toward dd_floor;
    during subsequent positive recovery, gross leverage must smoothly recover without jumps."""
    rng = np.random.default_rng(2026)
    n_grow = 100
    n_dd = 140
    n_rec = 360
    n = n_grow + n_dd + n_rec
    idx = _make_hourly_index(n)

    # Calm market throughout so drawdown ladder is the primary risk scaler
    mkt = pd.Series(rng.normal(0.0, 0.0022, size=n), index=idx)

    grow = 0.0015 + rng.normal(0.0, 0.0018, size=(n_grow, 4))
    bleed = -0.0028 + rng.normal(0.0, 0.0018, size=(n_dd, 4))
    recover = 0.0026 + rng.normal(0.0, 0.0018, size=(n_rec, 4))

    sleeves = pd.DataFrame(
        np.vstack([grow, bleed, recover]),
        index=idx,
        columns=["s1", "s2", "s3", "s4"],
    )

    cfg = rma.MetaAllocatorConfig(
        target_ann_vol=1.5,
        min_vol_scale=1.0,
        max_vol_scale=1.0,
        dd_window=None,         # strict all-time high-water mark test (no peak roll-off shortcut!)
        dd_start=0.03,
        dd_hard=0.10,
        dd_floor=0.15,
        max_gross=1.0,
        max_sleeve_weight=0.50,
        max_turnover_per_bar=0.20,
    )

    sim = rma.simulate_meta_portfolio(sleeves, mkt, sleeve_rebalance_cost_bp=5.0, config=cfg)
    w_df = pd.DataFrame(sim["weights"], index=idx)
    gross = w_df.sum(axis=1)
    dd_scales = np.array(sim["diagnostics"]["dd_scale"])

    # Phase 1 (growth): full normal gross exposure
    grow_gross = float(gross.iloc[30:n_grow].mean())
    assert grow_gross > 0.90

    # Phase 2 (deep drawdown trough): gross strictly reduced near dd_floor (0.15)
    trough_window = gross.iloc[n_grow + 80 : n_grow + n_dd]
    trough_gross = float(trough_window.min())
    assert trough_gross < 0.25, f"expected trough gross near dd_floor=0.15, got {trough_gross:.3f}"
    assert trough_gross < grow_gross * 0.30
    assert float(dd_scales[n_grow + 80 : n_grow + n_dd].min()) <= 0.20

    # Realized portfolio max drawdown is substantially smaller than Naive Equal-Weight
    assert sim["max_drawdown"] < sim["equal_weight_benchmark"]["max_drawdown"] * 0.55

    # Phase 3 (recovery): gross smoothly recovers back toward normal exposure (> 0.85)
    recovered_gross = float(gross.iloc[-40:].mean())
    assert recovered_gross > 0.85, f"expected safe gross recovery > 0.85, got {recovered_gross:.3f}"
    assert recovered_gross > trough_gross * 3.5

    # Safe recovery invariant: per-bar L1 turnover NEVER jumps above max_turnover_per_bar
    per_bar_turn = w_df.diff().iloc[1:].abs().sum(axis=1)
    assert float(per_bar_turn.max()) <= cfg.max_turnover_per_bar + 1e-12


# ---------------------------------------------------------------------------
# 5. Unbreakable Hard Constraints Under Adversarial Inputs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "n_sleeves,min_w,max_w,max_gross,max_turn",
    [
        (1, 0.0, 0.50, 1.0, 0.25),
        (2, 0.0, 0.45, 0.80, 0.15),
        (4, 0.0, 0.30, 1.0, 0.12),
        (4, 0.05, 0.35, 0.90, 0.20),
        (8, 0.0, 0.22, 1.40, 0.18),
    ],
)
def test_hard_caps_and_non_negativity_never_violated_on_any_bar(
    n_sleeves: int, min_w: float, max_w: float, max_gross: float, max_turn: float
):
    """Per-sleeve cap, non-negativity, total gross cap, and per-bar turnover cap must hold
    strictly on EVERY bar even under extreme shocks, NaNs, and zero-vol sleeves."""
    rng = np.random.default_rng(1000 + n_sleeves)
    n = 220
    idx = _make_hourly_index(n)

    mkt = pd.Series(rng.normal(0.0, 0.025, size=n), index=idx)
    mkt.iloc[70] = -0.35
    mkt.iloc[71] = 0.28
    mkt.iloc[110] = np.nan

    data = rng.normal(0.0, 0.02, size=(n, n_sleeves))
    data[70, :] = -0.30
    data[120, 0] = np.nan
    if n_sleeves >= 4:
        data[:, -1] = 0.0  # completely zero-volatility cash/dead sleeve

    names = [
        "carry",
        "xs_ml",
        "liquidation_cascade",
        "vol_dispersion",
        "microstructure_ofi",
        "stat_arb_pca",
        "basis_term_structure",
        "cross_venue_arb",
    ][:n_sleeves]
    sleeves = pd.DataFrame(data, index=idx, columns=names)

    cfg = rma.MetaAllocatorConfig(
        target_ann_vol=5.0,  # intentionally huge to stress-test hard caps!
        max_vol_scale=5.0,
        min_sleeve_weight=min_w,
        max_sleeve_weight=max_w,
        max_gross=max_gross,
        max_turnover_per_bar=max_turn,
    )
    w = rma.compute_meta_weights(sleeves, mkt, config=cfg)
    arr = w.to_numpy(dtype=float)

    assert np.all(np.isfinite(arr))
    assert float(arr.min()) >= min_w - 1e-12
    assert float(arr.min()) >= -1e-12
    assert float(arr.max()) <= max_w + 1e-12
    assert float(arr.sum(axis=1).max()) <= max_gross + 1e-12
    assert float(arr.sum(axis=1).min()) >= -1e-12

    l1_turn = np.sum(np.abs(np.diff(arr, axis=0)), axis=1)
    assert float(l1_turn.max()) <= max_turn + 1e-12


def test_disabled_zero_prior_sleeve_stays_zero():
    rng = np.random.default_rng(55)
    n = 120
    idx = _make_hourly_index(n)
    mkt = pd.Series(rng.normal(0.0, 0.003, size=n), index=idx)
    sleeves = pd.DataFrame(rng.normal(0.001, 0.003, size=(n, 3)), index=idx, columns=["carry", "xs_ml", "disabled"])

    w = rma.compute_meta_weights(sleeves, mkt, prior_weights={"carry": 0.6, "xs_ml": 0.4, "disabled": 0.0})
    np.testing.assert_array_equal(w["disabled"].to_numpy(), np.zeros(n))


# ---------------------------------------------------------------------------
# 6. Bayesian Shrinkage & Online Exponential-Weights Adaptation
# ---------------------------------------------------------------------------

def test_bayesian_shrinkage_and_online_ew_adaptation_on_anonymous_sleeves():
    """With generic sleeve names and use_archetype_tilts=False:
    - prior_shrinkage=1.0 stays anchored to uniform prior regardless of return differences.
    - prior_shrinkage=0.20 adapts causally toward the higher-Sharpe sleeve."""
    rng = np.random.default_rng(808)
    n = 260
    idx = _make_hourly_index(n)
    mkt = pd.Series(rng.normal(0.0, 0.003, size=n), index=idx)

    # Identical volatility (0.003) so risk parity is neutral; sleeve A has strong edge, B has negative edge
    sleeves = pd.DataFrame(
        {
            "alpha_A": 0.0018 + rng.normal(0.0, 0.003, size=n),
            "alpha_B": -0.0012 + rng.normal(0.0, 0.003, size=n),
            "alpha_C": 0.0001 + rng.normal(0.0, 0.003, size=n),
        },
        index=idx,
    )

    cfg_frozen = rma.MetaAllocatorConfig(
        use_archetype_tilts=False,
        prior_shrinkage=1.0,
        risk_parity_blend=0.0,
        max_sleeve_weight=0.80,
    )
    cfg_adapt = rma.MetaAllocatorConfig(
        use_archetype_tilts=False,
        prior_shrinkage=0.20,
        risk_parity_blend=0.0,
        ew_learning_rate=1.8,
        max_sleeve_weight=0.80,
    )

    w_frozen = rma.compute_meta_weights(sleeves, mkt, config=cfg_frozen)
    w_adapt = rma.compute_meta_weights(sleeves, mkt, config=cfg_adapt)

    # Pure prior shrinkage keeps relative sleeve shares strictly equal (1/3 each)
    rel_frozen = w_frozen.div(w_frozen.sum(axis=1), axis=0)
    np.testing.assert_allclose(rel_frozen.to_numpy(), 1.0 / 3.0, atol=1e-12)

    # Adaptive Bayesian EW shifts strongly into alpha_A over alpha_B by the second half
    assert float(w_adapt["alpha_A"].iloc[140:].mean()) > float(w_adapt["alpha_B"].iloc[140:].mean()) * 1.8


# ---------------------------------------------------------------------------
# 7. Multi-Regime Outperformance vs Equal-Weight, Fee Sensitivity & Honesty Control
# ---------------------------------------------------------------------------

def test_outperforms_naive_equal_weight_on_multi_regime_specialized_sleeves():
    """Meta-allocator must beat Naive Equal-Weight on realistic multi-regime specialized sleeves
    (higher net Sharpe, higher Calmar, lower Max DD) while preserving exact cost accounting."""
    sleeves, mkt, _ = _build_multi_regime_specialized_world(seed=424242)
    sim = rma.simulate_meta_portfolio(sleeves, mkt, sleeve_rebalance_cost_bp=5.0)

    ew = sim["equal_weight_benchmark"]
    cmp = sim["comparison_vs_equal_weight"]

    assert sim["sharpe"] > ew["sharpe"], f"meta Sharpe {sim['sharpe']:.3f} did not beat EW {ew['sharpe']:.3f}"
    assert sim["calmar"] > ew["calmar"], f"meta Calmar {sim['calmar']:.3f} did not beat EW {ew['calmar']:.3f}"
    assert sim["max_drawdown"] < ew["max_drawdown"], (
        f"meta DD {sim['max_drawdown']:.4f} not lower than EW {ew['max_drawdown']:.4f}"
    )
    assert cmp["outperforms_sharpe"] is True
    assert cmp["lower_max_drawdown"] is True
    assert cmp["sharpe_diff"] > 0.5

    # Regime attribution integrity: bar counts sum to T - 1 and additive PnL sums to total net return sum
    attr = sim["regime_attribution"]
    assert sum(attr[r]["bars"] for r in rma.REGIMES) == len(sleeves) - 1
    assert sum(attr[r]["pct_time"] for r in rma.REGIMES) == pytest.approx(1.0, abs=1e-12)
    assert sum(attr[r]["pnl_contribution"] for r in rma.REGIMES) == pytest.approx(
        sum(sim["net_returns"][1:]), abs=1e-12
    )

    # Regime specialization check: carry gets highest share in CALM_CARRY; liquidation_cascade leads in STRESS
    calm_w = attr[rma.REGIME_CALM_CARRY]["avg_sleeve_weights"]
    stress_w = attr[rma.REGIME_STRESS_LIQUIDATION]["avg_sleeve_weights"]
    trend_w = attr[rma.REGIME_TRENDING_MOMENTUM]["avg_sleeve_weights"]
    assert calm_w["carry"] > calm_w["liquidation_cascade"]
    assert stress_w["liquidation_cascade"] > stress_w["carry"]
    assert trend_w["xs_ml"] > trend_w["stat_arb_pca"]


def test_exact_lagged_execution_and_fee_sensitivity_monotonicity():
    """Verify exact lagged w(t-1) * R(t) - turnover * bp * 1e-4 accounting and fee monotonicity."""
    sleeves, mkt, _ = _build_multi_regime_specialized_world(seed=424242)
    sleeves = sleeves.iloc[:400]
    mkt = mkt.iloc[:400]

    sims = {
        bp: rma.simulate_meta_portfolio(sleeves, mkt, sleeve_rebalance_cost_bp=bp)
        for bp in (0.0, 5.0, 25.0, 100.0)
    }

    # Exact manual check on bar-by-bar lagged execution at 5.0 bp
    s5 = sims[5.0]
    w_df = pd.DataFrame(s5["weights"], index=sleeves.index)
    w_arr = w_df.to_numpy(dtype=float)
    r_arr = sleeves.to_numpy(dtype=float)

    assert s5["gross_returns"][0] == 0.0
    assert s5["net_returns"][0] == 0.0
    assert s5["turnover"][0] == 0.0
    assert s5["equity_curve"][0] == 1.0

    for t in range(1, len(sleeves)):
        expected_gross = float(np.dot(w_arr[t - 1], r_arr[t]))
        prev_held = w_arr[t - 2] if t >= 2 else np.zeros(w_arr.shape[1])
        expected_turn = float(np.sum(np.abs(w_arr[t - 1] - prev_held)))
        expected_cost = expected_turn * (5.0 * 1e-4)
        assert s5["gross_returns"][t] == pytest.approx(expected_gross, abs=1e-12)
        assert s5["turnover"][t] == pytest.approx(expected_turn, abs=1e-12)
        assert s5["rebalance_costs"][t] == pytest.approx(expected_cost, abs=1e-12)
        assert s5["net_returns"][t] == pytest.approx(expected_gross - expected_cost, abs=1e-12)

    # Monotonic fee drag & honest performance degradation as costs rise
    assert sims[0.0]["total_cost_drag"] == 0.0
    assert sims[0.0]["total_cost_drag"] < sims[5.0]["total_cost_drag"] < sims[25.0]["total_cost_drag"] < sims[100.0]["total_cost_drag"]
    assert sims[0.0]["total_return"] > sims[5.0]["total_return"] > sims[25.0]["total_return"] > sims[100.0]["total_return"]
    assert sims[0.0]["sharpe"] > sims[5.0]["sharpe"] > sims[25.0]["sharpe"] > sims[100.0]["sharpe"]


def test_honesty_control_zero_edge_noise_produces_no_hallucinated_alpha():
    """GROUND_TRUTH.md §6.5 shuffled-label / pure-noise honesty check: on zero-mean i.i.d. sleeves
    across multiple seeds, average net Sharpe must remain near zero / slightly negative due to fees."""
    sharpes = []
    for seed in range(10, 22):
        rng = np.random.default_rng(seed)
        n = 360
        idx = _make_hourly_index(n)
        mkt = pd.Series(rng.normal(0.0, 0.005, size=n), index=idx)
        noise_sleeves = pd.DataFrame(
            rng.normal(0.0, 0.004, size=(n, 4)),
            index=idx,
            columns=["carry", "xs_ml", "liquidation_cascade", "stat_arb_pca"],
        )
        sim = rma.simulate_meta_portfolio(noise_sleeves, mkt, sleeve_rebalance_cost_bp=5.0)
        sharpes.append(sim["sharpe"])
    mean_sr = float(np.mean(sharpes))
    assert mean_sr <= 0.6, f"suspicious positive mean Sharpe on pure zero-mean noise: {mean_sr:.3f}"


# ---------------------------------------------------------------------------
# 8. JSON-Safety, Edge Cases & Validation
# ---------------------------------------------------------------------------

def test_json_safety_and_edge_cases():
    """Outputs must pass strict `json.dumps(..., allow_nan=False)` across normal, flat, short,
    and empty datasets, and reject invalid parameters cleanly."""
    sleeves, mkt, _ = _build_multi_regime_specialized_world(seed=7)
    sim_full = rma.simulate_meta_portfolio(sleeves.iloc[:200], mkt.iloc[:200], sleeve_rebalance_cost_bp=5.0)
    encoded = json.dumps(sim_full, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["n_bars"] == 200
    assert decoded["n_sleeves"] == 4

    # Completely flat zero-return dataset (tests zero-vol, zero-DD, zero-downside-dev safety)
    idx_flat = _make_hourly_index(40)
    flat_s = pd.DataFrame(0.0, index=idx_flat, columns=["carry", "xs_ml"])
    flat_m = pd.Series(0.0, index=idx_flat)
    sim_flat_zero_fee = rma.simulate_meta_portfolio(flat_s, flat_m, sleeve_rebalance_cost_bp=0.0)
    json.dumps(sim_flat_zero_fee, allow_nan=False)
    assert sim_flat_zero_fee["sharpe"] == 0.0
    assert sim_flat_zero_fee["sortino"] == 0.0
    assert sim_flat_zero_fee["calmar"] == 0.0

    # With non-zero rebalance cost, initial entry into 0%-return sleeves honestly loses the entry fee
    sim_flat_fee = rma.simulate_meta_portfolio(flat_s, flat_m, sleeve_rebalance_cost_bp=5.0)
    json.dumps(sim_flat_fee, allow_nan=False)
    assert sim_flat_fee["total_return"] < 0.0
    assert sim_flat_fee["total_cost_drag"] > 0.0

    # Empty dataset
    empty_s = pd.DataFrame(columns=["carry", "xs_ml"], dtype=float)
    empty_m = pd.Series(dtype=float)
    sim_empty = rma.simulate_meta_portfolio(empty_s, empty_m)
    json.dumps(sim_empty, allow_nan=False)
    assert sim_empty["n_bars"] == 0

    # Dict config interoperability
    w_dict = rma.compute_meta_weights(
        sleeves.iloc[:80], mkt.iloc[:80], config={"max_gross": 0.75, "max_sleeve_weight": 0.40}
    )
    assert float(w_dict.sum(axis=1).max()) <= 0.75 + 1e-12
    assert float(w_dict.max().max()) <= 0.40 + 1e-12

    # Invalid parameters raise ValueError
    with pytest.raises(ValueError):
        rma.classify_market_regime_causal(mkt, realized_vol_window=1)
    with pytest.raises(ValueError):
        rma.MetaAllocatorConfig(dd_start=0.15, dd_hard=0.10)
    with pytest.raises(ValueError):
        rma.MetaAllocatorConfig(corr_threshold=0.9, corr_ceiling=0.5)
    with pytest.raises(ValueError):
        rma.simulate_meta_portfolio(sleeves.iloc[:30], mkt.iloc[:30], sleeve_rebalance_cost_bp=-1.0)
    with pytest.raises(ValueError):
        rma.compute_meta_weights(sleeves.iloc[:30], mkt.iloc[:30], prior_weights={"carry": -0.5, "xs_ml": 1.0})


def test_symmetric_vol_spike_and_daily_index_and_prior_weight_types():
    """Verify pure zero-drift vol-spike crisis triggers STRESS_LIQUIDATION, daily DatetimeIndex
    infers 365 periods/year causally, and sequence/Series prior_weights work identically."""
    rng = np.random.default_rng(314159)
    n_calm, n_spike = 200, 100
    r = np.concatenate([rng.normal(0.0, 0.003, size=n_calm), rng.normal(0.0, 0.015, size=n_spike)])
    idx_daily = pd.date_range("2025-01-01", periods=n_calm + n_spike, freq="1D")
    mkt_daily = pd.Series(r, index=idx_daily)

    reg = rma.classify_market_regime_causal(mkt_daily)
    spike_acc = float((reg["regime"].iloc[n_calm + 15 :] == rma.REGIME_STRESS_LIQUIDATION).mean())
    assert spike_acc >= 0.90, f"symmetric vol-spike stress accuracy too low: {spike_acc:.3f}"

    sleeves_daily = pd.DataFrame(
        rng.normal(0.0005, 0.008, size=(n_calm + n_spike, 3)),
        index=idx_daily,
        columns=["carry", "basis_term_structure", "cross_venue_arb"],
    )
    sim_daily = rma.simulate_meta_portfolio(
        sleeves_daily, mkt_daily, prior_weights=[0.5, 0.3, 0.2], sleeve_rebalance_cost_bp=5.0
    )
    assert sim_daily["periods_per_year"] == pytest.approx(365.0)
    json.dumps(sim_daily, allow_nan=False)

    # Sequence vs Series vs Dict prior_weights produce bit-for-bit identical weights
    w_seq = rma.compute_meta_weights(sleeves_daily, mkt_daily, prior_weights=[0.5, 0.3, 0.2])
    w_ser = rma.compute_meta_weights(
        sleeves_daily,
        mkt_daily,
        prior_weights=pd.Series({"carry": 0.5, "basis_term_structure": 0.3, "cross_venue_arb": 0.2}),
    )
    w_dict = rma.compute_meta_weights(
        sleeves_daily,
        mkt_daily,
        prior_weights={"carry": 0.5, "basis_term_structure": 0.3, "cross_venue_arb": 0.2},
    )
    np.testing.assert_array_equal(w_seq.to_numpy(), w_ser.to_numpy())
    np.testing.assert_array_equal(w_seq.to_numpy(), w_dict.to_numpy())

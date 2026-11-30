"""Wave 41-A verification suite: Frontier Causal Feature Store, Triple-Barrier Purged Meta-Labeler,
and Regime-Switched HRP + Online Hedge Meta-Ensemble (Pure Lane A).
"""
from __future__ import annotations

import ast
import copy
import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd
import pytest

from apex.ensemble import frontier_meta_ensemble as fme
from apex.features import frontier_feature_store as ffs
from apex.ml import causal_meta_labeler as cml

ROOT = Path(__file__).resolve().parents[1]


def _has_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_raw_float(v) for v in obj)
    return False


def _make_ohlcv(n: int = 180, seed: int = 4101) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    r = rng.normal(0.0006, 0.022, size=n)
    c = 100.0 * np.exp(np.cumsum(r))
    o = np.concatenate(([c[0]], c[:-1]))
    spread = np.abs(rng.normal(0.014, 0.006, size=n))
    h = np.maximum(o, c) * (1.0 + spread)
    l = np.minimum(o, c) * np.maximum(1.0 - spread, 0.5)
    qvol = np.exp(rng.normal(math.log(2e8), 0.35, size=n))
    return {"open": o, "high": h, "low": l, "close": c, "qvol": qvol, "ret": r}


# ---------------------------------------------------------------------------
# 1. Constitutional purity, zero apex.live imports, sealed holdout refusal
# ---------------------------------------------------------------------------
def test_constitutional_flags_and_zero_live_or_signing_imports():
    forbidden_roots = {"ccxt", "web3", "eth_account", "hyperliquid", "solana", "solders"}
    modules = (
        ("apex/features/frontier_feature_store.py", ffs),
        ("apex/ml/causal_meta_labeler.py", cml),
        ("apex/ensemble/frontier_meta_ensemble.py", fme),
    )
    for rel, mod in modules:
        assert mod.PAPER_SHADOW_ONLY is True
        assert mod.LIVE_ORDER_CAPABLE is False
        assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"

        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("apex.live"), f"{rel} imports {alias.name}"
                    assert alias.name.split(".")[0] not in forbidden_roots
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("apex.live"), f"{rel} imports from {node.module}"
                assert node.module.split(".")[0] not in forbidden_roots


@pytest.mark.parametrize("bad_sub", ["m1_oos", "mainnet", "testnet", ".git"])
def test_sealed_and_forbidden_data_paths_fail_closed(tmp_path: Path, bad_sub: str):
    bad_dir = tmp_path / bad_sub
    bad_dir.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ffs.FeatureStoreInputError):
        ffs.resolve_data_dir(bad_dir)


# ---------------------------------------------------------------------------
# 2. Unified Multi-Domain Causal Feature Store (7 Families + Causal Proof)
# ---------------------------------------------------------------------------
def test_feature_store_all_seven_families_mathematical_properties():
    # Family 1: Monotonic uptrend -> Kaufman ER == 1.0, trend persistence == +1.0, GK/Parkinson > 0
    n = 90
    c_up = 100.0 * np.exp(0.01 * np.arange(n, dtype=np.float64))
    o_up = c_up * 0.998
    h_up = c_up * 1.01
    l_up = c_up * 0.99
    f1 = ffs.extract_price_volatility_features(o_up, h_up, l_up, c_up)
    assert set(f1.keys()) == set(ffs.FEATURE_FAMILIES["price_volatility"])
    assert math.isclose(float(f1["kaufman_er_14"][-1]), 1.0, abs_tol=1e-9)
    assert math.isclose(float(f1["trend_persistence_20"][-1]), 1.0, abs_tol=1e-9)
    assert float(f1["rv_parkinson_14"][-1]) > 0.0
    assert float(f1["rv_garman_klass_14"][-1]) > 0.0
    assert float(f1["roc_20"][-1]) > float(f1["roc_5"][-1]) > 0.0

    # Family 2: L2 quote mode (bid-heavy book -> positive imbalance and positive microprice skew)
    bid_px = np.full(n, 99.5)
    ask_px = np.full(n, 100.5)
    bid_sz = np.full(n, 800.0)
    ask_sz = np.full(n, 200.0)
    qvol = np.full(n, 5e7)
    qvol[-1] = 2.5e8  # 5x volume-clock spike
    f2 = ffs.extract_microstructure_features(
        c_up, qvol, bid_px=bid_px, ask_px=ask_px, bid_sz=bid_sz, ask_sz=ask_sz
    )
    assert math.isclose(float(f2["l2_imbalance"][-1]), 0.6, abs_tol=1e-9)
    assert math.isclose(float(f2["microprice_skew"][-1]), 0.3, abs_tol=1e-9)
    assert math.isclose(float(f2["volume_clock_spike"][-1]), 5.0, abs_tol=1e-6)

    # Family 3: Derivatives & Carry (HL 1h vs Binance 8h exact clock annualization + 0.5%/h cap proximity)
    hl_rate = np.full(n, 0.0025)  # half of HL 0.5%/h cap -> 0.50 proximity, 21.90 annualized
    bn_rate = np.full(n, 0.0005)  # 8h rate -> 0.5475 annualized
    oi_usd = np.full(n, 2e8)
    f3 = ffs.extract_derivatives_carry_features(
        hl_rate, oi_usd, qvol, interval_hours=1.0, alt_funding_rate=bn_rate, alt_interval_hours=8.0
    )
    assert math.isclose(float(f3["funding_cap_proximity"][-1]), 0.5, abs_tol=1e-9)
    assert math.isclose(float(f3["funding_annualized"][-1]), 0.0025 * 24.0 * 365.0, abs_tol=1e-9)
    expected_disp = 0.0025 * 24.0 * 365.0 - 0.0005 * 3.0 * 365.0
    assert math.isclose(float(f3["cross_venue_funding_dispersion"][-1]), expected_disp, abs_tol=1e-9)
    assert float(f3["oi_to_volume_crowding"][-2]) > 0.0

    # Family 4: Options & Tail Risk (multi-tenor slope + VRP spread)
    bvol = np.full(n, 60.0)
    iv_s = np.full(n, 55.0)
    iv_l = np.full(n, 65.0)
    rv_s = np.full(n, 0.40)
    rv_l = np.full(n, 0.45)
    f4 = ffs.extract_options_tail_features(bvol, rv_s, rv_l, iv_short=iv_s, iv_long=iv_l, iv_is_percent=True)
    assert math.isclose(float(f4["vrp_spread"][-1]), 0.15, abs_tol=1e-9)
    assert math.isclose(float(f4["vol_term_structure_slope"][-1]), 0.10, abs_tol=1e-9)

    # Family 5: Events & Supply (strictly causal listing decay: invisible before release date)
    ts_daily = pd.date_range("2024-01-01", periods=n, freq="1D")
    unl = 1e8 + np.arange(n, dtype=np.float64) * 5e5
    rel_ts = pd.Timestamp("2024-02-01")  # index 31
    f5 = ffs.extract_events_supply_features(ts_daily, unlocked_supply=unl, listing_release_ts=rel_ts, listing_half_life_days=30.0)
    assert float(f5["listing_age_days"][10]) == 365.0  # future listing hidden before release!
    assert math.isclose(float(f5["listing_age_decay"][31]), 1.0, abs_tol=1e-9)
    assert math.isclose(float(f5["listing_age_decay"][61]), 0.5, abs_tol=1e-6)
    assert float(f5["unlock_dilution_30d"][-1]) > 0.0

    # Family 6: UTC session buckets (all 24h covered) & planted BTC beta == 1.5
    seen_buckets = {ffs.utc_session_bucket_for_hour(hr)[0] for hr in range(24)}
    assert seen_buckets == set(ffs.UTC_SESSION_BUCKETS)
    rng = np.random.default_rng(77)
    r_btc = rng.normal(0.0, 0.02, size=n)
    r_asset = 1.5 * r_btc + 0.001
    btc_c = 50000.0 * np.exp(np.cumsum(r_btc))
    asset_c = 1000.0 * np.exp(np.cumsum(r_asset))
    f6 = ffs.extract_session_cross_asset_features(ts_daily, asset_c, btc_c, beta_window=20)
    assert math.isclose(float(f6["btc_beta"][-1]), 1.5, abs_tol=1e-6)
    assert math.isclose(float(f6["btc_residual_alpha"][-1]), 0.001, abs_tol=1e-6)

    # Family 7: Mahalanobis turbulence shock & Kritzman Absorption Ratio bounds
    rng_r = np.random.default_rng(88)
    R_calm = rng_r.normal(0.0, 0.01, size=(120, 4))
    R_shock = R_calm.copy()
    R_shock[-1] = np.array([0.15, -0.15, 0.14, -0.13])  # extreme off-manifold shock
    f7 = ffs.extract_regime_state_features(R_shock, window=40, zscore_window=20)
    assert float(f7["turbulence_zscore"][-1]) > 3.0
    assert int(f7["regime_state_code"][-1]) == 3  # CRISIS
    assert 0.0 < float(f7["absorption_ratio"][-2]) <= 1.0

    # Perfectly collinear 1-factor panel -> Absorption Ratio == 1.0
    fac = rng_r.normal(0.0, 0.02, size=(80, 1))
    R_col = np.hstack([fac, 2.0 * fac, -0.5 * fac, 1.3 * fac])
    f7_col = ffs.extract_regime_state_features(R_col, window=30, zscore_window=15)
    assert math.isclose(float(f7_col["absorption_ratio"][-1]), 1.0, abs_tol=1e-6)


def test_feature_store_causality_prefix_sha256_and_negative_control():
    inp = ffs._synthetic_fallback_inputs(n=150, seed=4111)
    mutable = ["close_px", "open_px", "high_px", "low_px", "dollar_volume", "btc_close", "returns_matrix", "funding_rate", "open_interest_usd", "bvol_iv"]
    pos = {"close_px", "open_px", "high_px", "low_px", "dollar_volume", "btc_close", "open_interest_usd", "bvol_iv"}
    proof = ffs.verify_feature_store_causality(
        lambda d: ffs.build_unified_feature_matrix(**dict(d)),
        inp,
        mutable_keys=mutable,
        positive_keys=pos,
        origin="SYNTHETIC_UNIT",
    )
    assert proof["passed"] is True
    assert proof["vacuous"] is False
    assert proof["prefix_sha256"] == proof["shuffled_prefix_sha256"]
    assert proof["negative_control_detected"] is True
    assert proof["negative_control_base_sha256"] != proof["negative_control_mutated_sha256"]

    # Deliberately leaky extractor MUST FAIL verify_feature_store_causality
    def leaky_fn(d: Mapping[str, Any]) -> pd.DataFrame:
        c = np.asarray(d["close_px"], dtype=np.float64)
        leaked = np.concatenate((c[1:] / c[:-1] - 1.0, [0.0]))
        return pd.DataFrame({"leaked_fwd": leaked})

    leaky_proof = ffs.verify_feature_store_causality(
        leaky_fn, inp, mutable_keys=["close_px"], positive_keys={"close_px"}
    )
    assert leaky_proof["passed"] is False
    assert leaky_proof["prefix_sha256"] != leaky_proof["shuffled_prefix_sha256"]


def test_feature_store_fail_closed_on_nan_inf_and_invalid_bars():
    d = _make_ohlcv(50)
    bad_close = d["close"].copy()
    bad_close[10] = float("nan")
    with pytest.raises(ffs.FeatureStoreInputError):
        ffs.extract_price_volatility_features(d["open"], d["high"], d["low"], bad_close)

    inf_close = d["close"].copy()
    inf_close[10] = float("inf")
    with pytest.raises(ffs.FeatureStoreInputError):
        ffs.extract_price_volatility_features(d["open"], d["high"], d["low"], inf_close)

    # high < low fails closed
    with pytest.raises(ffs.FeatureStoreInputError):
        ffs.extract_price_volatility_features(d["open"], d["low"] * 0.9, d["high"], d["close"])

    # NaN in regime returns matrix fails closed
    R = np.ones((20, 3), dtype=np.float64) * 0.01
    R[5, 1] = float("nan")
    with pytest.raises(ffs.FeatureStoreInputError):
        ffs.extract_regime_state_features(R, window=10, zscore_window=5)


# ---------------------------------------------------------------------------
# 3. Triple-Barrier + Purged K-Fold + Causal Meta-Labeler
# ---------------------------------------------------------------------------
def test_triple_barrier_causal_touch_and_conservative_stop_first():
    # Entry at bar 0 (close=100), sigma=0.05, pt=2.0 (+10%), sl=1.0 (-5%)
    close = np.array([100.0, 102.0, 112.0, 105.0, 100.0, 99.0])
    high = np.array([100.0, 103.0, 112.0, 106.0, 101.0, 100.0])
    low = np.array([100.0, 101.0, 104.0, 94.0, 99.0, 98.0])
    # Bar 2 hits +12% >= +10% -> profit_take at t1=2
    tb = cml.triple_barrier_labels(
        close, [0], [1], [0.05], high_px=high, low_px=low, pt_mult=2.0, sl_mult=1.0, max_holding_bars=4, cost_bps=10.0
    )
    assert int(tb.t1[0]) == 2
    assert tb.barrier_hit[0] == "profit_take"
    assert int(tb.labels[0]) == 1
    assert math.isclose(float(tb.net_returns[0]), 0.10 - 0.001, abs_tol=1e-9)

    # Same-bar simultaneous high (+15%) and low (-10%): stop_loss MUST fire first conservatively!
    high_both = np.array([100.0, 115.0, 115.0])
    low_both = np.array([100.0, 90.0, 90.0])
    close_both = np.array([100.0, 112.0, 112.0])
    tb_both = cml.triple_barrier_labels(
        close_both, [0], [1], [0.05], high_px=high_both, low_px=low_both, pt_mult=2.0, sl_mult=1.0, max_holding_bars=2
    )
    assert tb_both.barrier_hit[0] == "stop_loss"
    assert int(tb_both.labels[0]) == 0

    # Vertical barrier hit when neither PT nor SL reached
    flat = np.array([100.0, 100.5, 101.0, 101.5, 102.0])
    tb_vert = cml.triple_barrier_labels(flat, [0], [1], [0.05], pt_mult=2.0, sl_mult=1.0, max_holding_bars=3, cost_bps=0.0)
    assert int(tb_vert.t1[0]) == 3
    assert tb_vert.barrier_hit[0] == "vertical"
    assert math.isclose(float(tb_vert.net_returns[0]), 0.015, abs_tol=1e-9)


def test_purged_kfold_drops_100pct_of_overlapping_and_embargoed_intervals():
    rng = np.random.default_rng(4123)
    m = 120
    t0 = np.cumsum(rng.integers(1, 4, size=m))
    durations = rng.integers(5, 22, size=m)  # heavy overlapping spans
    t1 = t0 + durations
    embargo = 6

    splits = cml.purged_kfold_splits(t0, t1, n_splits=5, embargo_bars=embargo)
    audit = cml.verify_purged_kfold_isolation(t0, t1, splits, embargo_bars=embargo)
    assert audit["passed"] is True
    assert audit["overlap_violations"] == 0
    assert audit["embargo_violations"] == 0
    assert audit["disjoint_violations"] == 0
    assert audit["total_purged_or_embargoed"] > 0

    # Brute-force double check every (train, test) pair across every fold
    for tr, te in splits:
        te_min = int(np.min(t0[te]))
        te_max = int(np.max(t1[te]))
        for i in tr:
            # No overlap with ANY test observation
            for j in te:
                assert not (t0[i] <= t1[j] and t1[i] >= t0[j])
            # No overlap with test fold envelope and no embargo violation
            assert not (t0[i] <= te_max and t1[i] >= te_min)
            assert not (te_max < t0[i] <= te_max + embargo)

    # Fail-closed on invalid interval t1 < t0
    bad_t1 = t1.copy()
    bad_t1[3] = t0[3] - 1
    with pytest.raises(cml.MetaLabelerInputError):
        cml.purged_kfold_splits(t0, bad_t1, n_splits=5)


def test_meta_labeler_models_calibration_bet_sizing_and_fail_closed():
    rng = np.random.default_rng(4127)
    n = 240
    X = rng.normal(0.0, 1.0, size=(n, 5))
    logits = 1.6 * X[:, 0] - 1.2 * X[:, 1] + 0.8 * (X[:, 2] > 0.3).astype(np.float64)
    probs_true = 1.0 / (1.0 + np.exp(-logits))
    y = (rng.uniform(0.0, 1.0, size=n) < probs_true).astype(np.float64)

    X_tr, y_tr = X[:160], y[:160]
    X_te, y_te = X[160:], y[160:]

    for model_type in ("l2_logistic", "boosted_stumps", "blend"):
        for calib in ("platt", "isotonic", "none"):
            mdl = cml.CausalMetaLabeler(model_type=model_type, calibration=calib).fit(X_tr, y_tr)
            p_hat = mdl.predict_proba(X_te)
            assert np.all((p_hat > 0.0) & (p_hat < 1.0))
            brier = float(np.mean((p_hat - y_te) ** 2))
            assert brier < 0.22, f"High Brier {brier} for {model_type}/{calib}"
            bets = mdl.predict_bet_size(X_te)
            assert np.all((bets >= 0.0) & (bets <= 1.0))

    # Bet-sizing exactness: clip(2 * P(win) - 1, 0, 1)
    bs = cml.compute_bet_size([0.0, 0.25, 0.50, 0.75, 1.0])
    assert np.allclose(bs, [0.0, 0.0, 0.0, 0.5, 1.0])
    assert cml.compute_bet_size_decimal(Decimal("0.40")) == Decimal("0.000000")
    assert cml.compute_bet_size_decimal(Decimal("0.75")) == Decimal("0.500000")
    assert cml.compute_bet_size_decimal(Decimal("1.00")) == Decimal("1.000000")

    # Fail-closed on NaN/Inf
    with pytest.raises(cml.MetaLabelerInputError):
        cml.compute_bet_size([0.5, float("nan")])
    X_nan = X_tr.copy()
    X_nan[4, 2] = float("inf")
    with pytest.raises(cml.MetaLabelerInputError):
        cml.CausalMetaLabeler().fit(X_nan, y_tr)


def test_meta_labeler_causality_prefix_sha256_and_negative_control():
    d = _make_ohlcv(n=210, seed=4133)
    proof = cml.verify_meta_labeler_causality(
        d["open"], d["high"], d["low"], d["close"], max_holding_bars=8, embargo_bars=2, origin="SYNTHETIC_UNIT"
    )
    assert proof["passed"] is True
    assert proof["vacuous"] is False
    assert proof["active_prefix_predictions"] > 0
    assert proof["prefix_sha256"] == proof["shuffled_prefix_sha256"]
    assert proof["negative_control_detected"] is True
    assert proof["negative_control_base_sha256"] != proof["negative_control_mutated_sha256"]


# ---------------------------------------------------------------------------
# 4. HRP Ledoit-Wolf + Online Hedge + Regime Overlay + Causal Proof
# ---------------------------------------------------------------------------
def test_hrp_weight_conservation_bounds_and_risk_allocation():
    rng = np.random.default_rng(4141)
    t_len = 160
    # 2 correlated high-vol directional sleeves + 1 low-vol uncorrelated sleeve + 1 mid-vol sleeve + 1 collinear copy
    f_dir = rng.normal(0.0, 0.04, size=t_len)
    r_dir1 = f_dir + rng.normal(0.0, 0.005, size=t_len)
    r_dir2 = f_dir + rng.normal(0.0, 0.005, size=t_len)
    r_collinear = r_dir1.copy()  # exact collinearity must NOT break HRP (no matrix inversion!)
    r_lowvol = rng.normal(0.0004, 0.004, size=t_len)
    r_mid = rng.normal(0.0002, 0.012, size=t_len)
    R = np.column_stack([r_dir1, r_dir2, r_collinear, r_lowvol, r_mid])
    names = ("dir1", "dir2", "dir_dup", "lowvol_neutral", "mid_sleeve")

    lo = Decimal("0.050000")
    hi = Decimal("0.450000")
    alloc = fme.compute_hrp_weights(R, names, min_weight=lo, max_weight=hi)

    assert sum(alloc.weights.values(), Decimal("0")) == Decimal("1.000000")
    for nm, w in alloc.weights.items():
        assert lo <= w <= hi, f"{nm}={w} out of [{lo}, {hi}]"
    assert Decimal("0") <= alloc.shrinkage_intensity <= Decimal("1")
    # Low-vol uncorrelated sleeve dominates high-vol correlated sleeves
    assert alloc.weights["lowvol_neutral"] > alloc.weights["dir1"]
    assert alloc.weights["lowvol_neutral"] > alloc.weights["dir2"]

    # Fail-closed on NaN/Inf and infeasible caps
    R_bad = R.copy()
    R_bad[10, 2] = float("nan")
    with pytest.raises(fme.EnsembleInputError):
        fme.compute_hrp_weights(R_bad, names)
    with pytest.raises(fme.EnsembleInputError):
        fme.compute_hrp_weights(R, names, min_weight=Decimal("0.30"), max_weight=Decimal("0.50"))


def test_online_hedge_regret_turnover_cap_and_drawdown_brake():
    names = ("winner", "flat", "loser")
    comb = fme.OnlineHedgeCombiner(
        names,
        learning_rate=0.50,
        reward_scale=0.02,
        turnover_penalty=0.20,
        max_turnover_per_step=0.08,
        min_weight=Decimal("0.050000"),
        max_weight=Decimal("0.800000"),
        dd_soft=0.05,
        dd_hard=0.12,
        min_brake_scale=0.20,
    )
    for _ in range(35):
        rec = comb.step({"winner": 0.012, "flat": 0.000, "loser": -0.010})
        assert sum(rec.weights_after.values(), Decimal("0")) == Decimal("1.000000")
        assert rec.one_way_turnover <= Decimal("0.080005")
        for w in rec.weights_after.values():
            assert Decimal("0.050000") <= w <= Decimal("0.800000")

    # Winner gained substantial weight over loser
    assert comb.weights["winner"] > comb.weights["flat"] > comb.weights["loser"]
    # Regret vs best feasible capped portfolio (0.80 winner, 0.15 flat, 0.05 loser) beats theoretical bound
    best_feasible_cum = 35 * (0.80 * 0.012 + 0.15 * 0.0 + 0.05 * (-0.010))
    feasible_regret = Decimal(repr(best_feasible_cum - comb.cum_ensemble_return)).quantize(Decimal("0.000001"))
    assert feasible_regret <= comb.theoretical_regret_bound()

    # Pure unconstrained Hedge strictly satisfies theoretical regret bound vs best single expert
    pure = fme.OnlineHedgeCombiner(
        names,
        learning_rate=0.35,
        reward_scale=0.02,
        turnover_penalty=0.0,
        max_turnover_per_step=1.0,
        min_weight=Decimal("0.000000"),
        max_weight=Decimal("1.000000"),
    )
    for _ in range(35):
        pure.step({"winner": 0.012, "flat": 0.000, "loser": -0.010})
    assert pure.history[-1].cumulative_regret <= pure.theoretical_regret_bound()

    # Drawdown brake triggers monotonically on a sharp drawdown shock
    for _ in range(8):
        rec_dd = comb.step({"winner": -0.025, "flat": -0.025, "loser": -0.025})
    assert rec_dd.drawdown >= Decimal("0.120000")
    assert rec_dd.drawdown_brake_scale == Decimal("0.200000")

    # Fail-closed on NaN return
    with pytest.raises(fme.EnsembleInputError):
        comb.step({"winner": float("nan"), "flat": 0.0, "loser": 0.0})


def test_regime_overlay_scales_directional_and_protects_non_directional():
    base = {
        "dir_a": Decimal("0.300000"),
        "dir_b": Decimal("0.200000"),
        "carry_dn": Decimal("0.300000"),
        "arb_zc": Decimal("0.200000"),
    }
    classes = {
        "dir_a": "directional",
        "dir_b": "directional",
        "carry_dn": "delta_neutral",
        "arb_zc": "zero_collateral",
    }
    prev_dir = Decimal("1.000000")
    for tz, expected_regime in ((0.2, "CALM"), (1.4, "ELEVATED"), (2.4, "TURBULENT"), (3.5, "CRISIS")):
        ov = fme.apply_regime_overlay(base, classes, turbulence_zscore=tz, absorption_ratio_shift=0.0)
        assert ov["regime_state"] == expected_regime
        # Non-directional sleeves NEVER scaled down
        assert ov["deployed_weights"]["carry_dn"] == base["carry_dn"]
        assert ov["deployed_weights"]["arb_zc"] == base["arb_zc"]
        # Directional sleeves scale down monotonically
        assert ov["directional_deployed_weight"] <= prev_dir
        prev_dir = ov["directional_deployed_weight"]
        # Exact weight conservation with cash reserve
        assert ov["gross_deployed_weight"] + ov["cash_reserve_weight"] == Decimal("1.000000")

    # Tighter drawdown brake dominates regime scale
    ov_brake = fme.apply_regime_overlay(base, classes, turbulence_zscore=0.0, drawdown_brake_scale=Decimal("0.250000"))
    assert ov_brake["effective_directional_scale"] == Decimal("0.250000")
    assert ov_brake["deployed_weights"]["dir_a"] == Decimal("0.075000")
    assert ov_brake["deployed_weights"]["carry_dn"] == Decimal("0.300000")
    assert ov_brake["deployed_weights"]["arb_zc"] == Decimal("0.200000")

    # Fail-closed on NaN turbulence
    with pytest.raises(fme.EnsembleInputError):
        fme.apply_regime_overlay(base, classes, turbulence_zscore=float("nan"))


def test_ensemble_causality_prefix_sha256_and_negative_control():
    rng = np.random.default_rng(4155)
    t_len = 130
    names = ("s_trend", "s_mr", "s_carry", "s_arb")
    classes = {
        "s_trend": "directional",
        "s_mr": "directional",
        "s_carry": "delta_neutral",
        "s_arb": "zero_collateral",
    }
    R = np.column_stack([
        rng.normal(0.0005, 0.020, size=t_len),
        rng.normal(0.0002, 0.018, size=t_len),
        rng.normal(0.0004, 0.004, size=t_len),
        rng.normal(0.0003, 0.003, size=t_len),
    ])
    tz = rng.normal(0.5, 1.1, size=t_len)
    ars = rng.normal(0.2, 0.8, size=t_len)

    proof = fme.verify_ensemble_causality(R, names, classes, tz, ars, hrp_window=30, origin="SYNTHETIC_UNIT")
    assert proof["passed"] is True
    assert proof["vacuous"] is False
    assert proof["active_prefix_rows"] > 0
    assert proof["prefix_sha256"] == proof["shuffled_prefix_sha256"]
    assert proof["negative_control_detected"] is True
    assert proof["negative_control_base_sha256"] != proof["negative_control_mutated_sha256"]


# ---------------------------------------------------------------------------
# 5. Unified Snapshot, Zero-Float Wire JSON, SHA-256 Tamper Rejection & Real-Data Smoke
# ---------------------------------------------------------------------------
def test_unified_snapshot_zero_float_and_sha256_tamper_rejection(tmp_path: Path):
    snap = fme.build_frontier_ml_ensemble_snapshot(data_dir=tmp_path, now_ms=1796000000000)
    assert snap["schema"] == "apex.frontier_ml_ensemble.v1"
    assert snap["paper_shadow_only"] is True
    assert snap["live_order_capable"] is False
    assert snap["constitutional"]["all_causal_proofs_passed"] is True
    assert _has_raw_float(snap) is False
    assert fme.verify_frontier_ml_ensemble_snapshot(snap) is True

    # Strict JSON serialization with allow_nan=False
    wire = json.dumps(snap, sort_keys=True, allow_nan=False)
    reloaded = json.loads(wire)
    assert fme.verify_frontier_ml_ensemble_snapshot(reloaded) is True

    # 1. Tampering any metric breaks verification
    t1 = copy.deepcopy(snap)
    t1["frontier_meta_ensemble"]["hrp_allocation"]["shrinkage_intensity"] = "0.999999"
    assert fme.verify_frontier_ml_ensemble_snapshot(t1) is False

    # 2. Tampering schema breaks verification
    t2 = copy.deepcopy(snap)
    t2["schema"] = "apex.fake.v1"
    assert fme.verify_frontier_ml_ensemble_snapshot(t2) is False

    # 3. Injecting raw Python float fails verification even if hash recomputed
    t3 = copy.deepcopy(snap)
    t3["frontier_meta_ensemble"]["hrp_allocation"]["injected_float"] = 0.123
    assert fme.verify_frontier_ml_ensemble_snapshot(t3) is False

    # 4. Tampering causality flag fails verification
    t4 = copy.deepcopy(snap)
    t4["constitutional"]["all_causal_proofs_passed"] = False
    assert fme.verify_frontier_ml_ensemble_snapshot(t4) is False


def test_real_data_lake_pre_holdout_smoke():
    resolved = ffs.resolve_data_dir(None)
    if resolved is None or not (resolved / "universe_ohlcv" / "ETHUSDT.parquet").is_file():
        pytest.skip("Local data/ lake not present in this environment")

    snap = fme.build_frontier_ml_ensemble_snapshot(data_dir=resolved, now_ms=1796000000000)
    assert snap["schema"] == "apex.frontier_ml_ensemble.v1"
    assert snap["data_origin"] == "REAL_DATA_PRE_HOLDOUT"
    assert snap["constitutional"]["sealed_holdouts_respected"] is True
    assert snap["constitutional"]["all_causal_proofs_passed"] is True
    assert _has_raw_float(snap) is False
    assert fme.verify_frontier_ml_ensemble_snapshot(snap) is True

    lake = snap["feature_store"]["data_lake_catalog"]
    assert lake["sealed_m1_oos_untouched"] is True
    assert lake["families_covered_count"] == 7
    assert lake["domains_present"] >= 10

    ml = snap["causal_meta_labeler"]
    assert ml["purged_kfold_isolation"]["passed"] is True
    assert ml["causality_proof"]["passed"] is True
    assert ml["oos_validation"]["n_events_oos"] >= 50

    hrp_w = snap["frontier_meta_ensemble"]["hrp_allocation"]["weights"]
    assert sum((Decimal(v) for v in hrp_w.values()), Decimal("0")) == Decimal("1.000000")
    ov = snap["frontier_meta_ensemble"]["regime_overlay"]
    assert Decimal(ov["gross_deployed_weight"]) + Decimal(ov["cash_reserve_weight"]) == Decimal("1.000000")

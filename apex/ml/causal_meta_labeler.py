"""APEX Wave 41-A (Pure Lane A): López de Prado Triple-Barrier & Purged K-Fold Causal Meta-Labeler.

Implements an institutional, zero-leakage meta-labeling framework in pure Python/NumPy
(zero heavy external ML dependencies beyond ``requirements.lock``):

  1. **Triple-Barrier Labeling** (AFML Ch. 3):
     Profit-take, stop-loss, and vertical time barriers with strictly causal event
     exit bar ``t1``, conservative intrabar stop-first ordering, and realistic
     Hyperliquid round-trip execution costs.
  2. **AFML Average Uniqueness Sample Weights** (AFML Ch. 4):
     Downweights temporally overlapping labels so concurrent trades are not over-counted.
  3. **Purged & Embargoed K-Fold Cross-Validation** (AFML Ch. 7):
     ``purged_kfold_splits(t0, t1, n_splits, embargo_bars)`` drops 100% of training
     events whose ``[t0, t1]`` horizon overlaps any test event, plus a post-test embargo.
  4. **Pure NumPy Meta-Labeling Models + Calibration + Bet-Sizing**:
     * L2-regularized Logistic Regression (damped Newton-Raphson / IRLS)
     * Regularized Gradient-Boosted Decision Stumps (exact Newton leaves)
     * Log-odds blend of both models
     * Inner-purged Platt (sigmoid) and PAVA Isotonic probability calibration
     * Meta bet-sizing: ``clip(2 * P(win) - 1, 0, 1)``
  5. **Deterministic ``prefix_sha256`` Causality Proof + Deliberate Leaky Negative Control**:
     Proves that mutating all prices and features at bars ``>= cut`` leaves every
     earlier meta-prediction bit-identical, while a deliberate leaky negative control
     (unpurged future training / global scaling) FAILS as expected.
  6. **Honest Pre-Holdout Real-Data Validation**:
     Evaluates OOS precision, recall, Brier score, Sharpe delta, and DSR (using
     ``REGISTRY_TRIALS`` from ``apex.trials``) strictly on local pre-holdout data
     (``<= 2024-12-31``; ``data/m1_oos`` and holdout slices are never read).

Constitutional invariants:
  * ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``; zero ``apex.live`` imports.
  * Fail closed on NaN, Inf, non-positive volatility, or invalid intervals ``t1 < t0``.
  * Wire reports emit exact ``Decimal`` strings only (zero raw floats).
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN
from statistics import NormalDist
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex.features.frontier_feature_store import (
    BINANCE_DEV_END,
    SEALED_FROM,
    _fd,
    _load_real_dev_bundle,
    _mutate_suffix,
    _synthetic_fallback_inputs,
    build_unified_feature_matrix,
    extract_price_volatility_features,
    resolve_data_dir,
)
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional flags & constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.causal_meta_labeler.v1"
WAVE: str = "41-A"

# Realistic HL top-10 round-trip execution cost: 2 * (4.5 bp taker + 2.0 bp slippage) = 13.0 bp
DEFAULT_ROUND_TRIP_COST_BPS: float = 13.0

_EPS: float = 1e-12
_PROB_MIN: float = 1e-4
_PROB_MAX: float = 1.0 - 1e-4


class MetaLabelerInputError(ValueError):
    """Fail-closed exception raised on non-finite, leaky, or malformed ML inputs."""


# ---------------------------------------------------------------------------
# Fail-closed validation helpers
# ---------------------------------------------------------------------------
def _require_1d_finite(arr: Any, name: str, *, expected_len: Optional[int] = None) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim != 1 or a.size == 0:
        raise MetaLabelerInputError(f"{name}: must be a non-empty 1D numeric array")
    if expected_len is not None and a.size != expected_len:
        raise MetaLabelerInputError(f"{name}: length {a.size} != expected {expected_len}")
    if not np.all(np.isfinite(a)):
        raise MetaLabelerInputError(f"{name}: contains NaN or Inf (fail closed)")
    return a


def _require_2d_finite(arr: Any, name: str, *, expected_rows: Optional[int] = None) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim != 2 or a.shape[0] == 0 or a.shape[1] == 0:
        raise MetaLabelerInputError(f"{name}: must be a non-empty 2D numeric matrix")
    if expected_rows is not None and a.shape[0] != expected_rows:
        raise MetaLabelerInputError(f"{name}: rows {a.shape[0]} != expected {expected_rows}")
    if not np.all(np.isfinite(a)):
        raise MetaLabelerInputError(f"{name}: contains NaN or Inf (fail closed)")
    return a


def _sigmoid(z: np.ndarray) -> np.ndarray:
    zc = np.clip(np.asarray(z, dtype=np.float64), -35.0, 35.0)
    return 1.0 / (1.0 + np.exp(-zc))


def _logit(p: np.ndarray) -> np.ndarray:
    pc = np.clip(np.asarray(p, dtype=np.float64), _PROB_MIN, _PROB_MAX)
    return np.log(pc / (1.0 - pc))


def _digest_array(a: Any) -> str:
    arr = np.asarray(a, dtype=np.float64)
    finite = np.isfinite(arr)
    z = np.where(finite, arr, 0.0)
    z = np.where(z == 0.0, 0.0, z)
    h = hashlib.sha256()
    h.update(np.ascontiguousarray(finite).tobytes())
    h.update(np.ascontiguousarray(z, dtype="<f8").tobytes())
    h.update(str(arr.shape).encode("ascii"))
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 1. Pure Zero-Leakage Triple-Barrier Labeling (AFML Ch. 3)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TripleBarrierResult:
    """Strictly causal triple-barrier event table."""

    t0: np.ndarray            # Entry decision bar indices (int64)
    t1: np.ndarray            # Causal barrier touch / exit bar indices (int64, t1 > t0)
    sides: np.ndarray         # Primary signal side in {-1, +1} (int64)
    labels: np.ndarray        # Binary meta-label y in {0, 1}: 1 iff net_return > 0 (int64)
    gross_returns: np.ndarray # Directional gross return at touch (float64)
    net_returns: np.ndarray   # Directional net return after round-trip costs (float64)
    barrier_hit: Tuple[str, ...]  # ("profit_take" | "stop_loss" | "vertical")
    uniqueness: np.ndarray    # AFML Ch. 4 average uniqueness sample weights (float64)


def compute_sample_uniqueness(t0: Sequence[int], t1: Sequence[int], n_bars: int) -> np.ndarray:
    """AFML Ch. 4 average uniqueness weight per event over its active span [t0, t1]."""
    s = np.asarray(t0, dtype=np.int64)
    e = np.asarray(t1, dtype=np.int64)
    if s.ndim != 1 or e.ndim != 1 or s.size != e.size:
        raise MetaLabelerInputError("t0 and t1 must be 1D arrays of equal length")
    if s.size == 0:
        return np.zeros(0, dtype=np.float64)
    if np.any(e < s) or np.any(s < 0) or np.any(e >= n_bars):
        raise MetaLabelerInputError("Invalid [t0, t1] bounds for sample uniqueness")

    conc = np.zeros(n_bars + 1, dtype=np.float64)
    np.add.at(conc, s, 1.0)
    np.add.at(conc, e + 1, -1.0)
    conc = np.cumsum(conc)[:-1]
    inv = np.where(conc > 0.0, 1.0 / np.maximum(conc, 1.0), 0.0)
    cs = np.concatenate(([0.0], np.cumsum(inv)))
    uniq = (cs[e + 1] - cs[s]) / np.maximum((e - s + 1).astype(np.float64), 1.0)
    mean_u = float(np.mean(uniq))
    return uniq / mean_u if mean_u > _EPS else np.ones_like(uniq)


def triple_barrier_labels(
    close_px: Any,
    events: Sequence[int],
    sides: Sequence[int],
    volatility: Any,
    *,
    high_px: Any = None,
    low_px: Any = None,
    pt_mult: Optional[float] = 2.0,
    sl_mult: Optional[float] = 1.0,
    max_holding_bars: int = 10,
    cost_bps: float = DEFAULT_ROUND_TRIP_COST_BPS,
) -> TripleBarrierResult:
    """Compute strictly causal triple-barrier meta-labels with conservative stop-first intrabar checks."""
    c = _require_1d_finite(close_px, "close_px")
    if np.any(c <= 0.0):
        raise MetaLabelerInputError("close_px must be strictly > 0")
    n = c.size

    h = None
    l = None
    if high_px is not None or low_px is not None:
        if high_px is None or low_px is None:
            raise MetaLabelerInputError("Provide both high_px and low_px, or neither")
        h = _require_1d_finite(high_px, "high_px", expected_len=n)
        l = _require_1d_finite(low_px, "low_px", expected_len=n)
        if np.any(l <= 0.0) or np.any(h < l):
            raise MetaLabelerInputError("Invalid high_px/low_px bounds")

    ev = np.asarray(events, dtype=np.int64)
    sd = np.asarray(sides, dtype=np.int64)
    if ev.ndim != 1 or sd.ndim != 1 or ev.size != sd.size or ev.size == 0:
        raise MetaLabelerInputError("events and sides must be non-empty 1D arrays of equal length")
    if not np.all((sd == 1) | (sd == -1)):
        raise MetaLabelerInputError("sides must contain only -1 or +1")
    if np.any(ev < 0) or np.any(ev >= n - 1):
        raise MetaLabelerInputError("events must satisfy 0 <= t0 < len(close_px) - 1")

    vol = np.asarray(volatility, dtype=np.float64)
    if vol.ndim != 1 or vol.size == 0:
        raise MetaLabelerInputError("volatility: must be a non-empty 1D numeric array")
    if np.any(np.isinf(vol)):
        raise MetaLabelerInputError("volatility: contains Inf (fail closed)")
    if vol.size == n:
        ev_vol = vol[ev]
    elif vol.size == ev.size:
        ev_vol = vol
    else:
        raise MetaLabelerInputError("volatility must match len(close_px) or len(events)")
    if not np.all(np.isfinite(ev_vol)) or np.any(ev_vol <= 0.0):
        raise MetaLabelerInputError("volatility at event bars must be finite and strictly > 0")

    if isinstance(max_holding_bars, bool) or not isinstance(max_holding_bars, (int, np.integer)) or int(max_holding_bars) < 1:
        raise MetaLabelerInputError("max_holding_bars must be an integer >= 1")
    if not math.isfinite(cost_bps) or cost_bps < 0.0:
        raise MetaLabelerInputError("cost_bps must be finite and >= 0")
    if pt_mult is not None and (not math.isfinite(pt_mult) or pt_mult < 0.0):
        raise MetaLabelerInputError("pt_mult must be None or finite >= 0")
    if sl_mult is not None and (not math.isfinite(sl_mult) or sl_mult < 0.0):
        raise MetaLabelerInputError("sl_mult must be None or finite >= 0")

    cost_frac = float(cost_bps) / 10000.0
    m = ev.size
    t1 = np.empty(m, dtype=np.int64)
    gross = np.empty(m, dtype=np.float64)
    net = np.empty(m, dtype=np.float64)
    labels = np.empty(m, dtype=np.int64)
    hits: List[str] = []

    use_pt = pt_mult is not None and pt_mult > 0.0
    use_sl = sl_mult is not None and sl_mult > 0.0

    for idx in range(m):
        i0 = int(ev[idx])
        side = int(sd[idx])
        entry_px = c[i0]
        sigma = float(ev_vol[idx])
        pt_thr = float(pt_mult) * sigma if use_pt else float("inf")
        sl_thr = -float(sl_mult) * sigma if use_sl else -float("inf")
        end_bar = min(n - 1, i0 + int(max_holding_bars))

        touch_bar = end_bar
        hit_kind = "vertical"
        realized_gross = side * (c[end_bar] / entry_px - 1.0)

        for k in range(i0 + 1, end_bar + 1):
            if h is not None and l is not None:
                if side == 1:
                    adv_ret = l[k] / entry_px - 1.0
                    fav_ret = h[k] / entry_px - 1.0
                else:
                    adv_ret = -(h[k] / entry_px - 1.0)
                    fav_ret = -(l[k] / entry_px - 1.0)
                # Conservative ordering: stop-loss triggers before profit-take on same bar
                if use_sl and adv_ret <= sl_thr:
                    touch_bar = k
                    hit_kind = "stop_loss"
                    realized_gross = sl_thr
                    break
                if use_pt and fav_ret >= pt_thr:
                    touch_bar = k
                    hit_kind = "profit_take"
                    realized_gross = pt_thr
                    break
            else:
                bar_ret = side * (c[k] / entry_px - 1.0)
                if use_sl and bar_ret <= sl_thr:
                    touch_bar = k
                    hit_kind = "stop_loss"
                    realized_gross = bar_ret
                    break
                if use_pt and bar_ret >= pt_thr:
                    touch_bar = k
                    hit_kind = "profit_take"
                    realized_gross = bar_ret
                    break

        t1[idx] = touch_bar
        gross[idx] = realized_gross
        r_net = realized_gross - cost_frac
        net[idx] = r_net
        labels[idx] = 1 if r_net > 0.0 else 0
        hits.append(hit_kind)

    uniq = compute_sample_uniqueness(ev, t1, n)
    return TripleBarrierResult(
        t0=ev,
        t1=t1,
        sides=sd,
        labels=labels,
        gross_returns=gross,
        net_returns=net,
        barrier_hit=tuple(hits),
        uniqueness=uniq,
    )


# ---------------------------------------------------------------------------
# 2. Purged & Embargoed K-Fold Cross-Validation (AFML Ch. 7)
# ---------------------------------------------------------------------------
def purged_kfold_splits(
    t0: Sequence[Any],
    t1: Sequence[Any],
    n_splits: int = 5,
    embargo_bars: int = 0,
) -> List[Tuple[np.ndarray, np.ndarray]]:
    """Chronological Purged & Embargoed K-Fold splits over event intervals [t0, t1].

    For each contiguous chronological test fold:
      1. Purges 100% of training observations whose interval [t0[i], t1[i]] overlaps
         ANY test observation interval [t0[j], t1[j]] (i.e. t0[i] <= t1_test_max AND
         t1[i] >= t0_test_min).
      2. Embargoes any post-test training observation whose start t0[i] falls in
         (t1_test_max, t1_test_max + embargo_bars].
    """
    if isinstance(n_splits, bool) or not isinstance(n_splits, (int, np.integer)) or int(n_splits) < 2:
        raise MetaLabelerInputError("n_splits must be an integer >= 2")
    if isinstance(embargo_bars, bool) or not isinstance(embargo_bars, (int, np.integer)) or int(embargo_bars) < 0:
        raise MetaLabelerInputError("embargo_bars must be a non-negative integer")

    s = _require_1d_finite(t0, "t0")
    e = _require_1d_finite(t1, "t1", expected_len=s.size)
    m = s.size
    if m < int(n_splits):
        raise MetaLabelerInputError(f"Need at least n_splits={n_splits} events (got {m})")
    if np.any(e < s):
        raise MetaLabelerInputError("Every event must satisfy t1 >= t0")

    order = np.lexsort((e, s))
    folds = np.array_split(order, int(n_splits))
    splits: List[Tuple[np.ndarray, np.ndarray]] = []
    emb = float(embargo_bars)

    for test_fold in folds:
        test_idx = np.sort(test_fold.astype(np.int64))
        t_start = float(np.min(s[test_idx]))
        t_end = float(np.max(e[test_idx]))

        train_mask = np.ones(m, dtype=bool)
        train_mask[test_idx] = False

        # Purge: drop every training event whose [t0, t1] overlaps [t_start, t_end]
        overlaps = (s <= t_end) & (e >= t_start)
        train_mask &= ~overlaps

        # Embargo: drop post-test training events starting within embargo_bars after t_end
        if emb > 0.0:
            embargoed = (s > t_end) & (s <= t_end + emb)
            train_mask &= ~embargoed

        train_idx = np.flatnonzero(train_mask).astype(np.int64)
        splits.append((train_idx, test_idx))

    return splits


def verify_purged_kfold_isolation(
    t0: Sequence[Any],
    t1: Sequence[Any],
    splits: Sequence[Tuple[np.ndarray, np.ndarray]],
    embargo_bars: int = 0,
) -> Dict[str, Any]:
    """Mathematically verify zero overlapping [t0, t1] intervals and zero embargo violations."""
    s = _require_1d_finite(t0, "t0")
    e = _require_1d_finite(t1, "t1", expected_len=s.size)
    overlap_violations = 0
    embargo_violations = 0
    disjoint_violations = 0
    total_purged = 0

    for train_idx, test_idx in splits:
        tr = np.asarray(train_idx, dtype=np.int64)
        te = np.asarray(test_idx, dtype=np.int64)
        if np.intersect1d(tr, te).size > 0:
            disjoint_violations += 1
        if te.size == 0:
            continue
        t_start = float(np.min(s[te]))
        t_end = float(np.max(e[te]))
        # Check pairwise exact overlap against every test event AND envelope
        if tr.size > 0:
            tr_s = s[tr]
            tr_e = e[tr]
            bad_ov = np.sum((tr_s <= t_end) & (tr_e >= t_start))
            overlap_violations += int(bad_ov)
            if embargo_bars > 0:
                bad_emb = np.sum((tr_s > t_end) & (tr_s <= t_end + float(embargo_bars)))
                embargo_violations += int(bad_emb)
        total_purged += int(s.size - tr.size - te.size)

    return {
        "passed": bool(overlap_violations == 0 and embargo_violations == 0 and disjoint_violations == 0),
        "n_splits": len(splits),
        "overlap_violations": int(overlap_violations),
        "embargo_violations": int(embargo_violations),
        "disjoint_violations": int(disjoint_violations),
        "total_purged_or_embargoed": int(total_purged),
    }


# ---------------------------------------------------------------------------
# 3. Pure NumPy Regularized Meta-Classifiers, Calibration & Bet-Sizing
# ---------------------------------------------------------------------------
class CausalFeatureScaler:
    """Training-fold-only standardizer with symmetric outlier clipping."""

    def __init__(self, clip_z: float = 6.0) -> None:
        self.clip_z = float(clip_z)
        self.mean_: Optional[np.ndarray] = None
        self.std_: Optional[np.ndarray] = None

    def fit(self, X: np.ndarray) -> "CausalFeatureScaler":
        Xm = _require_2d_finite(X, "X")
        self.mean_ = np.mean(Xm, axis=0)
        sd = np.std(Xm, axis=0, ddof=0)
        self.std_ = np.where(sd > 1e-9, sd, 1.0)
        return self

    def transform(self, X: np.ndarray) -> np.ndarray:
        if self.mean_ is None or self.std_ is None:
            raise MetaLabelerInputError("CausalFeatureScaler must be fitted before transform")
        Xm = _require_2d_finite(X, "X")
        if Xm.shape[1] != self.mean_.size:
            raise MetaLabelerInputError("Feature column count mismatch in transform")
        return np.clip((Xm - self.mean_) / self.std_, -self.clip_z, self.clip_z)

    def fit_transform(self, X: np.ndarray) -> np.ndarray:
        return self.fit(X).transform(X)


class L2LogisticMetaModel:
    """Pure NumPy L2-regularized logistic regression solved via damped Newton-Raphson (IRLS)."""

    def __init__(self, l2_reg: float = 1.0, max_iter: int = 35, tol: float = 1e-7) -> None:
        if not math.isfinite(l2_reg) or l2_reg <= 0.0:
            raise MetaLabelerInputError("l2_reg must be finite and > 0")
        self.l2_reg = float(l2_reg)
        self.max_iter = int(max_iter)
        self.tol = float(tol)
        self.scaler = CausalFeatureScaler()
        self.weights_: Optional[np.ndarray] = None
        self.bias_: float = 0.0
        self.const_prob_: Optional[float] = None

    def fit(self, X: np.ndarray, y: np.ndarray, sample_weight: Optional[np.ndarray] = None) -> "L2LogisticMetaModel":
        Xm = _require_2d_finite(X, "X")
        yv = _require_1d_finite(y, "y", expected_len=Xm.shape[0])
        if not np.all((yv == 0.0) | (yv == 1.0)):
            raise MetaLabelerInputError("y must be binary in {0, 1}")
        n, d = Xm.shape
        if sample_weight is None:
            w = np.full(n, 1.0 / float(n), dtype=np.float64)
        else:
            w = _require_1d_finite(sample_weight, "sample_weight", expected_len=n)
            if np.any(w < 0.0) or float(np.sum(w)) <= 0.0:
                raise MetaLabelerInputError("sample_weight must be non-negative with positive sum")
            w = w / float(np.sum(w))

        base_rate = float(np.dot(w, yv))
        if base_rate <= 1e-6 or base_rate >= 1.0 - 1e-6:
            self.scaler.fit(Xm)
            self.weights_ = np.zeros(d, dtype=np.float64)
            self.bias_ = float(_logit(np.array([np.clip(base_rate, _PROB_MIN, _PROB_MAX)]))[0])
            self.const_prob_ = float(np.clip(base_rate, _PROB_MIN, _PROB_MAX))
            return self

        self.const_prob_ = None
        Xs = self.scaler.fit_transform(Xm)
        Xa = np.hstack([Xs, np.ones((n, 1), dtype=np.float64)])
        theta = np.zeros(d + 1, dtype=np.float64)
        theta[-1] = math.log(base_rate / (1.0 - base_rate))

        reg_vec = np.full(d + 1, self.l2_reg / float(n), dtype=np.float64)
        reg_vec[-1] = 1e-6 / float(n)  # Do not shrink intercept aggressively
        reg_mat = np.diag(reg_vec)

        def _loss(th: np.ndarray) -> float:
            z = Xa @ th
            # Numerically stable log(1 + exp(z)) - y*z
            ll = np.maximum(z, 0.0) - z * yv + np.log1p(np.exp(-np.abs(z)))
            return float(np.dot(w, ll) + 0.5 * np.dot(reg_vec * th, th))

        cur_loss = _loss(theta)
        for _ in range(self.max_iter):
            z = Xa @ theta
            p = _sigmoid(z)
            grad = Xa.T @ (w * (p - yv)) + reg_vec * theta
            r_wt = w * np.maximum(p * (1.0 - p), 1e-6)
            H = (Xa.T * r_wt) @ Xa + reg_mat
            step = np.linalg.solve(H, grad)
            step_norm = float(np.linalg.norm(step))
            if not math.isfinite(step_norm):
                break
            alpha = 1.0
            for _ls in range(12):
                cand = theta - alpha * step
                cand_loss = _loss(cand)
                if cand_loss <= cur_loss + 1e-10:
                    theta = cand
                    cur_loss = cand_loss
                    break
                alpha *= 0.5
            if alpha * step_norm < self.tol:
                break

        self.weights_ = theta[:-1].copy()
        self.bias_ = float(theta[-1])
        return self

    def decision_function(self, X: np.ndarray) -> np.ndarray:
        if self.weights_ is None:
            raise MetaLabelerInputError("L2LogisticMetaModel is not fitted")
        Xs = self.scaler.transform(X)
        return Xs @ self.weights_ + self.bias_

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if self.const_prob_ is not None:
            Xm = _require_2d_finite(X, "X")
            return np.full(Xm.shape[0], self.const_prob_, dtype=np.float64)
        return np.clip(_sigmoid(self.decision_function(X)), _PROB_MIN, _PROB_MAX)


@dataclass(frozen=True)
class _DecisionStump:
    feature_idx: int
    threshold: float
    left_val: float
    right_val: float


class BoostedStumpMetaModel:
    """Pure NumPy regularized gradient-boosted depth-1 decision stumps for binary log-loss."""

    def __init__(
        self,
        n_estimators: int = 35,
        learning_rate: float = 0.08,
        l2_leaf: float = 2.0,
        min_leaf_weight: float = 0.05,
        n_quantiles: int = 12,
    ) -> None:
        self.n_estimators = int(n_estimators)
        self.learning_rate = float(learning_rate)
        self.l2_leaf = float(l2_leaf)
        self.min_leaf_weight = float(min_leaf_weight)
        self.n_quantiles = int(n_quantiles)
        self.init_logit_: float = 0.0
        self.stumps_: List[_DecisionStump] = []
        self.n_features_: int = 0
        self.const_prob_: Optional[float] = None

    def fit(self, X: np.ndarray, y: np.ndarray, sample_weight: Optional[np.ndarray] = None) -> "BoostedStumpMetaModel":
        Xm = _require_2d_finite(X, "X")
        yv = _require_1d_finite(y, "y", expected_len=Xm.shape[0])
        if not np.all((yv == 0.0) | (yv == 1.0)):
            raise MetaLabelerInputError("y must be binary in {0, 1}")
        n, d = Xm.shape
        self.n_features_ = d
        self.stumps_ = []

        if sample_weight is None:
            w = np.ones(n, dtype=np.float64)
        else:
            w = _require_1d_finite(sample_weight, "sample_weight", expected_len=n)
            if np.any(w < 0.0) or float(np.sum(w)) <= 0.0:
                raise MetaLabelerInputError("sample_weight must be non-negative with positive sum")
            w = w * (float(n) / float(np.sum(w)))

        total_w = float(np.sum(w))
        base_rate = float(np.dot(w, yv)) / total_w
        if base_rate <= 1e-6 or base_rate >= 1.0 - 1e-6:
            self.const_prob_ = float(np.clip(base_rate, _PROB_MIN, _PROB_MAX))
            self.init_logit_ = float(_logit(np.array([self.const_prob_]))[0])
            return self

        self.const_prob_ = None
        self.init_logit_ = math.log(base_rate / (1.0 - base_rate))
        F = np.full(n, self.init_logit_, dtype=np.float64)

        # Precompute deterministic quantile thresholds per feature
        q_grid = np.linspace(0.10, 0.90, self.n_quantiles)
        cand_thresholds: List[np.ndarray] = []
        for j in range(d):
            col = Xm[:, j]
            if float(np.ptp(col)) <= 1e-12:
                cand_thresholds.append(np.empty(0, dtype=np.float64))
            else:
                cand_thresholds.append(np.unique(np.quantile(col, q_grid)))

        min_w = self.min_leaf_weight * total_w
        lam = self.l2_leaf

        for _ in range(self.n_estimators):
            p = _sigmoid(F)
            g = w * (yv - p)                      # negative gradient
            h = w * np.maximum(p * (1.0 - p), 1e-5)  # Hessian
            G_tot = float(np.sum(g))
            H_tot = float(np.sum(h))
            base_score = (G_tot * G_tot) / (H_tot + lam)

            best_gain = 1e-9
            best_stump: Optional[_DecisionStump] = None

            for j in range(d):
                thrs = cand_thresholds[j]
                if thrs.size == 0:
                    continue
                col = Xm[:, j]
                for thr in thrs:
                    left = col <= thr
                    wl = float(np.sum(w[left]))
                    wr = total_w - wl
                    if wl < min_w or wr < min_w:
                        continue
                    Gl = float(np.sum(g[left]))
                    Hl = float(np.sum(h[left]))
                    Gr = G_tot - Gl
                    Hr = H_tot - Hl
                    gain = (Gl * Gl) / (Hl + lam) + (Gr * Gr) / (Hr + lam) - base_score
                    if gain > best_gain:
                        best_gain = gain
                        vl = float(np.clip(Gl / (Hl + lam), -3.0, 3.0))
                        vr = float(np.clip(Gr / (Hr + lam), -3.0, 3.0))
                        best_stump = _DecisionStump(j, float(thr), vl, vr)

            if best_stump is None:
                break
            self.stumps_.append(best_stump)
            left = Xm[:, best_stump.feature_idx] <= best_stump.threshold
            F = F + self.learning_rate * np.where(left, best_stump.left_val, best_stump.right_val)

        return self

    def decision_function(self, X: np.ndarray) -> np.ndarray:
        Xm = _require_2d_finite(X, "X")
        if Xm.shape[1] != self.n_features_:
            raise MetaLabelerInputError("Feature column count mismatch in BoostedStumpMetaModel")
        F = np.full(Xm.shape[0], self.init_logit_, dtype=np.float64)
        for st in self.stumps_:
            left = Xm[:, st.feature_idx] <= st.threshold
            F = F + self.learning_rate * np.where(left, st.left_val, st.right_val)
        return F

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        if self.const_prob_ is not None:
            Xm = _require_2d_finite(X, "X")
            return np.full(Xm.shape[0], self.const_prob_, dtype=np.float64)
        return np.clip(_sigmoid(self.decision_function(X)), _PROB_MIN, _PROB_MAX)


class PlattCalibrator:
    """1D L2-regularized Platt (sigmoid) probability calibrator."""

    def __init__(self, l2_reg: float = 0.5) -> None:
        self._model = L2LogisticMetaModel(l2_reg=l2_reg, max_iter=30)

    def fit(self, raw_probs: np.ndarray, y: np.ndarray, sample_weight: Optional[np.ndarray] = None) -> "PlattCalibrator":
        p = _require_1d_finite(raw_probs, "raw_probs")
        logits = _logit(p).reshape(-1, 1)
        self._model.fit(logits, y, sample_weight=sample_weight)
        return self

    def transform(self, raw_probs: np.ndarray) -> np.ndarray:
        p = _require_1d_finite(raw_probs, "raw_probs")
        return np.clip(self._model.predict_proba(_logit(p).reshape(-1, 1)), _PROB_MIN, _PROB_MAX)


class IsotonicCalibrator:
    """Exact Pool-Adjacent-Violators Algorithm (PAVA) monotonic probability calibrator."""

    def __init__(self) -> None:
        self.x_knots_: Optional[np.ndarray] = None
        self.y_knots_: Optional[np.ndarray] = None

    def fit(self, raw_probs: np.ndarray, y: np.ndarray, sample_weight: Optional[np.ndarray] = None) -> "IsotonicCalibrator":
        p = _require_1d_finite(raw_probs, "raw_probs")
        yv = _require_1d_finite(y, "y", expected_len=p.size)
        w = np.ones(p.size, dtype=np.float64) if sample_weight is None else _require_1d_finite(sample_weight, "sample_weight", expected_len=p.size)
        order = np.argsort(p, kind="mergesort")
        ps = p[order]
        ys = yv[order]
        ws = np.maximum(w[order], 1e-9)

        # PAVA block stack: [sum_w, sum_wy, x_min, x_max]
        blocks: List[List[float]] = []
        for xi, yi, wi in zip(ps, ys, ws):
            blocks.append([float(wi), float(wi * yi), float(xi), float(xi)])
            while len(blocks) >= 2:
                prev_mean = blocks[-2][1] / blocks[-2][0]
                cur_mean = blocks[-1][1] / blocks[-1][0]
                if prev_mean <= cur_mean:
                    break
                b_cur = blocks.pop()
                blocks[-1][0] += b_cur[0]
                blocks[-1][1] += b_cur[1]
                blocks[-1][3] = b_cur[3]

        xs: List[float] = []
        yvals: List[float] = []
        for bw, bwy, xmin, xmax in blocks:
            val = float(np.clip(bwy / bw, _PROB_MIN, _PROB_MAX))
            xs.append(0.5 * (xmin + xmax))
            yvals.append(val)
        self.x_knots_ = np.asarray(xs, dtype=np.float64)
        self.y_knots_ = np.asarray(yvals, dtype=np.float64)
        return self

    def transform(self, raw_probs: np.ndarray) -> np.ndarray:
        if self.x_knots_ is None or self.y_knots_ is None:
            raise MetaLabelerInputError("IsotonicCalibrator must be fitted before transform")
        p = _require_1d_finite(raw_probs, "raw_probs")
        return np.clip(np.interp(p, self.x_knots_, self.y_knots_), _PROB_MIN, _PROB_MAX)


def compute_bet_size(prob: Any) -> np.ndarray:
    """AFML bet-sizing map: clip(2 * P(win) - 1, 0, 1). Strictly fails closed on NaN/Inf."""
    p = np.asarray(prob, dtype=np.float64)
    if not np.all(np.isfinite(p)):
        raise MetaLabelerInputError("prob contains NaN or Inf (fail closed)")
    if np.any((p < 0.0) | (p > 1.0)):
        raise MetaLabelerInputError("prob must lie in [0, 1]")
    return np.clip(2.0 * p - 1.0, 0.0, 1.0)


def compute_bet_size_decimal(prob: Decimal) -> Decimal:
    """Exact Decimal bet-sizing: clip(2 * P(win) - 1, 0, 1) quantized to 6 decimal places."""
    if not isinstance(prob, Decimal) or not prob.is_finite():
        raise MetaLabelerInputError("prob must be a finite Decimal")
    if prob < Decimal("0") or prob > Decimal("1"):
        raise MetaLabelerInputError("prob must lie in [0, 1]")
    raw = Decimal("2") * prob - Decimal("1")
    clamped = max(Decimal("0"), min(Decimal("1"), raw))
    return clamped.quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN)


class CausalMetaLabeler:
    """End-to-end pure-NumPy meta-labeling filter with inner-purged calibration and bet-sizing."""

    def __init__(
        self,
        *,
        model_type: str = "blend",
        calibration: str = "platt",
        l2_reg: float = 2.0,
        n_stumps: int = 30,
        learning_rate: float = 0.08,
        min_calib_samples: int = 24,
    ) -> None:
        if model_type not in ("l2_logistic", "boosted_stumps", "blend"):
            raise MetaLabelerInputError(f"Unsupported model_type: {model_type}")
        if calibration not in ("platt", "isotonic", "none"):
            raise MetaLabelerInputError(f"Unsupported calibration: {calibration}")
        self.model_type = model_type
        self.calibration = calibration
        self.l2_reg = float(l2_reg)
        self.n_stumps = int(n_stumps)
        self.learning_rate = float(learning_rate)
        self.min_calib_samples = int(min_calib_samples)
        self._lr: Optional[L2LogisticMetaModel] = None
        self._gb: Optional[BoostedStumpMetaModel] = None
        self._calibrator: Optional[Any] = None

    def _fit_base(
        self,
        X: np.ndarray,
        y: np.ndarray,
        w: Optional[np.ndarray],
    ) -> Tuple[Optional[L2LogisticMetaModel], Optional[BoostedStumpMetaModel]]:
        lr = None
        gb = None
        if self.model_type in ("l2_logistic", "blend"):
            lr = L2LogisticMetaModel(l2_reg=self.l2_reg).fit(X, y, sample_weight=w)
        if self.model_type in ("boosted_stumps", "blend"):
            gb = BoostedStumpMetaModel(
                n_estimators=self.n_stumps,
                learning_rate=self.learning_rate,
            ).fit(X, y, sample_weight=w)
        return lr, gb

    @staticmethod
    def _predict_base_raw(
        X: np.ndarray,
        lr: Optional[L2LogisticMetaModel],
        gb: Optional[BoostedStumpMetaModel],
    ) -> np.ndarray:
        if lr is not None and gb is not None:
            # Blend in log-odds space for sharp probability combination
            z = 0.5 * _logit(lr.predict_proba(X)) + 0.5 * _logit(gb.predict_proba(X))
            return np.clip(_sigmoid(z), _PROB_MIN, _PROB_MAX)
        if lr is not None:
            return lr.predict_proba(X)
        if gb is not None:
            return gb.predict_proba(X)
        raise MetaLabelerInputError("CausalMetaLabeler base models not fitted")

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        *,
        sample_weight: Optional[np.ndarray] = None,
        t0: Optional[Sequence[int]] = None,
        t1: Optional[Sequence[int]] = None,
        embargo_bars: int = 0,
    ) -> "CausalMetaLabeler":
        Xm = _require_2d_finite(X, "X")
        yv = _require_1d_finite(y, "y", expected_len=Xm.shape[0])
        w = None if sample_weight is None else _require_1d_finite(sample_weight, "sample_weight", expected_len=Xm.shape[0])

        # Fit base estimators on the full training fold
        self._lr, self._gb = self._fit_base(Xm, yv, w)
        self._calibrator = None

        # Fit calibrator strictly on inner-purged OOF raw probabilities (never raw in-sample!)
        if self.calibration != "none" and Xm.shape[0] >= self.min_calib_samples and np.unique(yv).size == 2:
            if t0 is not None and t1 is not None:
                inner_t0 = np.asarray(t0, dtype=np.float64)
                inner_t1 = np.asarray(t1, dtype=np.float64)
            else:
                inner_t0 = np.arange(Xm.shape[0], dtype=np.float64)
                inner_t1 = inner_t0.copy()
            inner_splits = purged_kfold_splits(inner_t0, inner_t1, n_splits=3, embargo_bars=embargo_bars)
            oof_raw = np.full(Xm.shape[0], np.nan, dtype=np.float64)
            for tr_i, te_i in inner_splits:
                if tr_i.size < 8 or te_i.size == 0 or np.unique(yv[tr_i]).size < 2:
                    continue
                lr_i, gb_i = self._fit_base(Xm[tr_i], yv[tr_i], None if w is None else w[tr_i])
                oof_raw[te_i] = self._predict_base_raw(Xm[te_i], lr_i, gb_i)
            valid = np.isfinite(oof_raw)
            if int(np.sum(valid)) >= 12 and np.unique(yv[valid]).size == 2:
                cal_w = None if w is None else w[valid]
                if self.calibration == "platt":
                    self._calibrator = PlattCalibrator().fit(oof_raw[valid], yv[valid], sample_weight=cal_w)
                elif self.calibration == "isotonic":
                    self._calibrator = IsotonicCalibrator().fit(oof_raw[valid], yv[valid], sample_weight=cal_w)

        return self

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        raw = self._predict_base_raw(X, self._lr, self._gb)
        if self._calibrator is not None:
            return np.clip(self._calibrator.transform(raw), _PROB_MIN, _PROB_MAX)
        return raw

    def predict_bet_size(self, X: np.ndarray) -> np.ndarray:
        return compute_bet_size(self.predict_proba(X))


# ---------------------------------------------------------------------------
# 4. Online Expanding-Window Causal Meta-Predictor & prefix_sha256 Proof
# ---------------------------------------------------------------------------
def causal_online_meta_predict(
    X_events: np.ndarray,
    tb: TripleBarrierResult,
    *,
    min_train_events: int = 24,
    embargo_bars: int = 2,
    refit_every: int = 5,
    model_type: str = "blend",
    calibration: str = "platt",
) -> Tuple[np.ndarray, np.ndarray]:
    """Strictly causal expanding-window meta-prediction.

    At event ``i`` occurring at bar ``t0[i]``, the model trains EXCLUSIVELY on prior
    events ``j`` whose exit barrier ALREADY COMPLETED before ``t0[i] - embargo_bars``:
        ``t1[j] + embargo_bars < t0[i]``.
    Thus no future price or unfinished label can ever leak into ``p_win[i]``.
    """
    Xm = _require_2d_finite(X_events, "X_events", expected_rows=tb.t0.size)
    m = Xm.shape[0]
    probs = np.full(m, np.nan, dtype=np.float64)
    bets = np.full(m, np.nan, dtype=np.float64)

    order = np.argsort(tb.t0, kind="mergesort")
    cached_model: Optional[CausalMetaLabeler] = None
    last_train_count = -1

    for step_idx, idx in enumerate(order):
        cur_t0 = int(tb.t0[idx])
        eligible = np.flatnonzero(tb.t1 + int(embargo_bars) < cur_t0)
        if eligible.size < int(min_train_events):
            continue
        if np.unique(tb.labels[eligible]).size < 2:
            p_const = float(np.clip(np.mean(tb.labels[eligible]), _PROB_MIN, _PROB_MAX))
            probs[idx] = p_const
            bets[idx] = float(compute_bet_size(np.array([p_const]))[0])
            continue

        if cached_model is None or (step_idx % max(1, int(refit_every)) == 0 and eligible.size != last_train_count):
            # Strictly causal uniqueness computed ONLY over completed eligible training events (< cur_t0)
            local_w = compute_sample_uniqueness(tb.t0[eligible], tb.t1[eligible], cur_t0)
            cached_model = CausalMetaLabeler(
                model_type=model_type,
                calibration=calibration,
                n_stumps=15,
            ).fit(
                Xm[eligible],
                tb.labels[eligible].astype(np.float64),
                sample_weight=local_w,
                t0=tb.t0[eligible],
                t1=tb.t1[eligible],
                embargo_bars=embargo_bars,
            )
            last_train_count = int(eligible.size)

        p_val = float(cached_model.predict_proba(Xm[idx:idx + 1])[0])
        probs[idx] = p_val
        bets[idx] = float(compute_bet_size(np.array([p_val]))[0])

    return probs, bets


def _leaky_global_meta_predict(X_events: np.ndarray, tb: TripleBarrierResult) -> np.ndarray:
    """Deliberate leaky negative control: fits on full timeline including future labels & global scaling."""
    Xm = _require_2d_finite(X_events, "X_events", expected_rows=tb.t0.size)
    model = L2LogisticMetaModel(l2_reg=1.0).fit(Xm, tb.labels.astype(np.float64))
    return model.predict_proba(Xm)


def verify_meta_labeler_causality(
    open_px: np.ndarray,
    high_px: np.ndarray,
    low_px: np.ndarray,
    close_px: np.ndarray,
    *,
    cut_frac: float = 0.65,
    max_holding_bars: int = 8,
    embargo_bars: int = 2,
    seed: int = 4121,
    origin: str = "SYNTHETIC",
) -> Dict[str, Any]:
    """Prove mutating all bars >= cut leaves every earlier online meta-prediction bit-identical,
    while the deliberate leaky negative control FAILS (prefix digest changes)."""
    c = _require_1d_finite(close_px, "close_px")
    n = c.size
    cut = max(70, min(n - max_holding_bars - 5, int(n * cut_frac)))

    def _run_pipeline(o_a: np.ndarray, h_a: np.ndarray, l_a: np.ndarray, c_a: np.ndarray) -> Tuple[TripleBarrierResult, np.ndarray, np.ndarray]:
        f1 = extract_price_volatility_features(o_a, h_a, l_a, c_a)
        rv_daily = np.where(np.isfinite(f1["rv_garman_klass_14"]), f1["rv_garman_klass_14"] / math.sqrt(365.0), np.nan)
        roc5 = f1["roc_5"]
        roc20 = f1["roc_20"]
        er14 = f1["kaufman_er_14"]
        tp20 = f1["trend_persistence_20"]
        vov = f1["vol_of_vol_14"]

        ev_list: List[int] = []
        side_list: List[int] = []
        feat_rows: List[List[float]] = []
        for i in range(32, n - 1, 2):
            vals = (rv_daily[i], roc5[i], roc20[i], er14[i], tp20[i], vov[i])
            if not all(math.isfinite(v) for v in vals) or rv_daily[i] <= 1e-6:
                continue
            side = 1 if roc20[i] >= 0.0 else -1
            ev_list.append(i)
            side_list.append(side)
            feat_rows.append([rv_daily[i], roc5[i] * side, roc20[i] * side, er14[i], tp20[i] * side, vov[i]])

        X_ev = np.asarray(feat_rows, dtype=np.float64)
        tb = triple_barrier_labels(
            c_a,
            ev_list,
            side_list,
            rv_daily,
            high_px=h_a,
            low_px=l_a,
            pt_mult=1.0,
            sl_mult=1.0,
            max_holding_bars=max_holding_bars,
        )
        probs, bets = causal_online_meta_predict(
            X_ev, tb, min_train_events=16, embargo_bars=embargo_bars, refit_every=6
        )
        return tb, X_ev, np.column_stack([probs, bets])

    tb_base, X_base, out_base = _run_pipeline(open_px, high_px, low_px, close_px)

    # Mutate strictly rows >= cut (preserving valid positive OHLC relationships)
    o_m = _mutate_suffix(open_px, cut, seed + 1, preserve_positive=True)
    h_m = _mutate_suffix(high_px, cut, seed + 2, preserve_positive=True)
    l_m = _mutate_suffix(low_px, cut, seed + 3, preserve_positive=True)
    c_m = _mutate_suffix(close_px, cut, seed + 4, preserve_positive=True)
    h_m = np.maximum.reduce([o_m, h_m, l_m, c_m])
    l_m = np.minimum.reduce([o_m, h_m, l_m, c_m])

    tb_mut, X_mut, out_mut = _run_pipeline(o_m, h_m, l_m, c_m)

    # Events whose decision bar t0 < cut AND whose historical inputs are strictly < cut
    pre_base = np.flatnonzero(tb_base.t0 < cut)
    pre_mut = np.flatnonzero(tb_mut.t0 < cut)
    d0 = _digest_array(out_base[pre_base])
    d1 = _digest_array(out_mut[pre_mut])

    # Deliberate leaky negative control: global in-sample fit over full timeline -> prefix changes!
    nc0 = _digest_array(_leaky_global_meta_predict(X_base, tb_base)[pre_base])
    nc1 = _digest_array(_leaky_global_meta_predict(X_mut, tb_mut)[pre_mut])
    neg_detected = nc0 != nc1

    active = int(np.sum(np.isfinite(out_base[pre_base, 0])))
    vacuous = active == 0

    return {
        "passed": bool(d0 == d1 and neg_detected and not vacuous),
        "cut_bar": int(cut),
        "total_bars": int(n),
        "prefix_events": int(pre_base.size),
        "active_prefix_predictions": active,
        "prefix_sha256": d0,
        "shuffled_prefix_sha256": d1,
        "vacuous": bool(vacuous),
        "negative_control_detected": bool(neg_detected),
        "negative_control_base_sha256": nc0,
        "negative_control_mutated_sha256": nc1,
        "proof_input_origin": origin,
    }


# ---------------------------------------------------------------------------
# 5. Research Metrics & Honest Real-Data Pre-Holdout Development Validation
# ---------------------------------------------------------------------------
def _sharpe(returns: np.ndarray, trades_per_year: float) -> Optional[float]:
    r = np.asarray(returns, dtype=np.float64)
    r = r[np.isfinite(r)]
    if r.size < 4:
        return None
    sd = float(np.std(r, ddof=1))
    if not math.isfinite(sd) or sd <= _EPS:
        return None
    return float(np.mean(r) / sd * math.sqrt(max(trades_per_year, 1.0)))


def _profit_factor(returns: np.ndarray) -> Optional[float]:
    r = np.asarray(returns, dtype=np.float64)
    r = r[np.isfinite(r)]
    if r.size == 0:
        return None
    wins = float(np.sum(r[r > 0.0]))
    losses = float(-np.sum(r[r < 0.0]))
    if losses <= _EPS:
        return None if wins <= _EPS else 99.0
    return wins / losses


def _deflated_sharpe(returns: np.ndarray, n_trials: int) -> Optional[float]:
    """Deflated Sharpe probability (Bailey & López de Prado) using firm-wide REGISTRY_TRIALS."""
    r = np.asarray(returns, dtype=np.float64)
    r = r[np.isfinite(r)]
    n = r.size
    if n < 15:
        return None
    sd = float(np.std(r, ddof=1))
    if sd <= _EPS or not math.isfinite(sd):
        return None
    sr = float(np.mean(r) / sd)
    c = r - np.mean(r)
    m2 = float(np.mean(c ** 2))
    skew = float(np.mean(c ** 3) / (m2 ** 1.5)) if m2 > _EPS else 0.0
    kurt = float(np.mean(c ** 4) / (m2 ** 2)) if m2 > _EPS else 3.0
    nd = NormalDist()
    gamma = 0.5772156649
    trials = max(2, int(n_trials))
    z_max = (1.0 - gamma) * nd.inv_cdf(1.0 - 1.0 / trials) + gamma * nd.inv_cdf(1.0 - 1.0 / (trials * math.e))
    sr0 = z_max / math.sqrt(n - 1.0)
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom <= _EPS:
        return None
    return float(nd.cdf((sr - sr0) * math.sqrt(n - 1.0) / math.sqrt(denom)))


def run_purged_kfold_meta_cv(
    X: np.ndarray,
    tb: TripleBarrierResult,
    *,
    n_splits: int = 5,
    embargo_bars: int = 5,
    model_type: str = "blend",
    calibration: str = "platt",
    min_train: int = 20,
    periods_per_year: float = 73.0,
) -> Dict[str, Any]:
    """Run Purged & Embargoed K-Fold CV and compute honest before-vs-after OOS metrics."""
    Xm = _require_2d_finite(X, "X", expected_rows=tb.t0.size)
    splits = purged_kfold_splits(tb.t0, tb.t1, n_splits=n_splits, embargo_bars=embargo_bars)
    isolation = verify_purged_kfold_isolation(tb.t0, tb.t1, splits, embargo_bars=embargo_bars)
    if not isolation["passed"]:
        raise MetaLabelerInputError("Purged K-Fold isolation invariant failed")

    m = Xm.shape[0]
    oos_prob = np.full(m, np.nan, dtype=np.float64)
    y = tb.labels.astype(np.float64)

    for tr, te in splits:
        if tr.size < int(min_train) or te.size == 0 or np.unique(y[tr]).size < 2:
            continue
        # Compute uniqueness strictly within training fold so test event spans never leak into training weights
        fold_n_bars = int(np.max(tb.t1[tr])) + 1
        fold_w = compute_sample_uniqueness(tb.t0[tr], tb.t1[tr], fold_n_bars)
        model = CausalMetaLabeler(model_type=model_type, calibration=calibration).fit(
            Xm[tr],
            y[tr],
            sample_weight=fold_w,
            t0=tb.t0[tr],
            t1=tb.t1[tr],
            embargo_bars=embargo_bars,
        )
        oos_prob[te] = model.predict_proba(Xm[te])

    valid = np.isfinite(oos_prob)
    if not np.any(valid):
        raise MetaLabelerInputError("No valid OOS predictions produced by purged K-Fold CV")

    yv = y[valid]
    pv = oos_prob[valid]
    rv = tb.net_returns[valid]
    bets = compute_bet_size(pv)

    # Filter decision: take trade when P(win) > 0.50 (equivalently bet_size > 0)
    taken = bets > 0.0
    n_oos = int(np.sum(valid))
    n_taken = int(np.sum(taken))
    n_pos_true = int(np.sum(yv == 1.0))

    base_precision = float(np.mean(yv))
    base_recall = 1.0 if n_pos_true > 0 else 0.0
    base_mean_r = float(np.mean(rv))
    base_sharpe = _sharpe(rv, periods_per_year)
    base_pf = _profit_factor(rv)

    tp = int(np.sum(taken & (yv == 1.0)))
    meta_precision = float(tp / n_taken) if n_taken > 0 else None
    meta_recall = float(tp / n_pos_true) if n_pos_true > 0 else None
    meta_f1 = (
        float(2.0 * meta_precision * meta_recall / (meta_precision + meta_recall))
        if (meta_precision is not None and meta_recall is not None and (meta_precision + meta_recall) > _EPS)
        else None
    )
    brier = float(np.mean((pv - yv) ** 2))

    # Bet-sized portfolio stream across all OOS decision opportunities (0 return when filtered out)
    sized_returns = bets * rv
    meta_mean_r = float(np.mean(rv[taken])) if n_taken > 0 else None
    meta_sharpe = _sharpe(sized_returns, periods_per_year)
    meta_pf = _profit_factor(sized_returns[sized_returns != 0.0]) if n_taken > 0 else None
    sharpe_delta = (
        float(meta_sharpe - base_sharpe)
        if (meta_sharpe is not None and base_sharpe is not None)
        else None
    )
    precision_delta = float(meta_precision - base_precision) if meta_precision is not None else None
    dsr_meta = _deflated_sharpe(sized_returns, REGISTRY_TRIALS)

    return {
        "oos_probabilities": oos_prob,
        "oos_bet_sizes": np.where(valid, compute_bet_size(np.where(valid, oos_prob, 0.5)), np.nan),
        "isolation_audit": isolation,
        "metrics_decimal": {
            "n_events_oos": n_oos,
            "n_taken": n_taken,
            "take_rate": _fd(n_taken / max(n_oos, 1), 6),
            "brier_score": _fd(brier, 6),
            "baseline_precision": _fd(base_precision, 6),
            "baseline_recall": _fd(base_recall, 6),
            "baseline_mean_net_return": _fd(base_mean_r, 6),
            "baseline_oos_sharpe": _fd(base_sharpe, 6),
            "baseline_profit_factor": _fd(base_pf, 6),
            "meta_precision": _fd(meta_precision, 6),
            "meta_recall": _fd(meta_recall, 6),
            "meta_f1": _fd(meta_f1, 6),
            "meta_mean_net_return": _fd(meta_mean_r, 6),
            "meta_oos_sharpe": _fd(meta_sharpe, 6),
            "meta_profit_factor": _fd(meta_pf, 6),
            "precision_delta": _fd(precision_delta, 6),
            "sharpe_delta": _fd(sharpe_delta, 6),
            "meta_dsr": _fd(dsr_meta, 6),
            "registry_trials": int(REGISTRY_TRIALS),
        },
    }


def run_real_data_meta_validation(
    *,
    data_dir: Any = None,
    symbol: str = "ETH",
    benchmark: str = "BTC",
    n_splits: int = 5,
    embargo_bars: int = 5,
    max_holding_bars: int = 10,
    _preloaded_bundle: Optional[Mapping[str, Any]] = None,
    _preloaded_feat_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Run honest pre-holdout (<= 2024-12-31) real-data validation of the causal meta-labeler."""
    if _preloaded_bundle is not None:
        bundle = dict(_preloaded_bundle)
    else:
        resolved = resolve_data_dir(data_dir)
        bundle = _load_real_dev_bundle(resolved, symbol=symbol, benchmark=benchmark, dev_end=BINANCE_DEV_END)
    if bundle is not None:
        origin = "REAL_DATA_PRE_HOLDOUT"
        inp = bundle["inputs"]
        sym_u = bundle["symbol"]
    else:
        origin = "SYNTHETIC_FALLBACK"
        inp = _synthetic_fallback_inputs(n=260, seed=4129)
        sym_u = symbol.upper()

    feat_df = _preloaded_feat_df if _preloaded_feat_df is not None else build_unified_feature_matrix(**dict(inp))
    o = np.asarray(inp["open_px"], dtype=np.float64)
    h = np.asarray(inp["high_px"], dtype=np.float64)
    l = np.asarray(inp["low_px"], dtype=np.float64)
    c = np.asarray(inp["close_px"], dtype=np.float64)

    # Fixed a-priori causal primary trend signal: sign(roc_20) sampled every 3 bars
    selected_cols = [
        "rv_garman_klass_14",
        "vol_of_vol_14",
        "kaufman_er_14",
        "roc_5",
        "roc_20",
        "trend_persistence_20",
        "l2_imbalance",
        "microprice_skew",
        "volume_clock_spike",
        "funding_zscore",
        "funding_cap_proximity",
        "oi_to_volume_crowding",
        "vrp_spread",
        "vol_term_structure_slope",
        "btc_beta",
        "turbulence_zscore",
        "absorption_ratio_shift",
    ]
    rv_daily = feat_df["rv_garman_klass_14"].to_numpy(dtype=np.float64) / math.sqrt(365.0)
    roc20 = feat_df["roc_20"].to_numpy(dtype=np.float64)

    events: List[int] = []
    sides: List[int] = []
    X_rows: List[np.ndarray] = []
    n = c.size
    for i in range(62, n - 1, 3):
        if not math.isfinite(rv_daily[i]) or rv_daily[i] <= 1e-6 or not math.isfinite(roc20[i]):
            continue
        row = feat_df.iloc[i][selected_cols].to_numpy(dtype=np.float64)
        # Replace any optional sparse NaN in early warmup cleanly with 0.0 (strictly finite)
        row = np.where(np.isfinite(row), row, 0.0)
        side = 1 if roc20[i] >= 0.0 else -1
        events.append(i)
        sides.append(side)
        X_rows.append(row)

    X_ev = np.asarray(X_rows, dtype=np.float64)
    tb = triple_barrier_labels(
        c,
        events,
        sides,
        rv_daily,
        high_px=h,
        low_px=l,
        pt_mult=1.0,
        sl_mult=1.0,
        max_holding_bars=max_holding_bars,
        cost_bps=DEFAULT_ROUND_TRIP_COST_BPS,
    )
    cv = run_purged_kfold_meta_cv(
        X_ev,
        tb,
        n_splits=n_splits,
        embargo_bars=embargo_bars,
        model_type="blend",
        calibration="platt",
        min_train=16,
        periods_per_year=365.0 / 3.0,
    )
    proof = verify_meta_labeler_causality(
        o,
        h,
        l,
        c,
        max_holding_bars=min(max_holding_bars, 8),
        embargo_bars=2,
        origin=origin,
    )

    barrier_counts = {
        "profit_take": sum(1 for b in tb.barrier_hit if b == "profit_take"),
        "stop_loss": sum(1 for b in tb.barrier_hit if b == "stop_loss"),
        "vertical": sum(1 for b in tb.barrier_hit if b == "vertical"),
    }

    return {
        "schema": SCHEMA,
        "wave": WAVE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "data_origin": origin,
        "symbol": sym_u,
        "dev_window_end": BINANCE_DEV_END.strftime("%Y-%m-%d"),
        "sealed_from": SEALED_FROM,
        "cost_bps_round_trip": _fd(DEFAULT_ROUND_TRIP_COST_BPS, 2),
        "n_splits": int(n_splits),
        "embargo_bars": int(embargo_bars),
        "max_holding_bars": int(max_holding_bars),
        "feature_count": len(selected_cols),
        "barrier_counts": barrier_counts,
        "mean_sample_uniqueness": _fd(float(np.mean(tb.uniqueness)), 6),
        "purged_kfold_isolation": cv["isolation_audit"],
        "oos_validation": cv["metrics_decimal"],
        "causality_proof": proof,
    }

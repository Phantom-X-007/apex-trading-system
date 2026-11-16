"""Overfitting diagnostics: CSCV PBO, combinatorial purged CV splits, Monte-Carlo, plateau selection."""
from __future__ import annotations

import itertools
import math
from typing import Dict, Iterator, List, Sequence, Tuple

import numpy as np
import pandas as pd


# --------------------------------------------------------------------------- PBO (CSCV)
def pbo_cscv(perf: np.ndarray, n_splits: int = 16, metric=None) -> Dict[str, float]:
    """Probability of Backtest Overfitting (Bailey, Borwein, López de Prado, Zhu 2015).

    perf : T×N matrix of per-period returns for N candidate configurations.
    Splits rows into S blocks; for every combination of S/2 blocks as IS, the IS-best config's
    relative rank OOS gives ω; λ = logit(ω). PBO = P(λ ≤ 0).
    """
    metric = metric or (lambda x: x.mean(axis=0) / (x.std(axis=0, ddof=1) + 1e-12))
    T, N = perf.shape
    S = n_splits - n_splits % 2
    blocks = np.array_split(np.arange(T), S)
    lambdas = []
    degradation = []
    for combo in itertools.combinations(range(S), S // 2):
        is_idx = np.concatenate([blocks[k] for k in combo])
        oos_idx = np.concatenate([blocks[k] for k in range(S) if k not in combo])
        is_m = metric(perf[is_idx])
        oos_m = metric(perf[oos_idx])
        best = int(np.nanargmax(is_m))
        rank = (oos_m < oos_m[best]).sum() + 0.5 * ((oos_m == oos_m[best]).sum() - 1)
        w = (rank + 1) / (N + 1)
        lambdas.append(math.log(w / (1 - w)))
        degradation.append((is_m[best], oos_m[best]))
    lam = np.array(lambdas)
    d = np.array(degradation)
    slope = np.polyfit(d[:, 0], d[:, 1], 1)[0] if len(d) > 2 else float("nan")
    return {"pbo": float((lam <= 0).mean()), "lambda_median": float(np.median(lam)),
            "n_combinations": int(len(lam)), "is_oos_slope": float(slope),
            "p_oos_loss": float((d[:, 1] < 0).mean())}


# --------------------------------------------------------------------------- purged CV
def purged_kfold(event_start: pd.Series, event_end: pd.Series, n_splits: int = 6, n_test: int = 2,
                 embargo_frac: float = 0.01) -> Iterator[Tuple[np.ndarray, np.ndarray]]:
    """Combinatorial purged K-fold (CPCV). Events are rows with [start, end] label spans.
    Training rows whose span overlaps any test span are purged; an embargo after each test block
    is also removed from training."""
    n = len(event_start)
    order = np.argsort(event_start.to_numpy())
    groups = np.array_split(order, n_splits)
    starts = event_start.to_numpy()
    ends = event_end.to_numpy()
    emb = int(n * embargo_frac)
    for test_groups in itertools.combinations(range(n_splits), n_test):
        test = np.concatenate([groups[g] for g in test_groups])
        train_mask = np.ones(n, dtype=bool)
        train_mask[test] = False
        for g in test_groups:
            gi = groups[g]
            t0, t1 = starts[gi].min(), ends[gi].max()
            overlap = (starts <= t1) & (ends >= t0)
            train_mask &= ~overlap
            if emb:
                after = order[np.searchsorted(starts[order], t1, side="right"):][:emb]
                train_mask[after] = False
        yield np.where(train_mask)[0], np.sort(test)


def walk_forward_purged(event_start: pd.Series, event_end: pd.Series, n_folds: int = 5, min_train_frac: float = 0.3,
                        embargo: pd.Timedelta = pd.Timedelta(0)) -> Iterator[Tuple[np.ndarray, np.ndarray]]:
    """Expanding-window walk-forward over events; training labels must END before the test block starts."""
    s = event_start.to_numpy()
    e = event_end.to_numpy()
    order = np.argsort(s)
    n = len(s)
    first = int(n * min_train_frac)
    edges = np.linspace(first, n, n_folds + 1).astype(int)
    for k in range(n_folds):
        test = order[edges[k]:edges[k + 1]]
        if len(test) == 0:
            continue
        t0 = s[test].min()
        train = order[:edges[k]]
        train = train[e[train] < t0 - np.timedelta64(int(embargo.value), "ns")]
        yield train, test


# --------------------------------------------------------------------------- Monte Carlo
def monte_carlo_trades(r_multiples: Sequence[float], risk_pct: float, n_paths: int = 5000,
                       n_trades: int | None = None, seed: int = 7) -> Dict[str, float]:
    """Bootstrap at fixed fractional risk, including initial equity in drawdown.

    Exhausted capital stays at zero: a later loss cannot turn negative equity
    positive. This is a limited-capital stress model, not a model of debt.
    """
    r = np.asarray(r_multiples, dtype=float)
    if r.ndim != 1 or not np.isfinite(r).all():
        raise ValueError("R-multiples must be a finite one-dimensional sequence")
    if not math.isfinite(risk_pct) or risk_pct < 0:
        raise ValueError("risk_pct must be finite and nonnegative")
    for name, value in (("n_paths", n_paths), ("n_trades", n_trades)):
        if value is None and name == "n_trades":
            continue
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)) or value <= 0:
            raise ValueError(f"{name} must be a positive integer")
    if len(r) == 0:
        return {}
    rng = np.random.default_rng(seed)
    n = len(r) if n_trades is None else n_trades
    draws = rng.choice(r, size=(n_paths, n), replace=True)
    with np.errstate(over="raise", invalid="raise"):
        try:
            paths = np.cumprod(np.maximum(1 + risk_pct * draws, 0), axis=1)
        except FloatingPointError as exc:
            raise ValueError("Monte Carlo equity overflow; check returns and risk") from exc
    peak = np.maximum(np.maximum.accumulate(paths, axis=1), 1.0)
    mdd = (1 - paths / peak).max(axis=1)
    final = paths[:, -1]
    return {"mdd_p50": float(np.percentile(mdd, 50)), "mdd_p95": float(np.percentile(mdd, 95)),
            "mdd_p99": float(np.percentile(mdd, 99)), "final_p05": float(np.percentile(final, 5)),
            "final_p50": float(np.percentile(final, 50)), "p_loss": float((final < 1).mean()),
            "p_ruin_50dd": float((mdd >= 0.5).mean())}


# --------------------------------------------------------------------------- plateau selection
def plateau_select(params: pd.DataFrame, scores: pd.Series, k: int = 10) -> int:
    """Pick the configuration with the best NEIGHBOURHOOD score, not the best point.
    Neighbourhood = k nearest configs in min-max normalised parameter space; score = mean - 0.5·std.
    A sharp isolated peak loses to a broad plateau."""
    X = params.select_dtypes(include=[np.number]).to_numpy(float)
    rng = X.max(axis=0) - X.min(axis=0)
    rng[rng == 0] = 1
    Xn = (X - X.min(axis=0)) / rng
    s = scores.to_numpy(float)
    k = min(k, len(s))
    best, best_val = 0, -np.inf
    for i in range(len(s)):
        d = np.linalg.norm(Xn - Xn[i], axis=1)
        nb = np.argsort(d)[:k]
        val = np.nanmean(s[nb]) - 0.5 * np.nanstd(s[nb])
        if val > best_val:
            best, best_val = i, val
    return int(params.index[best])

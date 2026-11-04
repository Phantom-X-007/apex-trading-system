"""Meta-labelling (López de Prado, AFML ch. 3).

The primary alphas decide SIDE. The meta-model only answers "will this specific signal pay
under our actual exit logic?" and its calibrated probability drives filtering and Kelly sizing.
This is the fix for the crypto-bot LSTM, which tried to predict direction and had no live edge.

Labels come from simulating every signal independently through ManagedTrade, a path-dependent
triple barrier: stop, the TP ladder, trailing and time exits exactly as traded. Each label has a
[start, end] span, which the purged walk-forward split uses so no training label overlaps the
test period.
"""
from __future__ import annotations

import pickle
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import brier_score_loss, roc_auc_score

from ..alpha.base import LifecycleConfig
from ..core.types import SymbolSpec
from ..trade.lifecycle import ManagedTrade
from ..validation.overfit import walk_forward_purged

CTX_FEATURES = ["adx", "di_spread", "er", "atr_pct", "vol_rank", "frama_dim", "rsi", "rv_ratio", "dist_pdh_atr",
                "dist_pdl_atr", "dist_ema200_atr", "htf_slope", "hour_sin", "hour_cos", "dow", "ms_trend", "daily_bias"]
CATEGORICAL = {"session": ("nyl", "ny", "london", "tokyo", "other"),
               "regime": ("trend_up", "trend_down", "range", "chaos", "dead")}


def label_events(df: pd.DataFrame, signals: pd.DataFrame, lifecycles: Dict[str, LifecycleConfig], spec: SymbolSpec,
                 max_bars: int = 2000) -> pd.DataFrame:
    """Simulate every signal on its own at 1 lot. Returns one row per event with R outcome and span."""
    O, H, L, C = (df[c].to_numpy(float) for c in ("open", "high", "low", "close"))
    idx = df.index
    sig = signals[signals["side"] != 0]
    pos = idx.get_indexer(sig.index)
    rows = []
    for p, (t, s) in zip(pos, sig.iterrows()):
        e = p + 1
        if e >= len(df) or not (s["stop_dist"] > 0):
            continue
        side = int(s["side"])
        entry = (O[e] + spec.spread if side > 0 else O[e]) + side * spec.slippage
        inv = s["invalidation"] if np.isfinite(s["invalidation"]) else None
        mt = ManagedTrade(side, entry, 1.0, s["stop_dist"], s["tp_dist"], s["trail_dist"], lifecycles[s["strategy"]],
                          spread=spec.spread, invalidation=inv, vol_step=1e-6)
        pnl = 0.0
        k = e
        end = min(len(df) - 1, e + max_bars)
        reason = "horizon"
        while k <= end and mt.remaining > 0:
            for f in mt.on_bar(O[k], H[k], L[k], C[k]):
                px = f.price - side * spec.slippage if f.market else f.price
                pnl += side * (px - entry) * f.lots
                reason = f.reason
            if mt.remaining > 0 and k == end:
                ec = C[k] if side > 0 else C[k] + spec.spread
                for f in mt.close_all(ec, "horizon"):
                    pnl += side * (f.price - entry) * f.lots
            k += 1
        r = (pnl - spec.commission_per_lot / spec.contract_size) / s["stop_dist"]
        rows.append({"t": t, "t_entry": idx[e], "t_exit": idx[min(k - 1, len(df) - 1)], "side": side,
                     "strategy": s["strategy"], "r": r, "label": int(r > 0), "exit_reason": reason,
                     "payoff": s["tp_dist"] / s["stop_dist"]})
    return pd.DataFrame(rows).set_index("t") if rows else pd.DataFrame()


def build_features(events: pd.DataFrame, signals: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
    X = ctx.loc[events.index, [c for c in CTX_FEATURES if c in ctx]].astype(float).copy()
    s = signals.loc[events.index]
    X["side"] = s["side"].astype(float)
    X["strength"] = s["strength"].astype(float)
    X["agree"] = s.get("agree", pd.Series(0, index=s.index)).astype(float)
    X["stop_atr"] = (s["stop_dist"] / ctx.loc[events.index, "atr"]).astype(float)
    X["payoff"] = (s["tp_dist"] / s["stop_dist"]).astype(float)
    # direction-aware versions so one model serves longs and shorts
    for c in ("di_spread", "htf_slope", "dist_ema200_atr", "ms_trend", "daily_bias"):
        if c in X:
            X[c + "_x_side"] = X[c] * X["side"]
    for col, cats in CATEGORICAL.items():
        for v in cats:
            X[f"{col}_{v}"] = (ctx.loc[events.index, col] == v).astype(float)
    for strat in sorted(events["strategy"].unique()):
        X[f"strat_{strat}"] = (events["strategy"] == strat).astype(float)
    return X


def uniqueness_weights(events: pd.DataFrame, index: pd.DatetimeIndex) -> np.ndarray:
    """Average uniqueness of each label over its span (AFML 4.4). Overlapping labels share weight."""
    a = index.get_indexer(events["t_entry"])
    b = index.get_indexer(events["t_exit"])
    conc = np.zeros(len(index) + 1)
    np.add.at(conc, a, 1)
    np.add.at(conc, b + 1, -1)
    conc = np.cumsum(conc)[:-1]
    inv = np.where(conc > 0, 1 / np.maximum(conc, 1), 0)
    cs = np.concatenate([[0], np.cumsum(inv)])
    w = (cs[b + 1] - cs[a]) / np.maximum(b - a + 1, 1)
    return w / w.mean()


def _model():
    base = HistGradientBoostingClassifier(max_depth=3, learning_rate=0.05, max_iter=250, l2_regularization=1.0,
                                          min_samples_leaf=40, random_state=7)
    return CalibratedClassifierCV(base, method="sigmoid", cv=3)


@dataclass
class MetaModel:
    columns: List[str] = field(default_factory=list)
    model: Optional[object] = None
    report: Dict = field(default_factory=dict)

    def fit(self, X: pd.DataFrame, y: pd.Series, w: Optional[np.ndarray] = None) -> "MetaModel":
        self.columns = list(X.columns)
        self.model = _model()
        self.model.fit(X.fillna(0.0).to_numpy(), y.to_numpy(), sample_weight=w)
        return self

    def predict(self, X: pd.DataFrame) -> pd.Series:
        Xa = X.reindex(columns=self.columns).fillna(0.0).to_numpy()
        return pd.Series(self.model.predict_proba(Xa)[:, 1], index=X.index)

    def save(self, path: str):
        with open(path, "wb") as f:
            pickle.dump(self, f)

    @staticmethod
    def load(path: str) -> "MetaModel":
        with open(path, "rb") as f:
            return pickle.load(f)


def walk_forward_meta(events: pd.DataFrame, X: pd.DataFrame, index: pd.DatetimeIndex, n_folds: int = 5,
                      min_train: int = 150) -> pd.Series:
    """Out-of-sample p(win) for every event after the first training window."""
    y = events["label"]
    w = uniqueness_weights(events, index)
    oos = pd.Series(np.nan, index=events.index)
    for tr, te in walk_forward_purged(events["t_entry"], events["t_exit"], n_folds=n_folds, min_train_frac=0.3):
        if len(tr) < min_train or y.iloc[tr].nunique() < 2:
            continue
        m = MetaModel().fit(X.iloc[tr], y.iloc[tr], w[tr])
        oos.iloc[te] = m.predict(X.iloc[te]).to_numpy()
    return oos


def evaluate_meta(events: pd.DataFrame, oos: pd.Series, thresholds=(0.45, 0.5, 0.55, 0.6)) -> Dict:
    m = oos.notna()
    y, p, r = events.loc[m, "label"], oos[m], events.loc[m, "r"]
    out = {"n_oos": int(m.sum()), "base_rate": float(y.mean()) if len(y) else float("nan"),
           "mean_r_all": float(r.mean()) if len(r) else float("nan")}
    if y.nunique() == 2:
        out["auc"] = float(roc_auc_score(y, p))
        out["brier"] = float(brier_score_loss(y, p))
    for th in thresholds:
        k = p >= th
        out[f"take@{th}"] = {"n": int(k.sum()), "win": float(y[k].mean()) if k.any() else float("nan"),
                             "mean_r": float(r[k].mean()) if k.any() else float("nan")}
    return out

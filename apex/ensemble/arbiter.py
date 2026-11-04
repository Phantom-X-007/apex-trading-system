"""Strategy arbiter: merges alpha event streams into one decision stream per symbol.

Score = strength × regime affinity × alpha weight. On a bar where alphas disagree, the net
directional score must clear `conflict_margin`, otherwise nothing trades. This is the
crypto-bot arbiter generalised. Reversals are NOT blocked here: an opposite signal while in
a position goes to the engine, which applies the owning lifecycle's exit/reverse policy.
"""
from __future__ import annotations

from typing import Dict, List

import numpy as np
import pandas as pd

from ..alpha.base import Alpha, SIGNAL_COLUMNS


class Arbiter:
    def __init__(self, alphas: List[Alpha], weights: Dict[str, float] | None = None,
                 conflict_margin: float = 0.25, min_score: float = 0.05, agree_window: int = 12):
        self.alphas = alphas
        self.weights = weights or {}
        self.conflict_margin = conflict_margin
        self.min_score = min_score
        self.agree_window = agree_window

    def run(self, df: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
        frames = {a.name: a.signals(df, ctx) for a in self.alphas}
        regime = ctx["regime"]
        scores = {}
        for a in self.alphas:
            s = frames[a.name]
            aff = regime.map(a.regime_affinity).fillna(0.0)
            scores[a.name] = s["side"] * s["strength"].clip(lower=0.05) * aff * self.weights.get(a.name, 1.0)
        S = pd.DataFrame(scores)
        net = S.sum(axis=1)
        absmax = S.abs().max(axis=1)
        winner = S.abs().idxmax(axis=1).where(absmax > 0)

        # directional agreement over a recent window — a feature for the meta-model
        sides = pd.DataFrame({k: v["side"] for k, v in frames.items()})
        recent = sides.rolling(self.agree_window, min_periods=1).sum().clip(-1, 1)

        out = Alpha.empty(df)
        out["strategy"] = ""
        out["score"] = 0.0
        out["agree"] = 0
        fire = (absmax >= self.min_score) & (np.sign(net) != 0)
        conflicted = (S.gt(0).any(axis=1) & S.lt(0).any(axis=1)) & (net.abs() < self.conflict_margin)
        fire &= ~conflicted
        for name, s in frames.items():
            m = fire & (winner == name) & (np.sign(net) == s["side"])
            out.loc[m, SIGNAL_COLUMNS] = s.loc[m, SIGNAL_COLUMNS].values
            out.loc[m, "strategy"] = name
        out["side"] = out["side"].astype(int)
        out["score"] = net.where(out["side"] != 0, 0.0)
        out["agree"] = (recent.mul(out["side"], axis=0) > 0).sum(axis=1).where(out["side"] != 0, 0)
        return out

    def lifecycles(self):
        return {a.name: a.lifecycle for a in self.alphas}


def single(alpha: Alpha, df: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
    s = alpha.signals(df, ctx)
    s["strategy"] = np.where(s["side"] != 0, alpha.name, "")
    s["score"] = s["side"] * s["strength"]
    s["agree"] = (s["side"] != 0).astype(int)
    return s

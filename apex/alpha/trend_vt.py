"""TrendVT: volatility-targeted time-series momentum on higher timeframes (H1–D1).

Structural reason: time-series momentum is the best-documented premium across asset classes
(slow information diffusion, hedging flows, CTA herding). It is an autocorrelation effect at
1–3 month spans, so it needs few trades and survives costs that kill M5 systems.

Signal: sign of a blend of normalised returns over three lookbacks (fast/mid/slow, in bars).
Enter when the blended sign flips and |score| clears `entry_z`; reverse on the opposite flip.
While the state persists the entry re-arms every `rearm_bars` bars, so a trailing-stop exit in a
long trend is re-entered (the engine ignores same-direction signals while a position is open).
Exit is a wide chandelier trail (`trail_atr`×ATR) from entry; no fixed target, so winners run.
Size is volatility-targeted: size_mult = target_vol / realised_vol, clamped, so each sleeve
contributes similar risk across calm and wild regimes.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features import indicators as ind
from .base import Alpha, LifecycleConfig


class TrendVT(Alpha):
    name = "trend_vt"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 0.6, "chaos": 0.6, "dead": 0.5}

    @classmethod
    def default_params(cls):
        return {"lb_fast": 30, "lb_mid": 90, "lb_slow": 250, "vol_n": 60, "atr_n": 20,
                "entry_z": 0.25, "stop_atr": 3.0, "trail_atr": 4.0, "vol_target_mult": 1.0,
                "size_min": 0.25, "size_max": 2.0, "rearm_bars": 5}

    def default_lifecycle(self) -> LifecycleConfig:
        # no TP (target placed far beyond reach), trail from entry, flip on opposite signal
        return LifecycleConfig(tp_mults=[1.0], tp_fracs=[1.0], trail_after_tp=0, exit_on_opposite=True,
                               reverse_on_opposite=True, structure_exit=False)

    def search_space(self):
        return {"lb_mid": (40, 120, "int"), "entry_z": (0.0, 0.6, "float"),
                "stop_atr": (2.0, 5.0, "float"), "trail_atr": (2.5, 7.0, "float")}

    def score(self, close: pd.Series) -> pd.Series:
        p = self.params
        r = np.log(close).diff()
        vol = r.rolling(int(p["vol_n"]), min_periods=int(p["vol_n"]) // 2).std()
        parts = []
        for k in ("lb_fast", "lb_mid", "lb_slow"):
            n = int(p[k])
            parts.append((np.log(close) - np.log(close.shift(n))) / (vol * np.sqrt(n)))
        return pd.concat(parts, axis=1).clip(-3, 3).mean(axis=1)

    def signals(self, df: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
        p = self.params
        out = self.empty(df)
        z = self.score(df["close"])
        a = ind.atr(df, int(p["atr_n"]))
        state = np.where(z > p["entry_z"], 1, np.where(z < -p["entry_z"], -1, 0))
        state = pd.Series(state, index=df.index).replace(0, np.nan).ffill().fillna(0)
        flip = state.ne(state.shift(1)) & state.ne(0)
        if p["rearm_bars"]:
            run_id = flip.cumsum()
            age = state.groupby(run_id).cumcount()
            flip |= state.ne(0) & (age > 0) & (age % int(p["rearm_bars"]) == 0)

        r = np.log(df["close"]).diff()
        rv = r.rolling(int(p["vol_n"]), min_periods=int(p["vol_n"]) // 2).std()
        size = (rv.rolling(1000, min_periods=200).median() * p["vol_target_mult"] / rv).clip(p["size_min"], p["size_max"])

        side = np.where(flip, state, 0).astype(int)
        out["side"] = side
        out["strength"] = np.where(side != 0, np.clip(np.abs(z) / 2, 0.1, 1.0), 0.0)
        out["stop_dist"] = p["stop_atr"] * a
        out["tp_dist"] = 100.0 * a
        out["trail_dist"] = p["trail_atr"] * a
        out["size_mult"] = size.fillna(1.0)
        out.loc[out["side"] == 0, ["stop_dist", "tp_dist", "trail_dist"]] = np.nan
        out.loc[a.isna() | z.isna(), "side"] = 0
        return out

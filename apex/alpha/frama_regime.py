"""FramaRegime: a port of FRAMA-V3 (Adaptive Regime FRAMA).

ADX(14) > threshold → trending: follow price vs FRAMA(16).
Otherwise           → ranging : fade Fisher-transform extremes.
Events fire on regime-specific crosses (the EA re-entered every bar while the state held,
which churns; crosses keep the same thesis with discrete, labelable events).

Exits are FRAMA-V3's partial scheme expressed in ATR: TP1 30 %, TP2 30 %, final 40 %,
break-even after TP1, 20 % giveback profit-lock.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features import indicators as ind
from .base import Alpha, LifecycleConfig


class FramaRegime(Alpha):
    name = "frama_regime"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 1.0, "chaos": 0.3, "dead": 0.0}

    @classmethod
    def default_params(cls):
        return {"adx_n": 14, "adx_th": 25.0, "frama_n": 16, "fisher_n": 10, "fisher_ob": 1.0, "fisher_os": -1.0,
                "atr_n": 14, "sl_atr": 1.5, "tp_atr": 2.25, "trail_atr": 2.0, "rsi_filter": False, "rsi_n": 14,
                "htf_rule": "1h"}

    def default_lifecycle(self):
        # TP distances relative to tp_dist (=2.25 ATR): 2.25, 3.75, 6.0 ATR → mults 1.0, 1.667, 2.667
        return LifecycleConfig(tp_mults=[1.0, 1.6667, 2.6667], tp_fracs=[0.3, 0.3, 0.4], trail_after_tp=2,
                               breakeven_after_tp=1, profit_lock_giveback=0.2, profit_lock_min_r=1.5,
                               exit_on_opposite=True, structure_exit=False)

    def search_space(self):
        return {"adx_th": (18.0, 35.0, "float"), "frama_n": (8, 40, "int"), "fisher_n": (6, 30, "int"),
                "fisher_ob": (0.6, 2.0, "float"), "sl_atr": (0.8, 3.0, "float"), "tp_atr": (1.0, 4.0, "float"),
                "trail_atr": (1.0, 4.0, "float")}

    def signals(self, df, ctx):
        p = self.params
        out = self.empty(df)
        a, _, _ = ind.adx(df, int(p["adx_n"]))
        f, _ = ind.frama(df, int(p["frama_n"]))
        fi = ind.fisher(df, int(p["fisher_n"]))
        atr = ind.atr_wilder(df, int(p["atr_n"]))
        c = df["close"]
        trending = a > p["adx_th"]
        # higher-timeframe FRAMA confirmation (the EA's placeholder, implemented properly and causally)
        htf = df.resample(p["htf_rule"], label="right", closed="right").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        hf, _ = ind.frama(htf, int(p["frama_n"]))
        htf_up = (htf["close"] > hf).astype(float).reindex(df.index, method="ffill").fillna(0.0) > 0
        htf_dn = (htf["close"] < hf).astype(float).reindex(df.index, method="ffill").fillna(0.0) > 0

        above = c > f
        t_long = trending & above & ~above.shift(1, fill_value=False) & htf_up
        t_short = trending & ~above & above.shift(1, fill_value=False) & htf_dn
        os_ = fi < p["fisher_os"]
        ob_ = fi > p["fisher_ob"]
        r_long = ~trending & os_ & ~os_.shift(1, fill_value=False)
        r_short = ~trending & ob_ & ~ob_.shift(1, fill_value=False)
        if p["rsi_filter"]:
            r = ind.rsi(c, int(p["rsi_n"]))
            t_long &= r > 50
            t_short &= r < 50
        long_ = t_long | r_long
        short = t_short | r_short
        side = np.where(long_, 1, np.where(short, -1, 0))
        out["side"] = side
        out["strength"] = np.where(side != 0, np.where(trending, (a / 50).clip(0, 1), (fi.abs() / 3).clip(0, 1)), 0.0)
        out["stop_dist"] = atr * p["sl_atr"]
        out["tp_dist"] = atr * p["tp_atr"]
        out["trail_dist"] = atr * p["trail_atr"]
        out.loc[out["side"] == 0, ["stop_dist", "tp_dist", "trail_dist"]] = np.nan
        out.loc[atr.isna() | f.isna() | fi.isna(), "side"] = 0
        return out

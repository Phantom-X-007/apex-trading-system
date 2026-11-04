"""FastHull: a port of `algo_v1.3-fast-hull` (GoldAlgo5m, XAUUSD M5).

Entry (evaluated on the just-closed bar, filled next open):
  LONG  : Hull(55) rising AND Donchian(20) trend up on bar 0, AND for every bar 4..9 back the
          Hull was falling OR the Donchian was down (a solid opposite band, so it is a fresh
          reversal and not a flicker), AND RSI(14) <= 65.
  SHORT : mirror, RSI >= 35.
  No trades Sat/Sun or Friday after 15:00 GMT; per-weekday toggles.

Exits (MQL SetBounds):
  distances per session in basis points of price ("pips" in the EA were price × 0.0001),
  plus atr_factor × ATR(30) added to SL, TP and trail; 6-rung ladder weighted 6:5:4:3:2:1,
  trailing stop activated after TP1. Position size is weighted by session, clamped to [0.5, 2].

Defaults are the robust centre (median of the top-50 recovery-factor passes) decoded from the
7 613-pass optimisation cache (XAUUSD M5, 2025-04-01 → 2026-01-03). They are in-sample priors:
re-validate with walk-forward before trusting them.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features import indicators as ind
from .base import Alpha, LifecycleConfig

SESS = ("nyl", "ny", "london", "tokyo", "other")


class FastHull(Alpha):
    name = "fast_hull"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 0.7, "chaos": 0.4, "dead": 0.0}

    @classmethod
    def default_params(cls):
        p = {
            "hull_n": 55, "hull_div": 2.0, "don_n": 20, "band_from": 4, "band_to": 10,
            "rsi_n": 14, "rsi_long_max": 65.0, "rsi_short_min": 35.0, "atr_n": 30, "atr_factor": 3.95,
            "tp_interval": 1.65, "ladder_n": 6, "friday_cutoff_hour": 15,
            "trade_days": [0, 1, 2, 3, 4],
            # session weights (clamped to [0.5, 2] exactly like GetLotWeight)
            "w_nyl": 5.16, "w_ny": 12.88, "w_london": 2.28, "w_tokyo": 0.70, "w_other": 6.82,
            # global multipliers on every session's bp distance: the compact (low-PBO) search dimensions
            "sl_scale": 1.0, "tp_scale": 1.0, "tr_scale": 1.0,
        }
        # (sl, tp, trail) in bp per session — robust centre
        for s, (sl, tp, tr) in {"nyl": (130, 124, 132), "ny": (32, 260, 182), "london": (96, 92, 70),
                                "tokyo": (32, 160, 130), "other": (121, 220, 91)}.items():
            p[f"sl_{s}"], p[f"tp_{s}"], p[f"tr_{s}"] = float(sl), float(tp), float(tr)
        return p

    def default_lifecycle(self) -> LifecycleConfig:
        lc = LifecycleConfig.weighted_ladder(int(self.params["ladder_n"]), float(self.params["tp_interval"]))
        lc.trail_after_tp = 1
        lc.exit_on_opposite = False   # the EA never closed on an opposite signal; exits are bounds-only
        lc.structure_exit = False
        return lc

    def search_space(self):
        sp = {"atr_factor": (0.0, 6.0, "float"), "tp_interval": (0.1, 2.5, "float"),
              "sl_scale": (0.4, 2.0, "float"), "tp_scale": (0.4, 2.0, "float"), "tr_scale": (0.4, 2.0, "float"),
              "rsi_long_max": (55.0, 80.0, "float"), "rsi_short_min": (20.0, 45.0, "float")}
        for s in SESS:
            sp[f"sl_{s}"] = (10.0, 200.0, "float")
            sp[f"tp_{s}"] = (20.0, 400.0, "float")
            sp[f"tr_{s}"] = (10.0, 200.0, "float")
        return sp

    def signals(self, df: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
        p = self.params
        out = self.empty(df)
        hull = ind.hull_trend(df["close"], int(p["hull_n"]), float(p["hull_div"]))
        don = ind.donchian_trend(df, int(p["don_n"]))
        r = ind.rsi(df["close"], int(p["rsi_n"]))
        a = ind.atr(df, int(p["atr_n"]))

        lo, hi = int(p["band_from"]), int(p["band_to"])
        hull_dn_band = pd.concat([hull.shift(i) == -1 for i in range(lo, hi)], axis=1).all(axis=1)
        hull_up_band = pd.concat([hull.shift(i) == 1 for i in range(lo, hi)], axis=1).all(axis=1)
        don_dn_band = pd.concat([don.shift(i) == -1 for i in range(lo, hi)], axis=1).all(axis=1)
        don_up_band = pd.concat([don.shift(i) == 1 for i in range(lo, hi)], axis=1).all(axis=1)

        idx = df.index
        dow = idx.dayofweek
        day_ok = np.isin(dow, list(p["trade_days"])) & ~((dow == 4) & (idx.hour > int(p["friday_cutoff_hour"])))

        long_ = (don == 1) & (hull == 1) & (hull_dn_band | don_dn_band) & (r <= p["rsi_long_max"]) & day_ok
        short = (don == -1) & (hull == -1) & (hull_up_band | don_up_band) & (r >= p["rsi_short_min"]) & day_ok
        # The EA only checks for entry when flat, and the conditions above persist for a few bars;
        # emit on the first qualifying bar of each run so events are discrete.
        long_ = long_ & ~long_.shift(1, fill_value=False)
        short = short & ~short.shift(1, fill_value=False)

        sess = ctx["session"]
        px = df["close"]
        sl = pd.Series(np.nan, index=idx)
        tp = sl.copy()
        tr = sl.copy()
        w = pd.Series(1.0, index=idx)
        for s in SESS:
            m = sess == s
            sl[m] = p[f"sl_{s}"] * p["sl_scale"]
            tp[m] = p[f"tp_{s}"] * p["tp_scale"]
            tr[m] = p[f"tr_{s}"] * p["tr_scale"]
            w[m] = min(max(float(p[f"w_{s}"]), 0.5), 2.0)
        add = a * p["atr_factor"]
        bp = px * 1e-4

        side = np.where(long_, 1, np.where(short, -1, 0))
        out["side"] = side
        out["strength"] = np.where(side != 0, 0.5 + 0.5 * (hull_dn_band & don_dn_band | hull_up_band & don_up_band), 0.0)
        out["stop_dist"] = sl * bp + add
        out["tp_dist"] = tp * bp + add
        out["trail_dist"] = tr * bp + add
        out["size_mult"] = w
        out.loc[out["side"] == 0, ["stop_dist", "tp_dist", "trail_dist"]] = np.nan
        out.loc[a.isna(), "side"] = 0
        return out

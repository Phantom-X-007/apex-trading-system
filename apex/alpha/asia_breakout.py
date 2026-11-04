"""AsiaBreakout: the overnight range resolves when European / US liquidity arrives.

Structural reason: Asian-session gold trades thin and mean-reverting inside a range; when London
and New York open, real order flow (physical hedgers, macro funds, CTA rebalancing) arrives and
the first decisive break of the overnight range tends to carry. One trade per day at most, so
costs are a small fraction of the move (unlike the M5 alphas that died on spread).

Entry (bar close, filled next open): between `entry_start` and `entry_end` GMT, the first close
beyond the Asia high/low (range built from `range_start` to `range_end` GMT) by `buffer_atr`×ATR.
Range must be compressed relative to ATR (`min_range_atr`..`max_range_atr`) — wide ranges have
already spent the move. Stop at the opposite range edge (capped at `max_stop_range`× range), TP
ladder in multiples of the stop, break-even after TP1, time stop after `hold_bars` (8 h at M5).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features import indicators as ind
from .base import Alpha, LifecycleConfig


class AsiaBreakout(Alpha):
    name = "asia_breakout"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 0.8, "chaos": 0.6, "dead": 0.3}

    @classmethod
    def default_params(cls):
        return {"range_start": 0, "range_end": 7, "entry_start": 7, "entry_end": 14, "hold_bars": 96,
                "atr_n": 96, "buffer_atr": 0.1, "min_range_atr": 1.0, "max_range_atr": 6.0,
                "max_stop_range": 1.0, "tp_r": 1.5, "trade_days": [0, 1, 2, 3, 4]}

    def default_lifecycle(self) -> LifecycleConfig:
        return LifecycleConfig(tp_mults=[1.0, 2.0], tp_fracs=[0.5, 0.5], trail_after_tp=1, breakeven_after_tp=1,
                               exit_on_opposite=False, structure_exit=False,
                               max_bars=int(self.params["hold_bars"]))

    def search_space(self):
        return {"buffer_atr": (0.0, 0.5, "float"), "max_range_atr": (3.0, 10.0, "float"),
                "max_stop_range": (0.5, 1.0, "float"), "tp_r": (1.0, 3.0, "float")}

    def signals(self, df: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
        p = self.params
        out = self.empty(df)
        idx = df.index
        hour = idx.hour
        day = idx.normalize()
        a = ind.atr(df, int(p["atr_n"]))

        in_range = (hour >= p["range_start"]) & (hour < p["range_end"])
        rh = df["high"].where(in_range).groupby(day).cummax()
        rl = df["low"].where(in_range).groupby(day).cummin()
        # freeze the range once the range window closes: forward-fill within the day only
        rh = rh.groupby(day).ffill()
        rl = rl.groupby(day).ffill()
        width = rh - rl

        window = (hour >= p["entry_start"]) & (hour < p["entry_end"]) & np.isin(idx.dayofweek, list(p["trade_days"]))
        width_ok = (width >= p["min_range_atr"] * a) & (width <= p["max_range_atr"] * a)
        buf = p["buffer_atr"] * a
        up = window & width_ok & (df["close"] > rh + buf)
        dn = window & width_ok & (df["close"] < rl - buf)

        # first trigger per day per direction, and only the first direction that fires each day
        first_up = up & (up.astype(int).groupby(day).cumsum() == 1)
        first_dn = dn & (dn.astype(int).groupby(day).cumsum() == 1)
        any_before = (up | dn).astype(int).groupby(day).cumsum().shift(1, fill_value=0)
        any_before = any_before.where(day == pd.Series(day, index=idx).shift(1), 0)
        first_up &= any_before == 0
        first_dn &= any_before == 0

        side = np.where(first_up, 1, np.where(first_dn, -1, 0))
        px = df["close"]
        stop = np.where(side == 1, px - rl, np.where(side == -1, rh - px, np.nan))
        stop = np.minimum(stop, p["max_stop_range"] * width.to_numpy())
        stop = np.maximum(stop, 0.5 * a.to_numpy())   # never inside noise

        out["side"] = side
        out["strength"] = np.where(side != 0, 0.6, 0.0)
        out["stop_dist"] = stop
        out["tp_dist"] = stop * p["tp_r"]
        out["trail_dist"] = stop
        out["invalidation"] = np.where(side == 1, rl, np.where(side == -1, rh, np.nan))
        out.loc[out["side"] == 0, ["stop_dist", "tp_dist", "trail_dist"]] = np.nan
        out.loc[a.isna() | width.isna(), "side"] = 0
        return out

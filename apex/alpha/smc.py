"""SMC alphas: the Pine concepts (Mxwll Suite, TTrades Daily Bias, Enhanced confluence) codified causally."""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features import indicators as ind
from .base import Alpha, LifecycleConfig


class SmcPullback(Alpha):
    """Trade with daily bias + market-structure trend when price retraces into a live order block or
    fair-value gap and closes back out of it (rejection). Stop beyond the zone; the zone edge is the
    structural invalidation, so a close through it exits the trade (the crypto-bot's missing
    "structure-failure exit")."""

    name = "smc_pullback"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 0.6, "chaos": 0.2, "dead": 0.0}

    @classmethod
    def default_params(cls):
        return {"atr_n": 14, "stop_buffer_atr": 0.3, "min_stop_atr": 0.6, "rr_first": 1.5,
                "trail_atr": 2.0, "require_bias": True, "sessions": ["london", "ny", "nyl"]}

    def default_lifecycle(self):
        return LifecycleConfig(tp_mults=[1.0, 2.0, 3.0], tp_fracs=[0.4, 0.3, 0.3], trail_after_tp=1,
                               breakeven_after_tp=1, be_offset_r=0.05, exit_on_opposite=True, structure_exit=True)

    def search_space(self):
        return {"stop_buffer_atr": (0.1, 1.0, "float"), "rr_first": (1.0, 3.0, "float"), "trail_atr": (1.0, 4.0, "float")}

    def signals(self, df, ctx):
        p = self.params
        out = self.empty(df)
        atr = ind.atr_wilder(df, int(p["atr_n"]))
        o, h, l, c = df["open"], df["high"], df["low"], df["close"]
        trend = ctx["ms_trend"]
        bias = ctx["daily_bias"]
        in_sess = ctx["session"].isin(p["sessions"])

        bull_top = ctx["ob_bull_top"].fillna(ctx["fvg_bull_top"])
        bull_bot = ctx["ob_bull_bot"].fillna(ctx["fvg_bull_bot"])
        bear_top = ctx["ob_bear_top"].fillna(ctx["fvg_bear_top"])
        bear_bot = ctx["ob_bear_bot"].fillna(ctx["fvg_bear_bot"])

        long_ = (trend == 1) & (l <= bull_top) & (c > bull_top) & (c > o) & in_sess
        short = (trend == -1) & (h >= bear_bot) & (c < bear_bot) & (c < o) & in_sess
        if p["require_bias"]:
            long_ &= bias >= 0
            short &= bias <= 0
        side = np.where(long_, 1, np.where(short, -1, 0))

        buf = atr * p["stop_buffer_atr"]
        stop_long = (c - (bull_bot - buf)).clip(lower=atr * p["min_stop_atr"])
        stop_short = ((bear_top + buf) - c).clip(lower=atr * p["min_stop_atr"])
        stop = pd.Series(np.where(side == 1, stop_long, np.where(side == -1, stop_short, np.nan)), index=df.index)
        out["side"] = side
        out["strength"] = np.where(side != 0, 0.5 + 0.25 * (bias.abs() > 0) + 0.25 * (ctx["bos"] != 0).rolling(20).max().fillna(0), 0.0)
        out["stop_dist"] = stop
        out["tp_dist"] = stop * p["rr_first"]
        out["trail_dist"] = atr * p["trail_atr"]
        out["invalidation"] = np.where(side == 1, bull_bot, np.where(side == -1, bear_top, np.nan))
        out.loc[atr.isna(), "side"] = 0
        return out


class Confluence(Alpha):
    """The 'Enhanced ML Adaptive Strategy' Pine indicator as a strategy: SuperTrend direction, RSI side of 50,
    MACD above/below signal, EMA21/50 stack and EMA slope angle all agree. Event on the first agreeing bar."""

    name = "confluence"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 0.3, "chaos": 0.3, "dead": 0.0}

    @classmethod
    def default_params(cls):
        return {"atr_n": 14, "st_factor": 2.5, "rsi_n": 14, "ema_fast": 21, "ema_slow": 50, "slope_atr": 0.15,
                "sl_atr": 2.0, "tp_atr": 3.0, "trail_atr": 2.5}

    def default_lifecycle(self):
        return LifecycleConfig(tp_mults=[1.0, 2.0], tp_fracs=[0.5, 0.5], trail_after_tp=1, breakeven_after_tp=1,
                               exit_on_opposite=True, structure_exit=True)

    def search_space(self):
        return {"st_factor": (1.5, 4.0, "float"), "slope_atr": (0.0, 0.5, "float"), "sl_atr": (1.0, 3.5, "float"),
                "tp_atr": (1.0, 5.0, "float"), "trail_atr": (1.0, 4.0, "float")}

    def signals(self, df, ctx):
        p = self.params
        out = self.empty(df)
        c = df["close"]
        st, d = ind.supertrend(df, int(p["atr_n"]), float(p["st_factor"]))
        r = ind.rsi(c, int(p["rsi_n"]))
        m, s, _ = ind.macd(c)
        ef, es = ind.ema(c, int(p["ema_fast"])), ind.ema(c, int(p["ema_slow"]))
        atr = ind.atr_wilder(df, int(p["atr_n"]))
        # slope normalised by ATR so the 'angle' threshold is instrument-independent
        slope = (ef - ef.shift(10)) / 10 / atr
        bull = (d == 1) & (r > 50) & (m > s) & (ef > es) & (slope > p["slope_atr"])
        bear = (d == -1) & (r < 50) & (m < s) & (ef < es) & (slope < -p["slope_atr"])
        long_ = bull & ~bull.shift(1, fill_value=False)
        short = bear & ~bear.shift(1, fill_value=False)
        side = np.where(long_, 1, np.where(short, -1, 0))
        out["side"] = side
        out["strength"] = np.where(side != 0, (slope.abs() / 1.0).clip(0, 1), 0.0)
        out["stop_dist"] = atr * p["sl_atr"]
        out["tp_dist"] = atr * p["tp_atr"]
        out["trail_dist"] = atr * p["trail_atr"]
        out["invalidation"] = st.where(side != 0)
        out.loc[atr.isna() | st.isna(), "side"] = 0
        return out

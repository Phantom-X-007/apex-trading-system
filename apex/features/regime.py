"""Session and regime classification."""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import indicators as ind

SESSIONS = ("nyl", "ny", "london", "tokyo", "other")


def session_labels(index: pd.DatetimeIndex) -> pd.Series:
    """GMT session per bar, with the precedence the MQL EA used: NY-London overlap › NY › London › Tokyo › other.
    Hours are inclusive, as in algo.mqh (Tokyo 0-9, London 7-16, New York 13-22)."""
    h = index.hour
    lab = np.full(len(index), "other", dtype=object)
    lab[(h >= 0) & (h <= 9)] = "tokyo"
    lab[(h >= 7) & (h <= 16)] = "london"
    lab[(h >= 13) & (h <= 22)] = "ny"
    lab[(h >= 13) & (h <= 16)] = "nyl"
    return pd.Series(lab, index=index)


REGIMES = ("trend_up", "trend_down", "range", "chaos", "dead")


def classify_regime(df: pd.DataFrame, adx_n: int = 14, adx_trend: float = 25.0, er_n: int = 20,
                    er_trend: float = 0.30, vol_window: int = 2000) -> pd.DataFrame:
    """Rule-based regime with interpretable components.

    trend : ADX above threshold OR efficiency ratio high, direction from EMA(50) slope
    chaos : volatility in its top 5 % with low efficiency (whipsaw, news spikes)
    dead  : volatility in its bottom 10 % (spread eats the edge)
    range : everything else
    """
    a, pdi, mdi = ind.adx(df, adx_n)
    er = ind.efficiency_ratio(df["close"], er_n)
    atrp = ind.atr(df, 14) / df["close"]
    vrank = ind.pct_rank(atrp, vol_window)
    slope = ind.ema(df["close"], 50).diff(5)
    _, fdim = ind.frama(df, 16)
    trending = (a > adx_trend) | (er > er_trend)
    lab = np.where(vrank < 0.10, "dead",
          np.where((vrank > 0.95) & (er < 0.20), "chaos",
          np.where(trending & (slope > 0), "trend_up",
          np.where(trending & (slope < 0), "trend_down", "range"))))
    out = pd.DataFrame({"regime": lab, "adx": a, "di_spread": pdi - mdi, "er": er, "atr_pct": atrp,
                        "vol_rank": vrank, "frama_dim": fdim}, index=df.index)
    out.loc[a.isna() | vrank.isna(), "regime"] = "range"
    return out

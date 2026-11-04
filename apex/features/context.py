"""Shared per-bar context consumed by every alpha, the arbiter and the meta-model."""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import indicators as ind
from .regime import classify_regime, session_labels
from .structure import market_structure, prior_day_levels


def build_context(df: pd.DataFrame, pivot_k: int = 5, ob_lookback: int = 20) -> pd.DataFrame:
    ctx = classify_regime(df)
    ctx["session"] = session_labels(df.index)
    ctx = ctx.join(market_structure(df, pivot_k, ob_lookback)).join(prior_day_levels(df))
    a = ind.atr(df, 14)
    ctx["atr"] = a
    ctx["rsi"] = ind.rsi(df["close"], 14)
    ctx["rv_ratio"] = ind.realized_vol(df["close"], 12) / ind.realized_vol(df["close"], 96)
    ctx["dist_pdh_atr"] = (df["close"] - ctx["pdh"]) / a
    ctx["dist_pdl_atr"] = (df["close"] - ctx["pdl"]) / a
    ctx["dist_ema200_atr"] = (df["close"] - ind.ema(df["close"], 200)) / a
    htf = df["close"].resample("1h", label="right", closed="right").last().dropna()
    htf_slope = (ind.ema(htf, 20).diff(3) / htf).reindex(df.index, method="ffill")
    ctx["htf_slope"] = htf_slope
    ctx["hour_sin"] = np.sin(2 * np.pi * df.index.hour / 24)
    ctx["hour_cos"] = np.cos(2 * np.pi * df.index.hour / 24)
    ctx["dow"] = df.index.dayofweek
    return ctx

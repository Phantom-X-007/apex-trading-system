"""Delta-neutral funding carry on external venues (house desk, external-only per the INTAFACED
2026-08-12 ruling).

PRE-REGISTERED 2026-10-31, before any funding data was looked at. One rule set each:

  cross_venue   Same coin, two perps (Hyperliquid vs Binance USD-M). Signal = trailing 7-day mean of the daily
                funding difference d = f_HL - f_BN. Enter when |signal| clears the round-trip cost spread over
                14 days; short the venue that pays more, long the other, and collect d. Exit when |signal| falls
                below EXIT_BP per day or flips sign.
  harvest       Binance perp vs spot: short perp + long spot when the trailing 7-day mean funding clears the
                round-trip cost over 14 days; exit below EXIT_BP or on a negative mean.

Decisions use funding paid up to day t's close and earn day t+1's funding (causal). Fees are taker on all
four fills of a round trip. NOT modelled: the price basis between the two hedge legs (two perps on one coin,
or perp vs spot, can diverge intraday), borrow / transfer costs, venue default risk. Those are the risks of
the trade, so the gates here are necessary, not sufficient — paper trading must measure the basis P&L.

Capital model: SLOTS equal slots of capital; a position uses one slot with 1x notional per leg (2x gross
across two venues, i.e. 50 % margin on each venue). Book return = mean of slot P&L over all slots.
"""
from __future__ import annotations

from typing import Dict

import numpy as np
import pandas as pd

TAKER_BP = {"binance_perp": 5.0, "binance_spot": 10.0, "hyperliquid": 4.5}
LOOKBACK = 7
HOLD_DAYS = 14          # entry threshold = round-trip cost spread over this many days
EXIT_BP = 0.5           # per-day funding edge (bp) below which a position is closed


def _positions(signal: pd.Series, enter_bp: float, exit_bp: float, two_sided: bool) -> pd.Series:
    """+1 = collect a positive signal, -1 = collect a negative one, 0 = flat. Hysteresis state machine."""
    pos, out = 0, np.zeros(len(signal))
    for i, s in enumerate(signal.to_numpy() * 1e4):
        if np.isnan(s):
            pos = 0
        elif pos == 0:
            if s > enter_bp:
                pos = 1
            elif two_sided and s < -enter_bp:
                pos = -1
        elif pos * s < exit_bp:
            pos = 0
        out[i] = pos
    return pd.Series(out, index=signal.index)


def carry_pnl(edge: pd.Series, cost_bp_round_trip: float, two_sided: bool) -> pd.DataFrame:
    """`edge` = daily funding collected by a +1 position (fraction of notional per leg)."""
    sig = edge.rolling(LOOKBACK, min_periods=LOOKBACK).mean()
    pos = _positions(sig, cost_bp_round_trip / HOLD_DAYS, EXIT_BP, two_sided)
    held = pos.shift(1).fillna(0)                          # decided at t, earns t+1
    trade = pos.diff().abs().fillna(pos.abs())             # 1 = open or close, 2 = flip
    pnl = held * edge.fillna(0) - trade.shift(1).fillna(0) * cost_bp_round_trip / 2 * 1e-4
    return pd.DataFrame({"pos": held, "pnl": pnl})


def cross_venue(hl_daily: pd.Series, bn_daily: pd.Series) -> pd.DataFrame:
    idx = hl_daily.index.intersection(bn_daily.index)
    d = (hl_daily.reindex(idx) - bn_daily.reindex(idx))
    rt = 2 * (TAKER_BP["hyperliquid"] + TAKER_BP["binance_perp"])
    return carry_pnl(d, rt, two_sided=True)


def harvest(bn_daily: pd.Series) -> pd.DataFrame:
    rt = 2 * (TAKER_BP["binance_perp"] + TAKER_BP["binance_spot"])
    return carry_pnl(bn_daily, rt, two_sided=False)


def book(per_coin: Dict[str, pd.DataFrame], slots: int) -> pd.Series:
    P = pd.concat({c: d["pnl"] for c, d in per_coin.items()}, axis=1).fillna(0.0)
    return P.sum(axis=1) / slots

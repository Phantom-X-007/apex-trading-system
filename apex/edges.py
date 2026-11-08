"""Crypto-perp edge sweep for the house desk (external venues only).

PRE-REGISTERED 2026-10-31, before any of these was run. One rule set each; every one counts as a trial
(DSR across the whole sweep). Universe: Binance USD-M perps for the 30 coins in `COINS`, hourly bars.
P&L: weights decided at hour t's close earn hour t+1's return; turnover pays TAKER_BP + SLIP_BP; positions
held through a funding settlement pay (long) / receive (short) the published rate. Funding before the
cached history (2024) is not charged — reported per edge as `funding_covered_from`.

  funding_clock   Event study around the 00/08/16 UTC settlements: does price drift down in the hour before
                  settlement when funding is high (longs leave to dodge the payment) and recover after?
                  Traded rule: short the hour before, long the hour after, when the live rate > 1 bp / 8 h.
  xs_carry        Weekly (Mon 00 UTC): rank by trailing 7-day mean funding; short the top third, long the
                  bottom third, inverse-vol, market-neutral. Collects funding and fades crowding.
  xs_mom          Weekly: rank by 28-day return skipping the last day; long top third, short bottom third.
  ts_trend        Daily: per coin sign of the mean of vol-normalised 20/60/120-day returns, inverse-vol sized,
                  net of funding (does trend survive paying carry on perps?).
  cascade_fade    Hourly: a move beyond 4 sigma (hourly vol, 30-day window) on volume > 3x its 30-day median
                  hour is treated as a forced-liquidation cascade; fade it for 6 hours.
  weekend_fade    Monday 00 UTC: fade each coin's Fri 21 UTC -> Mon 00 UTC move cross-sectionally, hold 24 h.
  btc_lead        Hourly: when BTC moved more than 1 sigma last hour, buy (sell) the alts whose own last-hour
                  move lagged BTC's beta-implied move, hold 1 hour.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "ADA", "SUI", "LTC", "DOT", "ARB", "OP", "APT",
         "NEAR", "TON", "WIF", "INJ", "TIA", "SEI", "AAVE", "UNI", "ENA", "ONDO", "HYPE", "TRX", "BCH", "FIL", "ATOM"]
STALE_COIN_H = 6.0          # TON left Hyperliquid on 2026-06-15 and its cached bars stop there. It stays in COINS for the history-dependent
                            # backtests; live readers skip any coin whose last bar is this much older than the newest coin's (fresh_coins)
TAKER_BP, SLIP_BP = 5.0, 2.0


def fresh_coins(last_bar: Dict[str, Optional[pd.Timestamp]], max_age_h: float = STALE_COIN_H) -> Tuple[List[str], List[str]]:
    """(coins to read, a note for each one skipped). A coin is skipped when it has no bars or its last bar is more than max_age_h older than
    the newest coin's: it has stopped trading (delisted), and its frozen last price would sit in the panel as if current. Measured against the
    newest coin, not the clock, so an outage of the whole feed skips nothing and is left to the readers' own staleness guards."""
    seen = {c: pd.Timestamp(t) for c, t in last_bar.items() if t is not None and not pd.isna(t)}
    newest = max(seen.values()) if seen else None
    keep, notes = [], []
    for c in last_bar:
        if c not in seen:
            notes.append(f"{c}: no bars, skipped")
        elif newest - seen[c] > pd.Timedelta(hours=max_age_h):
            notes.append(f"{c}: last bar {seen[c]}, {(newest - seen[c]) / pd.Timedelta(hours=1):.0f} h behind the others, skipped (delisted?)")
        else:
            keep.append(c)
    return keep, notes
RISK_UNIT = 0.01            # summed |w| x hourly-vol-scaled daily risk, as in factors.py


def load_perp_panel(archive: str = "data/archive", funding_dir: str = "data/funding", start: Optional[str] = None):
    close, vol, fund = {}, {}, {}
    for c in COINS:
        p = Path(archive) / f"perp_{c}_1h.parquet"
        if not p.exists():
            continue
        d = pd.read_parquet(p)
        close[c], vol[c] = d["close"], d["volume"] * d["close"]
        files = sorted(Path(funding_dir).glob(f"binance_{c}USDT*.parquet"))   # main cache + _2022 back-fill
        if files:
            s = pd.concat([pd.read_parquet(f)["rate"] for f in files]).sort_index()
            s = s[~s.index.duplicated()]
            # charged on the bar that ends at the settlement (bars are labelled by open time)
            fund[c] = s.groupby((s.index - pd.Timedelta(hours=1)).floor("h")).sum()
    P = pd.concat(close, axis=1).sort_index()
    V = pd.concat(vol, axis=1).reindex(P.index)
    F = pd.concat(fund, axis=1).reindex(P.index).reindex(columns=P.columns) if fund else P * np.nan
    if start:
        P, V, F = P[P.index >= start], V[V.index >= start], F[F.index >= start]
    return P, V, F


def _norm(w: pd.DataFrame, hvol: pd.DataFrame) -> pd.DataFrame:
    """Scale so summed |w| x daily vol = RISK_UNIT (daily vol = hourly vol x sqrt(24))."""
    dv = hvol * np.sqrt(24)
    return w.div((w.abs() * dv).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT


def _xs_rank(sig: pd.DataFrame, hvol: pd.DataFrame, top: float = 1 / 3) -> pd.DataFrame:
    rk = sig.rank(axis=1, pct=True)
    w = (rk > 1 - top).astype(float) - (rk <= top).astype(float)
    w = w.where(sig.notna(), 0.0) / hvol
    return _norm(w, hvol)


def _at(idx: pd.DatetimeIndex, mask) -> pd.Series:
    return pd.Series(np.asarray(mask), index=idx)


def funding_clock(P, V, F, hvol):
    h = P.index.hour
    live = F.ffill(limit=8).reindex(P.index)            # last published rate (per 8 h)
    hot = live > 1e-4
    before = _at(P.index, np.isin(h, [23, 7, 15]))      # bar 23:00-24:00 ends at the 00:00 settlement
    after = _at(P.index, np.isin(h, [0, 8, 16]))
    w = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    # weight decided at bar t's close earns bar t+1: to hold bar 23:00 we decide at 22:00's close
    w[hot & before.shift(-1, fill_value=False).to_numpy()[:, None]] = -1.0
    w[hot & after.shift(-1, fill_value=False).to_numpy()[:, None]] = 1.0
    return _norm(w / hvol, hvol)


def xs_carry(P, V, F, hvol):
    # funding posts every 8 h (NaN between): sum the week, require >= 15 of its 21 settlements
    f7 = F.fillna(0.0).rolling(24 * 7).sum().where(F.notna().rolling(24 * 7).sum() >= 15)
    mon = _at(P.index, (P.index.dayofweek == 0) & (P.index.hour == 0))
    return _xs_rank(-f7, hvol).where(mon, np.nan).ffill()


def xs_mom(P, V, F, hvol):
    sig = np.log(P.shift(24)) - np.log(P.shift(24 * 28))
    mon = _at(P.index, (P.index.dayofweek == 0) & (P.index.hour == 0))
    return _xs_rank(sig, hvol).where(mon, np.nan).ffill()


def ts_trend(P, V, F, hvol):
    dvol = hvol * np.sqrt(24)
    parts = [(np.log(P) - np.log(P.shift(24 * n))) / (dvol * np.sqrt(n)) for n in (20, 60, 120)]
    z = sum(p.clip(-3, 3) for p in parts) / 3
    w = np.sign(z) / hvol
    mid = _at(P.index, P.index.hour == 0)
    return _norm(w.where(z.notna(), 0.0), hvol).where(mid, np.nan).ffill()


def cascade_fade(P, V, F, hvol):
    r = np.log(P).diff()
    zv = r / hvol.shift(1)
    vmed = V.rolling(24 * 30, min_periods=24 * 10).median().shift(1)
    trig = (zv.abs() > 4) & (V > 3 * vmed)
    sig = (-np.sign(r)).where(trig)
    w = sig.ffill(limit=5).fillna(0.0)                  # decided at the trigger bar's close, held 6 bars
    return _norm(w / hvol, hvol)


def weekend_fade(P, V, F, hvol):
    mon0 = _at(P.index, (P.index.dayofweek == 0) & (P.index.hour == 0))
    wk = np.log(P) - np.log(P.shift(51))                # Fri 21:00 -> Mon 00:00 = 51 hours
    w = _xs_rank(-wk, hvol, top=0.5).where(mon0, np.nan)
    return w.ffill(limit=23).fillna(0.0)


def btc_lead(P, V, F, hvol):
    r = np.log(P).diff()
    b = r["BTC"]
    beta = r.rolling(24 * 30, min_periods=24 * 10).cov(b).div(b.rolling(24 * 30, min_periods=24 * 10).var(), axis=0)
    big = (b.abs() > hvol["BTC"].shift(1)).to_numpy()[:, None]
    lag = beta.mul(b, axis=0) - r                       # positive = alt under-reacted to BTC
    w = np.sign(lag).where(big & (lag.abs() > 0.5 * hvol), 0.0)
    w["BTC"] = 0.0
    return _norm(w / hvol, hvol)


EDGES: Dict[str, Callable] = {"funding_clock": funding_clock, "xs_carry": xs_carry, "xs_mom": xs_mom,
                              "ts_trend": ts_trend, "cascade_fade": cascade_fade, "weekend_fade": weekend_fade,
                              "btc_lead": btc_lead}


def run_edge(name: str, P, V, F, hvol, fn: Optional[Callable] = None, cost_bp: float = TAKER_BP + SLIP_BP) -> Dict:
    W = (fn or EDGES[name])(P, V, F, hvol).reindex_like(P).fillna(0.0).where(P.notna(), 0.0)
    R = P.pct_change(fill_method=None).fillna(0.0)
    held = W.shift(1).fillna(0.0)
    gross = (held * R).sum(axis=1)
    fund = (held * F.fillna(0.0)).sum(axis=1)           # long pays positive funding
    cost = W.diff().abs().sum(axis=1) * cost_bp * 1e-4
    net = gross - fund - cost.shift(1).fillna(0.0)
    act = held.abs().sum(axis=1) > 0
    net = net[act.idxmax():] if act.any() else net.iloc[:0]
    daily = net.resample("1D").sum()
    return {"name": name, "hourly": net, "daily": daily, "gross_daily": gross.resample("1D").sum(),
            "fund_daily": fund.resample("1D").sum(), "cost_daily": cost.resample("1D").sum(),
            "turnover_per_day": float(W.diff().abs().sum(axis=1).resample("1D").sum().mean() / RISK_UNIT),
            "funding_covered_from": str(F.dropna(how="all").index.min()) if F.notna().any().any() else None}


def hourly_vol(P: pd.DataFrame, window: int = 24 * 30) -> pd.DataFrame:
    v = np.log(P).diff().rolling(window, min_periods=window // 3).std().shift(1)
    return v.where(v > 0)                               # flat pre-listing / halted bars: no vol, no position

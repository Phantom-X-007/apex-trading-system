"""Survivorship-free re-test of the crypto book on every Binance USDT perp ever listed (daily bars).

PRE-REGISTERED 2026-10-31, written before the full-universe data finished downloading.
Why: the 30-coin sweep (apex.edges) used coins chosen today, i.e. survivors. Delisted and faded coins
are where momentum and carry shorts either pay off or blow up, so the honest test includes them.

Universe on day t: perps with >= 60 days of history whose trailing 30-day median quote volume ranks in
the top N (N = 50 primary, N = 100 reported as a robustness check in the same trial cluster). Uses data
up to t-1 only. A coin that stops trading (delisted) is closed at its last close.
Sleeves (daily versions of apex.edges rules):
  xs_carry  Mondays: short the third with the highest trailing 7-day funding, long the lowest third
  xs_mom    Mondays: long the top third by 28-day return skipping the last day, short the bottom third
  ts_trend  daily: sign of the mean of vol-normalised 20/60/120-day returns, per coin
All inverse-vol (30-day daily vol), scaled so summed |w| x daily vol = RISK_UNIT.
Costs per unit turnover: taker 5 bp + slippage 2 bp (volume rank 1-20), 5 bp (21-50), 10 bp (51-100).
Funding: longs pay the published daily sum, shorts receive it.
"""
from __future__ import annotations

from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd

RISK_UNIT = 0.01
TAKER_BP = 5.0


def load_universe(cache_dir: str = "data/universe", start: str = "2022-01-01") -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    C, Q, F = {}, {}, {}
    for p in Path(cache_dir).glob("*.parquet"):
        d = pd.read_parquet(p)
        if len(d) < 30:
            continue
        s = p.stem
        C[s], Q[s], F[s] = d["close"], d["qvol"], d["funding"]
    if not C:
        raise FileNotFoundError(
            f"no universe parquet files with >= 30 rows under {cache_dir!r}; "
            "copy state/fund/hl_shadow/xs_ml_net.joblib or populate data/universe first"
        )
    P = pd.concat(C, axis=1).sort_index()
    P = P[P.index >= start]
    return P, pd.concat(Q, axis=1).reindex_like(P), pd.concat(F, axis=1).reindex_like(P)


def eligible(P: pd.DataFrame, Q: pd.DataFrame, top: int) -> Tuple[pd.DataFrame, pd.DataFrame]:
    age = P.notna().cumsum()
    liq = Q.rolling(30, min_periods=20).median().shift(1)
    rank = liq.where(age.shift(1) >= 60).rank(axis=1, ascending=False)
    return rank <= top, rank


def _vol(P):
    v = np.log(P).diff().rolling(30, min_periods=20).std().shift(1)
    return v.where(v > 0)


def _norm(w, dvol):
    return w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT


def _xs(sig, elig, dvol):
    s = sig.where(elig)
    rk = s.rank(axis=1, pct=True)
    w = ((rk > 2 / 3).astype(float) - (rk <= 1 / 3).astype(float)).where(s.notna(), 0.0) / dvol
    return _norm(w.fillna(0.0), dvol)


def _mondays(P):
    return pd.Series(P.index.dayofweek == 0, index=P.index)


def sleeves(P, Q, F, top: int = 50) -> Dict[str, pd.DataFrame]:
    elig, _ = eligible(P, Q, top)
    dvol = _vol(P)
    mon = _mondays(P)
    f7 = F.rolling(7, min_periods=5).sum()
    carry = _xs(-f7, elig, dvol).where(mon, np.nan).ffill()
    mom = _xs(np.log(P.shift(1)) - np.log(P.shift(28)), elig, dvol).where(mon, np.nan).ffill()
    parts = [(np.log(P) - np.log(P.shift(n))) / (dvol * np.sqrt(n)) for n in (20, 60, 120)]
    z = sum(p.clip(-3, 3) for p in parts) / 3
    trend = _norm((np.sign(z) / dvol).where(elig & z.notna(), 0.0).fillna(0.0), dvol)
    # weekly sleeves keep a coin only while it still trades
    return {"xs_carry": carry, "xs_mom": mom, "ts_trend": trend}


def run(W: pd.DataFrame, P, Q, F, top: int = 50) -> Dict[str, pd.Series]:
    W = W.reindex_like(P).fillna(0.0).where(P.notna(), 0.0)        # delisted -> flat at the last close
    R = P.pct_change(fill_method=None).fillna(0.0)
    held = W.shift(1).fillna(0.0)
    _, rank = eligible(P, Q, 10_000)
    slip = pd.DataFrame(np.select([rank <= 20, rank <= 50], [2.0, 5.0], 10.0), index=P.index, columns=P.columns)
    cost = (W.diff().abs() * (TAKER_BP + slip) * 1e-4).sum(axis=1)
    gross = (held * R).sum(axis=1)
    fund = (held * F.fillna(0.0)).sum(axis=1)
    net = gross - fund - cost.shift(1).fillna(0.0)
    first = held.abs().sum(axis=1).gt(0)
    net = net[first.idxmax():] if first.any() else net.iloc[:0]
    return {"net": net, "gross": gross.reindex(net.index), "fund": fund.reindex(net.index),
            "cost": cost.shift(1).fillna(0.0).reindex(net.index),
            "names_held": held.ne(0).sum(axis=1).reindex(net.index)}


def listing_short(P: pd.DataFrame, Q: pd.DataFrame, hold: int = 30, wait: int = 3, min_qvol: float = 20e6) -> pd.DataFrame:
    """PRE-REGISTERED 2026-10-31 (before running): new perps tend to bleed after listing (unlock supply,
    airdrop selling, hype fading). On the close of a perp's `wait`-th day, if its mean daily quote volume
    over those days is >= `min_qvol`, short it for `hold` days, inverse-vol. Listings in the first
    month of the archive are skipped (not new, just where the data starts). Open shorts are inverse-vol and
    scaled together so summed |w| x daily vol = RISK_UNIT. Costs as in `run` (rank-tiered).
    Result (2022-26, 529 listings): Sharpe 0.10; gross +8.0 %/y but shorts PAY 3.3 %/y funding (crowded)
    and 2.3 %/y costs; 2023-24 lost, 2025-26 won. Killed as a standalone sleeve; counted as a trial."""
    age = P.notna().cumsum().where(P.notna())
    first = P.apply(lambda s: s.first_valid_index())
    new = first > P.index[0] + pd.Timedelta(days=31)
    liq = Q.rolling(wait, min_periods=wait).mean()
    start = (age == wait) & (liq >= min_qvol) & new.reindex(P.columns).to_numpy()[None, :]
    on = start.astype(float).replace(0.0, np.nan).ffill(limit=hold - 1).fillna(0.0).where(P.notna(), 0.0)
    dvol = np.log(P).diff().expanding(min_periods=2).std().where(P.notna())   # young coins: all history so far
    w = -on / dvol
    return (w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT).fillna(0.0)

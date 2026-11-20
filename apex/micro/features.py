"""Microstructure features on recorded L2 books and trades.

  ofi            Order-flow imbalance at L1 (Cont, Kukanov & Stoikov 2014), summed over a window
  microprice     Size-weighted mid (Stoikov 2018 first-order approximation)
  book_imbalance Depth imbalance over the top k levels, in [-1, 1]
  markouts       Signed mid move after each trade at several horizons — the adverse-selection
                 cost a passive quoter would have paid against that flow
  vpin           Volume-synchronised probability of informed trading (bulk-classified buckets)

2026 evidence on OFI is mixed (significant on some days, null on others, AR(1) often as good), so
every OFI-based rule must be benchmarked against an AR(1)-of-mid baseline and conditioned on the
liquidity state before it is trusted.
"""
from __future__ import annotations

from typing import Iterable

import numpy as np
import pandas as pd


def mid(book: pd.DataFrame) -> pd.Series:
    return (book["bid_px_0"] + book["ask_px_0"]) / 2


def microprice(book: pd.DataFrame) -> pd.Series:
    b, a = book["bid_sz_0"], book["ask_sz_0"]
    return (book["ask_px_0"] * b + book["bid_px_0"] * a) / (a + b)


def book_imbalance(book: pd.DataFrame, k: int = 5) -> pd.Series:
    bid = sum(book[f"bid_sz_{i}"].fillna(0) for i in range(k))
    ask = sum(book[f"ask_sz_{i}"].fillna(0) for i in range(k))
    return (bid - ask) / (bid + ask).replace(0, np.nan)


def ofi_events(book: pd.DataFrame) -> pd.Series:
    """Per-update L1 order-flow contribution e_n (CKS 2014)."""
    pb, qb = book["bid_px_0"], book["bid_sz_0"]
    pa, qa = book["ask_px_0"], book["ask_sz_0"]
    pb0, qb0, pa0, qa0 = pb.shift(), qb.shift(), pa.shift(), qa.shift()
    e_bid = np.where(pb > pb0, qb, np.where(pb == pb0, qb - qb0, -qb0))
    e_ask = np.where(pa < pa0, qa, np.where(pa == pa0, qa - qa0, -qa0))
    e = pd.Series(e_bid - e_ask, index=book.index)
    e.iloc[0] = 0.0
    return e


def ofi(book: pd.DataFrame, window: int = 10, normalise: bool = True) -> pd.Series:
    """Rolling OFI over `window` book updates; optionally scaled by mean L1 depth."""
    s = ofi_events(book).rolling(window, min_periods=1).sum()
    if normalise:
        depth = ((book["bid_sz_0"] + book["ask_sz_0"]) / 2).rolling(window * 10, min_periods=1).mean()
        s = s / depth
    return s


def markouts(trades: pd.DataFrame, book: pd.DataFrame, horizons_ms: Iterable[int] = (100, 1000, 5000, 30000)) -> pd.DataFrame:
    """For each trade, mid move (bps) h ms later, signed by aggressor direction.

    Positive = the aggressor was right = a passive counterparty lost that much (adverse selection).
    """
    clocks = {str(c) for f in (book, trades) if "ts_clock" in f for c in f["ts_clock"].dropna().unique()}
    if len(clocks) > 1:                                    # exchange stamps against this PC's: the lag between them would read as a markout
        raise ValueError(f"book and trades are on different clocks ({sorted(clocks)}): use one clock domain (recorder ts_clock)")
    m = pd.Series(mid(book).to_numpy(), index=book["ts"].to_numpy())
    m = m[~m.index.duplicated(keep="last")].sort_index()
    t = trades["ts"].to_numpy()
    sign = np.where(trades["buyer_maker"].to_numpy(), -1.0, 1.0)
    idx0 = np.clip(m.index.searchsorted(t, side="right") - 1, 0, len(m) - 1)
    m0 = m.to_numpy()[idx0]
    out = pd.DataFrame({"ts": t, "sign": sign, "qty": trades["qty"].to_numpy()})
    for h in horizons_ms:
        j = np.clip(m.index.searchsorted(t + h, side="right") - 1, 0, len(m) - 1)
        out[f"mo_{h}"] = sign * (m.to_numpy()[j] / m0 - 1) * 1e4
    return out


def vpin(trades: pd.DataFrame, bucket_volume: float, n_buckets: int = 50) -> pd.Series:
    """VPIN over equal-volume buckets using the exchange's aggressor flag (no bulk classification needed)."""
    q = trades["qty"].to_numpy()
    buy = np.where(trades["buyer_maker"].to_numpy(), 0.0, q)
    cum = np.cumsum(q)
    bucket = (cum // bucket_volume).astype(int)
    g = pd.DataFrame({"b": bucket, "q": q, "buy": buy}).groupby("b").sum()
    imb = (2 * g["buy"] - g["q"]).abs() / g["q"]
    return imb.rolling(n_buckets, min_periods=n_buckets // 2).mean()


def ofi_vs_ar1(book: pd.DataFrame, horizon: int = 10, window: int = 10) -> dict:
    """Honest benchmark: does OFI add out-of-sample R² over an AR(1) of mid returns?

    Fits on the first half, scores on the second half. Returns R² for AR(1), OFI and both.
    """
    mm = mid(book)
    fwd = (mm.shift(-horizon) / mm - 1) * 1e4
    past = (mm / mm.shift(horizon) - 1) * 1e4
    x_ofi = ofi(book, window)
    d = pd.DataFrame({"y": fwd, "ar": past, "ofi": x_ofi}).dropna()
    n = len(d) // 2
    if n < 100:
        return {"n": len(d)}
    tr, te = d.iloc[:n], d.iloc[n:]

    def r2(cols):
        X = np.column_stack([np.ones(len(tr))] + [tr[c] for c in cols])
        beta = np.linalg.lstsq(X, tr["y"].to_numpy(), rcond=None)[0]
        Xt = np.column_stack([np.ones(len(te))] + [te[c] for c in cols])
        res = te["y"].to_numpy() - Xt @ beta
        return float(1 - res.var() / te["y"].var())

    return {"n": len(d), "r2_ar1": r2(["ar"]), "r2_ofi": r2(["ofi"]), "r2_both": r2(["ar", "ofi"])}

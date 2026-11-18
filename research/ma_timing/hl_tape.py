"""The moving-average timing rule on Hyperliquid's own perps, from the PC's tape: daily closes (data/hl/xyz/d1, data/hl/d1) and the
real hourly funding each market paid (data/hl/xyz/funding, data/hl/funding_recent, data/hl/funding), summed per day.

Same rule and conventions as ma_timing.run: decided on day t's close, earned from t+1; a switch costs COST_BP; a long pays the day's
funding and a short earns it; cash earns nothing. Funding a market's file does not cover is charged at Hyperliquid's resting rate
(0.00125 % an hour) and counted in "funding_filled_days". Every market with at least MIN_DAYS of closes is run; every result is kept.
Run on the PC: python research/ma_timing/hl_tape.py  (writes results_hl.csv beside it)."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
HL = ROOT / "data" / "hl"
NS = (10, 20, 30, 50, 100, 200)
MIN_DAYS = 250
REST_HOURLY = 0.0000125
COST_BP = {"xyz": 10.0, "crypto": 6.5}


def daily_funding(paths) -> pd.Series:
    parts = []
    for p in paths:
        if p.exists():
            d = pd.read_parquet(p)
            if "rate" in d.columns and len(d):
                parts.append(d["rate"].astype(float))
    if not parts:
        return pd.Series(dtype=float)
    s = pd.concat(parts)
    s = s[~s.index.duplicated(keep="last")].sort_index()
    idx = pd.to_datetime(s.index)
    return s.groupby(idx.floor("D")).agg(["sum", "count"]).assign(sum=lambda x: x["sum"] * 24 / x["count"].clip(lower=1))["sum"]


def run(px: pd.Series, fund: pd.Series, n: int, cost_bp: float, use_funding: bool, short: bool = False) -> dict:
    df = pd.DataFrame({"c": px}).sort_index()
    df["f"] = fund.reindex(df.index) if use_funding else 0.0
    filled = int(df["f"].isna().sum()) if use_funding else 0
    df["f"] = df["f"].fillna(REST_HOURLY * 24 if use_funding else 0.0)
    r = df["c"].pct_change().fillna(0.0).values
    ma = df["c"].rolling(n).mean().values
    sig = np.where(np.isnan(ma), np.nan, np.where(df["c"].values > ma, 1.0, -1.0 if short else 0.0))
    pos = np.roll(sig, 1)
    pos[0] = np.nan
    ok = ~np.isnan(pos)
    pos, r, f = pos[ok], r[ok], df["f"].values[ok]
    turn = np.abs(np.diff(np.concatenate([[pos[0]], pos])))
    turn[0] = abs(pos[0])
    rule = np.cumprod(1.0 + pos * r - pos * f - turn * cost_bp * 1e-4)
    hold = np.cumprod(1.0 + r - f) * (1 - cost_bp * 1e-4)
    dd = lambda e: float((1 - e / np.maximum.accumulate(e)).max())
    return {"days": int(ok.sum()), "trades": int((turn > 0).sum()), "time_in": float((pos != 0).mean()), "rule": float(rule[-1]),
            "hold": float(hold[-1]), "ratio": float(rule[-1] / hold[-1]), "rule_dd": dd(rule), "hold_dd": dd(hold),
            "funding_filled_days": filled, "funding_paid_hold": float(f.sum())}


def markets():
    for p in sorted((HL / "xyz" / "d1").glob("xyz_*.parquet")):
        yield p.stem, "xyz", p, [HL / "xyz" / "funding" / p.name]
    for c in ("BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "BNB", "AVAX", "LINK", "SUI"):
        p = HL / "d1" / f"{c}.parquet"
        if p.exists():
            yield c, "crypto", p, [HL / "funding" / f"{c}.parquet", HL / "funding_recent" / f"{c}.parquet"]


def main() -> int:
    rows = []
    for name, kind, p, fps in markets():
        d = pd.read_parquet(p)
        px = d["c"].astype(float)
        px.index = pd.to_datetime(px.index).floor("D")
        px = px[px > 0]
        px = px[~px.index.duplicated(keep="last")].sort_index()
        if len(px) < MIN_DAYS:
            continue
        fund = daily_funding(fps)
        for n in NS:
            for short in (False, True):
                for use_f in (False, True):
                    x = run(px, fund, n, COST_BP[kind], use_f, short)
                    rows.append({"market": name, "kind": kind, "from": px.index[0].date(), "to": px.index[-1].date(), "n": n,
                                 "mode": "long/short" if short else "long/flat", "funding": "real funding" if use_f else "no funding", **x})
    out = pd.DataFrame(rows)
    out.to_csv(HERE / "results_hl.csv", index=False)
    print(len(out), "rows,", out.market.nunique(), "markets")
    return 0


if __name__ == "__main__":
    sys.exit(main())

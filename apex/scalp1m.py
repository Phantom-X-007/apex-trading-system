"""Minute-level "perfect moment" entries with layering — the owner's manual method, built properly.

PRE-REGISTERED 2026-11-01, written before any 1-minute data was run. Trial cluster 24; all 16 variants
below count in the DSR.

Data: Binance USD-M perps, 1-minute bars with taker-buy volume, 10 most liquid coins, 2024-01 .. 2026-09
(scripts/fetch_1m.py). Executed on Hyperliquid fees: taker 4.5 bp + 2 bp slippage, maker 1.5 bp.

The moment (long; shorts mirrored), at a minute close t, no time-of-day limit:
  direction   D = +1: the daily ts_trend sign from the hourly archive, shifted one hour so it is known
  right place close breaks the prior 60-minute high, and the minute closes up
  volume in   minute quote volume >= m x its trailing 24 h median minute (m in {3, 5}) AND taker-buy share
              >= 60 % (aggressive buyers, not just volume)
Entry mode:
  taker  buy at the next minute's open
  maker  rest a limit buy at the broken 60-minute high for 5 minutes; filled only if price trades 1 bp
         through it (a retest), else cancelled. This attacks the cost problem directly.
Layering: each later minute that is again "the moment" in the same direction while the newest layer is in
  profit adds one equal-risk layer (same entry mode), at most 4. Units per layer = RISK / A, A = 1-hour
  sigma in price (24 h of 1-minute returns x sqrt(60)).
Exit (always taker), checked on minute closes, plus a D flip:
  literal  the newest layer is under water at a minute close -> close everything at the next open
  buffer   layer 1 stop entry - 1 A; from layer 2 the stop is the newest entry - 0.5 A (intrabar, on lows)
Base grid: m {3, 5} x entry {taker, maker} x exit {literal, buffer} = 8.
Meta-label (8 more): on every base variant, a walk-forward model decides which moments to take.
  Features at the moment: volume ratio, taker share, trade-count ratio, breakout size / A, 15/60/240-minute
  returns / A, bar range / A, continuous trend score, BTC's 15-minute move / its A, hour of day.
  Label: the campaign's net result in R. Pooled HistGradientBoostingRegressor, retrained each quarter on
  campaigns that ended before the quarter; first test quarter 2024-10. Take a moment only if prediction
  > 0; the masked book is re-simulated end to end. Judged on 2024-10 .. 2026-09 against its base variant
  on the same span.
Funding is not charged (median hold is reported; holds are expected to be minutes to hours).
"""
from __future__ import annotations

import itertools
import math
from pathlib import Path

import numba as nb
import numpy as np
import pandas as pd

COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "AVAX", "LINK", "SUI", "ADA"]
TAKER = (4.5 + 2.0) * 1e-4
MAKER = 1.5e-4
THRU = 1e-4
RISK = 0.01
MAX_LAYERS = 4
MAKER_TTL = 5


@nb.njit(cache=True)
def kernel(o, h, l, c, D, A, go, lvl, maker, buffer, max_layers):
    n = len(c)
    pnl = np.zeros(n)
    cs = np.full(n // 2 + 1, -1, np.int64)       # campaign start (event minute)
    ce = np.zeros(n // 2 + 1, np.int64)
    cl = np.zeros(n // 2 + 1, np.int64)
    cp = np.zeros(n // 2 + 1)
    nc = 0
    side = 0
    nlay = 0
    q = 0.0
    last = 0.0
    stop = 0.0
    pend = 0          # 1 open, 2 add, 3 close
    pside = 0
    plvl = 0.0
    pexp = 0
    pev = 0
    cev = 0
    camp = 0.0
    for t in range(1, n):
        if c[t] != c[t] or o[t] != o[t] or c[t - 1] != c[t - 1]:
            continue
        ref = c[t - 1]
        filled = False
        if pend == 3:
            if side != 0:
                x = side * q * (o[t] - ref) - q * o[t] * TAKER
                pnl[t] += x
                camp += x
                cs[nc] = cev; ce[nc] = t; cl[nc] = nlay; cp[nc] = camp; nc += 1
                side = 0; nlay = 0; q = 0.0
            pend = 0
        elif pend == 1 or pend == 2:
            a = A[t - 1]
            px = -1.0
            fee = TAKER
            if a > 0:
                if maker == 0:
                    px = o[t]
                else:
                    fee = MAKER
                    if pside > 0 and l[t] < plvl * (1 - THRU):
                        px = min(plvl, o[t])
                    elif pside < 0 and h[t] > plvl * (1 + THRU):
                        px = max(plvl, o[t])
            if px > 0:
                if side == 0:
                    side = pside; nlay = 0; q = 0.0; camp = 0.0; cev = pev
                x = side * q * (px - ref)
                u = RISK / a
                x -= u * px * fee
                pnl[t] += x
                camp += x
                q += u
                nlay += 1
                last = px
                ref = px
                filled = True
                if nlay == 1:
                    stop = px - side * a
                else:
                    stop = px - side * 0.5 * a
                pend = 0
            elif maker == 0 or t >= pexp or a <= 0:
                pend = 0
        if side != 0:
            if buffer == 1:
                gap = (side > 0 and o[t] <= stop) or (side < 0 and o[t] >= stop)
                hit = (side > 0 and l[t] <= stop) or (side < 0 and h[t] >= stop)
                if hit:
                    fx = o[t] if (gap and not filled) else stop
                    x = side * q * (fx - ref) - q * fx * TAKER
                    pnl[t] += x
                    camp += x
                    cs[nc] = cev; ce[nc] = t; cl[nc] = nlay; cp[nc] = camp; nc += 1
                    side = 0; nlay = 0; q = 0.0; pend = 0
                    continue
            x = side * q * (c[t] - ref)
            pnl[t] += x
            camp += x
            if D[t] != side:
                pend = 3
            elif buffer == 0 and side * (c[t] - last) < 0:
                pend = 3
            elif pend == 0 and nlay < max_layers and go[t] == side and side * (c[t] - last) > 0:
                pend = 2; pside = side; plvl = lvl[t] if maker == 1 else c[t]; pexp = t + MAKER_TTL
        elif pend == 0 and go[t] != 0:
            pend = 1; pside = go[t]; plvl = lvl[t]; pexp = t + MAKER_TTL; pev = t
    if side != 0:
        cs[nc] = cev; ce[nc] = n - 1; cl[nc] = nlay; cp[nc] = camp; nc += 1
    return pnl, cs[:nc], ce[:nc], cl[:nc], cp[:nc]


def trend_direction(idx: pd.DatetimeIndex, coin: str, archive: str = "data/archive"):
    from .edges import hourly_vol
    d = pd.read_parquet(f"{archive}/perp_{coin}_1h.parquet")
    P = d["close"]
    hv = hourly_vol(P.to_frame())[P.name]
    dvol = hv * math.sqrt(24)
    z = sum(((np.log(P) - np.log(P.shift(24 * n))) / (dvol * math.sqrt(n))).clip(-3, 3) for n in (20, 60, 120)) / 3
    z.index = z.index + pd.Timedelta(hours=1)                 # bar t (open-time label) closes at t+1h
    D = np.sign(z).where(z.index.hour == 1).ffill()            # updated at the 00 UTC bar's close
    return D.reindex(idx, method="ffill").fillna(0.0), z.reindex(idx, method="ffill")


def coin_frame(coin: str, m: float, btc: pd.DataFrame | None = None, m1: str = "data/m1"):
    df = pd.read_parquet(f"{m1}/{coin}.parquet").astype(np.float64)
    c, o = df["close"], df["open"]
    D, z = trend_direction(df.index, coin)
    r = np.log(c).diff()
    A = (r.rolling(1440, min_periods=720).std().shift(1) * math.sqrt(60) * c)
    med = df["qvol"].rolling(1440, min_periods=720).median().shift(1)
    nmed = df["n"].rolling(1440, min_periods=720).median().shift(1)
    vr = df["qvol"] / med
    ts = (df["tbq"] / df["qvol"]).where(df["qvol"] > 0)
    H60 = df["high"].rolling(60).max().shift(1)
    L60 = df["low"].rolling(60).min().shift(1)
    long_ = (D > 0) & (c > H60) & (c > o) & (vr >= m) & (ts >= 0.6)
    short = (D < 0) & (c < L60) & (c < o) & (vr >= m) & (ts <= 0.4)
    go = np.where(long_, 1, np.where(short, -1, 0)).astype(np.int64)
    lvl = np.where(go > 0, H60, np.where(go < 0, L60, np.nan))
    feat = pd.DataFrame({
        "vr": vr, "tshare": ts, "nr": df["n"] / nmed,
        "brk": np.where(go > 0, c - H60, L60 - c) / A,
        "r15": (c - c.shift(15)) / A, "r60": (c - c.shift(60)) / A, "r240": (c - c.shift(240)) / A,
        "rng": (df["high"] - df["low"]) / A, "trend": z, "hour": df.index.hour + df.index.minute / 60,
    }, index=df.index)
    if btc is not None:
        feat["btc15"] = ((btc["close"] - btc["close"].shift(15)) / btc["A"]).reindex(df.index)
    else:
        feat["btc15"] = feat["r15"]
    feat["dir"] = go
    for k in ("r15", "r60", "r240", "btc15", "trend"):
        feat[k] = feat[k] * go                      # signed so "with the trade" is positive
    return {"df": df, "D": D.to_numpy(float), "A": A.to_numpy(float), "go": go, "lvl": np.nan_to_num(lvl),
            "feat": feat}


def run(cf, maker: int, buffer: int, go=None):
    df = cf["df"]
    arr = [df[k].to_numpy(float) for k in ("open", "high", "low", "close")]
    pnl, cs, ce, cl, cp = kernel(*arr, cf["D"], cf["A"], cf["go"] if go is None else go, cf["lvl"],
                                 maker, buffer, MAX_LAYERS)
    camps = pd.DataFrame({"ev": cs, "end": ce, "layers": cl, "pnl": cp})
    camps["t_ev"], camps["t_end"] = df.index[cs], df.index[ce]
    return pd.Series(pnl, index=df.index).resample("1D").sum(), camps


def summarize(daily: pd.Series, camps: pd.DataFrame, start=None) -> dict:
    from .backtest.metrics import probabilistic_sharpe
    if start is not None:
        daily = daily[start:]
        camps = camps[camps["t_ev"] >= start]
    sd = daily.std()
    sr = float(daily.mean() / sd * math.sqrt(365)) if sd > 0 else 0.0
    days = max((daily.index[-1] - daily.index[0]).days, 1)
    eq = (daily / sd * (0.10 / math.sqrt(365))).cumsum() if sd > 0 else daily * 0
    yrs = {str(y): round(float(g.mean() / g.std() * math.sqrt(365)), 2) if g.std() > 0 else None
           for y, g in daily.groupby(daily.index.year)}
    out = {"sharpe": round(sr, 3), "by_year": yrs, "psr": round(float(probabilistic_sharpe(daily)), 3),
           "maxdd_at_10vol": round(float((eq - eq.cummax()).min()), 3)}
    if len(camps):
        R = camps["pnl"] / RISK
        hold = (camps["t_end"] - camps["t_ev"]).dt.total_seconds() / 60
        out.update({"campaigns": int(len(camps)), "per_day": round(len(camps) / days, 1),
                    "fills_per_day": round(float(camps["layers"].sum() * 2 / days), 1),
                    "avg_layers": round(float(camps["layers"].mean()), 2), "win_rate": round(float((R > 0).mean()), 3),
                    "avg_R": round(float(R.mean()), 4), "median_hold_min": round(float(hold.median()), 1)})
    return out


FEATS = ["vr", "tshare", "nr", "brk", "r15", "r60", "r240", "rng", "trend", "hour", "btc15"]


def meta_mask(frames: dict, camps_by: dict, first_test: str = "2024-10-01"):
    """Walk-forward quarterly: predict R for every moment from campaigns that ended before the quarter."""
    from sklearn.ensemble import HistGradientBoostingRegressor
    X, y, t_end, t_ev = [], [], [], []
    for coin, camps in camps_by.items():
        f = frames[coin]["feat"]
        X.append(f.iloc[camps["ev"].to_numpy()][FEATS].to_numpy())
        y.append((camps["pnl"] / RISK).clip(-5, 20).to_numpy())
        t_end.append(camps["t_end"].to_numpy()); t_ev.append(camps["t_ev"].to_numpy())
    X, y, t_end = np.vstack(X), np.concatenate(y), np.concatenate(t_end)
    quarters = pd.date_range(first_test, "2026-10-01", freq="QS")
    masks = {coin: np.zeros(len(fr["go"]), np.int64) for coin, fr in frames.items()}
    for q0, q1 in zip(quarters[:-1], quarters[1:]):
        tr = t_end < np.datetime64(q0)
        model = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
                                              min_samples_leaf=200, l2_regularization=1.0, random_state=0)
        model.fit(X[tr], y[tr])
        for coin, fr in frames.items():
            idx = fr["feat"].index
            sel = np.flatnonzero((fr["go"] != 0) & (idx >= q0) & (idx < q1))
            if len(sel):
                p = model.predict(fr["feat"].iloc[sel][FEATS].to_numpy())
                masks[coin][sel[p > 0]] = fr["go"][sel[p > 0]]
    return masks


def sweep(coins=COINS):
    rows = []
    for m in (3.0, 5.0):
        btc_df = pd.read_parquet("data/m1/BTC.parquet").astype(np.float64)
        rb = np.log(btc_df["close"]).diff()
        btc_df["A"] = rb.rolling(1440, min_periods=720).std().shift(1) * math.sqrt(60) * btc_df["close"]
        frames = {c: coin_frame(c, m, None if c == "BTC" else btc_df) for c in coins if Path(f"data/m1/{c}.parquet").exists()}
        for maker, buffer in itertools.product((0, 1), (0, 1)):
            name = f"m{m:g}_{'maker' if maker else 'taker'}_{'buffer' if buffer else 'literal'}"
            dailies, camps_by = {}, {}
            for coin, cf in frames.items():
                dailies[coin], camps_by[coin] = run(cf, maker, buffer)
            book = pd.DataFrame(dailies).fillna(0).sum(axis=1)
            allc = pd.concat(camps_by.values())
            rows.append({"variant": name, "span": "full", **summarize(book, allc)})
            rows.append({"variant": name, "span": "oos_2024Q4+", **summarize(book, allc, "2024-10-01")})
            print(rows[-2], "\n", rows[-1], flush=True)
            masks = meta_mask(frames, camps_by)
            md, mc = {}, {}
            for coin, cf in frames.items():
                md[coin], mc[coin] = run(cf, maker, buffer, go=masks[coin])
            mbook = pd.DataFrame(md).fillna(0).sum(axis=1)
            rows.append({"variant": name + "+meta", "span": "oos_2024Q4+",
                         **summarize(mbook, pd.concat(mc.values()), "2024-10-01")})
            print(rows[-1], flush=True)
    return pd.DataFrame(rows)


if __name__ == "__main__":
    tab = sweep()
    Path("reports").mkdir(exist_ok=True)
    tab.to_json("reports/scalp1m_sweep.json", orient="records", indent=1)
    print(tab.drop(columns=["by_year"]).to_string())


def event_study(cf, horizons=(1, 5, 15, 60, 240, 1440)):
    """Diagnostic (not a trial): signed forward move after each moment, from the next minute's open, in bp
    and in units of A. Positive = price went the trade's way. Compare with the 13 bp taker round trip."""
    df, go = cf["df"], cf["go"]
    ev = np.flatnonzero(go != 0)
    ev = ev[ev + max(horizons) + 1 < len(go)]
    o, c = df["open"].to_numpy(), df["close"].to_numpy()
    s, A = go[ev], cf["A"][ev]
    out = {}
    for hz in horizons:
        mv = s * (c[ev + hz] - o[ev + 1])
        out[hz] = {"bp": round(float(np.nanmean(mv / o[ev + 1]) * 1e4), 2), "A": round(float(np.nanmean(mv / A)), 3),
                   "hit": round(float(np.nanmean(mv > 0)), 3)}
    return len(ev), out

"""ICT / SMC setups as the owner trades them: liquidity grabs, fair value gaps, volume profile, HTF bias.

PRE-REGISTERED 2026-11-01, written before any of it was run. Trial cluster 26 (16 variants).
Data: 1-minute Binance perps, 10 coins (data/m1). DEVELOPMENT 2024-01 .. 2025-12. The 2026-01 .. 2026-09
HOLDOUT stays locked until a variant passes development; it is then run once.
Signals are formed on TF bars (5 m or 15 m, resampled from 1 m, known at the bar's close); every fill,
stop and target is then simulated minute by minute on the 1-minute bars.

Definitions (bearish shown; bullish is the mirror):
  liquidity pool   the highest high of the prior L TF bars (L = 4 h: 48 x 5 m or 16 x 15 m), excluding the
                   last 2 bars
  liquidity grab   a TF bar trades above the pool and closes back below it (a sweep / stop run)
  displacement     a bar whose body >= 1.0 x ATR(14 TF bars) closing in the lower third of its range
  FVG              three bars a, b, c with c.high < a.low (a gap left by the displacement bar b);
                   zone = [c.high, a.low], midpoint = consequent encroachment
  volume profile   the prior 24 h of 1-minute volume, binned in 60 price bins: POC and the 70 % value
                   area (VAL..VAH)
  HTF bias         the daily ts_trend sign (as in apex.edges), lagged so it is known
Setups:
  S1 grab -> FVG   a grab, then within 6 TF bars a bearish displacement leaves an FVG; sell limit at the
                   FVG midpoint, valid 12 TF bars; stop 1 bp beyond the highest high since the grab;
                   target 2R or 3R (limit). Cancelled if the target trades before the fill.
                   Filters: none | HTF bias agrees | grab bar's high above the 24 h VAH (swept outside value)
  S2 grab only     sell at the next open after the grab bar; stop beyond the grab high; target 2R
  S3 FVG only      any displacement FVG; limit at midpoint; stop beyond bar a's high; target 2R
Grid: S1 TF {5, 15} x target {2R, 3R} x filter {none, htf, vp} = 12; S2 TF {5, 15} = 2; S3 TF {5, 15} = 2.
Trade management: one trade (or pending order) per coin at a time; time-out 24 h -> exit at market.
  If a single minute touches both stop and target, the stop is assumed (conservative).
  Setups with a stop distance under 10 bp or over 3 % are skipped (costs / gaps would dominate).
Costs (Hyperliquid): limit fills 1.5 bp (needing a 1 bp trade-through), market / stop exits 4.5 + 2 bp.
Sizing: 0.5 % of equity risked per trade; daily P&L = sum of R x 0.005.
Pass: development Sharpe >= 1.0 with both halves (2024, 2025) positive and avg R > 0 after costs; then the
  holdout must be positive with Sharpe >= 0.5.
"""
from __future__ import annotations

import itertools
import math
from pathlib import Path

import numpy as np
import pandas as pd

from .scalp1m import COINS, trend_direction

MAKER, TAKER, THRU = 1.5e-4, 6.5e-4, 1e-4
RISK = 0.005
DEV_END = pd.Timestamp("2026-01-01")


def tf_bars(df: pd.DataFrame, tf: int) -> pd.DataFrame:
    b = df.resample(f"{tf}min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "qvol": "sum"}).dropna()
    b["t_close"] = b.index + pd.Timedelta(minutes=tf)            # known at this minute
    tr = pd.concat([b["high"] - b["low"], (b["high"] - b["close"].shift()).abs(),
                    (b["low"] - b["close"].shift()).abs()], axis=1).max(axis=1)
    b["atr"] = tr.rolling(14).mean().shift(1)
    return b


def value_area(m1: pd.DataFrame, t_end: pd.Timestamp, bins: int = 60):
    w = m1.loc[t_end - pd.Timedelta(hours=24): t_end - pd.Timedelta(minutes=1)]
    if len(w) < 600:
        return np.nan, np.nan, np.nan
    px = ((w["high"] + w["low"] + w["close"]) / 3).to_numpy()
    edges = np.linspace(w["low"].min(), w["high"].max(), bins + 1)
    vol, _ = np.histogram(px, bins=edges, weights=w["qvol"].to_numpy())
    poc = int(vol.argmax())
    lo = hi = poc
    tot, acc = vol.sum(), vol[poc]
    while acc < 0.7 * tot and (lo > 0 or hi < bins - 1):
        up = vol[hi + 1] if hi < bins - 1 else -1
        dn = vol[lo - 1] if lo > 0 else -1
        if up >= dn:
            hi += 1; acc += vol[hi]
        else:
            lo -= 1; acc += vol[lo]
    mid = (edges[:-1] + edges[1:]) / 2
    return mid[poc], edges[lo], edges[hi + 1]


def setups(b: pd.DataFrame, tf: int, kind: str, rr: float, filt: str, D: pd.Series, m1: pd.DataFrame):
    """Candidate orders: (t_signal, side, entry or nan for market, stop, target, valid_until)."""
    L = 240 // tf
    H, Lo, C, O, atr = (b[k].to_numpy() for k in ("high", "low", "close", "open", "atr"))
    pool_hi = pd.Series(H).shift(2).rolling(L).max().to_numpy()
    pool_lo = pd.Series(Lo).shift(2).rolling(L).min().to_numpy()
    rng = H - Lo
    disp_dn = (O - C >= atr) & (C <= Lo + rng / 3)
    disp_up = (C - O >= atr) & (C >= H - rng / 3)
    grab_dn = (H > pool_hi) & (C < pool_hi)          # swept highs -> bearish
    grab_up = (Lo < pool_lo) & (C > pool_lo)
    tc = b["t_close"].to_numpy()
    d_at = D.reindex(b["t_close"], method="ffill").to_numpy()
    out = []
    n = len(b)
    gap_dn = np.zeros(n, bool); gap_up = np.zeros(n, bool)
    gap_dn[1:-1] = H[2:] < Lo[:-2]
    gap_up[1:-1] = Lo[2:] > H[:-2]
    cand = (disp_dn & gap_dn) | (disp_up & gap_up) if kind == "S3" else (grab_dn | grab_up)
    for i in np.flatnonzero(cand):
        if i < L + 3 or i >= n - 2:
            continue
        for side in (-1, 1):
            grab = grab_dn[i] if side < 0 else grab_up[i]
            if kind == "S2":
                if not grab:
                    continue
                stop = H[i] * (1 + THRU) if side < 0 else Lo[i] * (1 - THRU)
                out.append((tc[i], side, np.nan, stop, None, rr, i))
                continue
            if kind == "S3":
                j = i                                    # displacement bar b = j, FVG needs a=j-1, c=j+1
                disp = disp_dn[j] if side < 0 else disp_up[j]
                if not disp or j + 1 >= n:
                    continue
                gap = (H[j + 1] < Lo[j - 1]) if side < 0 else (Lo[j + 1] > H[j - 1])
                if not gap:
                    continue
                top, bot = (Lo[j - 1], H[j + 1]) if side < 0 else (Lo[j + 1], H[j - 1])
                entry = (top + bot) / 2
                stop = H[j - 1] * (1 + THRU) if side < 0 else Lo[j - 1] * (1 - THRU)
                out.append((tc[j + 1], side, entry, stop, tc[min(j + 1 + 12, n - 1)], rr, j + 1))
                continue
            if not grab:
                continue
            if filt == "htf" and d_at[i] != side:
                continue
            if filt == "vp":
                poc, val, vah = value_area(m1, pd.Timestamp(tc[i]))
                if not np.isfinite(vah) or (side < 0 and not H[i] > vah) or (side > 0 and not Lo[i] < val):
                    continue
            for j in range(i + 1, min(i + 7, n - 1)):
                disp = disp_dn[j] if side < 0 else disp_up[j]
                gap = (H[j + 1] < Lo[j - 1]) if side < 0 else (Lo[j + 1] > H[j - 1])
                if disp and gap:
                    top, bot = (Lo[j - 1], H[j + 1]) if side < 0 else (Lo[j + 1], H[j - 1])
                    entry = (top + bot) / 2
                    ext = H[i:j + 2].max() if side < 0 else Lo[i:j + 2].min()
                    stop = ext * (1 + THRU) if side < 0 else ext * (1 - THRU)
                    out.append((tc[j + 1], side, entry, stop, tc[min(j + 1 + 12, n - 1)], rr, j + 1))
                    break
    return out


def simulate(m1: pd.DataFrame, orders, timeout_min: int = 1440):
    idx = m1.index
    o, h, l, c = (m1[k].to_numpy(np.float64) for k in ("open", "high", "low", "close"))
    pos = idx.searchsorted([x[0] for x in orders])
    busy = -1
    trades = []
    for (ts, side, entry, stop, valid, rr, _), s in sorted(zip(orders, pos), key=lambda z: z[1]):
        if s <= busy or s >= len(c) - 2:
            continue
        if np.isnan(entry):                                  # market entry at this minute's open
            f, px, fee_in = s, o[s], TAKER
        else:
            e = idx.searchsorted(valid) if valid is not None else s + 1
            e = min(max(e, s + 1), len(c) - 1)
            risk0 = abs(entry - stop)
            tgt0 = entry + side * rr * risk0
            hh, ll = h[s:e], l[s:e]
            fill = (hh >= entry * (1 + THRU)) if side < 0 else (ll <= entry * (1 - THRU))
            ran = (ll <= tgt0) if side < 0 else (hh >= tgt0)
            fi = int(fill.argmax()) if fill.any() else -1
            ri = int(ran.argmax()) if ran.any() else -1
            if fi < 0 or (0 <= ri < fi):
                busy = s + (fi if fi >= 0 else e - s)
                continue
            f, px, fee_in = s + fi, entry, MAKER
        risk = abs(px - stop)
        if not (10e-4 * px <= risk <= 0.03 * px) or (side < 0 and stop <= px) or (side > 0 and stop >= px):
            busy = f
            continue
        tgt = px + side * rr * risk
        end = min(f + timeout_min, len(c) - 1)
        hh, ll = h[f:end + 1], l[f:end + 1]
        st = (hh >= stop) if side < 0 else (ll <= stop)
        tg = (ll <= tgt) if side < 0 else (hh >= tgt)
        if np.isnan(entry) is False and f == s:
            pass
        si = int(st.argmax()) if st.any() else 10 ** 9
        gi = int(tg.argmax()) if tg.any() else 10 ** 9
        if si == 10 ** 9 and gi == 10 ** 9:
            xi, xp, fee_out = end, c[end], TAKER
        elif si <= gi:
            xi, xp, fee_out = f + si, stop, TAKER
            if side < 0 and o[f + si] > stop and si > 0:
                xp = o[f + si]                               # gapped through the stop
            if side > 0 and o[f + si] < stop and si > 0:
                xp = o[f + si]
        else:
            xi, xp, fee_out = f + gi, tgt, MAKER
        R = (side * (xp - px) - (fee_in + fee_out) * px) / risk
        trades.append((idx[f], idx[xi], side, R, risk / px * 1e4))
        busy = xi
    return pd.DataFrame(trades, columns=["t_in", "t_out", "side", "R", "risk_bp"])


GRID = ([("S1", tf, rr, f) for tf, rr, f in itertools.product((5, 15), (2.0, 3.0), ("none", "htf", "vp"))]
        + [("S2", tf, 2.0, "none") for tf in (5, 15)] + [("S3", tf, 2.0, "none") for tf in (5, 15)])


def evaluate(tr: pd.DataFrame, start, end) -> dict:
    tr = tr[(tr["t_in"] >= start) & (tr["t_in"] < end)]
    days = pd.date_range(start, end - pd.Timedelta(days=1), freq="D")
    daily = (tr.set_index("t_in")["R"] * RISK).resample("1D").sum().reindex(days, fill_value=0.0)
    sr = lambda d: round(float(d.mean() / d.std() * math.sqrt(365)), 2) if d.std() > 0 else 0.0
    wins, losses = tr.loc[tr["R"] > 0, "R"].sum(), -tr.loc[tr["R"] < 0, "R"].sum()
    return {"trades": int(len(tr)), "per_day": round(len(tr) / len(days), 2), "win": round(float((tr["R"] > 0).mean()), 3) if len(tr) else None,
            "avg_R": round(float(tr["R"].mean()), 3) if len(tr) else None, "pf": round(float(wins / losses), 2) if losses else None,
            "median_risk_bp": round(float(tr["risk_bp"].median()), 1) if len(tr) else None,
            "sharpe": sr(daily), "by_year": {str(y): sr(g) for y, g in daily.groupby(daily.index.year)},
            "ann_ret": round(float(daily.mean() * 365), 3)}


def run_grid(holdout: bool = False):
    frames = {c: pd.read_parquet(f"data/m1/{c}.parquet").astype(np.float64) for c in COINS}
    Ds = {c: trend_direction(frames[c].index[::60], c)[0] for c in COINS}
    rows = []
    for kind, tf, rr, filt in GRID:
        allt = []
        for coin, m1 in frames.items():
            b = tf_bars(m1, tf)
            od = setups(b, tf, kind, rr, filt, Ds[coin], m1)
            t = simulate(m1, od)
            t["coin"] = coin
            allt.append(t)
        tr = pd.concat(allt)
        name = f"{kind}_tf{tf}_rr{rr:g}_{filt}"
        tr.to_parquet(f"data/m1/_smc_{name}.parquet")
        r = {"variant": name, **evaluate(tr, pd.Timestamp("2024-01-02"), DEV_END)}
        if holdout:
            r["HOLDOUT"] = evaluate(tr, DEV_END, pd.Timestamp("2026-10-01"))
        rows.append(r)
        print(r, flush=True)
    return pd.DataFrame(rows)


if __name__ == "__main__":
    tab = run_grid()
    tab.to_json("reports/smc_dev.json", orient="records", indent=1)
    print(tab.drop(columns=["by_year"]).to_string())

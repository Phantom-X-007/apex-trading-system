"""Cluster 211: the owner's TradingView gold strategies, rebuilt from their Pine source and run on real gold prices.

Source: HQ/03_TRADING/Params_and_Algos/ALGOS/*/ *.docx (Pine inside the documents), read only. The owner's Strategy Tester exports in
HQ/03_TRADING/Docs and 372 optimizer files in HQ/03_TRADING/Backtests were run with 0 % commission (99 % of 98,077 settings), and SuperATR
has no stop loss: it takes profit in 10 % slices at seven levels and closes the rest when the trend flips, so its 86 % "win rate" counts
each slice as a trade. This module asks the one question those exports cannot: does the rule make money on gold, net of a real venue's cost?

Registered before any result was seen (2026-11-08):
  data         PAXGUSDT 5-minute bars (Binance spot, a gold-backed token), data/PAXGUSDT_M5.csv
  development  2024-06-01 .. 2025-02-28, the dates the owner's TradingView runs covered
  holdout      2025-03-01 .. 2026-10-31, opened only if development passes, once
  fills        signals on a bar's close, orders at the next bar's open; take-profit limits fill at their price when a later bar reaches it
  cost         10 bp a round trip, charged on every unit traded: Hyperliquid's PAXG perp is 4.5 bp taker a side plus about 1 bp of spread.
               Also shown before cost and at 2 bp, which only a broker outside the venue list offers
  control      as many signals as the rule gives, at random bars with random sides, through the same exits, 200 draws
  pass         development net Sharpe >= 0.75 at 10 bp, and above the control's 95th percentile
Two settings: the source's defaults, and the owner's tuned run (TUNED, read from the export's Properties sheet: slower averages, other targets,
up to 5 stacked entries). The tuned settings were optimised on the development dates, so for them development only shows whether the export
reproduces net of cost, under the same bar; the holdout is their real test. One trial cluster for the family, whatever number of rules is run.

python -m apex.tv_gold
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

DATA = Path("data/PAXGUSDT_M5.csv")
DEV = (pd.Timestamp("2024-06-01"), pd.Timestamp("2025-02-28 23:59"))
HOLDOUT = (pd.Timestamp("2025-03-01"), pd.Timestamp("2026-10-31 23:59"))
COST_BP = 10.0
PASS_SHARPE = 0.75
CONTROL_DRAWS = 200


def load(path: Path = DATA) -> pd.DataFrame:
    d = pd.read_csv(path, parse_dates=["time"]).set_index("time").sort_index()
    return d[~d.index.duplicated(keep="last")][["open", "high", "low", "close"]].astype(float)


def superatr_signals(d: pd.DataFrame, short_period=3, long_period=7, momentum_period=7, atr_sma_period=7, threshold=1.618) -> pd.Series:
    """+1 long entry, -1 short entry, 0 nothing, on each bar's close. The Pine source, line by line."""
    c, h, l = d["close"], d["high"], d["low"]
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    mom = c - c.shift(momentum_period)
    sd = c.rolling(momentum_period).std(ddof=0)                     # Pine's ta.stdev is the population figure
    mf = (mom / sd.replace(0, np.nan)).fillna(0.0).abs()
    s_atr, l_atr = tr.rolling(short_period).mean(), tr.rolling(long_period).mean()
    a_atr = (s_atr * mf + l_atr) / (1 + mf)
    strength = (mom / a_atr.replace(0, np.nan)).fillna(0.0).rolling(momentum_period).mean()
    s_ma, l_ma = c.rolling(short_period).mean(), c.rolling(long_period).mean()
    sig = pd.Series(0, index=d.index)
    sig[(s_ma > l_ma) & (strength > threshold)] = 1
    sig[(s_ma < l_ma) & (strength < -threshold)] = -1
    a_sma = a_atr.rolling(atr_sma_period).mean()
    ok = ((sig == 1) & (c > s_ma) & (a_atr > a_sma)) | ((sig == -1) & (c < s_ma) & (a_atr > a_sma))
    return sig.where(ok, 0)


def atr(d: pd.DataFrame, n: int = 14) -> pd.Series:
    """Pine's ta.atr: Wilder's average of true range."""
    c = d["close"]
    tr = pd.concat([d["high"] - d["low"], (d["high"] - c.shift()).abs(), (d["low"] - c.shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


DEFAULTS = dict(short_period=3, long_period=7, momentum_period=7, atr_sma_period=7, threshold=1.618, atr_len=14, atr_tp=(2.618, 5.0, 10.0, 13.82),
                pct_tp=(3.0, 8.0, 17.0), atr_slice=10.0, pct_slice=10.0, pyramiding=1, stop_atr=None)
# The owner's tuned run, from the Properties sheet of HQ/03_TRADING/Docs/SuperATR_7-Step_Profit_-_Strategy__ICMARKETS_XAUUSD_2025-02-20.xlsx
TUNED = dict(short_period=6, long_period=71, momentum_period=112, atr_sma_period=118, threshold=1.75, atr_len=14, atr_tp=(2.618, 12.15, 27.0, 23.31),
             pct_tp=(1.9, 1.6, 4.2), atr_slice=10.0, pct_slice=17.0, pyramiding=5)


def bar_funding(index: pd.DatetimeIndex, rate: Optional[pd.Series]) -> np.ndarray:
    """For each bar i, the sum of Hyperliquid's hourly funding settlements in (t_i, t_i+1] (the next bar's start; the last bar one bar on). A settlement
    at T charges what was held just before T, so a position still held at the end of bar i pays exactly these. Settled funding only: no estimate."""
    n = len(index)
    if rate is None or not len(rate) or not n:
        return np.zeros(n)
    r = rate.sort_index()
    r = r[~r.index.duplicated(keep="last")]
    cum = np.r_[0.0, np.cumsum(r.to_numpy(float))]
    t = r.index.to_numpy()
    step = (index[1] - index[0]) if n > 1 else pd.Timedelta(hours=1)
    ends = np.r_[index[1:].to_numpy(), (index[-1] + step).to_datetime64()]
    return cum[np.searchsorted(t, ends, side="right")] - cum[np.searchsorted(t, index.to_numpy(), side="right")]


def settled(rate: Optional[pd.Series], lo, hi) -> float:
    """Sum of funding settlements in (lo, hi]."""
    return settler(rate)(lo, hi)


def settler(rate: Optional[pd.Series]):
    """settled() for many spans over one series: sorted once, each span by binary search on its cumulative sum."""
    if rate is None or not len(rate):
        return lambda lo, hi: 0.0
    r = rate.sort_index()
    r = r[~r.index.duplicated(keep="last")]
    t, cum = r.index.to_numpy(), np.r_[0.0, np.cumsum(r.to_numpy(float))]

    def f(lo, hi) -> float:
        a = np.searchsorted(t, pd.Timestamp(lo).to_datetime64(), side="right")
        b = np.searchsorted(t, pd.Timestamp(hi).to_datetime64(), side="right")
        return float(cum[b] - cum[a]) if b > a else 0.0
    return f


def simulate_superatr(d: pd.DataFrame, sig: Optional[pd.Series] = None, prm: Optional[dict] = None, rate: Optional[pd.Series] = None) -> pd.DataFrame:
    """As Pine runs it. A signal on a bar's close fills at the next open: an opposite one closes every lot first, and a same-side one adds a lot while
    fewer than `pyramiding` are open. Each lot has its own exits, as strategy.exit(from_entry=...) gives each entry its own: each level sells its share
    of the lot once, at a limit priced from the position's average entry and the ATR at the last close. No stop: what the levels leave closes on the
    next opposite signal. One row per lot: entry time, side, units traded (entry plus exits, in lots) and the lot's return before cost; exit, the start of the
    bar it finished in; fund, the Hyperliquid funding it paid (negative) or earned while held (HL_EDGE 95, given `rate`, else 0): each settlement
    charged on the part of the lot still held just before it."""
    prm = {**DEFAULTS, **(prm or {})}
    if sig is None:
        sig = superatr_signals(d, prm["short_period"], prm["long_period"], prm["momentum_period"], prm["atr_sma_period"], prm["threshold"])
    o, h, l, c = (d[k].to_numpy() for k in ("open", "high", "low", "close"))
    s, a = sig.to_numpy(), atr(d, prm["atr_len"]).to_numpy()
    slices = [prm["atr_slice"] / 100] * len(prm["atr_tp"]) + [prm["pct_slice"] / 100] * len(prm["pct_tp"])
    lots, rows, pos, levels = [], [], 0, None
    fund = bar_funding(d.index, rate) if rate is not None else None
    i = 0

    def finish(lot, px, still_open=False):
        lot["pnl"] += pos * lot["left"] * (px / lot["px"] - 1)
        rows.append((d.index[lot["i"]], pos, 1.0 + lot["traded"] + lot["left"], lot["pnl"], still_open, d.index[i], lot["fund"]))

    for i in range(1, len(d)):
        want = s[i - 1]
        if want != 0 and pos != 0 and int(np.sign(want)) != pos:
            for lot in lots:
                finish(lot, o[i])
            lots, pos, levels = [], 0, None
        if want != 0 and (pos == 0 or int(np.sign(want)) == pos) and len(lots) < prm["pyramiding"]:
            pos = int(np.sign(want))
            k = prm["stop_atr"]
            stop = o[i] - pos * k * a[i - 1] if k and np.isfinite(a[i - 1]) else None
            lots.append({"i": i, "px": o[i], "left": 1.0, "traded": 0.0, "pnl": 0.0, "done": [False] * len(slices), "stop": stop, "fund": 0.0})
        if pos != 0 and prm["stop_atr"]:                          # cluster 214: a stop, checked before the bar's targets
            hit = [x for x in lots if x["stop"] is not None and x["i"] != i and ((l[i] <= x["stop"]) if pos > 0 else (h[i] >= x["stop"]))]
            for lot in hit:
                finish(lot, min(lot["stop"], o[i]) if pos > 0 else max(lot["stop"], o[i]))
            lots = [x for x in lots if x not in hit]
            if not lots:
                pos, levels = 0, None
        if pos != 0 and levels is not None:
            for lot in lots:
                for j, px in enumerate(levels):
                    if lot["done"][j] or lot["left"] <= 1e-9 or lot["i"] == i:
                        continue
                    if (h[i] >= px) if pos > 0 else (l[i] <= px):
                        q = min(slices[j], lot["left"])
                        fill = max(px, o[i]) if pos > 0 else min(px, o[i])
                        lot["pnl"] += pos * q * (fill / lot["px"] - 1)
                        lot["traded"] += q
                        lot["left"] -= q
                        lot["done"][j] = True
        if pos != 0 and not np.isnan(a[i]):
            avg = float(np.average([x["px"] for x in lots], weights=[max(x["left"], 1e-12) for x in lots]))
            levels = [avg + pos * m * a[i] for m in prm["atr_tp"]] + [avg * (1 + pos * pc / 100) for pc in prm["pct_tp"]]
        if fund is not None and pos != 0:                         # held into the settlements up to the next bar's start
            for lot in lots:
                lot["fund"] -= pos * lot["left"] * fund[i]
    open_size = float(pos * sum(lot["left"] for lot in lots))    # what is still held after the last bar: side times the lots' unsold share
    for lot in lots:
        finish(lot, c[-1], True)                                  # marked at the last close; not a finished trade
    out = pd.DataFrame(rows, columns=["time", "side", "units", "gross", "open", "exit", "fund"])
    out.attrs["pyramiding"] = prm["pyramiding"]
    out.attrs["open_size"] = open_size
    return out


def daily(trades: pd.DataFrame, cost_bp: float, start, end) -> pd.Series:
    """Return a day, booked on the entry day. Each lot is 1/pyramiding of capital, so a full stack is the whole of it. A lot's funding (column fund,
    0 when the simulation was given no rates) is booked with it, as its cost is."""
    t = trades[(trades["time"] >= start) & (trades["time"] <= end)]
    f = t["fund"].fillna(0.0) if "fund" in t else 0.0
    r = (t["gross"] + f - t["units"] * cost_bp / 2 * 1e-4) / trades.attrs.get("pyramiding", 1)
    return r.groupby(t["time"].dt.floor("D")).sum().reindex(pd.date_range(start.floor("D"), end.floor("D"), freq="D"), fill_value=0.0)


def sharpe(x: pd.Series) -> float:
    return float(x.mean() / x.std() * math.sqrt(365)) if x.std() > 0 else 0.0


def report(d: Optional[pd.DataFrame] = None, open_holdout: bool = False, seed: int = 211) -> dict:
    d = load() if d is None else d
    return {"defaults": one(d, DEFAULTS, open_holdout, seed), "owner_tuned": one(d, TUNED, open_holdout, seed)}


def one(d: pd.DataFrame, prm: dict, open_holdout: bool, seed: int) -> dict:
    prm = {**DEFAULTS, **prm}
    tr = simulate_superatr(d, prm=prm)
    start, end = DEV
    out: Dict[str, object] = {"rule": "superatr_7step", "lots_dev": int(((tr["time"] >= start) & (tr["time"] <= end)).sum())}
    for label, bp in (("gross", 0.0), ("at_2bp", 2.0), ("at_10bp", COST_BP)):
        x = daily(tr, bp, start, end)
        out[f"dev_{label}"] = {"sharpe": round(sharpe(x), 2), "total": round(float(x.sum()), 4)}
    dv = tr[(tr["time"] >= start) & (tr["time"] <= end)]
    out["dev_per_entry_bp"] = round(float(dv["gross"].mean()) * 1e4, 2)
    out["dev_long_share"] = round(float((dv["side"] > 0).mean()), 2)
    out["dev_units_per_entry"] = round(float(dv["units"].mean()), 2)
    rng = np.random.default_rng(seed)
    sig = superatr_signals(d, prm["short_period"], prm["long_period"], prm["momentum_period"], prm["atr_sma_period"], prm["threshold"])
    rate = float((sig != 0).mean())
    ctrl = []
    for _ in range(CONTROL_DRAWS):
        fake = pd.Series(np.where(rng.random(len(d)) < rate, rng.choice([-1, 1], size=len(d)), 0), index=d.index)
        ctrl.append(sharpe(daily(simulate_superatr(d, fake, prm), COST_BP, start, end)))
    out["control_at_10bp"] = {"mean": round(float(np.mean(ctrl)), 2), "p95": round(float(np.percentile(ctrl, 95)), 2)}
    s = out["dev_at_10bp"]["sharpe"]
    out["dev_pass"] = bool(s >= PASS_SHARPE and s > out["control_at_10bp"]["p95"])
    if out["dev_pass"] and open_holdout:
        x = daily(tr, COST_BP, *HOLDOUT)
        out["holdout_at_10bp"] = {"sharpe": round(sharpe(x), 2), "total": round(float(x.sum()), 4)}
    else:
        out["holdout"] = "locked" if not out["dev_pass"] else "passed development: open it with open_holdout=True, once"
    return out


if __name__ == "__main__":
    print(json.dumps(report(), indent=1))


# ---------------------------------------------------------------------------------------------------------------- Chaos Synchronization (CSS)
def _hma(x: pd.Series, n: int) -> pd.Series:
    def wma(s, k):
        w = np.arange(1, k + 1)
        return s.rolling(k).apply(lambda v: float(np.dot(v, w) / w.sum()), raw=True)
    return wma(2 * wma(x, n // 2) - wma(x, n), int(round(math.sqrt(n))))


def _rsi(c: pd.Series, n: int) -> pd.Series:
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def css_orders(d: pd.DataFrame, ema_len=20, sma_len=50, hma_len=34, atr_len=14, atr_thr=1.5, rsi_len=14, bb_len=20, bb_mult=2.0) -> pd.DataFrame:
    """The Pine source as written, its quirks kept: 'trending' is ATR in dollars under 1.5, and the lower band has no multiplier.
    Returns per bar: side to enter (+1/-1/0), stop and target set from that bar's close."""
    c = d["close"]
    ema, sma, hma = c.ewm(span=ema_len, adjust=False).mean(), c.rolling(sma_len).mean(), _hma(c, hma_len)
    a = atr(d, atr_len)
    trending = a < atr_thr
    sd = c.rolling(bb_len).std(ddof=0)
    bb_up, bb_lo = c.rolling(bb_len).mean() + sd * bb_mult, c.rolling(bb_len).mean() - sd
    srsi = _rsi(c, rsi_len).ewm(span=rsi_len // 2, adjust=False).mean()
    qqe = srsi - srsi.diff().abs().ewm(span=rsi_len, adjust=False).mean() * atr_thr
    trend = (c > ema) & (ema > sma) & (sma > hma)
    longs = trend & ((srsi > qqe) | ((srsi > qqe) & (srsi.shift() <= qqe.shift()))) & trending
    shorts = ~trend & (c > bb_up) & ~trending
    side = pd.Series(0, index=d.index).where(~longs, 1).where(~shorts, -1)
    return pd.DataFrame({"side": side, "stop": c - side * 2 * a, "limit": c + side * 4 * a})


def simulate_bracket(d: pd.DataFrame, orders: pd.DataFrame) -> pd.DataFrame:
    """One position, entered at the next open, with its stop and limit from the signal bar. Stop first when a bar touches both. An opposite signal
    reverses at the next open, as strategy.entry does; a same-side signal while in a position does nothing (pyramiding 1)."""
    o, h, l = (d[k].to_numpy() for k in ("open", "high", "low"))
    sd, st, lm = (orders[k].to_numpy() for k in ("side", "stop", "limit"))
    rows, pos, px, stop, lim, i0 = [], 0, 0.0, 0.0, 0.0, 0
    for i in range(1, len(d)):
        s = sd[i - 1]
        if s != 0 and s != pos:
            if pos != 0:
                rows.append((d.index[i0], pos, 2.0, pos * (o[i] / px - 1), False))
            pos, px, stop, lim, i0 = int(s), o[i], st[i - 1], lm[i - 1], i
        if pos != 0:
            hit_stop = l[i] <= stop if pos > 0 else h[i] >= stop
            hit_lim = h[i] >= lim if pos > 0 else l[i] <= lim
            if hit_stop or hit_lim:
                ex = (min(stop, o[i]) if pos > 0 else max(stop, o[i])) if hit_stop else (max(lim, o[i]) if pos > 0 else min(lim, o[i]))
                rows.append((d.index[i0], pos, 2.0, pos * (ex / px - 1), False))
                pos = 0
    if pos != 0:
        rows.append((d.index[i0], pos, 2.0, pos * (d["close"].iloc[-1] / px - 1), True))
    out = pd.DataFrame(rows, columns=["time", "side", "units", "gross", "open"])
    out.attrs["pyramiding"] = 1
    return out


# ---------------------------------------------------------------------------------------------------------------- cluster 214: the slower, fixed versions
SLOW = {"1h": "1h", "4h": "4h"}
SUPERATR_STOP = dict(stop_atr=2.0, pyramiding=1)


def resample(d: pd.DataFrame, rule: str) -> pd.DataFrame:
    return d.resample(rule).agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()


def css_fixed_orders(d: pd.DataFrame, ema_len=20, sma_len=50, hma_len=34, atr_len=14, rsi_len=14, bb_len=20, bb_mult=2.0, regime_days=30) -> pd.DataFrame:
    """CSS with its three defects fixed: trend versus range is ATR over price against its own trailing median, the lower band has its multiplier,
    and the stop sits at 2 ATR as before (sizing is the book's, so it no longer matters here)."""
    c = d["close"]
    ema, sma, hma = c.ewm(span=ema_len, adjust=False).mean(), c.rolling(sma_len).mean(), _hma(c, hma_len)
    a = atr(d, atr_len)
    rel = a / c
    bars_per_day = max(1, int(round(pd.Timedelta(days=1) / (d.index[1] - d.index[0]))))
    trending = rel < rel.rolling(regime_days * bars_per_day, min_periods=bars_per_day * 5).median()
    sd = c.rolling(bb_len).std(ddof=0)
    bb_up = c.rolling(bb_len).mean() + sd * bb_mult
    srsi = _rsi(c, rsi_len).ewm(span=rsi_len // 2, adjust=False).mean()
    qqe = srsi - srsi.diff().abs().ewm(span=rsi_len, adjust=False).mean() * 1.5
    trend = (c > ema) & (ema > sma) & (sma > hma)
    longs = trend & (srsi > qqe) & trending
    shorts = ~trend & (c > bb_up) & ~trending
    side = pd.Series(0, index=d.index).where(~longs, 1).where(~shorts, -1)
    return pd.DataFrame({"side": side, "stop": c - side * 2 * a, "limit": c + side * 4 * a})


def report_214(d: Optional[pd.DataFrame] = None, open_holdout: bool = False) -> dict:
    d = load() if d is None else d
    out = {}
    for tf, rule in SLOW.items():
        b = resample(d, rule)
        for name, tr in (("superatr_stop", simulate_superatr(b, prm=SUPERATR_STOP)), ("css_fixed", simulate_bracket(b, css_fixed_orders(b)))):
            r = {}
            for label, (s0, e0) in (("dev", DEV),) + ((("holdout", HOLDOUT),) if open_holdout else ()):
                t = tr[(tr["time"] >= s0) & (tr["time"] <= e0) & ~tr["open"]]
                x = daily(tr[~tr["open"]], COST_BP, s0, e0)
                r[label] = {"trades": int(len(t)), "gross_bp": round(float(t["gross"].mean()) * 1e4, 2) if len(t) else None,
                            "sharpe_gross": round(sharpe(daily(tr[~tr["open"]], 0.0, s0, e0)), 2), "sharpe_10bp": round(sharpe(x), 2), "total_10bp": round(float(x.sum()), 4)}
            r["dev_pass"] = r["dev"]["sharpe_10bp"] >= PASS_SHARPE
            out[f"{name}_{tf}"] = r
    return out


# ---------------------------------------------------------------------------------------------------------------- cluster 216: Scalp Slayer V2
def scalp_slayer_orders(d: pd.DataFrame, filter_n=1.5, ema_trend=50, lookback=20, fixed: bool = False, rr: float = 1.5) -> pd.DataFrame:
    """Three rising bodies in a row, the last two larger than the middle one, beyond the trend EMA, on a range above 1.5 x its 50-bar EMA.
    As written: stop at the 20-bar swing low, target at the 20-bar swing high (Pine put these on the entry order; its exits are these levels).
    fixed: stop at the swing low, target at rr x the risk from the close."""
    o, c, h, l = d["open"], d["close"], d["high"], d["low"]
    rng_ = h - l
    big = rng_ > filter_n * rng_.ewm(span=50, adjust=False).mean()
    te = c.ewm(span=ema_trend, adjust=False).mean()
    body = (c - o).abs()
    up3 = (c.shift(2) > o.shift(2)) & (c.shift(1) > o.shift(1)) & (c > o)
    dn3 = (c.shift(2) < o.shift(2)) & (c.shift(1) < o.shift(1)) & (c < o)
    shape = (body.shift(2) > body.shift(1)) & (body > body.shift(1))
    buy = (c > te) & up3 & shape & (c > c.shift(1)) & (c.shift(1) > c.shift(2)) & big
    sell = (c < te) & dn3 & shape & (c < c.shift(1)) & (c.shift(1) < c.shift(2)) & big
    hi, lo = h.rolling(lookback).max(), l.rolling(lookback).min()
    side = pd.Series(0, index=d.index).where(~buy, 1).where(~sell, -1)
    stop = pd.Series(np.where(side > 0, lo, np.where(side < 0, hi, np.nan)), index=d.index)
    if fixed:
        limit = c + side * rr * (c - stop).abs()
    else:
        limit = pd.Series(np.where(side > 0, hi, np.where(side < 0, lo, np.nan)), index=d.index)
    return pd.DataFrame({"side": side, "stop": stop, "limit": limit})


def report_216(d: Optional[pd.DataFrame] = None, seed: int = 216) -> dict:
    """Registered 2026-11-08 before any result: as written on 5m, fixed on 1h. Development only; the holdout opens for a rule that passes the
    family's bar (Sharpe >= 0.75 at 10 bp and above the random-entry control's 95th percentile)."""
    d = load() if d is None else d
    out, rng = {}, np.random.default_rng(seed)
    for name, b, fixed in (("as_written_5m", d, False), ("fixed_1h", resample(d, "1h"), True)):
        od = scalp_slayer_orders(b, fixed=fixed)
        tr = simulate_bracket(b, od)
        s0, e0 = DEV
        t = tr[(tr["time"] >= s0) & (tr["time"] <= e0) & ~tr["open"]]
        sh = sharpe(daily(tr[~tr["open"]], COST_BP, s0, e0))
        rate = float((od["side"] != 0).mean())
        ctrl = []
        for _ in range(100):
            fs = pd.Series(np.where(rng.random(len(b)) < rate, rng.choice([-1, 1], size=len(b)), 0), index=b.index)
            fo = scalp_slayer_orders(b, fixed=fixed).assign(side=fs)
            fo["stop"] = np.where(fs > 0, b["low"].rolling(20).min(), b["high"].rolling(20).max())
            fo["limit"] = (b["close"] + fs * 1.5 * (b["close"] - fo["stop"]).abs()) if fixed else np.where(fs > 0, b["high"].rolling(20).max(), b["low"].rolling(20).min())
            c = simulate_bracket(b, fo)
            ctrl.append(sharpe(daily(c[~c["open"]], COST_BP, s0, e0)))
        out[name] = {"trades": int(len(t)), "win": round(float((t["gross"] > 0).mean()), 3) if len(t) else None,
                     "gross_bp": round(float(t["gross"].mean()) * 1e4, 2) if len(t) else None, "sharpe_10bp": round(sh, 2),
                     "control_p95": round(float(np.percentile(ctrl, 95)), 2), "dev_pass": bool(sh >= PASS_SHARPE and sh > np.percentile(ctrl, 95))}
    return out


# ---------------------------------------------------------------------------------------------------------------- cluster 217: V2 Strategy (Trend Scalper V2)
def psar(d: pd.DataFrame, start=0.02, inc=0.02, mx=0.2) -> pd.Series:
    """Pine's ta.sar."""
    h, l = d["high"].to_numpy(), d["low"].to_numpy()
    n = len(h)
    out = np.full(n, np.nan)
    if n < 2:
        return pd.Series(out, index=d.index)
    up = h[1] >= h[0]
    sar, ep, af = (l[0], h[0], start) if up else (h[0], l[0], start)
    out[0] = sar
    for i in range(1, n):
        sar = sar + af * (ep - sar)
        if up:
            sar = min(sar, l[i - 1], l[i - 2] if i > 1 else l[i - 1])
            if l[i] < sar:
                up, sar, ep, af = False, ep, l[i], start
            elif h[i] > ep:
                ep, af = h[i], min(af + inc, mx)
        else:
            sar = max(sar, h[i - 1], h[i - 2] if i > 1 else h[i - 1])
            if h[i] > sar:
                up, sar, ep, af = True, ep, h[i], start
            elif l[i] < ep:
                ep, af = l[i], min(af + inc, mx)
        out[i] = sar
    return pd.Series(out, index=d.index)


def v2_orders(d: pd.DataFrame, slow=62, fast=38, e200=200, sl=0.01, tp=0.02) -> pd.DataFrame:
    c = d["close"]
    es, ef, e2 = c.ewm(span=slow, adjust=False).mean(), c.ewm(span=fast, adjust=False).mean(), c.ewm(span=e200, adjust=False).mean()
    macd = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    delta = macd - macd.ewm(span=9, adjust=False).mean()
    sar = psar(d)
    up_x, dn_x = (delta > 0) & (delta.shift() <= 0), (delta < 0) & (delta.shift() >= 0)
    buy = (ef > es) & (c < ef) & (sar < d["low"]) & up_x & (c > e2)
    sell = (ef < es) & (c > ef) & (sar > d["high"]) & dn_x & (c < e2)
    side = pd.Series(0, index=d.index).where(~buy, 1).where(~sell, -1)
    return pd.DataFrame({"side": side, "stop": c * (1 - side * sl), "limit": c * (1 + side * tp)})


def report_217(d: Optional[pd.DataFrame] = None, seed: int = 217) -> dict:
    """Registered 2026-11-08 before any result: as written on 5m, the same rule on 1h. The family's bar on development; the holdout opens once for a pass."""
    d = load() if d is None else d
    out, rng = {}, np.random.default_rng(seed)
    for name, b in (("as_written_5m", d), ("same_1h", resample(d, "1h"))):
        od = v2_orders(b)
        tr = simulate_bracket(b, od)
        s0, e0 = DEV
        t = tr[(tr["time"] >= s0) & (tr["time"] <= e0) & ~tr["open"]]
        sh = sharpe(daily(tr[~tr["open"]], COST_BP, s0, e0))
        rate = float((od["side"] != 0).mean())
        ctrl = []
        for _ in range(200):
            fs = pd.Series(np.where(rng.random(len(b)) < rate, rng.choice([-1, 1], size=len(b)), 0), index=b.index)
            fo = pd.DataFrame({"side": fs, "stop": b["close"] * (1 - fs * 0.01), "limit": b["close"] * (1 + fs * 0.02)})
            c = simulate_bracket(b, fo)
            ctrl.append(sharpe(daily(c[~c["open"]], COST_BP, s0, e0)))
        out[name] = {"trades": int(len(t)), "long_share": round(float((t["side"] > 0).mean()), 2) if len(t) else None, "win": round(float((t["gross"] > 0).mean()), 3) if len(t) else None,
                     "gross_bp": round(float(t["gross"].mean()) * 1e4, 2) if len(t) else None, "sharpe_10bp": round(sh, 2),
                     "control_p95": round(float(np.percentile(ctrl, 95)), 2), "dev_pass": bool(sh >= PASS_SHARPE and sh > np.percentile(ctrl, 95))}
    return out


# ---------------------------------------------------------------------------------------------------------------- cluster 219: SuperATR across many markets
BREADTH_DEV = (pd.Timestamp("2024-01-01"), pd.Timestamp("2025-06-30 23:59"))
BREADTH_HOLDOUT = (pd.Timestamp("2025-07-01"), pd.Timestamp("2025-12-31 23:59"))
BREADTH_COST_BP = 9.0


def crypto_hours(coins) -> Dict[str, pd.DataFrame]:
    out = {}
    for c in coins:
        m = pd.read_parquet(f"data/m1/{c}.parquet")
        m = m[(m.index >= BREADTH_DEV[0]) & (m.index <= BREADTH_HOLDOUT[1])]          # the locked 2026 minutes are never read
        out[c] = m.resample("1h").agg({"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    return out


def breadth(coins, open_holdout: bool = False, seed: int = 219, draws: int = 200) -> dict:
    """Registered 2026-11-08 before any result: superatr_stop_1h unchanged on each coin, equal weight, each position 1/N of capital, 9 bp a round trip.
    Pass: development Sharpe >= 0.75 and above the 95th percentile of a basket of random-entry controls. The holdout opens once for a pass."""
    hrs = crypto_hours(coins)
    n = len(hrs)
    rng = np.random.default_rng(seed)

    def book(trades_by_coin, s0, e0):
        return sum(daily(t[~t["open"]], BREADTH_COST_BP, s0, e0) for t in trades_by_coin.values()) / n
    real = {c: simulate_superatr(b, prm=SUPERATR_STOP) for c, b in hrs.items()}
    out = {"coins": list(hrs), "per_coin_dev": {}}
    s0, e0 = BREADTH_DEV
    for c, t in real.items():
        tt = t[(t["time"] >= s0) & (t["time"] <= e0) & ~t["open"]]
        out["per_coin_dev"][c] = {"trades": int(len(tt)), "gross_bp": round(float(tt["gross"].mean()) * 1e4, 1) if len(tt) else None}
    dev = book(real, s0, e0)
    sigs = {c: superatr_signals(b) for c, b in hrs.items()}
    ctrl = []
    for _ in range(draws):
        fake = {}
        for c, b in hrs.items():
            rate = float((sigs[c] != 0).mean())
            fs = pd.Series(np.where(rng.random(len(b)) < rate, rng.choice([-1, 1], size=len(b)), 0), index=b.index)
            fake[c] = simulate_superatr(b, fs, SUPERATR_STOP)
        ctrl.append(sharpe(book(fake, s0, e0)))
    out["dev"] = {"sharpe_9bp": round(sharpe(dev), 2), "total": round(float(dev.sum()), 4), "trades": int(sum(v["trades"] for v in out["per_coin_dev"].values())),
                  "control_mean": round(float(np.mean(ctrl)), 2), "control_p95": round(float(np.percentile(ctrl, 95)), 2)}
    out["dev_pass"] = bool(out["dev"]["sharpe_9bp"] >= PASS_SHARPE and out["dev"]["sharpe_9bp"] > out["dev"]["control_p95"])
    if out["dev_pass"] and open_holdout:
        h = book(real, *BREADTH_HOLDOUT)
        out["holdout"] = {"sharpe_9bp": round(sharpe(h), 2), "total": round(float(h.sum()), 4)}
    else:
        out["holdout"] = "locked" if not out["dev_pass"] else "passed: open once with open_holdout=True"
    return out

"""Cluster 230: Bayesian Trend rebuilt. The one estate rule positive in every period (cluster 227), made into a proper trend book.

The original (apex/estate_screen.bayesian_trend, from the owner's Pine source) combines eight moving-average votes into a posterior that price is
trending up, and trades only the moment that posterior crosses 0.5. In the lab its best form (4h, bracket exit, trend filter) made Sharpe 1.45 on
2020-23 and 0.59 on 2026. Three rebuilds, each one change aimed at a known weakness:
  cross_mtf  the original cross, taken only when the posterior one clock slower (4h -> 1 day, 1 day -> 3 days) agrees. Cuts whipsaw crosses that
             fight the bigger trend. Lab bracket exit and trend filter, as the winning original.
  band       hold the posterior's view instead of trading a single cross: long from posterior > 0.6 until it falls below 0.5, short from < 0.4
             until it rises above 0.5, flat between. A trend follower stays in the trend; the cross version took profit at 4 ATR and missed it.
  band_vt    band, with each coin sized to 40 % annual volatility from its last 30 days (capped at 2x), so quiet and wild coins carry equal risk;
             re-sized only when the side flips or the size drifts more than 25 % (fixed after a one-coin smoke check, before any grid result).
Registered before any result (2026-11-08):
  grid     3 modes x posterior length {30, 60, 120} (gap_len and gap scaled as the source: length/3, 10) x clock {4h, 1d} = 18 variants
  fills    a decision on a bar's close fills at the next open; continuous modes earn open-to-open returns, pay 4.5 bp per unit of turnover
           (9 bp a round trip, the lab's cost); 1/N across coins
  select   the best build Sharpe (data/lab/build, 2024-25)
  held     data/lab/test (2020-23) and data/lab/y2026 (2026-01..10)
  control  cross_mtf: 100 random-entry baskets through the same exit and filter, as the lab. band modes: 100 baskets with each coin's position
           series shifted round in time by a random 30+ days, which keeps the turnover and the holding lengths and breaks the timing
  warm-up  2026 is warmed up on build's last three months and scored from 2026-01-01 (strat_lab.WARM), as cluster 227 was. The first run
           went without it; its build choice is unchanged by this, and its held results are kept in the report as "first_run_cold"
  pass     on both held periods Sharpe above the control's 95th percentile, and >= 0.75 on test, >= 0.5 on 2026. One trial cluster.

python -m apex.bayes_v2
"""
from __future__ import annotations

import json
import math
from concurrent.futures import ProcessPoolExecutor
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd

from . import strat_lab as sl
from .estate_screen import _ema, _vwma

PERIODS = {"build": sl.BUILD, "test": sl.TEST, "y2026": Path("data/lab/y2026")}
MODES = ("cross_mtf", "band", "band_vt")
LENGTHS = (30, 60, 120)
CLOCKS = {"4h": ("4h", "1D"), "1d": ("1D", "3D")}
SIDE_COST = sl.COST_BP / 2 * 1e-4
TARGET_VOL, MAX_W = 0.40, 2.0
CONTROL_DRAWS = 100
CHARGE_FUNDING = True        # band modes hold for weeks, so perp funding is charged (added after cluster 230's first run, which had none)


def resample(d: pd.DataFrame, rule: str) -> pd.DataFrame:
    return d.resample(rule).agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()


def posterior(d: pd.DataFrame, length: int = 60, gap_len: int = 20, gap: int = 10) -> pd.Series:
    """The source's posterior that price trends up, 0..1, known at each bar's close."""
    src = (d["high"] + d["low"] + d["close"]) / 3
    v = d["volume"]

    def sig(s):
        out = pd.Series(0.0, index=s.index)
        for k in range(gap, gap - 10, -1):
            out = out.where(~((s >= s.shift(k)) & (out == 0)), round(1 - (gap - k) * 0.1, 1))
        return _ema(out, 4)

    def dema(s, n):
        e = _ema(s, n)
        return _ema(2 * e - _ema(e, n), n)
    fast = length - gap_len
    slow = [_ema(src, length), src.rolling(length).mean(), dema(src, length), _vwma(src, v, length)]
    quick = [_ema(src, fast), src.rolling(fast).mean(), dema(_ema(src, fast), fast), _vwma(src, v, fast)]
    up = sum(sig(s) for s in slow) / 4
    lk = sum(sig(s) for s in quick) / 4
    return (up * lk / (up * lk + (1 - up) * (1 - lk))).fillna(0.5)


def _params(length):
    return dict(length=length, gap_len=max(1, length // 3), gap=10)


def slow_posterior(raw: pd.DataFrame, fast_rule: str, slow_rule: str, length: int, index) -> pd.Series:
    """The slower clock's posterior, used on a fast bar only once the slow bar containing it has closed."""
    s = resample(raw, slow_rule)
    p = posterior(s, **_params(length))
    p.index = p.index + (pd.Timedelta(slow_rule) - pd.Timedelta(fast_rule))    # a slow bar is known at the close of its last fast bar
    return p.reindex(index, method="ffill")


def band_position(post: pd.Series) -> pd.Series:
    p = post.to_numpy(float)
    out, cur = np.zeros(len(p)), 0
    for i, x in enumerate(p):
        if cur == 0:
            cur = 1 if x > 0.6 else (-1 if x < 0.4 else 0)
        elif cur > 0 and x < 0.5:
            cur = -1 if x < 0.4 else 0
        elif cur < 0 and x > 0.5:
            cur = 1 if x > 0.6 else 0
        out[i] = cur
    return pd.Series(out, index=post.index)


def vol_weight(d: pd.DataFrame, bars_per_day: float) -> pd.Series:
    r = d["close"].pct_change()
    n = max(5, int(round(30 * bars_per_day)))
    vol = r.rolling(n, min_periods=n // 2).std() * math.sqrt(365 * bars_per_day)
    return (TARGET_VOL / vol).clip(upper=MAX_W).fillna(0.0)


FUNDING_DIRS = (Path("data/funding_early"), Path("data/funding"))


def funding(coin: str) -> pd.Series:
    """Binance perp funding per settlement (positive: longs pay), 2020 onward. data/funding_early is Binance's public archive (2020-23)."""
    parts = [pd.read_parquet(f)["rate"] for f in sorted(FUNDING_DIRS[0].glob(f"{coin}.parquet"))]
    parts += [pd.read_parquet(f)["rate"] for f in sorted(FUNDING_DIRS[1].glob(f"binance_{coin}USDT*.parquet"))]
    if not parts:
        return pd.Series(dtype=float)
    s = pd.concat(parts).sort_index()
    s.index = s.index.floor("s")
    return s[~s.index.duplicated(keep="last")]


def continuous_daily(d: pd.DataFrame, w: pd.Series, rate: pd.Series | None = None) -> pd.Series:
    """Weight decided at bar i's close is held from open i+1 to open i+2. Net of turnover cost and, when given, funding; summed by day."""
    o = d["open"]
    held = w.shift(1).fillna(0.0)                              # the weight in force during bar i (decided at close i-1, filled at open i)
    ret = (o.shift(-1) / o - 1).fillna(0.0)                    # open i to open i+1
    pnl = held * ret - held.diff().abs().fillna(held.abs()) * SIDE_COST
    out = pnl.groupby(pnl.index.floor("D")).sum()
    if rate is not None and len(rate):
        r = rate[(rate.index >= d.index[0]) & (rate.index <= d.index[-1])]
        at = held.reindex(r.index - pd.Timedelta(milliseconds=1), method="ffill").fillna(0.0).to_numpy()   # what is held just before settling
        f = pd.Series(-at * r.to_numpy(), index=r.index)
        out = out.add(f.groupby(f.index.floor("D")).sum(), fill_value=0.0)
    return out


def positions(raw: pd.DataFrame, mode: str, length: int, tf: str):
    fast_rule, slow_rule = CLOCKS[tf]
    d = resample(raw, fast_rule)
    post = posterior(d, **_params(length))
    if mode == "cross_mtf":
        side = pd.Series(0, index=d.index)
        side[(post > 0.5) & (post.shift() <= 0.5)] = 1
        side[(post < 0.5) & (post.shift() >= 0.5)] = -1
        sp = slow_posterior(raw, fast_rule, slow_rule, length, d.index)
        side = side.where(((side > 0) & (sp > 0.5)) | ((side < 0) & (sp < 0.5)), 0)
        return d, side.astype(int)
    w = band_position(post)
    if mode == "band_vt":
        w = sticky(w * vol_weight(d, pd.Timedelta("1D") / pd.Timedelta(fast_rule)))
    return d, w


def sticky(w: pd.Series, drift: float = 0.25) -> pd.Series:
    """Re-size only when the side changes or the wanted size is more than 25 % away from what is held: no paying costs for small drifts."""
    x = w.to_numpy(float)
    out, cur = np.zeros(len(x)), 0.0
    for i, v in enumerate(x):
        if np.sign(v) != np.sign(cur) or (cur != 0 and abs(v / cur - 1) > drift):
            cur = v
        out[i] = cur
    return pd.Series(out, index=w.index)


def _book(mode, length, tf, period, seed=None) -> pd.Series:
    data, start = sl.load_scored(PERIODS[period])
    idx = pd.concat(data.values()).index
    first = start if start is not None else idx.min()
    days = pd.date_range(first.floor("D"), idx.max().floor("D"), freq="D")
    rng = np.random.default_rng(seed) if seed is not None else None
    if mode == "cross_mtf":
        trades = {}
        for coin, raw in data.items():
            d, side = positions(raw, mode, length, tf)
            if rng is not None:
                rate = float((side != 0).mean())
                side = pd.Series(np.where(rng.random(len(d)) < rate, rng.choice([-1, 1], size=len(d)), 0), index=d.index)
            t = sl.simulate(d, sl.filtered(side, d, "trend"), "bracket", 6)
            trades[coin] = t[t["time"] >= first]
        return sl.basket(trades, first, idx.max())
    tot = pd.Series(0.0, index=days)
    for coin, raw in data.items():
        d, w = positions(raw, mode, length, tf)
        if rng is not None:
            per_day = pd.Timedelta("1D") / (d.index[1] - d.index[0])
            k = int(rng.integers(int(30 * per_day), max(int(30 * per_day) + 1, len(w) - int(30 * per_day))))
            w = pd.Series(np.roll(w.to_numpy(), k), index=w.index)
        # days before the scoring start are warm-up only (reindex to days drops them)
        tot = tot.add(continuous_daily(d, w, funding(coin) if CHARGE_FUNDING else None).reindex(days, fill_value=0.0), fill_value=0.0)
    return tot / len(data)


def _stats(b: pd.Series) -> dict:
    eq = (1 + b).cumprod()
    return {"sharpe": round(sl.sharpe(b), 3), "annual_pct": round(float(b.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2)}


def _variant(job):
    mode, length, tf, period = job
    return {"mode": mode, "length": length, "clock": tf, "period": period, **_stats(_book(mode, length, tf, period))}


def _control(job):
    mode, length, tf, period, seed = job
    return sl.sharpe(_book(mode, length, tf, period, seed))


def daily(mode, length, tf, period) -> pd.Series:
    return _book(mode, length, tf, period)


def run(workers: int = 24) -> dict:
    with ProcessPoolExecutor(workers) as pool:
        grid = list(pool.map(_variant, [(m, n, tf, "build") for m, n, tf in product(MODES, LENGTHS, CLOCKS)]))
        df = pd.DataFrame(grid).sort_values("sharpe", ascending=False)
        best = df.iloc[0]
        out = {"variants": len(df), "build_sharpe_sd": round(float(df["sharpe"].std()), 3), "grid": grid, "best": best.to_dict(), "held": {},
               "best_per_mode": df.groupby("mode").head(1).to_dict("records")}
        for period in ("test", "y2026"):
            t = _variant((best["mode"], int(best["length"]), best["clock"], period))
            ctrl = list(pool.map(_control, [(best["mode"], int(best["length"]), best["clock"], period, 230_000 + k) for k in range(CONTROL_DRAWS)]))
            out["held"][period] = {**t, "control_p95": round(float(np.percentile(ctrl, 95)), 3)}
        # the original, for comparison only (not a trial: chosen and spent by clusters 225 and 227)
        out["original"] = {}
        for period in ("test", "y2026"):
            out["original"][period] = _stats(sl.variant_daily("bayesian_trend", "4h", "bracket", "trend", PERIODS[period]))
    h = out["held"]
    out["pass"] = bool(h["test"]["sharpe"] >= 0.75 and h["test"]["sharpe"] > h["test"]["control_p95"]
                       and h["y2026"]["sharpe"] >= 0.5 and h["y2026"]["sharpe"] > h["y2026"]["control_p95"])
    return out


if __name__ == "__main__":
    r = run()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/bayes_v2_230.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
    print(pd.DataFrame(r["grid"]).sort_values("sharpe", ascending=False).to_string())
    print("BEST", r["best"])
    for p, h in r["held"].items():
        print(p, h)
    print("original", {p: (o["sharpe"], o["annual_pct"]) for p, o in r["original"].items()})
    print("PASS" if r["pass"] else "FAIL")

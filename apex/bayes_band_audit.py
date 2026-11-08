"""Cluster 236: robustness and live-fidelity audit of the bayes_band trend book (cluster 231). A stress test of a design already chosen, not a search.

Nothing found here may be used to re-pick a parameter. The design stays: band_vt on 4h bars, posterior lengths 30/60/120 blended at equal weight,
TARGET_VOL 0.40, MAX_W 2, sticky drift 0.25, enter long > 0.6 / short < 0.4, exit at 0.5, 4.5 bp a side, Binance perp funding.

Plan, written before any result (2026-11-08):
  periods   build (data/lab/build, 2024-25), test (data/lab/test, 2020-23, 14 coins), y2026 (data/lab/y2026 warmed up on build's last three months,
            scored from 2026-01-01, as strat_lab.load_scored), fresh (data/lab/fresh2020, 20 other coins, 2020-23). The book is the mean over
            every (coin, length) slot, as bayes_v2._book; the base must reproduce clusters 231/232 (1.07, 1.02, 0.47, 1.20) before anything else.
  1 cost    total cost per side 4.5, 7, 10, 15 bp, and funding x1.5 at 4.5 bp. Sharpe per period. Because cost is linear in turnover the book is
            kept as gross, turnover and funding per day, and the cost a side at which Sharpe falls to 0.75 is solved by bisection (test, fresh).
  2 nbhd    one parameter at a time around the design: TARGET_VOL {0.3, 0.5}; thresholds {0.55/0.45, 0.65/0.35} (exit stays 0.5); drift {0.1, 0.5};
            clock {2h, 6h, 8h} with lengths kept in bars. A table per period. Read only as plateau or spike; no variant replaces the design.
  3 decomp  on test, fresh and y2026 (build shown too): long-side vs short-side net P&L (gross, the cost of each side's own turnover and the
            funding paid while on that side); net P&L by BTC trend state (BTC daily close above / below its 200-day EMA, known from the day
            before; days before the EMA has 200 closes are 'unknown'); turnover a year; average gross exposure; worst calendar month; longest
            drawdown in days; per-coin net contribution: top-1 and top-3 shares, Sharpe without the best coin (its slot left in cash), worst
            leave-one-coin-out Sharpe.
  4 fills   base fills at the next 4h open. Variant A fills each change at the typical price (h+l+c)/3 of that bar's first hour instead; variant
            B waits one more bar. Reported as Sharpe and as the bp a unit of turnover costs against the open.
  5 live    (a) HL 1h candles (data/live_estate) through estate_shadow.bayes_band_book against the same coins' Binance book (y2026 with warm-up),
            on common 4h bars from 2026-06-01 (40 days after the HL file starts) to 2026-10-31: sign agreement, weight correlation, and the daily
            book return on each venue (each with its own funding, and without funding). (b) The live sleeve decides every hour from a 4h
            resample whose last bin may hold only 1-3 hours: replay each hour of the last 60 days, compare what bayes_band_extras would want
            with what the backtest holds (the last complete bar's weight), and the hourly-traded P&L of each. (c) bayes_band_extras at the
            latest hour: gross, net, max per-coin weight; a copy of the bar files with one coin stale and one missing must drop both.
  out       reports/bayes_band_audit_236.json. Bugs in live code are reported with proposed patches; existing files are not edited.

PYTHONPATH=. python -m apex.bayes_band_audit
"""
from __future__ import annotations

import json
import math
import shutil
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

from . import bayes_v2 as bv
from . import strat_lab as sl

LENGTHS = (30, 60, 120)
BASE = {"clock": "4h", "tv": 0.40, "up": 0.6, "dn": 0.4, "drift": 0.25, "delay": 0}
STRUCT = {
    "base": {}, "tv_0.3": {"tv": 0.3}, "tv_0.5": {"tv": 0.5},
    "thr_0.55/0.45": {"up": 0.55, "dn": 0.45}, "thr_0.65/0.35": {"up": 0.65, "dn": 0.35},
    "drift_0.1": {"drift": 0.1}, "drift_0.5": {"drift": 0.5},
    "clock_2h": {"clock": "2h"}, "clock_6h": {"clock": "6h"}, "clock_8h": {"clock": "8h"},
    "delay_1bar": {"delay": 1},
}
COSTS = (4.5, 7.0, 10.0, 15.0)
ROOTS = {"build": Path("data/lab/build"), "test": Path("data/lab/test"), "y2026": Path("data/lab/y2026"), "fresh": Path("data/lab/fresh2020")}
COLS = ("gL", "gS", "tL", "tS", "fL", "fS", "vadj", "expo", "expoL", "expoS")
LIVE_FROM, LIVE_TO = pd.Timestamp("2026-06-01"), pd.Timestamp("2026-11-01")
REPLAY_DAYS = 60
WORKERS = 12


# ---------- reusable pieces (tested in tests/test_bayes_band_audit.py) ----------

def band_position_p(post: pd.Series, up: float = 0.6, dn: float = 0.4, ex: float = 0.5) -> pd.Series:
    """bayes_v2.band_position with its thresholds as arguments; the defaults give the same series."""
    p = post.to_numpy(float)
    out, cur = np.zeros(len(p)), 0
    for i, x in enumerate(p):
        if cur == 0:
            cur = 1 if x > up else (-1 if x < dn else 0)
        elif cur > 0 and x < ex:
            cur = -1 if x < dn else 0
        elif cur < 0 and x > ex:
            cur = 1 if x > up else 0
        out[i] = cur
    return pd.Series(out, index=post.index)


def vol_weight_p(d: pd.DataFrame, bars_per_day: float, tv: float = bv.TARGET_VOL, max_w: float = bv.MAX_W) -> pd.Series:
    r = d["close"].pct_change()
    n = max(5, int(round(30 * bars_per_day)))
    vol = r.rolling(n, min_periods=n // 2).std() * math.sqrt(365 * bars_per_day)
    return (tv / vol).clip(upper=max_w).fillna(0.0)


def weights(raw: pd.DataFrame, length: int, cfg: dict):
    """(bars on cfg's clock, wanted weight at each close); with BASE this is bayes_v2.positions(raw, 'band_vt', length, '4h')."""
    c = {**BASE, **cfg}
    d = bv.resample(raw, c["clock"])
    post = bv.posterior(d, **bv._params(length))
    w = band_position_p(post, c["up"], c["dn"]) * vol_weight_p(d, pd.Timedelta("1D") / pd.Timedelta(c["clock"]), c["tv"])
    return d, bv.sticky(w, c["drift"])


def first_hour_typical(raw: pd.DataFrame, rule: str) -> pd.Series:
    """(h+l+c)/3 of the first 1h bar inside each `rule` bin, a VWAP-ish fill price for an order sent at the bin's open."""
    tp = (raw["high"] + raw["low"] + raw["close"]) / 3
    return tp.resample(rule).first()


def components(d: pd.DataFrame, w: pd.Series, rate: Optional[pd.Series] = None, delay: int = 0, fill_px: Optional[pd.Series] = None) -> pd.DataFrame:
    """Daily parts of bayes_v2.continuous_daily, split by side: gross (gL, gS), turnover (tL, tS), funding (fL, fS), the fill-price adjustment
    (vadj, when fill_px is given) and mean exposure. net = gL+gS - (tL+tS)*side_cost + funding_mult*(fL+fS) [+ vadj]."""
    o = d["open"]
    held = w.shift(1 + delay).fillna(0.0)
    ret = (o.shift(-1) / o - 1).fillna(0.0)
    L, S = held.clip(lower=0.0), held.clip(upper=0.0)
    parts = {"gL": L * ret, "gS": S * ret, "tL": L.diff().abs().fillna(L.abs()), "tS": S.diff().abs().fillna(S.abs()),
             "expo": held.abs(), "expoL": L, "expoS": -S}
    if fill_px is not None:
        f = fill_px.reindex(d.index)
        slip = (f / o - 1).fillna(0.0)
        parts["vadj"] = -held.diff().fillna(held) * slip
    else:
        parts["vadj"] = held * 0.0
    df = pd.DataFrame(parts)
    day = df.index.floor("D")
    out = df[["gL", "gS", "tL", "tS", "vadj"]].groupby(day).sum().join(df[["expo", "expoL", "expoS"]].groupby(day).mean())
    out["fL"], out["fS"] = 0.0, 0.0
    if rate is not None and len(rate):
        r = rate[(rate.index >= d.index[0]) & (rate.index <= d.index[-1])]
        at = held.reindex(r.index - pd.Timedelta(milliseconds=1), method="ffill").fillna(0.0).to_numpy()
        f = -at * r.to_numpy()
        fl = pd.Series(np.where(at > 0, f, 0.0), index=r.index)
        fs = pd.Series(np.where(at < 0, f, 0.0), index=r.index)
        out = out.join(pd.DataFrame({"fL2": fl.groupby(fl.index.floor("D")).sum(), "fS2": fs.groupby(fs.index.floor("D")).sum()}), how="outer").fillna(0.0)
        out["fL"], out["fS"] = out.pop("fL2"), out.pop("fS2")
    return out[list(COLS)]


def net(c: pd.DataFrame, side_bp: float = 4.5, fund_mult: float = 1.0, vwap: bool = False) -> pd.Series:
    x = c["gL"] + c["gS"] - (c["tL"] + c["tS"]) * side_bp * 1e-4 + fund_mult * (c["fL"] + c["fS"])
    return x + c["vadj"] if vwap else x


def breakeven_bp(c: pd.DataFrame, target: float = 0.75, hi: float = 500.0) -> Optional[float]:
    """The total cost a side (bp) at which the book's Sharpe falls to target; None if it is already below at zero cost."""
    f = lambda bp: sl.sharpe(net(c, bp)) - target
    if f(0.0) < 0:
        return None
    if f(hi) > 0:
        return hi
    lo, h = 0.0, hi
    for _ in range(50):
        m = (lo + h) / 2
        lo, h = (m, h) if f(m) > 0 else (lo, m)
    return round(lo, 2)


def longest_drawdown_days(r: pd.Series) -> int:
    eq = (1 + r).cumprod()
    under = (eq < eq.cummax()).to_numpy()
    best = cur = 0
    for u in under:
        cur = cur + 1 if u else 0
        best = max(best, cur)
    return int(best)


def stats(r: pd.Series) -> dict:
    eq = (1 + r).cumprod()
    return {"sharpe": round(sl.sharpe(r), 3), "annual_pct": round(float(r.mean()) * 365 * 100, 2),
            "max_dd_pct": round(float((eq / eq.cummax() - 1).min()) * 100, 2)}


# ---------- backtest jobs ----------

def _load_coin(period: str, coin: str):
    """One coin's bars as strat_lab.load_scored gives them (with build's warm-up for y2026)."""
    root = ROOTS[period]
    d = pd.read_parquet(root / f"{coin}.parquet")
    w = sl.WARM.get(root.name)
    if w is None:
        return d, None
    src, a, start = w
    p = Path(src) / f"{coin}.parquet"
    if p.exists():
        pre = pd.read_parquet(p)
        d = pd.concat([pre[(pre.index >= a) & (pre.index < start)], d])
    return d, start


def _coin_job(job):
    period, coin = job
    raw, start = _load_coin(period, coin)
    rate = bv.funding(coin)
    fh = first_hour_typical(raw, "4h")
    out = {}
    for name, cfg in STRUCT.items():
        c = {**BASE, **cfg}
        for n in LENGTHS:
            d, w = weights(raw, n, cfg)
            out[(name, n)] = components(d, w, rate, c["delay"], fh if name == "base" else None)
    return period, coin, start, raw.index.min(), raw.index.max(), out


def books(workers: int = WORKERS):
    jobs = [(p, Path(f).stem) for p, root in ROOTS.items() for f in sorted(root.glob("*.parquet"))]
    per: Dict[str, dict] = {p: {"coins": {}, "start": None, "lo": [], "hi": []} for p in ROOTS}
    with ProcessPoolExecutor(workers) as pool:
        for period, coin, start, lo, hi, comp in pool.map(_coin_job, jobs):
            per[period]["coins"][coin] = comp
            per[period]["start"] = start
            per[period]["lo"].append(lo)
            per[period]["hi"].append(hi)
    out = {}
    for p, v in per.items():
        first = v["start"] if v["start"] is not None else min(v["lo"])
        days = pd.date_range(first.floor("D"), max(v["hi"]).floor("D"), freq="D")
        n_slots = len(v["coins"]) * len(LENGTHS)
        book = {name: pd.DataFrame(0.0, index=days, columns=list(COLS)) for name in STRUCT}
        coin_net = {}
        for coin, comp in v["coins"].items():
            cn = pd.Series(0.0, index=days)
            for (name, n), c in comp.items():
                x = c.reindex(days, fill_value=0.0)
                book[name] = book[name] + x / n_slots
                if name == "base":
                    cn = cn + net(x) / n_slots
            coin_net[coin] = cn
        out[p] = {"book": book, "coin_net": coin_net, "days": days}
    return out


def btc_trend_state() -> pd.Series:
    from .regime_gate import btc_daily
    c = btc_daily()
    ema = c.ewm(span=200, adjust=False, min_periods=200).mean()
    st = pd.Series(np.where(c > ema, "above", "below"), index=c.index).where(ema.notna(), "unknown")
    return st.shift(1).fillna("unknown")


def decompose(b: pd.DataFrame, coin_net: Dict[str, pd.Series], state: pd.Series) -> dict:
    r = net(b)
    long_net = b["gL"] - b["tL"] * 4.5e-4 + b["fL"]
    short_net = b["gS"] - b["tS"] * 4.5e-4 + b["fS"]
    st = state.reindex(r.index).fillna("unknown")
    by_state = {}
    for k in ("above", "below", "unknown"):
        m = st == k
        if m.sum():
            by_state[k] = {"days": int(m.sum()), "net_sum_pct": round(float(r[m].sum()) * 100, 2), "annual_pct": round(float(r[m].mean()) * 365 * 100, 2),
                           "sharpe": round(sl.sharpe(r[m]), 2), "long_sum_pct": round(float(long_net[m].sum()) * 100, 2),
                           "short_sum_pct": round(float(short_net[m].sum()) * 100, 2)}
    monthly = r.groupby(r.index.to_period("M")).sum()
    tot = {c: float(s.sum()) for c, s in coin_net.items()}
    total = sum(tot.values())
    ranked = sorted(tot.items(), key=lambda kv: -kv[1])
    ex_best = r - coin_net[ranked[0][0]]
    loo = {c: round(sl.sharpe(r - s), 3) for c, s in coin_net.items()}
    worst_loo = min(loo.items(), key=lambda kv: kv[1])
    return {
        "net": stats(r),
        "long": {**stats(long_net), "sum_pct": round(float(long_net.sum()) * 100, 2)},
        "short": {**stats(short_net), "sum_pct": round(float(short_net.sum()) * 100, 2)},
        "long_share_of_net": round(float(long_net.sum() / r.sum()), 3) if r.sum() else None,
        "by_btc_trend": by_state,
        "turnover_per_year": round(float((b["tL"] + b["tS"]).mean()) * 365, 2),
        "avg_gross_exposure": round(float(b["expo"].mean()), 3),
        "avg_long_exposure": round(float(b["expoL"].mean()), 3), "avg_short_exposure": round(float(b["expoS"].mean()), 3),
        "funding_annual_pct": round(float((b["fL"] + b["fS"]).mean()) * 365 * 100, 2),
        "cost_annual_pct": round(float((b["tL"] + b["tS"]).mean()) * 4.5e-4 * 365 * 100, 2),
        "worst_month": {"month": str(monthly.idxmin()), "pct": round(float(monthly.min()) * 100, 2)},
        "longest_drawdown_days": longest_drawdown_days(r),
        "coins": {"positive": sum(v > 0 for v in tot.values()), "of": len(tot),
                  "top1": {"coin": ranked[0][0], "share": round(ranked[0][1] / total, 3) if total else None},
                  "top3_share": round(sum(v for _, v in ranked[:3]) / total, 3) if total else None,
                  "sharpe_without_best": round(sl.sharpe(ex_best), 3),
                  "worst_leave_one_out": {"coin": worst_loo[0], "sharpe": worst_loo[1]},
                  "contribution_pct": {c: round(v * 100, 2) for c, v in ranked}},
    }


# ---------- live fidelity ----------

HL_BARS = Path("data/live_estate")


def _live_job(coin: str):
    from .fund import estate_shadow as es
    hl = pd.read_parquet(HL_BARS / f"{coin}_1h.parquet")
    bn, _ = _load_coin("y2026", coin)
    hlf, bnf = es._hl_funding(coin), bv.funding(coin)
    res = {"coin": coin, "agree": [], "daily": {}, "replay": {}}
    days = pd.date_range(LIVE_FROM, LIVE_TO - pd.Timedelta(days=1), freq="D")
    for n in LENGTHS:
        dh, wh = es.bayes_band_book(hl, n)
        db, wb = bv.positions(bn, "band_vt", n, "4h")
        ix = wh.index.intersection(wb.index)
        ix = ix[(ix >= LIVE_FROM) & (ix < LIVE_TO)]
        a, b = wh.reindex(ix), wb.reindex(ix)
        res["agree"].append({"n": n, "bars": len(ix), "sign_agree": float((np.sign(a) == np.sign(b)).mean()),
                             "both_in_agree": float(((np.sign(a) == np.sign(b)) & (a != 0)).sum() / max(1, ((a != 0) | (b != 0)).sum())),
                             "corr": float(np.corrcoef(a, b)[0, 1]) if a.std() > 0 and b.std() > 0 else None,
                             "mean_abs_diff": float((a - b).abs().mean()), "gross_hl": float(a.abs().mean()), "gross_bn": float(b.abs().mean())})
        for tag, fh, fb in (("fund", hlf, bnf), ("nofund", None, None)):
            res["daily"][(tag, n, "hl")] = bv.continuous_daily(dh, wh, fh).reindex(days, fill_value=0.0)
            res["daily"][(tag, n, "bn")] = bv.continuous_daily(db, wb, fb).reindex(days, fill_value=0.0)
        # (b) hourly replay: what the live sleeve wants each hour vs what the backtest holds
        t_end = hl.index[-1] + pd.Timedelta(hours=1)
        hours = pd.date_range(t_end - pd.Timedelta(days=REPLAY_DAYS), t_end - pd.Timedelta(hours=1), freq="1h")
        live = np.empty(len(hours))
        for i, t in enumerate(hours):
            _, w = es.bayes_band_book(hl[hl.index + pd.Timedelta(hours=1) <= t], n)
            live[i] = float(w.iloc[-1]) if len(w) else 0.0
        design = wh.copy()
        design.index = design.index + pd.Timedelta(hours=4)              # known at the bar's close
        design = design.reindex(hours, method="ffill").fillna(0.0).to_numpy()
        ret = (hl["open"].shift(-1) / hl["open"] - 1).reindex(hours).fillna(0.0).to_numpy()
        res["replay"][n] = {"hours": hours, "live": live, "design": design, "ret": ret}
    return res


def live_fidelity(workers: int = WORKERS) -> dict:
    from .fund import estate_shadow as es
    coins = [c for c in es.LAB_COINS if (HL_BARS / f"{c}_1h.parquet").exists() and (ROOTS["y2026"] / f"{c}.parquet").exists()]
    with ProcessPoolExecutor(workers) as pool:
        res = list(pool.map(_live_job, coins))
    slots = len(es.LAB_COINS) * len(LENGTHS)
    agree = pd.DataFrame([{"coin": r["coin"], **a} for r in res for a in r["agree"]])
    out = {"window": [str(LIVE_FROM.date()), str((LIVE_TO - pd.Timedelta(days=1)).date())], "coins": len(coins),
           "sign_agree_mean": round(float(agree["sign_agree"].mean()), 3),
           "sign_agree_by_length": {int(k): round(float(v), 3) for k, v in agree.groupby("n")["sign_agree"].mean().items()},
           "sign_agree_worst_coins": agree.groupby("coin")["sign_agree"].mean().sort_values().head(5).round(3).to_dict(),
           "weight_corr_mean": round(float(agree["corr"].mean()), 3), "mean_abs_weight_diff": round(float(agree["mean_abs_diff"].mean()), 3),
           "gross_hl_vs_bn": [round(float(agree["gross_hl"].mean()), 3), round(float(agree["gross_bn"].mean()), 3)]}
    for tag in ("fund", "nofund"):
        hl = sum(r["daily"][(tag, n, "hl")] for r in res for n in LENGTHS) / slots
        bn = sum(r["daily"][(tag, n, "bn")] for r in res for n in LENGTHS) / slots
        out[f"book_{tag}"] = {"hl": stats(hl), "bn": stats(bn), "daily_corr": round(float(hl.corr(bn)), 3),
                              "total_hl_pct": round(float(hl.sum()) * 100, 2), "total_bn_pct": round(float(bn.sum()) * 100, 2),
                              "tracking_error_annual_pct": round(float((hl - bn).std()) * math.sqrt(365) * 100, 2)}
    out["note"] = "Binance funding files end 2026-09-30, so in October the bn 'fund' book pays none; the 'nofund' pair is the clean comparison"
    # (b) hourly replay
    hours = res[0]["replay"][LENGTHS[0]]["hours"]
    live_book = np.zeros(len(hours)); des_book = np.zeros(len(hours)); flips = []; moved = []
    lp = np.zeros(len(hours)); dp = np.zeros(len(hours))
    per = 1.0 / slots
    coin_live = {}
    coin_des = {}
    for r in res:
        cl = np.zeros(len(hours)); cd = np.zeros(len(hours))
        for n in LENGTHS:
            x = r["replay"][n]
            cl += x["live"] * per; cd += x["design"] * per
            flips.append(float((np.sign(x["live"]) != np.sign(x["design"])).mean()))
            for w, acc in ((x["live"], lp), (x["design"], dp)):
                held = w                                      # wanted at hour t (bars closed through t-1h), filled near t's open
                turn = np.abs(np.diff(np.concatenate([[0.0], held])))
                acc += (held * x["ret"] - turn * 4.5e-4) * per
        coin_live[r["coin"]], coin_des[r["coin"]] = cl, cd
        moved.append(float((np.abs(np.diff(cl)) >= 0.01).mean()))
    hidx = pd.DatetimeIndex(hours)
    ld = pd.Series(lp, index=hidx).groupby(hidx.floor("D")).sum().iloc[1:]
    dd = pd.Series(dp, index=hidx).groupby(hidx.floor("D")).sum().iloc[1:]
    turn_l = sum(np.abs(np.diff(v)).sum() for v in coin_live.values()) / REPLAY_DAYS * 365
    turn_d = sum(np.abs(np.diff(v)).sum() for v in coin_des.values()) / REPLAY_DAYS * 365
    out["hourly_replay"] = {"days": REPLAY_DAYS, "slot_hours_sign_differs": round(float(np.mean(flips)), 4),
                            "coin_hours_wanted_move_ge_1pct": round(float(np.mean(moved)), 4),
                            "live_partial_bar": stats(ld), "design_complete_bars": stats(dd),
                            "turnover_per_year_live": round(float(turn_l), 2), "turnover_per_year_design": round(float(turn_d), 2),
                            "drag_annual_pct": round(float((ld - dd).mean()) * 365 * 100, 2)}
    out["extras"] = extras_check()
    return out


def extras_check() -> dict:
    from .fund import estate_shadow as es
    files = sorted(HL_BARS.glob("*_1h.parquet"))
    last = max(pd.read_parquet(f).index[-1] for f in files)
    out = {}
    for label, now in (("mid_4h_bar", (last + pd.Timedelta(hours=1)).floor("4h") - pd.Timedelta(hours=1)), ("latest_hour", last + pd.Timedelta(hours=1))):
        tmp = Path(tempfile.mkdtemp(prefix="bb236_"))
        try:
            for f in files:
                d = pd.read_parquet(f)
                d[d.index + pd.Timedelta(hours=1) <= now].to_parquet(tmp / f.name)
            w, notes = es.bayes_band_extras(now, tmp)
            # the same coins on complete 4h bars only (what the backtest would hold from this hour)
            comp = {}
            per = 1.0 / len(es.LAB_COINS) / len(LENGTHS)
            for f in files:
                d = pd.read_parquet(tmp / f.name)
                cut = d[d.index < now.floor("4h")]
                for n in LENGTHS:
                    _, ww = es.bayes_band_book(cut, n)
                    if len(ww) and ww.iloc[-1]:
                        c = f.stem.split("_")[0]
                        comp[c] = comp.get(c, 0.0) + per * float(ww.iloc[-1])
            out[label] = {"now": str(now), "coins": len(w), "gross": round(sum(abs(v) for v in w.values()), 4), "net": round(sum(w.values()), 4),
                          "max_coin": max(((c, round(v, 4)) for c, v in w.items()), key=lambda kv: abs(kv[1]), default=None), "notes": notes,
                          "complete_bar_gross": round(sum(abs(v) for v in comp.values()), 4),
                          "max_abs_diff_vs_complete_bars": round(max((abs(w.get(c, 0.0) - comp.get(c, 0.0)) for c in set(w) | set(comp)), default=0.0), 4)}
            if label == "latest_hour":
                (tmp / "BTC_1h.parquet").unlink()                                   # missing
                d = pd.read_parquet(tmp / "ETH_1h.parquet")
                d.iloc[:-5].to_parquet(tmp / "ETH_1h.parquet")                       # 5 hours old: stale under the 3h rule
                w2, notes2 = es.bayes_band_extras(now, tmp)
                out["stale_check"] = {"btc_dropped": "BTC" not in w2, "eth_dropped": "ETH" not in w2, "notes": notes2,
                                      "others_unchanged": all(abs(w2.get(c, 0) - v) < 1e-12 for c, v in w.items() if c not in ("BTC", "ETH"))}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    out["coins_without_hl_funding"] = [c for c in es.LAB_COINS if not (es.HL_FUNDING / f"{c}_funding.parquet").exists()]
    return out


# ---------- run ----------

def run(workers: int = WORKERS) -> dict:
    bk = books(workers)
    state = btc_trend_state()
    out = {"cluster": 236, "design": "band_vt 4h, lengths 30/60/120 blended, tv 0.40, cap 2, drift 0.25, 0.6/0.4 enter, 0.5 exit, 4.5 bp a side + funding",
           "reproduce": {p: stats(net(v["book"]["base"])) for p, v in bk.items()}}
    out["cost_stress"] = {p: {**{f"{c}bp": round(sl.sharpe(net(v["book"]["base"], c)), 3) for c in COSTS},
                              "funding_x1.5": round(sl.sharpe(net(v["book"]["base"], 4.5, 1.5)), 3),
                              "breakeven_bp_for_0.75": breakeven_bp(v["book"]["base"])} for p, v in bk.items()}
    out["neighbourhood"] = {name: {p: round(sl.sharpe(net(v["book"][name])), 3) for p, v in bk.items()} for name in STRUCT if name != "delay_1bar"}
    out["neighbourhood_annual_pct"] = {name: {p: round(float(net(v["book"][name]).mean()) * 365 * 100, 1) for p, v in bk.items()} for name in STRUCT if name != "delay_1bar"}
    out["decomposition"] = {p: decompose(v["book"]["base"], v["coin_net"], state) for p, v in bk.items()}
    ex = {}
    for p, v in bk.items():
        b = v["book"]["base"]
        ex[p] = {"next_open": round(sl.sharpe(net(b)), 3), "first_hour_typical": round(sl.sharpe(net(b, vwap=True)), 3),
                 "delay_1bar": round(sl.sharpe(net(v["book"]["delay_1bar"])), 3),
                 "first_hour_bp_per_unit_turnover": round(float(b["vadj"].sum() / (b["tL"] + b["tS"]).sum()) * -1e4, 2),
                 "first_hour_annual_pct_drag": round(float(b["vadj"].mean()) * -365 * 100, 2),
                 "delay_annual_pct": round(float(net(v["book"]["delay_1bar"]).mean()) * 365 * 100, 2)}
    out["execution"] = ex
    out["live_fidelity"] = live_fidelity(workers)
    return out


def _table(d: dict) -> str:
    return pd.DataFrame(d).T.to_string()


if __name__ == "__main__":
    r = run()
    Path("reports").mkdir(exist_ok=True)
    Path("reports/bayes_band_audit_236.json").write_text(json.dumps(r, indent=1, default=str), encoding="utf-8")
    print("REPRODUCE\n" + _table(r["reproduce"]))
    print("COST\n" + _table(r["cost_stress"]))
    print("NEIGHBOURHOOD\n" + _table(r["neighbourhood"]))
    print("EXECUTION\n" + _table(r["execution"]))
    for p, dcp in r["decomposition"].items():
        print(p, json.dumps({k: v for k, v in dcp.items() if k != "coins"}, default=str))
        print("  coins", json.dumps({k: v for k, v in dcp["coins"].items() if k != "contribution_pct"}))
    print("LIVE", json.dumps(r["live_fidelity"], indent=1, default=str))

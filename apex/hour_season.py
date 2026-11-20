"""Cluster 241: hour-of-day and funding-settlement seasonality in crypto perps.

Question: does a crypto perp drift in a fixed direction at particular UTC hours (around the Binance 00/08/16 settlements, the US cash open
13:30-14:30 UTC, the Asia open 00-01 UTC), strongly enough to trade those hours alone, after cost and funding, on years the rule never saw?

How this differs from what the estate already holds (not a re-run):
  funding_clock (apex/edges.py, MASTER_PLAN, failed)  conditional on a hot funding rate (> 1 bp / 8 h), fixed hours 23/0, 7/8, 15/16 chosen by
                                                      hypothesis, short before and long after, per coin inverse-vol. Here: no funding condition,
                                                      hours are learned from build data over all 24, the side is whatever build showed.
  weekend_fade (apex/edges.py, apex/hl_xyz.py)        a cross-sectional fade of each market's own weekend move, once a week. Here: no
                                                      dependence on any past move, a calendar schedule every day of the week.
  night_fade, overnight, premium_fade (apex/hl_xyz.py) Hyperliquid stock and index perps (xyz) around their home cash market's closed hours, or
                                                      against the oracle premium. Here: crypto perps, 24/7 markets, unconditional hourly drift.
  asia_breakout (apex/alpha)                          a gold range breakout after the Asia session, price-conditional. Here: no price condition.
  docs/ESTATE_LEDGER.md, HL_EDGE.md and MASTER_PLAN hold no hour-of-day drift test on crypto.

REGISTERED 2026-11-08, before any result was computed:
  data      Binance USD-M perp 1-hour bars. build = data/lab/build (31 coins, 2024-01..2025-12); judged on data/lab/test (14 coins,
            2020-01..2023-12) and data/lab/y2026 (20 coins, 2026-01..2026-10), loaded with strat_lab.load_scored (2026 gets build's last three
            months as warm-up; only bars from 2026-01-01 are scored). Funding: bayes_v2.funding (Binance, per settlement, positive: longs pay).
  return    bar h's return = open of the next bar / open of bar h - 1 (next-open to next-open), labelled by bar h's UTC open hour. A bar whose
            next bar is not exactly one hour later has no return.
  books     three, each its own trial:
              basket  the 1/N mean of every coin's return at that bar (coins present at that bar); traded as 1/N of each present coin
              BTC     BTC alone
              ETH     ETH alone
  learn     on build only: for each book and each of the 24 hours, the mean return, its standard error and t = mean / (std / sqrt(n)).
  pick      long hours: those with t > 2, at most the 3 with the highest mean. Short hours: those with t < -2, at most the 3 with the lowest
            mean. A book with no hour past |t| > 2 is not traded and fails.
  trade     during a long (short) hour the book holds +1 (-1) of capital from that bar's open to the next bar's open, flat otherwise.
            Consecutive held hours of the same side are not re-traded. Cost 4.5 bp a side on every unit of turnover. A position held over a
            bar that ends at a settlement (00, 08, 16 UTC) pays (long) or receives (short) that settlement's rate; a missing rate is charged 0
            and the share of held settlements with a known rate is reported. (Autopsy 2026-11-20, same rule fixed: a coin on 4-hour or 1-hour
            funding also pays the settlements its record shows at the other hours; see settles_at.)
  score     daily sums of hourly P&L over every calendar day of the period, Sharpe = mean / std x sqrt(365).
  control   200 random hour sets per book, the same number of long and short hours, drawn without replacement from the 24 hours
            (seed 241), run through the same trade rule on the same period.
  pass      per book: Sharpe >= 0.75 on test AND >= 0.5 on 2026 AND above the control's 95th percentile in both periods.
  trials    3 (basket, BTC, ETH). Nothing is re-picked after a result.

python -m apex.hour_season    -> reports/hour_season_241.json and .md
python -m apex.hour_season --dev-only    -> reports/hour_season_241_autopsy_dev.json and .md (build and test only; 2026 not re-read)
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import strat_lab as sl

CLUSTER = 241
SIDE_BP = 4.5
T_MIN = 2.0
MAX_PICK = 3
CONTROL_DRAWS = 200
SEED = 241
SETTLE_HOURS = (0, 8, 16)
BAR_TEST, BAR_2026 = 0.75, 0.5
BUILD, TEST, Y2026 = sl.BUILD, sl.TEST, Path("data/lab/y2026")
BOOKS = ("basket", "BTC", "ETH")
HOUR = pd.Timedelta(hours=1)


# ---------------------------------------------------------------- returns

def bar_returns(d: pd.DataFrame) -> pd.Series:
    """Next-open to next-open return of each bar, labelled by the bar's open time. NaN when the next bar is not one hour later."""
    o = d["open"].astype(float)
    nxt = o.shift(-1)
    gap = pd.Series(d.index, index=d.index).shift(-1) - d.index.to_series()
    r = nxt / o - 1
    return r.where(gap == HOUR)


def returns_panel(data: Dict[str, pd.DataFrame], coins: Optional[Iterable[str]] = None) -> pd.DataFrame:
    names = [c for c in (coins if coins is not None else data) if c in data]
    if not names:
        return pd.DataFrame()
    R = pd.concat({c: bar_returns(data[c]) for c in names}, axis=1).sort_index()
    return R


def book_coins(book: str, data: Dict[str, pd.DataFrame]) -> List[str]:
    return sorted(data) if book == "basket" else [book]


# ---------------------------------------------------------------- learning

def hour_stats(r: pd.Series) -> pd.DataFrame:
    """Per UTC hour: n, mean, std, t of the given return series (NaNs dropped)."""
    r = r.dropna()
    g = r.groupby(r.index.hour)
    out = pd.DataFrame({"n": g.size(), "mean": g.mean(), "std": g.std()}).reindex(range(24))
    out["t"] = out["mean"] / (out["std"] / np.sqrt(out["n"]))
    return out


def pick(stats: pd.DataFrame, t_min: float = T_MIN, k: int = MAX_PICK) -> Tuple[List[int], List[int]]:
    s = stats.dropna(subset=["t"])
    longs = s[s["t"] > t_min].sort_values("mean", ascending=False).index[:k]
    shorts = s[s["t"] < -t_min].sort_values("mean", ascending=True).index[:k]
    return sorted(int(h) for h in longs), sorted(int(h) for h in shorts)


def schedule(longs: Iterable[int], shorts: Iterable[int]) -> np.ndarray:
    s = np.zeros(24)
    s[list(longs)] = 1.0
    s[list(shorts)] = -1.0
    return s


def learn(data: Dict[str, pd.DataFrame], book: str) -> dict:
    R = returns_panel(data, book_coins(book, data))
    series = R.mean(axis=1, skipna=True) if book == "basket" else R[book]
    st = hour_stats(series)
    longs, shorts = pick(st)
    return {"stats": st, "longs": longs, "shorts": shorts}


# ---------------------------------------------------------------- trading

def settles_at(idx: pd.DatetimeIndex, rate: Optional[pd.Series]) -> np.ndarray:
    """Whether bar i ends at a settlement: the 8-hour grid (00/08/16 UTC), where a missing rate is unknown, or any hour the coin's own record
    shows a settlement. Autopsy 2026-11-20: Binance runs many perps on 4-hour or 1-hour funding (apex/venue_profiles.py), and before this
    a long held over a bar ending at 04, 12 or 20 UTC on such a coin paid nothing, so the record mis-stated funding on every 4h/1h coin."""
    end = idx + HOUR
    grid = np.isin(end.hour, SETTLE_HOURS)
    if rate is None or not len(rate):
        return grid
    return grid | end.isin(rate.index)


def bar_funding(coin: str, idx: pd.DatetimeIndex, rate: Optional[pd.Series]) -> pd.Series:
    """Funding rate charged to whoever holds bar i: the settlement at bar i's end (open + 1h), on whatever interval the coin settles
    (settles_at). NaN when a settlement on the 8-hour grid has no rate."""
    end = idx + HOUR
    is_settle = settles_at(idx, rate)
    if rate is None or not len(rate):
        vals = np.full(len(idx), np.nan)
    else:
        r = rate[~rate.index.duplicated(keep="last")]
        vals = r.reindex(end).to_numpy(dtype=float)
    vals = np.where(is_settle, vals, 0.0)
    return pd.Series(vals, index=idx)


class Prepared:
    """Per-book arrays on a common hourly grid, so 200 control schedules run cheaply."""

    def __init__(self, data: Dict[str, pd.DataFrame], book: str, rates: Dict[str, pd.Series], start=None, end=None):
        coins = book_coins(book, data)
        R = returns_panel(data, coins)
        if start is not None:
            R = R[R.index >= pd.Timestamp(start)]
        if end is not None:
            R = R[R.index < pd.Timestamp(end)]
        self.idx = R.index
        self.R = R.to_numpy(dtype=float)                                            # bars x coins, NaN where absent
        F = pd.concat({c: bar_funding(c, R.index, rates.get(c)) for c in R.columns}, axis=1)
        self.F = F.to_numpy(dtype=float)
        self.S = np.column_stack([settles_at(R.index, rates.get(c)) for c in R.columns]) if len(R.columns) else np.zeros((len(R), 0), bool)
        self.hours = R.index.hour.to_numpy()
        self.present = ~np.isnan(self.R)
        self.days = R.index.floor("D")
        first, last = (R.index[0].floor("D"), R.index[-1].floor("D")) if len(R) else (None, None)
        self.all_days = pd.date_range(first, last, freq="D") if first is not None else pd.DatetimeIndex([])
        self.coins = list(R.columns)

    def run(self, sched: np.ndarray) -> Tuple[pd.Series, dict]:
        side = sched[self.hours]                                                   # held during each bar, known from the clock alone
        held = np.where(self.present, side[:, None], 0.0)
        prev = np.vstack([np.zeros((1, held.shape[1])), held[:-1]])
        turn = np.abs(held - prev)
        fund_known = np.where(np.isnan(self.F), 0.0, self.F)
        pnl = held * np.nan_to_num(self.R) - turn * SIDE_BP * 1e-4 - held * fund_known
        n = self.present.sum(axis=1)
        bar = np.where(n > 0, pnl.sum(axis=1) / np.maximum(n, 1), 0.0)               # 1/N of the coins present at this bar
        daily = pd.Series(bar, index=self.idx).groupby(self.days).sum().reindex(self.all_days, fill_value=0.0)
        settle_held = (held != 0) & self.S
        known = settle_held & ~np.isnan(self.F)
        info = {"turnover_per_day": float(turn.sum() / max(len(self.coins), 1) / max(len(self.all_days), 1)),
                "funding_covered": float(known.sum() / settle_held.sum()) if settle_held.sum() else None,
                "funding_paid_bp_per_day": float(-(held * fund_known).sum() / max(len(self.coins), 1) / max(len(self.all_days), 1) * 1e4)}
        return daily, info


def sharpe(x: pd.Series) -> float:
    return sl.sharpe(x)


def stats(x: pd.Series) -> dict:
    if not len(x):
        return {"sharpe": 0.0, "ann_return": 0.0, "days": 0}
    eq = x.cumsum()
    return {"sharpe": round(sharpe(x), 3), "ann_return": round(float(x.mean() * 365), 4), "ann_vol": round(float(x.std() * math.sqrt(365)), 4),
            "max_dd": round(float((eq - eq.cummax()).min()), 4), "days": int(len(x)),
            "by_year": {int(y): round(sharpe(v), 2) for y, v in x.groupby(x.index.year)}}


def controls(prep: Prepared, n_long: int, n_short: int, draws: int = CONTROL_DRAWS, seed: int = SEED) -> np.ndarray:
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(draws):
        hs = rng.choice(24, n_long + n_short, replace=False)
        out.append(sharpe(prep.run(schedule(hs[:n_long], hs[n_long:]))[0]))
    return np.array(out)


# ---------------------------------------------------------------- report

def rates_for(coins: Iterable[str]) -> Dict[str, pd.Series]:
    from .bayes_v2 import funding
    return {c: funding(c) for c in coins}


def run(draws: int = CONTROL_DRAWS, dev_only: bool = False) -> dict:
    """dev_only (autopsy 2026-11-20): learn on build and score test (2020-23) only. 2026 was read with the original result and is not
    scored again, so a rerun after the funding fix reopens only the development verdict."""
    build = sl.load(BUILD)
    test, _ = sl.load_scored(TEST)
    y26, y26_start = ({}, None) if dev_only else sl.load_scored(Y2026)
    rates = rates_for(set(build) | set(test) | set(y26))
    out: dict = {"cluster": CLUSTER, "registered": "2026-11-08, apex/hour_season.py docstring", "side_bp": SIDE_BP, "t_min": T_MIN,
                 "max_pick": MAX_PICK, "control_draws": draws, "trials": len(BOOKS), "books": {}}
    for book in BOOKS:
        L = learn(build, book)
        st = L["stats"]
        rec: dict = {"longs": L["longs"], "shorts": L["shorts"],
                     "build_hours": {int(h): {"mean_bp": round(float(st.loc[h, "mean"]) * 1e4, 2), "t": round(float(st.loc[h, "t"]), 2)} for h in range(24)}}
        for name, dd, start in (("test", test, None), ("y2026", y26, y26_start))[:1 if dev_only else 2]:
            if book != "basket" and book not in dd:
                rec[name] = {"missing": True}
                continue
            R = returns_panel(dd, book_coins(book, dd))
            ser = R.mean(axis=1) if book == "basket" else R[book]
            if start is not None:
                ser = ser[ser.index >= start]
            hs = hour_stats(ser)
            rec.setdefault("hours_out", {})[name] = {int(h): {"mean_bp": round(float(hs.loc[h, "mean"]) * 1e4, 2), "t": round(float(hs.loc[h, "t"]), 2)} for h in range(24)}
        if not L["longs"] and not L["shorts"]:
            rec["verdict"] = "FAIL: no hour past |t| > 2 on build, nothing to trade"
            out["books"][book] = rec
            continue
        sched = schedule(L["longs"], L["shorts"])
        pb = Prepared(build, book, rates)
        db, ib = pb.run(sched)
        rec["build"] = {**stats(db), **ib}
        ok = True
        for name, dd, start, bar in (("test", test, None, BAR_TEST), ("y2026", y26, y26_start, BAR_2026))[:1 if dev_only else 2]:
            if book != "basket" and book not in dd:
                ok = False
                continue
            p = Prepared(dd, book, rates, start=start)
            d, info = p.run(sched)
            c = controls(p, len(L["longs"]), len(L["shorts"]), draws)
            p95 = float(np.percentile(c, 95))
            s = sharpe(d)
            rec[name] = {**stats(d), **info, "coins": len(p.coins), "control_p95": round(p95, 3), "control_median": round(float(np.median(c)), 3),
                         "control_rank": round(float((c < s).mean()), 3), "bar": bar, "clears_bar": s >= bar, "beats_control": s > p95}
            ok = ok and s >= bar and s > p95
        rec["verdict"] = ("PASSES DEVELOPMENT (2026 not re-read)" if ok else "FAIL") if dev_only else ("PASS" if ok else "FAIL")
        out["books"][book] = rec
    out["passes"] = [b for b, r in out["books"].items() if r["verdict"].startswith("PASS")]
    out["dev_only"] = dev_only
    return out


def write_md(out: dict, path: Path) -> None:
    L = [f"# Cluster {out['cluster']}: hour-of-day seasonality in crypto perps", "",
         f"Registered in apex/hour_season.py before results. {out['side_bp']} bp a side, funding at each coin's own settlements (00/08/16 and, on 4h/1h coins, the rest), "
         f"{out['control_draws']} random hour sets per book. Trials used: {out['trials']}.", "",
         "| Book | Long hours | Short hours | Build Sharpe | Test Sharpe (ctl p95) | 2026 Sharpe (ctl p95) | Verdict |", "|---|---|---|---|---|---|---|"]
    for b, r in out["books"].items():
        def cell(k):
            x = r.get(k)
            return f"{x['sharpe']} ({x['control_p95']})" if x and "control_p95" in x else "-"
        L.append(f"| {b} | {r['longs']} | {r['shorts']} | {r.get('build', {}).get('sharpe', '-')} | {cell('test')} | {cell('y2026')} | {r['verdict']} |")
    L += ["", "Hours are UTC bar opens; a bar is held from its open to the next bar's open.", ""]
    for b, r in out["books"].items():
        picked = r["longs"] + r["shorts"]
        if not picked:
            continue
        L.append(f"## {b}: picked hours, mean bp (t) by period")
        L.append("| Hour | Build | Test | 2026 |")
        L.append("|---|---|---|---|")
        for h in picked:
            row = [f"{r['build_hours'][h]['mean_bp']} ({r['build_hours'][h]['t']})"]
            for k in ("test", "y2026"):
                v = r.get("hours_out", {}).get(k, {}).get(h)
                row.append(f"{v['mean_bp']} ({v['t']})" if v else "-")
            L.append(f"| {h:02d} | " + " | ".join(row) + " |")
        L.append("")
    L.append(f"Passing books: {out['passes'] or 'none'}.")
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def main(argv=None) -> None:
    import sys
    dev_only = "--dev-only" in (sys.argv[1:] if argv is None else argv)
    out = run(dev_only=dev_only)
    Path("reports").mkdir(exist_ok=True)
    jp = Path(f"reports/hour_season_{CLUSTER}{'_autopsy_dev' if dev_only else ''}.json")
    jp.write_text(json.dumps(out, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    write_md(out, jp.with_suffix(".md"))
    print(jp.with_suffix(".md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()

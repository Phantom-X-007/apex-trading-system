"""Trial clusters 57 and 58. Rules are in docs/HL_EDGE.md section 10, committed before any of this ran.

python -m apex.hl_multi anomalies                        cluster 57, development only
python -m apex.hl_multi anomalies --open-holdout NAME    opens the locked period, once, for a signal that passed development
python -m apex.hl_multi multi [--with NAME ...]          cluster 58, with each signal that survived its holdout
python -m apex.hl_multi majors [--open-holdout majors_trend]    cluster 59
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Dict, Iterable, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import RISK_UNIT, TAKER_BP, eligible, load_universe, sleeves as broad_sleeves, run as broad_run
from .hl_edge import TARGET_VOL, _show, balanced, report
from .hl_search2 import fixed_with_margin, load_pairs
from .hl_search3 import binance_carry_record
from .portfolio import risk_parity, vol_target

BTC = "BTCUSDT"
DEV_START, DEV_END = "2022-03-01", "2024-12-31"
HOLD_START, HOLD_END = "2025-01-01", "2026-09-30"
DEV_SHARPE, HOLD_SHARPE = 0.75, 0.5
TOP = 50
VOLS = (0.10, 0.20, 0.30)
THROTTLE_DD = 0.25
OPENED = Path("reports/hl_multi_holdouts_opened.txt")      # the holdout is opened once, and this keeps the record of it
MAJORS_N = 5
MAJORS_COIN_VOL = 0.20
MAJORS_MAX_GROSS = 1.0                                     # no leverage in this sleeve


def anomaly_signals(P: pd.DataFrame, btc: str = BTC) -> Dict[str, pd.DataFrame]:
    """Each uses closes through the signal day only. Higher means long."""
    r = np.log(P).diff()
    vol = r.rolling(30, min_periods=20).std()
    best = P.pct_change(fill_method=None).rolling(30, min_periods=20).max()
    b = r[btc]
    beta = r.rolling(90, min_periods=60).cov(b).div(b.rolling(90, min_periods=60).var(), axis=0)
    mom = np.log(P.shift(1)) - np.log(P.shift(28))
    return {"low_vol": -vol, "lottery": -best, "resid_mom": mom.sub(beta.mul(mom[btc], axis=0))}


def weights(sig: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, top: int = TOP, delay: int = 0) -> pd.DataFrame:
    """Position at each day's close. It earns from the next day on."""
    elig, _ = eligible(P, Q, top)
    dvol = np.log(P).diff().rolling(30, min_periods=20).std()
    dvol = dvol.where(dvol > 0)
    w = (balanced(sig.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    w = w.where(pd.Series(P.index.dayofweek == 0, index=P.index), np.nan).ffill().fillna(0.0)
    w = w.shift(delay).fillna(0.0)
    return w.where(P.shift(-1).notna(), 0.0)               # no position into a day with no price: delisting closes at the last close


def book(sig: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, top: int = TOP, delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    """Net daily return of the balanced book before vol targeting, and the number of position changes."""
    return _net(weights(sig, P, Q, top, delay), P, Q, F, cost_mult)


def majors_weights(P: pd.DataFrame, Q: pd.DataFrame, always: bool = False, delay: int = 0) -> pd.DataFrame:
    """Cluster 59. Long the largest coins while they rise and flat otherwise. always is the control: the same coins and sizes, always held."""
    elig, _ = eligible(P, Q, MAJORS_N)
    dvol = np.log(P).diff().rolling(30, min_periods=20).std()
    dvol = dvol.where(dvol > 0)
    z = sum(((np.log(P) - np.log(P.shift(n))) / (dvol * np.sqrt(n))).clip(-3, 3) for n in (20, 60, 120)) / 3
    on = elig & (z.notna() if always else z > 0)
    w = (MAJORS_COIN_VOL / (dvol * math.sqrt(365)) / MAJORS_N).where(on, 0.0).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.mul((MAJORS_MAX_GROSS / w.sum(axis=1).replace(0, np.nan)).clip(upper=1.0).fillna(1.0), axis=0)
    w = w.shift(delay).fillna(0.0)
    return w.where(P.shift(-1).notna(), 0.0)


def _net(w: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, F: pd.DataFrame, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    _, rank = eligible(P, Q, 10_000)
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    slip = pd.DataFrame(np.select([rank <= 20, rank <= 50], [2.0, 5.0], 10.0), index=P.index, columns=P.columns)
    cost = (change * (TAKER_BP + slip) * 1e-4 * cost_mult).sum(axis=1)
    net = (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - (held * F.fillna(0.0)).sum(axis=1) - cost
    live = held.abs().sum(axis=1) > 0
    return (net[live.idxmax():] if live.any() else net.iloc[:0]), int((change > 0).sum().sum())


def majors(P, Q, F, start=None, end=None, always: bool = False, delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    r, n = _net(majors_weights(P, Q, always, delay), P, Q, F, cost_mult)
    return r[start:end], n


def passes_majors_dev(base: float, late: float, double: float, control: float) -> bool:
    return base > DEV_SHARPE and late > 0 and double > 0 and base > control


def run_majors(open_holdout: bool = False) -> bool:
    P, Q, F = load_universe()
    r, n = majors(P, Q, F, DEV_START, DEV_END)
    late = sharpe(majors(P, Q, F, DEV_START, DEV_END, delay=1)[0], 365)
    double = sharpe(majors(P, Q, F, DEV_START, DEV_END, cost_mult=2.0)[0], 365)
    held = majors(P, Q, F, DEV_START, DEV_END, always=True)[0]
    _show("majors_trend dev", report(r, n))
    _show("always held, control", report(held, n))
    ok = passes_majors_dev(sharpe(r, 365), late, double, sharpe(held, 365))
    print(f"{'':26s} one day late SR {late:5.2f}   double cost SR {double:5.2f}   by year {by_year(r)}   control by year {by_year(held)}   worst day {r.min():.2%}   {'PASSES development' if ok else 'fails development: holdout stays locked'}", flush=True)
    if open_holdout:
        if not ok:
            raise SystemExit("majors_trend did not pass development, so its holdout stays locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write("majors_trend\n")
        h, nh = majors(P, Q, F, HOLD_START, HOLD_END)
        late = sharpe(majors(P, Q, F, HOLD_START, HOLD_END, delay=1)[0], 365)
        double = sharpe(majors(P, Q, F, HOLD_START, HOLD_END, cost_mult=2.0)[0], 365)
        _show("majors_trend HOLDOUT", report(h, nh))
        _show("always held, control", report(majors(P, Q, F, HOLD_START, HOLD_END, always=True)[0], nh))
        print(f"{'':26s} one day late SR {late:5.2f}   double cost SR {double:5.2f}   by year {by_year(h)}   worst day {h.min():.2%}   {'SURVIVES' if survives(sharpe(h, 365), late, double) else 'fails its holdout'}", flush=True)
    return ok


def _sized(sig, P, Q, F, start=None, end=None, **kw) -> Tuple[pd.Series, int]:
    """Vol targeting runs on the whole record and is cut to dates afterwards, as it only looks back."""
    raw, n = book(sig, P, Q, F, **kw)
    return vol_target(raw, TARGET_VOL, 365)[start:end], n


def placebo(P, Q, F, n: int = 30, seed: int = 57, end: str = DEV_END) -> Tuple[float, float, float]:
    """Random signals through the same book. The mean must be at or below zero, or the book itself is earning."""
    rng, out = np.random.default_rng(seed), []
    for _ in range(n):
        s = pd.DataFrame(rng.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna())
        out.append(sharpe(_sized(s, P, Q, F, DEV_START, end)[0], 365))
    return float(np.mean(out)), float(np.std(out)), float(np.max(out))


def passes_dev(base: float, late: float, double: float, control_mean: float) -> bool:
    return base > DEV_SHARPE and late > 0 and double > 0 and control_mean <= 0


def survives(base: float, late: float, double: float) -> bool:
    return base > HOLD_SHARPE and late > 0 and double > 0


def by_year(r: pd.Series) -> str:
    return ", ".join(f"{y}: {sharpe(g, 365):.2f}" for y, g in r.groupby(r.index.year))


def run_anomalies(open_holdout: Optional[str] = None) -> Dict[str, bool]:
    P, Q, F = load_universe()
    sigs = anomaly_signals(P)
    print(f"{P.shape[1]} perps, {P.index[0].date()} to {P.index[-1].date()}", flush=True)
    control = placebo(P, Q, F)
    print(f"random-signal control on development: mean {control[0]:.2f}, sd {control[1]:.2f}, best {control[2]:.2f}", flush=True)
    out = {}
    for name, s in sigs.items():
        r, n = _sized(s, P, Q, F, DEV_START, DEV_END)
        late = sharpe(_sized(s, P, Q, F, DEV_START, DEV_END, delay=1)[0], 365)
        double = sharpe(_sized(s, P, Q, F, DEV_START, DEV_END, cost_mult=2.0)[0], 365)
        _show(f"{name} dev", report(r, n))
        ok = passes_dev(sharpe(r, 365), late, double, control[0])
        out[name] = ok
        print(f"{'':26s} one day late SR {late:5.2f}   double cost SR {double:5.2f}   by year {by_year(r)}   {'PASSES development' if ok else 'fails development: holdout stays locked'}", flush=True)
    if open_holdout:
        if not out.get(open_holdout):
            raise SystemExit(f"{open_holdout} did not pass development, so its holdout stays locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        if OPENED.exists() and open_holdout in OPENED.read_text(encoding="utf-8").split():
            print(f"note: {open_holdout}'s holdout was opened before, so this is a repeat of the same numbers and not new evidence")
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write(open_holdout + "\n")
        s = sigs[open_holdout]
        r, n = _sized(s, P, Q, F, HOLD_START, HOLD_END)
        late = sharpe(_sized(s, P, Q, F, HOLD_START, HOLD_END, delay=1)[0], 365)
        double = sharpe(_sized(s, P, Q, F, HOLD_START, HOLD_END, cost_mult=2.0)[0], 365)
        _show(f"{open_holdout} HOLDOUT", report(r, n))
        print(f"{'':26s} one day late SR {late:5.2f}   double cost SR {double:5.2f}   by year {by_year(r)}   {'SURVIVES' if survives(sharpe(r, 365), late, double) else 'fails its holdout'}", flush=True)
    return out


def throttled(active: pd.Series, carry: pd.Series, vol: float, throttle: bool) -> pd.Series:
    """Half in the unlevered carry, half in the active book at this volatility. The throttle reads the whole book's drawdown through the prior day."""
    a = vol_target(active, vol, 365)
    j = pd.concat({"a": a, "c": carry}, axis=1).dropna()
    if not throttle:
        return 0.5 * j["a"] + 0.5 * j["c"]
    eq, peak, out = 1.0, 1.0, []
    for x, y in zip(j["a"].to_numpy(), j["c"].to_numpy()):
        dd = 1 - eq / peak
        day = 0.5 * x * max(0.0, 1 - dd / THROTTLE_DD) + 0.5 * y
        out.append(day)
        eq *= 1 + day
        peak = max(peak, eq)
    return pd.Series(out, index=j.index)


def active_book(streams: Dict[str, pd.Series]) -> pd.Series:
    R = pd.DataFrame(streams).sort_index().dropna(how="all")
    return (risk_parity(R) * R.fillna(0.0)).sum(axis=1)


def run_multi(with_signals: Iterable[str] = ()) -> None:
    P, Q, F = load_universe()
    trend = vol_target(broad_run(broad_sleeves(P, Q, F, TOP)["ts_trend"], P, Q, F, TOP)["net"], TARGET_VOL, 365)
    bc, nb = binance_carry_record()
    hy, nh, _ = fixed_with_margin(load_pairs(quiet=True), ["HYPE"])
    streams = {"binance_carry": bc, "ts_trend": trend}
    trades = nb + nh
    sigs = anomaly_signals(P)
    for name in with_signals:
        streams[name], n = _sized(sigs[name], P, Q, F)
        trades += n
    start = hy.index[0]
    print(f"from {start.date()} to {HOLD_END}. Sleeves: {list(streams)} and hype_carry")
    table = pd.DataFrame(streams)[start:HOLD_END].join(hy.rename("hype_carry"), how="inner")
    print("correlations\n" + table.corr().round(2).to_string())
    for name in table:
        print(f"  {name:15s} Sharpe {sharpe(table[name].dropna(), 365):5.2f}")
    core = (0.5 * bc + 0.5 * hy).dropna()[start:HOLD_END]
    _show("hl_core, same dates", report(core, nb + nh))
    active = active_book(streams)
    for vol in VOLS:
        r = throttled(active, hy, vol, throttle=vol > TARGET_VOL)[start:HOLD_END]
        _show(f"hl_multi at {vol:.0%} active", report(r, trades))
        print(f"{'':26s} trailing 12m {(1 + r.iloc[-365:]).prod() - 1:+.2%}, worst day {r.min():.2%}, months positive {(r.resample('ME').sum() > 0).mean():.0%}, by year {by_year(r)}", flush=True)
    long = vol_target(active, TARGET_VOL, 365)[DEV_START:HOLD_END]
    _show("active alone, long record", report(long, trades))
    print(f"{'':26s} by year {by_year(long)}", flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("what", choices=["anomalies", "multi", "majors"])
    a.add_argument("--open-holdout")
    a.add_argument("--with", dest="signals", nargs="*", default=[])
    x = a.parse_args()
    if x.what == "anomalies":
        run_anomalies(x.open_holdout)
    elif x.what == "majors":
        run_majors(bool(x.open_holdout))
    else:
        run_multi(x.signals)

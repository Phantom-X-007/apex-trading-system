"""Trial clusters 51-53. Rules are in docs/HL_EDGE.md section 8, committed before any of this ran.

python -m apex.hl_search3 core                 cluster 51
python -m apex.hl_search3 flow [--open-holdout hype_flow]        cluster 52
python -m apex.hl_search3 reversal [--open-holdout weekly_reversal]        cluster 53
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .factors import RISK_UNIT
from .hl_edge import BULK_END, HOLDOUT_START, PERP_TAKER_BP, SLIP_LARGE_BP, TARGET_VOL, _book, _show, binance_funding, load_native, placebo, report, xs_book
from .hl_search2 import fixed_with_margin, load_pairs
from .portfolio import vol_target

DEV_END = pd.Timestamp(HOLDOUT_START) - pd.Timedelta(days=1)
CORE_END = "2026-09-30"                 # the last day of the Binance funding file


def _t(r: pd.Series) -> float:
    return float(r.mean() / r.std() * math.sqrt(len(r)))


def _year(r: pd.Series) -> dict:
    return {int(y): round(sharpe(g, 365), 2) for y, g in r.groupby(r.index.year)}


def _tail(r: pd.Series) -> str:
    return f"trailing 12m {(1 + r.iloc[-365:]).prod() - 1:.2%}, 6m {(1 + r.iloc[-182:]).prod() - 1:.2%}, worst day {r.min():.2%}, t {_t(r):.2f}, by year {_year(r)}"


SEAM_DAYS = 90                          # days of overlap the candle-volume scale is measured on
SEAM_CLIP = (0.25, 4.0)


def seam_scale(bulk: pd.DataFrame, candle: pd.DataFrame, last: pd.Timestamp, days: int = SEAM_DAYS) -> float:
    """What candle dollars (base volume x close) must be multiplied by to read as the bulk file's dollars: the median ratio over the last
    `days` of their overlap, on coin-days where both are positive. 1.0 when there is no overlap.
    Autopsy 2026-11-20: candle volume was v x (open + close), twice v x price, with nothing to show the bulk file counts that way, so the
    $1M floors loosened at the seam (2026-04-03) and a 30-day mean straddling it mixed two scales. Measured, not assumed, either way."""
    a = bulk.loc[last - pd.Timedelta(days=days - 1):last]
    b = candle.reindex(index=a.index, columns=a.columns)
    ratio = pd.Series((a.where(a > 0) / b.where(b > 0)).to_numpy().ravel()).dropna()
    if not len(ratio):
        return 1.0
    return float(np.clip(ratio.median(), *SEAM_CLIP))


def extended_panel(end: str = CORE_END) -> Dict[str, pd.DataFrame]:
    """Bulk statistics to their last day, candles and the hourly funding record after it. Candle volume after the seam is put on the bulk
    file's scale (seam_scale)."""
    d = load_native()
    Pb, Vb, Fb = d["P"], d["V"], d["F"]
    close, vol = {}, {}
    for p in Path("data/hl/d1").glob("*.parquet"):
        if "@" not in p.stem and "/" not in p.stem:
            k = pd.read_parquet(p)
            close[p.stem], vol[p.stem] = k["c"], k["v"] * k["c"]      # base units x close, as hl_xyz.load and venue_volume
    idx = pd.date_range(Pb.index[0], end, freq="D")
    cols = sorted(set(Pb.columns) | set(close))
    P = pd.concat(close, axis=1).reindex(index=idx, columns=cols)
    V = pd.concat(vol, axis=1).reindex(index=idx, columns=cols)
    V = V * seam_scale(Vb.reindex(columns=cols), V, Pb.index[-1])
    P.loc[:Pb.index[-1]] = Pb.reindex(columns=cols)
    V.loc[:Pb.index[-1]] = Vb.reindex(columns=cols)
    fr = {}
    for f in Path("data/hl/funding_recent").glob("*.parquet"):
        r = pd.read_parquet(f)["rate"]
        fr[f.stem] = r.groupby(r.index.floor("D")).sum()
    F = pd.concat(fr, axis=1).reindex(index=idx, columns=cols)
    F.loc[:Pb.index[-1]] = Fb.reindex(columns=cols)
    return {"P": P, "V": V, "F": F}


def binance_carry_record(end: str = CORE_END) -> Tuple[pd.Series, int]:
    D = extended_panel(end)
    cols, idx = list(D["P"].columns), D["P"].index
    sig = -binance_funding(cols, idx).rolling(7, min_periods=5).sum().reindex(columns=cols)
    raw, n = xs_book(sig, "weekly", D)
    return vol_target(raw, TARGET_VOL, 365), n


def run_core() -> None:
    bc, nb = binance_carry_record()
    hy, nh, _ = fixed_with_margin(load_pairs(quiet=True), ["HYPE"])
    j = pd.concat({"bc": bc, "hy": hy}, axis=1).dropna()
    j = j[j.index >= hy.index[0]]
    r = 0.5 * j["bc"] + 0.5 * j["hy"]
    print("from", r.index[0].date(), "to", r.index[-1].date(), "correlation of the two", round(float(j["bc"].corr(j["hy"])), 3))
    _show("binance_carry, same dates", report(j["bc"], nb))
    _show("hype_carry, same dates", report(j["hy"], nh))
    _show("hl_core", report(r, nb + nh))
    print(f"{'':26s} {_tail(r)}; months positive {(r.resample('ME').sum() > 0).mean():.0%}")


def venue_volume() -> pd.Series:
    out = {}
    for p in Path("data/hl/d1").glob("*.parquet"):
        if "@" not in p.stem and "/" not in p.stem:
            k = pd.read_parquet(p)
            out[p.stem] = k["c"] * k["v"]
    return pd.concat(out, axis=1).sum(axis=1)


def flow_on(volume: pd.Series) -> pd.Series:
    return volume.rolling(7, min_periods=7).mean() > volume.rolling(30, min_periods=30).mean()


def pair_book(on: pd.Series, P: pd.DataFrame, F: pd.DataFrame, delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    """Long the first column, short the second, equal risk, when `on` at the close. Held from the next day."""
    R = P.pct_change(fill_method=None)
    dv = np.log(P).diff().rolling(30, min_periods=20).std()
    w = pd.DataFrame({P.columns[0]: 1.0 / dv.iloc[:, 0], P.columns[1]: -1.0 / dv.iloc[:, 1]})
    w = w.div((w.abs() * dv).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    w = w.where(on.reindex(w.index).fillna(False).astype(bool), 0.0).fillna(0.0).shift(delay).fillna(0.0)
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    net = (held * R.fillna(0.0)).sum(axis=1) - (held * F.reindex_like(held).fillna(0.0)).sum(axis=1) - (change * (PERP_TAKER_BP + SLIP_LARGE_BP) * 1e-4 * cost_mult).sum(axis=1)
    return vol_target(net[(held.abs().sum(axis=1) > 0).idxmax():], TARGET_VOL, 365), int((on.astype(float).diff().abs() > 0).sum() * 2)


def run_flow(open_holdout: bool = False) -> None:
    P = pd.DataFrame({c: pd.read_parquet(f"data/hl/d1/{c}.parquet")["c"] for c in ("HYPE", "BTC")}).dropna()
    fu = {c: pd.read_parquet(f"data/hl/carry/{c}_funding.parquet")["rate"] for c in P.columns}
    F = pd.DataFrame({c: s.groupby(s.index.floor("D")).sum() for c, s in fu.items()}).reindex(P.index)
    on = flow_on(venue_volume()).reindex(P.index).fillna(False)
    always = pd.Series(True, index=P.index)
    print("share of days on, development", round(float(on[:DEV_END].mean()), 2), "after", round(float(on[HOLDOUT_START:].mean()), 2))
    r, n = pair_book(on, P, F)
    late, _ = pair_book(on, P, F, delay=1)
    dbl, _ = pair_book(on, P, F, cost_mult=2.0)
    ctl, _ = pair_book(always, P, F)
    _show("hype_flow dev", report(r[:DEV_END], n))
    _show("always on dev", report(ctl[:DEV_END], 2))
    print(f"{'':26s} one day late SR {sharpe(late[:DEV_END], 365):5.2f}   double cost SR {sharpe(dbl[:DEV_END], 365):5.2f}", flush=True)
    if open_holdout:
        print("HOLDOUT, first and only look:", HOLDOUT_START, "to", P.index[-1].date())
        h, c = r[HOLDOUT_START:], ctl[HOLDOUT_START:]
        _show("hype_flow HOLDOUT", report(h, n))
        print(f"{'':26s} {_tail(h)}")
        print(f"{'':26s} one day late SR {sharpe(late[HOLDOUT_START:], 365):5.2f}   double cost SR {sharpe(dbl[HOLDOUT_START:], 365):5.2f}")
        _show("always on HOLDOUT", report(c, 2))
        diff = (h - c).dropna()
        print(f"  minus always on: {diff.mean() * 365:.1%}/yr, t {_t(diff):.2f}", flush=True)


def run_reversal(open_holdout: bool = False) -> None:
    d = load_native()
    s = -(np.log(d["P"]) - np.log(d["P"].shift(7)))
    print("random signals weekly: mean, sd, best", [round(x, 2) for x in placebo(d, "weekly", end=DEV_END)], flush=True)
    r, n = _book(s, "weekly", d, end=DEV_END)
    _show("weekly_reversal dev", report(r, n))
    late, _ = _book(s, "weekly", d, delay=1, end=DEV_END)
    dbl, _ = _book(s, "weekly", d, cost_mult=2.0, end=DEV_END)
    print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f}   double cost SR {sharpe(dbl, 365):5.2f}   by year {_year(r)}", flush=True)
    if open_holdout:
        h, nh = _book(s, "weekly", d, start=HOLDOUT_START, end=BULK_END)
        print("HOLDOUT, first and only look:", HOLDOUT_START, "to", BULK_END)
        _show("weekly_reversal HOLDOUT", report(h, nh))
        late, _ = _book(s, "weekly", d, delay=1, start=HOLDOUT_START, end=BULK_END)
        dbl, _ = _book(s, "weekly", d, cost_mult=2.0, start=HOLDOUT_START, end=BULK_END)
        print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f}   double cost SR {sharpe(dbl, 365):5.2f}", flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("what", choices=["core", "flow", "reversal"])
    a.add_argument("--open-holdout", default=None)
    x = a.parse_args()
    {"core": lambda: run_core(), "flow": lambda: run_flow(bool(x.open_holdout)), "reversal": lambda: run_reversal(bool(x.open_holdout))}[x.what]()

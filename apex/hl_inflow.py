"""Cluster 269: money arriving at the venue as alternative data (docs/HL_EDGE.md section 99, registered before running).

python -m apex.hl_inflow run                  development, 2023-09-01 to 2025-06-30
python -m apex.hl_inflow run --open-holdout   2025-07-01 to 2026-10-31, once, for a reading that passed

The owner's video: funds count cars in store car parks from space and read the sales before they are announced. The crypto analogue
that this machine already has is the dollars parked on Hyperliquid itself: DefiLlama's daily total value locked for Hyperliquid
(data/llama/tvl/HYPE.parquet, 2023-06 on). New money arriving is the full car park; it should show up as demand for leverage before it
shows up in prices or funding.

Signal: the 7-day log change of that value, z-scored over the trailing 90 days, known a day late (DefiLlama's last day is partial).
Readings (one cluster):
  inflow_majors   long an equal-weight basket of BTC, ETH and SOL perps (data/universe closes, funding charged) on days after a positive
                  signal, flat otherwise; 5 bp taker and 2 bp slippage per unit traded; at 10 % volatility. It must beat the same basket
                  always held (the always-on control) and the mean plus 2 sd of 20 random timings with the same share of days on.
  inflow_carry    the running carry sleeve's own record (hl_search3.binance_carry_record) at 1.5x after a positive signal and 0.5x after
                  a negative one, against itself at 1x. The question is whether inflows tell when carry pays (more leveraged longs pay
                  more funding). Read as the overlay: the timed record less the plain one.
Gates, each reading: Sharpe above 0.75 (the overlay's own, for inflow_carry); positive with the signal a further day late and at double
cost; above the random-timing controls' mean plus 2 sd; for inflow_majors, above the always-on basket too. A pass opens the holdout once.
Limits stated now: one venue, about two years, so few independent weeks; and the value counts tokens as well as dollars deposited, so part
of it moves with prices.
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

NAME = "hl_inflow"
READINGS = ("inflow_majors", "inflow_carry")
TVL = Path("data/llama/tvl/HYPE.parquet")
UNIVERSE = Path("data/universe")
BASKET = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
OPENED = Path("reports/hl_inflow_holdouts_opened.txt")
DEV = ("2023-09-01", "2025-06-30")
HOLD = ("2025-07-01", "2026-10-31")
COST = 7e-4
TARGET_VOL = 0.10
CONTROL_SEEDS = 20


def signal(tvl: pd.Series, lag: int = 1) -> pd.Series:
    """+1 / -1 from the 7-day log change's z over 90 days, known `lag` days late; NaN before there is history."""
    t = tvl.astype(float).where(lambda x: x > 0)
    t.index = pd.to_datetime(t.index).normalize()
    t = t[~t.index.duplicated(keep="last")].asfreq("D").ffill(limit=3)
    ch = np.log(t).diff(7)
    z = (ch - ch.rolling(90, min_periods=60).mean()) / ch.rolling(90, min_periods=60).std()
    return np.sign(z).shift(lag)


def vol_target(r: pd.Series, target: float = TARGET_VOL) -> pd.Series:
    rv = r.rolling(90, min_periods=30).std().shift(1) * math.sqrt(365)
    return r * (target / rv).clip(upper=25.0).fillna(1.0)


def basket_returns(universe: Path = UNIVERSE) -> pd.Series:
    rs = []
    for s in BASKET:
        d = pd.read_parquet(Path(universe) / f"{s}.parquet")
        rs.append(d["close"].pct_change(fill_method=None) - d["funding"].fillna(0.0))     # a long pays funding
    return pd.concat(rs, axis=1).mean(axis=1)


def majors(on: pd.Series, r: pd.Series, cost_mult: float = 1.0) -> pd.Series:
    pos = on.reindex(r.index).fillna(0.0).clip(lower=0.0)          # long or flat
    raw = pos.shift(1).fillna(0.0) * r - pos.diff().abs().fillna(0.0) * COST * cost_mult
    return vol_target(raw)


def carry_overlay(sig: pd.Series, carry: pd.Series) -> pd.Series:
    m = (1.0 + 0.5 * sig.reindex(carry.index)).fillna(1.0)          # 1.5x after a positive signal, 0.5x after a negative one
    return (m.shift(1).fillna(1.0) - 1.0) * carry


def sharpe(r: pd.Series) -> float:
    r = r.dropna()
    return float(r.mean() / r.std() * math.sqrt(365)) if len(r) > 2 and r.std() > 0 else 0.0


def random_timing(sig: pd.Series, rng: np.random.Generator) -> pd.Series:
    s = sig.dropna()
    return pd.Series(rng.permutation(s.to_numpy()), index=s.index).reindex(sig.index)


def judge(reading: str, dates, tvl: pd.Series, r_basket: Optional[pd.Series] = None, carry: Optional[pd.Series] = None,
          seeds: int = CONTROL_SEEDS) -> dict:
    a, b = dates
    sig, late_sig = signal(tvl), signal(tvl, lag=2)
    if reading == "inflow_majors":
        f = lambda s, cm=1.0: majors(s, r_basket, cm)[a:b]
        always = sharpe(majors(pd.Series(1.0, index=r_basket.index), r_basket)[a:b])
    else:
        f = lambda s, cm=1.0: carry_overlay(s, carry)[a:b]
        always = 0.0                                                # the overlay of always 1x is nothing
    base = f(sig)
    rng = np.random.default_rng(269_000)
    ctrl = np.array([sharpe(f(random_timing(sig, rng))) for _ in range(seeds)])
    sr, late, dbl = sharpe(base), sharpe(f(late_sig)), sharpe(f(sig, 2.0))
    bar = float(ctrl.mean() + 2 * ctrl.std())
    ok = bool(sr > 0.75 and late > 0 and dbl > 0 and sr > bar and sr > always)
    on = sig.reindex(base.index)
    return {"reading": reading, "dates": [a, b], "days": int(base.notna().sum()), "share_on": float((on > 0).mean()), "sharpe": sr,
            "late": late, "double": dbl, "always_on": always, "control_mean": float(ctrl.mean()), "control_sd": float(ctrl.std()), "bar": bar,
            "by_year": {int(y): round(sharpe(g), 2) for y, g in base.groupby(base.index.year)}, "passes": ok}


def show(r: dict) -> None:
    print(f"{r['reading']} {r['dates'][0]} to {r['dates'][1]}: Sharpe {r['sharpe']:.2f}, by year {r['by_year']}, signal on {r['share_on']:.0%} of days")
    print(f"  a day later {r['late']:.2f}, double cost {r['double']:.2f}, always on {r['always_on']:.2f}; random timing mean {r['control_mean']:.2f}, "
          f"sd {r['control_sd']:.2f}, bar {r['bar']:.2f}; {'PASSES development' if r['passes'] else 'fails'}")


def run(open_holdout: Optional[str] = None) -> dict:
    tvl = pd.read_parquet(TVL)["tvl"]
    tvl = tvl.iloc[:-1]                                             # the last day is partial
    rb = basket_returns()
    from .hl_search3 import binance_carry_record
    carry = binance_carry_record(end=HOLD[1])[0]
    out = {r: judge(r, DEV, tvl, rb, carry) for r in READINGS}
    for r in out.values():
        show(r)
    if open_holdout:
        if not out.get(open_holdout, {}).get("passes"):
            raise SystemExit(f"{open_holdout} did not pass development, so its holdout stays locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        if OPENED.exists() and open_holdout in OPENED.read_text(encoding="utf-8").split():
            print("note: opened before, so this repeats the same numbers and is not new evidence")
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write(open_holdout + "\n")
        out["holdout"] = judge(open_holdout, HOLD, tvl, rb, carry)
        show(out["holdout"])
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout")
    a = ap.parse_args()
    run(a.open_holdout)

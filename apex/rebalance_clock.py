"""rebalance_clock: cluster 241's hour-of-day drift used only to time orders the stack sends anyway. Rules: docs/pending/rebalance_clock.md.

python -m apex.rebalance_clock run                  development: learn on build (2024-25), score test (2020-23)
python -m apex.rebalance_clock run --open-holdout   the locked 2026 period, once, and only if development passed

Why a timer and not a trade. hour_season (241) found a late-US drift of 4 to 8 bp on BTC and ETH, under one round trip of 9 bp, so it fails as
a trade. An order the stack sends anyway pays its round trip whether it goes now or three hours later, so a drift too small to trade may still
be worth waiting for: a buy sent at the hour the learned drift says is cheapest inside the six hours after the decision, a sell at the dearest.
Section 44's minute model does the same over 15 minutes with a fitted model; this is a calendar rule over hours, learned once, never refitted.

Which orders. stack_max has no record before 2023, so its own turnover cannot be replayed on 2020-23. Its bayes_band sleeve (cluster 234,
apex/fund/estate_shadow.bayes_band_extras) is the one stack_max sleeve whose rule runs on exactly these 1-hour files: bayes_band_audit.weights,
the mean of the 30/60/120 lengths, read once a day at the stack's 00:00 UTC decision. Each coin's daily change of that weight is one order.

What is measured. Implementation shortfall against sending at the decision hour: side x (open k hours later / open at the decision - 1), plus
the funding the order's position would have paid or received during the k hours it waited (hour_season.bar_funding, so 4-hour and 1-hour
coins settle at their own hours: the 2026-11-20 funding fix). Both the rule and the send-now baseline pay hour_season's 4.5 bp a side; the
saving is in bp per dollar traded. The learned hours are hour_season.learn's own per-hour means on build: BTC and ETH their own books, every
other coin the basket's, as cluster 241 learned and traded only those three books.

Nothing here sends an order, reads a key or writes anything a book reads. It writes reports/rebalance_clock_<time>.json only.
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import bayes_band_audit as ba
from . import hour_season as hs
from . import strat_lab as sl

NAME = "rebalance_clock"
DECISION_HOUR = 0                          # the stack's daily sleeves decide on the 00:00 UTC close
WINDOW_H = 6                               # offsets 0 (send now) to 5 hours after the decision
SIDE_BP = hs.SIDE_BP                       # 4.5 bp a side, charged to the rule and to the baseline alike
CONTROL_DRAWS = 200
SEED = 6241
MIN_SAVING_BP = 1.0
T_MIN = 3.0
OPENED = Path("reports/rebalance_clock_holdouts_opened.txt")
REPORTS = Path("reports")
HOUR = hs.HOUR

WeightsFn = Callable[[pd.DataFrame, int], Tuple[pd.DataFrame, pd.Series]]


# ------------------------------------------------------------------------------------------------ the clock
def learned_drift(build: Dict[str, pd.DataFrame]) -> Dict[str, np.ndarray]:
    """Per book, the 24 mean hourly returns hour_season.learn finds on build. Returns only, so the funding fix cannot move them."""
    out = {}
    for book in hs.BOOKS:
        if book != "basket" and book not in build:
            continue
        out[book] = hs.learn(build, book)["stats"]["mean"].reindex(range(24)).fillna(0.0).to_numpy(float)
    return out


def book_of(coin: str, drift: Dict[str, np.ndarray]) -> str:
    return coin if coin != "basket" and coin in drift else "basket"


def drift_ahead(mu: np.ndarray, hour: int = DECISION_HOUR, window: int = WINDOW_H) -> np.ndarray:
    """The learned move from the decision hour's open to the open k hours later, k = 0 .. window - 1."""
    return np.r_[0.0, np.cumsum([mu[(hour + j) % 24] for j in range(window - 1)])]


def offsets(mu: np.ndarray) -> Tuple[int, int]:
    """(buy offset, sell offset): a buy waits for the lowest learned drift ahead, a sell for the highest. Ties go to the earliest hour."""
    a = drift_ahead(mu)
    return int(np.argmin(a)), int(np.argmax(a))


# ------------------------------------------------------------------------------------------------ the orders
def _bayes_band(raw: pd.DataFrame, n: int) -> Tuple[pd.DataFrame, pd.Series]:
    return ba.weights(raw, n, {})


def daily_targets(raw: pd.DataFrame, weights_fn: Optional[WeightsFn] = None) -> pd.Series:
    """bayes_band's weight decided at each 00:00 UTC close (the 4-hour bar that closes then), mean of the 30/60/120 lengths. A 4-hour bar is
    stamped with its open, so the weight at stamp s is known at s + 4 h."""
    fn = weights_fn or _bayes_band
    parts = []
    for n in ba.LENGTHS:
        _, w = fn(raw, n)
        s = pd.Series(w.to_numpy(float), index=w.index + pd.Timedelta(hours=4))
        parts.append(s[s.index.hour == DECISION_HOUR])
    t = pd.concat(parts, axis=1).mean(axis=1).sort_index()
    return t.asfreq("D").ffill().fillna(0.0) if len(t) else t


def orders(target: pd.Series) -> pd.Series:
    """Each day's net order in that coin, as a share of the coin's slot: the change of the daily target."""
    return target.diff().fillna(target)


@dataclass
class Book:
    """One period's orders, with the price move and the waited funding of each offset, so 200 controls run cheaply."""
    day: pd.DatetimeIndex
    coin: np.ndarray
    size: np.ndarray            # dollars traded, |order|
    side: np.ndarray            # +1 buy, -1 sell
    move: np.ndarray            # (n, WINDOW_H): side x (open at offset k / open at the decision - 1)
    fund: np.ndarray            # (n, WINDOW_H): side x the funding of the k bars waited (what the order's position would have paid)
    known: np.ndarray           # (n, WINDOW_H): every settlement waited over has a known rate
    dropped: int                # orders whose window is missing a bar: out of the rule and the control alike


def prepare(data: Dict[str, pd.DataFrame], rates: Dict[str, pd.Series], start: Optional[pd.Timestamp] = None, end: Optional[pd.Timestamp] = None,
            weights_fn: Optional[WeightsFn] = None) -> Book:
    days, coins, size, side, move, fund, known = [], [], [], [], [], [], []
    dropped = 0
    for c in sorted(data):
        raw = data[c]
        o = orders(daily_targets(raw, weights_fn))
        o = o[o != 0]
        if start is not None:
            o = o[o.index >= pd.Timestamp(start)]
        if end is not None:
            o = o[o.index < pd.Timestamp(end)]
        if not len(o):
            continue
        opens = raw["open"].astype(float)
        F = hs.bar_funding(c, raw.index, rates.get(c))
        for d, x in o.items():
            at = [d + k * HOUR for k in range(WINDOW_H)]
            px = opens.reindex(at).to_numpy(float)
            if np.isnan(px).any():
                dropped += 1
                continue
            f = F.reindex(at[:-1]).to_numpy(float)
            sd = 1.0 if x > 0 else -1.0
            days.append(d)
            coins.append(c)
            size.append(abs(float(x)))
            side.append(sd)
            move.append(sd * (px / px[0] - 1.0))
            fund.append(sd * np.r_[0.0, np.cumsum(np.nan_to_num(f))])
            known.append(np.r_[True, np.cumsum(np.isnan(f)) == 0])
    w = WINDOW_H
    return Book(pd.DatetimeIndex(days), np.array(coins, dtype=object), np.array(size, float), np.array(side, float),
                np.array(move, float).reshape(-1, w), np.array(fund, float).reshape(-1, w), np.array(known, bool).reshape(-1, w), dropped)


def rule_offsets(book: Book, drift: Dict[str, np.ndarray]) -> np.ndarray:
    """The registered rule: each order's offset from its coin's learned hours and its side alone."""
    pick = {b: offsets(mu) for b, mu in drift.items()}
    out = np.zeros(len(book.size), dtype=int)
    for i, (c, s) in enumerate(zip(book.coin, book.side)):
        buy, sell = pick[book_of(c, drift)]
        out[i] = buy if s > 0 else sell
    return out


def shortfall_bp(book: Book, k: np.ndarray) -> np.ndarray:
    """Each order's cost against its decision-hour open, in bp of its dollars: the price paid by waiting, less the funding the position did
    not pay while it waited, plus the side's fee and spread. Offset 0 is the send-now baseline, which pays the side alone."""
    i = np.arange(len(k))
    return (book.move[i, k] - book.fund[i, k]) * 1e4 + SIDE_BP


def saving(book: Book, k: np.ndarray) -> dict:
    """Saving against sending at the decision hour, in bp per dollar traded: overall, by day, and its t over days."""
    if not len(book.size):
        return {"orders": 0, "saving_bp": 0.0, "t": 0.0, "days": 0}
    base = shortfall_bp(book, np.zeros(len(k), dtype=int))
    rule = shortfall_bp(book, k)
    s = base - rule
    dollars = pd.Series(book.size, index=book.day)
    daily = (pd.Series(s * book.size, index=book.day).groupby(level=0).sum() / dollars.groupby(level=0).sum())
    t = float(daily.mean() / (daily.std(ddof=1) / math.sqrt(len(daily)))) if len(daily) > 2 and daily.std(ddof=1) > 0 else 0.0
    waited = k > 0
    return {"orders": int(len(k)), "days": int(len(daily)), "saving_bp": float((s * book.size).sum() / book.size.sum()), "t": t,
            "rule_shortfall_bp": float((rule * book.size).sum() / book.size.sum()), "base_shortfall_bp": float((base * book.size).sum() / book.size.sum()),
            "share_waited": float(waited.mean()), "funding_known": float(book.known[np.arange(len(k)), k][waited].mean()) if waited.any() else None,
            "by_year": {int(y): round(float(v.mean()), 3) for y, v in daily.groupby(daily.index.year)}}


def controls(book: Book, draws: int = CONTROL_DRAWS, seed: int = SEED) -> np.ndarray:
    """A random hour in the same window for every order, through the same costs and funding."""
    rng = np.random.default_rng(seed)
    return np.array([saving(book, rng.integers(0, WINDOW_H, len(book.size)))["saving_bp"] for _ in range(draws)])


def passes_dev(m: dict, control_p95: float) -> bool:
    return m["saving_bp"] >= MIN_SAVING_BP and m["t"] >= T_MIN and m["saving_bp"] > control_p95


def survives(m: dict) -> bool:
    return m["orders"] > 0 and m["saving_bp"] > 0


def measure(book: Book, drift: Dict[str, np.ndarray], draws: int = CONTROL_DRAWS) -> dict:
    m = saving(book, rule_offsets(book, drift))
    c = controls(book, draws)
    p95 = float(np.percentile(c, 95)) if len(c) else 0.0
    return {**m, "dropped_orders": book.dropped, "control_mean_bp": float(c.mean()) if len(c) else 0.0, "control_p95_bp": p95}


# ------------------------------------------------------------------------------------------------ the run
def load_all() -> Tuple[dict, dict, Tuple[dict, Optional[pd.Timestamp]], Dict[str, pd.Series]]:
    build = sl.load(hs.BUILD)
    test, _ = sl.load_scored(hs.TEST)
    y26 = sl.load_scored(hs.Y2026)
    rates = hs.rates_for(set(build) | set(test) | set(y26[0]))
    return build, test, y26, rates


def _note_opened(name: str = NAME, path: Optional[Path] = None) -> None:
    path = Path(path) if path is not None else OPENED
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and name in path.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence", flush=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: bool = False, loader: Optional[Callable] = None, weights_fn: Optional[WeightsFn] = None, draws: int = CONTROL_DRAWS,
        opened: Optional[Path] = None) -> dict:
    build, test, (y26, y26_start), rates = (loader or load_all)()
    drift = learned_drift(build)
    out: dict = {"study": NAME, "registered": "docs/pending/rebalance_clock.md (2026-11-20, before any run)", "decision_hour_utc": DECISION_HOUR,
                 "window_h": WINDOW_H, "side_bp": SIDE_BP, "control_draws": draws,
                 "hours": {b: {"buy_offset": offsets(mu)[0], "sell_offset": offsets(mu)[1], "drift_ahead_bp": [round(float(x) * 1e4, 2) for x in drift_ahead(mu)]}
                           for b, mu in drift.items()}}
    dev = measure(prepare(test, rates, weights_fn=weights_fn), drift, draws)
    ok = passes_dev(dev, dev["control_p95_bp"])
    out["development"] = {**dev, "passes": ok, "bar": f"saving >= {MIN_SAVING_BP} bp a dollar, t >= {T_MIN}, above the random-hour control's p95"}
    print(f"{NAME} test 2020-23: saving {dev['saving_bp']:+.2f} bp a dollar, t {dev['t']:.2f}, {dev['orders']} orders on {dev['days']} days, "
          f"random hour mean {dev['control_mean_bp']:+.2f} p95 {dev['control_p95_bp']:+.2f}. {'PASSES development' if ok else 'fails development: 2026 stays locked'}", flush=True)
    out["holdout"] = None
    if open_holdout and not ok:
        out["holdout"] = {"refused": "development did not pass, so 2026 stays locked"}
        print("the holdout is opened only after a development pass, so it stays locked", flush=True)
    elif open_holdout:
        _note_opened(path=opened)
        h = measure(prepare(y26, rates, start=y26_start, weights_fn=weights_fn), drift, draws)
        hok = survives(h)
        out["holdout"] = {**h, "passes": hok, "bar": "saving above 0 bp a dollar"}
        print(f"{NAME} 2026 HOLDOUT: saving {h['saving_bp']:+.2f} bp a dollar, t {h['t']:.2f}, {h['orders']} orders. "
              f"{'SURVIVES: a paper runner beside the live one may be registered' if hok else 'fails its holdout'}", flush=True)
    out["verdict"] = "PASS" if ok and out["holdout"] and out["holdout"].get("passes") else ("PASSES DEVELOPMENT" if ok else "FAIL")
    return out


def write_report(out: dict, root: Optional[Path] = None, now: Optional[pd.Timestamp] = None) -> Path:
    root = Path(root) if root is not None else REPORTS
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    root.mkdir(parents=True, exist_ok=True)
    p = root / f"{out['study']}_{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    p.write_text(json.dumps(out, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, default=None, choices=[NAME],
                    help="the research queue passes its reading name after it: 'rebalance_clock holdout rebalance_clock'")
    a = ap.parse_args(argv)
    out = run(open_holdout=bool(a.open_holdout))
    print(f"report: {write_report(out)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

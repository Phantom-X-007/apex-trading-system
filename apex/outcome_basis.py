"""`outcome_basis`: an outcome market's price against the perp of the same underlying, the gap traded with the outcome and hedged with that
perp, on recorded data only (docs/pending/outcome_basis.md, registered 2026-11-20 before any of it was run).

Why: cluster 127 (`outcome_fair`, HL_EDGE section 17) already buys the side a lognormal model says is cheap by 5 cents or more and holds
it to expiry unhedged, so its result is mostly the direction of the perp over the hold. A binary on a perp can be hedged with that perp on
the same venue (section 17 says so), and a delta hedge takes most of that direction out: what is left is the gap between the price paid and
the model's chance, less what the hedge costs. This is that hedged form, read from what hl_outcomes has recorded since 2026-11-07. It reads
nothing from any venue, places no order and writes only reports/outcome_basis*.

    python -m apex.outcome_basis run                  counts, then development once enough has settled (freezes the split)
    python -m apex.outcome_basis run --open-holdout   the locked last third, once, after development passed and all of it settled
                                                      (the research queue writes "--open-holdout outcome_basis", the same)

RULE (fixed before any run; every number is a named constant below):
  signal     cluster 127's own: hl_outcomes.candidates at each recorded snapshot (binary price contracts, 2 to 168 h to expiry, spread 8
             cents or under, $100 or more at the touch, fair value 5 cents or more beyond the price), first time an outcome qualifies only.
             Volatility is the recorded perp price's own hourly variance over the 45 days before (at least 72 hourly returns), shut and
             open sessions apart as hl_outcomes.bucket_variance does, from hours closed by the snapshot. Recorded, not the venue's candles.
  outcome    $100 of the cheap side: Yes at the ask, No at one less the bid (hl_outcomes.touch's one-book model). Fee per share
             outcome_taker.FEE (zero while the venue charges none). Paid 1 a share if the books read it settled for that side
             (hl_outcomes.SETTLED_HIGH / SETTLED_LOW, gone for an hour as outcome_taker requires); not settled -> not scored.
  hedge      the binary's delta under the same model, in perp dollars: -shares x delta x S for Yes, + for No, capped at 50 x the stake.
             Set at entry, then re-set at the first snapshot at or after each whole UTC hour (no more than 15 minutes after it) until an
             hour before expiry; a change under 10 % of the stake is not traded. Closed at the last recorded perp price at or before
             expiry (within 20 minutes), else the first after it (within 20 minutes); with neither the position is not scored.
  perp cost  per side venue_profiles' Hyperliquid taker (4.5 bp) for crypto perps, hl_xyz's standard builder rate (9 bp: growth mode's
             history is not recorded, so its tenth is not assumed) for builder markets, plus 2 bp slippage. Funding on the hedge is not
             recorded in the snapshots, so |hedge| pays the venue's floor rate (0.00125 % an hour) as a cost whichever side it is on.
  net        (payoff x shares - stake + hedge P&L - perp costs - funding) / stake, per position.
  control    random entry times: for each scored position, 20 draws (seeded by SHA-256 of outcome and draw) of a snapshot of the same
             outcome that passes every filter but the 5-cent gap, the same side at that snapshot's price, hedged and closed the same way.
  dates      the recorded span at the first run that has enough development: first two thirds development, last third locked. Frozen
             in reports/outcome_basis_split.json and never moved; snapshots after its end are not part of this study.
  bar        development: at least 60 settled positions over 15 (perp, expiry) groups; mean net > 0 with t >= 2, t over group means
             (strikes on one perp and expiry are one bet); the mean of (net less its control) > 0 with t >= 2 the same way; mean net
             above 0 at double cost (perp costs twice and the outcome bought half a spread worse). Holdout opened once, judged the same way.
  reported   not judged: the unhedged return of the same positions (cluster 127 is the judge of that form), by perp, by hours to expiry.
One cluster.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import hl_outcomes as ho
from . import outcome_taker as ot

NAME = "outcome_basis"
ROOT = ho.ROOT
REPORT = Path("reports/outcome_basis.json")
SPLIT_FILE = Path("reports/outcome_basis_split.json")
OPENED = Path("reports/outcome_basis_holdout_opened.txt")

STAKE = 100.0
OUTCOME_FEE = ot.FEE                         # per share; zero on the venue "during initial testing"
SLIP_BP = 2.0
BUILDER_TAKER_BP = 9.0                       # hl_xyz.STANDARD_TAKER_BP, named here so this module does not pull in hl_xyz's readers
HEDGE_CAP = 50.0                             # hedge notional at most this times the stake: a 24-hour binary near its strike needs about
                                             # 30 to 40 times its stake in perp (2.5 % daily volatility), and the delta has no bound at the strike
MIN_REHEDGE = 0.10                           # a hedge change under this share of the stake is not traded
REHEDGE_STOP = pd.Timedelta(hours=1)         # the last hour is held as set: the delta there is the pin, not a hedge
REHEDGE_WITHIN = pd.Timedelta(minutes=15)
CLOSE_WITHIN = pd.Timedelta(minutes=20)      # snapshots are 10 minutes apart; one missed snapshot is allowed
FUNDING_COST_H = 0.0000125                   # Hyperliquid's floor per hour, charged on |hedge| either side
VAR_DAYS = ho.VOL_DAYS
MIN_VAR_RETURNS = 72
SETTLED_FOR = ot.SETTLED_FOR
CONTROL_DRAWS = 20
MIN_DEV_POSITIONS, MIN_DEV_GROUPS = 60, 15
T_BAR = 2.0
DEV_SHARE = 2.0 / 3.0
_COLS = ["ts", "outcome", "name", "bid", "ask", "bid_usd", "ask_usd", "perp", "K", "expiry", "px"]


# ------------------------------------------------------------------------------------------------ recorded data
def load(root: Path = ROOT) -> pd.DataFrame:
    """Every recorded snapshot row of every day file, with the columns this study reads. A file written before a column existed gives NaN."""
    fs = sorted(Path(root).glob("2*.parquet"))
    if not fs:
        return pd.DataFrame(columns=_COLS)
    parts = []
    for f in fs:
        d = pd.read_parquet(f)
        parts.append(d.reindex(columns=_COLS))
    d = pd.concat(parts, ignore_index=True)
    d["ts"] = pd.to_datetime(d["ts"])
    d["expiry"] = pd.to_datetime(d["expiry"])
    return d.sort_values(["ts", "outcome"]).reset_index(drop=True)


def perp_prices(snaps: pd.DataFrame) -> Dict[str, pd.Series]:
    """Each perp's recorded price at each snapshot: every row of one snapshot carries the same price for its perp, so the first is kept."""
    d = snaps[snaps["perp"].notna() & snaps["px"].notna()]
    out = {}
    for p, g in d.groupby("perp"):
        s = g.drop_duplicates("ts").set_index("ts")["px"].astype(float).sort_index()
        out[str(p)] = s[s > 0]
    return out


def hourly(px: pd.Series) -> pd.Series:
    """Last recorded price in each UTC hour, on a regular grid, so a return across a gap in the record is NaN and is not used."""
    return px.resample("h").last()


def variance_at(hours: pd.Series, now: pd.Timestamp) -> Optional[Tuple[float, float]]:
    """(shut, open) hourly variance from bars closed by `now`, over the VAR_DAYS before it. None with fewer than MIN_VAR_RETURNS returns."""
    h = hours[(hours.index + pd.Timedelta(hours=1) <= now) & (hours.index >= now - pd.Timedelta(days=VAR_DAYS))]
    if np.log(h).diff().notna().sum() < MIN_VAR_RETURNS:
        return None
    v = ho.bucket_variance(h)
    return v if all(np.isfinite(v)) else None


class Vars:
    """variance_at, cached per perp and hour: every snapshot inside one hour sees the same closed bars."""

    def __init__(self, prices: Dict[str, pd.Series]):
        self.hours = {p: hourly(s) for p, s in prices.items()}
        self.cache: Dict[Tuple[str, pd.Timestamp], Optional[Tuple[float, float]]] = {}

    def at(self, perp: str, now: pd.Timestamp) -> Optional[Tuple[float, float]]:
        key = (perp, now.floor("h"))
        if key not in self.cache:
            h = self.hours.get(perp)
            self.cache[key] = variance_at(h, now) if h is not None else None
        return self.cache[key]


def settled(snaps: pd.DataFrame, settled_for: pd.Timedelta = SETTLED_FOR) -> Dict[int, float]:
    """outcome -> 1.0 (Yes) or 0.0 (No), as hl_outcomes.results reads the books, with outcome_taker's guard: gone for an hour or more."""
    if not len(snaps):
        return {}
    latest = snaps["ts"].max()
    last = snaps.sort_values("ts").groupby("outcome").tail(1)
    last = last[last["ts"] <= latest - settled_for]
    mid = (last["bid"] + last["ask"]) / 2
    pay = np.where(mid >= ho.SETTLED_HIGH, 1.0, np.where(mid <= ho.SETTLED_LOW, 0.0, np.nan))
    return {int(o): float(p) for o, p in zip(last["outcome"], pay) if p == p}


# ------------------------------------------------------------------------------------------------ the model
def delta(px: float, K: float, var: float) -> float:
    """d fair_yes / d S for hl_outcomes.fair_yes (no drift): phi(d2) / (S sd). Zero with no variance left."""
    if var <= 0 or px <= 0 or K <= 0:
        return 0.0
    sd = math.sqrt(var)
    d2 = math.log(px / K) / sd - sd / 2
    return math.exp(-d2 * d2 / 2) / math.sqrt(2 * math.pi) / (px * sd)


def perp_cost_bp(perp: str) -> float:
    from .venue_profiles import profile
    return (BUILDER_TAKER_BP if ":" in str(perp) else profile("hyperliquid").taker_bp) + SLIP_BP


def _price(px: pd.Series, t: pd.Timestamp, within: pd.Timedelta, before: bool) -> Optional[Tuple[pd.Timestamp, float]]:
    idx = px.index
    if before:
        i = idx.searchsorted(t, side="right") - 1
        if i >= 0 and t - idx[i] <= within:
            return idx[i], float(px.iat[i])
        return None
    i = idx.searchsorted(t, side="left")
    if i < len(idx) and idx[i] - t <= within:
        return idx[i], float(px.iat[i])
    return None


def close_price(px: pd.Series, expiry: pd.Timestamp) -> Optional[Tuple[pd.Timestamp, float]]:
    return _price(px, expiry, CLOSE_WITHIN, True) or _price(px, expiry, CLOSE_WITHIN, False)


def hedge_points(px: pd.Series, t0: pd.Timestamp, expiry: pd.Timestamp) -> List[Tuple[pd.Timestamp, float]]:
    """Entry, then the first snapshot at or after each whole hour after it, until an hour before expiry. An hour with no snapshot is skipped."""
    out: List[Tuple[pd.Timestamp, float]] = []
    h = t0.floor("h") + pd.Timedelta(hours=1)
    while h <= expiry - REHEDGE_STOP:
        hit = _price(px, h, REHEDGE_WITHIN, False)
        if hit and hit[0] > t0 and hit[0] <= expiry - REHEDGE_STOP and (not out or hit[0] > out[-1][0]):
            out.append(hit)
        h += pd.Timedelta(hours=1)
    return out


def simulate(side: str, price: float, K: float, expiry: pd.Timestamp, t0: pd.Timestamp, S0: float, var: Tuple[float, float],
             px: pd.Series, payoff: float, cost_mult: float = 1.0, worse: float = 0.0, perp: str = "") -> Optional[dict]:
    """One hedged position, $STAKE. `worse` raises the outcome's price (the double-cost stress). None when the hedge has no closing price."""
    shut, open_ = var
    sign = 1.0 if side == "yes" else -1.0
    p = min(price + worse, 0.999)
    shares = STAKE / (p + OUTCOME_FEE)
    bp = perp_cost_bp(perp) * 1e-4 * cost_mult
    end = close_price(px, expiry)
    if end is None:
        return None
    H = pnl = cost = fund = 0.0
    t_prev, S_prev = t0, S0
    trades = 0
    for t, S in [(t0, S0)] + hedge_points(px, t0, expiry):
        if t > t0:
            pnl += H * (S / S_prev - 1.0)
            fund += abs(H) * FUNDING_COST_H * (t - t_prev) / pd.Timedelta(hours=1)
        rem = ho.expected_variance(t, expiry, shut, open_)
        target = float(np.clip(-sign * shares * delta(S, K, rem) * S, -HEDGE_CAP * STAKE, HEDGE_CAP * STAKE))
        if abs(target - H) >= MIN_REHEDGE * STAKE:
            cost += abs(target - H) * bp
            H = target
            trades += 1
        t_prev, S_prev = t, S
    tc, Sc = end
    if tc > t_prev:
        pnl += H * (Sc / S_prev - 1.0)
        fund += abs(H) * FUNDING_COST_H * (tc - t_prev) / pd.Timedelta(hours=1)
    cost += abs(H) * bp
    won = payoff if side == "yes" else 1.0 - payoff
    outcome = won * shares - STAKE
    return {"net": (outcome + pnl - cost - fund) / STAKE, "unhedged": outcome / STAKE, "hedge_pnl": pnl / STAKE,
            "perp_cost": cost / STAKE, "funding": fund / STAKE, "hedge_trades": trades}


# ------------------------------------------------------------------------------------------------ entries and controls
def _book_ok(snaps: pd.DataFrame) -> pd.DataFrame:
    """Every filter of hl_outcomes.candidates but the gap and the side's touch: a real two-sided price contract, 2 h to a week out."""
    d = snaps[snaps["perp"].notna() & snaps["px"].notna() & snaps["bid"].notna() & snaps["ask"].notna() & snaps["K"].notna()]
    T = (d["expiry"] - d["ts"]) / pd.Timedelta(hours=1)
    return d[(d["ask"] - d["bid"] <= ho.MAX_SPREAD) & (T >= ho.MIN_T_H) & (T <= ho.MAX_T_H)]


def entries(snaps: pd.DataFrame, vars_: Vars) -> pd.DataFrame:
    """Cluster 127's signal at each recorded snapshot, first qualification per outcome only."""
    d = _book_ok(snaps)
    rows, seen = [], set()
    for ts, g in d.groupby("ts", sort=True):
        g = g[~g["outcome"].isin(seen)]
        if not len(g):
            continue
        v = {p: x for p in g["perp"].unique() if (x := vars_.at(str(p), ts)) is not None}
        c = ho.candidates(g, ts, v)
        if not len(c):
            continue
        c = c.drop_duplicates("outcome")
        spread = g.drop_duplicates("outcome").set_index("outcome")["ask"] - g.drop_duplicates("outcome").set_index("outcome")["bid"]
        c = c.assign(spread=c["outcome"].map(spread))
        seen.update(int(o) for o in c["outcome"])
        rows.append(c)
    if not rows:
        return pd.DataFrame(columns=["outcome", "perp", "K", "expiry", "side", "cost", "fair", "px", "ts", "spread"])
    return pd.concat(rows, ignore_index=True)


def control_draws(outcome: int, n: int = CONTROL_DRAWS) -> List[int]:
    """Seeds for the random entry times, one per draw, from the outcome id: the same draws on every run."""
    return [int.from_bytes(hashlib.sha256(f"{NAME}:{outcome}:{k}".encode()).digest()[:8], "big") for k in range(n)]


def control_rows(snaps_ok: pd.DataFrame, outcome: int, side: str, vars_: Vars) -> pd.DataFrame:
    """Snapshots of the outcome that pass the filters, the side's touch included, with a variance: where a random entry may fall."""
    g = snaps_ok[snaps_ok["outcome"] == outcome]
    g = g[(g["ask_usd"] >= ho.MIN_TOUCH_USD)] if side == "yes" else g[(g["bid_usd"] >= ho.MIN_TOUCH_USD)]
    keep = [i for i, r in g.iterrows() if vars_.at(str(r["perp"]), r["ts"]) is not None]
    return g.loc[keep].drop_duplicates("ts").sort_values("ts")


def score(snaps: pd.DataFrame, a: pd.Timestamp, b: pd.Timestamp, prices: Optional[Dict[str, pd.Series]] = None,
          vars_: Optional[Vars] = None, controls: bool = True) -> pd.DataFrame:
    """Every position entered in [a, b) that has settled and has a hedge close: its net, unhedged return, double-cost net and control."""
    prices = prices if prices is not None else perp_prices(snaps)
    vars_ = vars_ or Vars(prices)
    pay = settled(snaps)
    e = entries(snaps[snaps["ts"] < b], vars_)
    e = e[(e["ts"] >= a) & (e["ts"] < b)]
    ok = _book_ok(snaps[snaps["ts"] < b]) if controls else None      # a random entry never falls past the window being judged
    out = []
    for r in e.itertuples(index=False):
        o = int(r.outcome)
        if o not in pay:
            continue
        px = prices.get(str(r.perp))
        var = vars_.at(str(r.perp), r.ts)
        if px is None or var is None:
            continue
        base = simulate(r.side, float(r.cost), float(r.K), r.expiry, r.ts, float(r.px), var, px, pay[o], perp=str(r.perp))
        if base is None:
            continue
        dbl = simulate(r.side, float(r.cost), float(r.K), r.expiry, r.ts, float(r.px), var, px, pay[o], 2.0, float(r.spread) / 2, str(r.perp))
        row = {"outcome": o, "perp": r.perp, "expiry": r.expiry, "ts": r.ts, "side": r.side, "price": float(r.cost), "fair": float(r.fair),
               "hours": float((r.expiry - r.ts) / pd.Timedelta(hours=1)), **base, "double": dbl["net"] if dbl else np.nan}
        if controls:
            cand = control_rows(ok, o, r.side, vars_)
            vals = []
            if len(cand):
                for seed in control_draws(o):
                    c = cand.iloc[seed % len(cand)]
                    cp = float(c["ask"]) if r.side == "yes" else float(1 - c["bid"])
                    sim = simulate(r.side, cp, float(c["K"]), c["expiry"], c["ts"], float(c["px"]), vars_.at(str(c["perp"]), c["ts"]), px,
                                   pay[o], perp=str(r.perp))
                    if sim is not None:
                        vals.append(sim["net"])
            row["control"] = float(np.mean(vals)) if vals else np.nan
        out.append(row)
    return pd.DataFrame(out)


# ------------------------------------------------------------------------------------------------ judging
def group_t(x: pd.Series, groups: pd.Series) -> Tuple[float, float, int]:
    """Mean over positions; t over (perp, expiry) group means, as strikes on one perp and one expiry are one bet."""
    d = pd.DataFrame({"x": x.to_numpy(), "g": groups.to_numpy()}).dropna()
    if not len(d):
        return float("nan"), 0.0, 0
    m = d.groupby("g")["x"].mean()
    n = len(m)
    sd = float(m.std(ddof=1)) if n > 1 else 0.0
    t = float(m.mean() / (sd / math.sqrt(n))) if n > 1 and sd > 0 else 0.0
    return float(d["x"].mean()), t, n


def judge(s: pd.DataFrame, min_positions: int = MIN_DEV_POSITIONS, min_groups: int = MIN_DEV_GROUPS) -> dict:
    if not len(s):
        return {"positions": 0, "groups": 0, "passes": False, "verdict": "COLLECTING"}
    g = s["perp"].astype(str) + "|" + s["expiry"].astype(str)
    mean, t, n = group_t(s["net"], g)
    dmean, dt, _ = group_t(s["net"] - s["control"], g) if "control" in s else (float("nan"), 0.0, 0)
    dbl = float(s["double"].mean())
    enough = len(s) >= min_positions and n >= min_groups
    ok = bool(enough and mean > 0 and t >= T_BAR and dmean > 0 and dt >= T_BAR and dbl > 0)
    return {"positions": int(len(s)), "groups": n, "mean_net": mean, "t_net": round(t, 2), "control_mean": float(s["control"].mean()) if "control" in s else None,
            "beat_control": dmean, "t_beat": round(dt, 2), "double_cost": dbl, "unhedged_reported": float(s["unhedged"].mean()),
            "hedge_cost": float((s["perp_cost"] + s["funding"]).mean()), "win_rate": float((s["net"] > 0).mean()),
            "by_perp": {str(k): {"n": int(len(v)), "net": round(float(v["net"].mean()), 4)} for k, v in s.groupby("perp")},
            "by_hours": {str(k): round(float(v["net"].mean()), 4) for k, v in s.groupby(pd.cut(s["hours"], [0, 12, 24, 72, 168]), observed=True)},
            "passes": ok, "verdict": ("PASS" if ok else "FAIL") if enough else "COLLECTING"}


def split_of(snaps: pd.DataFrame, path: Path = SPLIT_FILE) -> Tuple[dict, bool]:
    """The frozen split if there is one, else the one today's record gives (two thirds of the span from the first snapshot to the last)."""
    if Path(path).exists():
        return json.loads(Path(path).read_text(encoding="utf-8")), True
    a, z = snaps["ts"].min(), snaps["ts"].max()
    return {"start": str(a), "split": str(a + (z - a) * DEV_SHARE), "end": str(z)}, False


def freeze(sp: dict, path: Path = SPLIT_FILE) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps({**sp, "frozen_at": str(pd.Timestamp.now(tz="UTC").tz_localize(None))}, indent=1), encoding="utf-8")


def run(open_holdout: bool = False, root: Path = ROOT, split_file: Path = SPLIT_FILE, opened: Path = OPENED, report: Path = REPORT) -> dict:
    snaps = load(root)
    if not len(snaps):
        out = {"verdict": "NO DATA", "note": f"no snapshots under {root}"}
        print(json.dumps(out))
        return out
    sp, frozen = split_of(snaps, split_file)
    a, s, z = pd.Timestamp(sp["start"]), pd.Timestamp(sp["split"]), pd.Timestamp(sp["end"])
    prices = perp_prices(snaps)
    vars_ = Vars(prices)
    if not frozen:
        dev_n = score(snaps, a, s, prices, vars_, controls=False)
        g = (dev_n["perp"].astype(str) + "|" + dev_n["expiry"].astype(str)).nunique() if len(dev_n) else 0
        if len(dev_n) < MIN_DEV_POSITIONS or g < MIN_DEV_GROUPS:
            out = {"verdict": "COLLECTING", "split": sp, "dev_positions_settled": int(len(dev_n)), "dev_groups": int(g),
                   "note": "counts only; the split is not frozen until development has enough settled positions"}
            print(json.dumps(out, default=str))
            return out
        freeze(sp, split_file)
    out = {"name": NAME, "split": sp, "development": judge(score(snaps, a, s, prices, vars_))}
    if open_holdout:
        if not out["development"]["passes"]:
            raise SystemExit(f"{NAME} did not pass development, so its holdout stays locked")
        due = z + pd.Timedelta(hours=ho.MAX_T_H) + SETTLED_FOR + pd.Timedelta(hours=1)
        if snaps["ts"].max() < due:
            raise SystemExit(f"the holdout's last positions settle by {due}; the record ends {snaps['ts'].max()}, so it stays locked for now")
        opened = Path(opened)
        if opened.exists() and NAME in opened.read_text(encoding="utf-8").split():
            print(f"note: {NAME}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
        opened.parent.mkdir(parents=True, exist_ok=True)
        with open(opened, "a", encoding="utf-8") as f:
            f.write(NAME + "\n")
        out["holdout"] = judge(score(snaps, s, z + pd.Timedelta(microseconds=1), prices, vars_), min_positions=1, min_groups=2)
    Path(report).parent.mkdir(parents=True, exist_ok=True)
    Path(report).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(json.dumps(out, indent=1, default=str))
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, default=None, help=f"the locked period, once; the research queue passes the name, {NAME}")
    x = ap.parse_args()
    if x.open_holdout not in (None, NAME):
        ap.error(f"the only holdout here is {NAME}")
    run(x.open_holdout is not None)

"""`delist_peers`: when Binance announces a spot delisting, do the delisted coin's sector peers move? An event study on daily perp bars
(docs/pending/rule_events.md, registered 2026-11-20 before any of it was run).

What the request asked for, and what is built. (a) Exchange rule-change events from Binance's notices are already tested and are not
tested again here: monitoring tags and spot delistings on the coin itself are cluster 204 (`warned_short`, HL_EDGE section 30, failed on
its control), cuts in maximum leverage and margin tiers are cluster 207 (`leverage_cut`, section 32, failed on its control, and raises
are not to be tried as a long), and a shortened funding interval is cluster 282 (`cap_switch`, section 111, registered and queued, read
from the funding record itself, which carries the switch at the settlement it happens). (b) is new: no study read what the coins next to a
delisted one do. apex/shocks.py records delisting notices forward with their sector links, and tests nothing.

    python -m apex.rule_events count                  event days by period, no return read (freezes the split on first use)
    python -m apex.rule_events run                    development
    python -m apex.rule_events run --open-holdout     the locked last third, once, after development passed
                                                      (the research queue writes "--open-holdout delist_peers", the same)

RULE (fixed before any run; every number is a named constant below):
  event      a UTC day D on which Binance released a spot delisting notice ("Binance Will Delist X on date", apex.data.notices, kind
             "delist") for a coin with a perp in data/universe.
  peers      for each coin delisted on D, up to 10 coins sharing a CoinGecko sector with it (data/events/sectors.json, today's lists),
             most shared sectors first, then larger 30-day median volume to the day before, then name, as apex/shocks.py orders sector
             links. A peer must be over cluster 204's floor on D ($2M a day 30-day median to the day before, 60 days of prices), must
             not be BTC (the hedge), and must have had no notice of either kind within 14 days either side of D. The day's basket is the
             union over its delisted coins; a day needs 2 peers or more.
  entry      the close of bar D (data/universe's daily bars close at 24:00 UTC, which is after any release that day; asserted). One day
             late is the stress.
  measure    the basket's equal-weight return less BTC's, from the close of D to the close of D + h, h in 1, 3, 7 and 14 days; 7 is
             judged. A peer whose prices stop keeps its last price.
  control    the same basket's coins on random days: 20 days drawn (seeded by the event day) from the same period, 14 days or more away
             from any event day, with 2 or more of the coins over the floor and none with a notice within 14 days; the same measure.
  sign       open: contagion says peers fall, rotation says they rise. The sign of development's mean (event less control) at 7 days
             fixes the trade's side; the holdout must show the same sign. Because the sign is chosen on data, this counts as two trials.
  trade      side x basket-less-BTC return, less side x the basket's funding less BTC's over the hold (data/universe's daily funding,
             a long pays when positive), less 36 bp (both legs in and out: 5 bp taker and 6 bp slippage a side on the peers, 5 and 2 on
             BTC). Double cost is 72 bp.
  dates      event days in order: the first two thirds are development, the last third is locked. The split is the first locked day,
             frozen in reports/rule_events_split.json the first time this is counted or run, and never moved.
  bar        development: 20 event days or more; (event less control) at 7 days with |t| >= 2 over event days; the trade's mean above 0 with
             t >= 2, above 0 one day late and at double cost. Holdout, opened once: the same side, (event less control) x side above 0
             with t >= 2, the trade above 0 with t >= 2, late and double cost above 0.
One cluster, two trials.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

NAME = "delist_peers"
NOTICES = Path("data/notices/notices.parquet")
SECTORS = Path("data/events/sectors.json")
SPLIT_FILE = Path("reports/rule_events_split.json")
OPENED = Path("reports/rule_events_holdout_opened.txt")
REPORT = Path("reports/rule_events.json")
BTC = "BTCUSDT"
PEERS_MAX, MIN_PEERS = 10, 2
QUIET_DAYS = 14
HORIZONS, JUDGED = (1, 3, 7, 14), 7
FLOOR, MIN_AGE = 2e6, 60                     # cluster 204's, hl_notice.FLOOR and MIN_AGE
PEER_SIDE_BP, BTC_SIDE_BP = 5.0 + 6.0, 5.0 + 2.0
COST_RT = 2 * (PEER_SIDE_BP + BTC_SIDE_BP) * 1e-4
CONTROL_DRAWS = 20
MIN_EVENTS, T_BAR = 20, 2.0
DEV_SHARE = 2.0 / 3.0
PREFIXES = ("1000000", "1000", "1M")


# ------------------------------------------------------------------------------------------------ inputs
def base(perp: str) -> str:
    """XYZUSDT, 1000XYZUSDT -> XYZ: the name CoinGecko's lists use."""
    s = str(perp)
    s = s[:-4] if s.endswith("USDT") else s
    for p in PREFIXES:
        if s.startswith(p) and len(s) > len(p) + 1:
            return s[len(p):]
    return s


def floor_mask(P: pd.DataFrame, Q: pd.DataFrame, floor: float = FLOOR, age: int = MIN_AGE) -> pd.DataFrame:
    """hl_notice.floor_mask, the same two lines: known before the day it applies to."""
    return (Q.rolling(30, min_periods=20).median().shift(1) >= floor) & (P.notna().cumsum().shift(1) >= age)


def load_sectors(path: Path = SECTORS) -> Dict[str, Set[str]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return {k: {str(s).upper() for s in v} for k, v in raw.items() if isinstance(v, list)}


def notice_days(notices: pd.DataFrame) -> Dict[str, List[pd.Timestamp]]:
    """Every coin's notice days, of either kind, for the 14-day quiet rule."""
    out: Dict[str, List[pd.Timestamp]] = {}
    for c, d in zip(notices["coin"], pd.to_datetime(notices["date"])):
        out.setdefault(str(c), []).append(d.normalize())
    return out


def _quiet(coin: str, day: pd.Timestamp, noticed: Dict[str, List[pd.Timestamp]], days: int = QUIET_DAYS) -> bool:
    return all(abs((d - day).days) > days for d in noticed.get(coin, ()))


def peers(coin: str, day: pd.Timestamp, sectors: Dict[str, Set[str]], elig: pd.DataFrame, liq: pd.DataFrame,
          noticed: Dict[str, List[pd.Timestamp]], exclude: Iterable[str] = ()) -> List[str]:
    """Up to PEERS_MAX eligible coins sharing a sector with `coin`: most shared sectors first, then liquidity, then name."""
    b = base(coin)
    mine = [s for s in sectors.values() if b in s]
    if not mine or day not in elig.index:
        return []
    row, vol = elig.loc[day], liq.loc[day]
    skip = set(exclude) | {coin, BTC}
    scored = []
    for c in elig.columns:
        if c in skip or not bool(row.get(c, False)):
            continue
        n = sum(1 for s in mine if base(c) in s)
        if n and _quiet(c, day, noticed):
            v = vol.get(c, np.nan)
            scored.append((-n, -(v if v == v else 0.0), c))
    return [c for _, _, c in sorted(scored)[:PEERS_MAX]]


def event_days(notices: pd.DataFrame, sectors: Dict[str, Set[str]], elig: pd.DataFrame, liq: pd.DataFrame) -> pd.DataFrame:
    """One row per event day: the coins delisted, the day's basket, and the latest release time (entry must be after it)."""
    noticed = notice_days(notices)
    d = notices[notices["kind"] == "delist"].copy()
    d["day"] = pd.to_datetime(d["date"]).dt.normalize()
    rows = []
    for day, g in d.groupby("day", sort=True):
        gone = sorted(set(g["coin"].astype(str)))
        basket: List[str] = []
        for c in gone:
            for p in peers(c, day, sectors, elig, liq, noticed, exclude=gone):
                if p not in basket:
                    basket.append(p)
        rows.append({"day": day, "delisted": gone, "basket": basket, "released": pd.to_datetime(g["released"]).max()})
    out = pd.DataFrame(rows, columns=["day", "delisted", "basket", "released"])
    return out[out["basket"].map(len) >= MIN_PEERS].reset_index(drop=True)


# ------------------------------------------------------------------------------------------------ the measure
def window(P: pd.DataFrame, F: pd.DataFrame, coins: List[str], day: pd.Timestamp, h: int, lag: int = 0) -> Optional[Tuple[float, float]]:
    """(basket less BTC return, basket less BTC funding) from the close of bar day+lag to the close of bar day+lag+h. None past the data."""
    idx = P.index
    if day not in idx:
        return None
    i = idx.get_loc(day) + lag
    if i + h >= len(idx) or BTC not in P.columns:
        return None
    w = P.iloc[i:i + h + 1]
    b0, b1 = w[BTC].iat[0], w[BTC].iat[-1]
    if not (b0 > 0 and b1 > 0):
        return None
    cols = [c for c in coins if c in P.columns and w[c].iat[0] > 0]
    if len(cols) < MIN_PEERS:
        return None
    px = w[cols].ffill()
    r = float((px.iloc[-1] / px.iloc[0] - 1).mean() - (b1 / b0 - 1))
    f = F.iloc[i + 1:i + h + 1]
    fund = float(f[cols].fillna(0.0).sum().mean() - f[BTC].fillna(0.0).sum())
    return r, fund


def far_days(pool: pd.DatetimeIndex, avoid: Iterable[pd.Timestamp], days: int = QUIET_DAYS) -> List[pd.Timestamp]:
    """Days of the pool at least `days` from every event day."""
    near: Set[pd.Timestamp] = set()
    for e in avoid:
        near.update(pd.date_range(e - pd.Timedelta(days=days - 1), e + pd.Timedelta(days=days - 1), freq="D"))
    return [d for d in pool if d.normalize() not in near]


def controls(P: pd.DataFrame, F: pd.DataFrame, elig: pd.DataFrame, coins: List[str], day: pd.Timestamp, far: List[pd.Timestamp],
             noticed: Dict[str, List[pd.Timestamp]], h: int = JUDGED, n: int = CONTROL_DRAWS) -> List[float]:
    """The same coins on random days of the same period, away from every event day, measured the same way."""
    seed = int.from_bytes(hashlib.sha256(f"{NAME}:{day.date()}".encode()).digest()[:8], "big")
    rng = np.random.default_rng(seed)
    order = rng.permutation(len(far)) if far else []
    out: List[float] = []
    for k in order:
        d = far[int(k)]
        live = [c for c in coins if c in elig.columns and bool(elig.at[d, c]) and _quiet(c, d, noticed)]
        if len(live) < MIN_PEERS:
            continue
        m = window(P, F, live, d, h)
        if m is not None:
            out.append(m[0])
        if len(out) >= n:
            break
    return out


def measure(ev: pd.DataFrame, P: pd.DataFrame, F: pd.DataFrame, elig: pd.DataFrame, noticed: Dict[str, List[pd.Timestamp]],
            pool: pd.DatetimeIndex, avoid: Optional[Iterable[pd.Timestamp]] = None) -> pd.DataFrame:
    """Each event day's measures, and its control. `avoid`: every event day of both periods (a control day keeps away from all of them)."""
    rows = []
    far = far_days(pool, ev["day"] if avoid is None else avoid)
    for e in ev.itertuples(index=False):
        assert e.released < e.day + pd.Timedelta(days=1), "entry at the close of the release day must come after the release"
        r = {"day": e.day, "peers": len(e.basket)}
        for h in HORIZONS:
            m = window(P, F, e.basket, e.day, h)
            r[f"ar_{h}"], r[f"fund_{h}"] = (m if m is not None else (np.nan, np.nan))
        late = window(P, F, e.basket, e.day, JUDGED, lag=1)
        r["ar_late"], r["fund_late"] = late if late is not None else (np.nan, np.nan)
        c = controls(P, F, elig, e.basket, e.day, far, noticed, JUDGED)
        r["control"] = float(np.mean(c)) if c else np.nan
        r["control_draws"] = len(c)
        rows.append(r)
    return pd.DataFrame(rows)


def _t(x: pd.Series) -> Tuple[float, float, int]:
    x = x.dropna()
    n = len(x)
    if n < 2 or x.std(ddof=1) == 0:
        return (float(x.mean()) if n else float("nan")), 0.0, n
    return float(x.mean()), float(x.mean() / (x.std(ddof=1) / math.sqrt(n))), n


def trade(m: pd.DataFrame, side: float, cost_mult: float = 1.0, late: bool = False) -> pd.Series:
    ar, fund = (m["ar_late"], m["fund_late"]) if late else (m[f"ar_{JUDGED}"], m[f"fund_{JUDGED}"])
    return side * ar - side * fund - COST_RT * cost_mult


def judge(m: pd.DataFrame, side: Optional[float] = None, min_events: int = MIN_EVENTS) -> dict:
    """side None: development, which fixes the side. Given: the holdout, judged on that side."""
    x = m[f"ar_{JUDGED}"] - m["control"]
    xm, xt, xn = _t(x)
    chosen = side if side is not None else (float(np.sign(xm)) if xm == xm and xm != 0 else 1.0)
    nm, nt, nn = _t(trade(m, chosen))
    late, dbl = float(trade(m, chosen, late=True).mean()), float(trade(m, chosen, 2.0).mean())
    if side is None:
        ok = bool(nn >= min_events and abs(xt) >= T_BAR and nm > 0 and nt >= T_BAR and late > 0 and dbl > 0)
    else:
        ok = bool(chosen * xm > 0 and chosen * xt >= T_BAR and nm > 0 and nt >= T_BAR and late > 0 and dbl > 0)
    return {"event_days": int(len(m)), "scored": nn, "side": chosen, "event_less_control": xm, "t_event_less_control": round(xt, 2),
            "control_mean": float(m["control"].mean()), "trade_mean": nm, "t_trade": round(nt, 2), "late": late, "double_cost": dbl,
            "by_horizon": {h: float(m[f"ar_{h}"].mean()) for h in HORIZONS}, "median_peers": float(m["peers"].median()) if len(m) else 0.0,
            "passes": ok}


# ------------------------------------------------------------------------------------------------ split and run
def split_of(ev: pd.DataFrame, path: Path = SPLIT_FILE) -> dict:
    """The first locked event day, frozen the first time it is computed. Counts only go into it."""
    if Path(path).exists():
        return json.loads(Path(path).read_text(encoding="utf-8"))
    n = len(ev)
    if n < 3:
        raise SystemExit(f"{n} event days: too few to split")
    k = math.ceil(n * DEV_SHARE)
    sp = {"split": str(ev["day"].iloc[k]), "dev_days": k, "holdout_days": n - k, "last_day": str(ev["day"].iloc[-1]),
          "frozen_at": str(pd.Timestamp.now(tz="UTC").tz_localize(None))}
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(sp, indent=1), encoding="utf-8")
    return sp


def periods(ev: pd.DataFrame, P: pd.DataFrame, sp: dict) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DatetimeIndex, pd.DatetimeIndex]:
    """Event days and control pools on each side of the split. Development's pool stops where a 14-day window would reach the split,
    and the holdout's stops at its last frozen event day's window, so events added to the notices later are not part of this study."""
    s, last = pd.Timestamp(sp["split"]), pd.Timestamp(sp["last_day"])
    dev, hold = ev[ev["day"] < s], ev[(ev["day"] >= s) & (ev["day"] <= last)]
    first = ev["day"].min() - pd.Timedelta(days=QUIET_DAYS)
    dpool = P.index[(P.index >= first) & (P.index + pd.Timedelta(days=max(HORIZONS)) < s)]
    hpool = P.index[(P.index >= s) & (P.index <= last + pd.Timedelta(days=QUIET_DAYS))]
    return dev, hold, dpool, hpool


def run(what: str = "run", open_holdout: bool = False, P=None, Q=None, F=None, notices=None, sectors=None,
        split_file: Path = SPLIT_FILE, opened: Path = OPENED, report: Path = REPORT) -> dict:
    if P is None:
        from .broad import load_universe
        P, Q, F = load_universe()
    notices = notices if notices is not None else pd.read_parquet(NOTICES)
    sectors = sectors if sectors is not None else load_sectors()
    elig = floor_mask(P, Q)
    liq = Q.rolling(30, min_periods=20).median().shift(1)
    ev = event_days(notices, sectors, elig, liq)
    sp = split_of(ev, split_file)
    dev, hold, dpool, hpool = periods(ev, P, sp)
    out = {"name": NAME, "split": sp, "dev_event_days": int(len(dev)), "holdout_event_days": int(len(hold)),
           "delist_days_total": int(pd.to_datetime(notices.loc[notices["kind"] == "delist", "date"]).dt.normalize().nunique())}
    if what == "count":
        print(json.dumps(out, default=str))
        return out
    noticed = notice_days(notices)
    out["development"] = d = judge(measure(dev, P, F, elig, noticed, dpool, ev["day"]))
    if open_holdout:
        if not d["passes"]:
            raise SystemExit(f"{NAME} did not pass development, so its holdout stays locked")
        opened = Path(opened)
        if opened.exists() and NAME in opened.read_text(encoding="utf-8").split():
            print(f"note: {NAME}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
        opened.parent.mkdir(parents=True, exist_ok=True)
        with open(opened, "a", encoding="utf-8") as f:
            f.write(NAME + "\n")
        out["holdout"] = judge(measure(hold, P, F, elig, noticed, hpool, ev["day"]), side=d["side"], min_events=1)
    Path(report).parent.mkdir(parents=True, exist_ok=True)
    Path(report).write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(json.dumps(out, indent=1, default=str))
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["count", "run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, default=None, help=f"the locked period, once; the research queue passes the name, {NAME}")
    x = ap.parse_args()
    if x.open_holdout not in (None, NAME):
        ap.error(f"the only holdout here is {NAME}")
    run(x.what, x.open_holdout is not None)

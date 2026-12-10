"""Edge scaling: how far each forward edge can be pushed, measured on what APEX recorded, and where it stops.

    python -m apex.edge_scaling capacity --ledger <state/ledger folder> [--equities 10000,100000,1000000,10000000] [--json OUT]
    python -m apex.edge_scaling ladder --census <profit_census.json> [--json OUT]

Read-only and offline: the ledger folder is read, never written (pass a copy when the writer is running). No orders, no keys,
no network. A measurement on forward records already made; it adds no trial and decides nothing.

Why: the profit census (apex/profit_census.py) says which books made money forward. This says how many dollars a day each
of them could have made at a larger size, with the costs that size would really have paid, so "push it 10x" is a number
with a ceiling instead of a hope.

MATH SPEC (written before the first run; GROUND_TRUTH section 6.6)
----------------------------------------------------------------
1. Capacity replay (`capacity`). The forward ledger (state/ledger, hash-chained, outside-time-stamped) holds, for every
   hour, each book's targets as fractions of equity, the mids, the funding settlements and the 20-level L2 book of every
   coin traded that hour. `ledger_verify.step` turns them into units, fills and equity at the registered $10,000. Here the
   same step runs from a different starting equity E. Units are fractions x equity / mid, so every order is E / 10,000
   times larger; which coins trade at which hour does not change (the no-trade band works on fractions).
   Fill price: the order walks the recorded levels best first (ledger_verify.walk). Past the recorded depth D (the size
   of all 20 levels) the book is extended linearly: the marginal price at cumulative size x > D is
       p(x) = p_1 + (p_L - p_1) * x / D
   (p_1 the best level, p_L the last recorded one), so the remainder from D to Q fills on average at
       p_1 + (p_L - p_1) * (D + Q) / (2 D).
   ledger_verify prices the remainder at p_L, which is optimistic for size; the linear book is not. `beyond_share` is
   the share of traded notional that fell past the recorded depth: above BEYOND_MAX the tier is CAPACITY_EXCEEDED,
   because its cost is extrapolation, not measurement.
   Not modelled (each would only make size worse): permanent impact of our own orders on later hours' prices, queue
   position, and a venue refusal of an order too large for the book (`perpMaxPositionRejected`).
   Outputs per book and equity: net $, net $ / day, cost $, cost in bp of traded notional, Sharpe, max drawdown, worst
   day, beyond_share, and net $ / day relative to the $10,000 book (the "push" multiple). At E = registered equity
   with no fill past depth, the replay equals ledger_verify.replay to the cent (tests/test_edge_scaling.py).
2. Concentration (`concentration`). Per coin: price P&L (units x mid change), funding (- units x settled rate x
   settlement price), and cost of its fills. Leave-one-out: the book's net without its largest contributor.
3. Hedge entry (`hedge-entry`). The HYPE carry hedge (long spot HYPE `@107`, short perp HYPE) is built once and held, so
   its size is limited by what one entry costs. From the tape's recorded 20-level books (data/hl/tape/book, one snapshot
   about every 12 s), for a hedge of $S entered in N equal slices one hour apart starting at hour H: at each slice hour
   the first snapshot at or after the hour is walked (spot asks for the buy, perp bids for the sell, the linear book of
   section 1 past the recorded depth), and
       cost_bp = sum over slices of [ (vwap_spot / mid_spot - 1) + (1 - vwap_perp / mid_perp) ] * 1e4 / N
                 + spot taker 7 bp + perp taker 4.5 bp
   in bp of the hedge's notional (one entry; an exit costs about the same). Only start hours whose N slice hours all
   exist on the tape are used. Between slices the book is assumed to refill (HL books are re-quoted within seconds;
   this is the assumption, not a measurement). Median and 90th percentile across start hours.
4. Ladder (`ladder`). At a fixed drawdown budget DD, a book's expected return scales with Sharpe squared (for a drifting
   random walk the expected max drawdown is ~ sigma^2 / (2 mu), so sigma = SR * DD-ish and mu = SR * sigma ~ SR^2 * DD).
   Dollars a day = capital x mu / 365. So a 10x in dollars a day at the same drawdown needs SR x 3.16, or capital x 10
   within capacity, or a product of the two. Each factor is printed with its evidence status (forward measured, seen
   dates, or not measured).
"""
from __future__ import annotations

import argparse
import collections
import copy
import json
import math
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.edge_scaling.v1"
EQUITIES = (10_000.0, 100_000.0, 1_000_000.0, 10_000_000.0)
BEYOND_MAX = 0.05
SPOT_PREFIX = "spot:"


# ------------------------------------------------------------------------------------------------ fills
def walk_linear(levels: Sequence[Sequence], qty: float) -> Tuple[float, float]:
    """Average price for qty through the recorded levels (best first), with a linear book past them.
    Returns (average price, quantity past the recorded depth)."""
    if qty <= 0 or not levels:
        return float("nan"), max(qty, 0.0)
    left, paid, depth = qty, 0.0, 0.0
    for px, sz in levels:
        take = min(left, float(sz))
        paid += take * float(px)
        left -= take
        depth += float(sz)
        if left <= 0:
            return paid / qty, 0.0
    p1, pl = float(levels[0][0]), float(levels[-1][0])
    q = qty
    rest_avg = p1 + (pl - p1) * (depth + q) / (2.0 * depth) if depth > 0 else pl
    return (paid + left * rest_avg) / qty, left


def walk_recorded(levels: Sequence[Sequence], qty: float) -> Tuple[float, float]:
    """ledger_verify.walk: the remainder past the recorded depth at the last level (the ledger's own rule)."""
    if qty <= 0 or not levels:
        return float("nan"), max(qty, 0.0)
    left, paid = qty, 0.0
    for px, sz in levels:
        take = min(left, float(sz))
        paid += take * float(px)
        left -= take
        if left <= 0:
            return paid / qty, 0.0
    return (paid + left * float(levels[-1][0])) / qty, left


# ------------------------------------------------------------------------------------------------ one hour (ledger_verify.step with the walk injected)
def _ts(iso: str) -> float:
    import datetime as dt
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _is_builder(coin: str) -> bool:
    return ":" in coin and not coin.startswith(SPOT_PREFIX)


def _fee_bp(coin: str, reg: dict, growth: Mapping[str, bool]) -> float:
    f = reg["fees_bp"]
    if coin.startswith(SPOT_PREFIX):
        return f["spot"]
    if _is_builder(coin):
        return f["builder_growth"] if growth.get(coin) else f["builder"]
    return f["perp"]


def _to_trade(fracs: Mapping[str, float], applied: Mapping[str, float], band: float) -> List[str]:
    out = []
    for c in sorted(set(fracs) | set(applied)):
        new, old = fracs.get(c, 0.0), applied.get(c, 0.0)
        if new != old and (new == 0.0 or old == 0.0 or abs(new - old) >= band):
            out.append(c)
    return out


def step(prev: dict, t0: str, t1: str, inp: dict, fracs: Mapping[str, float], reg: dict, borrow_apr0: float,
         walk_fn: Callable = walk_recorded) -> dict:
    """ledger_verify.step, line for line, with the book walk injected and the past-depth quantity kept."""
    hours = (_ts(t1) - _ts(t0)) / 3600.0
    mids = {c: float(v) for c, v in inp["mids"].items()}
    units, marks = dict(prev["units"]), dict(prev["marks"])
    e0 = prev["equity"]
    lo, hi = _ts(t0) * 1000, _ts(t1) * 1000
    price = funding = 0.0
    per = collections.defaultdict(lambda: [0.0, 0.0, 0.0])          # coin -> [price, funding, cost]
    spot_value = margin = 0.0
    for c in sorted(units):
        q, m0 = units[c], marks[c]
        if c.startswith(SPOT_PREFIX):
            spot_value += q * m0
        else:
            margin += abs(q * m0) / reg["perp_leverage"]
        m1 = mids.get(c)
        if m1 is None:
            m1 = m0
        price += q * (m1 - m0)
        per[c][0] += q * (m1 - m0)
        if not c.startswith(SPOT_PREFIX):
            for t, r, px, _src in inp["funding"].get(c, []):
                if lo < t <= hi:
                    funding -= q * float(px) * float(r)
                    per[c][1] -= q * float(px) * float(r)
        marks[c] = m1
    borrowed = max(0.0, spot_value + margin - e0)
    borrow = borrowed * borrow_apr0 * hours / 8760.0
    e1 = e0 + price + funding - borrow
    applied = dict(prev["applied"])
    cost, traded, beyond_ntl = 0.0, 0.0, 0.0
    growth = inp.get("growth", {})
    for c in _to_trade(fracs, applied, reg["band"]):
        m1 = mids.get(c)
        if m1 is None:
            continue
        want = fracs.get(c, 0.0) * e1 / m1
        dq = want - units.get(c, 0.0)
        if dq == 0.0:
            applied[c] = fracs.get(c, 0.0)
            continue
        book = inp.get("l2", {}).get(c) or [[], []]
        side = book[1] if dq > 0 else book[0]
        if side and book[0] and book[1]:
            vwap, past = walk_fn(side, abs(dq))
            px = m1 + vwap - (float(book[0][0][0]) + float(book[1][0][0])) / 2
        else:
            slip = reg["flat_slip_bp"]["spot" if c.startswith(SPOT_PREFIX) else "perp"]
            px, past = m1 * (1 + math.copysign(slip, dq) * 1e-4), 0.0
        fb = _fee_bp(c, reg, growth)
        c_cost = dq * (px - m1) + abs(dq) * px * fb * 1e-4
        cost += c_cost
        per[c][2] += c_cost
        traded += abs(dq) * px
        beyond_ntl += past * px
        units[c] = want
        marks[c] = m1
        applied[c] = fracs.get(c, 0.0)
        if units[c] == 0.0:
            units.pop(c)
        if applied[c] == 0.0:
            applied.pop(c)
    marks = {c: marks[c] for c in units}
    return {"hours": hours, "price": price, "funding": funding, "borrow": borrow, "cost": cost, "equity": e1 - cost,
            "units": units, "marks": marks, "applied": applied, "traded": traded, "beyond": beyond_ntl, "per": {k: list(v) for k, v in per.items()}}


# ------------------------------------------------------------------------------------------------ the replay
def read_entries(folder: Path) -> List[dict]:
    """The ledger's lines, after ledger_verify confirms the chain and every number (a ledger that does not verify is refused)."""
    from apex.fund import ledger_verify as lv
    rep = lv.replay(Path(folder), pin=False)
    if rep["problems"]:
        raise ValueError(f"the ledger does not verify ({len(rep['problems'])} problems): {rep['problems'][:3]}")
    return rep["entries"]


def _fractions(kind: str, body: Optional[dict], fade: Optional[Mapping[str, float]] = None) -> Dict[str, float]:
    from apex.fund import ledger_verify as lv
    return lv.fractions(kind, body, fade)


def replay_book(entries: Sequence[dict], book: str, equity: float, walk_fn: Callable = walk_recorded, band: Optional[float] = None) -> dict:
    """One book's hourly path from `equity`, its registry spec and every hour's inputs, as ledger_verify.replay does.
    band: a no-trade band other than the registered one (a counterfactual on the same recorded inputs)."""
    reg = copy.deepcopy(entries[0].get("registry", {}))
    if band is not None:
        reg["band"] = float(band)
    registered = book in reg.get("books", {})
    state, t0, apr0 = None, entries[0]["t"], 0.0
    if registered:
        state = {"equity": float(equity), "units": {}, "marks": {}, "applied": {}}
    path: List[Tuple[str, float]] = [(entries[0]["t"], float(equity))] if registered else []
    per = collections.defaultdict(lambda: [0.0, 0.0, 0.0])
    tot = {"price": 0.0, "funding": 0.0, "borrow": 0.0, "cost": 0.0, "traded": 0.0, "beyond": 0.0}
    for e in entries[1:]:
        kind = e.get("kind")
        if kind == "registry":
            add = (e.get("change") or {}).get("add_books") or {}
            for b, spec in add.items():
                reg["books"][b] = spec
            if book in add:
                state = {"equity": float(equity), "units": {}, "marks": {}, "applied": {}}
                t0 = e["t"]
                path = [(e["t"], float(equity))]
            continue
        if kind == "fills":
            continue
        inp = e.get("inputs", {})
        if state is not None and book in reg["books"]:
            spec = reg["books"][book]
            tgt = inp.get("targets", {}).get(book, {})
            fr = _fractions(spec["kind"], tgt.get("body"), tgt.get("fade")) if tgt.get("body") is not None else dict(state["applied"])
            state = step(state, t0, e["t"], inp, fr, reg, apr0, walk_fn)
            for k in tot:
                tot[k] += state[k]
            for c, v in state["per"].items():
                for i in range(3):
                    per[c][i] += v[i]
            path.append((e["t"], state["equity"]))
        apr0, t0 = float(inp.get("borrow_apr", 0.0)), e["t"]
    return {"book": book, "equity0": float(equity), "path": path, "totals": tot, "per_coin": {k: list(v) for k, v in per.items()}}


def daily_returns(path: Sequence[Tuple[str, float]]) -> List[Tuple[str, float]]:
    """ledger_verify.daily: each UTC day's return from the last equity of the day before."""
    last: Dict[str, float] = {}
    for t, eq in path:
        last[t[:10]] = eq
    out, prev = [], path[0][1]
    for d in sorted(last):
        out.append((d, last[d] / prev - 1))
        prev = last[d]
    return out


def summarize(r: dict) -> dict:
    path = r["path"]
    if len(path) < 2:
        return {"book": r["book"], "equity0": r["equity0"], "days": 0}
    days = (_ts(path[-1][0]) - _ts(path[0][0])) / 86400.0
    d = [x for _, x in daily_returns(path)]
    n = len(d)
    mu = sum(d) / n
    sd = (sum((x - mu) ** 2 for x in d) / (n - 1)) ** 0.5 if n > 1 else 0.0
    eq, pk, dd = 1.0, 1.0, 0.0
    for x in d:
        eq *= 1 + x
        pk = max(pk, eq)
        dd = max(dd, 1 - eq / pk)
    t = r["totals"]
    net = path[-1][1] - r["equity0"]
    return {"book": r["book"], "equity0": r["equity0"], "days": round(days, 3), "net_usd": net, "net_usd_day": net / days if days > 0 else float("nan"),
            "return": net / r["equity0"], "price_usd": t["price"], "funding_usd": t["funding"], "borrow_usd": t["borrow"], "cost_usd": t["cost"],
            "traded_usd": t["traded"], "cost_bp_traded": t["cost"] / t["traded"] * 1e4 if t["traded"] > 0 else 0.0,
            "beyond_share": t["beyond"] / t["traded"] if t["traded"] > 0 else 0.0,
            "sharpe": mu / sd * math.sqrt(365) if sd > 0 else float("nan"), "max_dd": dd, "worst_day": min(d) if d else 0.0}


def capacity(entries: Sequence[dict], books: Optional[Iterable[str]] = None, equities: Sequence[float] = EQUITIES) -> dict:
    """The capacity replay of the math spec for every registered book (or the ones named) at every equity."""
    reg_books = list(entries[0].get("registry", {}).get("books", {}))
    for e in entries:
        if e.get("kind") == "registry":
            reg_books += [b for b in ((e.get("change") or {}).get("add_books") or {}) if b not in reg_books]
    out = {}
    for b in (books or reg_books):
        base = None
        rows = []
        for eq in equities:
            s = summarize(replay_book(entries, b, eq, walk_linear))
            if base is None:
                base = s
            s["multiple_vs_first"] = (s["net_usd_day"] / base["net_usd_day"]) if base.get("net_usd_day") else float("nan")
            s["status"] = "CAPACITY_EXCEEDED" if s.get("beyond_share", 0.0) > BEYOND_MAX else "MEASURED"
            rows.append(s)
        out[b] = rows
    return out


def concentration(entries: Sequence[dict], book: str, equity: float = 10_000.0) -> dict:
    """Per-coin net (price + funding - cost) and the book's net without its largest contributor."""
    r = replay_book(entries, book, equity, walk_recorded)
    per = {c: v[0] + v[1] - v[2] for c, v in r["per_coin"].items()}
    legs = collections.defaultdict(float)
    for c, v in per.items():
        legs["HYPE spot+perp hedge" if c in ("HYPE", SPOT_PREFIX + "HYPE") else ("builder (xyz) fade legs" if _is_builder(c) else "crypto perps")] += v
    total = sum(per.values())
    ranked = sorted(per.items(), key=lambda kv: -kv[1])
    top_c, top_v = ranked[0] if ranked else (None, 0.0)
    perps = {c: v for c, v in per.items() if not _is_builder(c) and c not in ("HYPE", SPOT_PREFIX + "HYPE")}
    pr = sorted(perps.items(), key=lambda kv: -kv[1])
    return {"book": book, "net_usd": total, "legs": dict(legs), "top": ranked[:8], "bottom": ranked[-5:],
            "largest_coin": top_c, "largest_usd": top_v, "net_without_largest": total - top_v,
            "perps_net": sum(perps.values()), "perps_largest": pr[0] if pr else None,
            "perps_net_without_largest": sum(perps.values()) - (pr[0][1] if pr else 0.0),
            "coins": len(per), "coins_positive": sum(1 for v in per.values() if v > 0)}


# ------------------------------------------------------------------------------------------------ hedge entry on the tape
SPOT_TAKER_BP, PERP_TAKER_BP = 7.0, 4.5
HEDGE_SPOT, HEDGE_PERP = "@107", "HYPE"


def first_snapshots(frame, coins: Sequence[str]) -> Dict[str, Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]]:
    """The first full snapshot of each coin in one hour's book frame: (bids best first, asks best first)."""
    out = {}
    for c in coins:
        x = frame[frame["coin"] == c]
        if not len(x):
            continue
        t = x["time"].min()
        snap = x[x["time"] == t]
        bids = snap[snap["side"] == "B"].sort_values("level")
        asks = snap[snap["side"] == "A"].sort_values("level")
        if len(bids) and len(asks):
            out[c] = (list(zip(bids["px"].astype(float), bids["sz"].astype(float))), list(zip(asks["px"].astype(float), asks["sz"].astype(float))))
    return out


def slice_cost_bp(spot: Tuple[list, list], perp: Tuple[list, list], usd: float) -> Tuple[float, float]:
    """Impact (bp of usd, both legs) of buying usd of spot and selling usd of perp at one snapshot, and the share past depth."""
    sb, sa = spot
    pb, pa = perp
    ms, mp = (sb[0][0] + sa[0][0]) / 2.0, (pb[0][0] + pa[0][0]) / 2.0
    qs, qp = usd / ms, usd / mp
    vs, past_s = walk_linear(sa, qs)
    vp, past_p = walk_linear(pb, qp)
    bp = ((vs / ms - 1.0) + (1.0 - vp / mp)) * 1e4
    return bp, (past_s * ms + past_p * mp) / (2.0 * usd)


def hedge_entry(hours: Mapping[str, Mapping[str, Tuple[list, list]]], sizes: Sequence[float], slices: Sequence[int]) -> List[dict]:
    """hours: 'YYYY-MM-DD HH' -> {coin: (bids, asks)} for the hedge's two books. Returns one row per (size, slices)."""
    import pandas as pd
    keys = sorted(hours)
    stamps = [pd.Timestamp(k + ":00") for k in keys]
    have = set(stamps)
    rows = []
    for S in sizes:
        for N in slices:
            costs, pasts = [], []
            for t0 in stamps:
                hs = [t0 + pd.Timedelta(hours=i) for i in range(N)]
                if not all(h in have for h in hs):
                    continue
                parts = []
                for h in hs:
                    b = hours[h.strftime("%Y-%m-%d %H")]
                    if HEDGE_SPOT not in b or HEDGE_PERP not in b:
                        parts = None
                        break
                    parts.append(slice_cost_bp(b[HEDGE_SPOT], b[HEDGE_PERP], S / N))
                if not parts:
                    continue
                costs.append(sum(x for x, _ in parts) / N + SPOT_TAKER_BP + PERP_TAKER_BP)
                pasts.append(sum(y for _, y in parts) / N)
            if costs:
                cs = sorted(costs)
                rows.append({"size_usd": S, "slices": N, "starts": len(cs), "median_bp": cs[len(cs) // 2],
                             "p90_bp": cs[min(len(cs) - 1, int(0.9 * len(cs)))], "past_depth_median": sorted(pasts)[len(pasts) // 2]})
    return rows


def load_hedge_hours(tape_root: Path, days: Optional[Sequence[str]] = None, days_from: Optional[str] = None) -> Dict[str, Dict[str, Tuple[list, list]]]:
    """First snapshot of the two hedge books for every recorded hour (read-only, via apex.tape_io). days: only these
    YYYY-MM-DD folders; days_from: only folders on or after this day (a forward-only read, FT-2)."""
    from apex.tape_io import read_path
    out = {}
    book = Path(tape_root) / "book"
    for d in sorted(p.name for p in book.iterdir() if p.is_dir()):
        if days and d not in days:
            continue
        if days_from and d < days_from:
            continue
        for f in sorted((book / d).iterdir()):
            hh = f.name[:2]
            if not hh.isdigit():
                continue
            try:
                fr = read_path(f)
            except Exception:
                continue
            fr = fr[fr["coin"].isin([HEDGE_SPOT, HEDGE_PERP])]
            snaps = first_snapshots(fr, (HEDGE_SPOT, HEDGE_PERP))
            if len(snaps) == 2:
                out[f"{d} {hh}"] = snaps
    return out


# ------------------------------------------------------------------------------------------------ the 10x ladder
def ladder_multiple(sr_now: float, sr_new: float, capital_now: float, capital_new: float) -> float:
    """Dollars a day at a fixed drawdown budget scale with capital x Sharpe^2 (math spec 3)."""
    if sr_now <= 0 or capital_now <= 0:
        return float("nan")
    return (capital_new / capital_now) * (sr_new / sr_now) ** 2


def _clean(o):
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, float) and not math.isfinite(o):
        return None
    return o


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("capacity")
    c.add_argument("--ledger", required=True)
    c.add_argument("--equities", default=",".join(str(int(x)) for x in EQUITIES))
    c.add_argument("--books", default="")
    c.add_argument("--until", default=None, help="ISO UTC time: only ledger lines before it (the census's as-of, for one window)")
    c.add_argument("--bands", default="", help="also replay each book at $10,000 with these no-trade bands (e.g. 0.003,0.01,0.02)")
    c.add_argument("--json", default=None)
    h = sub.add_parser("hedge-entry")
    h.add_argument("--tape", required=True, help="data/hl/tape (read only)")
    h.add_argument("--sizes", default="100000,1000000,5000000")
    h.add_argument("--slices", default="1,6,24")
    h.add_argument("--days-from", default=None, help="YYYY-MM-DD: read only tape days on or after it (FT-2 reads from 2026-12-10)")
    h.add_argument("--json", default=None)
    a = p.parse_args(argv)
    if a.cmd == "hedge-entry":
        hours = load_hedge_hours(Path(a.tape), days_from=a.days_from)
        rows = hedge_entry(hours, [float(x) for x in a.sizes.split(",")], [int(x) for x in a.slices.split(",")])
        out = {"schema": SCHEMA, "execution_mode": EXECUTION_MODE, "hours_on_tape": len(hours), "first": min(hours) if hours else None,
               "last": max(hours) if hours else None, "rows": rows}
        if a.json:
            Path(a.json).write_text(json.dumps(_clean(out), indent=1, allow_nan=False), encoding="utf-8")
        print(f"{len(hours)} recorded hours with both hedge books ({out['first']} .. {out['last']})")
        for r in rows:
            print(f"  ${r['size_usd']:>12,.0f} in {r['slices']:>2} slice(s): median {r['median_bp']:.1f} bp, p90 {r['p90_bp']:.1f} bp "
                  f"(fees 11.5 bp incl.), past depth {r['past_depth_median']:.1%}, {r['starts']} start hours")
        return 0
    if a.cmd == "capacity":
        entries = read_entries(Path(a.ledger))
        if a.until:
            cut = _ts(a.until if ("+" in a.until or a.until.endswith("Z")) else a.until + "Z")
            entries = [e for e in entries if _ts(e["t"]) < cut]
        eqs = [float(x) for x in a.equities.split(",") if x.strip()]
        books = [b for b in a.books.split(",") if b.strip()] or None
        cap = capacity(entries, books, eqs)
        names = books or list(cap)
        conc = {b: concentration(entries, b) for b in names}
        bands = {}
        for bnd in [float(x) for x in a.bands.split(",") if x.strip()]:
            for b in names:
                bands.setdefault(b, []).append({"band": bnd, **summarize(replay_book(entries, b, eqs[0], walk_recorded, band=bnd))})
        out = {"schema": SCHEMA, "execution_mode": EXECUTION_MODE, "ledger_last": entries[-1]["t"], "ledger_lines": len(entries),
               "beyond_max": BEYOND_MAX, "capacity": cap, "concentration": conc, "bands": bands}
        if a.json:
            Path(a.json).write_text(json.dumps(_clean(out), indent=1, allow_nan=False), encoding="utf-8")
        for b, rows in cap.items():
            print(f"== {b}")
            for s in rows:
                print(f"  ${s['equity0']:>12,.0f}: net ${s['net_usd']:>+12,.0f} ({s['return']:+.2%}) ${s['net_usd_day']:>+10,.1f}/day  x{s['multiple_vs_first']:.1f}  "
                      f"cost {s['cost_bp_traded']:.1f} bp of ${s['traded_usd']:,.0f}  past depth {s['beyond_share']:.1%}  "
                      f"SR {s['sharpe']:.2f}  DD {s['max_dd']:.2%}  {s['status']}")
            k = conc[b]
            print(f"  legs: " + ", ".join(f"{n} {v:+,.0f}" for n, v in k["legs"].items()) +
                  f"; largest coin {k['largest_coin']} {k['largest_usd']:+,.0f}; perps net {k['perps_net']:+,.0f}, without "
                  f"{(k['perps_largest'] or ('-', 0))[0]} {k['perps_net_without_largest']:+,.0f}")
            for s_ in bands.get(b, []):
                print(f"  band {s_['band']:.3f}: net ${s_['net_usd']:+,.0f}, cost ${s_['cost_usd']:,.1f}, traded ${s_['traded_usd']:,.0f} "
                      f"({s_['traded_usd'] / s_['equity0'] / max(s_['days'], 1e-9) * 365:.0f}x a year), SR {s_['sharpe']:.2f}, DD {s_['max_dd']:.2%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Builder-deployed perp markets on Hyperliquid: stocks, indices and commodities. Rules are in docs/HL_EDGE.md section 11, committed before any of this ran.

python -m apex.hl_xyz download                       4-hour and daily candles and funding for every market, delisted ones too (resumable)
python -m apex.hl_xyz run                            clusters 62 to 65, development only
python -m apex.hl_xyz run --open-holdout NAME        opens the locked months, once, for a test that passed development
python -m apex.hl_xyz combo                           cluster 67, weekend_fade beside pm_core
python -m apex.hl_xyz more [--open-holdout NAME]      clusters 70 to 73
python -m apex.hl_xyz stack                           cluster 69, the three best at full size at once
python -m apex.hl_xyz costs [--sunday YYYY-MM-DD]    weekend_fade's real cost from the tape, against what it assumes
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from apex.tape_io import hour_path, read_path

from .backtest.metrics import sharpe
from .hl_data import _candles, _funding, post
from .hl_edge import TARGET_VOL, _show, balanced, report
from .portfolio import vol_target

ROOT = Path("data/hl/xyz")
DEXES = ("xyz", "io", "para")          # the only builder dexes with volume on 2026-11-06
OPENED = Path("reports/hl_xyz_holdouts_opened.txt")
DEV_END, HOLD_START, HOLD_END = "2026-06-30", "2026-07-01", "2026-11-06"
DEV_SHARPE, HOLD_SHARPE = 0.75, 0.5
GROWTH_TAKER_BP, STANDARD_TAKER_BP = 0.9, 9.0
MIN_USD = 1e6                          # trailing 30-day median daily volume
FADE_MIN_MOVE = 0.01
CARRY_TOP, CARRY_MIN_NAMES = 40, 15
INDICES = ("xyz:XYZ100", "xyz:SP500")
NIGHT_LOCAL = ("xyz:SKHX", "xyz:SMSN", "xyz:HYUNDAI", "xyz:MINIMAX", "xyz:ZHIPU", "xyz:SHEIN", "xyz:GIGADEV", "xyz:CXMT", "xyz:UNITREE", "xyz:CAMBRICON",
               "xyz:CATL", "xyz:AMEC", "xyz:INNOLIGHT", "xyz:YMTC", "xyz:RELIANCE", "xyz:JIO", "xyz:KIOXIA", "xyz:SOFTBANK", "xyz:IBIDEN")      # single stocks on Asian exchanges. The delisted ones in this list have no history at the venue
NIGHT_LATE_CLOSE = ("xyz:KIOXIA", "xyz:SOFTBANK", "xyz:IBIDEN")     # Japan's night session runs to 15:00 UTC, so its closed hours start later
TWINS = (("xyz:SKHX", "xyz:SKHY"), ("xyz:KR200", "xyz:EWY"), ("xyz:JP225", "xyz:EWJ"))      # one company or one index, listed twice. Same-name markets on other dexes are added to these
TWIN_ENTER, TWIN_LEAVE, TWIN_MAX_BARS, TWIN_BASE_BARS = 0.01, 0.0025, 30, 180
LEVERED = (("xyz:SOXL", "xyz:SMH", 3.0), ("xyz:KORU", "xyz:EWY", 3.0), ("xyz:SNXX", "xyz:SNDK", 2.0))
LEVER_ENTER, LEVER_BARS = 0.015, 6
PREMIUM_ENTER, PREMIUM_TOP = 0.001, 20
US_HOLIDAY_MONDAYS = tuple(pd.Timestamp(t) for t in ("2026-01-19", "2026-02-16", "2026-05-25", "2026-09-07", "2027-01-18", "2027-02-15", "2027-05-31", "2027-07-05", "2027-09-06"))     # NYSE closed. Extend this each year
GUARD_CORE_DD, GUARD_FADE_DD = 0.10, 0.15      # cluster 74: a sleeve at this drawdown from its own peak is cut to nothing, and in proportion before that
STACK_RESERVE = 0.25                   # cluster 69: cash borrowed against the HYPE to back the fade's margin, charged every day
STACK_LIQ_UNITS = 1.25                 # that borrowing brings the hedge's liquidation level closer, as if it held this many units
CORE_SHARE = 0.75                      # cluster 67: pm_core's share of capital. The rest backs the fade's margin and earns nothing
FADE_LEVELS = (("multi_fade_25", 0.25), ("multi_fade_50", 0.50), ("multi_fade_100", 1.00))     # each weekend's total position as a share of all capital
GAP_ENTER, GAP_LEAVE, GAP_PAIRS, GAP_CAPITAL = 0.15, 0.05, 5, 1.5
GAP_MIN_USD, GAP_MAX_PRICE_GAP, GAP_LIQ_MOVE, GAP_LIQ_LOSS = 1e5, 0.01, 0.45, 0.05
HOUR = pd.Timedelta(hours=1)
COMPLETE = "complete.txt"              # written when the whole history is on disk


def markets(dex: str) -> List[dict]:
    """Listed and delisted. The venue keeps no candles or funding for a delisted market, though, so those have no history here and every backtest sees only survivors."""
    return post({"type": "meta", "dex": dex})["universe"]


def _file(coin: str, kind: str, root: Path = ROOT) -> Path:
    return Path(root) / kind / f"{coin.replace(':', '_')}.parquet"


def download() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    listed = {dex: markets(dex) for dex in DEXES}
    (ROOT / "universe.json").write_text(json.dumps(listed), encoding="utf-8")
    coins = [u["name"] for dex in DEXES for u in listed[dex]]
    print(len(coins), "markets", flush=True)
    for i, coin in enumerate(coins):
        for kind, fetch in (("h4", lambda c: _candles(c, "4h")), ("d1", lambda c: _candles(c, "1d")), ("funding", _funding)):
            p = _file(coin, kind)
            if p.exists():
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            try:
                d = fetch(coin)
            except (KeyError, ValueError) as e:            # a market that never traded has nothing to return
                print(f"{coin} {kind}: nothing ({type(e).__name__})", flush=True)
                continue
            if len(d):
                tmp = p.with_suffix(".tmp")
                d.to_parquet(tmp)
                tmp.replace(p)
        print(f"{i + 1}/{len(coins)} {coin}", flush=True)
    (ROOT / COMPLETE).write_text(str(pd.Timestamp.now(tz="UTC")), encoding="utf-8")
    print("done", flush=True)


def load(now: Optional[pd.Timestamp] = None, root: Path = ROOT) -> Dict[str, object]:
    """Only finished bars. The feed includes the one still forming, and a score that read it would be using a price it could not have acted on."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    listed = json.loads((Path(root) / "universe.json").read_text(encoding="utf-8"))
    close, usd, h4, hi, lo, fund, growth, prem = {}, {}, {}, {}, {}, {}, {}, {}
    live = set()
    from .fsutil import read_parquet_or_aside
    unreadable: list = []                                   # lane F review: a torn market file is moved aside (refresh fetches it again)
    for dex in DEXES:
        for u in listed[dex]:
            c = u["name"]
            growth[c] = u.get("growthMode") == "enabled"
            if not u.get("isDelisted"):
                live.add(c)
            # A repeated bar time (a file not written by xyz_shadow._merge, which keeps the last) is read as that write would keep it: in the
            # live weekend fade it raised "cannot reindex on an axis with duplicate labels" and held the whole stack pass (causality audit 2026-11-20)
            d = read_parquet_or_aside(_file(c, "d1", root), unreadable)
            if d is not None:
                d = d[~d.index.duplicated(keep="last")]
                d = d[d.index + pd.Timedelta(days=1) <= now]
                close[c], usd[c], hi[c], lo[c] = d["c"], d["v"] * d["c"], d["h"], d["l"]
            b = read_parquet_or_aside(_file(c, "h4", root), unreadable)
            if b is not None:
                b = b[~b.index.duplicated(keep="last")]["c"]
                h4[c] = b[b.index + 4 * HOUR <= now]
            raw = read_parquet_or_aside(_file(c, "funding", root), unreadable)
            if raw is not None:
                f = raw["rate"]
                f.index = f.index.floor("h")
                f = f[f.index <= now]
                fund[c] = f[~f.index.duplicated(keep="last")]
                if "premium" in raw:
                    pr = raw["premium"]
                    pr.index = pr.index.floor("h")
                    pr = pr[pr.index <= now]
                    prem[c] = pr[~pr.index.duplicated(keep="last")]
    P = pd.DataFrame(close).sort_index()
    H = pd.DataFrame(fund).sort_index()
    return {"P": P, "Q": pd.DataFrame(usd).reindex_like(P), "HI": pd.DataFrame(hi).reindex_like(P), "LO": pd.DataFrame(lo).reindex_like(P), "H4": pd.DataFrame(h4).sort_index(),
            "H": H, "PREM": pd.DataFrame(prem).sort_index() if prem else pd.DataFrame(), "F": H.groupby(H.index.floor("D")).sum(min_count=1).reindex(index=P.index, columns=P.columns), "growth": pd.Series(growth),
            "live": sorted(live), "unreadable": unreadable}


def median_usd(Q: pd.DataFrame) -> pd.DataFrame:
    return Q.rolling(30, min_periods=10).median()


XYZ_DELIST_PENALTY_BP = 8.0     # HL_EDGE 95: slip_bp's max, charged on top when a held market's data stops (forward records only)
STOP_CONFIRM_H = 6              # HL_EDGE 95: a fade market with no exit bar has stopped once the newest bar is this many hours past the exit


def slip_bp(med: pd.DataFrame) -> pd.DataFrame:
    """Per side, by trailing volume rank. Top ten 1 bp, to thirtieth 3 bp, the rest 8 bp."""
    rank = med.rank(axis=1, ascending=False)
    return pd.DataFrame(np.select([rank <= 10, rank <= 30], [1.0, 3.0], 8.0), index=med.index, columns=med.columns)


def fee_bp(growth: pd.Series, columns, standard: bool = False) -> pd.Series:
    """A market outside growth mode pays the standard rate. standard=True is the stress of growth mode ending everywhere. Each market's growth mode history is not public, so today's status is applied to all dates."""
    g = growth.reindex(columns).eq(True)
    return pd.Series(np.where(g & (not standard), GROWTH_TAKER_BP, STANDARD_TAKER_BP), index=columns)


def _held_funding(H: pd.DataFrame, a: pd.Timestamp, b: pd.Timestamp) -> pd.Series:
    """Funding paid by one long unit from time a to time b. The payment at a itself came before the position existed."""
    return H[(H.index > a) & (H.index <= b)].sum()


def _daily(rows: Dict[pd.Timestamp, float]) -> pd.Series:
    """A trade's return on its exit date with flat days at zero, so these books face the same gates as the daily ones."""
    if not rows:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    r = pd.Series(rows).sort_index()
    return r.reindex(pd.date_range(r.index[0], r.index[-1], freq="D"), fill_value=0.0)


def weekend_fade(d: Dict[str, object], sign: float = -1.0, stale_info: bool = False, cost_mult: float = 1.0, standard_fee: bool = False, rng: Optional[np.random.Generator] = None, skip_holidays: bool = False,
                 delist_exit: bool = False) -> Tuple[pd.Series, int]:
    """Cluster 62. Against the weekend's move, from before the first market reopens on Sunday until after the last has on Monday.
    A row in H4 is stamped with its bar's open, so its close is the price 4 hours later."""
    C = d["H4"][[c for c in d["H4"].columns if c.startswith("xyz:")]]
    P, H = d["P"], d["H"]
    med, vol = median_usd(d["Q"]), np.log(P).diff().rolling(30, min_periods=10).std()
    slip = slip_bp(med)
    fee = fee_bp(d["growth"], C.columns, standard_fee)
    rows, trades = {}, 0
    for s in pd.date_range(C.index[0].floor("D"), C.index[-1].floor("D"), freq="W-SUN"):
        ref, info, entry, exit_ = s - 28 * HOUR, s + (12 if stale_info else 16) * HOUR, s + 16 * HOUR, s + 24 * HOUR     # prices at Sat 00:00, Sun 20:00 (or 16:00), Sun 20:00, Mon 04:00 UTC
        fri = s - pd.Timedelta(days=2)
        if not all(t in C.index for t in (ref, info, entry, exit_)) or fri not in med.index:
            continue
        if skip_holidays and s + pd.Timedelta(days=1) in US_HOLIDAY_MONDAYS:                 # cluster 73: US stocks do not reopen inside the window
            continue
        got = fade_event(C, H, med, vol, slip, fee, ref, info, entry, exit_, fri, sign=sign, rng=rng, cost_mult=cost_mult,
                         delist_exit=delist_exit, live=d.get("live"))
        if got is None:
            continue
        rows[s + pd.Timedelta(days=1)] = got[0]
        trades += got[1]
    return _daily(rows), trades


def fade_event(C: pd.DataFrame, H: pd.DataFrame, med: pd.DataFrame, vol: pd.DataFrame, slip: pd.DataFrame, fee: pd.Series, ref: pd.Timestamp,
               info: pd.Timestamp, entry: pd.Timestamp, exit_: pd.Timestamp, known_day: pd.Timestamp, sign: float = -1.0,
               rng: Optional[np.random.Generator] = None, cost_mult: float = 1.0, delist_exit: bool = False, live=None,
               move: Optional[pd.Series] = None, legs_out: Optional[dict] = None) -> Optional[Tuple[float, int]]:
    """weekend_fade's arithmetic for one closure, at one times capital: against the move from `ref` to `info` where it is FADE_MIN_MOVE or
    more, in at `entry` and out at `exit_` (4-hour stamps, each the bar's open), inverse volatility, the entry side at twice the slippage,
    funding charged; volume and volatility as known on `known_day`. Returns (return, trades), or None when nothing trades or, with
    delist_exit, when a stop is not yet confirmed and the closure must wait. Factored out of weekend_fade on 2026-11-20 so that cluster
    `holiday_fade` runs this arithmetic itself rather than a copy; weekend_fade's numbers are unchanged.
    move: the signal per market in place of log(C[info] / C[ref]) (2026-11-21, `fade_residual`: the move net of BTC's); None, the default, is
    weekend_fade's own. legs_out: a dict that, when given, receives "legs", one row per traded market with its side, weight, the return of one
    long unit net of the funding it pays (`u`) and its cost per unit of notional (`cost`), so that ret = sum(w * (side * u - cost)); the
    studies `fade_cross_only` and `fade_index_hedged` resize these legs. Neither argument changes anything when left out (tested)."""
    move = np.log(C.loc[info] / C.loc[ref]) if move is None else move.reindex(C.columns)
    known = med.loc[known_day].reindex(C.columns).ge(MIN_USD) & vol.loc[known_day].reindex(C.columns).gt(0) & C.loc[entry].notna()
    no_exit = C.loc[exit_].isna() & ~C.loc[C.index >= exit_].notna().any()       # no price at the exit or after it
    if delist_exit and (no_exit & known & move.abs().ge(FADE_MIN_MOVE)).any():
        # HL_EDGE 95: a stop is confirmed when the newest bar of any market is STOP_CONFIRM_H past the exit, or the market is delisted
        # (universe.json); otherwise the bar may just be late, and this weekend waits for the next run
        confirmed = no_exit & ((C.index.max() >= exit_ + STOP_CONFIRM_H * HOUR)
                               | (~C.columns.isin(list(live)) if live is not None else False))
        if (no_exit & ~confirmed & known & move.abs().ge(FADE_MIN_MOVE)).any():
            return None
    stopped = no_exit
    known &= C.loc[exit_].notna() | (stopped if delist_exit else False)       # research: entered only if the exit price exists (hindsight)
    go = known & move.abs().ge(FADE_MIN_MOVE)
    if not go.any():
        return None
    names = go[go].index
    side = pd.Series(rng.choice([-1.0, 1.0], len(names)), index=names) if rng is not None else sign * np.sign(move[names])
    w = 1 / vol.loc[known_day, names]
    w = w / w.sum()
    cost = (fee[names] * 2 + slip.loc[known_day, names] * 3) * 1e-4 * cost_mult      # the Sunday side crosses a weekend book, so it pays twice the slippage
    fund = _held_funding(H, entry + 4 * HOUR, exit_ + 4 * HOUR).reindex(names).fillna(0.0)
    out_px = C.loc[exit_, names]
    if delist_exit and out_px.isna().any():            # HL_EDGE 95: closed at the last price before the data stopped, plus slip_bp's max
        gone = out_px.isna()
        last = C.loc[(C.index > entry) & (C.index < exit_), names].ffill()
        out_px = out_px.fillna(last.iloc[-1] if len(last) else C.loc[entry, names]).fillna(C.loc[entry, names])
        cost = cost + gone.astype(float) * XYZ_DELIST_PENALTY_BP * 1e-4 * cost_mult
    ret = side * (out_px / C.loc[entry, names] - 1) - side * fund - cost
    if legs_out is not None:
        legs_out["legs"] = pd.DataFrame({"side": side.astype(float), "w": w, "u": out_px / C.loc[entry, names] - 1 - fund, "cost": cost})
    return float((w * ret).sum()), 2 * len(names)


def night_fade(d: Dict[str, object], stale_info: bool = False, cost_mult: float = 1.0, standard_fee: bool = False, rng: Optional[np.random.Generator] = None, names=NIGHT_LOCAL) -> Tuple[pd.Series, int]:
    """Cluster 68. Against the move made while the home exchange is shut, from before the first of them opens until after the last has. Monday to Thursday nights: Sunday night is weekend_fade's."""
    C = d["H4"][[c for c in names if c in d["H4"].columns]]
    if not C.shape[1]:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([])), 0
    P, H = d["P"], d["H"]
    med, vol = median_usd(d["Q"]), np.log(P).diff().rolling(30, min_periods=10).std()
    slip = slip_bp(med)
    fee = fee_bp(d["growth"], C.columns, standard_fee)
    rows, trades = {}, 0
    for day in pd.date_range(C.index[0].floor("D"), C.index[-1].floor("D"), freq="D"):
        if day.dayofweek > 3:
            continue
        entry, exit_, known = day + 16 * HOUR, day + 24 * HOUR, day - pd.Timedelta(days=1)       # prices at 20:00 and 04:00 the next morning, with daily figures through the last finished day
        early, late = day + 8 * HOUR, day + 12 * HOUR                                            # prices at 12:00 and 16:00
        if not all(t in C.index for t in (entry, exit_, early, late)) or known not in med.index:
            continue
        ref = C.loc[early].copy()
        japan = [c for c in NIGHT_LATE_CLOSE if c in C.columns]
        ref[japan] = C.loc[late, japan]
        move = np.log(C.loc[late if stale_info else entry] / ref)
        ok = med.loc[known].reindex(C.columns).ge(MIN_USD) & vol.loc[known].reindex(C.columns).gt(0) & C.loc[entry].notna() & C.loc[exit_].notna() & move.abs().ge(FADE_MIN_MOVE)
        if not ok.any():
            continue
        live = ok[ok].index
        side = pd.Series(rng.choice([-1.0, 1.0], len(live)), index=live) if rng is not None else -np.sign(move[live])
        w = 1 / vol.loc[known, live]
        w = w / w.sum()
        cost = (fee[live] * 2 + slip.loc[known, live] * 3) * 1e-4 * cost_mult               # the evening side crosses a closed-session book, so it pays twice the slippage
        fund = _held_funding(H, entry + 4 * HOUR, exit_ + 4 * HOUR).reindex(live).fillna(0.0)
        ret = side * (C.loc[exit_, live] / C.loc[entry, live] - 1) - side * fund - cost
        rows[day + pd.Timedelta(days=1)] = float((w * ret).sum())
        trades += 2 * len(live)
    return _daily(rows), trades


def fade_legs(d: Dict[str, object], s: pd.Timestamp) -> pd.DataFrame:
    """One weekend's positions as weekend_fade took them, from the bar at entry. For the cost check."""
    return fade_from_prices(d, s, d["H4"].loc[s + 16 * HOUR])


def fade_from_prices(d: Dict[str, object], s: pd.Timestamp, prices: pd.Series) -> pd.DataFrame:
    """Side, share of the book and assumed slippage. The move runs from Friday's reference to these prices, which may be live ones."""
    C = d["H4"][[c for c in d["H4"].columns if c.startswith("xyz:")]]
    med, vol = median_usd(d["Q"]), np.log(d["P"]).diff().rolling(30, min_periods=10).std()
    fri, ref = s - pd.Timedelta(days=2), s - 28 * HOUR
    now_px = prices.reindex(C.columns).astype(float)
    # Lane F, F-11: a mid that is not finite, not positive, or more than crypto_book.MAX_MID_JUMP from the market's last closed 4-hour bar
    # before the entry is bad data, not a weekend move: that market is left out of the fade (attrs["bad_mids"] names each and why).
    from .live.crypto_book import sanitize_mids
    last = C[C.index < s + 16 * HOUR].ffill()
    ok, bad = sanitize_mids({c: v for c, v in now_px.items() if not pd.isna(v)}, last.iloc[-1] if len(last) else None)
    now_px = pd.Series(ok, dtype=float).reindex(C.columns)
    move = np.log(now_px / C.loc[ref])
    go = med.loc[fri].reindex(C.columns).ge(MIN_USD) & vol.loc[fri].reindex(C.columns).gt(0) & now_px.notna() & move.abs().ge(FADE_MIN_MOVE)
    names = go[go].index
    w = 1 / vol.loc[fri, names]
    out = pd.DataFrame({"side": -np.sign(move[names]), "w": w / w.sum(), "slip": slip_bp(med).loc[fri, names]})
    out.attrs["bad_mids"] = bad
    return out


def _snapshot(book: pd.DataFrame, at: pd.Timestamp) -> pd.DataFrame:
    """Each coin's first recorded book at or after this time."""
    b = book[pd.to_datetime(book["time"], unit="ms") >= at]
    first = b.groupby("coin")["time"].transform("min")
    return b[b["time"] == first]


def side_cost(snap: pd.DataFrame, coin: str, buying: bool, usd: float) -> float:
    """Over the mid, in bp, walking the real book. NaN if the coin has no book or the recorded depth cannot fill it."""
    from .hl_recorder import walk_cost_bp
    g = snap[snap["coin"] == coin]
    bid, ask = g[g["side"] == "B"].sort_values("level"), g[g["side"] == "A"].sort_values("level")
    if not len(bid) or not len(ask):
        return float("nan")
    mid = (bid["px"].iloc[0] + ask["px"].iloc[0]) / 2
    use = ask if buying else bid
    return walk_cost_bp(list(zip(use["px"], use["sz"])), mid, usd)


def reopen_costs(legs: pd.DataFrame, entry_book: pd.DataFrame, exit_book: pd.DataFrame, entry_at: pd.Timestamp, exit_at: pd.Timestamp, size: float) -> dict:
    """Slippage per leg against the assumption of twice slip going in and once coming out, weighted by book share. A leg with no recorded book, or too thin to fill, is counted apart and never as cheap."""
    enter, leave = _snapshot(entry_book, entry_at), _snapshot(exit_book, exit_at)
    rows = []
    for coin, x in legs.iterrows():
        usd = float(x["w"] * size)
        rows.append({"w": x["w"], "real": side_cost(enter, coin, x["side"] > 0, usd) + side_cost(leave, coin, x["side"] < 0, usd), "assumed": 3 * x["slip"]})
    t = pd.DataFrame(rows)
    seen = t[t["real"].notna()]
    return {"size": size, "legs": len(t), "measured": len(seen), "weight_measured": float(seen["w"].sum()),
            "real_bp": float((seen["real"] * seen["w"]).sum() / seen["w"].sum()) if len(seen) else float("nan"),
            "assumed_bp": float((seen["assumed"] * seen["w"]).sum() / seen["w"].sum()) if len(seen) else float("nan")}


def report_costs(sunday: Optional[str] = None, tape: Path = Path("data/hl/tape")) -> None:
    d = load()
    s = pd.Timestamp(sunday) if sunday else d["H4"].index[-1].floor("D") - pd.Timedelta(days=(d["H4"].index[-1].dayofweek + 1) % 7)
    legs = fade_legs(d, s)
    entry_at, exit_at = s + 20 * HOUR, s + 28 * HOUR
    read = lambda t: read_path(hour_path(tape, "book", t.strftime("%Y-%m-%d"), t.strftime("%H")))
    book_in, book_out = read(entry_at), read(exit_at)
    print(f"weekend of {s.date()}: {len(legs)} legs")
    for size in (10_000.0, 50_000.0, 100_000.0, 250_000.0):
        r = reopen_costs(legs, book_in, book_out, entry_at, exit_at, size)
        print(f"  ${size:>9,.0f}: measured {r['measured']}/{r['legs']} legs, {r['weight_measured']:.0%} of the book. Slippage in and out {r['real_bp']:.1f} bp against {r['assumed_bp']:.1f} assumed, before fees")


def _bar_funding(H: pd.DataFrame, index: pd.DatetimeIndex) -> pd.DataFrame:
    """Funding over each 4-hour bar. A bar stamped with its open holds the 4 payments after it."""
    if not len(H):
        return pd.DataFrame(0.0, index=index, columns=H.columns)
    return H.groupby((H.index - HOUR).floor("4h")).sum().reindex(index).fillna(0.0)


def _to_days(rows: Dict[pd.Timestamp, float]) -> pd.Series:
    if not rows:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    r = pd.Series(rows).sort_index()
    return r.groupby(r.index.floor("D")).sum().asfreq("D", fill_value=0.0)


def twin_gap(d: Dict[str, object], delay: int = 1, cost_mult: float = 1.0, standard_fee: bool = False, rng: Optional[np.random.Generator] = None) -> Tuple[pd.Series, int]:
    """Cluster 70. One asset listed twice: short the rich listing and long the cheap one when their price ratio leaves its 30-day median, until it returns. The ratio's median carries the share ratio and slow currency moves.
    Each decision is made on one bar's close and filled at the next, so a stray last print cannot be both signal and fill."""
    C = d["H4"]
    F = _bar_funding(d["H"], C.index)
    pairs = [p for p in list(TWINS) + pairs_of(C.columns) if p[0] in C.columns and p[1] in C.columns]
    gap = {}
    for a, b in dict.fromkeys(pairs):
        g = np.log(C[a] / C[b])
        gap[(a, b)] = (g - g.rolling(TWIN_BASE_BARS, min_periods=60).median().shift(1)).to_numpy()
    med = median_usd(d["Q"]).reindex(C.index, method="ffill").shift(6)                   # a day's figures are known only once it has closed
    slip = slip_bp(median_usd(d["Q"])).reindex(C.index, method="ffill").shift(6)
    fee = fee_bp(d["growth"], C.columns, standard_fee)
    size = 1 / GAP_PAIRS / GAP_CAPITAL
    pos: Dict[Tuple[str, str], Tuple[float, int]] = {}
    rows, trades = {}, 0
    closes = {c: C[c].to_numpy() for c in C.columns}
    for i in range(1, len(C)):
        t, ret = C.index[i], 0.0
        for x_, (side, _) in pos.items():
            a, b = x_
            ra, rb = closes[a][i] / closes[a][i - 1] - 1, closes[b][i] / closes[b][i - 1] - 1
            if np.isfinite(ra) and np.isfinite(rb):
                ret += size * side * (ra - rb - F.at[t, a] + F.at[t, b])
        seen = i - delay
        leg = lambda x_: (fee[x_[0]] + fee[x_[1]] + 2 * (slip.at[t, x_[0]] + slip.at[t, x_[1]])) * 1e-4 * cost_mult * size    # both sides pay twice the slippage: these gaps open when a book is thin
        for x_ in list(pos):
            side, opened = pos[x_]
            g = gap[x_][seen] if seen >= 0 else np.nan
            if not np.isfinite(closes[x_[0]][i]) or not np.isfinite(closes[x_[1]][i]) or not np.isfinite(g) or abs(g) <= TWIN_LEAVE or np.sign(g) == side or i - opened >= TWIN_MAX_BARS:
                ret -= leg(x_)
                del pos[x_]
                trades += 2
        if seen >= 0:
            found = []
            for x_ in gap:
                g = gap[x_][seen]
                if x_ in pos or not np.isfinite(g) or abs(g) < TWIN_ENTER:
                    continue
                if not (med.at[t, x_[0]] >= GAP_MIN_USD and med.at[t, x_[1]] >= GAP_MIN_USD and np.isfinite(closes[x_[0]][i]) and np.isfinite(closes[x_[1]][i])):
                    continue
                found.append((abs(g), x_, g))
            for _, x_, g in sorted(found, key=lambda q: -q[0])[:max(GAP_PAIRS - len(pos), 0)]:
                side = float(rng.choice([-1.0, 1.0])) if rng is not None else -float(np.sign(g))
                pos[x_] = (side, i)
                ret -= leg(x_)
                trades += 2
        if ret != 0.0 or pos:
            rows[t] = ret
    return _to_days(rows), trades


def lever_gap(d: Dict[str, object], delay: int = 1, cost_mult: float = 1.0, standard_fee: bool = False, rng: Optional[np.random.Generator] = None) -> Tuple[pd.Series, int]:
    """Cluster 71. A leveraged ETF against its multiple of the underlying. When the pair has drifted apart over the last 24 hours, trade the drift back for the next 24, at one times capital across three pairs."""
    C = d["H4"]
    F = _bar_funding(d["H"], C.index)
    live = [p for p in LEVERED if p[0] in C.columns and p[1] in C.columns]
    med = median_usd(d["Q"]).reindex(C.index, method="ffill").shift(6)
    slip = slip_bp(median_usd(d["Q"])).reindex(C.index, method="ffill").shift(6)
    fee = fee_bp(d["growth"], C.columns, standard_fee)
    rows, trades = {}, 0
    for lev, und, k in live:
        la, ua = np.log(C[lev]).diff(), np.log(C[und]).diff()
        drift = (la - k * ua).rolling(LEVER_BARS, min_periods=LEVER_BARS).sum().to_numpy()
        ra, rb = C[lev].pct_change(fill_method=None).to_numpy(), C[und].pct_change(fill_method=None).to_numpy()
        wl, wu = 1 / (1 + k) / len(LEVERED), k / (1 + k) / len(LEVERED)
        side, opened = 0.0, -1
        for i in range(1, len(C)):
            t = C.index[i]
            ret = 0.0
            if side:
                if np.isfinite(ra[i]) and np.isfinite(rb[i]):
                    ret += side * (wl * (ra[i] - F.at[t, lev]) - wu * (rb[i] - F.at[t, und]))
                if i - opened >= LEVER_BARS or not np.isfinite(ra[i]) or not np.isfinite(rb[i]):
                    ret -= (wl * (fee[lev] + slip.at[t, lev]) + wu * (fee[und] + slip.at[t, und])) * 1e-4 * cost_mult
                    side = 0.0
                    trades += 2
            seen = i - delay
            if not side and seen >= 0 and np.isfinite(drift[seen]) and abs(drift[seen]) >= LEVER_ENTER and np.isfinite(C[lev].iat[i]) and np.isfinite(C[und].iat[i]) and med.at[t, lev] >= GAP_MIN_USD and med.at[t, und] >= GAP_MIN_USD:
                side = float(rng.choice([-1.0, 1.0])) if rng is not None else -float(np.sign(drift[seen]))
                opened = i
                ret -= (wl * (fee[lev] + slip.at[t, lev]) + wu * (fee[und] + slip.at[t, und])) * 1e-4 * cost_mult
                trades += 2
            if ret:
                rows[t] = rows.get(t, 0.0) + ret
    return _to_days(rows), trades


def premium_fade(d: Dict[str, object], delay: int = 0, cost_mult: float = 1.0, standard_fee: bool = False, rng: Optional[np.random.Generator] = None) -> Tuple[pd.Series, int]:
    """Cluster 72. While external prices run, the oracle is fair value and the premium is how far this market has left it. Go against a premium of 10 bp or more, one 4-hour bar at a time, among the 20 most traded markets.
    The premium for an hour is published at that hour's end, so it is known at the bar's close."""
    names = [c for c in d["H4"].columns if c.startswith("xyz:") and c in d.get("PREM", pd.DataFrame()).columns]
    C = d["H4"][names]
    if not names:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([])), 0
    close_at = C.index + 4 * HOUR
    prem = d["PREM"][names].reindex(close_at).set_axis(C.index)
    F = _bar_funding(d["H"], C.index)
    med = median_usd(d["Q"]).reindex(C.index, method="ffill").shift(6)
    rank = med[names].rank(axis=1, ascending=False)
    slip = slip_bp(median_usd(d["Q"])).reindex(C.index, method="ffill").shift(6)
    vol = np.log(d["P"]).diff().rolling(30, min_periods=10).std().reindex(C.index, method="ffill").shift(6)
    fee = fee_bp(d["growth"], C.columns, standard_fee)
    rows, trades = {}, 0
    for i in range(1 + delay, len(C) - 1):
        t = C.index[i]
        when = close_at[i]
        monday_start = when.dayofweek == 0 and when.hour < 4
        if when.dayofweek > 4 or monday_start or (when.dayofweek == 4 and when.hour >= 20):        # external prices run from about Monday 01:00 to Saturday 00:00 UTC. A trade must be out before then
            continue
        seen = prem.iloc[i - delay]
        go = seen.abs().ge(PREMIUM_ENTER) & med.loc[t, names].ge(MIN_USD) & rank.loc[t].le(PREMIUM_TOP) & vol.loc[t, names].gt(0) & C.iloc[i].notna() & C.iloc[i + 1].notna()
        if not go.any():
            continue
        live = go[go].index
        side = pd.Series(rng.choice([-1.0, 1.0], len(live)), index=live) if rng is not None else -np.sign(seen[live])
        w = 1 / vol.loc[t, live]
        w = w / w.sum()
        nxt = C.index[i + 1]
        ret = side * (C.iloc[i + 1][live] / C.iloc[i][live] - 1 - F.loc[nxt, live]) - (fee[live] + slip.loc[t, live]) * 2e-4 * cost_mult
        rows[nxt] = float((w * ret).sum())
        trades += 2 * len(live)
    return _to_days(rows), trades


def overnight(d: Dict[str, object], window: str = "night", cost_mult: float = 1.0, standard_fee: bool = False, coins=INDICES) -> Tuple[pd.Series, int]:
    """Cluster 63. Long the two index perps while the US cash market is shut, Monday night to Friday morning.
    window: "night" holds 20:00 to 12:00 UTC, "late" enters one bar later, "day" is the hours left out."""
    C, H = d["H4"], d["H"]
    names = [c for c in coins if c in C.columns]
    slip = slip_bp(median_usd(d["Q"]))
    fee = fee_bp(d["growth"], C.columns, standard_fee)
    rows, trades = {}, 0
    start_h, hold_h = {"night": (16, 16), "late": (20, 12), "day": (8, 8)}[window]      # bar opens, so the prices are 4 hours later
    for day in pd.date_range(C.index[0].floor("D"), C.index[-1].floor("D"), freq="D"):
        if (day.dayofweek > 3 and window != "day") or day.dayofweek > 4:
            continue
        entry, exit_ = day + start_h * HOUR, day + (start_h + hold_h) * HOUR
        known = day - pd.Timedelta(days=1)
        if entry not in C.index or exit_ not in C.index or known not in slip.index:
            continue
        live = [c for c in names if pd.notna(C.at[entry, c]) and pd.notna(C.at[exit_, c])]
        if not live:
            continue
        fund = _held_funding(H, entry + 4 * HOUR, exit_ + 4 * HOUR).reindex(live).fillna(0.0)
        ret = C.loc[exit_, live] / C.loc[entry, live] - 1 - fund - (fee[live] + slip.loc[known, live]) * 2e-4 * cost_mult
        rows[exit_.floor("D")] = float(ret.mean())
        trades += 2 * len(live)
    return _daily(rows), trades


def held(d: Dict[str, object], coins=INDICES) -> pd.Series:
    """The overnight test's control: the same markets simply held, funding paid, with no trading cost."""
    names = [c for c in coins if c in d["P"].columns]
    r = d["P"][names].pct_change(fill_method=None) - d["F"][names].fillna(0.0).where(d["P"][names].notna())
    return r.mean(axis=1).dropna()


def carry_weights(d: Dict[str, object], delay: int = 0, rng: Optional[np.random.Generator] = None, flip: bool = False,
                  delist_exit: bool = False) -> pd.DataFrame:
    """Cluster 64. Monday's close: long the lowest 7-day funding, short the highest, among the 40 most traded xyz markets. flip is cluster 66, the opposite side."""
    P, Q, F = d["P"], d["Q"], d["F"]
    xyz = [c for c in P.columns if c.startswith("xyz:")]
    med = median_usd(Q)[xyz]
    elig = med.ge(MIN_USD) & med.rank(axis=1, ascending=False).le(CARRY_TOP)
    sig = (1.0 if flip else -1.0) * F[xyz].rolling(7, min_periods=5).mean()
    if rng is not None:
        sig = pd.DataFrame(rng.standard_normal(sig.shape), index=sig.index, columns=sig.columns).where(sig.notna())
    vol = np.log(P[xyz]).diff().rolling(30, min_periods=10).std()
    vol = vol.where(vol > 0)
    w = (balanced(sig.where(elig), CARRY_MIN_NAMES) / vol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div(w.abs().sum(axis=1).replace(0, np.nan), axis=0)
    monday = pd.Series(P.index.dayofweek == 0, index=P.index)
    w = w.where(monday, np.nan).ffill().fillna(0.0).shift(delay).fillna(0.0)
    if delist_exit:                                         # forward (HL_EDGE 95): only today's price is known; carry() charges the stop
        return w.where(P[xyz].notna(), 0.0)
    return w.where(P[xyz].shift(-1).notna(), 0.0)          # research: no position into a day with no price, read with hindsight


def combine(core: pd.Series, fade: pd.Series, exposure: float) -> pd.Series:
    """Cluster 67, on the days pm_core has a return. A weekend with no fade is simply a day of the core at its share."""
    return CORE_SHARE * core + exposure * fade.reindex(core.index).fillna(0.0)


def stack_return(core: pd.Series, fade: pd.Series, reserve_rate: float = 0.05) -> pd.Series:
    """Cluster 69. pm_core is half carry book and half hedge, so twice it holds each at full size, and the fade comes on top, less interest on its margin."""
    return 2.0 * core + fade.reindex(core.index).fillna(0.0) - STACK_RESERVE * reserve_rate / 365


def stack_guard(core: pd.Series, fade: pd.Series, reserve_rate: float = 0.05) -> pd.Series:
    """Cluster 74. full_stack, with each sleeve cut in proportion to its own drawdown through the prior day. A sleeve keeps its paper record while cut, so it can earn its way back."""
    fades = fade.reindex(core.index).fillna(0.0)
    cost = STACK_RESERVE * reserve_rate / 365
    eq_c, peak_c, eq_f, peak_f, out = 1.0, 1.0, 1.0, 1.0, []
    for c, f in zip((2.0 * core).to_numpy(), fades.to_numpy()):
        out.append(c * max(0.0, 1 - (1 - eq_c / peak_c) / GUARD_CORE_DD) + f * max(0.0, 1 - (1 - eq_f / peak_f) / GUARD_FADE_DD) - cost)
        eq_c *= 1 + c
        eq_f *= 1 + f
        peak_c, peak_f = max(peak_c, eq_c), max(peak_f, eq_f)
    return pd.Series(out, index=core.index)


def carry(d: Dict[str, object], delay: int = 0, cost_mult: float = 1.0, standard_fee: bool = False, rng: Optional[np.random.Generator] = None, flip: bool = False,
          delist_exit: bool = False) -> Tuple[pd.Series, int]:
    """delist_exit (HL_EDGE 95, the forward record's setting): a held market whose data stops is closed on the first day without it, at its
    last price, at that day's cost plus XYZ_DELIST_PENALTY_BP; research leaves it False, the backtest as it was."""
    w = carry_weights(d, delay, rng, flip, delist_exit)
    P, F = d["P"][w.columns], d["F"][w.columns]
    was, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    fee = fee_bp(d["growth"], w.columns, standard_fee)
    cost = (change * (slip_bp(median_usd(d["Q"]))[w.columns] + fee) * 1e-4 * cost_mult).sum(axis=1)
    if delist_exit:
        from .hl_edge import delist_penalty
        cost = cost + delist_penalty(was, P, XYZ_DELIST_PENALTY_BP) * cost_mult
    net = (was * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - (was * F.fillna(0.0)).sum(axis=1) - cost
    live = was.abs().sum(axis=1) > 0
    return (net[live.idxmax():] if live.any() else net.iloc[:0]), int((change > 0).sum().sum())


def pairs_of(columns) -> List[Tuple[str, str]]:
    """Every pair of one underlying on two dexes."""
    by: Dict[str, List[str]] = {}
    for c in columns:
        by.setdefault(c.split(":")[-1], []).append(c)
    return [(v[i], v[j]) for v in by.values() for i in range(len(v)) for j in range(i + 1, len(v))]


def dex_gap(d: Dict[str, object], delay: int = 0, cost_mult: float = 1.0, standard_fee: bool = False) -> Tuple[pd.Series, int]:
    """Cluster 65. One underlying on two dexes: short the one paying more funding, long the other. Both legs on this venue, each margined apart."""
    P, HI, LO = d["P"], d["HI"], d["LO"]
    F = d["F"].fillna(0.0)
    med = median_usd(d["Q"])
    fee = fee_bp(d["growth"], P.columns, standard_fee)
    pairs = pairs_of(P.columns)
    gap = {x: (F[x[0]] - F[x[1]]).where(P[x[0]].notna() & P[x[1]].notna()).rolling(7, min_periods=7).mean() * 365 for x in pairs}
    same = {x: np.log(P[x[0]] / P[x[1]]).abs().rolling(30, min_periods=30).median() for x in pairs}
    slip = lambda c: 3.0 if c.startswith("xyz:") else 8.0
    side_cost = lambda x: (fee[x[0]] + fee[x[1]] + slip(x[0]) + slip(x[1])) * 1e-4 * cost_mult
    size = 1 / GAP_PAIRS / GAP_CAPITAL
    pos: Dict[Tuple[str, str], Tuple[float, float, float]] = {}    # pair -> side of the first leg, and each leg's price at the last margin reset
    rows, trades = {}, 0
    days = P.index
    for i in range(1, len(days)):
        day, prev = days[i], days[i - 1]
        ret = 0.0
        for x, (side, r0, r1) in list(pos.items()):                # the position from the last close earns today
            a, b = P.at[day, x[0]], P.at[day, x[1]]
            if pd.isna(a) or pd.isna(b):
                continue
            ret += size * (side * (a / P.at[prev, x[0]] - 1) - side * (b / P.at[prev, x[1]] - 1) - side * (F.at[day, x[0]] - F.at[day, x[1]]))
            first = HI.at[day, x[0]] / r0 - 1 if side < 0 else 1 - LO.at[day, x[0]] / r0
            second = HI.at[day, x[1]] / r1 - 1 if side > 0 else 1 - LO.at[day, x[1]] / r1
            if max(first, second) > GAP_LIQ_MOVE:                  # a leg lost its margin before the hourly monitor could top it up
                ret -= GAP_LIQ_LOSS / GAP_PAIRS
                pos[x] = (side, a, b)
        if i >= delay:
            at = days[i - delay]
            want = {}
            for x in pairs:
                g, px = gap[x].get(at), same[x].get(at)
                if pd.isna(g) or pd.isna(px) or px >= GAP_MAX_PRICE_GAP or not (med.at[at, x[0]] >= GAP_MIN_USD and med.at[at, x[1]] >= GAP_MIN_USD):
                    continue
                holding_it = x in pos and np.sign(g) == -pos[x][0] and abs(g) >= GAP_LEAVE
                if abs(g) >= GAP_ENTER or holding_it:
                    want[x] = abs(g)
            keep = sorted(want, key=lambda x: (x not in pos, -want[x]))[:GAP_PAIRS]     # what is held stays, and the widest gaps fill what is left
            for x in [p for p in pos if p not in keep or np.sign(gap[p][at]) == pos[p][0]]:
                ret -= size * side_cost(x)
                del pos[x]
                trades += 2
            for x in keep:
                if x not in pos and pd.notna(P.at[day, x[0]]) and pd.notna(P.at[day, x[1]]):
                    pos[x] = (-float(np.sign(gap[x][at])), P.at[day, x[0]], P.at[day, x[1]])
                    ret -= size * side_cost(x)
                    trades += 2
        rows[day] = ret
    r = pd.Series(rows)
    active = r[r != 0.0]
    return (r[active.index[0]:] if len(active) else r.iloc[:0]), trades


def passes_dev(base: float, late: float, double: float, control: float) -> bool:
    return base > DEV_SHARPE and late > 0 and double > 0 and control <= 0


def passes_overnight_dev(base: float, late: float, double: float, simply_held: float) -> bool:
    return base > DEV_SHARPE and late > 0 and double > 0 and base > simply_held


def survives(base: float, late: float, double: float) -> bool:
    return base > HOLD_SHARPE and late > 0 and double > 0


def _slice(r: pd.Series, holdout: bool) -> pd.Series:
    return r[HOLD_START:HOLD_END] if holdout else r[:DEV_END]


def tests(d: Dict[str, object]) -> Dict[str, dict]:
    """Each book, late, at double cost and at standard fees. Cluster 65 has its own whole-record rule and runs apart."""
    return {
        "weekend_fade": {"base": weekend_fade(d), "late": weekend_fade(d, stale_info=True)[0], "double": weekend_fade(d, cost_mult=2.0)[0], "standard": weekend_fade(d, standard_fee=True)[0],
                         "control": lambda seed: weekend_fade(d, rng=np.random.default_rng(seed))[0]},
        "night_fade": {"base": night_fade(d), "late": night_fade(d, stale_info=True)[0], "double": night_fade(d, cost_mult=2.0)[0], "standard": night_fade(d, standard_fee=True)[0],
                       "control": lambda seed: night_fade(d, rng=np.random.default_rng(seed))[0]},
        "overnight": {"base": overnight(d), "late": overnight(d, "late")[0], "double": overnight(d, cost_mult=2.0)[0], "standard": overnight(d, standard_fee=True)[0], "held": held(d), "day": overnight(d, "day")[0]},
        "xyz_carry": {"base": carry(d), "late": carry(d, delay=1)[0], "double": carry(d, cost_mult=2.0)[0], "standard": carry(d, standard_fee=True)[0],
                      "control": lambda seed: carry(d, rng=np.random.default_rng(seed))[0]},
        "xyz_crowd": {"base": carry(d, flip=True), "late": carry(d, delay=1, flip=True)[0], "double": carry(d, cost_mult=2.0, flip=True)[0], "standard": carry(d, standard_fee=True, flip=True)[0],
                      "control": lambda seed: carry(d, rng=np.random.default_rng(seed), flip=True)[0]},
    }


def _judge(name: str, t: dict, holdout: bool) -> bool:
    size = (lambda x: vol_target(x, TARGET_VOL, 365)) if name in ("xyz_carry", "xyz_crowd") else (lambda x: x)      # only this book holds all the time. The others are shown at one times capital per trade
    cut = lambda x: _slice(size(x), holdout)
    r, n = cut(t["base"][0]), t["base"][1]
    if len(r) < 2:
        print(f"{name}: no data in this period", flush=True)
        return False
    base, late, double, standard = sharpe(r, 365), sharpe(cut(t["late"]), 365), sharpe(cut(t["double"]), 365), sharpe(cut(t["standard"]), 365)
    _show(f"{name} {'HOLDOUT' if holdout else 'dev'}", report(r, n))
    print(f"{'':26s} active periods {int((r != 0).sum())}, late SR {late:5.2f}, double cost SR {double:5.2f}, standard fee SR {standard:5.2f}, worst {r.min():.2%}, total {(1 + r).prod() - 1:+.2%}", flush=True)
    if holdout:
        ok = survives(base, late, double)
        print(f"{'':26s} {'SURVIVES' if ok else 'fails its holdout'}", flush=True)
        return ok
    if name == "overnight":
        always, day = sharpe(cut(t["held"]), 365), sharpe(cut(t["day"]), 365)
        ok = passes_overnight_dev(base, late, double, always)
        print(f"{'':26s} simply held SR {always:5.2f}, the hours left out SR {day:5.2f}", flush=True)
    else:
        sims = [sharpe(cut(t["control"](seed)), 365) for seed in range(30)]
        print(f"{'':26s} random control mean {np.mean(sims):.2f}, sd {np.std(sims):.2f}, best {np.max(sims):.2f}", flush=True)
        ok = passes_dev(base, late, double, float(np.mean(sims)))
    print(f"{'':26s} {'PASSES development' if ok else 'fails development: holdout stays locked'}", flush=True)
    return ok


def run(open_holdout: Optional[str] = None) -> Dict[str, bool]:
    d = load()
    print(f"{d['P'].shape[1]} markets, {d['P'].index[0].date()} to {d['P'].index[-1].date()}", flush=True)
    t = tests(d)
    out = {name: _judge(name, x, False) for name, x in t.items()}
    gap, n = dex_gap(d)
    if len(gap):
        _show("dex_gap whole record", report(gap, n))
        print(f"{'':26s} a day late SR {sharpe(dex_gap(d, delay=1)[0], 365):5.2f}, double cost SR {sharpe(dex_gap(d, cost_mult=2.0)[0], 365):5.2f}, standard fee SR {sharpe(dex_gap(d, standard_fee=True)[0], 365):5.2f}, worst {gap.min():.2%}, from {gap.index[0].date()}", flush=True)
    else:
        print("dex_gap: no pair ever qualified", flush=True)
    if open_holdout:
        if not out.get(open_holdout):
            raise SystemExit(f"{open_holdout} did not pass development, so its holdout stays locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        if OPENED.exists() and open_holdout in OPENED.read_text(encoding="utf-8").split():
            print(f"note: {open_holdout}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write(open_holdout + "\n")
        _judge(open_holdout, t[open_holdout], True)
    return out


def run_combo() -> None:
    """Cluster 67. Every date here has been seen, so only a forward run can confirm it."""
    from .hl_multi import HOLD_END
    from .hl_pm import pm_hype
    from .hl_search2 import load_pairs
    from .hl_search3 import binance_carry_record
    bc, nb = binance_carry_record()
    h, nh, _ = pm_hype(load_pairs(quiet=True)["HYPE"], 1.0)
    d = load()
    fade, nf = weekend_fade(d)
    first = fade[fade != 0].index[0]
    core = (0.5 * bc + 0.5 * h).dropna()[first:HOLD_END]
    print(f"{core.index[0].date()} to {core.index[-1].date()}. Correlation of the fade with pm_core on the days it trades: {core.corr(fade.reindex(core.index)[fade.reindex(core.index).fillna(0) != 0]):.2f}", flush=True)
    show = lambda label, r: print(f"{label:26s} Sharpe {sharpe(r, 365):5.2f}  annual {(1 + r).prod() ** (365 / len(r)) - 1:6.1%}  max DD {(1 - (1 + r).cumprod() / (1 + r).cumprod().cummax()).max():5.1%}  worst day {r.min():.2%}", flush=True)
    show("pm_core alone", core)
    _show("  gates", report(core, nb + nh))
    half = fade - fade.where(fade != 0).mean() / 2                  # half of the average weekend's edge gone, on trading weekends only
    half = half.where(fade != 0, 0.0)
    for name, e in FADE_LEVELS:
        r = combine(core, fade, e)
        show(name, r)
        _show("  gates", report(r, nb + nh + nf))
        show("  half the fade's edge", combine(core, half, e))
        show("  fade at double cost", combine(core, weekend_fade(d, cost_mult=2.0)[0], e))
        show("  no fade edge at all", combine(core, (fade - fade.where(fade != 0).mean()).where(fade != 0, 0.0), e))


def run_more(open_holdout: Optional[str] = None) -> None:
    """Clusters 70 to 73. twin_gap and lever_gap are too short to split, so they are judged whole. premium_fade has a locked holdout. weekend_nh can only be confirmed forward."""
    d = load()

    def whole(name: str, fn) -> None:
        r, n = fn(d)
        if not len(r):
            print(f"{name}: never traded", flush=True)
            return
        _show(f"{name} whole record", report(r, n))
        sims = [sharpe(fn(d, rng=np.random.default_rng(seed))[0], 365) for seed in range(30)]
        print(f"{'':26s} from {r.index[0].date()}, {int((r != 0).sum())} active days, total {(1 + r).prod() - 1:+.2%}, worst {r.min():.2%}. Late SR {sharpe(fn(d, delay=2)[0], 365):5.2f}, double cost SR {sharpe(fn(d, cost_mult=2.0)[0], 365):5.2f}, standard fee SR {sharpe(fn(d, standard_fee=True)[0], 365):5.2f}. Random side mean {np.mean(sims):.2f}, sd {np.std(sims):.2f}, best {np.max(sims):.2f}", flush=True)

    whole("twin_gap", twin_gap)
    whole("lever_gap", lever_gap)
    t = {"base": premium_fade(d), "late": premium_fade(d, delay=1)[0], "double": premium_fade(d, cost_mult=2.0)[0], "standard": premium_fade(d, standard_fee=True)[0], "control": lambda seed: premium_fade(d, rng=np.random.default_rng(seed))[0]}
    ok = _judge("premium_fade", t, False)
    if open_holdout == "premium_fade":
        if not ok:
            raise SystemExit("premium_fade did not pass development, so its holdout stays locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        if OPENED.exists() and "premium_fade" in OPENED.read_text(encoding="utf-8").split():
            print("note: its holdout was opened before, so this repeats the same numbers and is not new evidence")
        with open(OPENED, "a", encoding="utf-8") as f:
            f.write("premium_fade\n")
        _judge("premium_fade", t, True)
    a, b = weekend_fade(d)[0], weekend_fade(d, skip_holidays=True)[0]
    _show("weekend_fade", report(a[a.index <= HOLD_END], weekend_fade(d)[1]))
    _show("weekend_nh, seen dates", report(b[b.index <= HOLD_END], weekend_fade(d, skip_holidays=True)[1]))


def run_stack() -> None:
    """Cluster 69. Every date has been seen, so only a forward run can confirm it."""
    from .hl_multi import HOLD_END
    from .hl_pm import liq_rise, pm_hype
    from .hl_search2 import load_pairs
    from .hl_search3 import binance_carry_record
    bc, nb = binance_carry_record()
    pair = load_pairs(quiet=True)["HYPE"]
    h, nh, c = pm_hype(pair, 1.0, rise=liq_rise(STACK_LIQ_UNITS))
    d = load()
    fade, nf = weekend_fade(d)
    first = fade[fade != 0].index[0]
    core = (0.5 * bc + 0.5 * h).dropna()[first:HOLD_END]
    r = stack_return(core, fade)

    def show(label: str, x_: pd.Series) -> None:
        eq = (1 + x_).cumprod()
        print(f"{label:34s} total {eq.iloc[-1] - 1:+8.2%}  annual {eq.iloc[-1] ** (365 / len(x_)) - 1:+8.2%}  Sharpe {sharpe(x_, 365):5.2f}  max DD {(1 - eq / eq.cummax()).max():6.2%}  worst day {x_.min():+7.2%}", flush=True)

    print(f"{core.index[0].date()} to {core.index[-1].date()}. Hedge liquidation level +{liq_rise(STACK_LIQ_UNITS):.0%}, liquidations {c['liquidations']}", flush=True)
    show("pm_core alone", core)
    show("full_stack", r)
    _show("  gates", report(r, nb + nh + nf))
    g = stack_guard(core, fade)
    show("stack_guard", g)
    _show("  gates", report(g, nb + nh + nf))
    show("  guard, no fade edge", stack_guard(core, (fade - fade.where(fade != 0).mean()).where(fade != 0, 0.0)))
    show("  guard, carry edge gone", stack_guard((0.5 * (bc - bc.mean()) + 0.5 * h).dropna()[first:HOLD_END], fade))
    mean = fade.where(fade != 0).mean()
    show("  fade at double cost", stack_return(core, weekend_fade(d, cost_mult=2.0)[0]))
    show("  half the fade's edge", stack_return(core, (fade - mean / 2).where(fade != 0, 0.0)))
    show("  no fade edge", stack_return(core, (fade - mean).where(fade != 0, 0.0)))
    show("  HYPE funding halved", stack_return((0.5 * bc + 0.5 * pm_hype(pair, 1.0, fund_mult=0.5, rise=liq_rise(STACK_LIQ_UNITS))[0]).dropna()[first:HOLD_END], fade))
    show("  carry book's edge gone", stack_return((0.5 * (bc - bc.mean()) + 0.5 * h).dropna()[first:HOLD_END], fade))
    show("  all three edges halved", stack_return((0.5 * (bc - bc.mean() / 2) + 0.5 * pm_hype(pair, 1.0, fund_mult=0.5, rise=liq_rise(STACK_LIQ_UNITS))[0]).dropna()[first:HOLD_END], (fade - mean / 2).where(fade != 0, 0.0)))


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("what", choices=["download", "run", "costs", "combo", "stack", "more"])
    a.add_argument("--open-holdout")
    a.add_argument("--sunday")
    x = a.parse_args()
    if x.what == "download":
        sys.exit(download())
    if x.what == "costs":
        sys.exit(report_costs(x.sunday))
    if x.what == "combo":
        sys.exit(run_combo())
    if x.what == "stack":
        sys.exit(run_stack())
    if x.what == "more":
        sys.exit(run_more(x.open_holdout))
    run(x.open_holdout)

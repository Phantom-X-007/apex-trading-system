"""Trial clusters 161 to 172: sharper supply signals, hacks, sectors and size. Rules are in docs/HL_EDGE.md section 24, committed before any of this ran.

python -m apex.hl_supply data                     hacks and sector lists
python -m apex.hl_supply run [--only NAME ...]    development only
python -m apex.hl_supply run --open-holdout NAME  opens the locked period, once
python -m apex.hl_supply timing_data              Fear and Greed, hashrate
python -m apex.hl_supply more [--open-holdout NAME]  clusters 167 to 172
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.error
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import eligible, load_universe
from .data.cross import _get, _put
from .data.unlocks import OUT as UNLOCKS
from .hl_angles import HL_DEV, HL_HOLD, hl_weights
from .hl_edge import TARGET_VOL
from .hl_more import Sleeve, random_sides, spike_weights
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .hl_plus import TOP, capped_book
from .hl_pool import stagger_weights
from .hl_search3 import extended_panel
from .hl_size import load_unlocks, unlock_signal
from .portfolio import vol_target

OPENED = Path("reports/hl_supply_holdouts_opened.txt")
HACKS, SECTORS = Path("data/events/hacks.parquet"), Path("data/events/sectors.json")
H = 30
LIST_TOP = 100
HACK_MIN_USD, HACK_LAG, HACK_HOLD, HACK_MIN_EVENTS = 1e6, 1, 14, 20
SECTOR_N, SECTOR_MIN_CAP, SECTOR_MIN_COINS = 60, 1e9, 5


def download_data(pause: float = 7.0) -> None:
    protos = json.loads(_get("https://api.llama.fi/protocols", timeout=90))
    sym = {str(p.get("id")): str(p.get("symbol")).upper() for p in protos if p.get("symbol") not in (None, "-", "")}
    h = json.loads(_get("https://api.llama.fi/hacks", timeout=90))
    rows = [{"date": pd.Timestamp(int(x["date"]), unit="s").floor("D"), "symbol": sym.get(str(x.get("defillamaId"))), "usd": float(x.get("amount") or 0.0), "name": x.get("name")} for x in h]
    _put(pd.DataFrame(rows), HACKS)
    print("hacks", len(rows), "with a token", sum(1 for r in rows if r["symbol"]), flush=True)
    cats = json.loads(_get("https://api.coingecko.com/api/v3/coins/categories", timeout=60))
    cats = sorted([c for c in cats if float(c.get("market_cap") or 0) >= SECTOR_MIN_CAP], key=lambda c: -float(c["market_cap"]))[:SECTOR_N]
    out: Dict[str, List[str]] = json.loads(SECTORS.read_text(encoding="utf-8")) if SECTORS.exists() else {}      # a restart carries on, as the free API limits the rate
    for c in cats:
        if c["id"] in out:
            continue
        try:
            m = json.loads(_get(f"https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&category={c['id']}&per_page=100&page=1", timeout=60))
            out[c["id"]] = sorted({x["symbol"].upper() for x in m})
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            print("skip", c["id"], type(e).__name__, flush=True)
        time.sleep(pause)
    SECTORS.parent.mkdir(parents=True, exist_ok=True)
    tmp = SECTORS.with_suffix(".tmp")
    tmp.write_text(json.dumps(out), encoding="utf-8")
    tmp.replace(SECTORS)
    print("sectors", len(out), flush=True)


def usd_signal(U: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, days: int = H) -> pd.DataFrame:
    """Cluster 161. The dollars unlocking in the next 30 days, at today's price, over a month's mean daily volume ended the day before, as a minus. How many days of trading the coming supply is."""
    u = U.where(U > 0).reindex(columns=P.columns)
    coming = (u.shift(-days) - u).reindex(P.index)
    adv = Q.rolling(30, min_periods=10).mean().shift(1)
    return -(coming * P / adv.where(adv > 0))


def ex_insider_signal(U: pd.DataFrame, I: pd.DataFrame, index: pd.DatetimeIndex, columns, days: int = H) -> pd.DataFrame:
    """Cluster 162. unlock_30 on everything but the team and private investors: airdrops, incentives and the public. A coin with no insiders named counts whole."""
    rest = U.sub(I.reindex_like(U).ffill().fillna(0.0)).where(lambda x: x > 0)
    return (-(rest.shift(-days) / rest - 1.0)).reindex(index=index, columns=columns)


def cliff_signal(U: pd.DataFrame, index: pd.DatetimeIndex, columns, days: int = H) -> pd.DataFrame:
    """Cluster 163. Only the largest single day of unlocking in the next 30 days, against what is unlocked now. Steady vesting is left out. Everything with a schedule and no step is near zero."""
    u = U.where(U > 0)
    jump = u.diff().clip(lower=0.0)
    biggest = jump.rolling(days, min_periods=1).max().shift(-days)
    return (-(biggest / u)).reindex(index=index, columns=columns)


def hack_sides(h: pd.DataFrame, index: pd.DatetimeIndex, columns, elig: pd.DataFrame, min_usd: float = HACK_MIN_USD, lag: int = HACK_LAG) -> pd.DataFrame:
    """Cluster 164. Short the coin a day after a hack of $1M or more, as news can take that long. It must be among the most liquid at that close."""
    s = pd.DataFrame(0.0, index=index, columns=columns)
    for _, r in h.iterrows():
        c = f"{r['symbol']}USDT"
        if not r["symbol"] or c not in s.columns or r["usd"] < min_usd:
            continue
        i = index.searchsorted(r["date"]) + lag
        if 0 <= i < len(index) and elig[c].iloc[i]:
            s.iat[i, s.columns.get_loc(c)] = -1.0
    return s


def sector_signal(P: pd.DataFrame, mask: pd.DataFrame, sectors: Dict[str, List[str]], min_coins: int = SECTOR_MIN_COINS) -> pd.DataFrame:
    """Cluster 165. Each sector's mean 28-day return, skipping the last day, among coins that may be traded. A coin's score is the mean over its sectors. Sector lists are today's."""
    mom = (np.log(P.shift(1)) - np.log(P.shift(28))).where(mask)
    total = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    count = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for _, syms in sectors.items():
        cols = [c for c in P.columns if str(c).replace("USDT", "") in set(syms)]
        if len(cols) < min_coins:
            continue
        m = mom[cols]
        score = m.mean(axis=1).where(m.notna().sum(axis=1) >= min_coins)
        on = m.notna().astype(float).mul(score.notna().astype(float), axis=0)
        total[cols] = total[cols].add(on.mul(score.fillna(0.0), axis=0))
        count[cols] = count[cols].add(on)
    return (total / count.where(count > 0)).where(mask)


def size_signal(U: pd.DataFrame, P: pd.DataFrame) -> pd.DataFrame:
    """Cluster 166. Minus the rough market value, unlocked tokens at the price. Long the smallest."""
    return -(U.reindex(index=P.index, columns=P.columns) * P).where(lambda x: x > 0)


FEAR, HASH = Path("data/events/fear_greed.parquet"), Path("data/events/hashrate.parquet")
FEAR_IN, FEAR_OUT = 25.0, 50.0
RIBBON_FAST, RIBBON_SLOW, RIBBON_HOLD = 30, 60, 60
MARKET_MEDIAN, MARKET_MIN = 180, 90


def download_timing() -> None:
    d = json.loads(_get("https://api.alternative.me/fng/?limit=0", timeout=60))["data"]
    _put(pd.DataFrame({"value": {pd.Timestamp(int(x["timestamp"]), unit="s").floor("D"): float(x["value"]) for x in d}}).sort_index(), FEAR)
    h = json.loads(_get("https://api.blockchain.info/charts/hash-rate?timespan=all&format=json&sampled=false", timeout=90))["values"]
    _put(pd.DataFrame({"value": {pd.Timestamp(int(x["x"]), unit="s").floor("D"): float(x["y"]) for x in h}}).sort_index(), HASH)
    print("fear", len(d), "hash", len(h), flush=True)


def blend_signal(U: pd.DataFrame, mask: pd.DataFrame, index: pd.DatetimeIndex, columns, days=(14, 30, 60, 90)) -> pd.DataFrame:
    """Cluster 169. The mean rank over each horizon, so no horizon's luck decides it."""
    from .hl_pool import rank_signal
    x = sum(rank_signal(unlock_signal(U, index, columns, n), mask) for n in days) / len(days)
    return x.where(mask & unlock_signal(U, index, columns, days[0]).notna())


def market_pressure(U: pd.DataFrame, P: pd.DataFrame, mask: pd.DataFrame, days: int = H) -> pd.Series:
    """Cluster 170. All coming unlocks among the most liquid, in dollars, over their unlocked value."""
    u = U.where(U > 0).reindex(columns=P.columns)
    coming = ((u.shift(-days) - u).reindex(P.index) * P).where(mask).sum(axis=1)
    value = (u.reindex(P.index) * P).where(mask).sum(axis=1)
    return coming / value.where(value > 0)


def below_median(x: pd.Series, n: int = MARKET_MEDIAN, m: int = MARKET_MIN) -> pd.Series:
    """Under its own median up to the day before. On while coming supply is unusually light."""
    return (x < x.rolling(n, min_periods=m).median().shift(1)).fillna(False)


def fear_on(v: pd.Series, index: pd.DatetimeIndex, enter: float = FEAR_IN, leave: float = FEAR_OUT) -> pd.Series:
    """Cluster 171. Long from extreme fear, at 25 or under, until the index is back to 50. Published at the start of the day it is stamped."""
    state, out = False, []
    x = v.reindex(index).ffill(limit=3)
    for a in x:
        if not np.isnan(a):
            state = True if a <= enter else (False if a >= leave else state)
        out.append(state)
    return pd.Series(out, index=index)


def ribbon_on(h: pd.Series, index: pd.DatetimeIndex, fast: int = RIBBON_FAST, slow: int = RIBBON_SLOW, hold: int = RIBBON_HOLD) -> pd.Series:
    """Cluster 172. Miners have been shutting off and are back: the 30-day hashrate mean crosses over the 60-day. Long for 60 days, a day late."""
    x = h.reindex(pd.date_range(h.index[0], h.index[-1])).ffill()
    a, b = x.rolling(fast).mean(), x.rolling(slow).mean()
    cross = (a > b) & (a.shift(1) <= b.shift(1))
    on = cross.astype(float).where(cross).ffill(limit=hold - 1).fillna(0.0) > 0
    return on.shift(1, fill_value=False).reindex(index).fillna(False).astype(bool)


def timing_weights(on: pd.Series, P: pd.DataFrame, delay: int = 0, coins=("BTCUSDT", "ETHUSDT")) -> pd.DataFrame:
    w = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for c in coins:
        w[c] = on.reindex(P.index).fillna(False).astype(float) / len(coins)
    return w.shift(delay).fillna(0.0)


def run_more(open_holdout: Optional[str] = None) -> None:
    from .hl_more import random_spells
    PB, QB, FB = load_universe()
    mask = eligible(PB, QB, LIST_TOP)[0]
    U = load_unlocks(PB.index, PB.columns)
    D = extended_panel(HL_HOLD[1])
    UH = load_unlocks(D["P"].index, D["P"].columns)
    from .hl_edge import universe

    def bn(w, c=1.0):
        raw, n = _net(w, PB, QB, FB, c)
        return vol_target(raw, TARGET_VOL, 365), n

    base = bn(stagger_weights(unlock_signal(U, PB.index, PB.columns, H), PB, QB, top=LIST_TOP))[0]
    dates = (DEV_START, DEV_END), (HOLD_START, HOLD_END)
    book = {"unlock_60": (unlock_signal(U, PB.index, PB.columns, 60), unlock_signal(UH, D["P"].index, D["P"].columns, 60)),
            "unlock_90": (unlock_signal(U, PB.index, PB.columns, 90), unlock_signal(UH, D["P"].index, D["P"].columns, 90)),
            "unlock_blend": (blend_signal(U, mask, PB.index, PB.columns), blend_signal(UH, universe(D["V"], TOP)[0], D["P"].index, D["P"].columns))}
    for i, (name, (x, xh)) in enumerate(book.items()):
        if open_holdout and name != open_holdout:
            continue
        sl = Sleeve(name, lambda d, c, x=x: bn(stagger_weights(x, PB, QB, d, top=LIST_TOP), c), lambda g, x=x: bn(stagger_weights(pd.DataFrame(g.standard_normal(PB.shape), index=PB.index, columns=PB.columns).where(x.notna()), PB, QB, top=LIST_TOP))[0], *dates, 365, False, 167 + i)
        ok = sl.judge()
        mine, other = sharpe(sl.book(0, 1.0)[0][DEV_START:DEV_END], 365), sharpe(base[DEV_START:DEV_END], 365)
        ok = ok and mine > other
        r = capped_book(hl_weights(xh, D, top=TOP), D)[0]
        print(f"{'':26s} must beat unlock_30: {mine:.2f} against {other:.2f}. {'Beats it' if mine > other else 'FAILS on this, so its holdout stays locked'}. This venue's coins, capped, development {sharpe(r[HL_DEV[0]:HL_DEV[1]], 365):.2f}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            sl.open_holdout()
            print(f"{'':26s} unlock_30 on the same dates {sharpe(base[HOLD_START:HOLD_END], 365):.2f}. This venue's coins, capped, holdout {sharpe(r[HL_HOLD[0]:HL_HOLD[1]], 365):.2f}", flush=True)
    timing = {"market_unlock": below_median(market_pressure(U, PB, mask)), "fear_buy": fear_on(pd.read_parquet(FEAR)["value"], PB.index), "hash_ribbon": ribbon_on(pd.read_parquet(HASH)["value"], PB.index)}
    for i, (name, on) in enumerate(timing.items()):
        if open_holdout and name != open_holdout:
            continue
        w0 = timing_weights(on, PB)
        print(f"{name}: in the market {on[DEV_START:DEV_END].mean():.0%} of development days", flush=True)
        sl = Sleeve(name, lambda d, c, on=on: _net(timing_weights(on, PB, d), PB, QB, FB, c), lambda g, w0=w0: _net(random_spells(w0, g), PB, QB, FB)[0], *dates, 365, True, 170 + i)
        ok = sl.judge()
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            sl.open_holdout()


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def _signals(P, Q) -> Dict[str, pd.DataFrame]:
    U = load_unlocks(P.index, P.columns)
    I = load_unlocks(P.index, P.columns, Path(UNLOCKS) / "insiders")
    sectors = json.loads(SECTORS.read_text(encoding="utf-8"))
    return {"unlock_usd": usd_signal(U, P, Q), "unlock_ex_insider": ex_insider_signal(U, I, P.index, P.columns), "unlock_cliff": cliff_signal(U, P.index, P.columns),
            "sector_mom": sector_signal(P, eligible(P, Q, LIST_TOP)[0], sectors), "mcap_size": size_signal(U, P)}


def run(open_holdout: Optional[str] = None, only=()) -> None:
    PB, QB, FB = load_universe()
    sig = _signals(PB, QB)
    D = extended_panel(HL_HOLD[1])
    hl = _signals(D["P"], D["V"])
    U = load_unlocks(PB.index, PB.columns)

    def bn(w, c=1.0):
        raw, n = _net(w, PB, QB, FB, c)
        return vol_target(raw, TARGET_VOL, 365), n

    base = bn(stagger_weights(unlock_signal(U, PB.index, PB.columns, H), PB, QB, top=LIST_TOP))[0]
    mask = eligible(PB, QB, LIST_TOP)[0]
    for i, (name, s) in enumerate(sig.items()):
        if (open_holdout and name != open_holdout) or (not open_holdout and only and name not in only):
            continue

        def noise(g, s=s):
            return bn(stagger_weights(pd.DataFrame(g.standard_normal(PB.shape), index=PB.index, columns=PB.columns).where(s.notna()), PB, QB, top=LIST_TOP))[0]

        print(f"{name}: coins with a signal among the {LIST_TOP} most liquid, by year {(s.notna() & mask).sum(axis=1).groupby(PB.index.year).median().to_dict()}", flush=True)
        sl = Sleeve(name, lambda d, c, s=s: bn(stagger_weights(s, PB, QB, d, top=LIST_TOP), c), noise, (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, 161 + i)
        ok = sl.judge()
        if name.startswith("unlock_"):
            mine, other = sharpe(sl.book(0, 1.0)[0][DEV_START:DEV_END], 365), sharpe(base[DEV_START:DEV_END], 365)
            ok = ok and mine > other
            print(f"{'':26s} must beat unlock_30 on the same dates: {mine:.2f} against {other:.2f}. {'Beats it' if mine > other else 'FAILS on this, so its holdout stays locked'}", flush=True)
        r = capped_book(hl_weights(hl[name], D, top=TOP), D)[0]
        print(f"{'':26s} on this venue's coins, capped: development {sharpe(r[HL_DEV[0]:HL_DEV[1]], 365):.2f}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            sl.open_holdout()
            print(f"{'':26s} on this venue's coins, capped: holdout {sharpe(r[HL_HOLD[0]:HL_HOLD[1]], 365):.2f}, by year { {int(y): round(sharpe(g, 365), 2) for y, g in r.groupby(r.index.year)} }. unlock_30 on the same dates: {sharpe(base[HOLD_START:HOLD_END], 365):.2f}", flush=True)
    if open_holdout in (None, "hack_short") and (not only or "hack_short" in only):
        h = pd.read_parquet(HACKS)
        elig = eligible(PB, QB, LIST_TOP)[0].copy()
        elig["BTCUSDT"] = False
        sides = hack_sides(h, PB.index, PB.columns, elig)
        ev = sides[DEV_START:DEV_END].abs().sum().sum()
        print(f"hack_short: {int(ev)} events on development, {int(sides[HOLD_START:HOLD_END].abs().sum().sum())} on the holdout", flush=True)
        sl = Sleeve("hack_short", lambda d, c: _net(spike_weights(sides, PB, d, hold=HACK_HOLD), PB, QB, FB, c), lambda g: _net(spike_weights(random_sides(sides, elig, g), PB, hold=HACK_HOLD), PB, QB, FB)[0], (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, 166)
        ok = sl.judge() and ev >= HACK_MIN_EVENTS
        if open_holdout:
            if not ok:
                raise SystemExit("hack_short did not pass development, so its holdout stays locked")
            _note_opened("hack_short")
            sl.open_holdout()


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run", "data", "timing_data", "more"])
    a.add_argument("--open-holdout")
    a.add_argument("--only", nargs="*", default=())
    v = a.parse_args()
    if v.cmd == "data":
        download_data()
    elif v.cmd == "timing_data":
        download_timing()
    elif v.cmd == "more":
        run_more(v.open_holdout)
    else:
        run(v.open_holdout, v.only)

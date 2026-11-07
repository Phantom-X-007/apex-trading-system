"""Trial clusters 194 to 203: sources this system had never read. Rules are in docs/HL_EDGE.md section 29, committed before any of this was downloaded.

python -m apex.data.wide                   downloads
python -m apex.hl_wide run                 development only
python -m apex.hl_wide run --open-holdout NAME   opens the locked period, once
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import eligible, load_universe
from .data.wide import ROOT, quarter_ends
from .hl_angles import HL_DEV, HL_HOLD, hl_weights
from .hl_edge import TARGET_VOL
from .hl_flow import _fast_slow, to_venue
from .hl_more import Sleeve, random_sides, random_spells, spike_weights
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .hl_plus import TOP, capped_book
from .hl_pool import stagger_weights
from .hl_search3 import extended_panel
from .hl_supply import LIST_TOP, MARKET_MEDIAN, MARKET_MIN, below_median, timing_weights
from .portfolio import vol_target

OPENED = Path("reports/hl_wide_holdouts_opened.txt")
BTC = "BTCUSDT"
PREMIUM_MAX = 0.5
LISTING_HOLD, LISTING_AGE, LISTING_TOP = 14, 30, 200
MVRV_DAYS, MVRV_MIN = 365, 180
ACTIVE_FAST, ACTIVE_SLOW, ACTIVE_SLOW_MIN = 28, 180, 90
CHAIN_LAG = 2
TFF_LAG, TFF_WEEKS, TFF_MIN, TFF_STALE = 6, 52, 26, 21
LIQ_DAYS, LIQ_LAG, LIQ_STALE = 28, 2, 7
ETF_DAYS, ETF_LAG, ETF_STALE = 5, 2, 4
ETF_DEV, ETF_HOLD = ("2024-02-01", "2025-06-30"), ("2025-07-01", "2026-09-30")
BASIS_MIN_LEFT = 14


def upbit_panel(root: Path = ROOT / "upbit") -> Tuple[pd.DataFrame, pd.DataFrame]:
    rows = {p.stem: pd.read_parquet(p) for p in Path(root).glob("*.parquet")}
    rows = {k: v for k, v in rows.items() if len(v)}
    return pd.concat({k: v["close"] for k, v in rows.items()}, axis=1).sort_index(), pd.concat({k: v["krw"] for k, v in rows.items()}, axis=1).sort_index()


def on_upbit(col: str) -> Tuple[str, float]:
    """A perp's name on Upbit, and what its price is to be multiplied by. 1000PEPEUSDT is 1000 PEPE."""
    x = col[:-4] if col.endswith("USDT") else col
    return (x[4:], 1000.0) if x.startswith("1000") and not x.startswith("1000000") else (x, 1.0)


def krw_view(krw: pd.DataFrame, P: pd.DataFrame) -> pd.DataFrame:
    """Each perp's Upbit price per perp unit, on the perp's dates and names. Blank if not on Upbit."""
    out = {}
    for c in P.columns:
        x, k = on_upbit(c)
        if x in krw.columns:
            out[c] = krw[x] * k
    return pd.DataFrame(out).reindex(index=P.index, columns=P.columns)


def relative_premium(krw: pd.DataFrame, P: pd.DataFrame, btc: str = BTC) -> pd.DataFrame:
    """A coin's price against Bitcoin in Korea, over the same on Binance, less one. Bitcoin's own premium and the won cancel out. A gap past 50 % is taken to be a different token under one ticker, and is blank."""
    k = krw_view(krw, P)
    rel = k.div(k[btc], axis=0) / P.div(P[btc], axis=0) - 1.0
    return rel.where(rel.abs() < PREMIUM_MAX)


def kimchi_signal(krw: pd.DataFrame, P: pd.DataFrame) -> pd.DataFrame:
    """Cluster 194. Minus a week's mean relative premium, ended the day before. Short what Korea has overpaid for, long what it has not."""
    return -relative_premium(krw, P).rolling(7, min_periods=5).mean().shift(1)


def korea_signal(value: pd.DataFrame, krw: pd.DataFrame, P: pd.DataFrame, Q: pd.DataFrame, btc: str = BTC) -> pd.DataFrame:
    """Cluster 195. Minus the log of Upbit's dollars over Binance's perp dollars this week, against 90 days. Short where Korean retail has just arrived."""
    usd = krw_view(value, P).div(krw_view(krw, P)[btc] / P[btc], axis=0)
    # krw_view multiplies price by the 1000 of a thousand coin, which a value in won must not have
    for c in P.columns:
        k = on_upbit(c)[1]
        if k != 1.0:
            usd[c] = usd[c] / k
    a, b = _fast_slow(usd.where(usd > 0), Q.where(Q > 0))
    return -np.log(a.where(a > 0) / b.where(b > 0))


def market_premium_on(krw_btc: pd.Series, btc: pd.Series, usdkrw: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Cluster 196. Long while a week's mean premium of Bitcoin in Korea, in dollars at the day's exchange rate, read to the day before, is under its own 180-day median."""
    fx = usdkrw.reindex(index).ffill(limit=4)
    x = (krw_btc.reindex(index) / (btc.reindex(index) * fx) - 1.0).rolling(7, min_periods=5).mean().shift(1)
    return (below_median(x) & x.notna()).reindex(index).fillna(False)


def listing_sides(krw: pd.DataFrame, P: pd.DataFrame, elig: pd.DataFrame, btc: str = BTC, age: int = LISTING_AGE) -> pd.DataFrame:
    """Cluster 197. Short at the close of a coin's first day on Upbit's won market, if it already had a month on Binance and was among the list's most liquid. A market that existed before the record is no event."""
    out = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    seen = P.notna().cumsum()
    for c in P.columns:
        x = on_upbit(c)[0]
        if c == btc or x not in krw.columns:
            continue
        first = krw[x].first_valid_index()
        if first is None or first not in P.index or first <= krw.index[0] or first <= P.index[0]:
            continue
        if seen.at[first, c] > age and bool(elig.at[first, c]):
            out.at[first, c] = -1.0
    return out


def chain_panel(metric: str, index: pd.DatetimeIndex, columns, root: Path = ROOT / "coinmetrics") -> pd.DataFrame:
    """A token on several chains keeps the file with the longest record."""
    best: Dict[str, pd.Series] = {}
    for p in sorted(Path(root).glob("*.parquet")):
        d = pd.read_parquet(p)
        if metric in d.columns:
            c = p.stem.split("__")[0]
            s = d[metric].dropna()
            if len(s) and (c not in best or len(s) > len(best[c])):
                best[c] = s
    return pd.DataFrame(best).reindex(index=index, columns=columns)


def mvrv_signal(m: pd.DataFrame) -> pd.DataFrame:
    """Cluster 198. Minus log market value over realised value, against its own past year. Long the coin holders are underwater on by its own standard. Published with a lag, so two days old."""
    x = np.log(m.where(m > 0))
    r = x.rolling(MVRV_DAYS, min_periods=MVRV_MIN)
    return (-(x - r.mean()) / r.std().where(lambda s: s > 0)).shift(CHAIN_LAG)


def active_signal(a: pd.DataFrame) -> pd.DataFrame:
    """Cluster 199. Log of 28 days' active addresses over 180 days'. Long the network that is growing."""
    x = a.where(a > 0)
    return np.log(x.rolling(ACTIVE_FAST, min_periods=ACTIVE_FAST - 7).mean() / x.rolling(ACTIVE_SLOW, min_periods=ACTIVE_SLOW_MIN).mean()).shift(CHAIN_LAG)


def tff_on(d: pd.DataFrame, index: pd.DatetimeIndex) -> pd.Series:
    """Cluster 200. Long while asset managers' net share of CME Bitcoin futures is over its own past year. A report dated Tuesday is out on Friday and is first used at the Monday close."""
    x = (d["asset_mgr_positions_long"] - d["asset_mgr_positions_short"]) / d["open_interest_all"].where(lambda s: s > 0)
    z = x - x.rolling(TFF_WEEKS, min_periods=TFF_MIN).mean().shift(1)
    z.index = z.index + pd.Timedelta(days=TFF_LAG)
    k = z.reindex(index, method="ffill", tolerance=pd.Timedelta(days=TFF_STALE))
    return (k > 0).fillna(False)


def liquidity_on(tga: pd.Series, rrp: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Cluster 201. Long while the Treasury's cash plus the Fed's reverse repo fell over 28 days, as that money is then going into markets. Two days old, as both are published after the day."""
    days = pd.date_range(min(tga.index[0], rrp.index[0]), max(index[-1], tga.index[-1]))
    cash = tga.reindex(days).ffill(limit=LIQ_STALE) + rrp.reindex(days).fillna(0.0)
    fall = cash.diff(LIQ_DAYS).shift(LIQ_LAG)
    return (fall < 0).reindex(index).fillna(False)


def etf_on(flow: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Cluster 202. Long while the last five reported days of spot Bitcoin ETF flows sum above zero. Two days old, as a day's table is complete late the next day."""
    s = flow.dropna().rolling(ETF_DAYS, min_periods=ETF_DAYS).sum()
    days = pd.date_range(s.index[0], max(index[-1], s.index[-1]))
    x = s.reindex(days).ffill(limit=ETF_STALE).shift(ETF_LAG)
    return (x > 0).reindex(index).fillna(False)


def annual_basis(spot: pd.Series, contracts: Dict[pd.Timestamp, pd.Series], left: int = BASIS_MIN_LEFT) -> pd.Series:
    """Each day, the nearest contract with at least 14 days to run, as an annual rate over the perp's close."""
    out = pd.Series(np.nan, index=spot.index)
    for end in sorted(contracts, reverse=True):
        c = contracts[end].reindex(spot.index)
        days = (end - spot.index).days.to_numpy()
        val = (c / spot - 1.0) * 365.0 / np.where(days > 0, days, np.nan)
        out = val.where((days >= left) & val.notna(), out)
    return out


def basis_on(btc: pd.Series, eth: pd.Series, index: pd.DatetimeIndex) -> pd.Series:
    """Cluster 203. Long while the mean annual basis of BTC and ETH, read to the day before, is under its own 180-day median. The futures premium is the price of being crowded."""
    x = pd.concat([btc, eth], axis=1).mean(axis=1, skipna=False).reindex(index).shift(1)
    return (below_median(x, MARKET_MEDIAN, MARKET_MIN) & x.notna()).fillna(False)


def load_contracts(coin: str, root: Path = ROOT / "quarterly") -> Dict[pd.Timestamp, pd.Series]:
    out = {}
    for end in quarter_ends():
        p = Path(root) / f"{coin}_{end.date()}.parquet"
        if p.exists():
            out[end] = pd.read_parquet(p)["close"]
    return out


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: Optional[str] = None) -> None:
    P, Q, F = load_universe()
    krw, value = upbit_panel()
    D = extended_panel(HL_HOLD[1])
    dates = (DEV_START, DEV_END), (HOLD_START, HOLD_END)

    def bn(w, c=1.0):
        raw, n = _net(w, P, Q, F, c)
        return vol_target(raw, TARGET_VOL, 365), n

    def show(sl: Sleeve, name: str, ok: bool, r: Optional[pd.Series] = None) -> None:
        if r is not None:
            print(f"{'':26s} this venue's coins, capped, development {sharpe(r[HL_DEV[0]:HL_DEV[1]], 365):.2f}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            sl.open_holdout()
            if r is not None:
                print(f"{'':26s} this venue's coins, capped, holdout {sharpe(r[HL_HOLD[0]:HL_HOLD[1]], 365):.2f}", flush=True)

    mask = eligible(P, Q, LIST_TOP)[0]
    xs = {"kimchi_rel": kimchi_signal(krw, P), "korea_surge": korea_signal(value, krw, P, Q),
          "mvrv_low": mvrv_signal(chain_panel("CapMVRVCur", P.index, P.columns)), "active_growth": active_signal(chain_panel("AdrActCnt", P.index, P.columns))}
    seeds = {"kimchi_rel": 194, "korea_surge": 195, "mvrv_low": 198, "active_growth": 199}
    for name, s in xs.items():
        if open_holdout and name != open_holdout:
            continue

        def noise(g, s=s):
            return bn(stagger_weights(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(s.notna()), P, Q, top=LIST_TOP))[0]

        print(f"{name}: coins with a signal among the {LIST_TOP} most liquid, by year {(s.notna() & mask).sum(axis=1).groupby(P.index.year).median().to_dict()}", flush=True)
        sl = Sleeve(name, lambda d, c, s=s: bn(stagger_weights(s, P, Q, d, top=LIST_TOP), c), noise, *dates, 365, False, seeds[name])
        ok = sl.judge()
        show(sl, name, ok, capped_book(hl_weights(to_venue(s, D["P"].index, D["P"].columns), D, top=TOP), D)[0])
    if open_holdout in (None, "upbit_listing"):
        e200 = eligible(P, Q, LISTING_TOP)[0]
        sides = listing_sides(krw, P, e200)
        n = int((sides != 0).loc[DEV_START:DEV_END].sum().sum())
        print(f"upbit_listing: {n} events on development, {int((sides != 0).loc[HOLD_START:HOLD_END].sum().sum())} on holdout dates", flush=True)
        sl = Sleeve("upbit_listing", lambda d, c: _net(spike_weights(sides, P, d, hold=LISTING_HOLD), P, Q, F, c), lambda g: _net(spike_weights(random_sides(sides, e200, g), P, hold=LISTING_HOLD), P, Q, F)[0], *dates, 365, False, 197)
        show(sl, "upbit_listing", sl.judge() and n >= 20)
    timing: Dict[str, Tuple[pd.Series, Tuple[str, str], Tuple[str, str], int]] = {}
    if open_holdout in (None, "kimchi_market"):
        timing["kimchi_market"] = market_premium_on(krw["BTC"], P[BTC], pd.read_parquet(ROOT / "krw.parquet")["krw"], P.index), *dates, 196
    if open_holdout in (None, "tff_managers"):
        timing["tff_managers"] = tff_on(pd.read_parquet(ROOT / "tff_BTC.parquet"), P.index), *dates, 200
    if open_holdout in (None, "net_liquidity"):
        timing["net_liquidity"] = liquidity_on(pd.read_parquet(ROOT / "tga.parquet")["tga"], pd.read_parquet(ROOT / "rrp.parquet")["rrp"], P.index), *dates, 201
    if open_holdout in (None, "etf_flow"):
        timing["etf_flow"] = etf_on(pd.read_parquet(ROOT / "etf.parquet")["flow"], P.index), ETF_DEV, ETF_HOLD, 202
    if open_holdout in (None, "basis_low"):
        timing["basis_low"] = basis_on(annual_basis(P[BTC], load_contracts("BTC")), annual_basis(P["ETHUSDT"], load_contracts("ETH")), P.index), *dates, 203
    for name, (on, dev, hold, seed) in timing.items():
        w0 = timing_weights(on, P)
        print(f"{name}: in the market {on[dev[0]:dev[1]].mean():.0%} of development days", flush=True)
        sl = Sleeve(name, lambda d, c, on=on: _net(timing_weights(on, P, d), P, Q, F, c), lambda g, w0=w0: _net(random_spells(w0, g), P, Q, F)[0], dev, hold, 365, True, seed)
        show(sl, name, sl.judge())


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run"])
    a.add_argument("--open-holdout")
    v = a.parse_args()
    run(v.open_holdout)

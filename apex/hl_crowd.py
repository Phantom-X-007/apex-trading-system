"""Trial clusters 173 to 181: the end of the unlock curve, dilution without the schedule, a token's age, its distance from the high, attention and positioning. Rules are in docs/HL_EDGE.md section 26, committed before any of this ran.

python -m apex.data.crowd                 downloads views and positions
python -m apex.hl_crowd run               development only
python -m apex.hl_crowd run --open-holdout NAME   opens the locked period, once
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import eligible, load_universe
from .data.crowd import COT, COT_MARKETS, WIKI
from .hl_angles import HL_DEV, HL_HOLD, hl_weights
from .hl_edge import TARGET_VOL, balanced
from .hl_more import ETF_DEV, ETF_FUNDING, ETF_HOLD, ETF_ROOT, ETF_SIDE_BP, Sleeve, random_spells
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .hl_plus import TOP, capped_book
from .hl_pool import stagger_weights
from .hl_search3 import extended_panel
from .hl_size import load_unlocks, unlock_signal
from .hl_supply import LIST_TOP, MARKET_MEDIAN, MARKET_MIN, blend_signal, below_median, timing_weights
from .portfolio import vol_target

OPENED = Path("reports/hl_crowd_holdouts_opened.txt")
PAST = 90
HIGH_DAYS, HIGH_MIN = 365, 90
SURGE_FAST, SURGE_SLOW, SURGE_MIN = 7, 90, 45
COT_LAG, COT_WEEKS, COT_MIN_WEEKS, COT_MIN_NAMES, COT_VOL, COT_VOL_MIN = 6, 156, 52, 6, 60, 40


def past_signal(U: pd.DataFrame, index: pd.DatetimeIndex, columns, days: int = PAST) -> pd.DataFrame:
    """Cluster 175. Minus the growth in unlocked tokens over the last 90 days. Reads nothing of the schedule ahead, so a schedule revised since can flatter only what has already been unlocked."""
    u = U.where(U > 0)
    return (-(u / u.shift(days) - 1.0)).reindex(index=index, columns=columns)


def turn_signal(U: pd.DataFrame, index: pd.DatetimeIndex, columns, days: int = PAST) -> pd.DataFrame:
    """Cluster 176. Growth over the next 90 days less growth over the last 90, as a minus. Short the coin whose supply is about to speed up."""
    u = U.where(U > 0)
    return (-((u.shift(-days) / u - 1.0) - (u / u.shift(days) - 1.0))).reindex(index=index, columns=columns)


def age_signal(P: pd.DataFrame, Q: pd.DataFrame) -> pd.DataFrame:
    """Cluster 177. Log days since the coin's first price in the record, long the oldest. Coins older than the record tie, and are split by a month's volume to the day before, so the order of columns decides nothing."""
    seen = P.notna().cumsum()
    age = np.log(seen.where(seen > 0))
    liquid = Q.rolling(30, min_periods=10).mean().shift(1).rank(axis=1, pct=True).fillna(0.0)
    return age + 1e-6 * liquid


def high_signal(P: pd.DataFrame, days: int = HIGH_DAYS, m: int = HIGH_MIN) -> pd.DataFrame:
    """Cluster 178. Price against its high of the past year, up to the day before. Long the coins nearest it."""
    x = P.shift(1)
    return x / x.rolling(days, min_periods=m).max()


def surge_signal(views: pd.DataFrame, index: pd.DatetimeIndex, columns) -> pd.DataFrame:
    """Cluster 179. Minus a week's mean views over the mean of 90 days, ended the day before, as a day's views are only complete after it. Short the coin everyone has just looked up."""
    x = views.reindex(pd.date_range(views.index[0], max(views.index[-1], index[-1])))
    fast = x.rolling(SURGE_FAST, min_periods=SURGE_FAST - 2).mean()
    slow = x.rolling(SURGE_SLOW, min_periods=SURGE_MIN).mean()
    s = (-(fast / slow.where(slow > 0))).shift(1).reindex(index)
    s.columns = [f"{c}USDT" for c in s.columns]
    return s.reindex(columns=columns)


def quiet_on(views: pd.Series, index: pd.DatetimeIndex, n: int = MARKET_MEDIAN, m: int = MARKET_MIN) -> pd.Series:
    """Cluster 180. Long while a week's views of Bitcoin's page are under their own median, known only to the day before."""
    x = views.reindex(pd.date_range(views.index[0], max(views.index[-1], index[-1])))
    fast = x.rolling(SURGE_FAST, min_periods=SURGE_FAST - 2).mean().shift(1)
    known = fast.notna()
    return (below_median(fast, n, m) & known).reindex(index).fillna(False)


def etf_panel(names=tuple(COT_MARKETS), root: str = ETF_ROOT) -> pd.DataFrame:
    """Each stand-in from its own first date. load_etfs drops every date one name lacks, and a late starter would cost the others years."""
    return pd.concat({n: pd.read_csv(Path(root) / f"{n}_D1.csv", parse_dates=["time"]).set_index("time")["close"] for n in names}, axis=1).sort_index()


def cot_signal(net: pd.DataFrame, index: pd.DatetimeIndex, columns, lag: int = COT_LAG, weeks: int = COT_WEEKS, m: int = COT_MIN_WEEKS) -> pd.DataFrame:
    """Cluster 181. Speculators' net share of open interest against its own three years, so a market always long is not always bought. A report dated Tuesday is out on Friday, and is first used at the Monday close, six days on."""
    x = net.sort_index()
    z = (x - x.rolling(weeks, min_periods=m).mean().shift(1)) / x.rolling(weeks, min_periods=m).std().shift(1)
    z = z.where(z.abs() < np.inf)
    z.index = z.index + pd.Timedelta(days=lag)
    return z.reindex(index, method="ffill", tolerance=pd.Timedelta(days=21)).reindex(columns=columns)


def cot_days(z: pd.DataFrame) -> pd.Series:
    """The days on which a new report arrives."""
    x = z.fillna(-999.0)
    return x.ne(x.shift(1)).any(axis=1)


def cot_weights(z: pd.DataFrame, C: pd.DataFrame, delay: int = 0, min_names: int = COT_MIN_NAMES) -> pd.DataFrame:
    """Long the top third, short the bottom, each at inverse volatility, with gross of one. Changes only when a report arrives."""
    vol = C.pct_change(fill_method=None).rolling(COT_VOL, min_periods=COT_VOL_MIN).std()
    s = balanced(z.where(vol.notna()), min_names)
    w = (s / vol.where(vol > 0)).fillna(0.0)
    w = w.div(w.abs().sum(axis=1).replace(0.0, np.nan), axis=0).fillna(0.0)
    return w.where(cot_days(z)).ffill().fillna(0.0).shift(delay).fillna(0.0)


def cot_net(w: pd.DataFrame, C: pd.DataFrame, cost_mult: float = 1.0) -> pd.Series:
    """The ETF stand-ins' cost: 10 bp a side, and 10 % a year on longs only. A short receives nothing, and pays the dividends that are in the ETF's close."""
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(w.abs())
    days = pd.Series(C.index, index=C.index).diff().dt.days.fillna(1.0)
    funding = held.clip(lower=0.0).sum(axis=1) * ETF_FUNDING * cost_mult * days / 365
    return (held * C.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - funding - change.sum(axis=1) * ETF_SIDE_BP * 1e-4 * cost_mult


def cot_noise(z: pd.DataFrame, g: np.random.Generator) -> pd.DataFrame:
    """A random signal arriving on the same days for the same markets."""
    n = pd.DataFrame(g.standard_normal(z.shape), index=z.index, columns=z.columns)
    return n.where(cot_days(z)).ffill().where(z.notna())


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def _signals(P: pd.DataFrame, Q: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    U = load_unlocks(P.index, P.columns)
    return {"unlock_180": unlock_signal(U, P.index, P.columns, 180), "unlock_365": unlock_signal(U, P.index, P.columns, 365),
            "dilution_past": past_signal(U, P.index, P.columns), "dilution_turn": turn_signal(U, P.index, P.columns),
            "token_age": age_signal(P, Q), "near_high": high_signal(P), "wiki_surge": surge_signal(pd.read_parquet(WIKI), P.index, P.columns)}


MUST_BEAT_BLEND = ("unlock_180", "unlock_365", "dilution_turn")


def run(open_holdout: Optional[str] = None) -> None:
    PB, QB, FB = load_universe()
    sig = _signals(PB, QB)
    D = extended_panel(HL_HOLD[1])
    hl = _signals(D["P"], D["V"])
    mask = eligible(PB, QB, LIST_TOP)[0]
    U = load_unlocks(PB.index, PB.columns)

    def bn(w, c=1.0):
        raw, n = _net(w, PB, QB, FB, c)
        return vol_target(raw, TARGET_VOL, 365), n

    base = bn(stagger_weights(blend_signal(U, mask, PB.index, PB.columns), PB, QB, top=LIST_TOP))[0]
    dates = (DEV_START, DEV_END), (HOLD_START, HOLD_END)
    for i, (name, s) in enumerate(sig.items()):
        if open_holdout and name != open_holdout:
            continue

        def noise(g, s=s):
            return bn(stagger_weights(pd.DataFrame(g.standard_normal(PB.shape), index=PB.index, columns=PB.columns).where(s.notna()), PB, QB, top=LIST_TOP))[0]

        print(f"{name}: coins with a signal among the {LIST_TOP} most liquid, by year {(s.notna() & mask).sum(axis=1).groupby(PB.index.year).median().to_dict()}", flush=True)
        sl = Sleeve(name, lambda d, c, s=s: bn(stagger_weights(s, PB, QB, d, top=LIST_TOP), c), noise, *dates, 365, False, 173 + i)
        ok = sl.judge()
        if name in MUST_BEAT_BLEND:
            mine, other = sharpe(sl.book(0, 1.0)[0][DEV_START:DEV_END], 365), sharpe(base[DEV_START:DEV_END], 365)
            ok = ok and mine > other
            print(f"{'':26s} must beat unlock_blend: {mine:.2f} against {other:.2f}. {'Beats it' if mine > other else 'FAILS on this, so its holdout stays locked'}", flush=True)
        r = capped_book(hl_weights(hl[name], D, top=TOP), D)[0]
        print(f"{'':26s} this venue's coins, capped, development {sharpe(r[HL_DEV[0]:HL_DEV[1]], 365):.2f}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            sl.open_holdout()
            print(f"{'':26s} this venue's coins, capped, holdout {sharpe(r[HL_HOLD[0]:HL_HOLD[1]], 365):.2f}, by year { {int(y): round(sharpe(g, 365), 2) for y, g in r.groupby(r.index.year)} }. unlock_blend on the same dates {sharpe(base[HOLD_START:HOLD_END], 365):.2f}", flush=True)
    if open_holdout in (None, "wiki_quiet"):
        on = quiet_on(pd.read_parquet(WIKI)["BTC"], PB.index)
        w0 = timing_weights(on, PB)
        print(f"wiki_quiet: in the market {on[DEV_START:DEV_END].mean():.0%} of development days", flush=True)
        sl = Sleeve("wiki_quiet", lambda d, c: _net(timing_weights(on, PB, d), PB, QB, FB, c), lambda g: _net(random_spells(w0, g), PB, QB, FB)[0], *dates, 365, True, 180)
        ok = sl.judge()
        if open_holdout:
            if not ok:
                raise SystemExit("wiki_quiet did not pass development, so its holdout stays locked")
            _note_opened("wiki_quiet")
            sl.open_holdout()
    if open_holdout in (None, "cot_pressure"):
        C = etf_panel()
        z = cot_signal(pd.read_parquet(COT), C.index, C.columns)
        print(f"cot_pressure: markets with a signal, by year {z.notna().sum(axis=1).groupby(C.index.year).median().to_dict()}", flush=True)

        def book(d, c):
            return vol_target(cot_net(cot_weights(z, C, d), C, c), TARGET_VOL, 252), int(cot_days(z).sum() * COT_MIN_NAMES)

        sl = Sleeve("cot_pressure", book, lambda g: vol_target(cot_net(cot_weights(cot_noise(z, g), C), C), TARGET_VOL, 252), ETF_DEV, ETF_HOLD, 252, False, 181)
        ok = sl.judge()
        if open_holdout:
            if not ok:
                raise SystemExit("cot_pressure did not pass development, so its holdout stays locked")
            _note_opened("cot_pressure")
            sl.open_holdout()


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run"])
    a.add_argument("--open-holdout")
    v = a.parse_args()
    run(v.open_holdout)

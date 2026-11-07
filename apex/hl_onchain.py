"""Trial clusters 153 to 159: what tokens earn and owe, and the books working as one. Rules are in docs/HL_EDGE.md section 23, committed before any of this ran.

python -m apex.data.fees                         the data
python -m apex.hl_onchain run [--only NAME ...]  development only, clusters 153 to 157
python -m apex.hl_onchain run --open-holdout NAME opens the locked period, once
python -m apex.hl_onchain together               clusters 158 and 159, on this venue's coins
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, Optional

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .broad import eligible, load_universe
from .data.fees import OUT as FEES
from .data.unlocks import OUT as UNLOCKS
from .hl_angles import HL_DEV, HL_HOLD, hl_net, hl_weights
from .hl_edge import TARGET_VOL, binance_funding, universe
from .hl_hold import vol_scale
from .hl_more import Sleeve
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .hl_plus import COIN_CAP, TOP, capped, capped_book
from .hl_pool import rank_signal, stagger_weights
from .hl_search3 import extended_panel
from .hl_size import load_unlocks, unlock_signal
from .portfolio import vol_target

OPENED = Path("reports/hl_onchain_holdouts_opened.txt")
LIST_TOP = 100
YIELD_DAYS, GROWTH_DAYS, CHAIN_DAYS = 30, 28, 14
UNLOCK_H = 30
MIX_MEDIAN, MIX_MIN, MIX_LOW, MIX_HIGH = 180, 60, 0.5, 1.5


def _panel(folder: Path, index: pd.DatetimeIndex, columns, col: str = "usd") -> pd.DataFrame:
    out = {}
    for c in columns:
        p = Path(folder) / f"{str(c).replace('USDT', '')}.parquet"
        if p.exists():
            out[c] = pd.read_parquet(p)[col]
    return pd.DataFrame(out).reindex(index) if out else pd.DataFrame(index=index)


def low_float_signal(U: pd.DataFrame, final: pd.Series, index: pd.DatetimeIndex, columns) -> pd.DataFrame:
    """Cluster 153. The share of the eventual supply already unlocked. Long the most, short the least: a small float with a large unlock still to come. The final figure is the schedule's own last value."""
    share = U.where(U > 0).div(final.reindex(U.columns).where(lambda s: s > 0), axis=1)
    return share.reindex(index=index, columns=columns)


def yield_signal(flow: pd.DataFrame, U: pd.DataFrame, P: pd.DataFrame, days: int = YIELD_DAYS) -> pd.DataFrame:
    """Clusters 154 and 155. A month of flow, reported after the day it covers so read a day late, over unlocked tokens times price. A rough market value, from what is known. No record means no signal."""
    month = flow.reindex(P.index).rolling(days, min_periods=days // 2).sum().shift(1)
    value = (U.reindex(index=P.index, columns=P.columns) * P).where(lambda v: v > 0)
    return (month.reindex(columns=P.columns) / value)


def growth_signal(flow: pd.DataFrame, P: pd.DataFrame, days: int = GROWTH_DAYS) -> pd.DataFrame:
    """Cluster 156. A month's fees against the month before, less the token's own move: the business is growing faster than the price. Read a day late."""
    f = flow.reindex(P.index).rolling(days, min_periods=days // 2).sum().where(lambda x: x > 0)
    g = (np.log(f) - np.log(f.shift(days))).shift(1)
    return g.reindex(columns=P.columns) - (np.log(P) - np.log(P.shift(days)))


def chain_signal(stable: pd.DataFrame, P: pd.DataFrame, days: int = CHAIN_DAYS) -> pd.DataFrame:
    """Cluster 157. Growth in a chain's stablecoin supply over two weeks, on its gas token, a day late: new dollars arriving at that chain."""
    s = stable.reindex(P.index).ffill(limit=3).where(lambda x: x > 0)
    return (np.log(s) - np.log(s.shift(days))).shift(1).reindex(columns=P.columns)


def composite(a: pd.DataFrame, b: pd.DataFrame, V: pd.DataFrame, top: int = TOP) -> pd.DataFrame:
    """Cluster 158. One score from two signals, the mean of their ranks. A coin with no view on one signal counts as neutral on it. The book then takes its top and bottom thirds, so a trade the two disagree on is never put on and then taken off."""
    elig = universe(V, top)[0]
    return ((rank_signal(a, elig) + rank_signal(b, elig)) / 2).where(elig)


def mix_share(spread: pd.Series) -> pd.Series:
    """Cluster 159. Carry's share of risk, from what it offers against the last half year up to the day before, between 0.5 and 1.5. The unlock book takes the rest of 2, so the two sum to the same risk."""
    return (spread / spread.rolling(MIX_MEDIAN, min_periods=MIX_MIN).median().shift(1)).clip(MIX_LOW, MIX_HIGH).fillna(1.0)


def has_book(r: pd.Series, start: str, end: str) -> bool:
    """A book with too few names on a date stands flat, and on development it may never have traded at all."""
    x = r[start:end]
    return bool(len(x) and (x != 0).any())


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def _final(columns, root: Path = UNLOCKS) -> pd.Series:
    out = {}
    for c in columns:
        p = Path(root) / f"{str(c).replace('USDT', '')}.parquet"
        if p.exists():
            out[c] = float(pd.read_parquet(p)["unlocked"].iloc[-1])
    return pd.Series(out, dtype=float)


def signals(P: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    U = load_unlocks(P.index, P.columns)
    return {"low_float": low_float_signal(U, _final(P.columns), P.index, P.columns),
            "holder_yield": yield_signal(_panel(FEES / "holders", P.index, P.columns), U, P),
            "revenue_yield": yield_signal(_panel(FEES / "revenue", P.index, P.columns), U, P),
            "fee_growth": growth_signal(_panel(FEES / "fees", P.index, P.columns), P),
            "chain_flow": chain_signal(_panel(FEES / "chains", P.index, P.columns), P)}


def run(open_holdout: Optional[str] = None, only=()) -> None:
    PB, QB, FB = load_universe()
    sig = signals(PB)
    D = extended_panel(HL_HOLD[1])
    hl = signals(D["P"])
    mask = eligible(PB, QB, LIST_TOP)[0]

    def bn(w, c=1.0):
        raw, n = _net(w, PB, QB, FB, c)
        return vol_target(raw, TARGET_VOL, 365), n

    for i, (name, s) in enumerate(sig.items()):
        if (open_holdout and name != open_holdout) or (not open_holdout and only and name not in only):
            continue

        def noise(g, s=s):
            return bn(stagger_weights(pd.DataFrame(g.standard_normal(PB.shape), index=PB.index, columns=PB.columns).where(s.notna()), PB, QB, top=LIST_TOP))[0]

        print(f"{name}: coins with a signal among the {LIST_TOP} most liquid, by year {(s.notna() & mask).sum(axis=1).groupby(PB.index.year).median().to_dict()}", flush=True)
        sl = Sleeve(name, lambda d, c, s=s: bn(stagger_weights(s, PB, QB, d, top=LIST_TOP), c), noise, (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, 153 + i)
        if not has_book(sl.book(0, 1.0)[0], DEV_START, DEV_END):
            print(f"{name}: too few coins on development to form a book. It fails, and its holdout stays locked", flush=True)
            continue
        ok = sl.judge()
        r = capped_book(hl_weights(hl[name], D, top=TOP), D)[0]
        print(f"{'':26s} on this venue's coins, capped: development {sharpe(r[HL_DEV[0]:HL_DEV[1]], 365):.2f}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{name} did not pass development, so its holdout stays locked")
            _note_opened(name)
            sl.open_holdout()
            print(f"{'':26s} on this venue's coins, capped: holdout {sharpe(r[HL_HOLD[0]:HL_HOLD[1]], 365):.2f}, by year { {int(y): round(sharpe(g, 365), 2) for y, g in r.groupby(r.index.year)} }", flush=True)


def run_together() -> None:
    """Clusters 158 and 159, carry and the 30-day unlock book on this venue's coins, against each alone and against the two simply added."""
    from .fund.hl_shadow import funding_watch  # noqa: F401
    from .hl_edge import balanced
    D = extended_panel(HL_HOLD[1])
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    fb = binance_funding(cols, P.index).reindex(columns=cols)
    fund = -fb.rolling(7, min_periods=5).sum()
    us = unlock_signal(load_unlocks(P.index, P.columns), P.index, P.columns, UNLOCK_H)
    wc, wu = hl_weights(fund, D, top=TOP), hl_weights(us, D, top=TOP)
    sc, su = vol_scale(hl_net(wc, D)[0]), vol_scale(hl_net(wu, D)[0])
    a, b = hl_net(capped(wc, sc), D)[0], hl_net(capped(wu, su), D)[0]

    def line(label, r, n=None):
        print(f"  {label:30s} development {sharpe(r[HL_DEV[0]:HL_DEV[1]], 365):5.2f}, holdout {sharpe(r[HL_HOLD[0]:HL_HOLD[1]], 365):5.2f}, holdout a year {r[HL_HOLD[0]:HL_HOLD[1]].mean() * 365:+6.1%}, vol {r[HL_HOLD[0]:HL_HOLD[1]].std() * 365 ** 0.5:5.1%}, DD {_dd(r[HL_HOLD[0]:HL_HOLD[1]]):5.2%}" + (f", traded a year {n:.1f}x" if n is not None else ""), flush=True)

    turnover = lambda w: float(w.loc[HL_HOLD[0]:HL_HOLD[1]].diff().abs().sum(axis=1).mean() * 365)
    line("carry_cap", a, turnover(capped(wc, sc)))
    line("unlock_30, capped", b, turnover(capped(wu, su)))
    added = capped(wc, sc).add(capped(wu, su), fill_value=0.0).clip(-COIN_CAP, COIN_CAP)
    line("both books, netted", hl_net(added, D)[0], turnover(added))
    wm = hl_weights(composite(fund, us, V), D, top=TOP)
    sm = vol_scale(hl_net(wm, D)[0])
    r_m = hl_net(capped(wm, sm), D)[0]
    line("composite at 10 % vol", r_m, turnover(capped(wm, sm)))
    line("composite at 2x, the same risk", hl_net(capped(wm, sm * 2), D)[0], turnover(capped(wm, sm * 2)))
    side = balanced(fund.where(universe(V, TOP)[0]))
    spread = (-fund).where(side < 0).mean(axis=1) - (-fund).where(side > 0).mean(axis=1)
    share = mix_share(spread)
    mixed = capped(wc, sc.reindex(wc.index).fillna(1.0) * share.reindex(wc.index).fillna(1.0)).add(capped(wu, su.reindex(wu.index).fillna(1.0) * (2 - share.reindex(wu.index).fillna(1.0))), fill_value=0.0).clip(-COIN_CAP, COIN_CAP)
    line("smart_mix", hl_net(mixed, D)[0], turnover(mixed))
    run_stack_n(D, added, mixed, capped(wc, sc))
    j = pd.concat({"c": a, "u": b}, axis=1).dropna()
    print(f"  carry's share of risk on the holdout: median {share[HL_HOLD[0]:HL_HOLD[1]].median():.2f}, low {share[HL_HOLD[0]:HL_HOLD[1]].min():.2f}. Correlation of the two books {j[HL_HOLD[0]:HL_HOLD[1]].corr().iloc[0, 1]:+.2f}", flush=True)


def run_stack_n(D: Dict[str, pd.DataFrame], netted: pd.DataFrame, mixed: pd.DataFrame, carry_only: pd.DataFrame) -> None:
    """Cluster 160. Each book with HYPE and the fade, ten months, seen dates, by capital with the square-root impact on the book's own trades."""
    from . import hl_xyz as x
    from .hl_hold import annual, impact_cost, leverage_limits, margin_need, max_dd, shock_squeeze, use_of_room
    from .hl_pm import pm_hype
    from .hl_search2 import carry_positions, load_pairs
    d = x.load()
    fade = x.weekend_fade(d)[0]
    h = load_pairs(quiet=True)["HYPE"]
    hy, on = pm_hype(h, 1.0)[0], carry_positions(h.attrs["funding"], h.index).astype(bool)
    ten = pd.date_range(fade[fade != 0].index[0], HOLD_END)
    P, V = D["P"], D["V"]
    vol, adv = np.log(P).diff().rolling(30, min_periods=10).std(), V.rolling(30, min_periods=10).median().shift(1)
    limits = leverage_limits()
    fade_need = pd.Series(ten.dayofweek == 0, index=ten).astype(float) / 10.0
    days = netted.loc[HL_HOLD[0]:HL_HOLD[1]].index
    print("  With HYPE and the fade, ten months, seen dates:")
    for label, w in (("carry_cap", carry_only), ("netted", netted), ("smart_mix", mixed)):
        raw = hl_net(w, D)[0]
        for cap in (0.0, 100_000.0, 500_000.0):
            ic = impact_cost(w.diff().abs().fillna(0.0), cap, vol, adv).reindex(raw.index).fillna(0.0) if cap else 0.0
            core = (0.5 * (raw - ic) + 0.5 * hy).dropna().reindex(ten).dropna()
            r, half, nf = x.stack_return(core, fade), x.stack_return(core, fade * 0.5), x.stack_return(core, fade * 0.0)
            tag = f"${cap:,.0f}" if cap else "no impact"
            u = use_of_room(margin_need(w, limits).reindex(ten), fade_need, on)
            print(f"    {label:10s} {tag:10s} {annual(r):+7.1%}, Sharpe {sharpe(r, 365):5.2f}, DD {max_dd(r):5.2%}, worst day {r.min():+.2%} | half fade {annual(half):+7.1%} | no fade {annual(nf):+7.1%}, Sharpe {sharpe(nf, 365):5.2f}, DD {max_dd(nf):5.2%} | use median {u.median():.2f}, peak {u.max():.2f}", flush=True)
        print(f"    {label:10s} largest short +300 % {min(shock_squeeze(w.loc[t], 1, 3.0) for t in days):+.1%}, five +100 % {min(shock_squeeze(w.loc[t], 5, 1.0) for t in days):+.1%}", flush=True)


def _dd(r: pd.Series) -> float:
    e = (1 + r.dropna()).cumprod()
    return float((1 - e / e.cummax()).max()) if len(e) else 0.0


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run", "together"])
    a.add_argument("--open-holdout")
    a.add_argument("--only", nargs="*", default=())
    v = a.parse_args()
    if v.cmd == "together":
        run_together()
    else:
        run(v.open_holdout, v.only)

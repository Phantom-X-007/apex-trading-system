"""Can the stack be held, at what size, and what would hurt it? python -m apex.hl_hold margin|capacity|crash

Measurements on seen dates, with today's leverage limits. No rule changes and no trial is added. The venue's real answer on margin needs an account.
"""
from __future__ import annotations

import argparse
import json
import math
import urllib.request
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

import numpy as np
import pandas as pd

from . import hl_xyz as x
from .backtest.metrics import sharpe
from .hl_angles import hl_net, hl_weights
from .hl_edge import TARGET_VOL, binance_funding
from .hl_multi import HOLD_END
from .hl_search3 import extended_panel

HYPE_LTV = 0.65
DEFAULT_LEV = 3                 # a coin no longer listed: the common lowest limit
HYPE_PERP_LEV = 10
MAINT_SHARE = 0.5               # the venue's maintenance margin is half of initial at the highest leverage
CAPITALS = (10_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 2_500_000, 10_000_000, 50_000_000)
IMPACT_Y = 1.0                  # the usual square-root rule: a day's volatility times the root of the share of a day's volume
WEEKEND_ADV = 0.2               # a Sunday night book is a fraction of a day's volume, by assumption
PARTICIPATION = 0.05


def post(body: dict) -> object:
    r = urllib.request.Request("https://api.hyperliquid.xyz/info", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=30) as f:
        return json.loads(f.read())


def leverage_limits(fetch=post) -> Dict[str, int]:
    out = {}
    for body in ({"type": "meta"}, {"type": "meta", "dex": "xyz"}):
        for u in fetch(body)["universe"]:
            out[u["name"]] = int(u["maxLeverage"])
    return out


def margin_need(w: pd.DataFrame, limits: Dict[str, int], default: int = DEFAULT_LEV) -> pd.Series:
    """Initial margin each day as a share of capital: each position's size over its own limit. Tiers that cut leverage for large positions are not included, as they matter only at size."""
    lev = pd.Series({c: limits.get(c, default) for c in w.columns}, dtype=float)
    return (w.abs() / lev).sum(axis=1)


def vol_scale(raw: pd.Series, target: float = TARGET_VOL, lookback: int = 90) -> pd.Series:
    """vol_target's scale by day, so positions can be sized as its returns were."""
    rv = raw.rolling(lookback, min_periods=30).std().shift(1) * math.sqrt(365)
    return (target / rv).clip(upper=25.0).fillna(1.0)


def use_of_room(perp_need: pd.Series, builder_need: pd.Series, hype_on: pd.Series, units: float = 1.0) -> pd.Series:
    """Margin needed over what the book's HYPE can back. All capital buys HYPE, so everything else rests on its loan value. Above 1 the book does not fit. When out of the HYPE trade, capital is cash and backs margin at full value."""
    room = np.where(hype_on.reindex(perp_need.index).fillna(False), units * HYPE_LTV, 1.0)
    hedge = hype_on.reindex(perp_need.index).fillna(False).astype(float) * units / HYPE_PERP_LEV
    return (perp_need + builder_need.reindex(perp_need.index).fillna(0.0) + hedge) / room


def fade_weights(d: Dict[str, object], names_only: Iterable = ()) -> pd.DataFrame:
    """The weekend book as positions held on its Monday row, gross 1, from weekend_fade's own rule."""
    C = d["H4"][[c for c in d["H4"].columns if c.startswith("xyz:")]]
    rows = {}
    for s in pd.date_range(C.index[0].floor("D"), C.index[-1].floor("D"), freq="W-SUN"):
        if s + pd.Timedelta(hours=16) not in C.index or s - pd.Timedelta(hours=28) not in C.index or s - pd.Timedelta(days=2) not in d["P"].index:
            continue
        try:
            leg = x.fade_legs(d, s)
        except (KeyError, ValueError):
            continue
        if len(leg):
            rows[s + pd.Timedelta(days=1)] = leg["w"] * leg["side"]       # fade_legs names a leg's share `w`; reading `share` here once left this always empty
    return pd.DataFrame({k: v for k, v in rows.items() if v is not None}).T.fillna(0.0).sort_index()


def impact_cost(change: pd.DataFrame, capital: float, vol: pd.DataFrame, adv: pd.DataFrame, y: float = IMPACT_Y) -> pd.Series:
    """Added cost as a share of capital each day. change is the share of capital traded in each coin. Square root of size over a day's volume, times a day's volatility, on what was traded. A coin with no volume record is charged at the largest seen that day."""
    q = change.abs() * capital
    frac = (q / adv.reindex_like(change).where(lambda a: a > 0)).clip(upper=1.0)
    frac = frac.where(frac.notna() | (q == 0), 1.0).fillna(0.0)
    return (change.abs() * y * vol.reindex_like(change).fillna(vol.median().median()) * np.sqrt(frac)).sum(axis=1)


def over_participation(change: pd.DataFrame, capital: float, adv: pd.DataFrame, limit: float = PARTICIPATION) -> float:
    """Share of traded dollars above the limit share of that coin's daily volume."""
    q = change.abs() * capital
    over = q.where(q > limit * adv.reindex_like(change), 0.0)
    return float(over.sum().sum() / q.sum().sum()) if q.sum().sum() > 0 else 0.0


def annual(r: pd.Series) -> float:
    r = r.dropna()
    return float((1 + r).prod() ** (365 / max(len(r), 1)) - 1) if len(r) else 0.0


def max_dd(r: pd.Series) -> float:
    e = (1 + r.dropna()).cumprod()
    return float((1 - e / e.cummax()).max()) if len(e) else 0.0


def shock_market(w: pd.Series, beta: pd.Series, move: float) -> float:
    """Every coin moves by its beta times the market's move."""
    return float((w * (np.exp(beta.reindex(w.index).fillna(1.0).clip(0.2, 3.0) * math.log(1 + move)) - 1)).sum())


def shock_squeeze(w: pd.Series, n: int = 5, move: float = 1.0) -> float:
    """The n largest shorts each rise by move at once."""
    return float((w.nsmallest(n).clip(upper=0.0) * move).sum())


def _book() -> dict:
    from . import hl_quant as q
    from .broad import load_universe
    from .fund.hl_shadow import trend_weights
    from .hl_pm import pm_hype
    from .hl_search2 import carry_positions, load_pairs
    D = extended_panel("2026-09-30")
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    sig = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)
    w50, w100 = hl_weights(sig, D), hl_weights(sig, D, top=100)
    raw50, raw100 = hl_net(w50, D)[0], hl_net(w100, D)[0]
    w_trend = trend_weights(P, V, delist_exit=False)               # research: the backtest as it was (HL_EDGE 95)
    raw_trend = hl_net(w_trend, D)[0]
    pairs = load_pairs(quiet=True)
    h = pairs["HYPE"]
    on = carry_positions(h.attrs["funding"], h.index).astype(bool)
    d = x.load()
    fade = x.weekend_fade(d)[0]
    PB, QB, FB = load_universe()
    sig_ml = pd.read_parquet("data/hl/quant/ml_net_sig.parquet").reindex(index=PB.index, columns=PB.columns)
    w_ml = q.neutral_weights(sig_ml, PB, QB)
    raw_ml = q._net(w_ml, PB, QB, FB)[0]
    return {"D": D, "w50": w50, "w100": w100, "raw50": raw50, "raw100": raw100, "w_trend": w_trend, "raw_trend": raw_trend, "on": on, "hy": pm_hype(h, 1.0)[0], "d": d, "fade": fade,
            "w_ml": w_ml, "raw_ml": raw_ml, "PB": PB, "QB": QB, "macro": pd.read_parquet("reports/fund/perp_book_returns.parquet")["macro"], "ten": pd.date_range(fade[fade != 0].index[0], HOLD_END)}


def run_margin() -> None:
    b = _book()
    limits = leverage_limits()
    ten = b["ten"]
    s50, s100, st, sm = vol_scale(b["raw50"]), vol_scale(b["raw100"]), vol_scale(b["raw_trend"]), vol_scale(b["raw_ml"])
    w50 = b["w50"].mul(s50.reindex(b["w50"].index).fillna(1.0), axis=0)
    w100 = b["w100"].mul(s100.reindex(b["w100"].index).fillna(1.0), axis=0)
    wt = b["w_trend"].mul(st.reindex(b["w_trend"].index).fillna(1.0), axis=0)
    wm = b["w_ml"].mul(sm.reindex(b["w_ml"].index).fillna(1.0), axis=0)
    wm.columns = [c[:-4] if str(c).endswith("USDT") else c for c in wm.columns]
    wm = wm.loc[:, ~pd.Index(wm.columns).duplicated()]
    macro_gross = float(json.loads(Path("state/fund/macro_shadow/summary.json").read_text(encoding="utf-8")).get("gross", 0.0) or 0.0)
    fade_on = pd.Series(ten.dayofweek == 0, index=ten).astype(float)
    builders_fade = fade_on / 10.0                          # gross 1 on a Sunday night, across xyz limits mostly 10x
    print(f"limits: main venue {pd.Series([v for k, v in limits.items() if ':' not in k]).value_counts().sort_index().to_dict()}, xyz {pd.Series([v for k, v in limits.items() if ':' in k]).value_counts().sort_index().to_dict()}")
    print(f"gross notional on capital, median: carry 50 {w50.abs().sum(axis=1).reindex(ten).median():.2f}, carry 100 {w100.abs().sum(axis=1).reindex(ten).median():.2f}, trend {wt.abs().sum(axis=1).reindex(ten).median():.2f}, ML {wm.abs().sum(axis=1).reindex(ten).median():.2f}, macro {macro_gross:.2f}. Median limit held by carry 100: {pd.Series({c: limits.get(c, DEFAULT_LEV) for c in w100.columns}).where(w100.reindex(ten).abs().sum() > 0).dropna().median():.0f}x")
    need = {"carry 50": margin_need(w50, limits), "carry 100": margin_need(w100, limits), "trend": margin_need(wt, limits), "ML": margin_need(wm, limits)}
    print("initial margin as a share of capital: median, 95th, peak")
    for k, v in need.items():
        v = v.reindex(ten)
        print(f"  {k:10s} {v.median():5.2f} {v.quantile(.95):5.2f} {v.max():5.2f}")
    macro_need = pd.Series(macro_gross / 10.0, index=ten)
    books = {"full_stack": need["carry 50"], "full_stack_w": need["carry 100"], "full_stack_max": need["carry 100"].add(need["trend"], fill_value=0).add(need["ML"], fill_value=0)}
    print("use of what the HYPE can back. Above 1 does not fit. initial, and at maintenance")
    for k, v in books.items():
        builders = builders_fade + (macro_need if k == "full_stack_max" else 0.0)
        u = use_of_room(v.reindex(ten), builders, b["on"])
        print(f"  {k:16s} median {u.median():5.2f}, 95th {u.quantile(.95):5.2f}, peak {u.max():5.2f}, days over 1: {(u > 1).mean():5.1%} | maintenance median {(u * MAINT_SHARE).median():5.2f}, peak {(u * MAINT_SHARE).max():5.2f}")
    print("HYPE held on", f"{b['on'].reindex(ten).fillna(False).mean():.0%} of days")


def run_capacity() -> None:
    b = _book()
    D, ten = b["D"], b["ten"]
    P, V = D["P"], D["V"]
    vol = np.log(P).diff().rolling(30, min_periods=10).std()
    adv = V.rolling(30, min_periods=10).median().shift(1)
    s100 = vol_scale(b["raw100"])
    w100 = b["w100"].mul(s100.reindex(b["w100"].index).fillna(1.0), axis=0)
    change = w100.diff().abs().fillna(0.0)
    d = b["d"]
    fvol = np.log(d["P"]).diff().rolling(30, min_periods=10).std().median(axis=1)
    fade_adv = x.median_usd(d["Q"])
    print("Cost added by size, by the square-root rule. The carry book, and the fade at a weekend depth assumed to be a fifth of a day's volume. Base costs are already in the backtest.")
    hy, fade = b["hy"], b["fade"]
    base = None
    for c in CAPITALS:
        ic = impact_cost(change, c, vol, adv).reindex(ten).fillna(0.0)
        carry = (b["raw100"] * s100).reindex(ten).dropna() - ic * 1.0
        rows = []
        for t in fade[fade != 0].index:
            sunday = t - pd.Timedelta(days=1)
            fri = sunday - pd.Timedelta(days=2)
            if fri not in fade_adv.index:
                rows.append(0.0)
                continue
            a = fade_adv.loc[fri].dropna()
            a = a[a >= x.MIN_USD]
            if not len(a):
                rows.append(0.0)
                continue
            each = c / max(len(a), 1)                      # about an equal share over the eligible names
            cost = 2 * IMPACT_Y * float(fvol.get(fri, 0.03)) * float(np.sqrt((each / (a * WEEKEND_ADV)).clip(upper=1.0)).mean())
            rows.append(cost)
        fc = pd.Series(rows, index=fade[fade != 0].index).reindex(fade.index).fillna(0.0)
        core = (0.5 * carry + 0.5 * hy).dropna().reindex(ten).dropna()
        r = x.stack_return(core, fade - fc)
        no_fade = x.stack_return(core, fade * 0.0)
        over = over_participation(change.reindex(ten), c, adv)
        print(f"  ${c:>11,d}: carry cost {ic.mean() * 365:6.2%} a year, fade cost {fc[fc != 0].mean():6.2%} a weekend. full_stack_w {annual(r):+7.1%}, Sharpe {sharpe(r, 365):5.2f}, DD {max_dd(r):5.2%}. Without the fade {annual(no_fade):+7.1%}. Carry dollars over {PARTICIPATION:.0%} of volume: {over:5.1%}", flush=True)


def run_crash() -> None:
    from .fund.hl_shadow import trend_weights  # noqa: F401
    b = _book()
    D, ten = b["D"], b["ten"]
    P, V = D["P"], D["V"]
    from . import hl_quant as q
    from .hl_edge import universe
    beta = q.market_beta(P, universe(V, 100)[0]).shift(1)
    s100 = vol_scale(b["raw100"])
    w100 = b["w100"].mul(s100.reindex(b["w100"].index).fillna(1.0), axis=0)
    st = vol_scale(b["raw_trend"])
    wt = b["w_trend"].mul(st.reindex(b["w_trend"].index).fillna(1.0), axis=0)
    both = w100.add(wt, fill_value=0.0)
    print("Shocks to the positions held on each day of the holdout, 2025-07-01 to 2026-09-30, as a share of capital. Worst and median day. Carry 100 alone, then with trend.")
    days = w100.loc["2025-07-01":"2026-09-30"].index
    for name, fn in (("market -30 %", lambda w, t: shock_market(w, beta.loc[t], -0.30)), ("market -50 %", lambda w, t: shock_market(w, beta.loc[t], -0.50)), ("market +50 %", lambda w, t: shock_market(w, beta.loc[t], 0.50)),
                     ("5 largest shorts +50 %", lambda w, t: shock_squeeze(w, 5, 0.5)), ("5 largest shorts +100 %", lambda w, t: shock_squeeze(w, 5, 1.0)), ("largest short +300 %", lambda w, t: shock_squeeze(w, 1, 3.0))):
        a = pd.Series({t: fn(w100.loc[t], t) for t in days})
        c = pd.Series({t: fn(both.loc[t], t) for t in days})
        print(f"  {name:26s} carry worst {a.min():+7.2%}, median {a.median():+7.2%} | with trend worst {c.min():+7.2%}, median {c.median():+7.2%}", flush=True)
    r = {"carry 100": (b["raw100"] * s100), "HYPE": b["hy"], "fade": b["fade"], "trend": (b["raw_trend"] * st), "ML": (b["raw_ml"] * vol_scale(b["raw_ml"]))}
    t = pd.DataFrame(r).reindex(ten).fillna(0.0)
    stack = t["carry 100"] + t["HYPE"] + t["fade"]
    most = stack + t["trend"] + t["ML"]
    print("Actual worst days, ten months:")
    for lab, s in (("full_stack_w", stack), ("plus trend and ML", most)):
        print(f"  {lab:20s} worst {s.min():+.2%} on {s.idxmin().date()}, five worst {s.nsmallest(5).round(4).to_dict()}".replace("Timestamp(", "").replace(" 00:00:00')", "'"), flush=True)
    print("  by leg on full_stack_w's worst day:", t.loc[stack.idxmin()].round(4).to_dict())
    print("Venue failure, as a share of capital: with every asset on one venue the loss is up to everything. With the HYPE short's gain out of reach after HYPE falls 50 %, about -50 %. These are not in any backtest figure.")


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["margin", "capacity", "crash"])
    v = a.parse_args()
    {"margin": run_margin, "capacity": run_capacity, "crash": run_crash}[v.cmd]()

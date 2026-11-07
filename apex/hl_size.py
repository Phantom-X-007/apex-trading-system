"""Trial clusters 145 to 152: size, not selection, and token unlocks. Rules are in docs/HL_EDGE.md section 22, committed before any of this ran.

python -m apex.data.unlocks            the schedules
python -m apex.hl_size run [--open-holdout NAME]   clusters 145, 146 and 149
python -m apex.hl_size hype            cluster 147
python -m apex.hl_size levered         cluster 148
python -m apex.hl_size stack_u         cluster 150
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from . import hl_xyz as x
from .backtest.metrics import sharpe
from .broad import RISK_UNIT, eligible, load_universe
from .data.unlocks import OUT as UNLOCKS
from .hl_angles import HL_DEV, HL_HOLD, hl_net, hl_weights
from .hl_edge import TARGET_VOL, binance_funding, universe
from .hl_hold import HYPE_LTV, HYPE_PERP_LEV, annual, impact_cost, leverage_limits, margin_need, max_dd, shock_squeeze, use_of_room, vol_scale
from .hl_more import Sleeve
from .hl_multi import DEV_END, DEV_START, HOLD_END, HOLD_START, _net
from .hl_plus import COIN_CAP, TOP, capped, capped_book
from .hl_pool import rank_signal, stagger_weights
from .hl_search3 import extended_panel
from .portfolio import vol_target

OPENED = Path("reports/hl_size_holdouts_opened.txt")
BLEND_DAYS = (3, 7, 14, 30)
UNLOCK_DAYS, UNLOCK_TOP, UNLOCK_AHEAD = 14, 100, 400      # the loader must reach past the longest horizon read, or the last days have no signal
HYPE_ADD, HYPE_DROP, HYPE_EXTRA, HYPE_MIN_GAIN = 0.15, 0.10, 1.0, 0.02
LEVELS = (1.0, 1.5, 2.0, 3.0)
CAPITAL = 100_000.0


def rank_weights(sig: pd.DataFrame, D: Dict[str, pd.DataFrame], delay: int = 0, top: int = TOP) -> pd.DataFrame:
    """Cluster 145. Position in proportion to the funding rank across the whole list, not only its top and bottom third. Inverse volatility, a seventh rebalanced each weekday."""
    P, V = D["P"], D["V"]
    elig = universe(V, top)[0]
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (rank_signal(sig, elig) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * RISK_UNIT
    out = sum(w.where(pd.Series(w.index.dayofweek == day, index=w.index), np.nan).ffill().fillna(0.0) for day in range(7)) / 7
    return out.shift(delay).fillna(0.0).where(P.shift(-1).notna(), 0.0)


def blend_signal(fb: pd.DataFrame, V: pd.DataFrame, top: int = TOP, days=BLEND_DAYS) -> pd.DataFrame:
    """Cluster 146. The mean rank of trailing funding over each horizon, so no single horizon's luck decides the book."""
    elig = universe(V, top)[0]
    out = sum(rank_signal(-fb.rolling(n, min_periods=max(n - 2, 1)).sum(), elig) for n in days) / len(days)
    return out.where(elig)


def hype_units(hourly: pd.Series, days: pd.DatetimeIndex, on: pd.Series, extra: float = HYPE_EXTRA, add: float = HYPE_ADD, drop: float = HYPE_DROP) -> pd.Series:
    """Cluster 147. One unit while the sleeve's rule is in. An extra unit, borrowed, when 7-day funding is 15 % a year or more, until it is under 10 %. Each is read at the close, from funding settled before it."""
    ann = hourly.rolling(24 * 7, min_periods=24 * 7).mean() * 24 * 365
    state, out = 0.0, []
    for d in days:
        v = ann[:d + pd.Timedelta(hours=23)]
        now = float(v.iloc[-1]) if len(v) and not np.isnan(v.iloc[-1]) else np.nan
        if not np.isnan(now):
            state = 1.0 if (state == 0.0 and now >= add) else (0.0 if (state == 1.0 and now < drop) else state)
        out.append(state)
    extra_on = pd.Series(out, index=days)
    return on.reindex(days).fillna(0.0) * (1.0 + extra * extra_on)


def hype_book(d: pd.DataFrame, units: pd.Series, borrow: float = 0.05, fund_mult: float = 1.0, cost_mult: float = 1.0, liq_loss: float = 0.05) -> pd.Series:
    """pm_hype with a size that changes. Cost on what is traded, interest on what is above one unit, and the margin model at the largest size."""
    from .hl_edge import PERP_TAKER_BP, SLIP_LARGE_BP
    from .hl_pm import SPOT_SLIP_BP, SPOT_TAKER_BP, liq_rise
    from .hl_search2 import margin_charges
    f = d.attrs["funding"]
    daily = f.groupby(f.index.floor("D")).sum().reindex(d.index).fillna(0.0)
    held = units.shift(1).fillna(0.0)
    hedged = d["spot"].pct_change(fill_method=None).fillna(0.0) - d["perp"].pct_change(fill_method=None).fillna(0.0)
    leg = PERP_TAKER_BP + SLIP_LARGE_BP + SPOT_TAKER_BP + SPOT_SLIP_BP
    r = held * (hedged + daily * fund_mult) - units.diff().abs().fillna(units.abs()) * leg * 1e-4 * cost_mult - (held - 1.0).clip(lower=0.0) * borrow / 365
    charge = margin_charges(held, d["perp"], d["h"], d["l"], leg * cost_mult, liq_loss, False, liq_rise(float(units.max()) if len(units) else 1.0))[0]
    r = r - charge
    return r[(r != 0).idxmax():]


def passes_hype(gain: float, sr: float, sr_base: float, high_borrow: float, half: float) -> bool:
    return gain >= HYPE_MIN_GAIN and sr >= sr_base and high_borrow > 0 and half > 0


def load_unlocks(index: pd.DatetimeIndex, columns, root: Path = UNLOCKS) -> pd.DataFrame:
    out = {}
    for c in columns:
        p = Path(root) / f"{str(c).replace('USDT', '')}.parquet"
        if p.exists():
            out[c] = pd.read_parquet(p)["unlocked"]
    return pd.DataFrame(out).reindex(index.union(pd.date_range(index[0], index[-1] + pd.Timedelta(days=UNLOCK_AHEAD)))).ffill() if out else pd.DataFrame(index=index)


def unlock_signal(U: pd.DataFrame, index: pd.DatetimeIndex, columns, days: int = UNLOCK_DAYS) -> pd.DataFrame:
    """Minus the growth in unlocked tokens over the next 14 days. Short what is about to be sold, long what is not. The schedule is public in advance, as it is read here. A coin not yet unlocking has no signal."""
    u = U.where(U > 0)
    return (-(u.shift(-days) / u - 1.0)).reindex(index=index, columns=columns)


def _note_opened(name: str) -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: Optional[str] = None, only=()) -> None:
    D = extended_panel(HL_HOLD[1])
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    fb = binance_funding(cols, P.index).reindex(columns=cols)
    plain = -fb.rolling(7, min_periods=5).sum()
    blend = blend_signal(fb, V)
    base = capped_book(hl_weights(plain, D, top=TOP), D)[0]
    PB, QB, FB = load_universe()
    U = load_unlocks(PB.index, PB.columns)
    usig = unlock_signal(U, PB.index, PB.columns)
    print("coins with a schedule among the 100 most liquid, by year:", (usig.notna() & eligible(PB, QB, UNLOCK_TOP)[0]).sum(axis=1).groupby(PB.index.year).median().to_dict(), flush=True)

    def noise(g):
        return capped_book(hl_weights(pd.DataFrame(g.standard_normal(P.shape), index=P.index, columns=P.columns).where(P.notna()), D, top=TOP), D)[0]

    def bn(w, c=1.0):
        raw, n = _net(w, PB, QB, FB, c)
        return vol_target(raw, TARGET_VOL, 365), n

    def noise_b(g):
        return bn(stagger_weights(pd.DataFrame(g.standard_normal(PB.shape), index=PB.index, columns=PB.columns).where(usig.notna()), PB, QB, top=UNLOCK_TOP))[0]

    U2 = load_unlocks(PB.index, PB.columns, Path(UNLOCKS) / "insiders")
    usig_in = unlock_signal(U2, PB.index, PB.columns)
    usig_30 = unlock_signal(U, PB.index, PB.columns, 30)
    ub = bn(stagger_weights(usig, PB, QB, top=UNLOCK_TOP))[0]

    def noise_i(g):
        return bn(stagger_weights(pd.DataFrame(g.standard_normal(PB.shape), index=PB.index, columns=PB.columns).where(usig_in.notna()), PB, QB, top=UNLOCK_TOP))[0]

    all_ = [(Sleeve("carry_rank", lambda d, c: capped_book(rank_weights(plain, D, d), D, c), noise, HL_DEV, HL_HOLD, 365, False, 145), base),
            (Sleeve("carry_blend", lambda d, c: capped_book(hl_weights(blend, D, d, top=TOP), D, c), noise, HL_DEV, HL_HOLD, 365, False, 146), base),
            (Sleeve("unlock_short", lambda d, c: bn(stagger_weights(usig, PB, QB, d, top=UNLOCK_TOP), c), noise_b, (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, 149), None),
            (Sleeve("unlock_insider", lambda d, c: bn(stagger_weights(usig_in, PB, QB, d, top=UNLOCK_TOP), c), noise_i, (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, 151), ub),
            (Sleeve("unlock_30", lambda d, c: bn(stagger_weights(usig_30, PB, QB, d, top=UNLOCK_TOP), c), noise_b, (DEV_START, DEV_END), (HOLD_START, HOLD_END), 365, False, 152), ub)]
    for s, ref in all_:
        if (open_holdout and s.name != open_holdout) or (not open_holdout and only and s.name not in only):
            continue
        ok = s.judge()
        if ref is not None:
            a, b = s.dev
            mine, other = sharpe(s.book(0, 1.0)[0][a:b], 365), sharpe(ref[a:b], 365)
            ok = ok and mine > other
            print(f"{'':26s} must beat its base on the same dates: {mine:.2f} against {other:.2f}. {'Beats it' if mine > other else 'FAILS on this, so its holdout stays locked'}", flush=True)
        if open_holdout:
            if not ok:
                raise SystemExit(f"{s.name} did not pass development, so its holdout stays locked")
            _note_opened(s.name)
            s.open_holdout()
            if ref is not None:
                a, b = s.hold
                print(f"{'':26s} its base on the same dates: {sharpe(ref[a:b], 365):.2f}", flush=True)


def run_hype() -> bool:
    from .hl_pm import pm_hype
    from .hl_search2 import carry_positions, load_pairs
    d = load_pairs(quiet=True)["HYPE"]
    f = d.attrs["funding"]
    on = carry_positions(f, d.index)
    u = hype_units(f, d.index, on)
    end = HOLD_END
    r = hype_book(d, u)[:end]
    base, l2 = pm_hype(d, 1.0)[0][:end], pm_hype(d, 2.0)[0][:end]
    gain = annual(r) - annual(base)
    ok = passes_hype(gain, sharpe(r, 365), sharpe(base, 365), annual(hype_book(d, u, borrow=0.10)[:end]), annual(hype_book(d, u, fund_mult=0.5)[:end]))
    print(f"hype_dynamic {r.index[0].date()} to {end}: {annual(r):+.1%} a year, Sharpe {sharpe(r, 365):.2f}, DD {max_dd(r):.2%}, extra unit held {(u > 1).reindex(r.index).mean():.0%} of days. One unit {annual(base):+.1%}, Sharpe {sharpe(base, 365):.2f}. Two units always {annual(l2):+.1%}, Sharpe {sharpe(l2, 365):.2f}", flush=True)
    print(f"  borrow at 10 % {annual(hype_book(d, u, borrow=0.10)[:end]):+.1%}, funding halved {annual(hype_book(d, u, fund_mult=0.5)[:end]):+.1%}, double cost {annual(hype_book(d, u, cost_mult=2.0)[:end]):+.1%}. By year {dict((int(y), round(annual(g), 3)) for y, g in r.groupby(r.index.year))}, one unit {dict((int(y), round(annual(g), 3)) for y, g in base.groupby(base.index.year))}. Trailing 90 days: {annual(r.iloc[-90:]):+.1%} against {annual(base.iloc[-90:]):+.1%}. {'PASSES' if ok else 'FAILS'}", flush=True)
    return ok


def run_levered() -> None:
    from .hl_pm import pm_hype
    from .hl_search2 import carry_positions, load_pairs
    D = extended_panel(HL_HOLD[1])
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    sig = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)
    w0 = hl_weights(sig, D, top=TOP)
    raw = hl_net(w0, D)[0]
    scale = vol_scale(raw)
    d = x.load()
    fade = x.weekend_fade(d)[0]
    h = load_pairs(quiet=True)["HYPE"]
    hy = pm_hype(h, 1.0)[0]
    on = carry_positions(h.attrs["funding"], h.index).astype(bool)
    ten = pd.date_range(fade[fade != 0].index[0], HOLD_END)
    vol = np.log(P).diff().rolling(30, min_periods=10).std()
    adv = V.rolling(30, min_periods=10).median().shift(1)
    limits = leverage_limits()
    days = w0.loc[HL_HOLD[0]:HL_HOLD[1]].index
    print(f"Carry on 100 coins at multiples of 10 % vol, 5 % a coin. Impact at ${CAPITAL:,.0f}. Ten months, seen dates. Then the same with no fade. Use is of what the HYPE can back.")
    for k in LEVELS:
        w = capped(w0, scale * k)
        net = hl_net(w, D)[0]
        ic = impact_cost(w.diff().abs().fillna(0.0), CAPITAL, vol, adv)
        c = (net - ic.reindex(net.index).fillna(0.0))
        core = (0.5 * c + 0.5 * hy).dropna().reindex(ten).dropna()
        r, nf = x.stack_return(core, fade), x.stack_return(core, fade * 0.0)
        hold = c[HL_HOLD[0]:HL_HOLD[1]]
        u = use_of_room(margin_need(w, limits).reindex(ten), pd.Series(ten.dayofweek == 0, index=ten).astype(float) / 10.0, on)
        wh = w.loc[days]
        print(f"  {k * 10:4.0f} % vol: stack {annual(r):+7.1%}, Sharpe {sharpe(r, 365):5.2f}, DD {max_dd(r):5.2%}, worst day {r.min():+.2%} | no fade {annual(nf):+7.1%}, DD {max_dd(nf):5.2%} | carry alone on the holdout {annual(hold):+6.1%}, Sharpe {sharpe(hold, 365):.2f}, DD {max_dd(hold):5.2%} | gross {w.abs().sum(axis=1).reindex(ten).median():.2f}, use median {u.median():.2f}, peak {u.max():.2f} | largest short +300 % {min(shock_squeeze(wh.loc[t], 1, 3.0) for t in days):+.1%}, five +100 % {min(shock_squeeze(wh.loc[t], 5, 1.0) for t in days):+.1%}", flush=True)


def impact_at(both: pd.DataFrame, D: Dict[str, pd.DataFrame], capital: float = CAPITAL) -> pd.Series:
    P, V = D["P"], D["V"]
    return impact_cost(both.diff().abs().fillna(0.0), capital, np.log(P).diff().rolling(30, min_periods=10).std(), V.rolling(30, min_periods=10).median().shift(1))


def run_stack_u() -> None:
    """Cluster 150. The unlock book on this venue's list, capped, added to the stack at each size."""
    from .hl_pm import pm_hype
    from .hl_search2 import carry_positions, load_pairs
    D = extended_panel(HL_HOLD[1])
    P, V, cols = D["P"], D["V"], list(D["P"].columns)
    fund = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)
    usig = unlock_signal(load_unlocks(P.index, P.columns), P.index, P.columns)
    w_c0, w_u0 = hl_weights(fund, D, top=TOP), hl_weights(usig, D, top=TOP)
    sc, su = vol_scale(hl_net(w_c0, D)[0]), vol_scale(hl_net(w_u0, D)[0])
    d = x.load()
    fade = x.weekend_fade(d)[0]
    h = load_pairs(quiet=True)["HYPE"]
    hy, on = pm_hype(h, 1.0)[0], carry_positions(h.attrs["funding"], h.index).astype(bool)
    ten = pd.date_range(fade[fade != 0].index[0], HOLD_END)
    limits = leverage_limits()
    fade_need = pd.Series(ten.dayofweek == 0, index=ten).astype(float) / 10.0
    days = w_c0.loc[HL_HOLD[0]:HL_HOLD[1]].index
    print("Ten months, seen dates. Carry at 10 % and 20 % vol, each book capped at 5 % a coin. Then the unlock book added at each share. Netted, and the cap applies to what is held after netting.")
    for k in (1.0, 2.0):
        for share in (0.0, 0.5, 1.0):
            wc = capped(w_c0, sc * k)
            wu = capped(w_u0, su) * share
            both = wc.add(wu, fill_value=0.0).clip(-COIN_CAP, COIN_CAP)      # the cap holds on what is actually held, after netting
            net = hl_net(both, D)[0]
            core = (0.5 * net + 0.5 * hy).dropna().reindex(ten).dropna()
            r, nf = x.stack_return(core, fade), x.stack_return(core, fade * 0.0)
            ic = impact_at(both, D).reindex(net.index).fillna(0.0)
            core_i = (0.5 * (net - ic) + 0.5 * hy).dropna().reindex(ten).dropna()
            u = use_of_room(margin_need(both, limits).reindex(ten), fade_need, on)
            wh = both.loc[days]
            print(f"  carry {k * 10:2.0f} % + {share:.1f} unlock: stack {annual(r):+7.1%}, Sharpe {sharpe(r, 365):5.2f}, DD {max_dd(r):5.2%} | half fade {annual(x.stack_return(core, fade * 0.5)):+7.1%} | no fade {annual(nf):+7.1%}, Sharpe {sharpe(nf, 365):5.2f}, DD {max_dd(nf):5.2%} | at ${CAPITAL:,.0f} with carry impact {annual(x.stack_return(core_i, fade)):+7.1%}, no fade {annual(x.stack_return(core_i, fade * 0.0)):+7.1%} | use median {u.median():.2f}, peak {u.max():.2f} | largest short +300 % {min(shock_squeeze(wh.loc[t], 1, 3.0) for t in days):+.1%}", flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("cmd", choices=["run", "hype", "levered", "stack_u"])
    a.add_argument("--open-holdout")
    a.add_argument("--only", nargs="*", default=())
    v = a.parse_args()
    {"hype": run_hype, "levered": run_levered, "stack_u": run_stack_u}.get(v.cmd, lambda: run(v.open_holdout, v.only))()

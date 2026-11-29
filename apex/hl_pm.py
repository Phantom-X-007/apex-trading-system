"""Trial cluster 61: hype_carry financed under portfolio margin. Rules are in docs/HL_EDGE.md section 10, committed before any of this ran.

python -m apex.hl_pm

The same edge at a lower capital charge. It is not a new signal, and nothing here has been seen working on a real account.
"""
from __future__ import annotations

from typing import Dict, Tuple

import pandas as pd

from .backtest.metrics import sharpe
from .hl_edge import PERP_TAKER_BP, SLIP_LARGE_BP, SPOT_SLIP_BP, SPOT_TAKER_BP, TARGET_VOL, _show, carry_positions, report
from .hl_multi import HOLD_END, active_book
from .hl_search2 import LIQ_LOSS, LIQ_RISE, ROT_CAPITAL, load_pairs, margin_charges

LEVELS = (1.0, 1.5, 2.0)
BORROW = 0.05
LTV = 0.65
MAINT = 0.05                 # HYPE's 10x perp maintenance margin is half its initial margin
LIQ_AT = 0.95                # the published portfolio margin ratio

# B2 representatives fixed from the original low-leverage PM and diversified multi records.
CANONICAL_PM_VARIANTS = frozenset({"pm_core_10", "multi_10"})
ARCHIVED_NOISY_PM_VARIANTS = frozenset({
    "pm_core_15", "pm_core_20", "multi_20", "multi_30", "pm_core_7", "pm_core_w",
    "pm_core_c2", "pm_core_c", "pm_core_n", "pm_core_m", "pm_core_b", "pm_core_90",
    "pm_core_band", "pm_core_slow",
})


def select_pm_variants(results: dict, *, canonical_only: bool = False) -> dict:
    """Select the PM/multi family for reporting without ranking on observed scores."""
    names = CANONICAL_PM_VARIANTS if canonical_only else CANONICAL_PM_VARIANTS | ARCHIVED_NOISY_PM_VARIANTS
    return {name: row for name, row in results.items() if name in names}


def liq_rise(units: float) -> float:
    """The rise from the last reference at which the published formula liquidates, with b borrowed per unit. Our reading, and unconfirmed."""
    threshold = 0.5 + 0.5 * LTV
    borrowed = max(units - 1.0, 0.0) / units
    return (1 - borrowed) / (1 + MAINT - LIQ_AT * threshold) - 1


def pm_hype(d: pd.DataFrame, units: float, borrow: float = BORROW, fund_mult: float = 1.0, cost_mult: float = 1.0, rise: float = None, liq_loss: float = LIQ_LOSS) -> Tuple[pd.Series, int, dict]:
    """Daily return on capital of holding `units` of hedged HYPE per unit of capital, while the carry rule is in the trade."""
    f = d.attrs["funding"]
    daily_f = f.groupby(f.index.floor("D")).sum().reindex(d.index).fillna(0.0)
    pos = carry_positions(f, d.index)
    held = pos.shift(1).fillna(0.0)
    hedged = d["spot"].pct_change(fill_method=None).fillna(0.0) - d["perp"].pct_change(fill_method=None).fillna(0.0)
    leg_bp = PERP_TAKER_BP + SLIP_LARGE_BP + SPOT_TAKER_BP + SPOT_SLIP_BP
    change = pos.diff().abs().fillna(pos)
    r = units * (held * (hedged + daily_f * fund_mult) - change * leg_bp * 1e-4 * cost_mult)
    r = r - held * max(units - 1.0, 0.0) * borrow / 365
    charge, resizes, liqs = margin_charges(held * units, d["perp"], d["h"], d["l"], leg_bp * cost_mult, liq_loss, False, liq_rise(units) if rise is None else rise)
    r = r - charge
    return r[(r != 0).idxmax():], int(change.sum()), {"resizes": resizes, "liquidations": liqs}


def legacy(d: pd.DataFrame) -> pd.Series:
    """The old capital charge through this code. It must equal fixed_with_margin(['HYPE']) exactly, which is the check on everything else here."""
    return pm_hype(d, 1 / ROT_CAPITAL, borrow=0.0, rise=LIQ_RISE)[0]


def run(*, canonical_only: bool = False) -> None:
    from .broad import load_universe, run as broad_run, sleeves as broad_sleeves
    from .hl_multi import TOP, throttled
    from .hl_search2 import fixed_with_margin
    from .hl_search3 import binance_carry_record
    from .portfolio import vol_target

    data = load_pairs(quiet=True)
    d = data["HYPE"]
    old, nh, counts = fixed_with_margin(data, ["HYPE"])
    gap = (legacy(d) - old).dropna().abs().max()
    print(f"check: old capital charge through this code against the record, largest daily difference {gap:.2e}. Record resizes {counts['resizes']}, liquidations {counts['liquidations']}", flush=True)
    bc, nb = binance_carry_record()
    start = old.index[0]
    core = (0.5 * bc + 0.5 * old).dropna()[start:HOLD_END]
    _show("hl_core, same dates", report(core, nb + nh))

    def book(h: pd.Series) -> pd.Series:
        return (0.5 * bc + 0.5 * h).dropna()[start:HOLD_END]

    for units in LEVELS[:1] if canonical_only else LEVELS:
        h, _, c = pm_hype(d, units)
        r = book(h)
        print(f"L {units}: liquidation level +{liq_rise(units):.0%}, resizes {c['resizes']}, liquidations {c['liquidations']}, sleeve Sharpe {sharpe(h[start:HOLD_END], 365):.2f}, sleeve trailing 12m {(1 + h[:HOLD_END].iloc[-365:]).prod() - 1:+.2%}", flush=True)
        _show(f"pm_core L {units}", report(r, nb + nh))
        for label, kw in (("borrow 10 %", {"borrow": 0.10}), ("funding cut by half", {"fund_mult": 0.5})):
            s = book(pm_hype(d, units, **kw)[0])
            eq = (1 + s).cumprod()
            print(f"{'':26s} {label:20s} Sharpe {sharpe(s, 365):5.2f}, CAGR {eq.iloc[-1] ** (365 / len(s)) - 1:6.1%}, max DD {(1 - eq / eq.cummax()).max():5.1%}, trailing 12m {(1 + s.iloc[-365:]).prod() - 1:+.2%}", flush=True)
        print(f"{'':26s} trailing 12m {(1 + r.iloc[-365:]).prod() - 1:+.2%}, worst day {r.min():.2%}", flush=True)
    P, Q, F = load_universe()
    trend = vol_target(broad_run(broad_sleeves(P, Q, F, TOP)["ts_trend"], P, Q, F, TOP)["net"], TARGET_VOL, 365)
    active = active_book({"binance_carry": bc, "ts_trend": trend})
    _show("hl_multi 10 %, L 1", report(throttled(active, pm_hype(d, 1.0)[0], TARGET_VOL, throttle=False)[start:HOLD_END], nb + nh))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--canonical-only", action="store_true")
    run(canonical_only=parser.parse_args().canonical_only)

"""The meme book on Hyperliquid perps: carry, trend and the weekend fade on meme coins only, under meme-specific caps. Rules: docs/pending/meme_perps.md.

python -m apex.meme_perps run                  development only (2023-06-13 to 2025-06-30)
python -m apex.meme_perps run --open-holdout   the locked period (2025-07-01 to 2026-09-30), once

Why: carry (clusters 38, 42, 49), trend (cluster 42) and the weekend fade (cluster 83 on crypto, 62 on stock perps) are the three families that
have carried the core book, but every test of them took the 50 largest coins by volume, where memes are a few names among many. Nobody has
asked whether they work where retail lottery demand is concentrated, nor what the same rules do under caps a thin, violent market needs.
Memes are the thinnest and most crowded coins on the venue, so the cost model scales slippage by the inverse of liquidity instead of
charging a flat 2 or 6 bp.

Reused, not rewritten: the carry signal and balanced() of hl_edge, the trend rule of fund/hl_shadow.trend_weights (its direction only), the
weekend signal of hl_more, the delisting exit of HL_EDGE 95 (hl_edge.delist_mask / delist_penalty), the daily panel of hl_search3.extended_panel,
the taker fee of venue_profiles, the gates of hl_edge.report. The core book's weekend fade (hl_xyz, stack_exec.fade_targets) waits for stock
markets to reopen, so it has no meaning on a coin that never closes; the weekend family here is cluster 83's rule on the meme list.

Caps (a book of 5 % a coin cannot be run by the live code, which has no meme sleeve, so this is a study only):
- each coin at most COIN_CAP (5 %) of the book, gross at most GROSS_CAP (1x). Weights are clipped, not redistributed: where fewer than 20 coins
  trade, gross sits under 1x, and that is the cap at work, not a bug.
- a coin trades only when its 7-day median daily dollar volume, to the previous close, is at least MIN_VOL_USD.

Survivorship, stated up front: the meme tag is today's (the sector map and the hand list are as of 2026-11-20), so coins that became big enough to
be tagged are in; coins that were delisted and never tagged are not. The random-sign control shares it and is symmetric, so what is left is a
bias toward trend. A pass is read with that in mind.

Nothing here sends an order or writes anything a book reads. It is research: stdout only.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .fund.hl_shadow import trend_weights
from .hl_edge import balanced, delist_mask, delist_penalty, report
from .hl_more import weekend_signal
from .venue_profiles import profile

SECTORS = Path("data/events/sectors.json")
OPENED = Path("reports/meme_perps_holdouts_opened.txt")
DEV = ("2023-06-13", "2025-06-30")
HOLD = ("2025-07-01", "2026-09-30")
DEV_SHARPE, HOLD_SHARPE = 0.75, 0.5             # as every earlier venue-native cluster (hl_multi, hl_xyz)
CONTROL_RUNS, CONTROL_SEED = 30, 37

# Hand-made on 2026-11-20 from what the owner named and the best-known meme perps on Hyperliquid: the sector map (data/events/sectors.json,
# CoinGecko's meme category) is read first and this list is added to it, so a coin the map misses is still there. Names the venue does not
# list (or never listed) are ignored and printed by run(). "k" names are Hyperliquid's 1000x contracts (kPEPE is 1000 PEPE).
HAND_MEMES: Tuple[str, ...] = (
    "kPEPE", "FARTCOIN", "WIF", "POPCAT", "kBONK", "kSHIB", "MEW", "BRETT", "TRUMP", "PENGU", "USELESS", "PUMP",
    "DOGE", "kFLOKI", "kNEIRO", "GOAT", "MOODENG", "PNUT", "CHILLGUY", "TURBO", "BOME", "PEOPLE", "SPX", "MELANIA", "VINE",
)

# Caps and filters. Every number is fixed here before any result was seen.
COIN_CAP = 0.05                 # of the book, per coin
GROSS_CAP = 1.0                 # of the book, summed |weight|
MIN_VOL_USD = 5e6               # 7-day median of daily dollar volume, known at the previous close
MIN_AGE_DAYS = 60               # a coin trades from its 61st priced day (its volatility and trend windows need it)
MIN_NAMES = 6                   # fewer eligible coins than this and carry is flat (thirds of 6 are 2 and 2)
SHARES = {"carry": 1 / 3, "trend": 1 / 3, "weekend": 1 / 3}     # of the book's risk, fixed, not fitted

# Cost: the venue's taker fee, plus slippage that rises as liquidity falls. 2 bp at $100M a day is hl_edge's SLIP_LARGE_BP for the largest
# coins; it grows as 1 / volume to a ceiling, so a $5M coin pays 30 bp a side, not the flat 6 bp the 50-coin tests charged.
SLIP_REF_BP, SLIP_REF_USD = 2.0, 100e6
SLIP_MIN_BP, SLIP_MAX_BP = 2.0, 30.0


def fee_bp() -> float:
    return profile("hyperliquid").taker_bp


# ------------------------------------------------------------------------------------------------ the universe
def meme_universe(columns, sectors: Path = SECTORS) -> Tuple[List[str], str]:
    """(coins among `columns`, where the list came from). The sector map's meme categories, then the hand list added; the hand list alone when the map is absent."""
    cols = list(columns)
    found, source = set(), "hand list (no sector map)"
    p = Path(sectors)
    if p.exists():
        raw = json.loads(p.read_text(encoding="utf-8"))
        syms = {str(s).upper() for k, v in raw.items() if "meme" in str(k).lower() and isinstance(v, list) for s in v}
        for c in cols:
            base = c[1:] if len(c) > 1 and c[0] == "k" and c[1:].isupper() else c        # kPEPE is 1000 PEPE: the map lists PEPE
            if base.upper() in syms:
                found.add(c)
        source = f"sector map ({len(found)}) plus hand list"
    found |= {c for c in HAND_MEMES if c in cols}
    return sorted(found), source


def adv(V: pd.DataFrame) -> pd.DataFrame:
    """7-day median daily dollar volume to the previous close: what was known when the day opened."""
    return V.rolling(7, min_periods=5).median().shift(1)


def eligible(P: pd.DataFrame, V: pd.DataFrame, min_usd: float = MIN_VOL_USD) -> pd.DataFrame:
    age = P.notna().cumsum().shift(1)
    return (adv(V) >= min_usd) & (age > MIN_AGE_DAYS) & P.notna()


def slip_bp(V: pd.DataFrame) -> pd.DataFrame:
    """Per side, in bp: SLIP_REF_BP at SLIP_REF_USD a day, inversely with volume, between the floor and the ceiling."""
    return (SLIP_REF_BP * SLIP_REF_USD / adv(V).where(adv(V) > 0)).clip(SLIP_MIN_BP, SLIP_MAX_BP).fillna(SLIP_MAX_BP)


# ------------------------------------------------------------------------------------------------ the three families (signs only)
def carry_sides(F: pd.DataFrame, elig: pd.DataFrame, min_names: int = MIN_NAMES) -> pd.DataFrame:
    """hl_edge's native_carry: short the third paying longs most, long the third paying shorts most, 7-day funding, re-set on Mondays."""
    s = balanced((-F.rolling(7, min_periods=5).sum()).where(elig), min_names)
    return s.where(pd.Series(s.index.dayofweek == 0, index=s.index), np.nan).ffill().fillna(0.0)


def trend_sides(P: pd.DataFrame, V: pd.DataFrame, elig: pd.DataFrame) -> pd.DataFrame:
    """The crypto book's trend rule (sign of the 20, 60 and 120-day moves), fund/hl_shadow.trend_weights over the meme columns; its direction only."""
    w = trend_weights(P, V, delist_exit=True)
    return np.sign(w).where(elig, 0.0).fillna(0.0)


def weekend_sides(P: pd.DataFrame, elig: pd.DataFrame, min_names: int = MIN_NAMES) -> pd.DataFrame:
    """Cluster 83: at Sunday's close, long the worst third of Saturday and Sunday's move and short the best; out at Monday's close."""
    return balanced(weekend_signal(P).where(elig), min_names)


def spells_random(sides: pd.DataFrame, rng: np.random.Generator) -> pd.DataFrame:
    """The control: the same coins on the same days for the same spells, each spell given a random sign. Timing, selection and turnover are kept, direction is not."""
    out = np.zeros(sides.shape)
    a = sides.to_numpy()
    for j in range(a.shape[1]):
        col, i = a[:, j], 0
        while i < len(col):
            if col[i] == 0:
                i += 1
                continue
            k = i
            while k + 1 < len(col) and col[k + 1] == col[i]:
                k += 1
            out[i:k + 1, j] = rng.choice([-1.0, 1.0])
            i = k + 1
    return pd.DataFrame(out, index=sides.index, columns=sides.columns)


# ------------------------------------------------------------------------------------------------ sizing and the book
def size(sides: pd.DataFrame, P: pd.DataFrame, coin_cap: float = COIN_CAP, gross: float = GROSS_CAP, weekly: bool = False) -> pd.DataFrame:
    """Inverse-volatility weights (30-day), summed |w| set to `gross` on each day with a position, each coin then clipped to coin_cap.
    Clipped, not redistributed: the book is under-invested wherever the cap binds. weekly: sized on Mondays and held fixed to the next
    Monday, as hl_edge's weekly books are, so volatility drift is not traded between."""
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (sides / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = (w.div(w.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * gross).clip(-coin_cap, coin_cap)
    if weekly:
        w = w.where(pd.Series(w.index.dayofweek == 0, index=w.index), np.nan).ffill().fillna(0.0)
    return w


def combine(parts: Dict[str, pd.DataFrame], shares: Dict[str, float] = SHARES, coin_cap: float = COIN_CAP, gross: float = GROSS_CAP) -> pd.DataFrame:
    """A fixed share of each family's weights, netted coin by coin before costs, then the caps once more (gross scaled down, never up)."""
    w = sum(parts[k] * shares[k] for k in parts)
    w = w.clip(-coin_cap, coin_cap)
    g = w.abs().sum(axis=1)
    return w.mul((gross / g).clip(upper=1.0).fillna(1.0), axis=0)


def pnl(w: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, delay: int = 0, cost_mult: float = 1.0) -> Tuple[pd.Series, int]:
    """Net daily record as a fraction of the book. Held weight earns the next day's return less funding as paid, minus fee plus slippage on
    every change of weight; a coin whose data stops is closed on the first day without a price and charged delist_penalty (HL_EDGE 95)."""
    w = w.shift(delay).fillna(0.0).where(delist_mask(P, True), 0.0)
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    bp = slip_bp(V).reindex_like(w) + fee_bp()
    cost = (change * bp * 1e-4 * cost_mult).sum(axis=1) + delist_penalty(held, P) * cost_mult
    net = (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - (held * F.reindex_like(held).fillna(0.0)).sum(axis=1) - cost
    on = w.abs().sum(axis=1) > 0                       # from the first entry, so its cost is in the record
    return (net[on.idxmax():] if on.any() else net.iloc[0:0]), int((change > 1e-12).sum().sum())


def families(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, rng: Optional[np.random.Generator] = None) -> Dict[str, pd.DataFrame]:
    """Each family's sized weights on the meme columns of the panel. rng: random signs, the control."""
    elig = eligible(P, V)
    sides = {"carry": carry_sides(F, elig), "trend": trend_sides(P, V, elig), "weekend": weekend_sides(P, elig)}
    if rng is not None:
        sides = {k: spells_random(s, rng) for k, s in sides.items()}
    return {k: size(s, P, weekly=(k == "carry")) for k, s in sides.items()}


def book(panel: Dict[str, pd.DataFrame], coins: List[str], delay: int = 0, cost_mult: float = 1.0, rng: Optional[np.random.Generator] = None,
         parts: Optional[Tuple[str, ...]] = None) -> Tuple[pd.Series, int]:
    """The meme book (all three families, or `parts`) on the coins' columns of a panel with P, V and F."""
    P, V, F = (panel[k][coins] for k in ("P", "V", "F"))
    fam = families(P, V, F, rng)
    use = {k: v for k, v in fam.items() if parts is None or k in parts}
    shares = {k: 1 / len(use) for k in use} if parts else SHARES
    return pnl(combine(use, shares), P, V, F, delay, cost_mult)


# ------------------------------------------------------------------------------------------------ the bar
def passes_dev(base: float, late: float, double: float, control_mean: float, control_sd: float) -> bool:
    return base > DEV_SHARPE and late > 0 and double > 0 and base > control_mean + 2 * control_sd


def survives(base: float, late: float, double: float) -> bool:
    return base > HOLD_SHARPE and late > 0 and double > 0


def controls(panel: Dict[str, pd.DataFrame], coins: List[str], start: str, end: str, runs: int = CONTROL_RUNS, seed: int = CONTROL_SEED) -> Tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    x = [sharpe(book(panel, coins, rng=rng)[0][start:end], 365) for _ in range(runs)]
    return float(np.mean(x)), float(np.std(x)), float(np.max(x))


def measure(panel: Dict[str, pd.DataFrame], coins: List[str], period: Tuple[str, str], holdout: bool = False, runs: int = CONTROL_RUNS) -> dict:
    s, e = period
    r, n = book(panel, coins)
    base = sharpe(r[s:e], 365)
    late = sharpe(book(panel, coins, delay=1)[0][s:e], 365)
    double = sharpe(book(panel, coins, cost_mult=2.0)[0][s:e], 365)
    mean, sd, best = controls(panel, coins, s, e, runs)
    each = {k: sharpe(book(panel, coins, parts=(k,))[0][s:e], 365) for k in SHARES}
    ok = survives(base, late, double) if holdout else passes_dev(base, late, double, mean, sd)
    return {"sharpe": base, "late": late, "double": double, "control_mean": mean, "control_sd": sd, "control_best": best, "families": each,
            "report": report(r[s:e], n, 365), "passes": ok}


def _note_opened(name: str = "meme_perps") -> None:
    OPENED.parent.mkdir(parents=True, exist_ok=True)
    if OPENED.exists() and name in OPENED.read_text(encoding="utf-8").split():
        print(f"note: {name}'s holdout was opened before, so this repeats the same numbers and is not new evidence")
    with open(OPENED, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def show(label: str, m: dict) -> None:
    rep = m["report"]
    print(f"{label:18s} SR {m['sharpe']:5.2f}  CAGR {rep['cagr']:6.1%}  DD {rep['max_dd']:5.1%}  worst day {rep['worst_period']:6.1%}  trades {rep['trades']}  "
          f"late {m['late']:.2f}  double cost {m['double']:.2f}", flush=True)
    print(f"{'':18s} control mean {m['control_mean']:.2f} sd {m['control_sd']:.2f} best {m['control_best']:.2f}; one family at a time "
          + ", ".join(f"{k} {v:.2f}" for k, v in m["families"].items()), flush=True)


def main(argv: Optional[List[str]] = None, load: Optional[Callable[[], Dict[str, pd.DataFrame]]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const="open", default=None, choices=["open", "meme_perps"],
                    help="the research queue passes its reading name after it: 'meme_perps holdout meme_perps'")
    a = ap.parse_args(argv)
    if load is None:
        from .hl_search3 import extended_panel
        load = lambda: extended_panel(HOLD[1])
    panel = load()
    coins, source = meme_universe(panel["P"].columns)
    print(f"universe: {len(coins)} coins from {source}: {', '.join(coins)}")
    print("hand-list names not on the venue: " + (", ".join(c for c in HAND_MEMES if c not in panel["P"].columns) or "none"), flush=True)
    m = measure(panel, coins, DEV)
    show("meme_perps dev", m)
    print("PASSES development" if m["passes"] else "fails development: the holdout stays locked", flush=True)
    if a.open_holdout and not m["passes"]:
        print("the holdout is opened only for a book that passed development, so it stays locked", flush=True)
    elif a.open_holdout:
        _note_opened()
        h = measure(panel, coins, HOLD, holdout=True)
        show("meme_perps HOLDOUT", h)
        print("SURVIVES the holdout" if h["passes"] else "fails the holdout", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

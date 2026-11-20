"""Maker versions of cluster 46 (the venue funding gap, hedged) and cluster 243 (BTC leads alts), costed on the recorded tape. SKELETON: research only.

Why: both rules had a real signal before cost and failed after it (46: holdout earned 7.7 %/yr against 9.6 %/yr of taker cost; 243: positive before cost,
negative after). ESTATE_LEDGER task 34 left one question open: would resting orders instead of crossing the spread cost little enough to turn them? The
fill model is not new: apex/maker_exec.py (cluster 251) already fills a resting order from the tape conservatively (back of the queue, queue shrinks only
by trades at the price, cancellations never credited, volume through the price size-limited, the rest crossed at a deadline, drift while waiting charged).
This module only supplies the orders those two rules would send, runs them through that model, and turns the saving into a verdict on the registered bar
(docs/pending/maker_46_243.md). It places nothing and holds no keys.

What the tape can and cannot do for this (details in the registration):
  can      trades with the aggressor's side, best bid and offer (at most one a second) with sizes, 20 levels of depth every 10 s, funding and open interest
  cannot   see cancellations (so the queue position is pessimistic and the fill rate a lower bound), see our own maker fills (the model has never been checked
           against one), or hold Binance (cluster 46's other leg stays a taker order and is not modelled here)

Pieces: tape_ready (is there enough tape, which coins are missing), events_243 (the rule's order list from hourly closes), to_orders (any order list in the
form maker_exec.run takes), price (run the policies), saving (per-cycle saving vs crossing, with its error bar), verdict (the registered bar).
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

import numpy as np
import pandas as pd

from .tape_io import hour_paths

H_MS = 3_600_000
WIN = 720                         # cluster 243: 30 days of hours
TARGET_VOL, MAX_W = 0.40, 2.0     # cluster 243's sizing, as bayes_v2's vol_weight
MIN_DAYS = 56                     # eight weeks of tape, the registered minimum before a verdict (docs/pending/maker_46_243.md)
MIN_CYCLES = 30                   # decision times the maker orders must cover
ORDER_COLS = ["src", "cycle", "t", "coin", "side", "qty", "usd", "own_mid", "real_slip_bp"]       # maker_exec.load_orders' form
POLICY_PICK = ("B", "C", "D")     # maker_exec.POLICIES, A being the crossing baseline


# ------------------------------------------------------------------------------------------------ what the tape has
def coins_on_tape(root: Path, kind: str = "bbo") -> set:
    """The coins in the newest hour file of a kind: the recorder's list only grows, so the newest hour names them all."""
    from .tape_io import read_path
    files = hour_paths(root, kind)
    if not files:
        return set()
    d = read_path(files[-1], usecols=["coin"])
    return set(d["coin"].astype(str))


def tape_ready(root: Path, coins: Iterable[str], cycles: int = 0, min_days: float = MIN_DAYS, min_cycles: int = MIN_CYCLES) -> dict:
    """Whether a verdict can be read yet, and what is missing, in words. cycles: decision times the rule's orders cover on the tape so far."""
    root = Path(root)
    need = ["bbo", "trades", "book"]
    files = {k: hour_paths(root, k) for k in need}
    days = len(files["bbo"]) / 24.0
    missing_kinds = [k for k in need if not files[k]]
    have = coins_on_tape(root)
    missing_coins = sorted(set(coins) - have) if have else sorted(set(coins))
    why = []
    if missing_kinds:
        why.append(f"no {', '.join(missing_kinds)} on the tape")
    if days < min_days:
        why.append(f"{days:.1f} of {min_days:.0f} days of tape")
    if missing_coins:
        why.append(f"{len(missing_coins)} coin(s) not on tape: {', '.join(missing_coins[:8])}")
    if cycles < min_cycles:
        why.append(f"{cycles} of {min_cycles} decision times covered")
    return {"ready": not why, "days": days, "missing_kinds": missing_kinds, "missing_coins": missing_coins, "cycles": cycles, "why": why}


# ------------------------------------------------------------------------------------------------ the rules' orders
def events_243(btc: pd.Series, alts: pd.DataFrame, k: float, hold_h: int, equity: float = 10_000.0, win: int = WIN) -> pd.DataFrame:
    """Cluster 243's trades as the orders they need, from hourly closes (index = bar open time, UTC, hourly). Rule as registered in apex/lead_lag.py:
    at a bar's close t, if BTC's last-hour return exceeds k sd of its hourly returns over the 720 hours before t, each alt with a beta takes
    sign(beta x r_btc - r_alt), weight 1/N x its vol scale (40 % annual, capped 2x); held hold_h hours; a new trigger inside a hold replaces the book.
    Returns one row per change of an alt's weight, in maker_exec's order form, decided at t (ms). No look-ahead: sd and beta stop before t."""
    r_btc = btc.pct_change()
    r = alts.pct_change()
    sd = r_btc.shift(1).rolling(win, min_periods=win).std()
    trig = (r_btc.abs() > k * sd)
    cov = r.apply(lambda c: c.shift(1).rolling(win, min_periods=win).cov(r_btc.shift(1)))
    var = r_btc.shift(1).rolling(win, min_periods=win).var()
    beta = cov.div(var, axis=0)
    vol = r.rolling(win, min_periods=win).std() * math.sqrt(8760)               # through t, as the rule
    scale = (TARGET_VOL / vol).clip(upper=MAX_W)
    gap = beta.mul(r_btc, axis=0) - r
    idx = list(btc.index)
    book: Dict[str, float] = {}
    expire = None
    rows: List[dict] = []
    for i, t in enumerate(idx):
        new = dict(book)
        if expire is not None and i >= expire:
            new, expire = {}, None
        if bool(trig.iloc[i]) and not math.isnan(float(sd.iloc[i])):
            live = [c for c in alts.columns if not (math.isnan(beta.iloc[i][c]) or math.isnan(gap.iloc[i][c]) or math.isnan(scale.iloc[i][c]))]
            new = {c: float(np.sign(gap.iloc[i][c]) * scale.iloc[i][c] / len(live)) for c in live if gap.iloc[i][c] != 0} if live else {}
            expire = i + hold_h
        t_dec = int((t + pd.Timedelta(hours=1)).value // 1_000_000)                 # the bar's close
        for c in sorted(set(book) | set(new)):
            d = new.get(c, 0.0) - book.get(c, 0.0)
            if abs(d) > 1e-12:
                rows.append({"t": t_dec, "coin": c, "side": int(np.sign(d)), "usd": abs(d) * equity, "own_mid": float(alts[c].iloc[i])})
        book = new
    return to_orders(pd.DataFrame(rows, columns=["t", "coin", "side", "usd", "own_mid"]), src="rule243")


def to_orders(legs: pd.DataFrame, src: str = "rule") -> pd.DataFrame:
    """Any list of legs (t in ms, coin, side +1/-1, usd, own_mid) in the form maker_exec.run takes. Cluster 46's legs come from tradfi_fund's own entries
    and exits on the Hyperliquid side only (its Binance leg is not on the tape and stays a taker order)."""
    need = {"t", "coin", "side", "usd", "own_mid"}
    if not need <= set(legs.columns):
        raise ValueError(f"legs need columns {sorted(need)}")
    d = legs.copy()
    d["side"] = d["side"].astype(int)
    if (d["side"].abs() != 1).any() or (d["usd"] <= 0).any() or (d["own_mid"] <= 0).any():
        raise ValueError("side must be +1 or -1, usd and own_mid positive")
    d["qty"] = d["usd"] / d["own_mid"]
    d["src"] = src
    d["cycle"] = pd.to_datetime(d["t"], unit="ms").dt.strftime("%Y-%m-%dT%H")
    d["real_slip_bp"] = np.nan
    return d.sort_values("t").reset_index(drop=True)[ORDER_COLS]


# ------------------------------------------------------------------------------------------------ costing and the bar
def price(orders: pd.DataFrame, root: Path) -> pd.DataFrame:
    """Every order under every maker_exec policy, from the tape (the fill model is maker_exec's, unchanged)."""
    from . import maker_exec
    return maker_exec.run(orders, Path(root))


def saving(res: pd.DataFrame, policy: str) -> dict:
    """Per decision time (orders sent together share the market's drift, so they are one observation), the dollar-weighted bp saved against crossing,
    then the mean and its standard error over decision times. Only orders every policy could be costed on."""
    ok = res[res["on_tape"] & res["policy"].notna()]
    full = ok.groupby("i")["policy"].nunique()
    ok = ok[ok["i"].isin(full[full == ok["policy"].nunique()].index)]
    if policy not in set(ok["policy"]) or "A" not in set(ok["policy"]):
        return {"cycles": 0, "saved_bp": float("nan"), "se_bp": float("nan"), "full_passive": float("nan")}
    a = ok[ok["policy"] == "A"].set_index("i")
    p = ok[ok["policy"] == policy].set_index("i")
    p = p.assign(saved=a["cost_bp"].reindex(p.index) - p["cost_bp"])
    per = p.groupby("cycle").apply(lambda x: pd.Series({"bp": float((x["saved"] * x["usd"]).sum() / x["usd"].sum()), "fp": float(x["full_passive"].mean())}))
    n = len(per)
    se = float(per["bp"].std(ddof=1) / math.sqrt(n)) if n > 1 else float("nan")
    return {"cycles": n, "saved_bp": float(per["bp"].mean()), "se_bp": se, "full_passive": float(per["fp"].mean())}


def annual_effect_pct(saved_bp: float, turnover_x_equity: float) -> float:
    """Percent of equity a year: bp saved on each dollar traded, times the dollars traded a year as a multiple of equity."""
    return saved_bp * 1e-4 * turnover_x_equity * 100


def verdict(s: dict, turnover_x_equity: float, deficit_pct: float, days: float, min_days: float = MIN_DAYS, min_cycles: int = MIN_CYCLES) -> str:
    """The registered bar. deficit_pct: how many percent of equity a year the taker rule lost after cost in its own record (46: 9.6 - 7.7 = 1.9 holdout;
    243: its report's net at 4.5 bp a side). PASS only when the saving's lower bound (mean less two standard errors) covers the whole deficit, on at least
    min_days of tape and min_cycles decision times. A pass says the rule is worth a forward paper book with maker orders, nothing more."""
    if days < min_days or s["cycles"] < min_cycles or not math.isfinite(s["se_bp"]):
        return f"TOO LITTLE: {days:.0f} of {min_days:.0f} days, {s['cycles']} of {min_cycles} decision times"
    low = annual_effect_pct(s["saved_bp"] - 2 * s["se_bp"], turnover_x_equity)
    return "PASS" if low >= deficit_pct else f"FAIL: saving {annual_effect_pct(s['saved_bp'], turnover_x_equity):.2f} %/yr (lower bound {low:.2f}) against a deficit of {deficit_pct:.2f} %/yr"


def main(root: str = "data/hl/tape") -> None:
    r = tape_ready(Path(root), [], 0)
    print(f"tape {root}: {r['days']:.1f} days; " + ("; ".join(r["why"]) if r["why"] else "ready"))
    print("A verdict needs the registered rule's orders: see docs/pending/maker_46_243.md. Nothing is placed.")


if __name__ == "__main__":
    main()

"""Cap study: the mainnet pilot's `stack_core` book on history under per-coin caps of 25, 10, 7.5, 5, 4 and 3 % of the account.

Why it exists
  The owner set the pilot's per-coin cap to 5 % on 2026-11-20 (mainnet.MAX_COIN; it was 25 %) so that one position stopped 10 % from the
  mid loses at most 0.5 % of the account (exch_stops.LEG_LOSS). He asked whether the cap performs and which cap is best: "if it's not what
  I can lose then we could probably go up a little bit". A tighter cap also clips the carry book's largest legs and leaves the book under
  its 2x gross, so the question is a trade between the loss one coin can cause and what the book earns. This measures it; it changes nothing.

The book (as mainnet.run_kwargs builds it for runner "stack_core", replayed one decision a day)
  carry   hl_core's carry targets: fund/hl_shadow.carry_weights (top and bottom third of the 50 largest by Binance funding, inverse-vol,
          Mondays) times fund/hl_shadow.sleeve_scale (10 % vol target on the sleeve's own causal 90-day record), written as
          hl_shadow.core_targets writes the file and doubled by stack_exec.stack_targets; the carry leg times mainnet.MAINNET_CORE_CARRY_MULT
          (3x) times dynamic.throttle's rule, max(0, 1 - drawdown / TURBO_DD), on this book's own simulated equity.
  band    bayes_band at stack_exec.CORE_BAND_WEIGHT (0.25) as estate_shadow.bayes_band_extras sizes it (each coin 1/20 of the weight, each
          posterior length a third), weights from estate_shadow.bayes_band_book on Binance 1h bars, cut by stack_exec.net_caps.
  no hedge, as the pilot (hedge=False). No weekend fade: the task leaves it out, and on mainnet its builder legs open only with the
          builder switch on.
  limits  desk/risk.review with RiskLimits(max_gross=mainnet.MAX_GROSS 2.0, max_coin=<the cap>, max_turnover=mainnet.MAX_TURNOVER 4.0):
          each coin clipped to the cap, then the whole book scaled down to 2x gross if above it; a cycle over the turnover limit is held.
          The real function is called every day, so the clipping here is the live clipping.

Timing (no look-ahead)
  A weight decided at day t's close (00:00 UTC of t+1, the daily bar labelled t) is held through day t+1 and earns t+1's close-to-close
  return less t+1's funding. The carry signal is Binance funding summed over the 7 days to t-1 (shift 1: live reads Binance's premium
  file a day late, hl_shadow.refresh_carry). The vol scale for the decision at t uses the sleeve's record through t. bayes_band's weight
  for day t is that of the last 4h bar labelled inside day t, which closes by t+1 00:00. The throttle reads equity at t's close.

Exchange stops (measured, not traded in the main record)
  A held leg is stopped when the day's low (long) or high (short) passes 10 % from the previous close; it fills at the trigger, or at the
  open when the day opened past it. Its cost is the loss at the fill; the net effect is that loss less what holding to the close made,
  less a round trip (the exit and the next pass's re-entry). Also measured with stops by weight (exch_stops.weighted_pcts' rule: distance
  LEG_LOSS / weight inside [PCT_MIN, STOP_PCT]). The anchor is the previous close; live it is the mid when the stop was last set.

Not modelled: hourly passes (one decision a day), the Executioner's 0.3 % no-trade band and $10 minimum (so turnover is an upper bound),
the funding stop, the weekend fade, the 10 % / 3 % account stops (reported as whether they would have fired, not applied).

Registration: docs/pending/cap_study.md. Development 2024-02-01 to 2025-11-10, holdout 2025-11-11 to 2026-09-30, opened once.

python -m apex.cap_study run [--open-holdout]   -> stdout and reports/cap_study_<time>.json. Research only: no order, no live file.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .desk.risk import RiskLimits, review
from .fund import estate_shadow as es
from .fund import hl_shadow as hs
from .hl_edge import DELIST_PENALTY_BP, PERP_TAKER_BP, SLIP_LARGE_BP, SLIP_SMALL_BP, universe
from .live import dynamic, exch_stops as xs, mainnet as mn
from .live import stack_exec as se
from .validation.holdout import open_once

CAPS = (0.25, 0.10, 0.075, 0.05, 0.04, 0.03)
CONTROL = "no_cap"                         # the same book with only the 2x gross cap (stack_max's 125 % coin cap never binds here)
STUDY_STOP = 0.10                          # the flat exchange stop the owner's 5 % was sized against
COIN_DAY_BAR = 0.01                        # the bar: worst single-coin day loss under 1 % of the account on development
MAX_DD_BAR = float(mn.DEFAULTS["max_dd"])  # and max drawdown within the pilot's own 10 % limit
MAX_DAY = float(mn.DEFAULTS["max_day"])    # reported: days the pilot's 3 % day stop would have fired
START = pd.Timestamp("2024-02-01")         # a month after data/lab/build's first bar: bayes_band's 30-day vol and 120-bar posterior are warm
END = pd.Timestamp("2026-09-30")           # hl_search3.CORE_END, the last day of the Binance funding file
DEV_END = pd.Timestamp("2025-11-10")       # two-thirds of START..END's 973 days (649); the holdout is the last 324
LAB_ROOTS = (Path("data/lab/build"), Path("data/lab/y2026"))
D1 = Path("data/hl/d1")
OPENED = Path("reports/cap_study_holdouts_opened.txt")
REPORTS = Path("reports")
DATA_FILES = ("data/hl/stats/daily_usd_volume_by_coin.parquet", "data/hl/stats/funding_rate.parquet", "data/hl/stats/hlp_positions.parquet",
              "data/hl/d1/<coin>.parquet (o h l c v)", "data/hl/funding_recent/<coin>.parquet", "data/universe/<COIN>USDT.parquet (funding)",
              "data/lab/build/<coin>.parquet and data/lab/y2026/<coin>.parquet (Binance 1h bars, the 20 estate_shadow.LAB_COINS)")


def limits_for(cap: Optional[float]) -> RiskLimits:
    """The pilot's limits as mainnet.run_kwargs builds them for "stack_core", with max_coin set to the cap studied."""
    return RiskLimits(max_gross=mn.MAX_GROSS, max_coin=se.LIMITS_MAX.max_coin if cap is None else float(cap), max_turnover=mn.MAX_TURNOVER,
                      max_data_age_h=se.LIMITS_MAX.max_data_age_h)


# ------------------------------------------------------------------------------------------------ the two sleeves, rebuilt on history
def carry_signal(binance_daily_funding: pd.DataFrame) -> pd.DataFrame:
    """hl_shadow.refresh_carry's signal: minus the last 7 days' Binance funding, known one day late (shift 1)."""
    return -binance_daily_funding.rolling(7, min_periods=5).sum().shift(1)


def cost_bp(V: pd.DataFrame) -> pd.DataFrame:
    """bp a side per coin and day, as carry_score charges: the taker fee plus 2 bp for the ten largest by volume, 6 bp for the rest."""
    _, large = universe(V, hs.TOP, 5e5)
    return pd.DataFrame(np.where(large.fillna(False), SLIP_LARGE_BP, SLIP_SMALL_BP), index=V.index, columns=V.columns) + PERP_TAKER_BP


def sleeve_net(w: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame) -> pd.Series:
    """The carry sleeve's daily net at weight w, as hl_shadow.carry_score: price less funding less cost. Missing funding is read as 0 (the
    live score raises instead), and a coin whose price stops is closed at its last price plus DELIST_PENALTY_BP."""
    held = w.shift(1).fillna(0.0)
    R = P.pct_change(fill_method=None).fillna(0.0)
    change = w.diff().abs().fillna(0.0)
    gone = held.ne(0) & P.isna() & P.shift(1).notna()
    out = ((held * R).sum(axis=1) - (held * F.reindex_like(held).fillna(0.0)).sum(axis=1)
           - (change * cost_bp(V).reindex_like(w) * 1e-4).sum(axis=1) - (held.abs().where(gone, 0.0) * DELIST_PENALTY_BP * 1e-4).sum(axis=1))
    return out


def carry_book(signal: pd.DataFrame, P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, days: Tuple[int, ...] = (0,),
               w: Optional[pd.DataFrame] = None) -> Dict[str, object]:
    """hl_core's per-coin weights (before the 0.5 of core_targets) and the scale the file is written with for the decision at each close.
    days: the rebalance weekdays given to hl_shadow.carry_weights (Mondays, as live). w: weights already built, used instead (apex/carry_timing.py's
    random-weekday control, 2026-11-21). The scale is always the sleeve's own causal record, as live sizes it."""
    w = hs.carry_weights(signal.reindex(index=P.index, columns=P.columns), P, V, days=days) if w is None else w.reindex(index=P.index, columns=P.columns).fillna(0.0)
    net = sleeve_net(w, P, V, F)
    nxt = net.index[-1] + pd.Timedelta(days=1)
    s = hs.sleeve_scale(pd.concat([net, pd.Series([0.0], index=[nxt])]), start=net.index[0])
    scale = pd.Series(s.to_numpy()[1:], index=s.index[:-1])     # hl_shadow.run: the scale for the coming day, from the record through today
    return {"w": w, "scale": scale.reindex(w.index).fillna(hs.SLEEVE_SCALE), "net": net}


def band_daily(bars: Dict[str, pd.DataFrame], weight: float = se.CORE_BAND_WEIGHT) -> pd.DataFrame:
    """bayes_band_extras' weights at each day's last complete 4h bar: each coin a twentieth of the weight, each posterior length a third."""
    per = weight / len(es.BAYES_BAND_LENGTHS) / len(es.LAB_COINS)
    out = {}
    for coin, raw in bars.items():
        if coin not in es.LAB_COINS or not len(raw):
            continue
        tot = None
        for n in es.BAYES_BAND_LENGTHS:
            _, w = es.bayes_band_book(raw, n)
            d = w.groupby(w.index.floor("D")).last() * per        # the bar labelled 20:00 on day t closes at t+1 00:00, the carry's close
            tot = d if tot is None else tot.add(d, fill_value=0.0)
        out[coin] = tot
    return pd.concat(out, axis=1).sort_index().fillna(0.0) if out else pd.DataFrame()


def prepare(data: Dict[str, object], days: Tuple[int, ...] = (0,), w: Optional[pd.DataFrame] = None) -> Dict[str, object]:
    """Everything the daily replay reads, on the panel's daily index. data: P V F O H L (Hyperliquid daily), BF (Binance daily funding), bars.
    days and w are carry_book's (defaults: the live Monday book)."""
    P = data["P"]
    cb = carry_book(carry_signal(data["BF"]), P, data["V"], data["F"], days=days, w=w)
    band = band_daily(data["bars"]).reindex(P.index).fillna(0.0)
    return {"P": P, "F": data["F"].reindex_like(P), "O": data["O"].reindex_like(P), "H": data["H"].reindex_like(P), "L": data["L"].reindex_like(P),
            "w": cb["w"], "scale": cb["scale"], "band": band, "bp": cost_bp(data["V"]).reindex_like(P).fillna(PERP_TAKER_BP + SLIP_SMALL_BP)}


# ------------------------------------------------------------------------------------------------ the daily replay
def stop_fill(w: float, prev: float, o: float, h: float, lo: float, dist: float) -> Optional[float]:
    """The move from the previous close at which a stop dist away fills, or None if it does not trigger. Fills at the trigger, or at the
    open if the day opened past it. Long: the low passes prev x (1 - dist). Short: the high passes prev x (1 + dist)."""
    if not w or not (prev > 0) or not all(math.isfinite(v) for v in (o, h, lo)):
        return None
    if w > 0 and lo / prev - 1 <= -dist:
        return min(-dist, o / prev - 1)
    if w < 0 and h / prev - 1 >= dist:
        return max(dist, o / prev - 1)
    return None


def weight_dist(w: float) -> float:
    """exch_stops.weighted_pcts' distance at the default pct: LEG_LOSS / weight inside [PCT_MIN, STOP_PCT]."""
    return xs.STOP_PCT if w == 0 else min(xs.STOP_PCT, max(xs.PCT_MIN, xs.LEG_LOSS / abs(w)))


def simulate(prep: Dict[str, object], cap: Optional[float], start: pd.Timestamp = START, end: pd.Timestamp = END,
             mult: float = mn.MAINNET_CORE_CARRY_MULT, weights_out: Optional[dict] = None, limits: Optional[RiskLimits] = None) -> pd.DataFrame:
    """One row a day: the book's return and what it held. The return on day i is the weights decided at i-1's close times day i's moves,
    less the cost of the trades made at i's close. Equity, the throttle's peak and the drift of weights are the book's own.
    weights_out: given a dict, its "weights" (what review approved at each close) and "asked" (the targets and drifted current it was given) are set.
    limits: the risk officer's limits instead of the pilot's with this cap (apex/stress_committee.py, 2026-11-20: the testnet copy's stack_core
    runs stack_max's 6x gross and 125 % a coin, which limits_for cannot express). None: limits_for(cap), as before."""
    P = prep["P"]
    days = P.index[(P.index >= start) & (P.index <= end)]
    cols = list(P.columns)
    pos = {c: j for j, c in enumerate(cols)}
    at = lambda k: prep[k].reindex(index=days, columns=cols).to_numpy(float)
    Pa, Fa, Oa, Ha, La, BPa = at("P"), at("F"), at("O"), at("H"), at("L"), at("bp")
    Ra = np.full_like(Pa, np.nan)
    Ra[1:] = Pa[1:] / Pa[:-1] - 1
    w_carry = prep["w"].reindex(index=days, columns=cols).fillna(0.0)
    scale = prep["scale"].reindex(days).fillna(hs.SLEEVE_SCALE)
    band = prep["band"].reindex(index=days).fillna(0.0)
    lim = limits_for(cap) if limits is None else limits
    W = np.zeros(len(cols))
    eq = peak = 1.0
    rows: List[dict] = []
    held_w: List[np.ndarray] = []
    asked: List[dict] = []
    for i, day in enumerate(days):
        pnl = np.zeros(len(cols))
        pen = 0.0
        st = {"flat": [0, 0.0, 0.0], "weight": [0, 0.0, 0.0]}           # fires, loss at the fills, net against holding (after the round trip)
        if i > 0:
            r, f = np.nan_to_num(Ra[i]), np.nan_to_num(Fa[i])
            pnl = W * r - W * f
            gone = (W != 0) & np.isnan(Pa[i]) & ~np.isnan(Pa[i - 1])
            pen = float((np.abs(W) * gone).sum()) * DELIST_PENALTY_BP * 1e-4
            for j in np.flatnonzero(W):
                for name, dist in (("flat", STUDY_STOP), ("weight", weight_dist(W[j]))):
                    mv = stop_fill(W[j], Pa[i - 1, j], Oa[i, j], Ha[i, j], La[i, j], dist)
                    if mv is not None:
                        s = st[name]
                        s[0] += 1
                        s[1] += W[j] * mv
                        s[2] += W[j] * mv - W[j] * r[j] - 2 * abs(W[j]) * BPa[i, j] * 1e-4
        day_pnl = float(pnl.sum()) - pen
        eq_pre = eq * (1 + day_pnl)
        cur = W * (1 + np.nan_to_num(Ra[i])) / (1 + day_pnl) if i > 0 else W.copy()
        cur[np.isnan(Pa[i])] = 0.0
        peak = max(peak, eq_pre)
        dd = max(0.0, 1 - eq_pre / peak) if peak > 0 else 0.0
        k = mult * max(0.0, 1 - dd / dynamic.TURBO_DD)                  # dynamic.throttle's rule on this book's own equity
        wr = w_carry.iloc[i]
        base = hs.core_targets(wr[wr != 0], float(scale.iloc[i]), False, str(day.date()))
        base = {**base, "binance_sleeve_perps": {c: float(v) * k for c, v in base["binance_sleeve_perps"].items()}}
        br = band.iloc[i]
        want = {c: float(v) for c, v in br[br != 0].items()}
        extra, _, _ = se.net_caps(want, {}, False, (se.NET_CRYPTO_CAP, se.NET_XYZ_CAP))
        tgt = se.stack_targets(base, {}, extra)["binance_sleeve_perps"]
        tgt = {c: v for c, v in tgt.items() if c in pos and not np.isnan(Pa[i, pos[c]])}     # no price today: not tradable, held at 0
        current = {cols[j]: float(cur[j]) for j in np.flatnonzero(cur)}
        d = review(tgt, current, 1.0, 0.0, cycle_id=f"cap_study-{day.date()}", limits=lim)
        new = cur.copy()
        if d.approved:
            new = np.zeros(len(cols))
            for c, v in d.targets.items():
                new[pos[c]] = v
        trade = np.abs(new - cur)
        cost = float((trade * np.nan_to_num(BPa[i], nan=PERP_TAKER_BP + SLIP_SMALL_BP)).sum()) * 1e-4
        eq = eq_pre * (1 - cost)
        peak = max(peak, eq)
        jw = int(np.argmin(pnl)) if len(pnl) else 0
        rows.append({"day": day, "ret": (1 + day_pnl) * (1 - cost) - 1, "gross": float(np.abs(new).sum()), "pre_clip_gross": float(sum(abs(v) for v in tgt.values())),
                     "turnover": float(trade.sum()), "carry_k": k, "held": not d.approved, "at_cap": int((np.abs(new) >= lim.max_coin - 1e-12).sum()),
                     "worst_coin": float(pnl.min()) if i > 0 and len(pnl) else 0.0, "worst_coin_name": cols[jw] if i > 0 and len(pnl) else "",
                     "max_w": float(np.abs(new).max()) if len(new) else 0.0,
                     "stop_n": st["flat"][0], "stop_loss": st["flat"][1], "stop_net": st["flat"][2],
                     "wstop_n": st["weight"][0], "wstop_loss": st["weight"][1], "wstop_net": st["weight"][2]})
        W = new
        if weights_out is not None:
            held_w.append(new)
            asked.append({"targets": tgt, "current": current})
    if weights_out is not None:
        weights_out["weights"] = pd.DataFrame(np.array(held_w).reshape(len(held_w), len(cols)), index=days[:len(held_w)], columns=cols)
        weights_out["asked"] = asked
    return pd.DataFrame(rows).set_index("day") if rows else pd.DataFrame()


# ------------------------------------------------------------------------------------------------ metrics and the bar
def max_drawdown(r: pd.Series) -> float:
    """From the slice's own start (equity 1.0 counts as a peak)."""
    eq = (1 + r).cumprod()
    return float((1 - eq / np.maximum(eq.cummax(), 1.0)).max()) if len(r) else 0.0


def worst_week(r: pd.Series) -> float:
    """The worst compounded return over any 7 consecutive days."""
    if len(r) < 7:
        return float((1 + r).prod() - 1) if len(r) else 0.0
    return float((np.log1p(r).rolling(7).sum().dropna().apply(math.expm1)).min())


def annual(r: pd.Series) -> float:
    return float((1 + r).prod() ** (365 / len(r)) - 1) if len(r) else 0.0


def metrics(sim: pd.DataFrame, cap: Optional[float]) -> dict:
    r = sim["ret"]
    years = max(len(r) / 365, 1e-9)
    wc = sim["worst_coin"]
    eq = (1 + r).cumprod()
    dd = 1 - eq / np.maximum(eq.cummax(), 1.0)
    over = dd[dd > MAX_DD_BAR]
    out = {"cap": cap, "days": int(len(r)), "from": str(r.index[0].date()) if len(r) else None, "to": str(r.index[-1].date()) if len(r) else None,
           "annual_return": round(annual(r), 4), "sharpe": round(sharpe(r, 365), 3), "max_dd": round(max_drawdown(r), 4),
           "worst_day": round(float(r.min()), 4), "worst_week": round(worst_week(r), 4),
           "worst_coin_day": round(float(-wc.min()), 4), "worst_coin_day_on": str(wc.idxmin().date()) if len(wc) else None,
           "worst_coin_day_coin": str(sim["worst_coin_name"].loc[wc.idxmin()]) if len(wc) else None,
           "stop10_fires": int(sim["stop_n"].sum()), "stop10_fires_a_year": round(float(sim["stop_n"].sum()) / years, 1),
           "stop10_loss_total": round(float(sim["stop_loss"].sum()), 4),
           "stop10_loss_mean": round(float(sim["stop_loss"].sum()) / max(int(sim["stop_n"].sum()), 1), 5),
           "stop10_net_vs_hold": round(float(sim["stop_net"].sum()), 4),
           "with_stop10": {"annual_return": round(annual(r + sim["stop_net"]), 4), "max_dd": round(max_drawdown(r + sim["stop_net"]), 4)},
           "stop_by_weight_fires": int(sim["wstop_n"].sum()), "stop_by_weight_loss_total": round(float(sim["wstop_loss"].sum()), 4),
           "stop_by_weight_net_vs_hold": round(float(sim["wstop_net"].sum()), 4),
           "avg_gross": round(float(sim["gross"].mean()), 3), "avg_pre_clip_gross": round(float(sim["pre_clip_gross"].mean()), 3),
           "turnover_daily": round(float(sim["turnover"].mean()), 4), "turnover_annual": round(float(sim["turnover"].mean()) * 365, 1),
           "avg_coins_at_cap": round(float(sim["at_cap"].mean()), 1), "days_held_by_turnover": int(sim["held"].sum()),
           "days_throttled": int((sim["carry_k"] < mn.MAINNET_CORE_CARRY_MULT - 1e-9).sum()),
           "pilot_10pct_dd_first_hit": str(over.index[0].date()) if len(over) else None,
           "pilot_3pct_day_hits": int((r < -MAX_DAY).sum()),
           "stop10_loss_per_position": None if cap is None else round(cap * STUDY_STOP, 5)}
    return out


def passes(m: dict) -> bool:
    """The registered bar: the worst single-coin day under 1 % of the account and the max drawdown within the pilot's 10 %."""
    return m["worst_coin_day"] < COIN_DAY_BAR and m["max_dd"] <= MAX_DD_BAR


def choose(rows: Dict[str, dict]) -> Optional[float]:
    """The largest cap whose development row passes, or None."""
    ok = [m["cap"] for k, m in rows.items() if k != CONTROL and m["cap"] is not None and passes(m)]
    return max(ok) if ok else None


def label(cap: Optional[float]) -> str:
    return CONTROL if cap is None else f"{cap * 100:g}%"


def measure(prep: Dict[str, object], start: pd.Timestamp, end: pd.Timestamp, report_from: Optional[pd.Timestamp] = None,
            caps: Sequence[float] = CAPS, fresh: bool = False) -> Dict[str, dict]:
    """Every cap and the control, replayed from start (so the throttle's path is continuous) and scored from report_from (default start).
    fresh=True replays from report_from instead: a new account at a fresh peak and the full multiplier, as the pilot would be armed, rather
    than at whatever leverage the development drawdown left the throttle (audit S03). The weights and vol scale are causal, so starting
    later reads nothing new."""
    out = {}
    for cap in list(caps) + [None]:
        sim = simulate(prep, cap, report_from if fresh and report_from is not None else start, end)
        out[label(cap)] = metrics(sim[sim.index >= (report_from or start)], cap)
    return out


# ------------------------------------------------------------------------------------------------ data
def load_history(end: pd.Timestamp = END) -> Dict[str, object]:
    """The repo's loaders: hl_search3.extended_panel (Hyperliquid daily close, volume, funding), hl_edge.binance_funding (data/universe),
    the same coins' daily open, high and low from data/hl/d1, and Binance 1h bars of the 20 lab coins (data/lab/build then data/lab/y2026)."""
    from .hl_edge import binance_funding
    from .hl_search3 import extended_panel
    from .strat_lab import load
    d = extended_panel(str(end.date()))
    P = d["P"]
    ohl = {"O": {}, "H": {}, "L": {}}
    for c in P.columns:
        p = D1 / f"{c}.parquet"
        if p.exists():
            k = pd.read_parquet(p)
            ohl["O"][c], ohl["H"][c], ohl["L"][c] = k["o"], k["h"], k["l"]
    frames = {n: (pd.DataFrame(v).reindex(index=P.index, columns=P.columns) if v else pd.DataFrame(index=P.index, columns=P.columns, dtype=float))
              for n, v in ohl.items()}
    bars: Dict[str, pd.DataFrame] = {}
    parts = [load(r) for r in LAB_ROOTS if r.exists()]
    for c in es.LAB_COINS:
        got = [p[c] for p in parts if c in p]
        if got:
            b = pd.concat(got).sort_index()
            if b.index.tz is not None:                          # the panel's days are naive UTC: an aware index would match no day
                b.index = b.index.tz_convert(None)
            bars[c] = b[~b.index.duplicated(keep="last")]
    return {"P": P, "V": d["V"], "F": d["F"], **frames, "BF": binance_funding(list(P.columns), P.index).reindex(columns=P.columns), "bars": bars}


def cut(data: Dict[str, object], end: pd.Timestamp) -> Dict[str, object]:
    """Every series to end, so a development run reads nothing from the locked dates."""
    out = {k: v[v.index <= end] for k, v in data.items() if isinstance(v, pd.DataFrame)}
    stop = end + pd.Timedelta(days=1)
    out["bars"] = {c: b[b.index < stop] for c, b in data["bars"].items()}
    return out


def coverage(prep: Dict[str, object], start: pd.Timestamp, end: pd.Timestamp) -> dict:
    """How much of the scored dates each sleeve holds something on: a sleeve with no data would otherwise show only as a quiet book."""
    sl = lambda f: f[(f.index >= start) & (f.index <= end)]
    c, b = sl(prep["w"]).abs().sum(axis=1), sl(prep["band"]).abs().sum(axis=1) if len(prep["band"].columns) else pd.Series(0.0, index=sl(prep["w"]).index)
    return {"days": int(len(c)), "carry_days_held": int((c > 0).sum()), "band_days_held": int((b > 0).sum()),
            "carry_legs_mean": round(float((sl(prep["w"]) != 0).sum(axis=1).mean()), 1) if len(c) else 0.0,
            "scale_mean": round(float(sl(prep["scale"]).mean()), 3) if len(c) else None}


def provenance(data: Dict[str, object]) -> dict:
    P = data["P"]
    return {"panel": f"{P.index[0].date()}..{P.index[-1].date()}" if len(P) else None, "coins": int(P.shape[1]),
            "binance_funding_coins": int(data["BF"].notna().any().sum()), "ohl_coins": int(data["L"].notna().any().sum()),
            "band_coins": sorted(data["bars"]), "band_bars": {c: f"{b.index[0]}..{b.index[-1]}" for c, b in data["bars"].items() if len(b)}}


# ------------------------------------------------------------------------------------------------ output
COLS = (("annual_return", "ann", "{:7.1%}"), ("sharpe", "SR", "{:5.2f}"), ("max_dd", "maxDD", "{:6.1%}"), ("worst_day", "wDay", "{:6.2%}"),
        ("worst_week", "wWeek", "{:6.2%}"), ("worst_coin_day", "wCoin", "{:6.2%}"), ("stop10_fires", "stops", "{:5d}"),
        ("stop10_loss_total", "stopLoss", "{:8.2%}"), ("stop10_net_vs_hold", "stopNet", "{:7.2%}"), ("avg_gross", "gross", "{:5.2f}"),
        ("turnover_annual", "turn/yr", "{:7.0f}"), ("stop10_loss_per_position", "loss@10%", "{}"))


def table(title: str, rows: Dict[str, dict]) -> str:
    head = f"{'cap':>7s} " + " ".join(f"{h:>8s}" for _, h, _ in COLS) + "  bar"
    lines = [title, head]
    for k, m in rows.items():
        cells = []
        for key, _, fmt in COLS:
            v = m[key]
            if v is None:
                s = "-"
            elif key == "stop10_loss_per_position":
                s = "{:.2%}".format(v)
            else:
                s = fmt.format(v)
            cells.append(s.rjust(8))
        lines.append(f"{k:>7s} " + " ".join(cells) + ("  ok" if passes(m) else "  fails") + ("" if k != CONTROL else " (control)"))
    return "\n".join(lines)


def _note_opened(name: str = "cap_study") -> None:
    open_once(name, OPENED, __file__)


def run(load: Callable[[], Dict[str, object]] = load_history, open_holdout: bool = False, now: Optional[pd.Timestamp] = None,
        out_dir: Path = REPORTS, caps: Sequence[float] = CAPS) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    data = load()
    dev_data = cut(data, DEV_END)
    res: dict = {"study": "cap_study", "ran": now.isoformat(timespec="seconds"), "registration": "docs/pending/cap_study.md",
                 "periods": {"development": [str(START.date()), str(DEV_END.date())], "holdout": [str((DEV_END + pd.Timedelta(days=1)).date()), str(END.date())]},
                 "book": {"carry_mult": mn.MAINNET_CORE_CARRY_MULT, "throttle_dd": dynamic.TURBO_DD, "band_weight": se.CORE_BAND_WEIGHT, "hedge": False,
                          "max_gross": mn.MAX_GROSS, "max_turnover": mn.MAX_TURNOVER, "net_crypto_cap": se.NET_CRYPTO_CAP},
                 "bar": {"worst_coin_day_below": COIN_DAY_BAR, "max_dd_at_most": MAX_DD_BAR}, "data_files": list(DATA_FILES),
                 "provenance": provenance(dev_data)}
    prep = prepare(dev_data)
    res["coverage_development"] = cov = coverage(prep, START, DEV_END)
    print(f"data: {res['provenance']['coins']} perps, Binance funding for {res['provenance']['binance_funding_coins']}, "
          f"bayes_band bars for {len(res['provenance']['band_coins'])} of {len(es.LAB_COINS)} coins; on {cov['days']} development days the carry "
          f"holds on {cov['carry_days_held']} ({cov['carry_legs_mean']} legs), the band on {cov['band_days_held']}", flush=True)
    if cov["carry_days_held"] < 0.9 * cov["days"] or cov["band_days_held"] < 0.9 * cov["days"]:
        print("WARNING: a sleeve is empty on more than a tenth of the dates: check the data files before reading the table", flush=True)
    dev = measure(prep, START, DEV_END, caps=caps)
    res["development"] = dev
    pick = choose(dev)
    res["chosen_cap"] = pick
    print(table(f"cap_study development {START.date()}..{DEV_END.date()} (stack_core, carry 3x throttled + bayes_band 0.25, 2x gross)", dev), flush=True)
    print(f"chosen on development: {label(pick)}" if pick is not None else "no cap passes development: none is chosen, and the holdout stays locked", flush=True)
    if open_holdout and pick is None:
        print("the holdout is opened only for a cap chosen on development, so it stays locked", flush=True)
    elif open_holdout:
        _note_opened()
        res["provenance_full"] = provenance(data)
        full, h0 = prepare(data), DEV_END + pd.Timedelta(days=1)
        hold = measure(full, START, END, report_from=h0, caps=caps, fresh=True)          # the book that would be armed: this decides
        cont = measure(full, START, END, report_from=h0, caps=caps)                       # continuous from development: shown, decides nothing
        res["holdout"] = hold
        res["holdout_continuous_from_development"] = cont
        res["holdout_confirms"] = bool(passes(hold[label(pick)]))
        print(table(f"cap_study HOLDOUT {h0.date()}..{END.date()}, fresh start at the full multiplier (only the chosen cap's row decides)", hold), flush=True)
        print(table(f"cap_study holdout {h0.date()}..{END.date()}, continuous from development (the throttle carries its drawdown; decides nothing)", cont), flush=True)
        print(f"{label(pick)} {'CONFIRMED' if res['holdout_confirms'] else 'NOT confirmed'} on the holdout (fresh start)", flush=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"cap_study_{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    p.write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print(f"written {p}", flush=True)
    return res


def main(argv: Optional[List[str]] = None, load: Callable[[], Dict[str, object]] = load_history) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const="open", default=None, choices=["open", "cap_study"],
                    help="the research queue passes its reading name after it: 'cap_study holdout cap_study'")
    a = ap.parse_args(argv)
    run(load, open_holdout=bool(a.open_holdout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

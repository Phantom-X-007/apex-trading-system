"""Cluster 270: the same rules on every venue, the funding gap between venues traded hedged, and trend on the MetaTrader 5 terminal's CFDs
(docs/HL_EDGE.md section 100, registered before running).

python -m apex.cross_venue run                  development (crypto 2022-06-01 to 2024-12-31; CFDs 2015-01-01 to 2022-12-31)
python -m apex.cross_venue run --open-holdout NAME   the locked period, once, for a reading that passed

Readings:
  replication   cluster 57's three daily sleeves (`xs_carry`, `xs_mom`, `ts_trend`, apex/broad.py) on Binance, Bybit and OKX, on the coins all
                three list, same dates, each venue's own taker fee. Reported as a table and a correlation matrix, never a gate: a rule that
                fails on Binance is not rescued by another venue's numbers (that would be a second chance at the same hypothesis).
  funding_gap   the hedged cross-venue carry: for each coin on two venues, short the venue whose 7-day funding is higher and long the other,
                the same dollars, Mondays, when the gap over the week ahead (the last 7 days' gap, as a forecast) is at least twice the
                four legs' round trip. Earns the funding gap; loses the legs' price gap (the basis) and the costs. Pairs: Binance-Bybit,
                Binance-Hyperliquid, Bybit-Hyperliquid. Section 38's `venue_spread` traded the gap unhedged, on one leg; this is the
                market-neutral form, which no earlier cluster tested.
  cfd_trend     `ts_trend`'s rule (sign of the mean of volatility-scaled 20, 60 and 120-day returns) on every forex, metal, index and energy
                symbol the PC's MetaTrader 5 terminal serves, inverse-volatility, at 10 % volatility; cost each change of position at the
                symbol's median spread plus 0.7 bp commission, and 3 % a year of gross for financing (an estimate: swap history is not
                served). Development 2015 to 2022, holdout 2023 on.
Gates (funding_gap and cfd_trend, each): Sharpe above 0.75, positive a day late and at double cost, above the mean plus 2 sd of 20 controls
(random signs on the same coins and days), and the deflated Sharpe above 0.90 at the firm's count. A pass opens its holdout once.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from .broad import eligible, sleeves as broad_sleeves

NAME = "cross_venue"
VENUES = Path("data/venues")
UNIVERSE = Path("data/universe")
HL_CARRY = Path("data/hl/carry")
OPENED = Path("reports/cross_venue_holdouts_opened.txt")
REPORT = Path("reports/cross_venue.json")
CRYPTO_DEV, CRYPTO_HOLD = ("2022-06-01", "2024-12-31"), ("2025-01-01", "2026-10-31")
CFD_DEV, CFD_HOLD = ("2015-01-01", "2022-12-31"), ("2023-01-01", "2026-10-31")
TAKER_BP = {"binance": 5.0, "bybit": 5.5, "okx": 5.0, "hl": 4.5}
SLIP_BP = 2.0
GAP_PAIRS = (("binance", "bybit"), ("binance", "hl"), ("bybit", "hl"))
TARGET_VOL = 0.10
MAX_LEV = 4.0
CFD_COMMISSION_BP, CFD_FINANCING = 0.7, 0.03
CONTROL_SEEDS = 20


# ------------------------------------------------------------------------------------------------ panels
def panel(venue: str) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """(close, quote volume, daily funding) with one column per coin, named as data/universe names them."""
    if venue == "hl":
        C, F = {}, {}
        for p in HL_CARRY.glob("*_funding.parquet"):
            coin = p.stem.replace("_funding", "")
            f = pd.read_parquet(p)["rate"].astype(float)
            f.index = pd.to_datetime(f.index)
            F[coin + "USDT"] = f.groupby(f.index.floor("D")).sum()
            q = HL_CARRY / f"{coin}_perp.parquet"
            if q.exists():
                c = pd.read_parquet(q)
                c.index = pd.to_datetime(c.index)
                col = "close" if "close" in c.columns else ("c" if "c" in c.columns else c.columns[0])
                C[coin + "USDT"] = c[col].astype(float).groupby(c.index.floor("D")).last()
        Fd = pd.concat(F, axis=1).sort_index() if F else pd.DataFrame()
        Cd = pd.concat(C, axis=1).reindex(Fd.index) if C else pd.DataFrame(index=Fd.index)
        return Cd, pd.DataFrame(1e9, index=Cd.index, columns=Cd.columns), Fd
    root = UNIVERSE if venue == "binance" else VENUES / venue
    C, Q, F = {}, {}, {}
    for p in Path(root).glob("*.parquet"):
        d = pd.read_parquet(p)
        if len(d) < 30 or "close" not in d:
            continue
        C[p.stem], Q[p.stem], F[p.stem] = d["close"], d.get("qvol", pd.Series(np.nan, index=d.index)), d.get("funding", pd.Series(np.nan, index=d.index))
    P = pd.concat(C, axis=1).sort_index()
    return P, pd.concat(Q, axis=1).reindex_like(P), pd.concat(F, axis=1).reindex_like(P)


def costed(W: pd.DataFrame, P: pd.DataFrame, F: pd.DataFrame, taker_bp: float, cost_mult: float = 1.0) -> pd.Series:
    W = W.reindex_like(P).fillna(0.0).where(P.notna(), 0.0)
    held = W.shift(1).fillna(0.0)
    net = (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1) - (held * F.fillna(0.0)).sum(axis=1)
    net -= (W.diff().abs().fillna(0.0) * (taker_bp + SLIP_BP) * 1e-4 * cost_mult).sum(axis=1).shift(1).fillna(0.0)
    live = held.abs().sum(axis=1) > 0
    return net[live.idxmax():] if live.any() else net.iloc[:0]


def vt(r: pd.Series, target: float = TARGET_VOL, max_lev: float = MAX_LEV) -> pd.Series:
    rv = r.rolling(90, min_periods=30).std().shift(1) * math.sqrt(365)
    return r * (target / rv).clip(upper=max_lev).fillna(1.0)


def sharpe(r: pd.Series, periods: int = 365) -> float:
    r = r.dropna()
    return float(r.mean() / r.std() * math.sqrt(periods)) if len(r) > 2 and r.std() > 0 else 0.0


# ------------------------------------------------------------------------------------------------ replication
def replication(dates=CRYPTO_DEV) -> dict:
    panels = {v: panel(v) for v in ("binance", "bybit", "okx") if v == "binance" or (VENUES / v).exists()}
    common = sorted(set.intersection(*(set(p[0].columns) for p in panels.values())))
    if len(common) < 20:
        return {"error": f"only {len(common)} coins on every venue"}
    streams = {}
    for v, (P, Q, F) in panels.items():
        P, Q, F = P[common], Q[common], F[common]
        for name, W in broad_sleeves(P, Q, F).items():
            if name == "xs_carry" and F.loc[dates[0]:dates[1]].notna().mean().mean() < 0.5:
                continue                                         # OKX serves about three months of funding: no carry history there
            streams[f"{name}@{v}"] = vt(costed(W, P, F, TAKER_BP[v]))[dates[0]:dates[1]]
    R = pd.DataFrame(streams).dropna(how="all")
    return {"coins": len(common), "sharpe": {k: round(sharpe(s), 2) for k, s in streams.items()},
            "corr": R.corr().round(2).to_dict()}


# ------------------------------------------------------------------------------------------------ the hedged funding gap
def gap_weights(fa: pd.DataFrame, fb: pd.DataFrame, cost_rt: float, rng: Optional[np.random.Generator] = None) -> pd.DataFrame:
    """+1 where venue A's leg is long (A's funding lower), -1 where it is short, 0 out; set on Mondays from the last 7 days, held the week.
    Each pair is one unit of gross on each leg over the number held."""
    gap = (fa - fb).rolling(7, min_periods=5).sum()               # A less B over the last week, as the forecast of the next
    s = -np.sign(gap).where(gap.abs() >= 2 * cost_rt, 0.0)
    if rng is not None:
        s = s.where(s == 0, pd.DataFrame(rng.choice([-1.0, 1.0], s.shape), index=s.index, columns=s.columns))
    mon = pd.Series(s.index.dayofweek == 0, index=s.index)
    s = s.where(mon, np.nan).ffill().fillna(0.0)
    n = s.abs().sum(axis=1).replace(0, np.nan)
    return s.div(n, axis=0).fillna(0.0)


def gap_returns(pair, dates, lag: int = 0, cost_mult: float = 1.0, rng=None) -> pd.Series:
    a, b = pair
    Pa, _, Fa = panel(a)
    Pb, _, Fb = panel(b)
    coins = sorted(set(Pa.columns) & set(Pb.columns) & set(Fa.columns) & set(Fb.columns))
    idx = Pa.index.intersection(Pb.index)
    Pa, Pb, Fa, Fb = (x.reindex(index=idx, columns=coins) for x in (Pa, Pb, Fa, Fb))
    ok = Pa.notna() & Pb.notna() & Fa.notna() & Fb.notna()
    cost_rt = 2 * (TAKER_BP[a] + TAKER_BP[b] + 2 * SLIP_BP) * 1e-4      # in and out of both legs
    W = gap_weights(Fa.where(ok), Fb.where(ok), cost_rt, rng).shift(lag).fillna(0.0).where(ok, 0.0)
    held = W.shift(1).fillna(0.0)
    ra, rb = Pa.pct_change(fill_method=None).fillna(0.0), Pb.pct_change(fill_method=None).fillna(0.0)
    pnl = (held * ra).sum(axis=1) - (held * rb).sum(axis=1) - (held * Fa.fillna(0.0)).sum(axis=1) + (held * Fb.fillna(0.0)).sum(axis=1)
    turn = W.diff().abs().fillna(0.0)
    pnl -= (turn * (TAKER_BP[a] + TAKER_BP[b] + 2 * SLIP_BP) * 1e-4 * cost_mult).sum(axis=1).shift(1).fillna(0.0)
    live = held.abs().sum(axis=1) > 0
    r = pnl[live.idxmax():] if live.any() else pnl.iloc[:0]
    return vt(r)[dates[0]:dates[1]]


def funding_gap(dates=CRYPTO_DEV) -> pd.Series:
    """The three pairs together, equal weight, each already at 10 % volatility."""
    rs = {f"{a}-{b}": gap_returns((a, b), dates) for a, b in GAP_PAIRS if _have(a) and _have(b)}
    return pd.DataFrame(rs).mean(axis=1) if rs else pd.Series(dtype=float)


def _have(v: str) -> bool:
    return v == "binance" or (v == "hl" and HL_CARRY.exists()) or (VENUES / v).exists()


# ------------------------------------------------------------------------------------------------ CFD trend
def cfd_panel(root: Path = VENUES / "mt5") -> Tuple[pd.DataFrame, pd.Series]:
    C, spread_bp = {}, {}
    specs = json.loads((root / "_specs.json").read_text(encoding="utf-8"))["symbols"] if (root / "_specs.json").exists() else {}
    for p in root.glob("*.parquet"):
        d = pd.read_parquet(p)
        C[p.stem] = d["close"].astype(float)
        pt = float((specs.get(p.stem) or {}).get("point") or 0.0)
        spread_bp[p.stem] = float((d["spread"] * pt / d["close"]).median() * 1e4) if pt and "spread" in d else 2.0
    P = pd.concat(C, axis=1).sort_index()
    P = P[P.index.dayofweek < 5]                                     # trading days only
    return P, pd.Series(spread_bp)


def cfd_trend(dates=CFD_DEV, lag: int = 0, cost_mult: float = 1.0, rng=None) -> pd.Series:
    P, spread_bp = cfd_panel()
    if P.empty:
        return pd.Series(dtype=float)
    dvol = np.log(P).diff().rolling(60, min_periods=40).std()
    dvol = dvol.where(dvol > 0)
    z = sum(((np.log(P) - np.log(P.shift(n))) / (dvol * np.sqrt(n))).clip(-3, 3) for n in (20, 60, 120)) / 3
    s = np.sign(z)
    if rng is not None:
        s = s.where(s == 0, pd.DataFrame(rng.choice([-1.0, 1.0], s.shape), index=s.index, columns=s.columns))
    W = (s / dvol).where(z.notna(), 0.0).fillna(0.0)
    W = W.div((W.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0) * 0.01
    W = W.shift(lag).fillna(0.0)
    held = W.shift(1).fillna(0.0)
    cost_bp = (spread_bp.reindex(P.columns).fillna(2.0) + CFD_COMMISSION_BP) * cost_mult
    r = (held * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1)
    r -= (W.diff().abs().fillna(0.0) * cost_bp * 1e-4).sum(axis=1).shift(1).fillna(0.0)
    r -= held.abs().sum(axis=1) * CFD_FINANCING / 252
    live = held.abs().sum(axis=1) > 0
    r = r[live.idxmax():] if live.any() else r.iloc[:0]
    rv = r.rolling(60, min_periods=30).std().shift(1) * math.sqrt(252)
    return (r * (TARGET_VOL / rv).clip(upper=25.0).fillna(1.0))[dates[0]:dates[1]]


# ------------------------------------------------------------------------------------------------ judging
def judge(name: str, dates, seeds: int = CONTROL_SEEDS) -> dict:
    from .hl_edge import FIRM_TRIALS, report
    from .portfolio import PORTFOLIO_GATES
    periods = 252 if name == "cfd_trend" else 365
    if name == "funding_gap":
        f = lambda lag=0, cm=1.0, rng=None: pd.DataFrame({f"{a}-{b}": gap_returns((a, b), dates, lag, cm, rng)
                                                         for a, b in GAP_PAIRS if _have(a) and _have(b)}).mean(axis=1)
    else:
        f = lambda lag=0, cm=1.0, rng=None: cfd_trend(dates, lag, cm, rng)
    base = f()
    if base.dropna().empty:
        return {"reading": name, "error": "no data", "passes": False}
    ctrl = np.array([sharpe(f(rng=np.random.default_rng(270_000 + s)), periods) for s in range(seeds)])
    sr, late, dbl = sharpe(base, periods), sharpe(f(lag=1), periods), sharpe(f(cm=2.0), periods)
    rep = report(base.dropna(), 100, periods=periods, trials=FIRM_TRIALS + 1)
    bar = float(ctrl.mean() + 2 * ctrl.std())
    ok = bool(sr > 0.75 and late > 0 and dbl > 0 and sr > bar and rep["dsr"] > PORTFOLIO_GATES["dsr"])
    return {"reading": name, "dates": list(dates), "days": int(base.notna().sum()), "sharpe": sr, "late": late, "double": dbl,
            "a_year": float(base.mean() * periods), "max_dd": rep["max_dd"], "dsr": rep["dsr"], "control_mean": float(ctrl.mean()),
            "control_sd": float(ctrl.std()), "bar": bar, "by_year": {int(y): round(sharpe(g, periods), 2) for y, g in base.groupby(base.index.year)},
            "passes": ok}


def routing_gain(dates=CRYPTO_DEV) -> dict:
    """A measurement for the running carry (no trial): the carry sleeve's legs held where their funding is best. Each Monday, for each leg
    of cluster 57's xs_carry on Binance, the venue (Binance, Bybit, Hyperliquid) whose last-7-day funding was best for that leg's side
    (highest for a short, lowest for a long) holds it the next week. Read: the funding the book would have earned that way less what it
    earned on Binance alone, a year, as a fraction of gross, before the cost of moving a leg between venues (one round trip a move)."""
    P, Q, F = panel("binance")
    W = broad_sleeves(P, Q, F)["xs_carry"]
    venues = {v: panel(v)[2] for v in ("bybit", "hl") if _have(v)}
    if not venues:
        return {"error": "no other venue's funding on this PC"}
    Fs = {"binance": F, **{v: f.reindex(index=F.index, columns=F.columns) for v, f in venues.items()}}
    last7 = {v: f.rolling(7, min_periods=5).sum() for v, f in Fs.items()}
    held = W.shift(1).fillna(0.0)
    side_set = np.sign(W)                                           # the side chosen at a Monday's close, held from the next day
    side = np.sign(held)
    mon = pd.Series(F.index.dayofweek == 0, index=F.index)
    pick = pd.DataFrame("binance", index=F.index, columns=F.columns)
    top = -side_set * last7["binance"]
    for v in venues:
        better = (-side_set * last7[v]) > top
        pick = pick.mask(better, v)
        top = top.where(~better, -side_set * last7[v])
    pick = pick.where(mon, np.nan).ffill().fillna("binance").shift(1).fillna("binance")
    routed = sum((held.abs() * -side * Fs[v].fillna(0.0)).where(pick == v, 0.0) for v in Fs)
    base = held.abs() * -side * F.fillna(0.0)
    gross = held.abs().sum(axis=1).replace(0, np.nan)
    a, b = dates
    gain = ((routed - base).sum(axis=1) / gross)[a:b]
    moves = (pick != pick.shift(1)).where(held.abs() > 0, False).sum(axis=1)[a:b]
    return {"funding_gain_a_year_of_gross": float(gain.mean() * 365), "days": int(gain.notna().sum()),
            "share_of_legs_moved": float((pick[a:b] != "binance").where(held[a:b].abs() > 0).stack().mean()),
            "venue_moves_a_week": float(moves.sum() / max(len(moves) / 7, 1)),
            "note": "before the cost of moving legs; a move costs about one round trip of the leg"}


def run(open_holdout: Optional[str] = None) -> dict:
    out = {"replication": replication()}
    try:
        out["routing"] = routing_gain()
    except Exception as e:
        out["routing"] = {"error": f"{type(e).__name__}: {e}"}
    out["funding_gap"] = judge("funding_gap", CRYPTO_DEV)
    out["cfd_trend"] = judge("cfd_trend", CFD_DEV)
    try:
        P, Q, F = panel("binance")
        streams = {f"{k}@binance": vt(costed(W, P, F, TAKER_BP["binance"]))[CRYPTO_DEV[0]:CRYPTO_DEV[1]] for k, W in broad_sleeves(P, Q, F).items()}
        streams.update({"funding_gap": funding_gap(), "cfd_trend": cfd_trend((CRYPTO_DEV[0], CRYPTO_DEV[1])).asfreq("D")})
        out["corr_new"] = pd.DataFrame(streams).corr().round(2).to_dict()
    except Exception as e:
        out["corr_new"] = {"error": f"{type(e).__name__}"}
    if open_holdout:
        if not out.get(open_holdout, {}).get("passes"):
            raise SystemExit(f"{open_holdout} did not pass development, so its holdout stays locked")
        OPENED.parent.mkdir(parents=True, exist_ok=True)
        with open(OPENED, "a", encoding="utf-8") as fh:
            fh.write(open_holdout + "\n")
        out["holdout"] = judge(open_holdout, CRYPTO_HOLD if open_holdout == "funding_gap" else CFD_HOLD)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k != "replication"}, indent=1, default=str))
    print(json.dumps(out["replication"].get("sharpe", out["replication"]), indent=1))
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout")
    a = ap.parse_args()
    run(a.open_holdout)

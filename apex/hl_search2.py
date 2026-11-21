"""Trial clusters 46-48. Rules are in docs/HL_EDGE.md section 6, committed before any of this ran.

python -m apex.hl_search2 check      compares the bulk funding file with the hourly record; cluster 46 is void if they disagree
python -m apex.hl_search2 spread     cluster 46, development
python -m apex.hl_search2 flows      clusters 47 and 48, development
Add --open-holdout NAME to open the locked period, once, for what passed.
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd

from .backtest.metrics import sharpe
from .hl_data import ROOT, _candles, _funding, post
from .hl_edge import BULK_END, HOLDOUT_START, PERP_TAKER_BP, SLIP_LARGE_BP, SLIP_SMALL_BP, _book, _pivot, _show, carry_book, carry_positions, load_carry, load_native, placebo, report, universe

ENTER = 0.30
LEAVE = 0.10
MAX_PAIRS = 10
PAIR_WEIGHT = 0.10
OTHER_TAKER_BP = 5.0
MAX_PRICE_GAP = 0.02
DEV_END = pd.Timestamp(HOLDOUT_START) - pd.Timedelta(days=1)


def binance_name(c: str) -> str:
    return f"1000{c[1:]}USDT" if c.startswith("k") else f"{c}USDT"


def other_venue(coins, idx, cache: str = "data/universe") -> Tuple[pd.DataFrame, pd.DataFrame]:
    P, F = {}, {}
    for c in coins:
        p = Path(cache) / f"{binance_name(c)}.parquet"
        if p.exists():
            x = pd.read_parquet(p)
            P[c], F[c] = x["close"], x["funding"]
    return pd.concat(P, axis=1).reindex(idx), pd.concat(F, axis=1).reindex(idx)


def spread_positions(gap: pd.DataFrame, eligible: pd.DataFrame, enter: float = ENTER, leave: float = LEAVE, max_pairs: int = MAX_PAIRS) -> pd.DataFrame:
    """+1 is short Hyperliquid and long the other venue. Each day uses only that day's close, and incumbents are not displaced by a larger new gap."""
    pos = pd.DataFrame(0.0, index=gap.index, columns=gap.columns)
    state: Dict[str, float] = {}
    for t in gap.index:
        g, ok = gap.loc[t], eligible.loc[t]
        for c in list(state):
            x = g.get(c, np.nan)
            if not ok.get(c, False) or np.isnan(x) or abs(x) < leave or np.sign(x) != state[c]:
                del state[c]
        room = max_pairs - len(state)
        if room > 0:
            cand = g[ok & (g.abs() >= enter)].drop(labels=list(state), errors="ignore").abs().sort_values(ascending=False, kind="stable")
            for c in cand.index[:room]:
                state[c] = float(np.sign(g[c]))
        for c, s in state.items():
            pos.at[t, c] = s
    return pos


def spread_book(d: Dict[str, pd.DataFrame], delay: int = 0, cost_mult: float = 1.0, enter: float = ENTER, leave: float = LEAVE) -> Tuple[pd.Series, int, dict]:
    P, V, F = d["P"], d["V"], d["F"]
    Q, B = other_venue(list(P.columns), P.index)
    Q, B = Q.reindex(columns=P.columns), B.reindex(columns=P.columns)
    elig, large = universe(V)
    gap = (F - B).rolling(3, min_periods=3).mean() * 365
    pricegap = (np.log(P) - np.log(Q)).abs().rolling(30, min_periods=20).median()
    ok = elig & (pricegap < MAX_PRICE_GAP) & P.shift(-1).notna() & Q.shift(-1).notna()
    w = spread_positions(gap, ok, enter, leave).shift(delay).fillna(0.0) * PAIR_WEIGHT
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    slip = pd.DataFrame(np.where(large.reindex_like(w).fillna(False), SLIP_LARGE_BP, SLIP_SMALL_BP), index=w.index, columns=w.columns)
    cost = (change * (PERP_TAKER_BP + OTHER_TAKER_BP + 2 * slip) * 1e-4 * cost_mult).sum(axis=1)
    fund = (held * (F - B).fillna(0.0)).sum(axis=1)
    basis = (held * (Q.pct_change(fill_method=None) - P.pct_change(fill_method=None)).fillna(0.0)).sum(axis=1)
    net = fund + basis - cost
    start = (held.abs().sum(axis=1) > 0).idxmax()
    parts = {"fund": fund[start:], "basis": basis[start:], "cost": cost[start:], "pairs": (held != 0).sum(axis=1)[start:], "by_coin": (held * (F - B).fillna(0.0)).sum().sort_values(ascending=False)}
    return net[start:], int((change > 0).sum().sum()), parts


def check() -> None:
    """Cluster 46's precondition: does the bulk file agree with what the API says funding actually was?"""
    F = _pivot("funding_rate", "sum_funding") / 365
    rows = []
    for p in (ROOT / "funding_recent").glob("*.parquet"):
        if p.stem not in F.columns:
            continue
        r = pd.read_parquet(p)["rate"]
        daily = r.groupby(r.index.floor("D")).agg(["sum", "count"])
        daily = daily[daily["count"] == 24]["sum"]
        j = pd.concat({"bulk": F[p.stem], "api": daily}, axis=1).dropna()
        if len(j):
            rows.append({"coin": p.stem, "days": len(j), "bulk_bp": j["bulk"].mean() * 1e4, "api_bp": j["api"].mean() * 1e4, "mean_abs_diff_bp": (j["bulk"] - j["api"]).abs().mean() * 1e4, "corr": j["bulk"].corr(j["api"])})
    t = pd.DataFrame(rows).set_index("coin")
    print(f"coins {len(t)}, overlap days median {t['days'].median():.0f}; daily funding, bp")
    print(t.describe().loc[["mean", "50%", "max"]].round(3).to_string())
    print(t.sort_values("mean_abs_diff_bp").tail(8).round(3).to_string())


def _spread_line(label: str, r: pd.Series, n: int, parts: dict) -> None:
    _show(label, report(r, n))
    i = r.index
    print(f"{'':26s} funding {parts['fund'].reindex(i).mean() * 365:6.1%}/yr, price gap {parts['basis'].reindex(i).mean() * 365:6.1%}/yr, cost {parts['cost'].reindex(i).mean() * 365:6.1%}/yr, "
          f"pairs open mean {parts['pairs'].reindex(i).mean():.1f}, worst day {r.min():.2%}, t {r.mean() / r.std() * math.sqrt(len(r)):.2f}", flush=True)


def run_spread(open_holdout: bool = False) -> None:
    d = load_native()
    r, n, parts = spread_book(d)
    late, _, _ = spread_book(d, delay=1)
    dbl, _, _ = spread_book(d, cost_mult=2.0)
    x = r[:DEV_END]
    print("Cluster 46 development to", DEV_END.date(), "(Binance as a stand-in for OKX)")
    _spread_line("venue_gap dev", x, n, parts)
    print(f"{'':26s} one day late SR {sharpe(late[:DEV_END], 365):5.2f} double cost SR {sharpe(dbl[:DEV_END], 365):5.2f}  by year "
          + ", ".join(f"{y}: SR {sharpe(g, 365):.2f} {g.sum():.1%}" for y, g in x.groupby(x.index.year)), flush=True)
    print("  largest funding earned, dev coins are not separated here:", parts["by_coin"].head(5).round(4).to_dict())
    if open_holdout:
        h = r[HOLDOUT_START:BULK_END]
        print("HOLDOUT, first and only look:", HOLDOUT_START, "to", BULK_END)
        _spread_line("venue_gap HOLDOUT", h, n, parts)
        print(f"{'':26s} one day late SR {sharpe(late[HOLDOUT_START:BULK_END], 365):5.2f} double cost SR {sharpe(dbl[HOLDOUT_START:BULK_END], 365):5.2f}", flush=True)


def flow_signals(d: Dict[str, pd.DataFrame]) -> Dict[str, Tuple[pd.DataFrame, str]]:
    P, V = d["P"], d["V"]
    adv = V.rolling(30, min_periods=10).mean()
    L = _pivot("daily_notional_liquidated_by_coin", "daily_notional_liquidated").reindex(index=P.index, columns=P.columns).fillna(0.0)
    O = _pivot("open_interest", "open_interest").reindex(index=P.index, columns=P.columns)
    O = O.where(O > 0)
    liq = -np.sign(P.pct_change(fill_method=None)) * L / adv
    age = (V.fillna(0) > 0).cumsum().where(V.fillna(0).cumsum() > 0)
    tie = np.log(adv.where(adv > 0)) / 1e4                       # below one day of age for any realistic volume, so only ties see it
    return {"liq_reversal": (liq, "daily"), "oi_growth_fade": (-(O / O.shift(7) - 1), "weekly"), "young_short": (age + tie, "weekly")}


def run_flows(open_holdout: str = None) -> None:
    d = load_native()
    print("Clusters 47 and 48 development to", DEV_END.date())
    print("  random signals: mean, sd, best Sharpe, daily", [round(x, 2) for x in placebo(d, "daily", end=DEV_END)], "weekly", [round(x, 2) for x in placebo(d, "weekly", end=DEV_END)], flush=True)
    for name, (s, freq) in flow_signals(d).items():
        r, n = _book(s, freq, d, end=DEV_END)
        _show(name, report(r, n))
        late, _ = _book(s, freq, d, delay=1, end=DEV_END)
        dbl, _ = _book(s, freq, d, cost_mult=2.0, end=DEV_END)
        print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f}   double cost SR {sharpe(dbl, 365):5.2f}   by year "
              + ", ".join(f"{y}: {sharpe(g, 365):.2f}" for y, g in r.groupby(r.index.year)), flush=True)
        if open_holdout == name:
            h, nh = _book(s, freq, d, start=HOLDOUT_START, end=BULK_END)
            print("HOLDOUT, first and only look:", name)
            _show(name, report(h, nh))
            late, _ = _book(s, freq, d, delay=1, start=HOLDOUT_START, end=BULK_END)
            dbl, _ = _book(s, freq, d, cost_mult=2.0, start=HOLDOUT_START, end=BULK_END)
            print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f}   double cost SR {sharpe(dbl, 365):5.2f}", flush=True)


# ------------------------------------------------------------------------------------------------ cluster 49
PAIRS = {"BTC": "UBTC", "ETH": "UETH", "SOL": "USOL", "HYPE": "HYPE", "ZEC": "UZEC", "PUMP": "UPUMP", "PURR": "PURR", "ENA": "UENA", "MON": "UMON",
         "XPL": "UXPL", "FARTCOIN": "UFART", "PENGU": "HPENGU", "SEI": "HSEI", "XMR": "XMR1"}
CORE = {"BTC", "ETH", "SOL", "HYPE", "ZEC"}
ROT_ENTER, ROT_LEAVE = 0.15, 0.05
ROT_TOP = 5
ROT_MIN_SPOT = 200_000.0
ROT_CAPITAL = 1.5
ROT_DIR = ROOT / "carry"
RESIZE_STEP = 0.25
LIQ_RISE = 0.45
LIQ_LOSS = 0.05
MAX_RISE = 0.20


def fetch_pairs() -> None:
    spot, sctx = post({"type": "spotMetaAndAssetCtxs"})
    tok = {t["index"]: t["name"] for t in spot["tokens"]}
    vol = {x["coin"]: float(x.get("dayNtlVlm", 0)) for x in sctx}
    best: Dict[str, str] = {}
    for u in spot["universe"]:
        if tok[u["tokens"][1]] == "USDC" and vol.get(u["name"], 0) > vol.get(best.get(tok[u["tokens"][0]], ""), -1):
            best[tok[u["tokens"][0]]] = u["name"]
    for perp, t in PAIRS.items():
        if (ROT_DIR / f"{perp}_funding.parquet").exists():
            continue
        _candles(best[t], "1d").to_parquet(ROT_DIR / f"{t}_spot.parquet")
        _candles(perp, "1d").to_parquet(ROT_DIR / f"{perp}_perp.parquet")
        _funding(perp).to_parquet(ROT_DIR / f"{perp}_funding.parquet")
        print("fetched", perp, flush=True)


def load_pairs(quiet: bool = False) -> Dict[str, pd.DataFrame]:
    out = {}
    for perp, t in PAIRS.items():
        sp = pd.read_parquet(ROT_DIR / f"{t}_spot.parquet")
        pp = pd.read_parquet(ROT_DIR / f"{perp}_perp.parquet")
        d = pd.DataFrame({"spot": sp["c"], "usd": sp["c"] * sp["v"], "perp": pp["c"], "h": pp["h"], "l": pp["l"]}).dropna()
        d = d[d.index >= (d["usd"] >= 100_000).idxmax()]
        d.attrs["funding"] = pd.read_parquet(ROT_DIR / f"{perp}_funding.parquet")["rate"]
        gap = np.log(d["spot"] / d["perp"]).abs().median()
        if not quiet:
            print(f"  {perp:9s} {t:7s} from {d.index[0].date()} median price gap {gap:.3%}, spot ${d['usd'].tail(30).mean():,.0f}/day", flush=True)
        if gap < 0.03:                              # a wider median gap is not the same token
            out[perp] = d
    return out


def rotation_positions(score: pd.DataFrame, elig: pd.DataFrame, enter: float = ROT_ENTER, leave: float = ROT_LEAVE, top: int = ROT_TOP) -> pd.DataFrame:
    pos = pd.DataFrame(0.0, index=score.index, columns=score.columns)
    state: set = set()
    for t in score.index:
        s, ok = score.loc[t], elig.loc[t]
        state = {c for c in state if ok[c] and not np.isnan(s[c]) and s[c] >= leave}
        if len(state) < top:
            cand = s[ok & (s >= enter)].drop(labels=list(state), errors="ignore").sort_values(ascending=False, kind="stable")
            state |= set(cand.index[: top - len(state)])
        for c in state:
            pos.at[t, c] = 1.0
    return pos


def margin_charges(held: pd.Series, close: pd.Series, high: pd.Series, low: pd.Series, leg_bp: float, liq_loss: float = LIQ_LOSS, one_day: bool = False, liq_rise: float = LIQ_RISE) -> Tuple[pd.Series, int, int]:
    """Fraction of capital charged per day for keeping the short's margin. See 'Margin model' in docs/HL_EDGE.md.
    `held` is the capital weight carried through each day. Returns the charges, resizes and liquidations.
    one_day: liquidate only on a 45 % rise from the prior close. Added after the registered result, as a move through +25 % would already have been resized."""
    out = pd.Series(0.0, index=held.index)
    leg = leg_bp * 1e-4
    ref, prev, resizes, liqs = None, np.nan, 0, 0
    for t, w in held.items():
        c, h, l = close.get(t, np.nan), high.get(t, np.nan), low.get(t, np.nan)
        if w <= 0 or np.isnan(c):
            ref = None
        else:
            if ref is None:
                ref = prev if not np.isnan(prev) else c
            h = c if np.isnan(h) else h
            l = c if np.isnan(l) else l
            trigger = prev if one_day and not np.isnan(prev) else ref
            if h >= trigger * (1 + liq_rise):
                out[t] += w * (liq_loss + leg)
                liqs += 1
                ref = c
            else:
                while h >= ref * (1 + RESIZE_STEP):
                    out[t] += w * RESIZE_STEP * leg
                    resizes += 1
                    ref *= 1 + RESIZE_STEP
                while l <= ref / (1 + RESIZE_STEP):
                    out[t] += w * RESIZE_STEP * leg
                    resizes += 1
                    ref /= 1 + RESIZE_STEP
        if not np.isnan(c):
            prev = c
    return out, resizes, liqs


def rotation_book(data: Dict[str, pd.DataFrame], delay: int = 0, cost_mult: float = 1.0, margin: bool = False, liq_loss: float = LIQ_LOSS, one_day: bool = False, max_rise: float = None,
                 live: bool = False) -> Tuple[pd.Series, int, pd.DataFrame]:
    """live: the forward record's setting (hl_shadow's rotation_calm). The research eligibility asks for tomorrow's price, which the newest day
    never has, so every position read as closed on it and each stored forward day paid the whole book's exit (sweep 2026-11-20,
    docs/pending/sweep_amendments.md). Live, the newest day uses its own prices, as hl_edge.delist_mask does; research is unchanged."""
    idx = pd.DatetimeIndex(sorted(set().union(*[d.index for d in data.values()])))
    def panel(col: str) -> pd.DataFrame:                    # by column, as frames carrying a Series in attrs cannot be concatenated
        return pd.DataFrame({c: d[col].reindex(idx).values for c, d in data.items()}, index=idx)
    S, Q, U = panel("spot"), panel("perp"), panel("usd")
    F = pd.DataFrame(0.0, index=idx, columns=S.columns)
    score = pd.DataFrame(np.nan, index=idx, columns=S.columns)
    for c, d in data.items():
        h = d.attrs["funding"]
        F[c] = h.groupby(h.index.floor("D")).sum().reindex(idx).fillna(0.0)
        ann = (h.rolling(24 * 7, min_periods=24 * 7).mean() * 24 * 365).dropna()
        cut = idx + pd.Timedelta(hours=23)                  # the bar labelled d closes at d + 24h; the last settled hour before it
        score[c] = ann.reindex(cut, method="ffill").values
    nxt_s, nxt_q = S.shift(-1).notna(), Q.shift(-1).notna()
    if live and len(idx):
        nxt_s.iloc[-1], nxt_q.iloc[-1] = S.iloc[-1].notna(), Q.iloc[-1].notna()
    elig = (U.rolling(30, min_periods=30).mean() >= ROT_MIN_SPOT) & nxt_s & nxt_q
    if max_rise is not None:                                # cluster 50
        elig = elig & ((panel("h") / Q.shift(1) - 1).rolling(90, min_periods=90).max() < max_rise)
    pos = rotation_positions(score, elig).shift(delay).fillna(0.0)
    w = pos / ROT_TOP / ROT_CAPITAL
    held, change = w.shift(1).fillna(0.0), w.diff().abs().fillna(0.0)
    leg = pd.Series({c: PERP_TAKER_BP + (SLIP_LARGE_BP if c in CORE else SLIP_SMALL_BP) + 7.0 + (2.0 if c in CORE else 10.0) for c in S.columns})
    hedged = (S.pct_change(fill_method=None) - Q.pct_change(fill_method=None)).fillna(0.0)
    net = (held * (hedged + F)).sum(axis=1) - (change * leg * 1e-4 * cost_mult).sum(axis=1)
    start = (held.abs().sum(axis=1) > 0).idxmax()
    detail = pd.DataFrame({"days_in": (held > 0).sum(), "funding": (held * F).sum(), "basis": (held * hedged).sum(), "worst_day": (held * hedged).min(), "changes": (change > 0).sum()})
    if margin:
        H, L = panel("h"), panel("l")
        for c in S.columns:
            ch, rs, lq = margin_charges(held[c], Q[c], H[c], L[c], leg[c] * cost_mult, liq_loss, one_day)
            net = net - ch
            detail.loc[c, "margin"], detail.loc[c, "resizes"], detail.loc[c, "liquidations"] = ch.sum(), rs, lq
    return net[start:], int((change > 0).sum().sum()), detail


def run_rotation() -> None:
    fetch_pairs()
    data = load_pairs()
    r, n, det = rotation_book(data)
    late, _, _ = rotation_book(data, delay=1)
    dbl, _, _ = rotation_book(data, cost_mult=2.0)
    _show("carry_rotation", report(r, n))
    print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f} CAGR {(1 + late).prod() ** (365 / len(late)) - 1:.1%}; double cost SR {sharpe(dbl, 365):5.2f}; worst day {r.min():.2%}; "
          f"trailing 12m {(1 + r.iloc[-365:]).prod() - 1:.2%}, trailing 6m {(1 + r.iloc[-182:]).prod() - 1:.2%}", flush=True)
    print("  by year:", {str(y): round(float((1 + g).prod() - 1), 4) for y, g in r.groupby(r.index.year)})
    print(det[det["days_in"] > 0].sort_values("funding", ascending=False).round(4).to_string())
    for loss in (LIQ_LOSS, 0.15):
        m, nm, dm = rotation_book(data, margin=True, liq_loss=loss)
        _show(f"with margin, liq {loss:.0%}", report(m, nm))
        print(f"{'':26s} worst day {m.min():.2%}, trailing 12m {(1 + m.iloc[-365:]).prod() - 1:.2%}, 6m {(1 + m.iloc[-182:]).prod() - 1:.2%}; resizes {int(dm['resizes'].sum())}, liquidations {int(dm['liquidations'].sum())}, "
              f"margin cost {dm['margin'].sum():.2%} of capital in all", flush=True)
    print(dm[dm["liquidations"] > 0][["days_in", "resizes", "liquidations", "margin"]].round(4).to_string())
    core, nc, _ = carry_book(load_carry(100_000.0))
    core = core.reindex(r.index).fillna(0.0)
    _show("five fixed, same dates", report(core, nc))
    print(f"{'':26s} trailing 12m {(1 + core.iloc[-365:]).prod() - 1:.2%}, trailing 6m {(1 + core.iloc[-182:]).prod() - 1:.2%}")
    print(f"  rotation minus five fixed: {(r - core).mean() * 365:.2%}/yr, t {(r - core).mean() / (r - core).std() * math.sqrt(len(r)):.2f}")
    hy = load_carry(100_000.0)["HYPE"]
    h, nh, per = carry_book({"HYPE": hy})
    _show("hype_carry", report(h, nh))
    h2, _, _ = carry_book({"HYPE": hy}, 2.0)
    print(f"{'':26s} double cost SR {sharpe(h2, 365):5.2f}; worst day {h.min():.2%}; trailing 12m {(1 + h.iloc[-365:]).prod() - 1:.2%}, trailing 6m {(1 + h.iloc[-182:]).prod() - 1:.2%}; {per['HYPE']}")
    print("  by year:", {str(y): round(float((1 + g).prod() - 1), 4) for y, g in h.groupby(h.index.year)})


def _line(label: str, r: pd.Series, n: int, det: pd.DataFrame = None) -> None:
    _show(label, report(r, n))
    extra = f"; resizes {int(det['resizes'].sum())}, liquidations {int(det['liquidations'].sum())}" if det is not None and "resizes" in det else ""
    print(f"{'':26s} worst day {r.min():.2%}, trailing 12m {(1 + r.iloc[-365:]).prod() - 1:.2%}, 6m {(1 + r.iloc[-182:]).prod() - 1:.2%}, by year "
          + str({int(y): round(float((1 + g).prod() - 1), 4) for y, g in r.groupby(r.index.year)}) + extra, flush=True)


def fixed_with_margin(data: Dict[str, pd.DataFrame], coins, liq_loss: float = LIQ_LOSS, one_day: bool = False) -> Tuple[pd.Series, int, dict]:
    """Cluster 44's book, or one coin of it, charged for margin. `data` is what load_pairs gives."""
    r, n, _ = carry_book({c: data[c] for c in coins})
    counts = {"resizes": 0, "liquidations": 0}
    for c in coins:
        d = data[c]
        held = carry_positions(d.attrs["funding"], d.index).shift(1).fillna(0.0) / len(coins) / ROT_CAPITAL
        ch, rs, lq = margin_charges(held, d["perp"], d["h"], d["l"], PERP_TAKER_BP + SLIP_LARGE_BP + 7.0 + 2.0, liq_loss, one_day)
        r = r.sub(ch.reindex(r.index).fillna(0.0), fill_value=0.0)
        counts["resizes"] += rs
        counts["liquidations"] += lq
    return r, n, counts


def run_cluster50() -> None:
    data = load_pairs(quiet=True)
    print("Cluster 49 under the later one-day liquidation trigger, after the registered result, for comparison only:")
    for loss in (LIQ_LOSS, 0.15):
        m, n, det = rotation_book(data, margin=True, liq_loss=loss, one_day=True)
        _line(f"rotation one-day, liq {loss:.0%}", m, n, det)
    print("Cluster 50, registered margin model:")
    for loss in (LIQ_LOSS, 0.15):
        m, n, det = rotation_book(data, margin=True, liq_loss=loss, max_rise=MAX_RISE)
        _line(f"rotation_calm, liq {loss:.0%}", m, n, det)
    late, _, _ = rotation_book(data, delay=1, margin=True, max_rise=MAX_RISE)
    dbl, _, _ = rotation_book(data, cost_mult=2.0, margin=True, max_rise=MAX_RISE)
    print(f"{'':26s} one day late SR {sharpe(late, 365):5.2f} double cost SR {sharpe(dbl, 365):5.2f}", flush=True)
    m, n, det = rotation_book(data, margin=True, max_rise=MAX_RISE)
    print(det[det["days_in"] > 0][["days_in", "funding", "basis", "changes", "resizes", "liquidations", "margin"]].sort_values("funding", ascending=False).round(4).to_string())
    print("Fixed books, registered margin model:")
    five = sorted(CORE)
    for name, coins in (("floor_carry", five), ("hype_carry", ["HYPE"])):
        for loss in (LIQ_LOSS, 0.15):
            r, n, c = fixed_with_margin(data, coins, loss)
            _line(f"{name}, liq {loss:.0%}", r, n, pd.DataFrame([c]))


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("what", choices=["check", "spread", "flows", "rotation", "calm"])
    a.add_argument("--open-holdout", default=None)
    x = a.parse_args()
    if x.what == "check":
        check()
    elif x.what == "spread":
        run_spread(bool(x.open_holdout))
    elif x.what == "flows":
        run_flows(x.open_holdout)
    elif x.what == "calm":
        run_cluster50()
    else:
        run_rotation()

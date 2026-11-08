"""Cluster 240: does a registered allocation rule across the sleeves beat the current fixed weights on held-out data?

Registered before any result (2026-11-09). Nothing below is fitted: every number is fixed here, and weights are decided from past data only.

Sleeves (daily net returns at each sleeve's native size, as its own module scores it; a day inside a sleeve's record with no return is cash)
  carry        apex.hl_search3.binance_carry_record(): binance_carry at its 10 % vol target, 2023-12..2026-09. stack_exec holds it at full size.
  hype         apex.hl_search2.fixed_with_margin(load_pairs(), ["HYPE"])[0]: the HYPE spot/perp hedge with margin, 2024-12 onward.
  fade         apex.hl_xyz.weekend_fade(hl_xyz.load())[0]: the weekend fade on builder markets, 2025-12 onward.
  band         bayes_band as scored (clusters 231, 234): mean of bayes_v2._book("band_vt", n, "4h", period) over n in 30/60/120 for the
               periods test (2020-23), build (2024-25) and y2026 (2026-01..10), joined; gross per unit rebuilt as band_sizing.band_record does.
  crypto_book  the registry's FUNDED part, rebuilt as its runner sizes it (apex/live/crypto_book.target_weights) at daily resolution:
               edges.run_edge for xs_carry, xs_mom, ts_trend on edges.load_perp_panel (Binance 30-coin list, 2022-01..2026-09) at
               6.5 bp, causal 90-day inverse-vol across the three, book scaled to 10 % vol on its causal 90-day realised vol (cap 25).
               The 3x gross cap is not applied at daily resolution. The 30-coin list is today's (survivorship-flattered; registry: 0.77
               survivorship-free against about 1.0 here).
  chassis_two  cluster 235's two passes (registry SHADOW, "passed 2020-23 and 2026"): mean of chassis_lab.book("robot_breakout", "4h",
               "trend", p) and chassis_lab.book("refined_gold", "4h", "trend", p) for p in test, build, y2026.
  Not included: hl_core / core_turbo (carry and hype again), macro_perp_book (failed its backtest, cluster 33), floor_carry, hype-only and
  rotation books (fail gates), superatr_* and lab_five (failed a bar or 2026), throne.* (fail).
  Caveat registered now: bayes_band and chassis_two were themselves chosen on 2020-23 and 2026. Every candidate uses the same sleeves, so the
  test is of the weighting, not of the sleeves.

Candidates (all rebalanced weekly: weights decided from returns through Sunday, held Monday..Sunday)
  (a) fixed     today's weights: carry 1.0, hype 1.0, fade 1.0 (stack_lab = full_stack_c), band 0.12 (stack_exec.STACK_BAND_WEIGHT),
                crypto_book 1.0 (registry.allocation(): the one FUNDED part), chassis_two 0 (in no stack). A sleeve takes its weight from
                the first week it has a record.
  (b) inv_vol   w_i proportional to 1 / sd_i over the last 60 days, for sleeves with 60 full days of record; then scaled so the book's
                ex-ante vol on the same 60-day covariance equals that of (a)'s weights on it (same risk, re-spread).
  (c) risk_par  equal risk contribution on the full 90-day covariance (correlations included), sleeves with 90 days; scaled to (a)'s
                ex-ante vol on that 90-day covariance.
  (d) inv_vol_vt (b)'s relative weights scaled so the book's ex-ante vol (60-day covariance) is 20 % a year, then cut to fit margin with
                stack_exec's model and order: need = cross gross / PERP_LEV + isolated gross / ISO_LEV + hedge / HYPE_LEV, room =
                hedge x HYPE_LTV (hedge = hype weight; with no hedge, as in 2020-23, room = 1.0 of equity as cash, an extension the
                stack model does not cover). If need / room > MARGIN_CAP (0.90): fade cut first, then the added sleeves (band,
                crypto_book, chassis_two) together, then carry, each by bisection; the hedge is never cut. Gross per unit weight is each
                sleeve's largest daily gross in the last 60 days (fade 1.0 on isolated margin, every week has a weekend; hype hedge 1.0;
                chassis_two at band's per-unit gross, the same chassis).
Costs: each weekly change in a sleeve's weight pays 6.5 bp (Hyperliquid taker 4.5 + slippage 2) on |change| x that sleeve's mean daily gross
  per unit weight over the last 60 days (hype 2.0: spot and perp; fade 1.0). (a) pays the same rule when a sleeve enters.
Spans: the allocator runs continuously 2020-01..2026-09; it is judged on test 2020-01-01..2023-12-31 and 2026-01-01..2026-09-30 (the last
  day of the carry and crypto_book records). 2024-25 is run, not judged; nothing is tuned on any span.
Pass, per candidate (b..d): Sharpe (daily, x sqrt 365) above (a)'s on both periods, max drawdown no more than 1.2 x (a)'s on both, and a
  one-sided block-bootstrap p-value < 0.10 for the Sharpe difference on both: 1000 draws of paired 30-day moving blocks of the two daily
  return series in that period, p = share of draws whose Sharpe difference is <= 0.
One trial cluster: 3 candidates.

python -m apex.meta_alloc   -> reports/meta_alloc_240.json, reports/meta_alloc_240.md (sleeve panel cached in reports/meta_alloc_240_sleeves.parquet)
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np
import pandas as pd

SLEEVES = ("carry", "hype", "fade", "band", "crypto_book", "chassis_two")
FIXED = {"carry": 1.0, "hype": 1.0, "fade": 1.0, "band": 0.12, "crypto_book": 1.0, "chassis_two": 0.0}
IV_WINDOW, RP_WINDOW = 60, 90
BOOK_VOL = 0.20
COST_BP = 6.5
ISOLATED_SLEEVES = ("fade",)
ADDED_SLEEVES = ("band", "crypto_book", "chassis_two")
SPANS = {"test_2020_23": ("2020-01-01", "2023-12-31"), "y2026": ("2026-01-01", "2026-09-30")}
RUN_START, RUN_END = "2020-01-01", "2026-09-30"
BLOCK, DRAWS, SEED = 30, 1000, 240
P_MAX, DD_SLACK = 0.10, 1.20
CACHE = Path("reports/meta_alloc_240_sleeves.parquet")


# ------------------------------------------------------------------------------------------------ allocation rules (pure, past data in)
def mondays(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    return index[index.dayofweek == 0]


def ex_ante_vol(w: pd.Series, cov: pd.DataFrame) -> float:
    w = w.reindex(cov.index).fillna(0.0).to_numpy()
    return float(math.sqrt(max(w @ cov.to_numpy() @ w, 0.0)))


def full_window(past: pd.DataFrame, window: int) -> pd.DataFrame:
    """The last `window` rows of the sleeves that have a return on every one of them."""
    p = past.iloc[-window:]
    if len(p) < window:
        return p.iloc[:, :0]
    return p.loc[:, p.notna().all()]


def inv_vol(past: pd.DataFrame, window: int = IV_WINDOW) -> pd.Series:
    p = full_window(past, window)
    sd = p.std()
    sd = sd[sd > 0]
    if sd.empty:
        return pd.Series(dtype=float)
    w = 1.0 / sd
    return w / w.sum()


def erc(cov: pd.DataFrame, iters: int = 500, tol: float = 1e-10) -> pd.Series:
    """Equal-risk-contribution weights (long only, summing to 1) by the fixed-point iteration w_i <- 1 / (Sigma w)_i, normalised."""
    S = cov.to_numpy()
    n = len(S)
    w = 1.0 / np.sqrt(np.diag(S))
    w /= w.sum()
    for _ in range(iters):
        m = S @ w
        m = np.where(m > 0, m, np.nan)
        nw = 1.0 / m
        if np.isnan(nw).any():                 # a negative marginal risk: fall back to inverse vol
            nw = 1.0 / np.sqrt(np.diag(S))
            nw /= nw.sum()
            return pd.Series(nw, index=cov.index)
        nw = 0.5 * w + 0.5 * nw / nw.sum()
        if np.abs(nw - w).max() < tol:
            w = nw
            break
        w = nw
    return pd.Series(w / w.sum(), index=cov.index)


def risk_parity(past: pd.DataFrame, window: int = RP_WINDOW) -> pd.Series:
    p = full_window(past, window)
    p = p.loc[:, p.std() > 0]
    if p.shape[1] == 0:
        return pd.Series(dtype=float)
    return erc(p.cov())


def fixed_now(past: pd.DataFrame, fixed: Dict[str, float] = FIXED) -> pd.Series:
    """(a): each sleeve at its fixed weight once it has any record."""
    live = [c for c in past.columns if past[c].notna().any()]
    return pd.Series({c: fixed.get(c, 0.0) for c in live}, dtype=float)


def match_vol(rel: pd.Series, target: pd.Series, cov: pd.DataFrame) -> pd.Series:
    """Scale rel so its ex-ante vol on cov equals target's on cov (target restricted to cov's sleeves)."""
    if rel.empty:
        return rel
    v_rel, v_tgt = ex_ante_vol(rel, cov), ex_ante_vol(target.reindex(cov.index).fillna(0.0), cov)
    return rel * (v_tgt / v_rel) if v_rel > 0 else rel * 0.0


def margin_need(w: pd.Series, gross: pd.Series) -> float:
    """stack_exec's margin model as need / room; with no hedge the room is 1.0 of equity as cash (an extension)."""
    from .live.stack_exec import HYPE_LEV, HYPE_LTV, ISO_LEV, PERP_LEV
    hedge = float(w.get("hype", 0.0))
    need = 0.0
    for c, x in w.items():
        if c == "hype":
            continue
        g = abs(x) * float(gross.get(c, 0.0))
        need += g / (ISO_LEV if c in ISOLATED_SLEEVES else PERP_LEV)
    need += hedge / HYPE_LEV
    room = hedge * HYPE_LTV if hedge > 0 else 1.0
    return need / room


def fit_margin(w: pd.Series, gross: pd.Series, cap: Optional[float] = None) -> Tuple[pd.Series, Dict[str, float]]:
    """stack_exec.fit_margin's order on sleeve weights: fade, then the added sleeves, then carry; the hedge never."""
    from .live.stack_exec import MARGIN_CAP
    cap = MARGIN_CAP if cap is None else cap
    k = {"fade": 1.0, "extra": 1.0, "carry": 1.0}
    group = {"fade": ("fade",), "extra": ADDED_SLEEVES, "carry": ("carry",)}

    def build(kk):
        out = w.copy()
        for g, names in group.items():
            for n in names:
                if n in out.index:
                    out[n] = out[n] * kk[g]
        return out
    if margin_need(w, gross) <= cap:
        return w, k
    for part in ("fade", "extra", "carry"):
        if margin_need(build({**k, part: 0.0}), gross) > cap:
            k[part] = 0.0
            continue
        lo, hi = 0.0, 1.0
        for _ in range(30):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if margin_need(build({**k, part: mid}), gross) <= cap else (lo, mid)
        k[part] = lo
        break
    return build(k), k


def weights_on(past_r: pd.DataFrame, past_g: pd.DataFrame, rule: str) -> pd.Series:
    """Weights for the coming week from data strictly before it. past_g: daily gross per unit weight."""
    a = fixed_now(past_r)
    if rule == "fixed":
        return a
    if rule in ("inv_vol", "inv_vol_vt"):
        rel = inv_vol(past_r)
        cov = full_window(past_r, IV_WINDOW)[rel.index].cov() if not rel.empty else None
        if rel.empty:
            return rel
        if rule == "inv_vol":
            return match_vol(rel, a, cov)
        v = ex_ante_vol(rel, cov) * math.sqrt(365)
        w = rel * (BOOK_VOL / v) if v > 0 else rel * 0.0
        gmax = past_g.iloc[-IV_WINDOW:].max().reindex(w.index).fillna(0.0)
        return fit_margin(w, gmax)[0]
    if rule == "risk_par":
        rel = risk_parity(past_r)
        if rel.empty:
            return rel
        return match_vol(rel, a, full_window(past_r, RP_WINDOW)[rel.index].cov())
    raise ValueError(rule)


def simulate(R: pd.DataFrame, G: pd.DataFrame, rule: str, start: str = RUN_START, end: str = RUN_END,
             weigher: Callable = weights_on) -> Tuple[pd.Series, pd.DataFrame]:
    """Daily book return net of rebalance costs, and the weekly weights. Weights for the week starting Monday m use R and G before m only."""
    R = R.loc[:end]
    days = R.loc[start:end].index
    weeks = mondays(days)
    if len(days) and days[0] not in weeks:
        weeks = weeks.insert(0, days[0])
    W = pd.DataFrame(0.0, index=weeks, columns=R.columns)
    for m in weeks:
        w = weigher(R.loc[R.index < m], G.loc[G.index < m], rule)
        W.loc[m, w.index] = w.values
    Wd = W.reindex(days, method="ffill").fillna(0.0)
    book = (Wd * R.loc[days].fillna(0.0)).sum(axis=1)
    gmean = G.rolling(IV_WINDOW, min_periods=1).mean().shift(1).reindex(days).fillna(0.0)
    change = W.diff().abs()
    change.iloc[0] = W.iloc[0].abs()
    cost = (change * gmean.reindex(weeks)).sum(axis=1) * COST_BP * 1e-4
    book = book - cost.reindex(days).fillna(0.0)
    return book, W


# ------------------------------------------------------------------------------------------------ judging
def sharpe(r: pd.Series) -> float:
    r = r.dropna()
    sd = float(r.std())
    return float(r.mean()) / sd * math.sqrt(365) if sd > 0 else 0.0


def max_dd(r: pd.Series) -> float:
    eq = (1 + r.fillna(0.0)).cumprod()
    return float((1 - eq / eq.cummax()).max()) if len(eq) else 0.0


def block_p(x: pd.Series, y: pd.Series, block: int = BLOCK, draws: int = DRAWS, seed: int = SEED) -> float:
    """One-sided p for Sharpe(x) > Sharpe(y): share of paired moving-block resamples whose difference is <= 0."""
    j = pd.concat([x, y], axis=1).fillna(0.0).to_numpy()
    n = len(j)
    if n < 2 * block:
        return float("nan")
    rng = np.random.default_rng(seed)
    nb = int(math.ceil(n / block))
    starts = rng.integers(0, n - block + 1, size=(draws, nb))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]).reshape(draws, -1)[:, :n]
    a, b = j[idx, 0], j[idx, 1]

    def sh(m):
        sd = m.std(axis=1, ddof=1)
        return np.where(sd > 0, m.mean(axis=1) / np.where(sd > 0, sd, 1.0), 0.0) * math.sqrt(365)
    return float((sh(a) - sh(b) <= 0).mean())


def period_stats(r: pd.Series) -> dict:
    eq = (1 + r).cumprod()
    years = max(len(r) / 365.0, 1e-9)
    return {"days": int(len(r)), "sharpe": round(sharpe(r), 3), "annual_pct": round(float(r.mean()) * 365 * 100, 2),
            "cagr_pct": round(float(eq.iloc[-1] ** (1 / years) - 1) * 100, 2) if len(r) else 0.0,
            "vol_pct": round(float(r.std()) * math.sqrt(365) * 100, 2), "max_dd_pct": round(max_dd(r) * 100, 2)}


def judge(books: Dict[str, pd.Series], spans=SPANS) -> dict:
    out: dict = {}
    base = books["fixed"]
    for name, b in books.items():
        row = {}
        for p, (s, e) in spans.items():
            x, y = b.loc[s:e], base.loc[s:e]
            st = period_stats(x)
            if name != "fixed":
                st["sharpe_diff"] = round(st["sharpe"] - sharpe(y), 3)
                st["dd_ratio"] = round(max_dd(x) / max_dd(y), 3) if max_dd(y) > 0 else None
                st["p_boot"] = round(block_p(x, y), 4)
                st["pass"] = bool(st["sharpe_diff"] > 0 and (st["dd_ratio"] is not None and st["dd_ratio"] <= DD_SLACK) and st["p_boot"] < P_MAX)
            row[p] = st
        if name != "fixed":
            row["pass"] = all(row[p]["pass"] for p in spans)
        out[name] = row
    return out


# ------------------------------------------------------------------------------------------------ sleeve records (regenerated from their modules)
def _band_and_chassis() -> Tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    from . import bayes_v2 as b
    from . import chassis_lab as ch
    from . import strat_lab as sl
    rets, grs, chs, chg = [], [], [], []
    for period in ("test", "build", "y2026"):
        rets.append(pd.concat([b._book("band_vt", n, "4h", period) for n in (30, 60, 120)], axis=1).fillna(0.0).mean(axis=1))
        data, start = sl.load_scored(b.PERIODS[period])
        idx = pd.concat(data.values()).index
        first = start if start is not None else idx.min()
        days = pd.date_range(first.floor("D"), idx.max().floor("D"), freq="D")
        tot = pd.Series(0.0, index=days)
        for n in (30, 60, 120):
            for coin, raw in data.items():
                _, w = b.positions(raw, "band_vt", n, "4h")
                tot = tot.add(w.abs().groupby(w.index.floor("D")).max().reindex(days, fill_value=0.0), fill_value=0.0)
        grs.append(tot / (len(data) * 3))
        chs.append(pd.concat([ch.book(nm, "4h", "trend", period)[0] for nm in ("robot_breakout", "refined_gold")], axis=1).fillna(0.0).mean(axis=1))
    band, bg, chas = pd.concat(rets), pd.concat(grs), pd.concat(chs)
    keep = lambda s: s[~s.index.duplicated(keep="last")].sort_index()      # noqa: E731
    return keep(band), keep(bg), keep(chas), keep(bg)


def _carry_gross() -> pd.Series:
    """binance_carry's daily gross at its 10 % vol target: xs_book's weights times vol_target's leverage."""
    from .hl_edge import TARGET_VOL, balanced, binance_funding, universe
    from .hl_edge import RISK_UNIT
    from .hl_search3 import binance_carry_record, extended_panel
    D = extended_panel()
    P, V = D["P"], D["V"]
    cols = list(P.columns)
    sig = -binance_funding(cols, P.index).rolling(7, min_periods=5).sum().reindex(columns=cols)
    elig, _ = universe(V, 50)
    dvol = np.log(P).diff().rolling(30, min_periods=10).std()
    w = (balanced(sig.where(elig)) / dvol).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    w = w.div((w.abs() * dvol).sum(axis=1).replace(0, np.nan), axis=0) * RISK_UNIT
    mon = pd.Series(w.index.dayofweek == 0, index=w.index)
    w = w.where(mon, np.nan).ffill().fillna(0.0).where(P.shift(-1).notna(), 0.0)
    held = w.shift(1).fillna(0.0).abs().sum(axis=1)
    raw, _ = binance_carry_record()
    from .hl_search3 import xs_book
    base, _ = xs_book(sig, "weekly", D)
    rv = base.rolling(90, min_periods=30).std().shift(1) * math.sqrt(365)
    lev = (TARGET_VOL / rv).clip(upper=25.0).fillna(1.0)
    return (held.reindex(lev.index) * lev).reindex(raw.index)


def _crypto_book() -> Tuple[pd.Series, pd.Series]:
    from .edges import hourly_vol, load_perp_panel, run_edge, EDGES
    P, V, F = load_perp_panel()
    h = hourly_vol(P)
    R, G = {}, {}
    for name in ("xs_carry", "xs_mom", "ts_trend"):
        R[name] = run_edge(name, P, V, F, h, cost_bp=6.5)["daily"]
        Wn = EDGES[name](P, V, F, h).reindex_like(P).fillna(0.0).where(P.notna(), 0.0)
        G[name] = Wn.abs().sum(axis=1).resample("1D").max()
    R, G = pd.DataFrame(R), pd.DataFrame(G).reindex(pd.DataFrame(R).index)
    sw = (1.0 / R.rolling(90, min_periods=30).std().shift(1)).replace([np.inf], np.nan)
    sw = sw.div(sw.sum(axis=1), axis=0)
    book = (R * sw).sum(axis=1, min_count=1).dropna()
    rv = book.rolling(90, min_periods=30).std().shift(1) * math.sqrt(365)
    lev = (0.10 / rv).clip(upper=25.0).fillna(1.0)
    gross = (G * sw).sum(axis=1).reindex(book.index) * lev
    return book * lev, gross


def build_panel(refresh: bool = False) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """(returns, gross per unit weight), daily, one column per sleeve; NaN outside a sleeve's record, 0 on a cash day inside it."""
    if CACHE.exists() and not refresh:
        d = pd.read_parquet(CACHE)
        return d[[c for c in d if c.startswith("r_")]].rename(columns=lambda c: c[2:]), d[[c for c in d if c.startswith("g_")]].rename(columns=lambda c: c[2:])
    from . import hl_xyz as x
    from .hl_search2 import fixed_with_margin, load_pairs
    from .hl_search3 import binance_carry_record
    band, bg, chas, cg = _band_and_chassis()
    cb, cbg = _crypto_book()
    r = {"carry": binance_carry_record()[0], "hype": fixed_with_margin(load_pairs(quiet=True), ["HYPE"])[0],
         "fade": x.weekend_fade(x.load())[0], "band": band, "crypto_book": cb, "chassis_two": chas}
    try:
        carry_g = _carry_gross()
    except Exception:                                          # noqa: BLE001  gross only feeds costs and the margin cap
        carry_g = None
    days = pd.date_range("2020-01-01", max(s.index.max() for s in r.values()).floor("D"), freq="D")
    Rr, Gg = {}, {}
    for k, s in r.items():
        s = s.copy()
        s.index = pd.DatetimeIndex(s.index).tz_localize(None) if getattr(s.index, "tz", None) else pd.DatetimeIndex(s.index)
        s = s.groupby(s.index.floor("D")).sum()
        lo, hi = s.index.min(), s.index.max()
        full = s.reindex(days)
        full[(days >= lo) & (days <= hi)] = full[(days >= lo) & (days <= hi)].fillna(0.0)
        Rr[k] = full
    Gg["carry"] = (carry_g.groupby(carry_g.index.floor("D")).max().reindex(days) if carry_g is not None else pd.Series(1.0, index=days))
    Gg["hype"] = pd.Series(2.0, index=days)
    Gg["fade"] = pd.Series(1.0, index=days)
    Gg["band"] = bg.reindex(days)
    Gg["crypto_book"] = cbg.reindex(days)
    Gg["chassis_two"] = cg.reindex(days)
    R, G = pd.DataFrame(Rr), pd.DataFrame(Gg).ffill().fillna(0.0)
    CACHE.parent.mkdir(exist_ok=True)
    pd.concat([R.add_prefix("r_"), G.add_prefix("g_")], axis=1).to_parquet(CACHE)
    return R, G


# ------------------------------------------------------------------------------------------------ the run
RULES = ("fixed", "inv_vol", "risk_par", "inv_vol_vt")


def run(refresh: bool = False) -> dict:
    R, G = build_panel(refresh)
    books, W = {}, {}
    for rule in RULES:
        books[rule], W[rule] = simulate(R, G, rule)
    res = judge(books)
    out = {"cluster": 240, "registered": "apex/meta_alloc.py docstring, 2026-11-09, before results",
           "sleeves": {k: {"from": str(R[k].first_valid_index().date()), "to": str(R[k].last_valid_index().date())} for k in R},
           "spans": SPANS, "results": res,
           "mean_weights": {rule: {p: W[rule].loc[s:e].mean().round(3).to_dict() for p, (s, e) in SPANS.items()} for rule in RULES},
           "run_2024_25": {rule: period_stats(books[rule].loc["2024-01-01":"2025-12-31"]) for rule in RULES},
           "sleeve_alone": {k: {p: period_stats(R[k].loc[s:e].dropna()) for p, (s, e) in SPANS.items() if R[k].loc[s:e].notna().sum() > 30} for k in R}}
    out["verdict"] = {r: res[r]["pass"] for r in RULES if r != "fixed"}
    return out


def markdown(r: dict) -> str:
    L = ["# Cluster 240: a meta-allocator across the sleeves", "",
         "Registered in apex/meta_alloc.py before any result. Weekly weights from past data only, costs on weight changes, nothing fitted. "
         "Pass: Sharpe above (a) on both periods, max DD within 1.2x of (a)'s, block-bootstrap (30-day, 1000) p < 0.10 on both.", "",
         "Sleeve records: " + "; ".join(f"{k} {v['from']}..{v['to']}" for k, v in r["sleeves"].items()) + ".", "",
         "| Candidate | Period | Sharpe | annual | vol | max DD | Sharpe diff | DD ratio | p | pass |", "|---|---|---|---|---|---|---|---|---|---|"]
    for name, row in r["results"].items():
        for p in SPANS:
            s = row[p]
            L.append(f"| {name} | {p} | {s['sharpe']:.2f} | {s['annual_pct']:.1f} % | {s['vol_pct']:.1f} % | {s['max_dd_pct']:.1f} % | "
                     f"{s.get('sharpe_diff', '')} | {s.get('dd_ratio', '')} | {s.get('p_boot', '')} | {s.get('pass', '')} |")
    L += ["", "Verdict: " + ", ".join(f"{k} {'PASS' if v else 'fail'}" for k, v in r["verdict"].items()) + ".", "",
          "## Mean weights per period", ""]
    for rule, per in r["mean_weights"].items():
        for p, w in per.items():
            L.append(f"- {rule} {p}: " + ", ".join(f"{k} {v:.2f}" for k, v in w.items() if abs(v) > 1e-4))
    L += ["", "## 2024-25 (run, not judged)", ""]
    for rule, s in r["run_2024_25"].items():
        L.append(f"- {rule}: Sharpe {s['sharpe']:.2f}, {s['annual_pct']:.1f} %/yr, max DD {s['max_dd_pct']:.1f} %")
    L += ["", "## Sleeves alone", ""]
    for k, per in r["sleeve_alone"].items():
        L.append(f"- {k}: " + "; ".join(f"{p} Sharpe {s['sharpe']:.2f}, DD {s['max_dd_pct']:.1f} % ({s['days']} d)" for p, s in per.items()))
    L += ["", "## Caveats", "",
          "- 2020-23 holds only band, chassis_two and (2022-23) crypto_book; carry starts 2023-12, hype 2024-12, fade 2025-12. The 2020-23 test is "
          "mostly band against band + chassis_two + crypto_book.",
          "- bayes_band and chassis_two were chosen on these same periods; all candidates share them, so the test is of weighting only.",
          "- crypto_book is rebuilt on today's 30-coin Binance list (survivorship-flattered) and without its 3x gross cap.",
          "- (d)'s margin uses stack_exec's model; with no HYPE hedge (2020-23) cash is taken as the room, which the stack model does not cover.",
          "- (a) is not margin-capped here; live, fit_margin would trim its weekend fade.", ""]
    return "\n".join(L)


if __name__ == "__main__":
    import sys
    res = run(refresh="--refresh" in sys.argv)
    Path("reports").mkdir(exist_ok=True)
    Path("reports/meta_alloc_240.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    Path("reports/meta_alloc_240.md").write_text(markdown(res), encoding="utf-8")
    print(markdown(res))

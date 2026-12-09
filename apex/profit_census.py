"""Profit census: where APEX actually makes money, measured only on what it recorded forward.

    python -m apex.profit_census --root C:/Users/User/apex-trading-system [--as-of 2026-12-09] [--json OUT] [--md OUT]

Reads `state/` and `data/` under --root and writes nothing there (the outputs go where --json / --md say). No keys, no
network, no orders: a measurement, not a trial. It adds nothing to REGISTRY_TRIALS. Every book is graded on its own
forward record only; no backtest number enters a rank.

Why: every book in APEX reports itself in its own units, with its own costs, on its own dates. This puts them on one
grid (net of what each writer charges, in dollars on one capital), says how each fill was priced, and says which
results could be luck once the number of books looked at is counted. The answer it gives is not flattering on purpose.

MATH SPEC (written before the first run; GROUND_TRUTH section 6.6)
----------------------------------------------------------------
Day: the UTC day [d 00:00, d+1 00:00), labelled d. r_d is a book's net return over day d as a fraction of its equity at
the start of d. Only CLOSED days are read: d + 1 day <= as_of. Everything a census as of T says is a function of data
labelled before T, so appending later days never changes an earlier census (tests/test_profit_census.py proves it).

Evidence tiers (how each fill was priced and which costs are in r_d):
  T1_TESTNET_VENUE    the Hyperliquid TESTNET account's own fills, fees and funding as the venue lists them (recorded in
                      the hash-chained ledger's fills lines). Real order path, testnet economics: testnet funding and
                      books differ from mainnet (GROUND_TRUTH 1.1), so its dollars are execution evidence, not edge.
  T2_LEDGER_WALKED    the hash-chained, outside-time-stamped forward ledger (state/ledger): each fill walked through the
                      L2 book recorded at that hour, taker fee by venue tier, HL funding as published on the units held,
                      USDC borrow on modelled margin. The strictest paper record APEX has.
  T3_PAPER_VENUE      paper venues that fill on live quotes without walking a book: the stack runners' journals
                      (state/hl_core_exec/<runner>/journal.jsonl: fills at the mid plus a flat 6.5 bp a side, settled
                      funding; the `paper` runner pays no funding), crypto_book (mid less 6.5 bp, hourly funding),
                      paper/carry_book (spot+perp legs at the touch, fees, funding; its own internal hash chain) and
                      paper/live_edge_book (half-spread + taker fee; funding ACCRUED from live snapshot rates, external
                      venue legs that APEX cannot execute today). Costs are flat, not walked: r_d is optimistic for size.
  T4_SHADOW_MODELLED  the forward shadow books' daily `net` (state/fund/{hl_shadow,estate,paper_ideas,statarb_shadow,
                      macro_shadow}, state/desk_books): daily-close accounting with the writer's modelled taker fee,
                      tiered slippage and funding; no order is simulated against a book.
  T5_SIGNAL_LAB       tape lab / forward desk cells (state/tape_lab, state/fwd_desk): a top-fifth minus bottom-fifth
                      spread at 7 bp a side, no capital. Reported apart; never ranked with books.

Money: every book is put on CAPITAL_USD = 10,000 (the paper notional the ledger and runners register):
  net_$ = 10,000 * (prod(1 + r_d) - 1),  net_$/day = net_$ / calendar days covered (first to last day, plus the span
  of a first row that covers several days). The book's own capital and its own-capital dollars are reported beside it.
  IRREGULAR books (rows covering several days: desk_books, the pilot twins' daily files) are graded on their dollars
  only; they are left out of the significance family because one row is not one day.

Statistics per book (daily, n days):
  m = mean r_d, s = sd r_d (ddof 1), Sharpe = m / s * sqrt(365).
  t = m / SE_NW(m): Newey-West (1987) Bartlett kernel, lag L = floor(4 * (n / 100) ** (2 / 9)); p two-sided from
      Student t with n - 1 df (H0: m = 0).
  Market: btc_d = BTC's UTC-day return (close of the 23:00 hourly bar of d over that of d - 1, data/live_hl/BTC_1h).
      OLS r_d = a + b * btc_d + e_d; t_alpha = a / SE_NW(a) with the same kernel and lag, p_alpha two-sided, n - 2 df.
  PSR / DSR: apex.fund.benchmark_certifier.compute_psr_dsr at REGISTRY_TRIALS (apex/trials.py) and FIRM_SR_SD 0.91.
  max_dd on prod(1 + r); worst_day = min r_d.
  Bootstrap: circular block bootstrap of r_d (block 3, 4,000 draws, seed 20261209): 5th / 95th percentile of the total.

Distinguishable from zero (family-wise 5 %, two-sided):
  Two books are linked when they share >= MIN_OVERLAP days and |Pearson rho| >= LINK_RHO (0.90) on them; a cluster is a
  connected component (single linkage). Picking the best variant of a cluster is selection, so a cluster's p-value is
  min(member p) * cluster size (Bonferroni inside it, capped at 1). Holm (1979) step-down across clusters at ALPHA.
  A book is DISTINGUISHABLE when its own p * cluster size clears the Holm threshold its cluster was tested at. The same
  is done on p_alpha: a book whose mean is distinguishable but whose alpha is not made its money from BTC's direction.

Capacity (books with per-fill records: T2 ledger books, T3 runners):
  per fill i: book equity E_i, coin c, traded notional q_i; ADV_c = 30-day mean of daily $ volume (data/hl/live/d1,
  v * c), sigma_c = 30-day sd of the coin's daily log return, both to the fill's day.
  u_i = q_i / (E_i * ADV_c): share of the coin's day per dollar of book equity.
  aum_participation = PARTICIPATION / P90(u_i): the book size at which 90 % of its trades stay under 1 % of a day.
  Square-root impact (Almgren-Chriss; Y = 0.7, the certifier's 0.5 temporary + 0.2 permanent):
      drag(A) = (365 / days) * sum_i (q_i / E_i) * Y * sigma_c * sqrt(u_i * A) = K * sqrt(A)   (fraction of A a year)
  impact_drag_at: drag at A = $10k, $100k, $1M, $10M (a model, on top of the fee and spread the book already pays).
  Compare it with an edge estimate you trust (the forward return here is one regime and is not one). Books without
  per-fill records get no capacity number (reported as not measured).

Kill flags (evidence, not a verdict; the owner or main agent decides):
  STRUCTURAL  a lab cell whose cost alone, turnover_day * 7 bp (the labs' own charge: net = gross - turnover * 7 bp),
              is above the largest gross edge ANY cell of either lab has shown: no signal seen so far could pay it.
  DUPLICATE   a book whose series equals another's to 1e-12 on every common day (compute spent twice).
  STALLED     a book with no closed day in the last STALL_DAYS days before as_of (no evidence is being made).
  LOSING      n >= 20, net < 0 and t_alpha < 0 (losing, and not because BTC went the wrong way).
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import gzip
import json
import math
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy import stats as _st

from apex.trials import REGISTRY_TRIALS

EXECUTION_MODE = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.profit_census.v1"

CAPITAL_USD = 10_000.0
ALPHA = 0.05
LINK_RHO = 0.90
MIN_OVERLAP = 10
MIN_DAYS_STATS = 8
STALL_DAYS = 5
PARTICIPATION = 0.01
AUM_TIERS = (10_000.0, 100_000.0, 1_000_000.0, 10_000_000.0)
IMPACT_Y = 0.7
LAB_SIDE_BP = 7.0
BOOT_BLOCK, BOOT_DRAWS, BOOT_SEED = 3, 4000, 20261209
FIRM_SR_SD = 0.91

T1, T2, T3, T4, T5 = "T1_TESTNET_VENUE", "T2_LEDGER_WALKED", "T3_PAPER_VENUE", "T4_SHADOW_MODELLED", "T5_SIGNAL_LAB"
TIER_ORDER = {T1: 1, T2: 2, T3: 3, T4: 4, T5: 5}
COSTS = {
    T1: "venue fees, venue funding, real fills (testnet economics)",
    T2: "taker fee by tier, fills walked through the recorded L2 book, HL funding, USDC borrow",
    T3: "flat per-side cost on live quotes (no book walk); funding as each paper venue charges it",
    T4: "writer's modelled taker fee + tiered slippage + funding, daily-close fills",
}
SHADOW_STORES = ("fund/hl_shadow", "fund/estate", "fund/paper_ideas", "fund/statarb_shadow")
RUNNERS = ("paper", "stack", "stack_c", "stack_n", "stack_max", "stack_max_1k", "stack_lab", "stack_all", "stack_best",
           "stack_dyn", "stack_combo", "stack_core", "stack_omni", "pilot_twin", "netted_pilot_twin")


# ------------------------------------------------------------------------------------------------ records
@dataclasses.dataclass
class Book:
    """One forward record. `daily` is r_d indexed by UTC day (naive, normalised). `fills` (optional) are per-fill dicts
    {day, coin, notional, equity} for capacity; `parts` (optional) are dollar components (price, funding, cost, ...)."""
    name: str
    family: str
    tier: str
    source: str
    own_capital: float
    daily: pd.Series
    fills: List[dict] = dataclasses.field(default_factory=list)
    parts: Dict[str, float] = dataclasses.field(default_factory=dict)
    notes: List[str] = dataclasses.field(default_factory=list)
    calendar_days: Optional[float] = None
    irregular: bool = False


# ------------------------------------------------------------------------------------------------ pure statistics
def nw_lag(n: int) -> int:
    """Newey-West automatic lag floor(4 (n/100)^(2/9)), at least 1."""
    return max(1, int(math.floor(4.0 * (max(n, 1) / 100.0) ** (2.0 / 9.0))))


def nw_se_mean(x: np.ndarray, lag: Optional[int] = None) -> float:
    """Newey-West standard error of the mean of x (Bartlett kernel)."""
    x = np.asarray(x, dtype=float)
    n = len(x)
    if n < 2:
        return float("nan")
    lag = nw_lag(n) if lag is None else lag
    e = x - x.mean()
    s = float(e @ e) / n
    for k in range(1, min(lag, n - 1) + 1):
        s += 2.0 * (1.0 - k / (lag + 1.0)) * float(e[k:] @ e[:-k]) / n
    return math.sqrt(max(s, 0.0) / n)


def ols_alpha_beta(y: np.ndarray, x: np.ndarray, lag: Optional[int] = None) -> Tuple[float, float, float]:
    """y = a + b x + e by OLS. Returns (a, b, t_a) with a Newey-West (HAC) standard error for a."""
    y, x = np.asarray(y, float), np.asarray(x, float)
    n = len(y)
    if n < 3 or float(np.var(x)) == 0.0:
        return float("nan"), float("nan"), float("nan")
    X = np.column_stack([np.ones(n), x])
    xtx_inv = np.linalg.inv(X.T @ X)
    coef = xtx_inv @ X.T @ y
    e = y - X @ coef
    lag = nw_lag(n) if lag is None else lag
    g = X * e[:, None]
    S = g.T @ g
    for k in range(1, min(lag, n - 1) + 1):
        w = 1.0 - k / (lag + 1.0)
        G = g[k:].T @ g[:-k]
        S += w * (G + G.T)
    cov = xtx_inv @ S @ xtx_inv
    se_a = math.sqrt(max(float(cov[0, 0]), 0.0))
    return float(coef[0]), float(coef[1]), float(coef[0] / se_a) if se_a > 0 else float("nan")


def p_two_sided(t: float, df: int) -> float:
    if not np.isfinite(t) or df < 1:
        return float("nan")
    return float(2.0 * _st.t.sf(abs(t), df))


def max_drawdown(r: np.ndarray) -> float:
    eq = np.cumprod(1.0 + np.asarray(r, float))
    if not len(eq):
        return 0.0
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    return float(np.max(1.0 - eq / peak))


def block_bootstrap_total(r: np.ndarray, block: int = BOOT_BLOCK, draws: int = BOOT_DRAWS, seed: int = BOOT_SEED) -> Tuple[float, float]:
    """5th and 95th percentile of prod(1 + r) - 1 under a circular block bootstrap (deterministic seed)."""
    r = np.asarray(r, float)
    n = len(r)
    if n < 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    k = int(math.ceil(n / block))
    starts = rng.integers(0, n, size=(draws, k))
    idx = (starts[:, :, None] + np.arange(block)[None, None, :]).reshape(draws, -1)[:, :n] % n
    tot = np.prod(1.0 + r[idx], axis=1) - 1.0
    return float(np.percentile(tot, 5)), float(np.percentile(tot, 95))


def psr_dsr(r: np.ndarray) -> Dict[str, float]:
    from apex.fund.benchmark_certifier import compute_psr_dsr
    vals = [float(v) for v in np.asarray(r, float)]
    if len(vals) < 2:
        return {"psr": float("nan"), "dsr": float("nan")}
    out = compute_psr_dsr(vals, n_trials=REGISTRY_TRIALS, firm_sr_sd=FIRM_SR_SD, periods_per_year=365)
    return {"psr": float(out["psr"]), "dsr": float(out["dsr"])}


def book_stats(daily: pd.Series, market: Optional[pd.Series], capital: float = CAPITAL_USD,
               calendar_days: Optional[float] = None) -> Dict[str, float]:
    """Every per-book number in the math spec, from closed daily returns only."""
    r = daily.dropna().astype(float).sort_index()
    n = len(r)
    out: Dict[str, float] = {"n_days": n, "first": str(r.index.min().date()) if n else None, "last": str(r.index.max().date()) if n else None}
    if n == 0:
        return out
    x = r.to_numpy()
    total = float(np.prod(1.0 + x) - 1.0)
    cal = float(calendar_days) if calendar_days else float((r.index.max() - r.index.min()).days + 1)
    cal = max(cal, float(n))
    out.update({"total": total, "net_usd": capital * total, "net_usd_day": capital * total / cal, "calendar_days": cal,
                "worst_day": float(x.min()), "max_dd": max_drawdown(x), "active_days": int((np.abs(x) > 1e-12).sum())})
    if n < 2:
        return out
    m, s = float(x.mean()), float(x.std(ddof=1))
    se = nw_se_mean(x)
    t = m / se if se > 0 else float("nan")
    out.update({"mean_bp": m * 1e4, "sd_bp": s * 1e4, "sharpe": m / s * math.sqrt(365) if s > 0 else float("nan"),
                "t": t, "p": p_two_sided(t, n - 1)})
    if n >= MIN_DAYS_STATS:
        lo, hi = block_bootstrap_total(x)
        out.update({"boot_p05": lo, "boot_p95": hi})
        out.update(psr_dsr(x))
    if market is not None and n >= MIN_DAYS_STATS:
        j = pd.concat([r.rename("r"), market.rename("m")], axis=1, join="inner").dropna()
        if len(j) >= MIN_DAYS_STATS:
            a, b, ta = ols_alpha_beta(j["r"].to_numpy(), j["m"].to_numpy())
            out.update({"alpha_bp": a * 1e4, "beta_btc": b, "t_alpha": ta, "p_alpha": p_two_sided(ta, len(j) - 2),
                        "btc_window": float(np.prod(1.0 + j["m"].to_numpy()) - 1.0), "corr_btc": float(j.corr().iloc[0, 1])})
    return out


def link_clusters(series: Mapping[str, pd.Series], rho: float = LINK_RHO, min_overlap: int = MIN_OVERLAP) -> Tuple[Dict[str, int], Dict[str, str]]:
    """Single-linkage clusters on |rho| >= rho over >= min_overlap common days, and exact duplicates
    (name -> the first name, in sorted order, with the same values on every common day)."""
    names = sorted(series)
    parent = {n: n for n in names}

    def find(a: str) -> str:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    dup: Dict[str, str] = {}
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            j = pd.concat([series[a].rename("a"), series[b].rename("b")], axis=1, join="inner").dropna()
            if len(j) < min_overlap:
                continue
            if b not in dup and np.allclose(j["a"].to_numpy(), j["b"].to_numpy(), rtol=0.0, atol=1e-12):
                dup[b] = dup.get(a, a)
            if j["a"].std() == 0 or j["b"].std() == 0:
                continue
            if abs(float(j.corr().iloc[0, 1])) >= rho:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[max(ra, rb)] = min(ra, rb)
    roots = sorted({find(n) for n in names})
    cid = {r: i + 1 for i, r in enumerate(roots)}
    return {n: cid[find(n)] for n in names}, dup


def holm_clusters(pvals: Mapping[str, float], cluster: Mapping[str, int], alpha: float = ALPHA) -> Dict[str, dict]:
    """Holm step-down across clusters; a cluster's p is min(member p) * size. Returns per book
    {cluster, cluster_size, p_adj (own p * size), threshold, distinguishable}."""
    members: Dict[int, List[str]] = {}
    for b, c in cluster.items():
        members.setdefault(c, []).append(b)
    cp = {}
    for c, bs in members.items():
        ps = [pvals[b] for b in bs if b in pvals and np.isfinite(pvals[b])]
        if ps:
            cp[c] = min(1.0, min(ps) * len(bs))
    order = sorted(cp, key=lambda c: (cp[c], c))
    k = len(order)
    thr, alive = {}, True
    for rank, c in enumerate(order):
        th = alpha / (k - rank)
        thr[c] = th
        if alive and cp[c] > th:
            alive = False
        thr[c] = th if alive else -1.0           # a cluster at or after the first failure is not rejected
    out = {}
    for b, c in cluster.items():
        size = len(members[c])
        p = pvals.get(b, float("nan"))
        padj = min(1.0, p * size) if np.isfinite(p) else float("nan")
        th = thr.get(c, -1.0)
        out[b] = {"cluster": c, "cluster_size": size, "p_adj": padj, "threshold": th, "distinguishable": bool(np.isfinite(padj) and th > 0 and padj <= th)}
    return out


def capacity(fills: Sequence[dict], adv: Mapping[str, pd.Series], vol: Mapping[str, pd.Series], days: float,
             r_ann: Optional[float] = None) -> Dict[str, float]:
    """The capacity numbers of the math spec from per-fill records {day, coin, notional, equity}. Coins without ADV or vol
    to the fill's day are counted and left out."""
    u, w, sig, skipped = [], [], [], 0
    for f in fills:
        c, d = f["coin"], pd.Timestamp(f["day"]).normalize() - pd.Timedelta(days=1)    # inputs known before the fill's day
        a, s = adv.get(c), vol.get(c)
        av = float(a[:d].iloc[-1]) if a is not None and len(a[:d]) else float("nan")
        sv = float(s[:d].iloc[-1]) if s is not None and len(s[:d]) else float("nan")
        q, e = abs(float(f["notional"])), float(f["equity"])
        if not (np.isfinite(av) and av > 0 and np.isfinite(sv) and e > 0 and q > 0):
            skipped += 1
            continue
        u.append(q / (e * av))
        w.append(q / e)
        sig.append(sv)
    out: Dict[str, float] = {"fills_used": len(u), "fills_skipped": skipped}
    if not u or days <= 0:
        return out
    u_a, w_a, s_a = np.array(u), np.array(w), np.array(sig)
    p90 = float(np.percentile(u_a, 90))
    K = (365.0 / days) * float(np.sum(w_a * IMPACT_Y * s_a * np.sqrt(u_a)))
    out.update({"turnover_ann": float(w_a.sum() * 365.0 / days), "u_p90": p90,
                "aum_participation": PARTICIPATION / p90 if p90 > 0 else float("inf"), "impact_k": K,
                "impact_drag_at": {str(int(a)): K * math.sqrt(a) for a in AUM_TIERS}})
    if r_ann is not None and np.isfinite(r_ann) and r_ann > 0 and K > 0:
        out["aum_half_forward_edge"] = (0.5 * r_ann / K) ** 2
    return out


def kill_flags(st: Mapping[str, float], dup_of: Optional[str], last_day: Optional[pd.Timestamp], as_of: pd.Timestamp) -> List[str]:
    out = []
    if dup_of:
        out.append(f"DUPLICATE of {dup_of}")
    if last_day is not None and (as_of - (last_day + pd.Timedelta(days=1))).days >= STALL_DAYS:
        out.append(f"STALLED since {last_day.date()}")
    if st.get("n_days", 0) >= 20 and st.get("total", 0.0) < 0 and st.get("t_alpha", 0.0) < 0:
        out.append("LOSING")
    return out


def closed(s: pd.Series, as_of: pd.Timestamp) -> pd.Series:
    """Only days d with d + 1 day <= as_of (closed), indexed by normalised naive UTC day."""
    if s is None or not len(s):
        return pd.Series(dtype=float)
    s = s.copy()
    idx = pd.to_datetime(s.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    s.index = idx.normalize()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s[s.index + pd.Timedelta(days=1) <= as_of].astype(float)


def equity_to_daily(eq: pd.Series) -> pd.Series:
    """Each UTC day's return from the last equity of the day before (the ledger's own rule, ledger_verify.daily)."""
    eq = eq.dropna().sort_index()
    if len(eq) < 2:
        return pd.Series(dtype=float)
    last = eq.groupby(eq.index.normalize()).last()
    prev = pd.concat([pd.Series([eq.iloc[0]], index=[last.index[0] - pd.Timedelta(days=1)]), last])
    return (last / prev.shift(1).reindex(last.index) - 1.0).dropna()


# ------------------------------------------------------------------------------------------------ market and capacity inputs (read-only I/O)
def load_market(root: Path) -> Optional[pd.Series]:
    f = root / "data/live_hl/BTC_1h.parquet"
    if not f.exists():
        return None
    c = pd.read_parquet(f)["close"].astype(float)
    c.index = pd.to_datetime(c.index)
    d = c[c.index.hour == 23]
    d.index = d.index.normalize()
    return d.pct_change().dropna()


def load_adv_vol(root: Path) -> Tuple[Dict[str, pd.Series], Dict[str, pd.Series]]:
    """30-day mean daily $ volume and 30-day sd of daily log returns per HL perp, from data/hl/live/d1 (v * c)."""
    adv, vol = {}, {}
    folder = root / "data/hl/live/d1"
    if not folder.exists():
        return adv, vol
    for f in sorted(folder.glob("*.parquet")):
        try:
            d = pd.read_parquet(f)
        except Exception:
            continue
        if not {"c", "v"} <= set(d.columns) or len(d) < 10:
            continue
        d.index = pd.to_datetime(d.index).normalize()
        c = d["c"].astype(float)
        adv[f.stem] = (d["v"].astype(float) * c).rolling(30, min_periods=10).mean()
        vol[f.stem] = np.log(c).diff().rolling(30, min_periods=10).std()
    return adv, vol


# ------------------------------------------------------------------------------------------------ loaders (read-only)
def family_of(name: str) -> str:
    n = name.lower()
    rules = (("pilot", "pilot"), ("hl_core", "carry_core"), ("core_turbo", "carry_core"), ("pm_core", "carry_core"),
             ("carry_glide", "carry"), ("carry", "carry"), ("floor", "hedged_carry"), ("hype_carry", "hedged_carry"),
             ("rotation_calm", "hedged_carry"), ("full_stack", "carry_stack"), ("stack_guard", "carry_stack"),
             ("combo", "carry_stack"), ("multi_fade", "fade"), ("multi_", "carry_stack"), ("weekend", "fade"),
             ("night_fade", "fade"), ("premium_fade", "fade"), ("fade", "fade"), ("overnight", "session"),
             ("unlock", "unlocks"), ("xyz", "xyz"), ("dex_gap", "xyz"), ("twin", "twin_statarb"),
             ("lever", "twin_statarb"), ("xa_pairs", "pairs"), ("xs_ml", "ml"), ("bayes", "trend"), ("trend", "trend"),
             ("chassis", "trend"), ("superatr", "trend"), ("ma50", "trend"), ("lab_", "lab_rules"), ("macro", "macro"),
             ("stack", "carry_stack"), ("paper", "carry_core"), ("whale", "flow_desk"), ("kronos", "model_desk"),
             ("learner", "model_desk"), ("gbm", "model_desk"), ("twap", "flow_desk"), ("informed", "flow_desk"),
             ("desk_blend", "flow_desk"))
    for key, fam in rules:
        if key in n:
            return fam
    return "other"


def load_ledger_books(root: Path, as_of: pd.Timestamp) -> Tuple[List[Book], Optional[Book], dict]:
    """T2 books from the hash-chained ledger, recomputed by ledger_verify.replay (pin=False: nothing is written), and the T1
    testnet account from its fills lines. Returns (books, testnet_book, ledger_meta)."""
    folder = root / "state/ledger"
    if not (folder / "ledger.jsonl").exists():
        return [], None, {"present": False}
    from apex.fund import ledger_verify as lv
    rep = lv.replay(folder, pin=False)
    meta = {"present": True, "lines": len(rep["entries"]), "problems": len(rep["problems"]),
            "head": rep["hashes"][-1] if rep["hashes"] else None, "last": rep["entries"][-1]["t"] if rep["entries"] else None}
    books = []
    for b, path in rep["paths"].items():
        pts = [(t, eq, st) for t, eq, st in path if pd.Timestamp(t).tz_localize(None) < as_of] if path else []
        if len(pts) < 2:
            continue
        eq = pd.Series([p[1] for p in pts], index=pd.to_datetime([p[0] for p in pts]).tz_localize(None))
        daily = closed(equity_to_daily(eq), as_of)
        parts = {"price": 0.0, "funding": 0.0, "cost": 0.0, "borrow": 0.0}
        fills = []
        for t, e_after, st in pts:
            if st is None:
                continue
            for k in parts:
                parts[k] += float(st[k])
            e_before = float(e_after) + float(st["cost"])
            for f in st["fills"]:
                fills.append({"day": t[:10], "coin": f["coin"].replace(lv.SPOT_PREFIX, ""), "notional": abs(float(f["qty"]) * float(f["px"])),
                              "equity": e_before, "spot": f["coin"].startswith(lv.SPOT_PREFIX)})
        parts = {k: round(v, 2) for k, v in parts.items()}
        reg_eq = float(rep["registry"].get("equity", CAPITAL_USD))
        books.append(Book(name=f"ledger:{b}", family=family_of(b), tier=T2, source="state/ledger/ledger.jsonl", own_capital=reg_eq,
                          daily=daily, fills=[f for f in fills if not f["spot"]], parts=parts,
                          notes=[f"registered {rep['registry']['books'][b].get('registered')}"]))
    testnet = _testnet_from_entries(rep["entries"], as_of)
    return books, testnet, meta


def _testnet_from_entries(entries: List[dict], as_of: pd.Timestamp) -> Optional[Book]:
    """Realised dollars per UTC day of the testnet account: closedPnl - fee + funding, as the venue listed them."""
    rows = []
    for e in entries:
        if e.get("kind") != "fills":
            continue
        ta = (e.get("sources") or {}).get("testnet_account")
        if not ta:
            continue
        for f in ta.get("fills", []):
            rows.append((int(f["time"]), float(f.get("closedPnl", 0.0)) - float(f.get("fee", 0.0)), abs(float(f["px"]) * float(f["sz"])), "fill"))
        for f in ta.get("funding", []):
            rows.append((int(f["time"]), float((f.get("delta") or {}).get("usdc", 0.0)), 0.0, "funding"))
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["ms", "usd", "notional", "kind"])
    df["day"] = pd.to_datetime(df["ms"], unit="ms").dt.normalize()
    per_day = df.groupby("day")["usd"].sum()
    per_day = per_day[per_day.index + pd.Timedelta(days=1) <= as_of]
    notional = float(df.loc[df.kind == "fill", "notional"].sum())
    fees = -float(sum(float(f.get("fee", 0.0)) for e in entries if e.get("kind") == "fills"
                      for f in ((e.get("sources") or {}).get("testnet_account") or {}).get("fills", [])))
    b = Book(name="testnet:account", family="carry_stack", tier=T1, source="state/ledger fills lines (testnet account)",
             own_capital=float("nan"), daily=pd.Series(dtype=float),
             parts={"realised_usd": round(float(per_day.sum()), 2), "fees_usd": round(fees, 2),
                    "funding_usd": round(float(df.loc[df.kind == "funding", "usd"].sum()), 2),
                    "traded_notional_usd": round(notional, 2), "fills": int((df.kind == "fill").sum()),
                    "first_day": str(per_day.index.min().date()) if len(per_day) else None,
                    "last_day": str(per_day.index.max().date()) if len(per_day) else None,
                    "fee_bp": round(-fees / notional * 1e4, 3) if notional else None},
             notes=["testnet economics: funding and books differ from mainnet (GROUND_TRUTH 1.1); dollars are not an edge estimate"])
    b.daily_usd = per_day  # type: ignore[attr-defined]
    return b


def load_shadow_books(root: Path, as_of: pd.Timestamp) -> List[Book]:
    books = []
    for store in SHADOW_STORES:
        folder = root / "state" / store
        for f in sorted(folder.glob("*_daily.parquet")):
            try:
                d = pd.read_parquet(f)
            except Exception:
                continue
            if "net" not in d.columns:
                continue
            name = f.name.replace("_daily.parquet", "")
            s = closed(d["net"], as_of)
            if not len(s):
                continue
            bk = Book(name=f"{store.split('/')[-1]}:{name}", family=family_of(name), tier=T4, source=f"state/{store}/{f.name}",
                      own_capital=CAPITAL_USD, daily=s)
            if "span" in d.columns:
                span = closed(d["span"], as_of).reindex(s.index).fillna(1.0)
                if (span > 1).any():
                    bk.irregular = True
                    bk.calendar_days = float(span.sum())
                    bk.notes.append("rows cover several days (`span`)")
            books.append(bk)
    f = root / "state/fund/macro_shadow/daily.parquet"
    if f.exists():
        d = pd.read_parquet(f)
        if "net" in d.columns:
            books.append(Book(name="macro_shadow:macro", family="macro", tier=T4, source="state/fund/macro_shadow/daily.parquet",
                              own_capital=CAPITAL_USD, daily=closed(d["net"], as_of)))
    return books


def load_desk_books(root: Path, as_of: pd.Timestamp) -> List[Book]:
    """state/desk_books/journal.jsonl: one record per book per pass, `net` over the span since that book's last record.
    Records are irregular (a pass can cover several days), so each record is placed on its own day; n counts records."""
    f = root / "state/desk_books/journal.jsonl"
    if not f.exists():
        return []
    rows = []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("scored") and e.get("net") is not None and e.get("day"):
            rows.append((e["book"], pd.Timestamp(e["day"]), float(e["net"])))
    out = []
    df = pd.DataFrame(rows, columns=["book", "day", "net"])
    for b, g in df.groupby("book"):
        s = closed(pd.Series(g["net"].to_numpy(), index=g["day"]), as_of)
        out.append(Book(name=f"desk_books:{b}", family=family_of(b), tier=T4, source="state/desk_books/journal.jsonl",
                        own_capital=CAPITAL_USD, daily=s, irregular=True,
                        calendar_days=float((s.index.max() - s.index.min()).days + 1) if len(s) else None,
                        notes=["one record per decision (spans of 1 to 15 days; tape recorder outage), not one per day"]))
    return out


def load_runner_books(root: Path, as_of: pd.Timestamp) -> List[Book]:
    out = []
    for r in RUNNERS:
        f = root / f"state/hl_core_exec/{r}/journal.jsonl"
        if not f.exists():
            continue
        recs, fills = [], []
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("equity") is None or not e.get("ran") or e.get("venue") != "paper":
                continue
            t = pd.Timestamp(e["ran"])
            if t >= as_of:
                continue
            eq = float(e["equity"])
            recs.append((t, eq))
            for fl in e.get("fills") or []:
                if fl.get("ok") and fl.get("filled_qty") and fl.get("avg_px"):
                    fills.append({"day": str(t.date()), "coin": fl["coin"], "notional": abs(float(fl["filled_qty"]) * float(fl["avg_px"])), "equity": eq})
        if len(recs) < 2:
            continue
        eq = pd.Series([v for _, v in recs], index=[t for t, _ in recs]).sort_index()
        out.append(Book(name=f"runner:{r}", family=family_of(r), tier=T3, source=f"state/hl_core_exec/{r}/journal.jsonl",
                        own_capital=float(eq.iloc[0]), daily=closed(equity_to_daily(eq), as_of), fills=fills))
    return out


def _jsonl(path: Path) -> List[dict]:
    out = []
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def load_paper_books(root: Path, as_of: pd.Timestamp) -> List[Book]:
    """T3 paper books outside the stack runners: crypto_book, paper/carry_book sleeves, paper/live_edge_book, twin_exec."""
    out: List[Book] = []
    rows = [(pd.Timestamp(e["ts"]).tz_convert("UTC").tz_localize(None), float(e["equity"]))
            for e in _jsonl(root / "state/crypto_book/journal.jsonl") if e.get("event") == "cycle" and e.get("equity") is not None]
    rows = [(t, v) for t, v in rows if t < as_of]
    if len(rows) >= 2:
        eq = pd.Series([v for _, v in rows], index=[t for t, _ in rows]).sort_index()
        out.append(Book(name="paper:crypto_book", family="multi_factor", tier=T3, source="state/crypto_book/journal.jsonl",
                        own_capital=float(eq.iloc[0]), daily=closed(equity_to_daily(eq), as_of),
                        notes=["xs_carry + xs_mom + ts_trend sleeves; mid less 6.5 bp, hourly funding"]))
    days: Dict[str, List[Tuple[pd.Timestamp, float]]] = {}
    for e in _jsonl(root / "state/paper/carry_book/ledger.jsonl"):
        if e.get("kind") != "day" or not e.get("t_utc"):
            continue
        t = pd.Timestamp(e["t_utc"]).tz_convert("UTC").tz_localize(None)
        if t >= as_of:
            continue
        for sl, v in (e.get("sleeves") or {}).items():
            if isinstance(v, dict) and v.get("nav_usdc") is not None:
                days.setdefault(sl, []).append((pd.Timestamp(e["day"]), float(v["nav_usdc"])))
    for sl, pts in sorted(days.items()):
        eq = pd.Series([v for _, v in pts], index=[t for t, _ in pts]).sort_index()
        eq = pd.concat([pd.Series([100_000.0], index=[eq.index[0] - pd.Timedelta(days=1)]), eq])
        daily = closed(eq.pct_change().dropna(), as_of)
        out.append(Book(name=f"carry_book:{sl}", family="hedged_carry", tier=T3, source="state/paper/carry_book/ledger.jsonl",
                        own_capital=100_000.0, daily=daily,
                        notes=["spot long + perp short at the touch, fees, funding; internal hash chain (not outside-stamped)"]))
    f = root / "state/paper/live_edge_book/book_state.json"
    if f.exists():
        try:
            st = json.loads(f.read_text(encoding="utf-8"))
            pts = [(pd.Timestamp(p["t"]).tz_convert("UTC").tz_localize(None), float(p["nav_usd"])) for p in st.get("equity_curve", [])]
            pts = [(t, v) for t, v in pts if t < as_of]
            cap = float(st.get("starting_capital_usd", 200_000.0))
            start = pd.Timestamp(st.get("started_utc")).tz_convert("UTC").tz_localize(None) if st.get("started_utc") else None
            if len(pts) >= 2:
                eq = pd.Series([v for _, v in pts], index=[t for t, _ in pts]).sort_index()
                if start is not None:
                    eq = pd.concat([pd.Series([cap], index=[start]), eq[eq.index > start]])
                fam = {x["family"]: round(float(x["net_pnl_usd"]), 2) for x in st.get("by_family", [])}
                out.append(Book(name="paper:live_edge_book", family="multi_desk", tier=T3, source="state/paper/live_edge_book/book_state.json",
                                own_capital=cap, daily=closed(equity_to_daily(eq), as_of),
                                parts={"fees_usd": float(st.get("total_fees_usd", 0) or 0), "accrued_funding_usd": float(st.get("accrued_funding_usd", 0) or 0),
                                       **{f"family:{k}": v for k, v in fam.items()}},
                                notes=["funding ACCRUED from live snapshot rates (capped 200 %/yr), not settled cash flows",
                                       "external-venue legs (Binance/Bybit/OKX, Solana, HyperEVM) cannot be executed by APEX today",
                                       f"restarted {st.get('started_utc')} after the W53 fix"]))
        except (ValueError, KeyError, TypeError):
            pass
    tr = [e for e in _jsonl(root / "state/twin_exec/trades.jsonl") if e.get("closed_at") and e.get("net_usd") is not None]
    if tr:
        g = pd.Series([float(e["net_usd"]) for e in tr], index=pd.to_datetime([int(e["closed_at"]) for e in tr], unit="ms").normalize())
        g = g.groupby(level=0).sum()
        first_open = pd.to_datetime(min(int(e["open"]) for e in tr), unit="ms").normalize()
        idx = pd.date_range(first_open, g.index.max(), freq="D")
        usd = g.reindex(idx).fillna(0.0)
        eq = 10_000.0 + usd.cumsum()
        daily = closed((eq / eq.shift(1).fillna(10_000.0) - 1.0), as_of)
        out.append(Book(name="paper:twin_exec", family="twin_statarb", tier=T3, source="state/twin_exec/trades.jsonl",
                        own_capital=10_000.0, daily=daily, notes=["xyz twin pairs; each pair's net booked on its close day"]))
    return out


def load_labs(root: Path) -> List[dict]:
    out = []
    for name, f in (("tape_lab", root / "state/tape_lab/summary.json"), ("fwd_desk", root / "state/fwd_desk/summary.json")):
        if not f.exists():
            continue
        s = json.loads(f.read_text(encoding="utf-8"))
        cells = s.get("cells") or []
        for c in cells:
            out.append({"lab": name, "source": c.get("source", name), "universe": c.get("universe"), "signal": c.get("signal"),
                        "hold_h": c.get("hold_h"), "days": c.get("days"), "gross_bp_day": c.get("gross_bp_day"), "net_bp_day": c.get("net_bp_day"),
                        "t_net": c.get("t_net"), "turnover_day": c.get("turnover_day"), "t_bar": s.get("t_bar"), "next_look": s.get("next_look")})
    grosses = [x["gross_bp_day"] for x in out if x["gross_bp_day"] is not None and np.isfinite(x["gross_bp_day"])]
    best = max(grosses) if grosses else float("nan")
    for x in out:
        turn = x["turnover_day"]
        x["cost_bp_day"] = turn * LAB_SIDE_BP if turn is not None and np.isfinite(turn) else None
        x["structural_kill"] = bool(x["cost_bp_day"] is not None and np.isfinite(best) and x["cost_bp_day"] > best)
        x["best_gross_any_cell"] = best
    return out


# ------------------------------------------------------------------------------------------------ the census
def build(root: Path, as_of: pd.Timestamp, loaders: Optional[Iterable[Callable]] = None) -> dict:
    """Load every store under root, grade every book, cluster, run Holm, and return the census as plain data."""
    root = Path(root)
    as_of = pd.Timestamp(as_of).tz_localize(None) if pd.Timestamp(as_of).tzinfo else pd.Timestamp(as_of)
    market = load_market(root)
    market_c = closed(market, as_of) if market is not None else None
    ledger_books, testnet, ledger_meta = load_ledger_books(root, as_of)
    books: List[Book] = list(ledger_books)
    books += load_runner_books(root, as_of)
    books += load_shadow_books(root, as_of)
    books += load_desk_books(root, as_of)
    books += load_paper_books(root, as_of)
    adv, vol = load_adv_vol(root)
    rows: Dict[str, dict] = {}
    series: Dict[str, pd.Series] = {}
    for bk in books:
        st = book_stats(bk.daily, market_c, calendar_days=bk.calendar_days)
        if st.get("n_days", 0) == 0:
            continue
        row = {"book": bk.name, "family": bk.family, "tier": bk.tier, "source": bk.source, "costs": COSTS.get(bk.tier, ""),
               "own_capital": bk.own_capital, "own_net_usd": (bk.own_capital * st["total"]) if np.isfinite(bk.own_capital) and "total" in st else None,
               "irregular": bk.irregular, "parts_usd": bk.parts, "notes": list(bk.notes), **st}
        if bk.fills and st.get("n_days", 0) >= 2:
            r_ann = (1.0 + st["total"]) ** (365.0 / st["n_days"]) - 1.0 if st.get("total", -1) > -1 else None
            row["capacity"] = capacity(bk.fills, adv, vol, float(st["n_days"]), r_ann)
        rows[bk.name] = row
        if not bk.irregular and st.get("n_days", 0) >= MIN_DAYS_STATS and st.get("sd_bp", 0) and st["sd_bp"] > 0:
            series[bk.name] = bk.daily
    cluster, dup = link_clusters(series)
    pv = {b: rows[b]["p"] for b in series if np.isfinite(rows[b].get("p", float("nan")))}
    pa = {b: rows[b]["p_alpha"] for b in series if np.isfinite(rows[b].get("p_alpha", float("nan")))}
    h = holm_clusters(pv, cluster)
    ha = holm_clusters(pa, cluster)
    for b, row in rows.items():
        row["cluster"] = cluster.get(b)
        row["duplicate_of"] = dup.get(b)
        row["mean_test"] = h.get(b)
        row["alpha_test"] = ha.get(b)
        last = pd.Timestamp(row["last"]) if row.get("last") else None
        row["kill_flags"] = kill_flags(row, dup.get(b), last, as_of)
        row["verdict"] = verdict(row)
    ranked = sorted(rows.values(), key=lambda r: (-(r.get("net_usd_day") or 0.0), r["book"]))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    labs = load_labs(root)
    tn = None
    if testnet is not None:
        tn = {"book": testnet.name, "tier": T1, "source": testnet.source, "parts_usd": testnet.parts, "notes": testnet.notes,
              "daily_usd": {str(k.date()): round(float(v), 2) for k, v in getattr(testnet, "daily_usd", pd.Series(dtype=float)).items()}}
    clusters_tested = len({c for c in cluster.values()})
    families = family_rollup(ranked)
    return {"schema": SCHEMA, "as_of": str(as_of), "capital_usd": CAPITAL_USD, "registry_trials": REGISTRY_TRIALS, "families": families,
            "execution_mode": EXECUTION_MODE, "ledger": ledger_meta,
            "market": {"btc_window_return": float(np.prod(1 + market_c[market_c.index >= pd.Timestamp("2026-11-05")].to_numpy()) - 1)
                       if market_c is not None and len(market_c) else None,
                       "first": str(market_c.index.min().date()) if market_c is not None and len(market_c) else None,
                       "last": str(market_c.index.max().date()) if market_c is not None and len(market_c) else None},
            "books": ranked, "clusters_tested": clusters_tested, "books_tested": len(series), "testnet": tn, "labs": labs}


def verdict(row: Mapping) -> str:
    mt, at = row.get("mean_test") or {}, row.get("alpha_test") or {}
    if row.get("irregular"):
        return "IRREGULAR_NOT_TESTED"
    if row.get("n_days", 0) < MIN_DAYS_STATS:
        return "TOO_SHORT"
    if mt.get("distinguishable"):
        sign = "PROFIT" if row.get("total", 0) > 0 else "LOSS"
        return f"{sign}_DISTINGUISHABLE" + ("" if at.get("distinguishable") else "_BUT_BETA")
    if at.get("distinguishable"):
        return "ALPHA_DISTINGUISHABLE"
    return "POSITIVE_NOT_DISTINGUISHABLE" if row.get("total", 0) > 0 else ("ZERO" if row.get("total", 0) == 0 else "NEGATIVE_NOT_DISTINGUISHABLE")


# ------------------------------------------------------------------------------------------------ output
def _f(x, fmt="{:.2f}", none="-"):
    try:
        if x is None or (isinstance(x, float) and not np.isfinite(x)):
            return none
        return fmt.format(x)
    except (TypeError, ValueError):
        return none


def _drag(cp: Mapping) -> str:
    d = cp.get("impact_drag_at") or {}
    return " / ".join(_f(d.get(str(int(a))), "{:.1%}") for a in AUM_TIERS)


def family_rollup(books: Sequence[Mapping]) -> List[dict]:
    """One line per family: its representative book is chosen by evidence tier, then record length, then name, never by
    result (picking the best performer of a family would be selection)."""
    fam: Dict[str, List[Mapping]] = {}
    for b in books:
        fam.setdefault(b["family"], []).append(b)
    out = []
    for f, bs in fam.items():
        rep = sorted(bs, key=lambda b: (TIER_ORDER.get(b["tier"], 9), b.get("irregular", False), -b.get("n_days", 0), b["book"]))[0]
        out.append({"family": f, "books": len(bs), "representative": rep["book"], "tier": rep["tier"], "n_days": rep.get("n_days"),
                    "net_usd_day": rep.get("net_usd_day"), "sharpe": rep.get("sharpe"), "t": rep.get("t"), "beta_btc": rep.get("beta_btc"),
                    "alpha_bp": rep.get("alpha_bp"), "t_alpha": rep.get("t_alpha"), "max_dd": rep.get("max_dd"), "verdict": rep.get("verdict"),
                    "positive_books": sum(1 for b in bs if (b.get("total") or 0) > 0)})
    return sorted(out, key=lambda r: (-(r.get("net_usd_day") or 0.0), r["family"]))


def render_markdown(c: dict, top: int = 400) -> str:
    m = c.get("market") or {}
    L = [f"# Profit census as of {c['as_of'][:10]}", "",
         f"Command: `python -m apex.profit_census --root <checkout with state/ and data/> --as-of {c['as_of'][:10]}` (schema `{c['schema']}`, "
         f"read-only, `{c['execution_mode']}`). Every book is put on ${c['capital_usd']:,.0f}. "
         f"BTC over 2026-11-05..{m.get('last')}: {_f(m.get('btc_window_return'), '{:+.1%}')} (one regime: a crash). "
         f"{c['books_tested']} regular books with >= {MIN_DAYS_STATS} days fall in {c['clusters_tested']} clusters (|rho| >= {LINK_RHO}); "
         f"family-wise {ALPHA:.0%} Holm across clusters, Bonferroni inside each. Forward ledger: {c['ledger'].get('lines')} lines, "
         f"{c['ledger'].get('problems')} problems, head `{str(c['ledger'].get('head'))[:16]}`.", "",
         "Tiers: T1 testnet venue fills; T2 hash-chained ledger, fills walked through the recorded L2 book; T3 paper venue on live quotes, "
         "flat costs; T4 daily shadow books, modelled costs; T5 signal-lab cells (no capital, not ranked).", "",
         f"Distinguishable from zero after Holm: {sum(1 for b in c['books'] if (b.get('mean_test') or {}).get('distinguishable'))} books "
         f"(mean), {sum(1 for b in c['books'] if (b.get('alpha_test') or {}).get('distinguishable'))} books (alpha after BTC beta).", "",
         "## By family (representative = strongest evidence tier, then longest record; never the best result)", "",
         "| family | books (positive) | representative | tier | days | $/day | Sharpe | t | beta BTC | alpha bp/d | t alpha | max DD | verdict |",
         "|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    for r in c.get("families", []):
        L.append(f"| {r['family']} | {r['books']} ({r['positive_books']}) | {r['representative']} | {r['tier'][:2]} | {r['n_days']} | "
                 f"{_f(r.get('net_usd_day'), '{:+,.1f}')} | {_f(r.get('sharpe'))} | {_f(r.get('t'))} | {_f(r.get('beta_btc'))} | "
                 f"{_f(r.get('alpha_bp'), '{:+.1f}')} | {_f(r.get('t_alpha'))} | {_f(r.get('max_dd'), '{:.1%}')} | {r.get('verdict')} |")
    L += ["", "## Every book, ranked by net $ per calendar day on $10,000", "",
          "| # | book | tier | days | net $ | $/day | own capital | own net $ | Sharpe | t | beta BTC | alpha bp/d | t alpha | max DD | DSR | verdict | flags |",
          "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|"]
    for r in c["books"][:top]:
        L.append(f"| {r['rank']} | {r['book']} | {r['tier'][:2]} | {r['n_days']} | {_f(r.get('net_usd'), '{:+,.0f}')} | {_f(r.get('net_usd_day'), '{:+,.1f}')} | "
                 f"{_f(r.get('own_capital'), '{:,.0f}')} | {_f(r.get('own_net_usd'), '{:+,.0f}')} | "
                 f"{_f(r.get('sharpe'))} | {_f(r.get('t'))} | {_f(r.get('beta_btc'))} | {_f(r.get('alpha_bp'), '{:+.1f}')} | {_f(r.get('t_alpha'))} | "
                 f"{_f(r.get('max_dd'), '{:.1%}')} | {_f(r.get('dsr'), '{:.3f}')} | {r['verdict']} | {'; '.join(r['kill_flags'])} |")
    led = [b for b in c["books"] if b["tier"] == T2]
    if led:
        L += ["", "## T2 ledger books: where the dollars came from (own capital, $)", "",
              "| book | price | funding | cost | borrow | net | turnover a year | capacity @1% ADV (P90) | impact drag $10k / $100k / $1M / $10M |",
              "|---|---:|---:|---:|---:|---:|---:|---:|---|"]
        for b in led:
            pu, cp = b.get("parts_usd") or {}, b.get("capacity") or {}
            net = pu.get("price", 0) + pu.get("funding", 0) - pu.get("cost", 0) - pu.get("borrow", 0)
            L.append(f"| {b['book']} | {_f(pu.get('price'), '{:+,.0f}')} | {_f(pu.get('funding'), '{:+,.0f}')} | {_f(pu.get('cost'), '{:,.0f}')} | "
                     f"{_f(pu.get('borrow'), '{:,.0f}')} | {_f(net, '{:+,.0f}')} | {_f(cp.get('turnover_ann'), '{:.0f}x')} | "
                     f"{_f(cp.get('aum_participation'), '${:,.0f}')} | {_drag(cp)} |")
    caps = [b for b in c["books"] if b.get("capacity") and b["tier"] != T2]
    if caps:
        L += ["", "## Capacity of the paper runners (fills at the mid, so turnover is real but cost is not)", "",
              "| book | fills used | turnover a year | capacity @1% ADV (P90) | impact drag $10k / $100k / $1M / $10M |", "|---|---:|---:|---:|---|"]
        for b in caps:
            cp = b["capacity"]
            L.append(f"| {b['book']} | {cp.get('fills_used')} | {_f(cp.get('turnover_ann'), '{:.0f}x')} | {_f(cp.get('aum_participation'), '${:,.0f}')} | "
                     f"{_drag(cp)} |")
    tn = c.get("testnet")
    if tn:
        pu = tn["parts_usd"]
        L += ["", "## T1 testnet account (real order path, testnet economics)", "",
              f"{pu.get('fills')} fills from {pu.get('first_day')} to {pu.get('last_day')}: realised ${pu.get('realised_usd'):+,.2f} "
              f"(fees ${pu.get('fees_usd'):,.2f}, funding ${pu.get('funding_usd'):+,.2f}) on ${pu.get('traded_notional_usd'):,.0f} traded, "
              f"{pu.get('fee_bp')} bp fee a fill. " + " ".join(tn.get("notes", []))]
    labs = c.get("labs") or []
    if labs:
        best = sorted(labs, key=lambda x: -(x.get("t_net") if x.get("t_net") is not None and np.isfinite(x.get("t_net")) else -99))[:5]
        L += ["", "## T5 signal labs (not books)", "",
              f"{len(labs)} cells; bar t >= {labs[0].get('t_bar')} at the 28/56/112/182-day looks (next look at day {labs[0].get('next_look')}); "
              f"{sum(1 for x in labs if x.get('t_net') is not None and np.isfinite(x['t_net']) and x['t_net'] >= (x.get('t_bar') or 3.9))} at the bar; "
              f"{sum(1 for x in labs if x['structural_kill'])} cells whose cost alone (turnover x {LAB_SIDE_BP:.0f} bp) is above the best gross edge "
              f"any cell has shown ({_f(labs[0].get('best_gross_any_cell'), '{:.1f}')} bp a day).", "",
              "| lab | source | universe | signal | hold h | days | gross bp/d | net bp/d | t net | turnover/d |", "|---|---|---|---|---:|---:|---:|---:|---:|---:|"]
        for x in best:
            L.append(f"| {x['lab']} | {x['source']} | {x['universe']} | {x['signal']} | {x['hold_h']} | {x['days']} | {_f(x['gross_bp_day'], '{:.1f}')} | "
                     f"{_f(x['net_bp_day'], '{:.1f}')} | {_f(x['t_net'])} | {_f(x['turnover_day'], '{:.2f}')} |")
    return "\n".join(L) + "\n"


def _json_default(o):
    if isinstance(o, (np.floating,)):
        return float(o) if np.isfinite(o) else None
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (pd.Timestamp, dt.date)):
        return str(o)
    if isinstance(o, float) and not math.isfinite(o):
        return None
    raise TypeError(type(o))


def _clean(o):
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    if isinstance(o, float) and not math.isfinite(o):
        return None
    if isinstance(o, np.floating):
        return float(o) if np.isfinite(o) else None
    return o


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--root", default=".", help="checkout holding state/ and data/ (read only)")
    p.add_argument("--as-of", default=None, help="UTC date; days closing after it are not read (default: today 00:00 UTC)")
    p.add_argument("--json", default=None)
    p.add_argument("--md", default=None)
    a = p.parse_args(argv)
    as_of = pd.Timestamp(a.as_of) if a.as_of else pd.Timestamp(dt.datetime.now(dt.timezone.utc).date())
    c = build(Path(a.root), as_of)
    if a.json:
        Path(a.json).write_text(json.dumps(_clean(c), indent=1, default=_json_default, allow_nan=False), encoding="utf-8")
    md = render_markdown(c)
    if a.md:
        Path(a.md).write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

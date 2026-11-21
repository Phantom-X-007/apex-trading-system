"""Cluster `fade_residual`: the weekend fade on each builder market's move net of what BTC did over the same hours, judged on forward weekends.
Registration: docs/pending/fade_residual.md, written 2026-11-21 before any run (audit draft idea 8, docs/pending/audit_fade_residual.md).

python -m apex.fade_residual run                  build check on the seen dates (returns only) and the forward counts
python -m apex.fade_residual run --open-holdout   the forward verdict, once, refused before 26 counted weekends (15 traded)
Each run writes reports/fade_residual_<UTC time>.json; the opening is recorded in reports/fade_residual_holdout_opened.txt first.

Why. weekend_fade sells each `xyz` market's whole move from Saturday 00:00 to Sunday 20:00 UTC while its home market is shut. Part of that
move is the weekend's common risk appetite, which crypto, open all weekend, also shows; that part may be real news that the reopen keeps
(if crypto fell all weekend, US futures often open lower too). The part the reopen reverses is plausibly the residual: the builder book's own
drift. `bn_fade` (112) and cluster 113 compared the fade with Binance's weekend prices of the same underlyings; neither split a market's move
into a crypto-explained part and a residual. The fade's stale variant changes the time the move is read, not the signal.

The rule (fixed now). For each market c and weekend:
  beta_c   OLS slope of c's 4-hour log returns on BTC's over the bars stamped in (ref - 60 days, ref], each return known at its bar's close, so
           the last is the bar closing at the reference price (Saturday 00:00). Only bars where both have a return; at least MIN_PAIRS of them,
           else beta_c = 0 (the market's own move, as the plain fade; the count of such legs is reported). Clipped to [-1, 2].
  move_c   ln(C_c(info) / C_c(ref)) - beta_c * ln(BTC(info) / BTC(ref)), at weekend_fade's own ref and info.
  then     hl_xyz.fade_event unchanged, with move_c as its signal: the 1 % threshold on |move_c|, inverse volatility, costs, funding,
           delist_exit as the forward records. The legs are builder markets only; no BTC is traded (hedging with an index is fade_index_hedged).
BTC is Hyperliquid's own BTC perp, from the crypto book's hourly cache (data/live_hl/BTC_1h.parquet, closed bars only, about 200 days kept):
the price at a 4-hour stamp's close is the close of the hourly bar three hours after the stamp. A weekend without BTC at ref and info is left
out of every book here, the plain fade included, so all books count the same weekends.
Comparator: the plain weekend fade on the same weekends. Control: a random side per leg through this book, DRAWS draws, seed SEED.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

from . import fade_forward as ff

NAME = "fade_residual"
SEED = 20261126
BTC_FILE = Path("data/live_hl/BTC_1h.parquet")
OPENED = ff.REPORTS / "fade_residual_holdout_opened.txt"
BETA_DAYS = 60
MIN_PAIRS = 120                       # a third of the 360 four-hour returns in 60 days
BETA_CLIP = (-1.0, 2.0)


# ------------------------------------------------------------------------------------------------ BTC on the builder clock
def btc_4h(hourly: pd.DataFrame) -> pd.Series:
    """BTC's close at each 4-hour stamp's close: the hourly bar labelled stamp + 3 h closes at stamp + 4 h. Indexed by the 4-hour stamp."""
    c = hourly["close"].astype(float)
    c = c[~c.index.duplicated(keep="last")].sort_index()
    c = c[c.index.hour % 4 == 3]
    c.index = c.index - pd.Timedelta(hours=3)
    return c


def betas(C: pd.DataFrame, B: pd.Series, ref: pd.Timestamp) -> pd.DataFrame:
    """Per market: beta to BTC from 4-hour log returns over (ref - BETA_DAYS, ref], known by the reference close; n pairs; fallback flag."""
    grid = pd.date_range(ref - pd.Timedelta(days=BETA_DAYS), ref, freq="4h")
    rc = np.log(C.reindex(grid)).diff().iloc[1:]
    rb = np.log(B.reindex(grid)).diff().iloc[1:]
    ok = rc.notna() & rb.notna().to_numpy()[:, None]
    xs, ys = rc.where(ok), pd.DataFrame(np.repeat(rb.to_numpy()[:, None], rc.shape[1], axis=1), index=rc.index, columns=rc.columns).where(ok)
    n = ok.sum()
    xd, yd = xs - xs.mean(), ys - ys.mean()
    var = (yd ** 2).sum() / (n - 1).where(n > 1)
    b = ((xd * yd).sum() / (n - 1).where(n > 1)) / var.where(var > 0)
    fb = (n < MIN_PAIRS) | b.isna()
    return pd.DataFrame({"beta": b.clip(*BETA_CLIP).where(~fb, 0.0).astype(float), "n": n.astype(int), "fallback": fb.astype(bool)})


def cached_betas(d: Dict[str, object], C: pd.DataFrame, ref: pd.Timestamp) -> pd.DataFrame:
    """betas() once per reference time in a run (the stale and cost variants and the control draws share them)."""
    cache = d.setdefault("_betas", {})
    if ref not in cache:
        cache[ref] = betas(C, d["BTC4"], ref)
    return cache[ref]


def residual_move(C: pd.DataFrame, B: pd.Series, ref: pd.Timestamp, info: pd.Timestamp, zero_beta: bool = False,
                  beta: Optional[pd.DataFrame] = None) -> Optional[pd.Series]:
    """move_c = ln(C(info)/C(ref)) - beta_c ln(BTC(info)/BTC(ref)); None without BTC at both stamps."""
    if ref not in B.index or info not in B.index or not (B[ref] > 0 and B[info] > 0):
        return None
    raw = np.log(C.loc[info] / C.loc[ref])
    if zero_beta:
        return raw
    bt = (betas(C, B, ref) if beta is None else beta)["beta"].reindex(C.columns).fillna(0.0)
    return raw - bt * float(np.log(B[info] / B[ref]))


def has_btc(d: Dict[str, object], s: pd.Timestamp, stale_info: bool = False) -> bool:
    st = ff.stamps(s, stale_info)
    B = d["BTC4"]
    return st["ref"] in B.index and st["info"] in B.index


# ------------------------------------------------------------------------------------------------ the books
def residual_fn(zero_beta: bool = False) -> ff.WeekendFn:
    def fn(d, s, prep, stale_info: bool = False, **kw):
        if not has_btc(d, s, stale_info):
            return None
        st = ff.stamps(s, stale_info)
        C = ff.builder(d)
        mv = residual_move(C, d["BTC4"], st["ref"], st["info"], zero_beta, None if zero_beta else cached_betas(d, C, st["ref"]))
        got = ff.weekend(d, s, prep, stale_info=stale_info, delist_exit=True, move=mv, **kw)
        return None if got is None else got[:2]
    return fn


def plain_fn(d, s, prep, stale_info: bool = False, **kw):
    if not has_btc(d, s, stale_info):
        return None
    got = ff.weekend(d, s, prep, stale_info=stale_info, delist_exit=True, **kw)
    return None if got is None else got[:2]


def same_weekends(d: Dict[str, object], start: pd.Timestamp, end: Optional[pd.Timestamp], fn: ff.WeekendFn, **kw) -> Dict[str, object]:
    """run_book on the weekends that have BTC at both stamps only (others are not counted in any book here)."""
    b = ff.run_book(d, fn, start, end, **kw)
    keep = [m for m in b["weekly"].index if has_btc(d, m - pd.Timedelta(days=1), kw.get("stale_info", False))]
    return {"weekly": b["weekly"].reindex(keep), "traded": b["traded"].reindex(keep), "trades": b["trades"]}


def books(d: Dict[str, object], start: pd.Timestamp, end: Optional[pd.Timestamp] = None, draws: int = ff.DRAWS) -> dict:
    fn = residual_fn()
    base = same_weekends(d, start, end, fn)
    plain = same_weekends(d, start, end, plain_fn)
    rng = np.random.default_rng(SEED)
    ctrl = [ff.score(same_weekends(d, start, end, fn, rng=rng)["weekly"])["sharpe"] for _ in range(draws)]
    c = np.array(ctrl, float)
    return {"residual": ff.score(base["weekly"], base["traded"]), "plain": ff.score(plain["weekly"], plain["traded"]),
            "stale": ff.score(same_weekends(d, start, end, fn, stale_info=True)["weekly"]),
            "double_cost": ff.score(same_weekends(d, start, end, fn, cost_mult=2.0)["weekly"]),
            "standard_fee": ff.score(same_weekends(d, start, end, fn, standard_fee=True)["weekly"]),
            "control": {"draws": draws, "seed": SEED, "mean": round(float(c.mean()), 3) if draws else None,
                        "sd": round(float(c.std()), 3) if draws else None,
                        f"p{ff.CONTROL_PCT}": round(float(np.percentile(c, ff.CONTROL_PCT)), 3) if draws else None},
            "residual_less_plain_bp_a_weekend": round(float((base["weekly"] - plain["weekly"]).mean()) * 1e4, 3) if len(base["weekly"]) else 0.0,
            "beta_coverage": coverage(d, start, end)}


def coverage(d: Dict[str, object], start: pd.Timestamp, end: Optional[pd.Timestamp] = None) -> dict:
    """How many markets had a real beta at each counted weekend's reference: no return is read."""
    C, B, prep = ff.builder(d), d["BTC4"], ff.prepare(d)
    n_mk = n_fb = 0
    med = []
    for s in ff.sundays(d, start, end):
        if not ff.complete(d, s, prep) or not has_btc(d, s):
            continue
        bt = cached_betas(d, C, ff.stamps(s)["ref"])
        n_mk += len(bt)
        n_fb += int(bt["fallback"].sum())
        med.extend(bt.loc[~bt["fallback"], "beta"].tolist())
    return {"market_weekends": n_mk, "fallback_share": round(n_fb / n_mk, 3) if n_mk else None,
            "median_beta": round(float(np.median(med)), 3) if med else None}


def verdict(m: dict) -> dict:
    r = m["residual"]
    p = f"p{ff.CONTROL_PCT}"
    cond = {"sharpe_above_0.5": r["sharpe"] > ff.HOLD_SHARPE, "above_plain_fade": r["sharpe"] > m["plain"]["sharpe"],
            "stale_above_0": m["stale"]["sharpe"] > 0, "double_cost_above_0": m["double_cost"]["sharpe"] > 0,
            f"above_control_{p}": m["control"][p] is not None and r["sharpe"] > m["control"][p],
            "max_dd_within_15pct": r["max_dd"] <= ff.FADE_DD_LIMIT, f"traded_at_least_{ff.MIN_TRADED}": r["traded"] >= ff.MIN_TRADED}
    return {"conditions": cond, "pass": bool(all(cond.values())), "dsr": r["dsr"], "dsr_trials": r["trials"]}


def build_check(d: Dict[str, object]) -> dict:
    """Two checks on the seen dates, returns only: this loop equals weekend_fade, and with every beta set to 0 the residual book equals
    the plain fade on the weekends that have BTC (so the only difference the rule makes is the beta term)."""
    a, b = (pd.Timestamp(t) for t in ff.SEEN)
    loop = ff.build_check(d)
    z = same_weekends(d, a, b, residual_fn(zero_beta=True))["weekly"]
    p = same_weekends(d, a, b, plain_fn)["weekly"]
    zero = ff.same_returns(z, p)
    return {"loop_equals_weekend_fade": loop, "zero_beta_equals_plain": zero, "btc_weekends_seen": int(len(p)),
            "pass": bool(loop["pass"] and (zero["pass"] or zero["weekends"] == 0))}


# ------------------------------------------------------------------------------------------------ the run
def load_inputs(btc_file: Path = BTC_FILE) -> Dict[str, object]:
    from .hl_xyz import load
    d = load()
    d["BTC4"] = btc_4h(pd.read_parquet(btc_file)) if Path(btc_file).exists() else pd.Series(dtype=float)
    return d


def run(open_holdout: bool = False, load: Callable[[], Dict[str, object]] = load_inputs, reports: Path = ff.REPORTS, opened: Path = OPENED,
        now: Optional[pd.Timestamp] = None, draws: int = ff.DRAWS) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    d = load()
    rep: dict = {"name": NAME, "registration": "docs/pending/fade_residual.md", "ran": now.isoformat(timespec="seconds"),
                 "forward_from": str(ff.FORWARD_FROM.date()),
                 "btc_bars": {"first": str(d["BTC4"].index[0]) if len(d["BTC4"]) else None, "last": str(d["BTC4"].index[-1]) if len(d["BTC4"]) else None}}
    rep["build_check"] = bc = build_check(d)
    print(f"{NAME} build check (returns only, seen dates {ff.SEEN[0]}..{ff.SEEN[1]}): {json.dumps(bc)}", flush=True)
    fwd = same_weekends(d, ff.FORWARD_FROM, None, residual_fn())
    rep["forward_counts"] = rd = ff.ready(ff.counts(fwd))
    print(f"{NAME} forward weekends since {ff.FORWARD_FROM.date()} (counts only): {json.dumps(rd)}", flush=True)
    rep["holdout_status"] = "locked"
    if open_holdout:
        why = ff.open_guard(NAME, rd, bc["pass"], opened)
        if why:
            rep["holdout_status"] = why
            print(f"{NAME}: {why}", flush=True)
        else:
            ff.note_opened(NAME, opened, now)
            m = books(d, ff.FORWARD_FROM, draws=draws)
            v = verdict(m)
            rep["forward"], rep["verdict"] = m, v
            rep["holdout_status"] = "opened"
            for k in ("residual", "plain", "stale", "double_cost", "standard_fee"):
                print(f"  {k:12s} {ff.fmt(m[k])}", flush=True)
            print(f"  control: {json.dumps(m['control'])}; beta coverage {json.dumps(m['beta_coverage'])}", flush=True)
            print(f"{NAME} FORWARD VERDICT: {'PASSES' if v['pass'] else 'FAILS'} {json.dumps(v['conditions'])}; DSR {v['dsr']} at "
                  f"{v['dsr_trials']} trials. A pass earns a paper book beside weekend_fade; any live change is the owner's.", flush=True)
    rep["report"] = str(ff.write_report(NAME, rep, reports, now))
    return rep


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, choices=[NAME],
                    help="open the forward verdict once; the research queue's 'NAME holdout NAME' passes the name after it")
    run(bool(ap.parse_args(argv).open_holdout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

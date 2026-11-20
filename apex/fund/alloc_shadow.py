"""Allocator in shadow mode (APEX 2.0): what the live books' shares would be with the clone guard and an account-level net cap, written to a file.

Nothing here trades, sizes or changes a limit. A tick reads the live books' approved shares and legs, applies two things in this order and writes
state/fund/alloc_shadow.json (and the first tick of each day to state/fund/alloc_shadow_log.json, which the forward score reads):

  a. apex.clone_guard.guard: books whose daily returns correlate 0.90 or more over 60 days count once (the group's gross share is cut to its largest member's);
  b. an account net cap: the books of one account sum each coin's signed weight. If net crypto or net xyz exposure passes stack_exec's
     NET_CRYPTO_CAP / NET_XYZ_CAP, the books pushing the net that way are scaled pro rata until it sits at the cap. Books pulling the other way are left alone.
     stack_exec.net_caps does the same cut to the live stacks' sleeves; this one is across books, and only ever lowers a share.

The share of a book is a multiplier on its legs at unit size (trend and ml targets, the macro legs, bayes_band at weight 1). The fixed share is what
stack_exec uses: 1.0 each and STACK_BAND_WEIGHT for bayes_band. The score compares the shadow-allocated daily series with the fixed-weight one:
return, max drawdown, Sharpe, worst day. Registered as a forward test in docs/pending/alloc_shadow.md.

    python -m apex.fund.alloc_shadow tick      write the file now
    python -m apex.fund.alloc_shadow score     shadow against fixed over the days the log holds
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

import pandas as pd

from .. import clone_guard as cg

STATE = Path("state/fund")
OUT = STATE / "alloc_shadow.json"
LOG = STATE / "alloc_shadow_log.json"
WEEKS_NEEDED = 8                  # the forward test's length (docs/pending/alloc_shadow.md)
RETURN_TOLERANCE = 0.10           # the shadow's return may be this share below the fixed one's
MAX_PASSES = 20                   # the two caps share books, so a cut for one can move the other: repeat until both hold
EPS = 1e-12
BOOKS = ("trend", "ml", "macro", "bayes_band")
RETURN_FILES = {"trend": "hl_shadow/trend_daily.parquet", "ml": "hl_shadow/xs_ml_net_daily.parquet",
                "macro": "macro_shadow/daily.parquet", "bayes_band": "estate/bayes_band_daily.parquet"}      # under state/fund


def fixed_shares() -> Dict[str, float]:
    """The shares stack_max gives its added sleeves now."""
    from ..live import stack_exec as se
    return {"trend": 1.0, "ml": 1.0, "macro": 1.0, "bayes_band": se.STACK_BAND_WEIGHT}


def load_legs(now: pd.Timestamp) -> Tuple[Dict[str, Dict[str, float]], List[str]]:
    """Each live book's legs at unit size, from stack_exec.max_sleeves (bayes_band comes weighted, so it is divided back)."""
    from ..live import stack_exec as se
    per, notes = se.max_sleeves(now)
    legs = {b: dict(v) for b, v in per.items() if b in BOOKS}
    if "bayes_band" in legs:
        legs["bayes_band"] = {c: w / se.STACK_BAND_WEIGHT for c, w in legs["bayes_band"].items()}
    return legs, notes


def load_returns(state: Path = STATE) -> Dict[str, pd.Series]:
    """Each live book's daily net, from the files the shadow books keep. A book with no file is simply absent (the guard leaves it alone)."""
    out = {}
    for book, rel in RETURN_FILES.items():
        p = Path(state) / rel
        if p.exists():
            r = pd.read_parquet(p)["net"].astype(float)
            r.index = pd.to_datetime(r.index)
            out[book] = r
    return out


def _bucket(coin: str, xyz: bool) -> bool:
    return coin.startswith("xyz:") == xyz


def net_cap(legs: Mapping[str, Mapping[str, float]], weights: Mapping[str, float], caps: Tuple[float, float]) -> Tuple[Dict[str, float], List[dict]]:
    """Scale per book so net crypto and net xyz exposure (signed, summed over every book and coin) are each within their cap. Only books whose own
    bucket exposure points the way of the net are cut, each by the same factor, which leaves the net exactly at the cap before the other bucket's cut."""
    scale = {b: 1.0 for b in weights}
    first: Dict[str, dict] = {}
    for _ in range(MAX_PASSES):
        moved = False
        for name, cap, xyz in (("crypto", caps[0], False), ("xyz", caps[1], True)):
            part = {b: weights[b] * scale[b] * sum(w for c, w in legs.get(b, {}).items() if _bucket(c, xyz)) for b in weights}
            net = sum(part.values())
            if abs(net) <= cap + EPS:
                continue
            sign = 1.0 if net > 0 else -1.0
            push = {b: v for b, v in part.items() if v * sign > 0}
            against = sum(abs(v) for v in part.values() if v * sign < 0)
            k = (cap + against) / sum(abs(v) for v in push.values())
            for b in push:
                scale[b] *= k
            first.setdefault(name, {"bucket": name, "cap": cap, "net_before": round(net, 6), "books": sorted(push)})
            moved = True
        if not moved:
            break
    binds = []
    for name, cap, xyz in (("crypto", caps[0], False), ("xyz", caps[1], True)):
        if name in first:
            after = sum(weights[b] * scale[b] * sum(w for c, w in legs.get(b, {}).items() if _bucket(c, xyz)) for b in weights)
            binds.append({**first[name], "net_after": round(after, 6), "holds": abs(after) <= cap + 1e-9,
                          "scale": {b: round(scale[b], 6) for b in first[name]["books"]}})
    return scale, binds


def nets(legs: Mapping[str, Mapping[str, float]], weights: Mapping[str, float]) -> Dict[str, float]:
    return {n: round(sum(weights[b] * sum(w for c, w in legs.get(b, {}).items() if _bucket(c, x)) for b in weights), 6) for n, x in (("crypto", False), ("xyz", True))}


def allocate(shares: Mapping[str, float], legs: Mapping[str, Mapping[str, float]], returns: Mapping[str, pd.Series],
             caps: Optional[Tuple[float, float]] = None) -> dict:
    """The whole decision for one tick, from what is given. Pure: reads and writes nothing."""
    if caps is None:
        from ..live import stack_exec as se
        caps = (se.NET_CRYPTO_CAP, se.NET_XYZ_CAP)
    inp = {b: float(w) for b, w in shares.items()}
    held = {b: returns[b] for b in inp if b in returns}
    groups, short = cg.groups(held)
    guarded, notes = cg.guard(inp, returns)
    k, binds = net_cap(legs, guarded, caps)
    out = {b: guarded[b] * k[b] for b in inp}
    return {"input_weights": inp, "after_guard": guarded, "output_weights": out, "groups": groups, "guard_notes": notes,
            "too_little_history": short, "net_caps": {"crypto": caps[0], "xyz": caps[1]},
            "cap_bound": [b["bucket"] for b in binds], "cap_detail": binds,
            "net_exposure": {"fixed": nets(legs, inp), "shadow": nets(legs, out)},
            "diff_vs_fixed": {b: round(out[b] - inp[b], 6) for b in inp}}


def _write(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def tick(now: Optional[pd.Timestamp] = None, shares: Optional[Mapping[str, float]] = None, legs: Optional[Mapping[str, Mapping[str, float]]] = None,
         returns: Optional[Mapping[str, pd.Series]] = None, state: Path = STATE, caps: Optional[Tuple[float, float]] = None) -> dict:
    """Decide and write state/fund/alloc_shadow.json. The first tick of each UTC day is also kept in the log the score reads. Trades nothing."""
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    state = Path(state)
    notes: List[str] = []
    if legs is None:
        legs, notes = load_legs(now)
    res = allocate(shares if shares is not None else fixed_shares(), legs, load_returns(state) if returns is None else returns, caps)
    res.update(ran=now.isoformat(timespec="seconds"), mode="shadow", trades=False, notes=notes, no_legs=sorted(b for b in res["input_weights"] if not legs.get(b)))
    _write(state / OUT.name, res)
    p = state / LOG.name
    log = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    day = str(now.date())
    if day not in log:
        log[day] = {"in": res["input_weights"], "out": res["output_weights"]}
        _write(p, log)
    return res


# ------------------------------------------------------------------------------------------------ score
def stats(r: pd.Series) -> dict:
    """Return, max drawdown, Sharpe (365 days, as the shadow books' verdicts) and worst day of one daily series."""
    if not len(r):
        return {"days": 0, "total_return": 0.0, "max_dd": 0.0, "sharpe": 0.0, "worst_day": 0.0}
    eq = (1 + r).cumprod()
    sd = r.std(ddof=1)
    return {"days": int(len(r)), "total_return": round(float(eq.iloc[-1] - 1), 5), "max_dd": round(float((1 - eq / eq.cummax().clip(lower=1.0)).max()), 5),
            "sharpe": round(float(r.mean() / sd * math.sqrt(365)), 2) if sd and sd > 0 else 0.0, "worst_day": round(float(r.min()), 5)}


def _series(returns: Mapping[str, pd.Series], w, index: pd.Index) -> pd.Series:
    """The weighted daily return. w is one weight per book, or a date x book frame (a book without a weight that day holds nothing). Missing days count 0."""
    R = pd.DataFrame({b: pd.Series(s, dtype=float) for b, s in returns.items()}).reindex(index).fillna(0.0)
    W = w.reindex(index=index, columns=R.columns).fillna(0.0) if isinstance(w, pd.DataFrame) else pd.DataFrame({b: float(w.get(b, 0.0)) for b in R.columns}, index=index)
    return (R * W).sum(axis=1)


def score(returns: Mapping[str, pd.Series], w_in, w_out, weeks_needed: int = WEEKS_NEEDED) -> dict:
    """Shadow-allocated return series against the fixed-weight one over the days given. w_in and w_out: a weight per book, or date x book frames.
    Bar (docs/pending/alloc_shadow.md): after weeks_needed weeks, a lower max drawdown with return no more than RETURN_TOLERANCE below the fixed one's."""
    days = w_in.index.intersection(w_out.index) if isinstance(w_in, pd.DataFrame) else pd.DatetimeIndex(sorted(set().union(*[s.index for s in returns.values()])))
    fixed, shadow = stats(_series(returns, w_in, days)), stats(_series(returns, w_out, days))
    weeks = len(days) / 7
    bar = shadow["max_dd"] < fixed["max_dd"] and shadow["total_return"] >= fixed["total_return"] - RETURN_TOLERANCE * abs(fixed["total_return"])
    return {"weeks": round(weeks, 1), "weeks_needed": weeks_needed, "fixed": fixed, "shadow": shadow,
            "lower_max_dd": shadow["max_dd"] < fixed["max_dd"], "return_within_10pct": shadow["total_return"] >= fixed["total_return"] - RETURN_TOLERANCE * abs(fixed["total_return"]),
            "result": "NOT YET" if weeks < weeks_needed else ("PASS" if bar else "FAIL")}


def replay(returns: Mapping[str, pd.Series], shares: Mapping[str, float], legs: Mapping[str, Mapping[str, float]], caps: Optional[Tuple[float, float]] = None,
           min_days: int = cg.MIN_OVERLAP) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Weights per day for a history, each day decided from returns before it only. Legs are held as given (the log has no leg history), so this
    tests the guard fully and the net cap at today's legs. Returns (fixed, shadow) frames."""
    idx = pd.DatetimeIndex(sorted(set().union(*[s.index for s in returns.values()])))
    fixed, shadow = {}, {}
    for t in idx[min_days:]:
        a = allocate(shares, legs, {b: s[s.index < t] for b, s in returns.items()}, caps)
        fixed[t], shadow[t] = a["input_weights"], a["output_weights"]
    return pd.DataFrame(fixed).T, pd.DataFrame(shadow).T


def score_log(state: Path = STATE) -> dict:
    """The forward score: the weights each day's first tick logged, applied to that day's returns."""
    p = Path(state) / LOG.name
    log = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if not log:
        return {"weeks": 0.0, "weeks_needed": WEEKS_NEEDED, "result": "NOT YET", "note": "no ticks logged yet"}
    idx = pd.DatetimeIndex(sorted(pd.Timestamp(d) for d in log))
    w_in = pd.DataFrame({pd.Timestamp(d): v["in"] for d, v in log.items()}).T.sort_index()
    w_out = pd.DataFrame({pd.Timestamp(d): v["out"] for d, v in log.items()}).T.sort_index()
    returns = load_returns(Path(state))
    have = [d for d in idx if any(d in s.index for s in returns.values())]
    if not have:
        return {"weeks": 0.0, "weeks_needed": WEEKS_NEEDED, "result": "NOT YET", "note": "no scored days for the logged ticks yet"}
    have = pd.DatetimeIndex(have)
    return score(returns, w_in.loc[have], w_out.loc[have])


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    cmd = argv[0] if argv else ""
    if cmd == "tick":
        r = tick()
        print(json.dumps({k: r[k] for k in ("ran", "output_weights", "groups", "cap_bound", "diff_vs_fixed")}, indent=1))
        return 0
    if cmd == "score":
        print(json.dumps(score_log(), indent=1))
        return 0
    print("usage: python -m apex.fund.alloc_shadow tick|score", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

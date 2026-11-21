"""vol_band_matched: cluster 249's volatility scaler at matched average risk, judged forward on bayes_band's paper record. Rules:
docs/pending/vol_band_matched.md.

python -m apex.vol_band_matched run                  development: 249's six checks on 249's own dates (a precondition that decides nothing)
python -m apex.vol_band_matched run --open-holdout   the forward reading at 26 weeks from registration, once, only if development passed

Why. 249 scaled bayes_band by clip(median_365(var20) / var20, 0.5, 1.5) from the day before. It raised Sharpe in all three periods and halved
the longest drawdown, and failed only on max drawdown, -20.3 % against -19.6 %, because that scaler is not normalised: its mean is above 1, so
the scaled book carried more average risk than the book it was compared with (docs/HL_EDGE.md, autopsy, checked-and-not-changed note 4).
Here the same scaler is divided by its own trailing 365-day mean, known through the day before, so the average exposure is unchanged.

All of 249's dates were read, and this exists because of a 0.7-point miss, so those dates cannot decide it. They are kept as a precondition
(a fail there ends it; a pass there decides nothing), and the verdict is forward: the bayes_band paper book as estate_shadow scores it (the 20
lab coins, Hyperliquid's own 1-hour candles and funding, lengths 30/60/120, fixed slots), from the day after registration, at 26 weeks.

Everything is vol_band's and the paper book's own code: vol_band.scale_series, apply_scale, block_bootstrap_p, full_stats and base_books;
estate_shadow.bayes_band_book, _hl_funding and final_from; bayes_band_audit.components and net (for the book's gross exposure, which the stored
paper record does not keep; the stored record is compared day by day where it exists).

Nothing here sends an order, reads a key or writes anything a book reads. It writes reports/vol_band_matched_<time>.json only.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import bayes_band_audit as ba
from . import strat_lab as sl
from . import vol_band as vb
from .fund import estate_shadow as es

NAME = "vol_band_matched"
MEAN_DAYS = 365                                 # the scaler's own trailing mean it is divided by
FORWARD_START = pd.Timestamp("2026-11-21")      # the first whole day after registration (2026-11-20)
WEEKS = 26
CONTROL_DRAWS = vb.CONTROL_DRAWS
OPENED = Path("reports/vol_band_matched_holdouts_opened.txt")
REPORTS = Path("reports")
PAPER = es.DAILY / "bayes_band_daily.parquet"


# ------------------------------------------------------------------------------------------------ the scaler
def matched_scale(r: pd.Series) -> pd.Series:
    """249's scale s_t (from r through t-1), divided by the mean of s over the 365 days ending t-1 (needs 60 values, as 249's median does).
    Until that mean exists the divisor is 1, so the scale is 249's own there, which is itself 1 through its warm-up."""
    s = vb.scale_series(r)
    m = s.rolling(MEAN_DAYS, min_periods=vb.MED_MIN).mean().shift(1)
    return s / m.where(m > 0).fillna(1.0)


def shifted_controls(r: pd.Series, g: pd.Series, s: pd.Series, draws: int = CONTROL_DRAWS, seed: int = vb.SEED) -> np.ndarray:
    """249's control, unchanged: the same scale series rolled round by a random 30 .. n-30 days (same values, wrong dates), through the same
    apply_scale and its re-sizing cost. Reported, not in the pass, as in 249."""
    n, out = len(s), []
    for k in range(draws if n > 61 else 0):
        rng = np.random.default_rng(seed * 1000 + k)
        sh = int(rng.integers(30, n - 30))
        out.append(sl.sharpe(vb.apply_scale(r, g, pd.Series(np.roll(s.to_numpy(), sh), index=s.index))))
    return np.array(out)


def period(r: pd.Series, g: pd.Series, s: pd.Series, draws: int = CONTROL_DRAWS) -> dict:
    """One period as 249 reported it: unscaled and scaled stats, the paired bootstrap, the scale's spread and the shifted control."""
    R = vb.apply_scale(r, g, s)
    ds = s.diff().abs().fillna((s.iloc[:1] - 1.0).abs())
    c = shifted_controls(r, g, s, draws)
    return {"days": int(len(r)), "unscaled": vb.full_stats(r), "scaled": vb.full_stats(R), "sharpe_diff": round(sl.sharpe(R) - sl.sharpe(r), 3),
            "scale": {"mean": round(float(s.mean()), 3), "min": round(float(s.min()), 3), "max": round(float(s.max()), 3)},
            "extra_turnover_cost_pct_yr": round(float((ds * g.reindex(r.index).fillna(0.0) * vb.SIDE_COST).mean()) * 365 * 100, 3),
            "mean_gross": {"unscaled": round(float(g.reindex(r.index).fillna(0.0).mean()), 4), "scaled": round(float((s * g.reindex(r.index).fillna(0.0)).mean()), 4)},
            "bootstrap": vb.block_bootstrap_p(R, r), "control_shifted_scale_p95": round(float(np.percentile(c, 95)), 3) if len(c) else None}


def four_checks(p: dict) -> Dict[str, bool]:
    """249's checks that are read on one period: Sharpe up, max drawdown smaller, longest drawdown shorter, bootstrap p under 0.1."""
    return {"sharpe_up": p["scaled"]["sharpe"] > p["unscaled"]["sharpe"], "max_dd_smaller": p["scaled"]["max_dd_pct"] > p["unscaled"]["max_dd_pct"],
            "longest_dd_shorter": p["scaled"]["longest_dd_days"] < p["unscaled"]["longest_dd_days"], "bootstrap_p_below_0.1": p["bootstrap"]["p"] < 0.1}


def six_checks(P: Dict[str, dict]) -> Dict[str, bool]:
    """249's six, unchanged: Sharpe up on test, fresh and y2026; on test, max drawdown smaller, longest drawdown shorter, bootstrap p < 0.1."""
    t = four_checks(P["test"])
    return {"sharpe_up_test": t["sharpe_up"], "sharpe_up_fresh": four_checks(P["fresh"])["sharpe_up"], "sharpe_up_y2026": four_checks(P["y2026"])["sharpe_up"],
            "max_dd_smaller_test": t["max_dd_smaller"], "longest_dd_shorter_test": t["longest_dd_shorter"], "bootstrap_p_below_0.1_test": t["bootstrap_p_below_0.1"]}


# ------------------------------------------------------------------------------------------------ development: 249's dates
def dev_parts(books: Dict[str, pd.DataFrame]) -> Dict[str, Tuple[pd.Series, pd.Series, pd.Series]]:
    """(r, g, matched scale) per scored period, as vol_band._scaled_for: y2026's scaler history starts with the build book."""
    out = {}
    for p in ("test", "fresh", "y2026"):
        b = books[p]
        if p != "y2026":
            out[p] = (b["r"], b["g"], matched_scale(b["r"]))
            continue
        hist = pd.concat([books["build"]["r"][books["build"].index < b.index[0]], b["r"]])
        out[p] = (b["r"], b["g"], matched_scale(hist).reindex(b.index))
    return out


def development(books: Optional[Dict[str, pd.DataFrame]] = None, draws: int = CONTROL_DRAWS) -> dict:
    books = books if books is not None else vb.base_books()
    P = {p: period(r, g, s, draws) for p, (r, g, s) in dev_parts(books).items()}
    checks = six_checks(P)
    return {"dates": "249's: test 2020-23, fresh 2020-23, y2026 (all read before)", "periods": P, "checks": checks, "passes": bool(all(checks.values())),
            "reproduce_236": {p: round(sl.sharpe(books[p]["r"]), 3) for p in books}}


# ------------------------------------------------------------------------------------------------ forward: the paper book
def load_live(root: Path = es.HOURS_DIR) -> Tuple[Dict[str, pd.DataFrame], Dict[str, pd.Series]]:
    hrs, fund = {}, {}
    for c in es.LAB_COINS:
        p = Path(root) / f"{c}_1h.parquet"
        if p.exists():
            hrs[c] = pd.read_parquet(p)
            fund[c] = es._hl_funding(c)
    return hrs, fund


def live_books(hrs: Dict[str, pd.DataFrame]) -> Dict[Tuple[str, int], Tuple[pd.DataFrame, pd.Series]]:
    return {(c, n): es.bayes_band_book(raw, n) for c, raw in hrs.items() for n in es.BAYES_BAND_LENGTHS}


def final_day(books: Dict[Tuple[str, int], Tuple[pd.DataFrame, pd.Series]], fund: Dict[str, pd.Series], now: pd.Timestamp) -> pd.Timestamp:
    """The first day that can still change, as the paper record's own rule (estate_shadow.score_bayes_band): dates only, no return read."""
    return min(es.final_from(now, [d.index[-1] for (d, w) in books.values() if len(d)]), es.final_from(now, [f.index[-1] for f in fund.values() if len(f)]))


def live_record(books, fund: Dict[str, pd.Series], final: pd.Timestamp) -> pd.DataFrame:
    """Daily r (net of 4.5 bp a side and Hyperliquid funding) and g (mean gross exposure) of the paper book, fixed slots (20 coins x 3 lengths),
    from its first bar to the day before `final`."""
    first = min(d.index[0] for (d, w) in books.values() if len(d)).floor("D")
    days = pd.date_range(first, final - pd.Timedelta(days=1), freq="D")
    slots = len(es.LAB_COINS) * len(es.BAYES_BAND_LENGTHS)
    tot = None
    for (c, n), (d, w) in books.items():
        if not len(d):
            continue
        x = ba.components(d, w, fund.get(c)).reindex(days, fill_value=0.0)
        tot = x if tot is None else tot + x
    book = (tot / slots) if tot is not None else pd.DataFrame(0.0, index=days, columns=list(ba.COLS))
    return pd.DataFrame({"r": ba.net(book), "g": book["expo"]})


def paper_check(rec: pd.DataFrame, path: Optional[Path] = None) -> Optional[dict]:
    """The rebuilt r against the stored paper record, day by day where both exist."""
    p = Path(path) if path is not None else PAPER
    if not p.exists():
        return None
    s = pd.read_parquet(p).iloc[:, 0]
    both = pd.concat([rec["r"], s], axis=1, keys=["mine", "paper"]).dropna()
    return {"days": int(len(both)), "max_abs_diff": float((both["mine"] - both["paper"]).abs().max()) if len(both) else None}


def forward(rec: pd.DataFrame, start: pd.Timestamp = FORWARD_START, draws: int = CONTROL_DRAWS) -> dict:
    """The forward reading: the scale from the whole paper history (days before start are history only, never scored), scored from start."""
    s = matched_scale(rec["r"])
    keep = rec.index >= start
    p = period(rec["r"][keep], rec["g"][keep], s[keep], draws)
    checks = four_checks(p)
    return {"period": p, "checks": checks, "passes": bool(all(checks.values()))}


def _note_opened(name: str = NAME, path: Optional[Path] = None) -> None:
    path = Path(path) if path is not None else OPENED
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and name in path.read_text(encoding="utf-8").split():
        print(f"note: {name}'s forward reading was opened before, so this repeats the same numbers and is not new evidence", flush=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(name + "\n")


def run(open_holdout: bool = False, dev_fn: Optional[Callable[[], dict]] = None, live_fn: Optional[Callable] = None, now: Optional[pd.Timestamp] = None,
        opened: Optional[Path] = None, paper: Optional[Path] = None, draws: int = CONTROL_DRAWS) -> dict:
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    dev = (dev_fn or development)()
    print(f"{NAME} development on 249's dates (a precondition, decides nothing): " + ", ".join(f"{k} {'yes' if v else 'no'}" for k, v in dev["checks"].items())
          + f". {'passes' if dev['passes'] else 'FAILS: the forward reading stays locked'}", flush=True)
    out: dict = {"study": NAME, "registered": "docs/pending/vol_band_matched.md (2026-11-20, before any run)", "forward_start": str(FORWARD_START.date()),
                 "weeks_needed": WEEKS, "development": dev, "holdout": None}
    if open_holdout and not dev["passes"]:
        out["holdout"] = {"refused": "development did not pass, so the forward reading stays locked"}
        print("the forward reading is opened only after a development pass", flush=True)
    elif open_holdout:
        hrs, fund = (live_fn or load_live)()
        books = live_books(hrs)
        final = final_day(books, fund, now) if books else FORWARD_START
        weeks = max(0.0, (final - FORWARD_START) / pd.Timedelta(weeks=1))
        if weeks < WEEKS:
            out["holdout"] = {"refused": f"{weeks:.1f} of {WEEKS} forward weeks are final; nothing read"}
            print(out["holdout"]["refused"], flush=True)
        else:
            _note_opened(path=opened)
            rec = live_record(books, fund, final)
            f = forward(rec, draws=draws)
            out["holdout"] = {**f, "weeks": round(weeks, 1), "paper_check": paper_check(rec, paper)}
            print(f"{NAME} FORWARD ({weeks:.1f} weeks): " + ", ".join(f"{k} {'yes' if v else 'no'}" for k, v in f["checks"].items())
                  + f". {'PASSES' if f['passes'] else 'fails'}", flush=True)
    out["verdict"] = "PASS" if dev["passes"] and out["holdout"] and out["holdout"].get("passes") else ("PASSES DEVELOPMENT" if dev["passes"] else "FAIL")
    return out


def write_report(out: dict, root: Optional[Path] = None, now: Optional[pd.Timestamp] = None) -> Path:
    root = Path(root) if root is not None else REPORTS
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    root.mkdir(parents=True, exist_ok=True)
    p = root / f"{out['study']}_{now.strftime('%Y%m%dT%H%M%SZ')}.json"
    p.write_text(json.dumps(out, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o)), encoding="utf-8")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--open-holdout", nargs="?", const=NAME, default=None, choices=[NAME],
                    help="the research queue passes its reading name after it: 'vol_band_matched holdout vol_band_matched'")
    a = ap.parse_args(argv)
    out = run(open_holdout=bool(a.open_holdout))
    print(f"report: {write_report(out)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

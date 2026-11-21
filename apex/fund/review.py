"""Review harness for the paper books: one record of where every book stands against the bar it was registered on (APEX 2.0).

For each *_daily.parquet in the books folder (state/fund/hl_shadow by default): weeks run, return, max drawdown, Sharpe, worst day, the bar, and
PASS / FAIL / NOT YET. The bars are not written here. They are read from the constants the books' own verdicts use:
  ledger.REGISTRY            the forward ledger's registered rules (hl_core, full_stack_b)
  xyz_shadow WEEKS, DD_LIMIT, MAX_DD, MIN_SHARPE   the xyz and stack books: a gain, Sharpe above MIN_SHARPE, drawdown under the limit, at WEEKS weeks
  hl_shadow CORE_*, TURBO_*, CASH_HURDLE           the carry books: core, turbo, floor and yield, as verdict_core / verdict_turbo / verdict_floor / verdict_yield
A book whose name matches none of these is listed as NOT YET with no bar, never judged on an invented one. A book that meets its bar
also needs the added bar of apex/forward_bars.py (audit S07) for PASS, as the shadow verdicts do (the forward ledger's own
verdict, ledger_verify, is not gated); until then it is NOT YET.

Like those verdicts, a loss limit (drawdown, worst day) fails a book at any time; the gain and Sharpe tests wait for the registered weeks.
The registered reviews at 4 and 12 weeks therefore show most books as NOT YET (weeks run against weeks needed) with the limits already live.
Read-only: it reads the books' files and writes only reports/review_<date>.md and .json.

    python -m apex.fund.review [--books state/fund/hl_shadow] [--as-of 2026-12-18] [--out reports]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

from .. import clone_guard as cg
from .. import forward_bars
from ..backtest.metrics import sharpe

BOOKS = Path("state/fund/hl_shadow")
OUT = Path("reports")
FLOOR_WORST_DAY = -0.01             # hl_shadow.verdict_floor's own constant, written in its body, not a name
CARRY_T = 2.0                       # hl_shadow.verdict_carry: t >= 2 on weekly returns
CARRY_WEEKS = 52
CORE_BOOKS = frozenset({"hl_core", "multi_10", "pm_core_10", "pm_core_15", "pm_core_20", "pm_core_7", "pm_core_w", "pm_core_c"})     # scored by verdict_core
TURBO_BOOKS = frozenset({"multi_20", "multi_30", "core_turbo_20", "core_turbo_30", "unlock_hl", "unlock_30_hl", "xs_ml_net"})       # verdict_turbo; so is any other pm_core_*
FLOOR_BOOKS, YIELD_BOOKS = frozenset({"floor_carry"}), frozenset({"hype_carry", "rotation_calm"})


def registered_rule(name: str) -> Optional[dict]:
    """The bar a book is judged on, from the existing constants, or None when no registered bar is found for the name."""
    from . import hl_shadow as hs, ledger, xyz_shadow as xs
    spec = ledger.REGISTRY.get("books", {}).get(name)
    if spec:
        r = spec["rule"]
        return {"weeks": r["weeks"], "max_dd": r["max_dd"], "worst_day": r.get("worst_day"), "min_ann": r.get("min_ann"), "min_sharpe": r.get("min_sharpe"),
                "text": r["text"], "source": "apex/fund/ledger.py REGISTRY"}
    if name in xs.WEEKS:
        dd = xs.DD_LIMIT.get(name, xs.MAX_DD)
        return {"weeks": xs.WEEKS[name], "max_dd": dd, "min_sharpe": xs.MIN_SHARPE, "source": "apex/fund/xyz_shadow.py verdict",
                "text": f"{xs.WEEKS[name]} weeks, a gain with Sharpe above {xs.MIN_SHARPE}, drawdown under {dd:.0%}"}
    if name in CORE_BOOKS:
        return {"weeks": 12, "max_dd": hs.CORE_MAX_DD, "worst_day": hs.CORE_WORST_DAY, "min_ann": hs.CASH_HURDLE, "source": "apex/fund/hl_shadow.py verdict_core",
                "text": f"12 weeks, at least {hs.CASH_HURDLE:.0%} a year, drawdown under {hs.CORE_MAX_DD:.0%}, no day under {hs.CORE_WORST_DAY:.0%}"}
    if name in TURBO_BOOKS or name.startswith("pm_core_"):
        return {"weeks": 12, "max_dd": hs.TURBO_MAX_DD, "min_ann": hs.CASH_HURDLE, "source": "apex/fund/hl_shadow.py verdict_turbo",
                "text": f"12 weeks, at least {hs.CASH_HURDLE:.0%} a year, drawdown under {hs.TURBO_MAX_DD:.0%}"}
    if name in FLOOR_BOOKS or name in YIELD_BOOKS:
        yld = name in YIELD_BOOKS
        return {"weeks": 12, "max_dd": 1.0, "worst_day": FLOOR_WORST_DAY, "min_ann": hs.CASH_HURDLE if yld else None,
                "source": "apex/fund/hl_shadow.py verdict_" + ("yield" if yld else "floor"),
                "text": "12 weeks, " + (f"at least {hs.CASH_HURDLE:.0%} a year" if yld else "a gain") + f", no day under {FLOOR_WORST_DAY:.0%}"}
    if name == "carry":
        return {"weeks": CARRY_WEEKS, "max_dd": 1.0, "t_min": CARRY_T, "source": "apex/fund/hl_shadow.py verdict_carry",
                "text": f"{CARRY_WEEKS} weeks, t >= {CARRY_T:g} on weekly returns, mean above zero"}
    return None


def figures(daily: pd.Series) -> dict:
    """Return, max drawdown (as the verdicts compute it), Sharpe on 365 days, worst day, annualised return."""
    if not len(daily):
        return {"days": 0, "return": 0.0, "max_dd": 0.0, "sharpe": 0.0, "worst_day": 0.0, "ann": 0.0}
    eq = (1 + daily).cumprod()
    total = float(eq.iloc[-1] - 1)
    return {"days": int(len(daily)), "return": total, "max_dd": float((1 - eq / eq.cummax().clip(lower=1.0)).max()), "sharpe": sharpe(daily, 365),
            "worst_day": float(daily.min()), "ann": (1 + total) ** (365 / len(daily)) - 1}


def judge(daily: pd.Series, rule: Optional[dict]) -> str:
    """FAIL on a breached limit at any time, NOT YET before the registered weeks (or with no bar), then PASS or FAIL on the gain tests."""
    f = figures(daily)
    if rule is None or not f["days"]:
        return "NOT YET"
    if f["max_dd"] >= rule["max_dd"] or (rule.get("worst_day") is not None and f["worst_day"] < rule["worst_day"]):
        return "FAIL"
    if f["days"] < 7 * rule["weeks"]:
        return "NOT YET"
    ok = f["return"] > 0 and f["ann"] >= (rule.get("min_ann") or -1.0) and f["sharpe"] > (rule.get("min_sharpe") if rule.get("min_sharpe") is not None else -1e9)
    if rule.get("t_min") is not None:
        wk = (1 + daily).resample("W-FRI").prod() - 1
        sd = wk.std(ddof=1)
        ok = ok and len(wk) > 1 and sd > 0 and wk.mean() > 0 and float(wk.mean() / sd * math.sqrt(len(wk))) >= rule["t_min"]
    if ok and rule.get("t_min") is None:                   # the verdicts' added bar (apex/forward_bars.py, audit S07); verdict_carry has none
        ok = forward_bars.gate({"verdict": "CANDIDATE", "weeks": f["days"] // 7}, daily)["verdict"] == "CANDIDATE"
        if not ok:
            return "NOT YET"
    return "PASS" if ok else "FAIL"


def review(books_dir: Path = BOOKS, as_of=None) -> dict:
    """Every book's standing on as_of (a date; days after it are ignored). Reads only."""
    as_of = pd.Timestamp(as_of) if as_of is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    end = as_of.normalize() + pd.Timedelta(days=1)
    rows: List[dict] = []
    for name, daily in sorted(cg._load(Path(books_dir)).items()):
        daily = daily[daily.index < end].dropna()
        rule, f = registered_rule(name), figures(daily)
        rows.append({"book": name, "weeks_run": round(f["days"] / 7, 1), "weeks_needed": rule["weeks"] if rule else None, "return": round(f["return"], 5),
                     "max_dd": round(f["max_dd"], 5), "sharpe": round(f["sharpe"], 2), "worst_day": round(f["worst_day"], 5),
                     "bar": rule["text"] if rule else "no registered bar found in the code", "bar_source": rule["source"] if rule else None,
                     "status": judge(daily, rule)})
    counts: Dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"as_of": str(as_of.date()), "books_dir": str(books_dir), "counts": counts, "books": rows}


def markdown(rec: dict) -> str:
    pct = lambda x: f"{x * 100:.2f} %"
    lines = [f"# Book review, {rec['as_of']}", "", f"Books in `{rec['books_dir']}`: " + ", ".join(f"{n} {k}" for k, n in sorted(rec["counts"].items())) + ".",
             "Bars are read from the constants the books' verdicts use; a loss limit fails a book at any time, the gain tests wait for the registered weeks.", "",
             "| Book | Weeks run / needed | Return | Max DD | Sharpe | Worst day | Bar | Status |", "|---|---|---|---|---|---|---|---|"]
    for r in rec["books"]:
        lines.append(f"| {r['book']} | {r['weeks_run']} / {r['weeks_needed'] if r['weeks_needed'] is not None else '-'} | {pct(r['return'])} | {pct(r['max_dd'])} | "
                     f"{r['sharpe']:.2f} | {pct(r['worst_day'])} | {r['bar']} | {r['status']} |")
    return "\n".join(lines) + "\n"


def write_record(rec: dict, out: Path = OUT) -> Path:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    md = out / f"review_{rec['as_of']}.md"
    md.write_text(markdown(rec), encoding="utf-8")
    md.with_suffix(".json").write_text(json.dumps(rec, indent=1), encoding="utf-8")
    return md


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m apex.fund.review")
    p.add_argument("--books", default=str(BOOKS))
    p.add_argument("--as-of", default=None, help="YYYY-MM-DD, default today (UTC)")
    p.add_argument("--out", default=str(OUT))
    a = p.parse_args(sys.argv[1:] if argv is None else argv)
    rec = review(Path(a.books), a.as_of)
    path = write_record(rec, Path(a.out))
    print(f"{path}: " + ", ".join(f"{n} {k}" for k, n in sorted(rec["counts"].items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

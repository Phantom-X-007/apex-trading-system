"""Point-in-time audit: for each data loader research uses (macro, wallet_book, unlocks, notices, funding), was a value used at time t known at t?

python -m apex.pit_audit            prints one line per loader: OK, RISK or UNKNOWN, with the reason

Two tools, both read-only (nothing is fetched, nothing is written):
  static   reads each loader's source (ast, never imports or runs it) and records facts: does it forward-fill and with what limit, does it look ahead
           (shift of a negative number), does it carry a recorded or published time, does its own docstring admit a revision or a lag. The verdict rules
           are in `verdict_of`: a fill with no limit, a look-ahead, an admitted revision, or a label earlier than the moment the value is known is RISK;
           a recorded time with none of those is OK; a loader whose function is not found, or whose facts say nothing, is UNKNOWN (never a silent OK).
  runtime  `check_frame` takes a frame with `known_at` and `used_at` columns (the caller builds it from a real run) and counts rows used before they were
           known, rows with no known_at, and rows served stale across a gap (a forward fill that hides lateness: same known_at, used_at far later).

The loaders below were found by grep on 2026-11-20, not invented; `LOADERS` names the file and function of each. If one is renamed the audit says
UNKNOWN: "not found", which is the point of reading the source rather than trusting a list.
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

ROOT = Path(__file__).resolve().parent
OK, RISK, UNKNOWN = "OK", "RISK", "UNKNOWN"

TIME_WORDS = re.compile(r"\b(released|published|known_at|recorded|as_of|started|calc_time|settle\w*)\b", re.I)
REVISION_WORDS = re.compile(r"as published today|shown as the later version|changed later|restated|revised|rebuilt today", re.I)


@dataclass(frozen=True)
class Loader:
    area: str
    file: str                  # relative to apex/
    func: str
    stamp: str = ""            # what the value's time label means, in words, where the code does not say it (read from the source by hand)
    stamp_late: bool = False   # the label is EARLIER than the moment the value is known (a day label for a value final at the day's close)
    revised: str = ""          # where the code or its module says a past row can differ from what was known then, read by hand
    note: str = ""


# Found by grep, 2026-11-20. stamp_late: True where the row's label precedes the moment it is final, read from the loader's own docstring and code.
LOADERS: List[Loader] = [
    Loader("macro", "factors.py", "load_panel",
           stamp="a daily close is labelled with its date, final at that day's session close", stamp_late=True,
           note="the crypto columns are sampled onto the ETF dates and the whole panel is forward-filled up to 3 rows"),
    Loader("macro", "fund/macro_shadow.py", "load_live_panel",
           note="cuts rows after `through`, so load_panel's fill cannot serve a lagging ticker's old close as current (lane F, F-8)"),
    Loader("wallet_book", "wallet_book.py", "signals",
           stamp="a snapshot is stored under the hour it started in, and read once it is finished: known_at (started plus read time) is after the hour stamp",
           stamp_late=True),
    Loader("unlocks", "hl_size.py", "load_unlocks",
           revised="apex/data/unlocks.py module docstring: the schedules are as published today, a later change shows as the later version",
           note="reads data/unlocks/<coin>.parquet, the schedule as downloaded last (apex/data/unlocks.py), then fills it forward"),
    Loader("unlocks", "data/unlocks.py", "unlocked_series",
           revised="module docstring: the schedules are as published today, a later change shows as the later version",
           note="sums allocations after forward-filling each to the union of their dates"),
    Loader("notices", "data/notices.py", "events",
           note="`released` is the exact release time; `date` is its UTC day, so the notice is public by that day's close"),
    Loader("funding", "data/funding.py", "hyperliquid_funding",
           note="indexed by each settlement's own time"),
    Loader("funding", "data/funding.py", "binance_funding",
           note="indexed by each settlement's own calc_time"),
    Loader("funding", "data/funding.py", "daily_funding",
           stamp="a UTC day's total is labelled with the day's start and final at its end", stamp_late=True),
    Loader("funding", "hl_edge.py", "binance_funding",
           note="reads a daily parquet that was built elsewhere; its time column is not in this function"),
]


@dataclass
class Facts:
    found: bool = False
    ffill_unbounded: int = 0
    ffill_limited: int = 0
    look_ahead: int = 0        # shift(-n)
    lag: int = 0               # shift(+n)
    time_word: bool = False
    revision_admitted: bool = False


@dataclass
class Report:
    area: str
    loader: str
    verdict: str
    reasons: List[str] = field(default_factory=list)
    facts: Optional[Facts] = None


def _find(tree: ast.AST, name: str) -> Optional[ast.FunctionDef]:
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name:
            return n
    return None


def _shift_amount(call: ast.Call) -> Optional[int]:
    if not call.args:
        return None
    a = call.args[0]
    if isinstance(a, ast.UnaryOp) and isinstance(a.op, ast.USub) and isinstance(a.operand, ast.Constant) and isinstance(a.operand.value, (int, float)):
        return -int(a.operand.value)
    if isinstance(a, ast.Constant) and isinstance(a.value, (int, float)):
        return int(a.value)
    if isinstance(a, ast.UnaryOp) and isinstance(a.op, ast.USub):
        return -1                                      # shift(-days): a variable amount, still a look-ahead
    return None


def facts_of(source: str, func: str) -> Facts:
    """What a function's code does about time, read from its AST. Comments are not code, and are not looked at."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return Facts()
    fn = _find(tree, func)
    if fn is None:
        return Facts()
    f = Facts(found=True)
    doc = ast.get_docstring(fn) or ""
    f.revision_admitted = bool(REVISION_WORDS.search(doc))
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            if n.func.attr in ("ffill", "pad"):
                limited = any(k.arg == "limit" for k in n.keywords) or bool(n.args)
                f.ffill_limited += limited
                f.ffill_unbounded += not limited
            elif n.func.attr == "fillna" and any(k.arg == "method" and isinstance(k.value, ast.Constant) and k.value.value in ("ffill", "pad") for k in n.keywords):
                limited = any(k.arg == "limit" for k in n.keywords)
                f.ffill_limited += limited
                f.ffill_unbounded += not limited
            elif n.func.attr == "shift":
                amt = _shift_amount(n)
                if amt is not None and amt < 0:
                    f.look_ahead += 1
                elif amt is not None and amt > 0:
                    f.lag += 1
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and (TIME_WORDS.search(n.value) or n.value == "time"):
            f.time_word = True                         # a column or key named for when it was recorded
        if isinstance(n, ast.Name) and TIME_WORDS.search(n.id):
            f.time_word = True
        if isinstance(n, ast.keyword) and n.arg and TIME_WORDS.search(n.arg):
            f.time_word = True
        if isinstance(n, ast.Attribute) and TIME_WORDS.search(n.attr):
            f.time_word = True
    return f


def verdict_of(spec: Loader, f: Facts) -> Report:
    """The rules, in one place. RISK wins over OK; OK needs positive evidence of a recorded time; anything else is UNKNOWN."""
    r = Report(spec.area, f"{spec.file}:{spec.func}", UNKNOWN, facts=f)
    if not f.found:
        r.reasons.append("function not found in the file: renamed or moved, so nothing was checked")
        return r
    risks: List[str] = []
    if f.ffill_unbounded:
        risks.append(f"{f.ffill_unbounded} forward fill(s) with no limit: a gap of any length is filled with the last value, hiding how late it is")
    if f.ffill_limited:
        risks.append(f"{f.ffill_limited} forward fill(s) with a limit: a stale value is served as current for up to that many rows, with no known_at beside it")
    if f.look_ahead:
        risks.append("shifts by a negative amount (reads later rows); sound only if those rows were public at the row they are put on")
    if f.revision_admitted or spec.revised:
        risks.append("a past row can differ from what was known then: " + (spec.revised or "its own docstring says the data is as published today or was revised"))
    if spec.stamp_late:
        risks.append(f"time label is earlier than the value is known: {spec.stamp}")
    if risks:
        r.verdict, r.reasons = RISK, risks
    elif f.time_word:
        r.verdict, r.reasons = OK, ["carries a recorded or released time, and no fill, look-ahead or admitted revision"]
    else:
        r.reasons = ["no fill, look-ahead or label problem found, but no recorded time either: whether it was known at t is not shown by the code"]
    if spec.note:
        r.reasons.append(f"note: {spec.note}")
    if r.verdict == OK and f.time_word and f.lag == 0:
        r.reasons.append("no lag is applied in the loader itself; the consumer must act after the recorded time")
    return r


def audit(loaders: List[Loader] = LOADERS, root: Path = ROOT) -> List[Report]:
    out = []
    for spec in loaders:
        p = Path(root) / spec.file
        try:
            src = p.read_text(encoding="utf-8")
        except OSError:
            out.append(Report(spec.area, f"{spec.file}:{spec.func}", UNKNOWN, ["file not found"]))
            continue
        out.append(verdict_of(spec, facts_of(src, spec.func)))
    return out


# ------------------------------------------------------------------------------------------------ runtime
def check_frame(df: pd.DataFrame, max_age: Optional[pd.Timedelta] = None, known_col: str = "known_at", used_col: str = "used_at") -> dict:
    """A frame with one row per use of a value: when it became known, and when it was used. Counts
    look_ahead   rows used before they were known (known_at > used_at), the failure itself
    unknown      rows with no known_at or used_at: not checkable, never counted as fine
    stale        rows used more than max_age after they became known (a forward fill across a gap), when max_age is given
    Verdict: RISK on any look-ahead or stale row, UNKNOWN if some rows are unknown or the frame is empty, else OK."""
    for c in (known_col, used_col):
        if c not in df.columns:
            raise KeyError(f"the frame has no {c} column")
    k = pd.to_datetime(df[known_col], errors="coerce")
    u = pd.to_datetime(df[used_col], errors="coerce")
    if getattr(k.dt, "tz", None) is not None:
        k = k.dt.tz_convert("UTC").dt.tz_localize(None)
    if getattr(u.dt, "tz", None) is not None:
        u = u.dt.tz_convert("UTC").dt.tz_localize(None)
    missing = k.isna() | u.isna()
    ok = ~missing
    ahead = ok & (k > u)
    age = (u - k)[ok & ~ahead]
    stale = (age > max_age) if max_age is not None else pd.Series(False, index=age.index)
    res = {"rows": int(len(df)), "look_ahead": int(ahead.sum()), "unknown": int(missing.sum()), "stale": int(stale.sum()),
           "worst_lead": (k[ahead] - u[ahead]).max() if ahead.any() else pd.Timedelta(0),
           "max_age": age.max() if len(age) else pd.NaT}
    if res["look_ahead"] or res["stale"]:
        res["verdict"] = RISK
    elif res["unknown"] or not res["rows"]:
        res["verdict"] = UNKNOWN
    else:
        res["verdict"] = OK
    return res


def lines(reports: List[Report]) -> List[str]:
    out = []
    for r in reports:
        out.append(f"{r.verdict:7s} {r.area:12s} {r.loader}")
        out += [f"          - {x}" for x in r.reasons]
    return out


def main() -> int:
    for ln in lines(audit()):
        print(ln)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

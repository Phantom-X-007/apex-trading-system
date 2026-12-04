"""Wave 40-G: the section 14C Top-10 closure engine (`apex.sweep_14c_closure.v1`). Research and read-only reporting. Paper and shadow only.

Registration and audit: docs/pending/WAVE40G_SWEEP_14C_TOP10_CLOSURE.md. Source of the ten items: docs/APEX_MASTER_STRATEGY.md section 14C
("Top 10 from the sweep") and the owner decisions recorded 2026-11-28; live delta: docs/SWEEP_14C_LIVE_DELTA_2026-11-29.md.

What this module is, in one line per item (what each does, and what it will not do):

  #3  fade_size_ramp   A pure Decimal twin of the owner's 7 % -> 25 % -> 50 % -> 100 % weekend-fade ramp, read from the forward weekend record
                       (`state/fade_forward*`, `fade_ramp_state.json`) and replayed one weekend at a time. It sets nothing: the live ramp is
                       `apex/live/stack_exec.py` (Lane B, PR #292, default step 1 from 2026-11-29); this twin only reads that file's constants to
                       prove it still agrees with the owner's table.
  #6  cascade_follow   O2: go WITH a liquidation cascade (the inverse of the failed C244 `cascade_fade`), toward the next dense liquidation
                       magnet, vetoed by an O4 manipulation-radar proxy. A pure causal rule, a `prefix_sha256` lookahead-shuffle proof with a
                       deliberately leaky negative control, and a development-window replay on `data/lab` (build and test only).
  #7  maker_only       Post-only re-runs of `hour_season` (241) and `lead_lag` (C243): bar-level queue-safe fills, adverse-selection markout,
                       maker fee or rebate, and a forced taker exit when a post-only exit does not fill.
  #9  venue_retriage   Every VENUE-class row of docs/idea_triage.csv routed to a desk, with the unblock class and the external blocker named.
  #10 rotation_calm    A read-only forensic audit of the stored daily series, and `verify_spot_market_identity`, a fail-closed guard on a spot
                       market's identity between two `spotMeta` snapshots. #10b S20 (`apex/statarb_band.py`) is audited here, fixed there.

Not here, and why. No order, no key, no network, no wall-clock read in a core function (`now_ms` is a parameter), no `apex.live` import, no
write to `docs/HL_EDGE.md`, `apex/trials.py` or any state file. No sealed holdout is opened: the real-data replays read `data/lab/build`
(2024-01..2025-12) and `data/lab/test` (2020-01..2023-12) only, never `data/lab/y2026`, and every holdout the repo has opened stays as it was
recorded. A development pass here is NOT a promotion: a rule that clears it is judged only on its registered holdout and forward record.

Money and metrics are exact: every number in the snapshot is a fixed-point decimal string, a count, a bool or a short label, never a float
(floats are used inside the research statistics only, then converted once). A number that is not finite is None, and an item that read
nothing says so (`DATA_UNAVAILABLE`), it never reads as a pass. `snapshot_sha256` covers the whole document; `verify_sweep_14c_snapshot`
recomputes it and rejects any edited field, any float and any non-viewer-safe flag.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import hmac
import json
import math
import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
VIEWER_SAFE: bool = True
SCHEMA: str = "apex.sweep_14c_closure.v1"

_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_ZERO, _ONE = Decimal(0), Decimal(1)
_REPO = Path(__file__).resolve().parents[1]
ITEM_ORDER: Tuple[str, ...] = ("1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "roc_reset")


class ClosureError(ValueError):
    """An input the engine refuses to read: a bool, NaN, Inf, a text where a number belongs, a malformed record."""


# ------------------------------------------------------------------------------------------------ exact numbers, hashes, discovery
def D(value: Any, field: str = "value") -> Decimal:
    """A finite Decimal from an int, a Decimal or a numeric string. A bool, a float, NaN, Inf and anything unparsable raise ClosureError: money and
    gate inputs are never floats (a float 0.1 is not 0.1)."""
    if isinstance(value, bool) or value is None:
        raise ClosureError(f"{field}: {value!r} is not a number")
    try:
        if isinstance(value, Decimal):
            d = value
        elif isinstance(value, int):
            d = Decimal(value)
        elif isinstance(value, str):
            d = Decimal(value.strip())
        else:
            raise ClosureError(f"{field}: {type(value).__name__} is not an exact number")
    except InvalidOperation as exc:
        raise ClosureError(f"{field}: {value!r} is not a number") from exc
    if not d.is_finite():
        raise ClosureError(f"{field}: {value!r} is not finite")
    return d


def num(value: Any, places: int = 6) -> Optional[str]:
    """Fixed-point decimal string of a research statistic, or None when it is missing or not finite. The one place a float becomes text."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, Decimal):
            d = value
        elif isinstance(value, (int, np.integer)):
            d = Decimal(int(value))
        else:
            f = float(value)
            if not math.isfinite(f):
                return None
            d = Decimal(repr(f))
        if not d.is_finite():
            return None
        return format(d.quantize(Decimal(1).scaleb(-places), context=_CTX), "f")
    except (InvalidOperation, ValueError, TypeError):
        return None


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def sha256_of(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("ascii")).hexdigest()


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_has_float(v) for v in obj.values()) or any(not isinstance(k, str) for k in obj)
    if isinstance(obj, (list, tuple)):
        return any(_has_float(v) for v in obj)
    return False


def discover_roots(start: Optional[Path] = None) -> List[Path]:
    """[this checkout, the main checkout when this is a git worktree]. A worktree's `.git` is a file `gitdir: <main>/.git/worktrees/<name>`; the
    gitignored `data/` and `state/` live in the main checkout, so a worktree reads them through that pointer. Read-only, no subprocess."""
    here = Path(start).resolve() if start is not None else _REPO
    roots = [here]
    git = here / ".git"
    try:
        if git.is_file():
            text = git.read_text(encoding="utf-8", errors="replace").strip()
            if text.lower().startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                gitdir = (gitdir if gitdir.is_absolute() else here / gitdir).resolve()
                common = gitdir
                cd = gitdir / "commondir"
                if cd.is_file():
                    c = Path(cd.read_text(encoding="utf-8", errors="replace").strip())
                    common = (c if c.is_absolute() else gitdir / c).resolve()
                elif gitdir.parent.name == "worktrees":
                    common = gitdir.parent.parent
                if common.name == ".git" and common.parent.is_dir():
                    roots.append(common.parent)
    except OSError:
        pass
    out: List[Path] = []
    for r in roots:
        if r not in out:
            out.append(r)
    return out


def locate(rel: str, roots: Sequence[Path]) -> Optional[Path]:
    """The first root under which `rel` exists."""
    for r in roots:
        p = Path(r) / rel
        if p.exists():
            return p
    return None


def root_label(path: Optional[Path], roots: Sequence[Path]) -> str:
    """Which root a path came from, without printing a path (the snapshot is viewer safe)."""
    if path is None:
        return "none"
    for i, r in enumerate(roots):
        try:
            Path(path).resolve().relative_to(Path(r).resolve())
            return "checkout" if i == 0 else "main_checkout_via_git_pointer"
        except ValueError:
            continue
    return "other"


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ================================================================================================ item 3: weekend fade size ramp
# docs/APEX_MASTER_STRATEGY.md, "Owner decisions, recorded 2026-11-28", item 3. The same arithmetic as `apex/live/stack_exec.py`'s
# `_ramp_records` / `_ramp_stats` / `_ramp_next` (Lane B, PR #292), written again here without importing a live module; `lane_b_ramp_parity`
# reads that file's constants as text and says whether they still match this table.
RAMP_STEPS: Tuple[Decimal, ...] = (Decimal("0.07"), Decimal("0.25"), Decimal("0.50"), Decimal("1.00"))
RAMP_STEP_NAMES: Tuple[str, ...] = ("step_0_7pct", "step_1_25pct", "step_2_50pct", "step_3_100pct")
RAMP_DEFAULT_STEP = 1                               # "Switch to step 1 now" (owner, 2026-11-28)
RAMP_START_SUNDAY = "2026-11-29"
RAMP_STEP2_MIN_WEEKENDS, RAMP_STEP3_MIN_WEEKENDS = 6, 12
RAMP_BAD_WEEKEND = Decimal("-0.02")
RAMP_MAX_DD = Decimal("0.10")
RAMP_MIN_SHARPE = Decimal("0.5")
_STACK_EXEC = "apex/live/stack_exec.py"


@dataclass(frozen=True)
class RampRec:
    sunday: date
    pnl: Decimal                                    # net return on sleeve capital at scored size
    traded: bool


def ramp_records(records: Any, before: Optional[date] = None) -> List[RampRec]:
    """The forward weekends on or after RAMP_START_SUNDAY (and before `before`), in order. Raises ClosureError on anything else: a day not
    written YYYY-MM-DD, not a Sunday or given twice; a pnl that is a bool, NaN, Inf or text that is not a number, or beyond +/-1; a traded flag
    that is not a bool (default True); a weekend that did not trade with a pnl other than 0."""
    if not isinstance(records, (list, tuple)):
        raise ClosureError("the weekend record is not a list")
    start = date.fromisoformat(RAMP_START_SUNDAY)
    seen: Dict[date, RampRec] = {}
    for r in records:
        if not isinstance(r, Mapping) or "sunday" not in r or "pnl" not in r:
            raise ClosureError("a weekend record needs sunday and pnl")
        day, traded = r["sunday"], r.get("traded", True)
        if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ClosureError(f"sunday {day!r} is not written YYYY-MM-DD")
        try:
            sun = date.fromisoformat(day)
        except ValueError as exc:
            raise ClosureError(f"sunday {day!r} is not a date") from exc
        v = r["pnl"]
        if isinstance(v, float):
            v = repr(v)                             # the shortest text of the float: -0.02 reads as exactly Decimal("-0.02")
        pnl = D(v, "pnl")
        if sun.weekday() != 6 or sun in seen:
            raise ClosureError(f"sunday {day!r} is not one Sunday")
        if not isinstance(traded, bool) or abs(pnl) > _ONE or len(pnl.as_tuple().digits) > 28 or (not traded and pnl != 0):
            raise ClosureError(f"pnl {r['pnl']!r} (traded {traded!r}) is not a weekend's return")
        seen[sun] = RampRec(sun, pnl, traded)
    return sorted((x for x in seen.values() if x.sunday >= start and (before is None or x.sunday < before)), key=lambda x: x.sunday)


def ramp_stats(recs: Sequence[RampRec]) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
    """(Sharpe, total, max drawdown, drawdown now) on xyz_shadow's basis, as the live ramp reads it: each weekend's return on its day and every
    other day of the span at zero, Sharpe = mean / sd (ddof 1) x sqrt(365); total and drawdowns on the compounded record from a peak of at
    least 1. 50 digits."""
    if not recs:
        raise ClosureError("no weekend")
    with localcontext(_CTX):
        r = [x.pnl for x in recs]
        n = (recs[-1].sunday - recs[0].sunday).days + 1
        mean = sum(r, _ZERO) / n
        ss = sum(((v - mean) ** 2 for v in r), _ZERO) + (n - len(r)) * mean ** 2
        sd = (ss / (n - 1)).sqrt() if n > 1 else _ZERO
        eq, peak, dd = _ONE, _ONE, _ZERO
        for v in r:
            eq *= 1 + v
            peak = max(peak, eq)
            dd = max(dd, 1 - eq / peak)
        sharpe = mean / sd * Decimal(365).sqrt() if sd > 0 else _ZERO
        return sharpe, eq - 1, dd, 1 - eq / peak


def ramp_gates(step: int, recs: Sequence[RampRec]) -> Dict[str, Any]:
    """The owner's gates, each as a measured value against its bar, for the step in force. Counts and the 12-weekend window are of traded weekends."""
    t = [x.pnl for x in recs if x.traded]
    out: Dict[str, Any] = {"traded_weekends": len(t), "weekends_in_record": len(recs)}
    with localcontext(_CTX):
        out["cumulative_net_pnl"] = sum(t, _ZERO)
        out["worst_weekend"] = min(t) if t else None
        out["two_in_a_row_below_limit"] = len(t) >= 2 and t[-1] < RAMP_BAD_WEEKEND and t[-2] < RAMP_BAD_WEEKEND
        out["drawdown_now"] = ramp_stats(recs)[3] if recs else None
        out["step_1_to_2"] = {"weekends_needed": RAMP_STEP2_MIN_WEEKENDS, "weekends_ok": len(t) >= RAMP_STEP2_MIN_WEEKENDS,
                              "cumulative_positive": bool(t) and out["cumulative_net_pnl"] > 0,
                              "no_weekend_below_limit": bool(t) and min(t) >= RAMP_BAD_WEEKEND}
        out["step_1_to_2"]["met"] = all(out["step_1_to_2"][k] for k in ("weekends_ok", "cumulative_positive", "no_weekend_below_limit"))
        w12: Dict[str, Any] = {"weekends_needed": RAMP_STEP3_MIN_WEEKENDS, "weekends_ok": len(t) >= RAMP_STEP3_MIN_WEEKENDS,
                               "sharpe": None, "total": None, "max_drawdown": None}
        if w12["weekends_ok"]:
            first = [i for i, x in enumerate(recs) if x.traded][-RAMP_STEP3_MIN_WEEKENDS]
            sharpe, total, dd, _ = ramp_stats(recs[first:])
            w12.update(sharpe=sharpe, total=total, max_drawdown=dd)
        w12["sharpe_ok"] = w12["sharpe"] is not None and w12["sharpe"] > RAMP_MIN_SHARPE
        w12["total_positive"] = w12["total"] is not None and w12["total"] > 0
        w12["drawdown_ok"] = w12["max_drawdown"] is not None and w12["max_drawdown"] < RAMP_MAX_DD
        w12["met"] = bool(w12["weekends_ok"] and w12["sharpe_ok"] and w12["total_positive"] and w12["drawdown_ok"])
        out["step_2_to_3"] = w12
        out["step_down"] = {"two_in_a_row_below_limit": out["two_in_a_row_below_limit"],
                            "drawdown_past_limit": out["drawdown_now"] is not None and out["drawdown_now"] > RAMP_MAX_DD}
        out["step_down"]["triggered"] = out["step_down"]["two_in_a_row_below_limit"] or out["step_down"]["drawdown_past_limit"]
    out["step"] = step
    return out


def ramp_next(step: int, recs: Sequence[RampRec]) -> Tuple[int, str]:
    """One move of the ramp after the latest weekend of `recs`, with `step` in force through it: a step down first, then a step up. A weekend
    that did not trade moves nothing. Same decisions as the live ramp's `_ramp_next`."""
    if not recs or not recs[-1].traded:
        return step, "no forward weekend yet" if not recs else f"held at step {step}: the weekend of {recs[-1].sunday} did not trade"
    g = ramp_gates(step, recs)
    t = [x.pnl for x in recs if x.traded]
    if g["step_down"]["triggered"]:
        return max(0, step - 1), (f"two traded weekends in a row below {RAMP_BAD_WEEKEND} or drawdown {num(g['drawdown_now'], 4)} past "
                                  f"{RAMP_MAX_DD}: down one step")
    if step == 1 and g["step_1_to_2"]["met"]:
        return 2, f"{len(t)} traded weekends, net {num(g['cumulative_net_pnl'], 6)}, worst {num(g['worst_weekend'], 6)}: up to step 2"
    if step >= 2:
        ok = bool(g["step_2_to_3"]["met"])
        if ok != (step == 3):
            w = g["step_2_to_3"]
            return (3 if ok else 2), (f"last {RAMP_STEP3_MIN_WEEKENDS} traded weekends: Sharpe {num(w['sharpe'], 3)}, total {num(w['total'], 4)}, "
                                      f"drawdown {num(w['max_drawdown'], 4)}: {'up to step 3' if ok else 'back to step 2'}")
    return step, f"held at step {step} after {len(t)} traded forward weekend(s)"


def replay_ramp(records: Any, cap: int = 3, before: Optional[date] = None) -> Dict[str, Any]:
    """The ramp from the owner's start (step 1), one weekend at a time, `cap` (the record's max_step) holding the step at every move. Fails
    closed: any unreadable record is step 0, never a larger step."""
    top = len(RAMP_STEPS) - 1
    try:
        if isinstance(cap, bool) or not isinstance(cap, int) or not 0 <= cap <= top:
            raise ClosureError(f"max_step {cap!r} is not a ramp step")
        recs = ramp_records(records, before=before)
        step, why, trail = min(RAMP_DEFAULT_STEP, cap), f"no forward weekend yet: step {min(RAMP_DEFAULT_STEP, cap)}, the owner's start", []
        for i in range(len(recs)):
            step, why = ramp_next(step, recs[: i + 1])
            step = min(step, cap)                   # a demotion counts from the step actually run, never from one max_step held off
            trail.append({"sunday": recs[i].sunday.isoformat(), "pnl": recs[i].pnl, "traded": recs[i].traded, "step_after": step, "why": why})
        return {"readable": True, "step": step, "why": why, "trail": trail, "records": recs, "cap": cap}
    except (ClosureError, ValueError, InvalidOperation, TypeError) as exc:
        return {"readable": False, "step": 0, "why": f"ramp record unreadable ({type(exc).__name__}: {str(exc)[:80]}): step 0", "trail": [],
                "records": [], "cap": cap}


def _json_load_exact(text: str) -> Any:
    """Exact decimals, no NaN/Inf constants, no duplicate keys (the live ramp reads its record the same way)."""
    def bad(name: str) -> Any:
        raise ClosureError(f"{name} is not a weekend's return")

    def pairs(items: List[Tuple[str, Any]]) -> dict:
        out: dict = {}
        for k, v in items:
            if k in out:
                raise ClosureError(f"{k!r} given twice")
            out[k] = v
        return out
    return json.loads(text, parse_float=Decimal, parse_constant=bad, object_pairs_hook=pairs)


def find_fade_forward_files(roots: Sequence[Path]) -> List[Path]:
    """Read-only candidates for the weekend record: `state/fade_forward*` (a file, or the json files inside such a directory) and any
    `fade_ramp_state.json` up to three directories under `state/`."""
    found: List[Path] = []
    for r in roots:
        st = Path(r) / "state"
        if not st.is_dir():
            continue
        for p in sorted(st.glob("fade_forward*")):
            found += [p] if p.is_file() else sorted(q for q in p.rglob("*.json") if q.is_file())
        for pat in ("*/fade_ramp_state.json", "*/*/fade_ramp_state.json", "*/*/*/fade_ramp_state.json"):
            found += sorted(st.glob(pat))
    out: List[Path] = []
    for p in found:
        if p not in out:
            out.append(p)
    return out


def load_fade_record(roots: Sequence[Path]) -> Dict[str, Any]:
    """{"found": False} when no record exists; else the first readable record: {"found", "weekends", "max_step", "source"} or an error that
    makes the ramp step 0 (an unreadable record is never read as a good one)."""
    for p in find_fade_forward_files(roots):
        try:
            d = _json_load_exact(p.read_text(encoding="utf-8"))
            if isinstance(d, list):
                d = {"weekends": d}
            if not isinstance(d, dict) or not isinstance(d.get("weekends"), list):
                raise ClosureError("no weekends list")
            return {"found": True, "weekends": d["weekends"], "max_step": d.get("max_step", len(RAMP_STEPS) - 1), "source": p.name, "error": None}
        except (OSError, ValueError, ClosureError) as exc:
            return {"found": True, "weekends": None, "max_step": 0, "source": p.name, "error": f"{type(exc).__name__}: {str(exc)[:80]}"}
    return {"found": False, "weekends": [], "max_step": len(RAMP_STEPS) - 1, "source": None, "error": None}


def lane_b_ramp_parity(roots: Sequence[Path]) -> Dict[str, Any]:
    """Whether the Lane B ramp (`apex/live/stack_exec.py`, PR #292) still carries the owner's constants. The file is read as text and its
    FADE_RAMP_* assignments parsed with `ast`: nothing is imported, nothing is changed."""
    import ast
    p = locate(_STACK_EXEC, roots)
    if p is None:
        return {"readable": False, "matches_owner_table": None}
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return {"readable": False, "matches_owner_table": None}
    found: Dict[str, Any] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                names = [e for e in tgt.elts] if isinstance(tgt, ast.Tuple) else [tgt]
                vals = list(node.value.elts) if isinstance(tgt, ast.Tuple) and isinstance(node.value, ast.Tuple) else [node.value]
                for n, v in zip(names, vals):
                    if isinstance(n, ast.Name) and n.id.startswith("FADE_RAMP"):
                        try:
                            found[n.id] = ast.literal_eval(v)
                        except (ValueError, SyntaxError):
                            if isinstance(v, ast.Call) and getattr(v.func, "id", "") == "Decimal" and v.args and isinstance(v.args[0], ast.Constant):
                                found[n.id] = Decimal(str(v.args[0].value))
    want = {"FADE_RAMP_STEPS": tuple(float(x) for x in RAMP_STEPS), "FADE_RAMP_DEFAULT_STEP": RAMP_DEFAULT_STEP,
            "FADE_RAMP_START_SUNDAY": RAMP_START_SUNDAY, "FADE_RAMP_STEP2_MIN_WEEKENDS": RAMP_STEP2_MIN_WEEKENDS,
            "FADE_RAMP_STEP3_MIN_WEEKENDS": RAMP_STEP3_MIN_WEEKENDS, "FADE_RAMP_BAD_WEEKEND_LIMIT": RAMP_BAD_WEEKEND,
            "FADE_RAMP_MAX_DD": RAMP_MAX_DD, "FADE_RAMP_MIN_SHARPE": RAMP_MIN_SHARPE}
    checks = {k: (k in found and found[k] == v) for k, v in want.items()}
    return {"readable": True, "constants_checked": len(checks), "constants_matching": sum(checks.values()),
            "mismatched": sorted(k for k, ok in checks.items() if not ok), "matches_owner_table": all(checks.values()),
            "default_step_in_lane_b": found.get("FADE_RAMP_DEFAULT_STEP")}


def evaluate_fade_size_ramp(roots: Sequence[Path], records: Any = None, cap: Optional[int] = None) -> Dict[str, Any]:
    """Item 3. `records` (a list of {sunday, pnl, traded}) overrides the files under `state/`, for tests and replays. Result keys are Decimal-safe
    (strings) and carry no path."""
    src: Dict[str, Any]
    if records is not None:
        src = {"found": True, "weekends": records, "max_step": len(RAMP_STEPS) - 1 if cap is None else cap, "source": "argument", "error": None}
    else:
        src = load_fade_record(roots)
    if src["error"] is not None:
        rep = {"readable": False, "step": 0, "why": f"ramp record unreadable ({src['error']}): step 0", "trail": [], "records": [], "cap": 0}
    else:
        rep = replay_ramp(src["weekends"], cap=src["max_step"] if cap is None else cap)
    step = rep["step"]
    recs: List[RampRec] = rep["records"]
    gates = ramp_gates(step, recs) if recs else None
    parity = lane_b_ramp_parity(roots)
    return {
        "owner_decision": "2026-11-28", "ramp": [{"step": i, "name": RAMP_STEP_NAMES[i], "share_of_scored_size": num(s, 2)} for i, s in enumerate(RAMP_STEPS)],
        "baseline_step": 0, "baseline_share": num(RAMP_STEPS[0], 2), "owner_target_step": RAMP_DEFAULT_STEP, "owner_target_name": RAMP_STEP_NAMES[RAMP_DEFAULT_STEP],
        "owner_target_share": num(RAMP_STEPS[RAMP_DEFAULT_STEP], 2), "step_1_eligible_now": bool(rep["readable"] and step >= RAMP_DEFAULT_STEP),
        "record_found": bool(src["found"]), "record_source": src["source"], "record_readable": bool(rep["readable"]),
        "weekends_in_record": len(recs), "traded_weekends": sum(1 for x in recs if x.traded), "current_step": step, "current_name": RAMP_STEP_NAMES[step],
        "current_share": num(RAMP_STEPS[step], 2), "reason": rep["why"], "start_sunday": RAMP_START_SUNDAY,
        "gates": None if gates is None else {
            "step_1_to_2": {"traded_weekends": f"{gates['traded_weekends']}/{RAMP_STEP2_MIN_WEEKENDS}", "weekends_ok": gates["step_1_to_2"]["weekends_ok"],
                            "cumulative_net_pnl": num(gates["cumulative_net_pnl"], 6), "cumulative_positive": gates["step_1_to_2"]["cumulative_positive"],
                            "worst_weekend": num(gates["worst_weekend"], 6), "no_weekend_below_limit": gates["step_1_to_2"]["no_weekend_below_limit"],
                            "met": gates["step_1_to_2"]["met"]},
            "step_2_to_3": {"traded_weekends": f"{gates['traded_weekends']}/{RAMP_STEP3_MIN_WEEKENDS}", "weekends_ok": gates["step_2_to_3"]["weekends_ok"],
                            "sharpe": num(gates["step_2_to_3"]["sharpe"], 4), "sharpe_ok": gates["step_2_to_3"]["sharpe_ok"],
                            "total": num(gates["step_2_to_3"]["total"], 6), "total_positive": gates["step_2_to_3"]["total_positive"],
                            "max_drawdown": num(gates["step_2_to_3"]["max_drawdown"], 6), "drawdown_ok": gates["step_2_to_3"]["drawdown_ok"],
                            "met": gates["step_2_to_3"]["met"]},
            "step_down": {"two_in_a_row_below_limit": gates["step_down"]["two_in_a_row_below_limit"],
                          "drawdown_now": num(gates["drawdown_now"], 6), "drawdown_past_limit": gates["step_down"]["drawdown_past_limit"],
                          "triggered": gates["step_down"]["triggered"]}},
        "limits": {"bad_weekend": num(RAMP_BAD_WEEKEND, 2), "max_drawdown": num(RAMP_MAX_DD, 2), "min_sharpe": num(RAMP_MIN_SHARPE, 2)},
        "lane_b_parity": parity,
        "lane_b_note": ("Reading only. The live weekend-fade ramp is apex/live/stack_exec.py (Lane B, PR #292), which already defaults to step 1 (25 %) from "
                        f"{RAMP_START_SUNDAY}. Changing what a running book does needs its own owner-approved Lane B PR, and the mainnet pilot's fade legs "
                        "follow the ramp only once the owner arms it (arming stays the owner's act)."),
        "trail": [{"sunday": t["sunday"], "pnl": num(t["pnl"], 6), "traded": t["traded"], "step_after": t["step_after"]} for t in rep["trail"]],
    }


# ================================================================================================ item 6: O2 cascade_follow
# The inverse of C244 `cascade_fade` (which failed: "cascades continue"). Same event as C244, same costs, opposite side, one variant fixed in
# docs/pending/WAVE40G_SWEEP_14C_TOP10_CLOSURE.md before the run (no grid, nothing re-picked after a result):
#   follow_down  C244's "fade" event (hour return < -z sd, volume > m x median, last funding print > 0: longs crowded) -> SHORT next open
#   follow_up    C244's "squeeze" event (hour return > +z sd, volume spike, funding < 0: shorts crowded)            -> LONG next open
#   exit         stop at 2 x the event bar's range, else the close of the H-th bar held; costs 4.5 bp a side + 10 bp entry slippage + funding
#   O4 veto      a bar whose close has already recovered >= 60 % of its own range from the extreme is a wick, not a cascade still running: no entry
#   magnet       with a live liquidation map (apex/liq_desk) the entry also needs a dense cluster ahead (`next_magnet`); history holds no map, so
#                the replay runs without it and says so (`magnet_in_replay: false`).
CF_NAME = "cascade_follow"
CF_Z, CF_M, CF_HOLD = 3.0, 3.0, 6
CF_O4_RECOVERY = 0.60
CF_SIDES: Dict[str, int] = {"follow_down": -1, "follow_up": 1}
CF_PERIODS: Tuple[str, ...] = ("build", "test")                     # development only. data/lab/y2026 is never read here
CF_BARS: Dict[str, float] = {"build": 0.5, "test": 0.75}            # C244's two bars: Sharpe, and above the random-hour control's 95th percentile
CF_MIN_EVENTS = 30
CF_SEED = 40_700
CF_LOOKBACK, CF_MIN_LOOK = 720, 360                                  # C244's trailing window for sd and median volume
CF_MAGNET_MAX_DISTANCE = Decimal("0.08")
CF_MAGNET_MIN_NOTIONAL = Decimal("250000")


def _cf() -> Any:
    from . import cascade_fade as cf                                # imported on use: it pulls strat_lab and bayes_v2
    return cf


def o4_wick_veto(d: pd.DataFrame, side: int, recovery: float = CF_O4_RECOVERY) -> np.ndarray:
    """Bar-level proxy of the O4 manipulation radar (docs/pending/liq_cascade_o2_o4.md): True where the event bar has already given back
    `recovery` of its own range from the extreme it printed (a down cascade that closed in the top part of its bar, an up squeeze that closed
    in the bottom part), or has no usable range. A single-print dislocation that reverts inside its own hour is the oracle-push signature,
    never a cascade to follow. The venue-side O4 radar (oracle source states) stays `liq_desk.evaluate_o4_manipulation_radar`."""
    hi, lo, cl = (d[c].to_numpy(dtype=float) for c in ("high", "low", "close"))
    rng = hi - lo
    with np.errstate(divide="ignore", invalid="ignore"):
        rec = (cl - lo) / rng if side == -1 else (hi - cl) / rng
    return ~np.isfinite(rec) | (rec >= recovery)


def follow_events(f: pd.DataFrame, d: pd.DataFrame, side: int, z: float = CF_Z, m: float = CF_M, o4: bool = True) -> Tuple[np.ndarray, np.ndarray]:
    """(fires, vetoed) per bar for the follow side (-1: short after a down cascade, +1: long after an up squeeze). `f` is C244's feature frame,
    which uses the previous 720 bars only for the sd and median volume and the last funding print at the bar's close; the decision at bar i
    needs nothing after bar i's close."""
    if side not in (-1, 1):
        raise ClosureError("side must be -1 or +1")
    base = np.asarray(_cf().events(f, 1 if side == -1 else -1, z, m), dtype=bool)
    veto = o4_wick_veto(d, side) if o4 else np.zeros(len(d), dtype=bool)
    return base & ~veto, base & veto


def next_magnet(side: int, mark_px: Any, clusters: Sequence[Mapping[str, Any]], max_distance_pct: Any = CF_MAGNET_MAX_DISTANCE,
                min_notional_usd: Any = CF_MAGNET_MIN_NOTIONAL) -> Optional[Dict[str, str]]:
    """The nearest dense liquidation cluster ahead of the cascade: below the mark for a down cascade (side -1), above it for an up squeeze (+1),
    within `max_distance_pct` and of at least `min_notional_usd`. Exact Decimal; a bool, NaN, Inf, a non-positive price or a negative
    notional raises ClosureError. Ties: nearest, then larger notional, then lower price. None when no cluster qualifies."""
    if side not in (-1, 1):
        raise ClosureError("side must be -1 or +1")
    mark, max_d, min_n = D(mark_px, "mark_px"), D(max_distance_pct, "max_distance_pct"), D(min_notional_usd, "min_notional_usd")
    if mark <= 0 or max_d <= 0 or min_n < 0:
        raise ClosureError("mark_px and max_distance_pct must be positive, min_notional_usd not negative")
    best: Optional[Tuple[Tuple[Decimal, Decimal, Decimal], Decimal, Decimal, Decimal]] = None
    with localcontext(_CTX):
        for c in clusters:
            px, notional = D(c["px"], "cluster px"), D(c["notional_usd"], "cluster notional_usd")
            if px <= 0 or notional < 0:
                raise ClosureError("a cluster needs a positive price and a non-negative notional")
            if (side == -1 and not px < mark) or (side == 1 and not px > mark):
                continue
            dist = abs(px - mark) / mark
            if dist > max_d or notional < min_n:
                continue
            key = (dist, -notional, px)
            if best is None or key < best[0]:
                best = (key, px, notional, dist)
    if best is None:
        return None
    return {"px": str(best[1]), "notional_usd": str(best[2]), "distance_pct": str(best[3])}


def follow_decision(side: int, mark_px: Any, clusters: Sequence[Mapping[str, Any]], *, o4_veto: Any, reduce_only: Any = False,
                    event_fired: Any = True) -> Dict[str, Any]:
    """One entry decision of the O2 follow rule. A reduction is allowed first, always (HALT and FLATTEN are never blocked). Otherwise: an event,
    no O4 veto and a dense magnet ahead, else NO_TRADE with the reason. Strict bools: anything else raises."""
    for name, v in (("o4_veto", o4_veto), ("reduce_only", reduce_only), ("event_fired", event_fired)):
        if not isinstance(v, bool):
            raise ClosureError(f"{name} must be a bool, got {type(v).__name__}")
    if reduce_only:
        return {"action": "ALLOW_REDUCTION", "reason": "a risk reduction is never blocked", "magnet": None}
    if not event_fired:
        return {"action": "NO_TRADE", "reason": "no cascade event", "magnet": None}
    if o4_veto:
        return {"action": "NO_TRADE", "reason": "O4 veto: manipulation signature, never chase an artificial push", "magnet": None}
    mag = next_magnet(side, mark_px, clusters)
    if mag is None:
        return {"action": "NO_TRADE", "reason": "no dense liquidation cluster ahead within the distance", "magnet": None}
    return {"action": "FOLLOW_SHORT" if side == -1 else "FOLLOW_LONG", "reason": "cascade event, no O4 veto, dense magnet ahead", "magnet": mag}


def cascade_follow_decisions(bars: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], z: float = CF_Z, m: float = CF_M,
                             o4: bool = True) -> Dict[str, Dict[str, np.ndarray]]:
    """Per coin, the follow decisions at every bar close: {"follow_down": fires, "follow_up": fires, "vetoed_down", "vetoed_up"}."""
    cf, out = _cf(), {}
    for coin in sorted(bars):
        d = bars[coin]
        f = cf.features(d, rates.get(coin, pd.Series(dtype=float)))
        dn, vdn = follow_events(f, d, -1, z, m, o4)
        up, vup = follow_events(f, d, 1, z, m, o4)
        out[coin] = {"follow_down": dn, "follow_up": up, "vetoed_down": vdn, "vetoed_up": vup}
    return out


def decisions_sha256(decisions: Mapping[str, Mapping[str, np.ndarray]], bars: Mapping[str, pd.DataFrame], upto: Optional[pd.Timestamp] = None) -> str:
    """Hash of every decision at a bar that opens before `upto` (all bars when None): the coin, the side, the bar's open time."""
    h = hashlib.sha256()
    for coin in sorted(decisions):
        idx = bars[coin].index
        keep = np.ones(len(idx), dtype=bool) if upto is None else np.asarray(idx < pd.Timestamp(upto))
        for key in ("follow_down", "follow_up", "vetoed_down", "vetoed_up"):
            pos = np.flatnonzero(decisions[coin][key] & keep)
            h.update(f"{coin}|{key}|".encode("ascii"))
            h.update(np.ascontiguousarray(idx[pos].asi8, dtype="<i8").tobytes())
    return h.hexdigest()


def perturb_future(bars: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], cut: pd.Timestamp, seed: int = CF_SEED
                   ) -> Tuple[Dict[str, pd.DataFrame], Dict[str, pd.Series]]:
    """The same record up to `cut` and a different future: from `cut` on every bar is re-ordered, its prices re-scaled by a random walk and its
    volume by a random factor, and every funding print after `cut` is re-ordered and re-signed. Re-scaling changes order-free statistics of the
    future too (a whole-sample sd), so a rule that leaks them is caught, not only one that peeks at the next bar."""
    rng = np.random.default_rng(seed)
    cut = pd.Timestamp(cut)
    nb: Dict[str, pd.DataFrame] = {}
    for coin in sorted(bars):
        d = bars[coin]
        past, fut = d[d.index < cut], d[d.index >= cut]
        if len(fut):
            fut = fut.iloc[rng.permutation(len(fut))].copy()
            scale = np.exp(np.cumsum(rng.normal(0.0, 0.03, len(fut))))
            for c in ("open", "high", "low", "close"):
                fut[c] = fut[c].to_numpy(dtype=float) * scale
            fut["volume"] = fut["volume"].to_numpy(dtype=float) * np.exp(rng.normal(0.0, 0.5, len(fut)))
            fut.index = d.index[d.index >= cut]
        nb[coin] = pd.concat([past, fut])
    nr: Dict[str, pd.Series] = {}
    for coin in sorted(rates):
        r = rates[coin]
        keep, fut = r[r.index <= cut], r[r.index > cut]
        if len(fut):
            vals = fut.to_numpy(dtype=float)[rng.permutation(len(fut))] * rng.choice([-1.0, 1.0], len(fut))
            fut = pd.Series(vals, index=fut.index)
        nr[coin] = pd.concat([keep, fut])
    return nb, nr


def leaky_decisions(bars: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], z: float = CF_Z, m: float = CF_M
                    ) -> Dict[str, Dict[str, np.ndarray]]:
    """NEGATIVE CONTROL. A rule with perfect foresight: it shorts a bar that the next 24 bars take down by more than 5 % and buys one they take
    up by more than 5 %. Its decisions at the 24 bars before the cut depend on bars after it, so `causality_proof` MUST see its past decisions
    change when the future is changed; if it did not, a pass of the real rule would prove nothing. (`z`, `m` and `rates` are unused: the rule
    does not need an event, only the future.)"""
    out = {}
    for coin in sorted(bars):
        d = bars[coin]
        fwd = d["close"].shift(-24) / d["close"] - 1
        out[coin] = {"follow_down": (fwd < -0.05).to_numpy(dtype=bool), "follow_up": (fwd > 0.05).to_numpy(dtype=bool),
                     "vetoed_down": np.zeros(len(d), bool), "vetoed_up": np.zeros(len(d), bool)}
    return out


def causality_proof(bars: Mapping[str, pd.DataFrame], rates: Mapping[str, pd.Series], cut: pd.Timestamp, seed: int = CF_SEED) -> Dict[str, Any]:
    """The lookahead-shuffle proof. `prefix_equal`: every decision at a bar opening before `cut` hashes the same after the future (bars from
    `cut`, funding after it) is re-ordered and re-scaled. `future_changed_something`: the shuffle did change the decisions after the cut, so a
    pass is not an artifact of a shuffle that touched nothing. `negative_control_detects_leak`: the deliberately leaky rule's past decisions DO
    change, so the proof can fail. `proof_nontrivial`: at least one decision before the cut."""
    nb, nr = perturb_future(bars, rates, cut, seed)
    a, b = cascade_follow_decisions(bars, rates), cascade_follow_decisions(nb, nr)
    ha, hb = decisions_sha256(a, bars, cut), decisions_sha256(b, nb, cut)
    fa, fb = decisions_sha256(a, bars), decisions_sha256(b, nb)
    la, lb = leaky_decisions(bars, rates), leaky_decisions(nb, nr)
    lha, lhb = decisions_sha256(la, bars, cut), decisions_sha256(lb, nb, cut)
    before = int(sum(int(((v["follow_down"] | v["follow_up"] | v["vetoed_down"] | v["vetoed_up"]) & np.asarray(bars[c].index < pd.Timestamp(cut))).sum())
                     for c, v in a.items()))
    return {"cut": str(pd.Timestamp(cut)), "prefix_sha256": ha, "prefix_sha256_after_future_shuffle": hb, "prefix_equal": ha == hb,
            "future_changed_something": fa != fb, "decisions_before_cut": before, "proof_nontrivial": before > 0,
            "negative_control_prefix_sha256": lha, "negative_control_after_future_shuffle": lhb, "negative_control_detects_leak": lha != lhb}


def _period_stats(cf: Any, prep: Mapping[str, Tuple[pd.DataFrame, pd.DataFrame, Tuple[np.ndarray, np.ndarray]]], side: int, hold: int,
                  s: pd.Timestamp, e: pd.Timestamp, o4: bool, z: float, m: float) -> Tuple[dict, Dict[str, pd.DataFrame]]:
    trades, before_veto, after_veto = {}, 0, 0
    for coin, (d, f, fund) in prep.items():
        fires, vetoed = follow_events(f, d, side, z, m, o4)
        before_veto += int((fires | vetoed).sum())
        after_veto += int(fires.sum())
        trades[coin] = cf.run_rule(d, fires, side, hold, fund, None)
    b = cf.book(trades, s, e, len(prep))
    allt = pd.concat([t for t in trades.values() if len(t)]) if any(len(t) for t in trades.values()) else pd.DataFrame(columns=["net", "gross", "time"])
    n = len(allt)
    net = allt["net"].astype(float) if n else pd.Series(dtype=float)
    eq = (1 + b).cumprod()
    return {"events": int(n), "events_before_veto": before_veto, "events_after_veto": after_veto, "sharpe": float(cf.sl.sharpe(b)),
            "annual_pct": float(b.mean()) * 365 * 100, "max_dd_pct": float((eq / eq.cummax() - 1).min()) * 100,
            "mean_net_bp": float(net.mean()) * 1e4 if n else None, "mean_gross_bp": float(allt["gross"].astype(float).mean()) * 1e4 if n else None,
            "t_net": float(net.mean() / net.std() * math.sqrt(n)) if n > 2 and net.std() > 0 else None,
            "hit_rate": float((net > 0).mean()) if n else None, "coins_with_events": int(sum(1 for t in trades.values() if len(t)))}, trades


def run_cascade_follow(data_root: Path, *, periods: Sequence[str] = CF_PERIODS, draws: int = 40, max_coins: Optional[int] = None,
                       date_range: Optional[Tuple[str, str]] = None, o4: bool = True, z: float = CF_Z, m: float = CF_M, hold: int = CF_HOLD) -> Dict[str, Any]:
    """The development replay of the follow rule on `data_root`/lab/{build,test}. `data_root/lab/y2026` is refused, never read.
    `date_range` (a test hook) limits the `test` period only. Controls (random
    hours, the same count of entries per coin, the same side, exit, costs and funding) run only for a side whose Sharpe already clears the
    period's bar: a side below the bar fails, and 200 draws cannot change that. Returns floats (research); `closure_item_6` converts them."""
    from . import lead_lag_maker_study as lms
    cf = _cf()
    if any(p not in ("build", "test") for p in periods):
        raise ClosureError("development only: periods must be a subset of ('build', 'test'); y2026 stays unread")
    res: Dict[str, Any] = {"periods": {}, "o4": o4, "z": z, "m": m, "hold": hold}
    for per in periods:
        data, _ = lms.load_period(Path(data_root), per)
        coins = sorted(data)[: max_coins] if max_coins else sorted(data)
        if date_range is not None and per == "test":
            data = {c: data[c].loc[date_range[0]:date_range[1]] for c in coins}
        else:
            data = {c: data[c] for c in coins}
        rates = {c: lms.load_funding(Path(data_root), c) for c in coins}
        prep = {c: (d, cf.features(d, rates[c]), cf._fund_cum(rates[c])) for c, d in data.items() if len(d) > CF_MIN_LOOK + 10}
        if not prep:
            res["periods"][per] = {"available": False}
            continue
        s, e = min(d.index.min() for d, _, _ in prep.values()), max(d.index.max() for d, _, _ in prep.values())
        rec: Dict[str, Any] = {"available": True, "coins": len(prep), "first": str(s), "last": str(e), "sides": {}}
        for name, side in CF_SIDES.items():
            st, trades = _period_stats(cf, prep, side, hold, s, e, o4, z, m)
            bar = CF_BARS[per]
            st["bar"] = bar
            st["clears_bar"] = bool(st["sharpe"] >= bar and st["events"] >= CF_MIN_EVENTS)
            if st["clears_bar"] and draws > 0:
                ctrl = [cf.control(prep, trades, side, hold, None, s, e, CF_SEED + k + (0 if per == "build" else 50_000) + (0 if side == 1 else 25_000))
                        for k in range(draws)]
                st.update(control_draws=draws, control_p95=float(np.percentile(ctrl, 95)), control_median=float(np.median(ctrl)))
                st["beats_control"] = bool(st["sharpe"] > st["control_p95"])
            else:
                st.update(control_draws=0, control_p95=None, control_median=None, beats_control=False)
            st["passes"] = bool(st["clears_bar"] and st["beats_control"])
            rec["sides"][name] = st
        res["periods"][per] = rec
    done = [p for p in periods if res["periods"].get(p, {}).get("available")]
    res["sides_pass"] = {n: bool(done) and all(res["periods"][p]["sides"][n]["passes"] for p in done) and len(done) == len(periods) for n in CF_SIDES}
    res["passes_development"] = any(res["sides_pass"].values())
    res["all_periods_available"] = len(done) == len(periods)
    return res


# ================================================================================================ item 7: maker-only re-runs
# `hour_season` (241) and `lead_lag` (C243) were rejected at the 4.5 bp taker fee. A maker-only re-run changes the FILL, not the signal, so it
# is measured with a fill model, not with a cheaper fee alone (`apex/lead_lag_maker_study.py` did the fee-only bound: break-even 4.44 bp a
# side, test +0.36 at 1.5 bp). The kernel below is the missing part, on 1-hour bars:
#   post       at each bar's open an order for the change from the position held to the target held (the same decision the taker book makes)
#   fill       a buy rests at open x (1 - half_spread) and fills only if the bar TRADES THROUGH it (low < level): a touch is a queue position,
#              not a fill. A sell mirrors it with the high. The fill price is the level, so a passive fill is better than the open by the
#              half-spread, and a fill only ever happens on the bar's adverse move (that is the adverse selection, measured below, not assumed)
#   miss       an entry that does not fill is cancelled (re-posted next bar if the target still holds); an EXIT that does not fill is a forced
#              taker exit at the bar's close at the taker fee, so a post-only exit never leaves a position open
#   fees       maker fee (a rebate is a negative number) on a passive fill, taker fee on a forced exit; funding charged on the position held at
#              the settlement at the bar's end
# `fill="certain"` is the fee-only bound: every order fills at the open, so it is an UPPER bound for any real maker book.
MK_TAKER_BP, MK_MAKER_BP, MK_VIP_MAKER_BP = 4.5, 1.5, 0.0           # per side, perp base tier, docs/GROUND_TRUTH.md section 1.1 (VIP tier: not in the repo)
MK_HALF_SPREAD_BP = 1.0
MK_SCENARIOS: Dict[str, Dict[str, Any]] = {
    "gross": {"fill": "certain", "fee_bp": 0.0, "half_spread_bp": 0.0},
    "taker": {"fill": "certain", "fee_bp": MK_TAKER_BP, "half_spread_bp": 0.0},
    "maker_upper_bound": {"fill": "certain", "fee_bp": MK_MAKER_BP, "half_spread_bp": 0.0},
    "maker_queue": {"fill": "bar_queue", "fee_bp": MK_MAKER_BP, "half_spread_bp": MK_HALF_SPREAD_BP},
    "maker_queue_zero_fee": {"fill": "bar_queue", "fee_bp": MK_VIP_MAKER_BP, "half_spread_bp": MK_HALF_SPREAD_BP},
}
MK_SPREAD_SENSITIVITY: Tuple[float, ...] = (0.0, 1.0, 2.0, 4.0)
MK_PRIMARY = "maker_queue"
MK_BAR_TEST = 0.75
MK_CONTROL_SEED = 41_700
MK_PERIODS: Tuple[str, ...] = ("build", "test")                     # development only; test is the judged period, build is where the rules were learned
_HOUR = pd.Timedelta(hours=1)


def maker_kernel(O: np.ndarray, H: np.ndarray, L: np.ndarray, C: np.ndarray, R: np.ndarray, F: np.ndarray, W: np.ndarray, *, fill: str,
                 fee_bp: float, half_spread_bp: float = 0.0, taker_bp: float = MK_TAKER_BP) -> Dict[str, np.ndarray]:
    """Bar-by-bar execution of target positions W (T, B, N: bars x books or control draws x coins) against bars O/H/L/C, the open-to-open return
    R and the funding charged per bar F (all T x N). Position after the bar's trades X, P&L of the bar = X R - q delta - fees - X F (q: the
    signed change filled, delta: its fill price against the open). Pure numpy, deterministic; returns per-bar sums over coins (T, B) (`pnl`, which
    includes `fund`, the funding paid) and per-book counters (B,). With fill="certain" it is the usual taker or fee-only book: it equals `held * R - |change| * fee - held * F`."""
    if fill not in ("certain", "bar_queue"):
        raise ClosureError(f"unknown fill model {fill!r}")
    T, B, N = W.shape
    s, fee, tk = half_spread_bp * 1e-4, fee_bp * 1e-4, taker_bp * 1e-4
    Rn, Fn = np.nan_to_num(R), np.nan_to_num(F)
    X = np.zeros((B, N))
    pnl, fees, turn, fund = np.zeros((T, B)), np.zeros((T, B)), np.zeros((T, B)), np.zeros((T, B))
    cnt = {k: np.zeros(B) for k in ("entry_posted", "entry_filled", "exit_posted", "exit_maker", "exit_forced", "mo_all", "mo_filled", "mo_filled_ref")}
    for t in range(T):
        w = W[t]
        q_exit = np.where(X * w <= 0, -X, np.where(np.abs(w) < np.abs(X), w - X, 0.0))
        q_open = (w - X) - q_exit
        if fill == "certain":
            X = w.copy()
            f = (np.abs(q_exit) + np.abs(q_open)) * fee
            fund[t] = -(X * Fn[t]).sum(axis=1)
            pnl[t] = (X * Rn[t]).sum(axis=1) - f.sum(axis=1) + fund[t]
            fees[t], turn[t] = f.sum(axis=1), (np.abs(q_exit) + np.abs(q_open)).sum(axis=1)
            continue
        o, h, l, c = O[t], H[t], L[t], C[t]
        ok = np.isfinite(o) & np.isfinite(h) & np.isfinite(l) & np.isfinite(c)
        o1, h1, l1, c1 = (np.where(ok, v, 1.0) for v in (o, h, l, c))
        de, do = np.sign(q_exit), np.sign(q_open)
        lvl_e, lvl_o = o1 * (1.0 - de * s), o1 * (1.0 - do * s)
        post_e, post_o = (de != 0) & ok, (do != 0) & ok
        fill_e = post_e & (((de > 0) & (l1 < lvl_e)) | ((de < 0) & (h1 > lvl_e)))
        fill_o = post_o & (((do > 0) & (l1 < lvl_o)) | ((do < 0) & (h1 > lvl_o)))
        forced = post_e & ~fill_e
        done_e = fill_e | forced
        qe, qo = np.where(done_e, q_exit, 0.0), np.where(fill_o, q_open, 0.0)
        Xn = X + qe + qo
        de_px = np.where(done_e, np.where(fill_e, lvl_e, c1) / o1 - 1.0, 0.0)
        do_px = np.where(fill_o, lvl_o / o1 - 1.0, 0.0)
        f = np.abs(qe) * np.where(fill_e, fee, tk) + np.abs(qo) * fee
        fund[t] = -(Xn * Fn[t]).sum(axis=1)
        pnl[t] = (Xn * Rn[t] - qe * de_px - qo * do_px).sum(axis=1) - f.sum(axis=1) + fund[t]
        fees[t], turn[t] = f.sum(axis=1), (np.abs(qe) + np.abs(qo)).sum(axis=1)
        cnt["entry_posted"] += post_o.sum(axis=1)
        cnt["entry_filled"] += fill_o.sum(axis=1)
        cnt["exit_posted"] += post_e.sum(axis=1)
        cnt["exit_maker"] += fill_e.sum(axis=1)
        cnt["exit_forced"] += forced.sum(axis=1)
        cnt["mo_all"] += np.where(post_o, do * (c1 / o1 - 1.0), 0.0).sum(axis=1)
        cnt["mo_filled"] += np.where(fill_o, do * (c1 / lvl_o - 1.0), 0.0).sum(axis=1)
        cnt["mo_filled_ref"] += np.where(fill_o, do * (c1 / o1 - 1.0), 0.0).sum(axis=1)
        X = Xn
    return {"pnl": pnl, "fees": fees, "turn": turn, "fund": fund, **cnt}


def _sr(x: pd.Series) -> float:
    return float(x.mean() / x.std() * math.sqrt(365)) if len(x) > 2 and x.std() > 0 else 0.0


def _daily(per_bar: np.ndarray, idx: pd.DatetimeIndex, days: pd.DatetimeIndex) -> pd.DataFrame:
    """Per-bar P&L (T, B) summed by calendar day over every day of the period (zeros included)."""
    return pd.DataFrame(per_bar, index=idx).groupby(idx.floor("D")).sum().reindex(days, fill_value=0.0)


def _net_series(res: Dict[str, np.ndarray], b: int, idx: pd.DatetimeIndex, days: pd.DatetimeIndex, div: Optional[np.ndarray],
                fund_day: str = "bar") -> pd.Series:
    """Daily net P&L of book `b`. `div` is the number of coins present per bar (hour_season's 1/N book) or None (lead_lag's weights already sum
    to the book). `fund_day`: "bar" books a bar's funding on the day the bar opens (hour_season); "settlement" books it on the day of the
    settlement stamp, the bar's end (lead_lag), which differs only for the 00:00 settlement."""
    scale = np.ones(len(idx)) if div is None else np.where(div > 0, 1.0 / np.maximum(div, 1), 0.0)
    pnl = res["pnl"][:, b] * scale
    if fund_day == "bar":
        return _daily(pnl[:, None], idx, days).iloc[:, 0]
    if fund_day != "settlement":
        raise ClosureError(f"unknown fund_day {fund_day!r}")
    f = res["fund"][:, b] * scale
    return _daily((pnl - f)[:, None], idx, days).iloc[:, 0].add(_daily(f[:, None], idx + _HOUR, days).iloc[:, 0], fill_value=0.0)


def _book_metrics(res: Dict[str, np.ndarray], b: int, idx: pd.DatetimeIndex, days: pd.DatetimeIndex, div: Optional[np.ndarray],
                  fund_day: str = "bar") -> Tuple[Dict[str, Any], pd.Series]:
    """Metrics of book `b` of a kernel result (see `_net_series`)."""
    scale = np.ones(len(idx)) if div is None else np.where(div > 0, 1.0 / np.maximum(div, 1), 0.0)
    net = _net_series(res, b, idx, days, div, fund_day)
    fee = _daily((res["fees"][:, b] * scale)[:, None], idx, days).iloc[:, 0]
    trn = _daily((res["turn"][:, b] * scale)[:, None], idx, days).iloc[:, 0]
    n_days = max(len(days), 1)
    ep, ef, xp, xm, xf = (float(res[k][b]) for k in ("entry_posted", "entry_filled", "exit_posted", "exit_maker", "exit_forced"))
    mo_all = float(res["mo_all"][b]) / ep * 1e4 if ep else None
    mo_ref = float(res["mo_filled_ref"][b]) / ef * 1e4 if ef else None
    return {"sharpe": _sr(net), "ann_return_pct": float(net.mean()) * 365 * 100, "total_net": float(net.sum()), "days": int(len(days)),
            "fee_drag_bp_per_day": float(fee.sum()) / n_days * 1e4, "turnover_per_day": float(trn.sum()) / n_days,
            "effective_fee_bp_per_side": float(fee.sum() / trn.sum() * 1e4) if trn.sum() > 0 else None,
            "entry_fill_rate": ef / ep if ep else None, "exit_maker_rate": xm / xp if xp else None, "forced_exit_share": xf / xp if xp else None,
            "markout_filled_bp": float(res["mo_filled"][b]) / ef * 1e4 if ef else None,
            "adverse_selection_bp": (mo_all - mo_ref) if (mo_all is not None and mo_ref is not None) else None}, net


def _stack(frames: Mapping[str, pd.DataFrame], coins: Sequence[str], idx: pd.DatetimeIndex) -> np.ndarray:
    return np.column_stack([frames[c].reindex(idx).to_numpy(dtype=float) for c in coins]) if coins else np.zeros((len(idx), 0))


def funding_matrix(idx: pd.DatetimeIndex, coins: Sequence[str], rates: Mapping[str, pd.Series]) -> np.ndarray:
    """Funding charged to whoever holds each bar, on lead_lag's convention: a settlement stamped `ts` belongs to the bar containing `ts - 1 ms`, and
    a settlement after the last bar's open is not counted (as `lead_lag.daily_pnl`). Positive: longs pay."""
    F = np.zeros((len(idx), len(coins)))
    for j, c in enumerate(coins):
        r = rates.get(c)
        if r is None or not len(r):
            continue
        r = r[(r.index >= idx[0]) & (r.index <= idx[-1])]
        pos = idx.searchsorted(r.index - pd.Timedelta(milliseconds=1), side="right") - 1
        good = pos >= 0
        np.add.at(F[:, j], pos[good], r.to_numpy(dtype=float)[good])
    return F


def hour_season_inputs(data: Mapping[str, pd.DataFrame], book: str, rates: Mapping[str, pd.Series]) -> Dict[str, Any]:
    """The arrays of hour_season's own book on `data`: bars, next-open returns (its `bar_returns`, a gap is NaN), its funding (`bar_funding`) and
    which coins are present at each bar."""
    from . import hour_season as hs
    coins = [c for c in hs.book_coins(book, data) if c in data]
    R = hs.returns_panel(data, coins)
    idx = R.index
    F = np.column_stack([np.nan_to_num(hs.bar_funding(c, idx, rates.get(c)).to_numpy(dtype=float)) for c in R.columns])
    ohlc = {k: _stack({c: data[c][k] for c in R.columns}, list(R.columns), idx) for k in ("open", "high", "low", "close")}
    present = ~np.isnan(R.to_numpy(dtype=float))
    days = pd.date_range(idx[0].floor("D"), idx[-1].floor("D"), freq="D")
    return {"idx": idx, "coins": list(R.columns), "O": ohlc["open"], "H": ohlc["high"], "L": ohlc["low"], "C": ohlc["close"],
            "R": R.to_numpy(dtype=float), "F": F, "present": present, "hours": idx.hour.to_numpy(), "days": days}


def _evaluate_scenarios(inp: Mapping[str, Any], W3: np.ndarray, div: Optional[np.ndarray], scenarios: Mapping[str, Mapping[str, Any]],
                        fund_day: str = "bar") -> Dict[str, Dict[str, Any]]:
    out = {}
    for name, sc in scenarios.items():
        res = maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], inp["R"], inp["F"], W3, **sc)
        m, _ = _book_metrics(res, 0, inp["idx"], inp["days"], div, fund_day)
        out[name] = {**m, **{k: sc[k] for k in ("fill", "fee_bp", "half_spread_bp")}}
    return out


def _random_schedules(n_long: int, n_short: int, draws: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    S = np.zeros((draws, 24))
    for k in range(draws):
        hs_ = rng.choice(24, n_long + n_short, replace=False)
        S[k, hs_[:n_long]], S[k, hs_[n_long:]] = 1.0, -1.0
    return S


def _control_sharpes(inp: Mapping[str, Any], S: np.ndarray, div: np.ndarray, sc: Mapping[str, Any], chunk: int = 16) -> np.ndarray:
    out: List[float] = []
    for a in range(0, len(S), chunk):
        part = S[a:a + chunk]
        W3 = part[:, inp["hours"]].T[:, :, None] * inp["present"][:, None, :]
        res = maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], inp["R"], inp["F"], W3, **sc)
        for b in range(part.shape[0]):
            out.append(_book_metrics(res, b, inp["idx"], inp["days"], div)[0]["sharpe"])
    return np.asarray(out)


def run_hour_season_maker(data_root: Path, *, books: Sequence[str] = ("basket", "BTC", "ETH"), draws: int = 40, max_coins: Optional[int] = None,
                          date_range: Optional[Tuple[str, str]] = None, spread_sensitivity: bool = True) -> Dict[str, Any]:
    """Cluster 241 on the maker kernel. Hours are learned on build (as registered), scored on test (judged) and build (information). Taker
    scenario reproduces hour_season's own Prepared.run to the last digit (`reproduces_hour_season`)."""
    from . import hour_season as hs
    from . import lead_lag_maker_study as lms
    root = Path(data_root)

    def load(per: str) -> Dict[str, pd.DataFrame]:
        d = lms._load_dir(root / "lab" / per)
        if max_coins:
            d = {c: d[c] for c in sorted(d)[: max_coins] if c in d} | {c: d[c] for c in ("BTC", "ETH") if c in d}
        if date_range is not None and per == "test":
            d = {c: v.loc[date_range[0]:date_range[1]] for c, v in d.items()}
        return d
    sets = {"build": load("build"), "test": load("test")}
    rates = {c: lms.load_funding(root, c) for per in sets.values() for c in per}
    res: Dict[str, Any] = {"books": {}}
    for book in books:
        L = hs.learn(sets["build"], book)
        rec: Dict[str, Any] = {"longs": [int(h) for h in L["longs"]], "shorts": [int(h) for h in L["shorts"]], "periods": {}}
        if not L["longs"] and not L["shorts"]:
            rec["verdict"] = "FAIL_NO_SCHEDULE"
            res["books"][book] = rec
            continue
        sched = hs.schedule(L["longs"], L["shorts"])
        for per in MK_PERIODS:
            dd = sets[per]
            if book != "basket" and book not in dd:
                rec["periods"][per] = {"available": False}
                continue
            inp = hour_season_inputs(dd, book, rates)
            div = inp["present"].sum(axis=1).astype(float)
            W3 = (sched[inp["hours"]][:, None] * inp["present"])[:, None, :]
            sc = _evaluate_scenarios(inp, W3, div, MK_SCENARIOS)
            ref = hs.Prepared(dd, book, rates).run(sched)[0]
            tk = _net_series(maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], inp["R"], inp["F"], W3, **MK_SCENARIOS["taker"]), 0, inp["idx"], inp["days"], div)
            rec["periods"][per] = {"available": True, "coins": len(inp["coins"]), "bars": int(len(inp["idx"])), "scenarios": sc,
                                   "reproduces_hour_season": bool(len(ref) == len(tk) and np.allclose(ref.to_numpy(), tk.to_numpy(), atol=1e-12)),
                                   "max_abs_daily_diff_vs_hour_season": float(np.max(np.abs(ref.reindex(tk.index).to_numpy() - tk.to_numpy()))) if len(tk) else None}
            if spread_sensitivity:
                rec["periods"][per]["half_spread_sensitivity"] = {
                    f"{s:g}": _evaluate_scenarios(inp, W3, div, {"x": {**MK_SCENARIOS[MK_PRIMARY], "half_spread_bp": s}})["x"] for s in MK_SPREAD_SENSITIVITY}
            if per == "test":
                p = rec["periods"][per]
                p["bar"] = MK_BAR_TEST
                p["clears_bar"] = bool(sc[MK_PRIMARY]["sharpe"] >= MK_BAR_TEST)
                p["control_p95"], p["control_draws"], p["beats_control"] = None, 0, False
                if p["clears_bar"] and draws > 0:
                    S = _random_schedules(len(L["longs"]), len(L["shorts"]), draws, MK_CONTROL_SEED)
                    c = _control_sharpes(inp, S, div, MK_SCENARIOS[MK_PRIMARY])
                    p["control_p95"], p["control_draws"] = float(np.percentile(c, 95)), int(draws)
                    p["beats_control"] = bool(sc[MK_PRIMARY]["sharpe"] > p["control_p95"])
        t = rec["periods"].get("test", {})
        rec["verdict"] = "PASSES_DEVELOPMENT" if t.get("available") and t.get("clears_bar") and t.get("beats_control") else "FAIL"
        res["books"][book] = rec
    res["passes_development"] = any(b["verdict"] == "PASSES_DEVELOPMENT" for b in res["books"].values())
    return res


def run_lead_lag_maker(data_root: Path, *, draws: int = 0, max_coins: Optional[int] = None, date_range: Optional[Tuple[str, str]] = None,
                       spread_sensitivity: bool = True) -> Dict[str, Any]:
    """Cluster C243 (k = 3, H = 6, as `lead_lag_maker_study` fixed them on build) on the maker kernel, on build and test. `draws` is unused for
    the verdict: a book below the bar fails, and none of C243's scenarios has cleared it."""
    from . import lead_lag_maker_study as lms
    root = Path(data_root)
    res: Dict[str, Any] = {"periods": {}, "k": lms.K, "hold": lms.HOLD}
    for per in MK_PERIODS:
        data, _ = lms.load_period(root, per)
        if max_coins:
            data = {c: data[c] for c in sorted(data)[: max_coins] if c in data} | {"BTC": data["BTC"]}
        if date_range is not None and per == "test":
            data = {c: v.loc[date_range[0]:date_range[1]] for c, v in data.items()}
        alts = sorted(c for c in data if c != "BTC")
        rates = {c: lms.load_funding(root, c) for c in alts}
        P = lms.prepare(data, None, rates)
        Wt = lms.weights(P)
        idx = Wt.index
        held = Wt.shift(1).fillna(0.0)
        coins = list(Wt.columns)
        inp = {"idx": idx, "O": _stack({c: data[c]["open"] for c in coins}, coins, idx), "H": _stack({c: data[c]["high"] for c in coins}, coins, idx),
               "L": _stack({c: data[c]["low"] for c in coins}, coins, idx), "C": _stack({c: data[c]["close"] for c in coins}, coins, idx),
               "days": pd.date_range(P.first.floor("D"), P.opn.index.max().floor("D"), freq="D")}
        opn = P.opn[coins]
        inp["R"] = (opn.shift(-1) / opn - 1).fillna(0.0).to_numpy(dtype=float)
        inp["F"] = funding_matrix(idx, coins, rates)
        W3 = held.to_numpy(dtype=float)[:, None, :]
        sc = _evaluate_scenarios(inp, W3, None, MK_SCENARIOS, "settlement")
        ref = lms.daily(P, Wt, MK_TAKER_BP)
        tk = _net_series(maker_kernel(inp["O"], inp["H"], inp["L"], inp["C"], inp["R"], inp["F"], W3, **MK_SCENARIOS["taker"]), 0, idx, inp["days"], None, "settlement")
        rec: Dict[str, Any] = {"available": True, "alts": len(coins), "bars": int(len(idx)), "scenarios": sc,
                               "reproduces_c243_taker": bool(len(ref) == len(tk) and np.allclose(ref.to_numpy(), tk.to_numpy(), atol=1e-12)),
                               "max_abs_daily_diff_vs_c243": float(np.max(np.abs(ref.reindex(tk.index).to_numpy() - tk.to_numpy()))) if len(tk) else None}
        if spread_sensitivity:
            rec["half_spread_sensitivity"] = {f"{s:g}": _evaluate_scenarios(inp, W3, None, {"x": {**MK_SCENARIOS[MK_PRIMARY], "half_spread_bp": s}},
                                                                                    "settlement")["x"] for s in MK_SPREAD_SENSITIVITY}
        if per == "test":
            rec["bar"] = MK_BAR_TEST
            rec["clears_bar"] = bool(sc[MK_PRIMARY]["sharpe"] >= MK_BAR_TEST)
        res["periods"][per] = rec
    t = res["periods"].get("test", {})
    res["verdict"] = "PASSES_DEVELOPMENT_NEEDS_CONTROL" if t.get("clears_bar") else "FAIL"
    res["passes_development"] = bool(t.get("clears_bar"))
    return res


# ================================================================================================ item 9: VENUE re-triage
# docs/idea_triage.csv (written 2026-11-21): the VENUE class waited on an account, a server or a data feed. The owner decisions of 2026-11-28
# and the work merged since moved some of them. Routing, not scoring: nothing here re-scores an old result with a looser bar, and a family
# whose own measured result was negative stays negative (docs/VENUE_AND_COST_RETRIAGE_2026-11-29.md is the prose version of this table).
UNBLOCK_CLASSES: Tuple[str, ...] = ("UNBLOCKED", "UNBLOCKED_BY_OWNER_APPROVAL", "MEASUREMENT_ONLY", "BLOCKED_EXTERNAL", "CLOSED_DIRECTIONAL")
VENUE_ROUTES: Dict[str, Dict[str, Any]] = {
    "kimchi_arb_upbit": {"desk": "H13", "venue": "Upbit KRW vs Binance USDT", "unblock": "MEASUREMENT_ONLY",
                         "approval": "H13 Korea premium and Upbit listings, master strategy section 9",
                         "blockers": ["Upbit KRW account and cross-border KRW settlement (a legal and venue decision, the owner's)"],
                         "next": "record Upbit hourly bars against a USDT reference; register the premium and the listing pop as one study"},
    "product_yield_hedged": {"desk": "R2", "venue": "R1 rate map: Aave, Morpho, Kamino, Earn APRs vs perp funding", "unblock": "UNBLOCKED",
                             "approval": "R1 recorder is the owner-approved route (2026-11-28); paper only",
                             "blockers": ["Binance Earn or Launchpool account for any traded leg (being opened)"],
                             "next": "fold the four names into the R1 table; one R2 registration after two weeks of R1"},
    "delist_basis_binance": {"desk": "H10", "venue": "Binance spot delist vs HL perp", "unblock": "MEASUREMENT_ONLY",
                             "approval": "H10 delisting announcements, master strategy section 9",
                             "blockers": ["Binance spot and futures account for the basis legs (being opened)"],
                             "next": "register H10 as the spot-delist versus HL-perp form once the notice recorder has events"},
    "stable_peg": {"desk": "I2", "venue": "HL spot USDT0/USDC", "unblock": "UNBLOCKED", "approval": "I2 depeg with redemption, no account needed",
                   "blockers": [], "next": "record USDT0/USDC on HL spot; register depeg-with-redemption"},
    "staked_discount": {"desk": "I2", "venue": "HyperEVM LSTs (kHYPE, stHYPE), read-only", "unblock": "UNBLOCKED",
                        "approval": "keeper stack reads HyperEVM with no account", "blockers": [],
                        "next": "record LST price against underlying NAV; register on enough discount episodes"},
    "token_migration": {"desk": "H15", "venue": "Binance spot and the swap contract", "unblock": "MEASUREMENT_ONLY",
                        "approval": "H15 cross-chain and on-chain gaps", "blockers": ["Binance spot account for the traded form"],
                        "next": "build the dated announcement list first; register after 10 or more events"},
    "binance_spot_basis": {"desk": "H15", "venue": "Binance spot vs perp (a data column for cross_venue)", "unblock": "CLOSED_DIRECTIONAL",
                           "approval": "directional basis-flip form dead (C203, C205, C206)", "blockers": ["Bybit and OKX archives via the Tokyo VPS for the cross_venue column"],
                           "next": "no new registration: a data column for cross_venue and H5-H7"},
    "okx_binance_gap": {"desk": "H15", "venue": "OKX vs Binance (cross_venue 270, venue_twins 272)", "unblock": "BLOCKED_EXTERNAL",
                        "approval": "Tokyo VPS approved in principle 2026-11-28",
                        "blockers": ["counsel's written answer that the owner may use OKX and Bybit (their DNS is sinkholed on this PC and never routed around, by a server or otherwise)", "an OKX account to trade it"],
                        "next": "after counsel clears eligibility, run scripts/fetch_bybit_okx_archives.py where the owner may legally use Bybit/OKX; check same-instrument identity first"},
    "cfd_triple_swap": {"desk": "MT5 demo", "venue": "IC Markets MT5 demo account", "unblock": "UNBLOCKED_BY_OWNER_APPROVAL",
                        "approval": "owner decision 2026-11-28: MT5 demo trading allowed (live MT5 stays read-only)",
                        "blockers": ["a free IC Markets demo account, opened by the owner"],
                        "next": "verify the swap weekday and hour from the demo symbol specification; one demo forward record"},
}


def read_idea_triage(path: Path) -> List[Dict[str, str]]:
    with Path(path).open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def retriage_venue_families(rows: Sequence[Mapping[str, str]]) -> Dict[str, Any]:
    """Item 9. Every `VENUE`-class row of the triage table routed through VENUE_ROUTES. A family with no route is UNROUTED and counts as blocked:
    nothing here guesses a desk. Entries = the row itself plus its n_duplicates."""
    fams: List[Dict[str, Any]] = []
    for r in rows:
        if str(r.get("class", "")).strip() != "VENUE":
            continue
        fam = str(r.get("family", "")).strip()
        try:
            dup = int(str(r.get("n_duplicates") or "0").strip() or 0)
        except ValueError:
            dup = 0
        names = [n for n in str(r.get("source_names", "")).split(";") if n.strip()]
        route = VENUE_ROUTES.get(fam)
        fams.append({"family": fam, "names": len(names), "entries": 1 + max(dup, 0), "routed": route is not None,
                     "desk": route["desk"] if route else None, "venue": route["venue"] if route else None,
                     "unblock": route["unblock"] if route else "BLOCKED_EXTERNAL", "approval": route["approval"] if route else None,
                     "external_blockers": list(route["blockers"]) if route else ["no route: the family is not in the 2026-11-29 routing table"],
                     "next_step": route["next"] if route else None})
    by_class = {k: {"families": sum(1 for f in fams if f["unblock"] == k), "entries": sum(f["entries"] for f in fams if f["unblock"] == k)} for k in UNBLOCK_CLASSES}
    unblocked = [f for f in fams if f["unblock"] in ("UNBLOCKED", "UNBLOCKED_BY_OWNER_APPROVAL")]
    return {"venue_families": len(fams), "venue_names": sum(f["names"] for f in fams), "venue_entries": sum(f["entries"] for f in fams),
            "all_routed": all(f["routed"] for f in fams) and bool(fams), "by_class": by_class,
            "unblocked_families": len(unblocked), "unblocked_entries": sum(f["entries"] for f in unblocked),
            "measurement_only_families": by_class["MEASUREMENT_ONLY"]["families"], "still_blocked_families": by_class["BLOCKED_EXTERNAL"]["families"],
            "closed_directional_families": by_class["CLOSED_DIRECTIONAL"]["families"],
            "desks": sorted({f["desk"] for f in fams if f["desk"]}), "families": sorted(fams, key=lambda f: f["family"]),
            "external_blockers_open": sorted({b for f in fams for b in f["external_blockers"]})}


# ================================================================================================ item 10a: rotation_calm and the spot identity guard
SPOT_MAX_QUOTE_MOVE = Decimal("0.50")           # a stable spot quote that moves this far between two reads is not the instrument it was
ROTATION_JUMP = Decimal("-0.05")
ROTATION_SPIKE = Decimal("0.05")
_ROTATION_FILES = ("state/fund/hl_shadow/rotation_calm_daily.parquet", "state/fund/hl_shadow_before_fix45/rotation_calm_daily.parquet")
_SPOT_PIN = "state/fund/hl_shadow/spot_identity.json"


def _meta_index(meta: Any, which: str) -> Tuple[Dict[int, Mapping[str, Any]], Dict[int, Mapping[str, Any]], List[str]]:
    """({token index: token}, {market index: market}, problems) of one spotMeta. Any malformed part is a problem, never a guess."""
    probs: List[str] = []
    toks: Dict[int, Mapping[str, Any]] = {}
    mkts: Dict[int, Mapping[str, Any]] = {}
    if not isinstance(meta, Mapping) or not isinstance(meta.get("tokens"), list) or not isinstance(meta.get("universe"), list):
        return toks, mkts, [f"MALFORMED_{which}_META"]
    for t in meta["tokens"]:
        if (not isinstance(t, Mapping) or isinstance(t.get("index"), bool) or not isinstance(t.get("index"), int) or not isinstance(t.get("name"), str)
                or not t["name"] or t["index"] in toks):
            probs.append(f"MALFORMED_{which}_TOKEN")
            continue
        toks[t["index"]] = t
    for u in meta["universe"]:
        pair = u.get("tokens") if isinstance(u, Mapping) else None
        if (not isinstance(u, Mapping) or isinstance(u.get("index"), bool) or not isinstance(u.get("index"), int) or not isinstance(u.get("name"), str)
                or not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(x, int) and not isinstance(x, bool) for x in pair)
                or u["index"] in mkts):
            probs.append(f"MALFORMED_{which}_MARKET")
            continue
        mkts[u["index"]] = u
    return toks, mkts, probs


def verify_spot_market_identity(prev_meta: Any, curr_meta: Any, *, prev_px: Any = None, curr_px: Any = None,
                                max_quote_move: Any = SPOT_MAX_QUOTE_MOVE) -> Dict[str, Any]:
    """Fail-closed guard for a spot series (rotation_calm's `spot_markets` leg): is every instrument in `prev_meta` (a Hyperliquid `spotMeta`
    read earlier) still the same instrument in `curr_meta`? Blocking: either meta malformed; a token gone, renamed, or with a changed
    tokenId or index; a token that lost `isCanonical`; a token name that now names several tokens; a market gone, renamed or re-pointed at a
    different token pair; the same token pair now at another market index (a renumbering); a quote that is missing, non-positive, not finite or
    moved more than `max_quote_move` between the two reads (when prices are given: both or neither). Advisory: a market added, a non-canonical
    token. Never raises on bad meta or a bad price: it returns ok False. Pure, no clock, no I/O."""
    blocking: List[str] = []
    advisory: List[str] = []
    pt, pm, pp = _meta_index(prev_meta, "PREV")
    ct, cm, cp = _meta_index(curr_meta, "CURR")
    blocking += pp + cp
    if pp or cp:
        return {"ok": False, "blocking": sorted(set(blocking)), "advisory": [], "tokens_checked": len(pt), "markets_checked": len(pm)}
    names: Dict[str, int] = {}
    for t in ct.values():
        names[t["name"]] = names.get(t["name"], 0) + 1
    for name, k in sorted(names.items()):
        if k > 1:
            blocking.append(f"DUPLICATE_TOKEN_NAME:{name}")
    for i, t in sorted(pt.items()):
        c = ct.get(i)
        if c is None:
            blocking.append(f"TOKEN_REMOVED:{t['name']}@{i}")
            continue
        if c["name"] != t["name"]:
            blocking.append(f"TOKEN_RENAMED:{t['name']}->{c['name']}@{i}")
        if t.get("tokenId") and c.get("tokenId") and t["tokenId"] != c["tokenId"]:
            blocking.append(f"TOKEN_ID_CHANGED:{t['name']}")
        if t.get("isCanonical") is True and c.get("isCanonical") is not True:
            blocking.append(f"TOKEN_LOST_CANONICAL:{t['name']}")
    prev_pairs = {tuple(m["tokens"]): i for i, m in pm.items()}
    curr_pairs = {tuple(m["tokens"]): i for i, m in cm.items()}
    for i, m in sorted(pm.items()):
        c = cm.get(i)
        if c is None:
            blocking.append(f"MARKET_REMOVED:{m['name']}@{i}")
            continue
        if c["name"] != m["name"] or list(c["tokens"]) != list(m["tokens"]):
            blocking.append(f"MARKET_REPOINTED:{m['name']}@{i}")
        moved = curr_pairs.get(tuple(m["tokens"]))
        if moved is not None and moved != i:
            blocking.append(f"MARKET_INDEX_MOVED:{m['name']}:{i}->{moved}")
    for i, m in sorted(cm.items()):
        if i not in pm and tuple(m["tokens"]) not in prev_pairs:
            advisory.append(f"MARKET_ADDED:{m['name']}@{i}")
    for i, t in sorted(ct.items()):
        if t.get("isCanonical") is False:
            advisory.append(f"NON_CANONICAL_TOKEN:{t['name']}")
    if (prev_px is None) != (curr_px is None):
        blocking.append("QUOTE_INCOMPLETE")
    elif prev_px is not None:
        try:
            a, b, lim = D(prev_px, "prev_px"), D(curr_px, "curr_px"), D(max_quote_move, "max_quote_move")
            if a <= 0 or b <= 0 or lim <= 0:
                blocking.append("BAD_QUOTE")
            elif abs(b / a - 1) > lim:
                blocking.append("QUOTE_JUMP")
        except (ClosureError, InvalidOperation):
            blocking.append("BAD_QUOTE")
    return {"ok": not blocking, "blocking": sorted(set(blocking)), "advisory": sorted(set(advisory)), "tokens_checked": len(pt), "markets_checked": len(pm)}


def audit_rotation_series(days: Sequence[str], values: Sequence[Any], jump: Any = ROTATION_JUMP, spike: Any = ROTATION_SPIKE) -> Dict[str, Any]:
    """Pure forensic read of a daily net-return series: every single-day move at or below `jump` (an adverse day, -5 % by default) and every day
    at or above `spike` (+5 %: a sleeve that holds a hedged book does not earn that, so it is as suspect as the loss). A value that is not a
    finite number is an unreadable day. Compounded totals with and without the flagged days. Nothing is restated."""
    jmp, spk = D(jump, "jump"), D(spike, "spike")
    if len(days) != len(values):
        raise ClosureError("days and values differ in length")
    rows: List[Tuple[str, Decimal]] = []
    unreadable: List[str] = []
    for day, v in zip(days, values):
        try:
            rows.append((str(day), D(repr(v) if isinstance(v, float) else v, "net")))
        except ClosureError:
            unreadable.append(str(day))
    adverse = [(d, v) for d, v in rows if v <= jmp]
    positive = [(d, v) for d, v in rows if v >= spk]
    flagged = {d for d, _ in adverse} | {d for d, _ in positive}
    with localcontext(_CTX):
        def comp(sel: Iterable[Tuple[str, Decimal]]) -> Decimal:
            e = _ONE
            for _, v in sel:
                e *= 1 + v
            return e - 1
        absv = sorted(abs(v) for _, v in rows)
        med = (absv[len(absv) // 2] if len(absv) % 2 else (absv[len(absv) // 2 - 1] + absv[len(absv) // 2]) / 2) if absv else None
        mx = max(absv) if absv else None
        return {"days": len(rows), "unreadable_days": unreadable, "jump_limit": jmp, "spike_limit": spk,
                "adverse_jumps": [{"day": d, "net": v, "x_median_abs_day": (v.copy_abs() / med if med else None)} for d, v in adverse],
                "positive_outliers": [{"day": d, "net": v, "x_median_abs_day": (v.copy_abs() / med if med else None)} for d, v in positive],
                "median_abs_day": med, "max_abs_day": mx, "compounded_all_days": comp(rows), "compounded_excluding_flagged": comp((d, v) for d, v in rows if d not in flagged),
                "series_poisoned": bool(adverse or positive or unreadable)}


def forensic_audit_rotation_calm(roots: Sequence[Path]) -> Dict[str, Any]:
    """Item 10a, read-only: the stored daily series (and its `before_fix45` twin), the single-day jumps, the agreement of the two files, and
    whether a spot identity pin exists. The -12.25 % day of 2026-11-20 is a recorded fact (a real -99.86 % depeg of the non-canonical spot
    token XMR1, docs/AGENT_HANDOFF.md W23-C #10 S10); this audit finds what the record still holds."""
    cur_p, old_p = (locate(r, roots) for r in _ROTATION_FILES)
    out: Dict[str, Any] = {"series_found": cur_p is not None, "before_fix45_found": old_p is not None, "known_cause_2026_11_20": {
        "day": "2026-11-20", "token": "XMR1", "depeg_pct": "-99.86", "non_canonical_spot_token": True, "source": "docs/AGENT_HANDOFF.md W23-C #10 S10"}}
    pin_p = locate(_SPOT_PIN, roots)
    out["spot_identity_pin_present"] = pin_p is not None
    if pin_p is not None:
        try:
            pin = _read_json(pin_p)
            last = pin.get("last", {}) if isinstance(pin, dict) else {}
            out["spot_identity_pinned_pairs"] = len(pin.get("pinned", {})) if isinstance(pin, dict) and isinstance(pin.get("pinned"), dict) else 0
            out["spot_identity_last_blocking"] = len(last.get("blocking", {})) if isinstance(last, dict) else None
        except (OSError, ValueError):
            out["spot_identity_pin_readable"] = False
    if cur_p is None:
        out["status"] = "DATA_UNAVAILABLE"
        return out
    cur = pd.read_parquet(cur_p)
    col = "net" if "net" in cur.columns else cur.columns[0]
    audit = audit_rotation_series([str(i.date()) for i in cur.index], [float(x) if pd.notna(x) else None for x in cur[col]])
    out.update(audit)
    if old_p is not None:
        old = pd.read_parquet(old_p)
        both = cur[col].dropna().index.intersection(old[old.columns[0]].dropna().index)
        diff = (cur.loc[both, col].astype(float) - old.loc[both, old.columns[0]].astype(float)).abs() if len(both) else pd.Series(dtype=float)
        out["before_fix45_overlap_days"] = int(len(both))
        out["before_fix45_max_abs_diff"] = float(diff.max()) if len(diff) else None
        out["before_fix45_agrees_on_overlap"] = bool(len(diff) and diff.max() < 1e-12)
    known = {"2026-11-20"}
    out["unexplained_flagged_days"] = sorted(({a["day"] for a in audit["adverse_jumps"]} | {p["day"] for p in audit["positive_outliers"]}) - known)
    out["status"] = "SERIES_POISONED_RESTART_OPEN" if audit["series_poisoned"] else "SERIES_CLEAN"
    out["restart_note"] = ("The stored days are NOT restated here and rotation_calm's forward record is not restarted: both are state actions on the PC "
                           "(owner), not this module's. Until then no rotation_calm statistic from this file is evidence, up or down.")
    return out


# ================================================================================================ item 10b: S20 (statarb_band) audit
def audit_statarb_s20(roots: Sequence[Path]) -> Dict[str, Any]:
    """S20 as it stands: the fix lives in `apex/statarb_band.py` (judge runs the same controls on any window; a control that never ran is NaN and
    fails every bar; a report says how many ran). This reads the newest on-disk reading with a holdout and says whether ITS controls ran. The
    once-only marker `reports/statarb_band_holdouts_opened.txt` is never opened for writing and the holdout is never judged again."""
    from . import statarb_band as sb
    nan = float("nan")
    good = {"sharpe": 1.0, "late": 1.0, "double_cost": 1.0, "control_mean": -0.5, "glide_no_band_sharpe": 0.0, "recorded_87_sharpe": 0.0}
    out: Dict[str, Any] = {
        "fail_closed_without_controls": bool(not sb.passes_dev({**good, "control_mean": nan}) and not sb.passes_hold({**good, "control_mean": nan})),
        "controls_read_with_controls": bool(sb.passes_dev(good) and sb.passes_hold(good)),
        "symmetric_report_accepted": bool(sb.audit_control_symmetry({"development": {"sharpe": 1.0, "controls_run": 20, "control_seed": 85},
                                                                     "holdout": {"sharpe": 1.0, "controls_run": 20, "control_seed": 85}})["symmetric"]),
        "asymmetric_report_rejected": bool(not sb.audit_control_symmetry({"development": {"sharpe": 1.0, "controls_run": 20, "control_seed": 85},
                                                                          "holdout": {"sharpe": 1.0}})["symmetric"]),
        "control_runs_default": int(sb.CONTROL_RUNS), "control_seed": int(sb.CONTROL_SEED)}
    marker = locate("reports/statarb_band_holdouts_opened.txt", roots)
    out["holdout_marker_present"] = marker is not None
    reps = sorted(p for r in roots for p in (Path(r) / "reports").glob("statarb_band_2*.json")) if any((Path(r) / "reports").is_dir() for r in roots) else []
    withh = []
    for p in reps:
        try:
            d = _read_json(p)
        except (OSError, ValueError):
            continue
        if isinstance(d.get("holdout"), dict) and "sharpe" in d["holdout"]:
            withh.append(d)
    if withh:
        d = withh[-1]
        h, dv = d["holdout"], d.get("development", {})
        from .hl_more import final_verdict
        out.update(legacy_report_found=True, legacy_holdout_controls_never_ran=bool(sb.legacy_controls_never_ran(h)),
                   legacy_development_sharpe=dv.get("sharpe"), legacy_holdout_sharpe=h.get("sharpe"), legacy_recorded_verdict=d.get("verdict"),
                   legacy_verdict_recomputed=final_verdict(bool(dv.get("passes")), h), legacy_symmetric=bool(sb.audit_control_symmetry(d)["symmetric"]))
    else:
        out["legacy_report_found"] = False
    out["verdict"] = ("S20_CLOSED_IN_CODE_LEGACY_HOLDOUT_UNREPLAYABLE" if out["legacy_report_found"] and out["legacy_holdout_controls_never_ran"]
                      else "S20_CLOSED_IN_CODE")
    out["note"] = ("The 2026-11-21 holdout reading (development 0.82, holdout -2.33) ran no controls. They cannot be backfilled without opening the "
                   "holdout a second time, so that reading stays what it was recorded as: FAILS HOLDOUT, parked. New runs run the same controls on both windows.")
    return out


# ================================================================================================ the scoreboard
def _flags(path: Optional[Path]) -> Dict[str, Any]:
    """Top-level PAPER_SHADOW_ONLY / LIVE_ORDER_CAPABLE of a module, read with `ast` (nothing is imported or run)."""
    import ast
    out: Dict[str, Any] = {"present": path is not None, "paper_shadow_only": None, "live_order_capable": None}
    if path is None:
        return out
    try:
        for node in ast.parse(Path(path).read_text(encoding="utf-8")).body:
            tgts, val = ([node.target], node.value) if isinstance(node, ast.AnnAssign) else (node.targets, node.value) if isinstance(node, ast.Assign) else ([], None)
            for t in tgts:
                if isinstance(t, ast.Name) and t.id in ("PAPER_SHADOW_ONLY", "LIVE_ORDER_CAPABLE") and isinstance(val, ast.Constant):
                    out["paper_shadow_only" if t.id == "PAPER_SHADOW_ONLY" else "live_order_capable"] = val.value
    except (OSError, SyntaxError):
        pass
    return out


def _has_text(rel: str, needle: str, roots: Sequence[Path]) -> bool:
    p = locate(rel, roots)
    try:
        return p is not None and needle in p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def registry_trials(roots: Sequence[Path]) -> Optional[int]:
    """`REGISTRY_TRIALS` as written in apex/trials.py (read with ast, never imported or changed)."""
    import ast
    p = locate("apex/trials.py", roots)
    try:
        for node in ast.parse(p.read_text(encoding="utf-8")).body if p else []:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "REGISTRY_TRIALS" for t in node.targets):
                v = ast.literal_eval(node.value)
                return v if isinstance(v, int) and not isinstance(v, bool) else None
    except (OSError, SyntaxError, ValueError):
        pass
    return None


def _item(item_id: str, name: str, desk: str, status: str, verdict: str, **detail: Any) -> Dict[str, Any]:
    return {"id": item_id, "name": name, "desk": desk, "status": status, "verdict": verdict, **detail}


def _side_view(st: Mapping[str, Any]) -> Dict[str, Any]:
    return {"trades": int(st["events"]), "signals_before_o4_veto": int(st["events_before_veto"]), "signals_after_o4_veto": int(st["events_after_veto"]),
            "o4_vetoed_share": num((st["events_before_veto"] - st["events_after_veto"]) / st["events_before_veto"], 4) if st["events_before_veto"] else None,
            "sharpe": num(st["sharpe"], 3), "bar": num(st["bar"], 2),
            "mean_net_bp": num(st["mean_net_bp"], 2), "mean_gross_bp": num(st["mean_gross_bp"], 2), "t_net": num(st["t_net"], 2), "hit_rate": num(st["hit_rate"], 3),
            "max_dd_pct": num(st["max_dd_pct"], 2), "clears_bar": bool(st["clears_bar"]), "control_draws": int(st["control_draws"]),
            "control_p95": num(st["control_p95"], 3), "beats_control": bool(st["beats_control"]), "passes": bool(st["passes"])}


def _scenario_view(s: Mapping[str, Any]) -> Dict[str, Any]:
    return {"fill": s["fill"], "fee_bp": num(s["fee_bp"], 2), "half_spread_bp": num(s["half_spread_bp"], 2), "sharpe": num(s["sharpe"], 3),
            "ann_return_pct": num(s["ann_return_pct"], 2), "fee_drag_bp_per_day": num(s["fee_drag_bp_per_day"], 3), "effective_fee_bp_per_side": num(s["effective_fee_bp_per_side"], 3),
            "entry_fill_rate": num(s["entry_fill_rate"], 4), "forced_exit_share": num(s["forced_exit_share"], 4), "adverse_selection_bp": num(s["adverse_selection_bp"], 3),
            "markout_filled_bp": num(s["markout_filled_bp"], 3)}


def closure_item_6(roots: Sequence[Path], *, run_real_data: bool, draws: int, max_coins: Optional[int], date_range: Optional[Tuple[str, str]],
                   proof_cut: str = "2023-08-01") -> Dict[str, Any]:
    data_root = locate("data/lab/build", roots)
    base = _item("6", "cascade_follow (O2, inverse of C244)", "O2/O4 liquidation desk", "DATA_UNAVAILABLE", "NOT_RUN",
                 rule={"z": num(CF_Z, 1), "m": num(CF_M, 1), "hold_bars": CF_HOLD, "stop_range_multiple": "2.0", "costs": "4.5 bp a side + 10 bp entry slippage + funding",
                       "o4_wick_recovery": num(CF_O4_RECOVERY, 2), "variants": 1, "magnet_in_replay": False,
                       "magnet": {"max_distance_pct": str(CF_MAGNET_MAX_DISTANCE), "min_notional_usd": str(CF_MAGNET_MIN_NOTIONAL)}},
                 development_only=True, y2026_read=False, holdout_opened=False)
    if not run_real_data or data_root is None or locate("data/lab/test", roots) is None:
        base["note"] = "no local data/lab, or the real-data run was switched off: nothing is claimed about the follow rule's P&L"
        return base
    root = data_root.parent.parent
    res = run_cascade_follow(root, draws=draws, max_coins=max_coins, date_range=date_range)
    proof: Dict[str, Any] = {"available": False}
    try:
        from . import lead_lag_maker_study as lms
        data, _ = lms.load_period(root, "test")
        coins = sorted(data)[: max_coins] if max_coins else sorted(data)
        bars = {c: data[c] if date_range is None else data[c].loc[date_range[0]:date_range[1]] for c in coins}
        rates = {c: lms.load_funding(root, c) for c in coins}
        cut = pd.Timestamp(proof_cut) if date_range is None else pd.Timestamp(date_range[0]) + (pd.Timestamp(date_range[1]) - pd.Timestamp(date_range[0])) / 2
        proof = {"available": True, **causality_proof(bars, rates, cut)}
    except (OSError, KeyError, ValueError):
        proof = {"available": False}
    per = {p: ({"available": False} if not v.get("available") else {"available": True, "coins": v["coins"], "first": v["first"][:10], "last": v["last"][:10],
                                                                       "sides": {n: _side_view(s) for n, s in v["sides"].items()}}) for p, v in res["periods"].items()}
    status = ("DEVELOPMENT_PASS_NOT_PROMOTABLE" if res["passes_development"] else "DEVELOPMENT_FAIL") if res["all_periods_available"] else "DATA_UNAVAILABLE"
    base.update(status=status, verdict=("FAIL" if status == "DEVELOPMENT_FAIL" else "PASS_DEVELOPMENT_ONLY" if status.startswith("DEVELOPMENT_PASS") else "NOT_RUN"),
                periods=per, sides_pass={k: bool(v) for k, v in res["sides_pass"].items()}, causality=proof,
                promotion_path="a development pass is never a promotion: judged only on its registered holdout and the forward record")
    return base


def closure_item_7(roots: Sequence[Path], *, run_real_data: bool, draws: int, max_coins: Optional[int], date_range: Optional[Tuple[str, str]]) -> Dict[str, Any]:
    data_root = locate("data/lab/build", roots)
    base = _item("7", "maker-only re-runs: hour_season (241) and lead_lag (C243)", "Execution alpha", "DATA_UNAVAILABLE", "NOT_RUN",
                 model={"fill": "bar_queue: strict trade-through at open -/+ half-spread, forced taker exit when a post-only exit does not fill",
                        "maker_fee_bp": num(MK_MAKER_BP, 2), "taker_fee_bp": num(MK_TAKER_BP, 2), "half_spread_bp": num(MK_HALF_SPREAD_BP, 2),
                        "zero_fee_scenario_bp": num(MK_VIP_MAKER_BP, 2), "fee_only_upper_bound": "maker_upper_bound (every order fills at the open)"},
                 development_only=True, y2026_read=False, holdout_opened=False)
    if not run_real_data or data_root is None or locate("data/lab/test", roots) is None:
        base["note"] = "no local data/lab, or the real-data run was switched off: nothing is claimed about either rule's P&L"
        return base
    root = data_root.parent.parent
    hsr = run_hour_season_maker(root, draws=draws, max_coins=max_coins, date_range=date_range)
    llr = run_lead_lag_maker(root, max_coins=max_coins, date_range=date_range)
    books: Dict[str, Any] = {}
    for book, b in hsr["books"].items():
        t = b["periods"].get("test", {}) if "periods" in b else {}
        books[book] = {"hours_long": b.get("longs"), "hours_short": b.get("shorts"), "verdict": b["verdict"],
                       "test": None if not t.get("available") else {"scenarios": {k: _scenario_view(v) for k, v in t["scenarios"].items()}, "bar": num(t["bar"], 2),
                                                                    "clears_bar": t["clears_bar"], "control_draws": t["control_draws"], "control_p95": num(t["control_p95"], 3),
                                                                    "beats_control": t["beats_control"], "reproduces_hour_season": t["reproduces_hour_season"],
                                                                    "half_spread_sensitivity": {k: num(v["sharpe"], 3) for k, v in t.get("half_spread_sensitivity", {}).items()}}}
    lt = llr["periods"].get("test", {})
    ll_view = {"k": num(llr["k"], 1), "hold_bars": int(llr["hold"]), "verdict": llr["verdict"],
               "test": None if not lt else {"scenarios": {k: _scenario_view(v) for k, v in lt["scenarios"].items()}, "bar": num(lt["bar"], 2), "clears_bar": lt["clears_bar"],
                                            "reproduces_c243_taker": lt["reproduces_c243_taker"],
                                            "half_spread_sensitivity": {k: num(v["sharpe"], 3) for k, v in lt.get("half_spread_sensitivity", {}).items()}}}
    passes = hsr["passes_development"] or llr["passes_development"]
    base.update(status="DEVELOPMENT_PASS_NOT_PROMOTABLE" if passes else "DEVELOPMENT_FAIL", verdict="PASS_DEVELOPMENT_ONLY" if passes else "FAIL",
                hour_season=books, lead_lag=ll_view,
                prior_fee_only_result="apex/lead_lag_maker_study.py (2026-11-29): FAIL 1 of 8, break-even 4.44 bp a side on test, negative on y2026")
    return base


def build_snapshot(*, now_ms: int, roots: Optional[Sequence[Path]] = None, run_real_data: bool = True, draws: int = 40, max_coins: Optional[int] = None,
                   date_range: Optional[Tuple[str, str]] = None, fade_records: Any = None) -> Dict[str, Any]:
    """The whole closure scoreboard. `now_ms` is the caller's clock (no wall-clock read here). Every number is a decimal string, a count or a
    bool; `snapshot_sha256` covers the document and `verify_sweep_14c_snapshot` recomputes it."""
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ClosureError("now_ms must be a non-negative int")
    rts = list(roots) if roots is not None else discover_roots()
    items: List[Dict[str, Any]] = []

    # 1 carry_sameday
    flags = _flags(locate("apex/carry_sameday_and_glide_study.py", rts))
    items.append(_item("1", "carry_sameday forward record + server move", "Carry", "BUILT_OWNER_OPEN", "PHASE_A_GATE_BUILT_LIVE_SWITCH_AND_SERVER_OPEN", flags=flags,
                       evidence={"study": flags["present"], "registration": locate("docs/pending/carry_sameday_phase_a_and_seven_tranche.md", rts) is not None},
                       owner_blockers=["Tokyo VPS move (approved in principle 2026-11-28; the owner opens the account)",
                                       "the live carry_sameday switch, only on the owner's go once the Phase-A coverage gate reads READY_FOR_OWNER_LIVE_SWITCH"]))
    # 2 buy_the_breakers
    btb_flags = _flags(locate("apex/buy_the_breakers.py", rts))
    imported: Dict[str, Any] = {"imports": False}
    try:
        from . import buy_the_breakers as btb
        imported = {"imports": True, "name": btb.NAME, "inverse_of": btb.INVERSE_OF, "paper_shadow_only": bool(btb.PAPER_SHADOW_ONLY)}
    except ImportError:
        pass
    rp = locate("reports/buy_the_breakers_holdout.json", rts)
    held: Dict[str, Any] = {"report_found": rp is not None}
    if rp is not None:
        try:
            d = _read_json(rp)
            h = d.get("holdout", {}) if isinstance(d.get("holdout"), dict) else {}
            held.update(holdout_status=d.get("holdout_status"), status=d.get("status"), verdict=d.get("verdict"), events=h.get("events"),
                        mean_net=num(h.get("mean_net"), 6), t=num(h.get("t"), 3), double_cost_mean_net=num(h.get("double_cost_mean_net"), 6),
                        daily_sharpe=num((h.get("daily") or {}).get("sharpe"), 3))
        except (OSError, ValueError):
            held["report_found"] = False
    items.append(_item("2", "buy_the_breakers (inverse of 141)", "Shock desk", "CLOSED_MEASURED_FAIL", "FAIL" if held.get("verdict") in (None, "FAIL") else str(held["verdict"]),
                       flags=btb_flags, module=imported, holdout=held, note="PR #289 measured it on the unopened holdout once and it failed; the holdout is not read again"))
    # 3 fade ramp
    ramp = evaluate_fade_size_ramp(rts, records=fade_records)
    items.append(_item("3", "weekend fade size ramp (7 % -> 25 % -> 50 % -> 100 %)", "Weekend fade",
                       "RAMP_STEP_1_LIVE_FORWARD_RECORD_ACCRUING" if ramp["lane_b_parity"].get("matches_owner_table") else "RAMP_PARITY_UNVERIFIED",
                       "STEP_1_ELIGIBLE_NOW" if ramp["step_1_eligible_now"] else "STEP_0_RECORD_UNREADABLE", ramp=ramp))
    # 4 vol_premium
    vf = _flags(locate("apex/vol_premium_catbond.py", rts))
    items.append(_item("4", "vol_premium wing-hedged cat-bond desk (F07)", "Options", "BUILT_OWNER_OPEN", "OFFLINE_ENGINE_BUILT_REAL_DERIBIT_DATA_OPEN", flags=vf,
                       evidence={"registration": locate("docs/pending/vol_premium_deribit_wing_hedge.md", rts) is not None,
                                 "f07_engine_file_in_checkout": locate("apex/missed_frontiers_f01_f08_engine.py", rts) is not None},
                       owner_blockers=["a Deribit account and real historical wing quotes for the wing-hedged re-registration (Track F #4)"]))
    # 5 stop/throttle
    sf = _flags(locate("apex/stop_throttle_study.py", rts))
    guards = {"never_tighten_atr_stop_floor": _has_text("apex/live/exch_stops.py", "def apply_never_tighten_atr_stop_floor", rts),
              "bocpd_o2_o4_entry_guard": _has_text("apex/live/dynamic.py", "def evaluate_live_bocpd_and_o2_o4_guard", rts)}
    items.append(_item("5", "stop / throttle regime study", "Risk", "STUDY_BUILT_GUARDS_LANDED" if all(guards.values()) else "STUDY_BUILT", "PROMOTION_OF_REGIME_THROTTLE_OPEN",
                       flags=sf, lane_b_guards_pr_365=guards, note="the study is offline; the Lane B guards are opt-in and pure. Promotion and registration in docs/HL_EDGE.md stay the owner's."))
    # 6 cascade_follow, 7 maker-only
    items.append(closure_item_6(rts, run_real_data=run_real_data, draws=draws, max_coins=max_coins, date_range=date_range))
    items.append(closure_item_7(rts, run_real_data=run_real_data, draws=draws, max_coins=max_coins, date_range=date_range))
    # 8 Bybit / OKX
    items.append(_item("8", "Bybit/OKX archive data for cross_venue and funding_exits", "Cross-venue", "BLOCKED_OWNER_VPS", "FETCHER_BUILT_DATA_NOT_FETCHED",
                       evidence={"fetcher": locate("scripts/fetch_bybit_okx_archives.py", rts) is not None, "bybit_data_present": locate("data/bybit", rts) is not None,
                                 "okx_data_present": locate("data/okx", rts) is not None},
                       owner_blockers=["counsel's eligibility answer for Bybit and OKX: their DNS is sinkholed on the PC and is never routed around, by a server or otherwise"]))
    # 9 retriage
    tri = locate("docs/idea_triage.csv", rts)
    if tri is None:
        items.append(_item("9", "re-triage of the VENUE idea families", "Idea mill", "DATA_UNAVAILABLE", "NOT_RUN", note="docs/idea_triage.csv not found"))
    else:
        rt = retriage_venue_families(read_idea_triage(tri))
        items.append(_item("9", "re-triage of the VENUE idea families", "Idea mill", "ROUTED" if rt["all_routed"] else "UNROUTED_FAMILIES_PRESENT",
                           "UNBLOCKED_" + str(rt["unblocked_families"]) + "_OF_" + str(rt["venue_families"]), retriage=rt))
    # 10 rotation_calm + S20
    rc = forensic_audit_rotation_calm(rts)
    s20 = audit_statarb_s20(rts)
    rc_view = {k: v for k, v in rc.items() if k not in ("adverse_jumps", "positive_outliers", "jump_limit", "spike_limit", "median_abs_day", "max_abs_day",
                                                         "compounded_all_days", "compounded_excluding_flagged")}
    rc_view.update(adverse_jumps=[{"day": a["day"], "net": num(a["net"], 6), "x_median_abs_day": num(a["x_median_abs_day"], 1)} for a in rc.get("adverse_jumps", [])],
                   positive_outliers=[{"day": a["day"], "net": num(a["net"], 6), "x_median_abs_day": num(a["x_median_abs_day"], 1)} for a in rc.get("positive_outliers", [])],
                   median_abs_day=num(rc.get("median_abs_day"), 6), max_abs_day=num(rc.get("max_abs_day"), 6),
                   compounded_all_days=num(rc.get("compounded_all_days"), 6), compounded_excluding_flagged=num(rc.get("compounded_excluding_flagged"), 6),
                   before_fix45_max_abs_diff=num(rc.get("before_fix45_max_abs_diff"), 12))
    s20_view = {k: (num(v, 3) if k in ("legacy_development_sharpe", "legacy_holdout_sharpe") else v) for k, v in s20.items()}
    items.append(_item("10", "rotation_calm spot identity + statarb_band S20", "Plumbing", "CODE_GUARDS_LANDED_STATE_RESTART_OPEN", "NO_SLEEVE_KILLED_BY_PLUMBING_FROM_NOW",
                       rotation_calm=rc_view, statarb_band_s20=s20_view,
                       identity_guard={"function": "verify_spot_market_identity", "fail_closed": True,
                                       "blocks": ["token removed/renamed/id changed/lost canonical", "duplicate token name", "market removed/re-pointed/renumbered",
                                                  "quote missing, non-positive or jumped > 50 %"]}))
    # roc_reset (V1)
    rr = locate("reports/roc_reset.json", rts)
    rv: Dict[str, Any] = {"report_found": rr is not None}
    if rr is not None:
        try:
            for name, b in _read_json(rr).get("books", {}).items():
                rv[name] = {"verdict": b.get("verdict"), "holdout_status": b.get("holdout_status"),
                            "development_sharpe": num(((b.get("development") or {}).get("blend") or {}).get("sharpe"), 3)}
        except (OSError, ValueError, AttributeError):
            rv["report_found"] = False
    items.append(_item("roc_reset", "roc_reset (V1)", "ROC reset", "CLOSED_MEASURED_FAIL", "FAILS_HOLDOUT_ON_CRYPTO_BOOK", flags=_flags(locate("apex/roc_reset.py", rts)),
                       books=rv, note="PR #289 measured V1 on real data; the crypto book failed its holdout. MT5 demo and HL xyz universes remain registered, not run."))

    statuses: Dict[str, int] = {}
    for it in items:
        statuses[it["status"]] = statuses.get(it["status"], 0) + 1
    dev = [it for it in items if it["id"] in ("6", "7")]
    doc: Dict[str, Any] = {
        "schema": SCHEMA, "as_of_ms": now_ms, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": VIEWER_SAFE,
        "execution_mode": EXECUTION_MODE, "registry_trials": registry_trials(rts), "items": items, "n_items": len(items),
        "rollup": {"by_status": dict(sorted(statuses.items())), "closed_measured_fail": sum(1 for it in items if it["status"] == "CLOSED_MEASURED_FAIL"),
                   "owner_blocked": sum(1 for it in items if "OWNER" in it["status"]), "development_replays_run": sum(1 for it in dev if it["status"].startswith("DEVELOPMENT")),
                   "development_passes": sum(1 for it in dev if it["status"] == "DEVELOPMENT_PASS_NOT_PROMOTABLE"), "promotions_claimed": 0},
        "data": {"data_root": root_label(locate("data/lab", rts), rts), "state_root": root_label(locate("state", rts), rts), "worktree_discovery": len(rts) > 1,
                 "y2026_read": False, "holdouts_opened_by_this_run": 0, "files_written": 0}}
    doc["snapshot_sha256"] = sha256_of({k: v for k, v in doc.items() if k != "snapshot_sha256"})
    return doc


def verify_sweep_14c_snapshot(doc: Any) -> bool:
    """True only for an untouched snapshot of this schema: the schema string, the viewer-safe and paper-only flags, no float anywhere, ten
    scoreboard items plus roc_reset in order, no promotion claimed, and a `snapshot_sha256` that matches the whole document. Never raises."""
    try:
        if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
            return False
        if doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False or doc.get("viewer_safe") is not True:
            return False
        if _has_float(doc) or not isinstance(doc.get("items"), list) or [i.get("id") for i in doc["items"]] != list(ITEM_ORDER):
            return False
        if doc.get("n_items") != len(doc["items"]) or doc.get("rollup", {}).get("promotions_claimed") != 0:
            return False
        want = doc.get("snapshot_sha256")
        return isinstance(want, str) and hmac.compare_digest(want, sha256_of({k: v for k, v in doc.items() if k != "snapshot_sha256"}))
    except (TypeError, ValueError, AttributeError, KeyError):
        return False


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Wave 40-G: section 14C Top-10 closure scoreboard (research, read-only)")
    ap.add_argument("--out", default=None, help="write the snapshot JSON here (default: print the roll-up only)")
    ap.add_argument("--draws", type=int, default=40, help="random-control draws for a side that clears its bar")
    ap.add_argument("--no-real-data", action="store_true", help="skip the data/lab replays (items 6 and 7)")
    ap.add_argument("--max-coins", type=int, default=None)
    a = ap.parse_args(argv)
    import time
    doc = build_snapshot(now_ms=int(time.time() * 1000), run_real_data=not a.no_real_data, draws=a.draws, max_coins=a.max_coins)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
    print(json.dumps({"rollup": doc["rollup"], "snapshot_sha256": doc["snapshot_sha256"], "verified": verify_sweep_14c_snapshot(doc)}, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

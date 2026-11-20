"""Forward desk: every source that writes its signal down before the outcome, scored on one grid at one bar.

python -m apex.fwd_desk          record, learn and score now, then the table
python -m apex.fwd_desk show     the table from the last score
python -m apex.fwd_desk kronos   the price model's forecast, if due; started detached by the hourly tick (section 58)

Sources (each registered in its own module and in docs/HL_EDGE.md section 43, 2026-11-11):
  wallet   apex/wallet_book.py   ranked_pos, ranked_chg, edge_pos      crypto, held 1, 4 and 24 hours
  model    apex/kronos_fwd.py    k4 held 4 hours, k24 held 24 hours    crypto and builder markets
  learner  apex/tape_learner.py  ridge and gbm, each h held h hours    crypto and builder markets
  declared apex/declared_flow.py twap_ahead, held 1 and 4 hours        crypto (section 47)
The minute timing model (apex/tape_timing.py, section 44) runs from this tick and keeps its own state and verdicts.
Scoring is the tape lab's, unchanged: top fifth against bottom fifth, 7 bp a side, the day as the sample, BOOK and TIMING verdicts read only at
28, 56, 112 and 182 scored days of that signal's own record. The bar stays t 3.9: these 66 reads at four looks, on top of the lab's 832, make
1,096, and 3.9 holds the chance of one false verdict among them all near 5 %. A verdict earns one registered cluster and a paper book, no more.
The learner's hours before 2026-11-11 were predicted after they happened, by models fitted only on hours before each day; they are marked and
count the way the lab's own first six days count.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from . import declared_flow, fresh_flow, desk_books, gate_recorder, kronos_fwd, llm_desk, tape_learner, tape_lab as tl, tape_micro, tape_timing, twap_lifecycle, vault_book, wallet_book

STATE = Path("state/fwd_desk")
KRONOS_LOCK = "running.json"
KRONOS_LOCK_H = 3.0             # a forecast still marked running after 3 hours is taken to have died
KRONOS_LOG = Path("logs/kronos_fwd.log")


def _spawn_kronos() -> int:
    """The forecast takes about 26 minutes on CPU, more than the hourly task can hold with everything else (it was killed at 45 minutes on
    2026-11-11 12:51 UTC). It runs as its own process with no pipe back to the tick, so the tick neither waits for it nor is held open by it."""
    KRONOS_LOG.parent.mkdir(parents=True, exist_ok=True)
    flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    with open(KRONOS_LOG, "a", encoding="utf-8") as log:
        p = subprocess.Popen([sys.executable, "-m", "apex.fwd_desk", "kronos"], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             close_fds=True, creationflags=flags, start_new_session=os.name != "nt")
    return p.pid


def kronos_start(state: Path = kronos_fwd.STATE, now: Optional[pd.Timestamp] = None, spawn=_spawn_kronos) -> dict:
    """Starts the forecast in the background when it is due and none is running. What it forecasts is unchanged (section 43)."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
    if not kronos_fwd.enabled(state):
        return {"status": "off"}
    if not kronos_fwd.due(state, now):
        return {"status": "not due"}
    lock = Path(state) / KRONOS_LOCK
    if lock.exists():
        try:
            j = json.loads(lock.read_text(encoding="utf-8"))
            if now - pd.Timestamp(j["started"]) < pd.Timedelta(hours=KRONOS_LOCK_H):
                return {"status": "running", "pid": j.get("pid"), "since": j["started"]}
        except (ValueError, KeyError):
            pass
    pid = spawn()
    lock.write_text(json.dumps({"pid": pid, "started": str(now)}), encoding="utf-8")
    return {"status": "started", "pid": pid}


def kronos_child(state: Path = kronos_fwd.STATE) -> dict:
    try:
        return kronos_fwd.tick()
    finally:
        (Path(state) / KRONOS_LOCK).unlink(missing_ok=True)
SCORE_EVERY_H = 20.0


def plan(index: pd.DatetimeIndex, p: Optional[Dict[str, pd.DataFrame]] = None) -> List[Tuple[str, str, pd.DataFrame, Tuple[str, ...], Tuple[int, ...], bool]]:
    """(source, signal, frame, universes, holds, read the 1-hour timing cell)."""
    out = []
    for name, f in wallet_book.signals(index).items():
        out.append(("wallet", name, f, ("crypto",), tl.HORIZONS, True))
    if p is not None and len(declared_flow.load()):
        out.append(("declared", "twap_ahead", declared_flow.signal(p), ("crypto",), (1, 4), True))
    k = kronos_fwd.signals(index)
    if k:
        out.append(("model", "k4", k["k4"], tl.UNIVERSES, (4,), True))
        out.append(("model", "k24", k["k24"], tl.UNIVERSES, (24,), False))
    if p is not None and index.max() >= fresh_flow.DEFINED_FROM:
        out.append(("fresh", "fresh_flow", fresh_flow.signal(p), ("crypto",), tl.HORIZONS, True))      # section 56
    if p is not None and index.max() >= vault_book.DEFINED_FROM:
        for name, f in vault_book.signals(p).items():                                                    # section 60
            out.append(("vault", name, f, ("crypto",), tl.HORIZONS, True))
    out += llm_desk.plan_items(index)                                  # HL_EDGE 121: the LLM's daily calls and their random control; [] until one is recorded
    for name, f in tape_learner.signals(index).items():
        h = int(name.split("_")[1])
        out.append(("learner", name, f, tl.UNIVERSES, (h,), h == 1))
    return out


def score(state: Path = STATE, p: Optional[Dict[str, pd.DataFrame]] = None, items: Optional[list] = None) -> dict:
    p = p if p is not None else tl.panel()
    if not p:
        return {"cells": []}
    close, ntl, spread = p["mid_close"], p["ntl"], p["spread_bp"]
    items = items if items is not None else plan(close.index, p)
    cells = []
    for source, name, f, universes, holds, timing in items:
        for u in universes:
            cols = [c for c in close.columns if tl.universe_of(c) == u]
            ok = (ntl[cols] >= tl.MIN_NTL) & spread[cols].notna() & close[cols].notna()
            g = f.reindex(index=close.index, columns=cols).where(ok)
            tc = tl.timing_cell(g, close[cols]) if timing else {}
            for i, h in enumerate(holds):
                cells.append({"source": source, "universe": u, "signal": name, "hold_h": h, **tl.cell(g, close[cols], h), **(tc if i == 0 else {})})
    days = max((c["days"] for c in cells), default=0)
    out = {"scored": str(pd.Timestamp.now(tz="UTC")), "days": days, "look_days": tl.look(days), "next_look": next((c for c in tl.CHECKPOINT_DAYS if c > days), None),
           "t_bar": tl.T_BAR, "cells": cells}
    out["candidates"] = tl.record_verdicts(state, out)
    Path(state).mkdir(parents=True, exist_ok=True)
    (Path(state) / "summary.json").write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    return out


def score_due(state: Path = STATE, now: Optional[pd.Timestamp] = None) -> bool:
    p = Path(state) / "summary.json"
    if not p.exists():
        return True
    now = now or pd.Timestamp.now(tz="UTC")
    return (now - pd.Timestamp(json.loads(p.read_text(encoding="utf-8"))["scored"])).total_seconds() >= SCORE_EVERY_H * 3600


def record() -> dict:
    """The part that cannot be made up later: this hour's wallet positions, and the price model's forecast when one is due."""
    out = {}
    for name, fn in (("wallets", wallet_book.snap), ("twaps", declared_flow.record), ("twap_lifecycle", twap_lifecycle.record), ("gates", gate_recorder.record), ("vaults", vault_book.record), ("model", kronos_start)):
        try:
            r = fn()
            out[name] = r.get("status", r)
        except Exception as e:                                 # one source failing must not cost the other its hour
            out[name] = f"failed: {type(e).__name__}: {e}"[:200]
    return out


def tick(state: Path = STATE) -> dict:
    """For the hourly pass. Recording comes first; learning and scoring read only what is already on disk."""
    out = record()
    out["micro"] = tape_micro.update()["built"]
    try:
        out["fresh"] = fresh_flow.update()["built"]
    except Exception as e:
        out["fresh"] = f"failed: {type(e).__name__}: {e}"[:200]
    out["learner"] = tape_learner.tick()
    try:
        out["books"] = desk_books.tick().get("status")         # the daily paper strategies, section 46
    except Exception as e:
        out["books"] = f"failed: {type(e).__name__}: {e}"[:200]
    try:
        out["timing"] = tape_timing.tick()                     # minutes, section 44; its own state and its own verdicts
    except Exception as e:
        out["timing"] = f"failed: {type(e).__name__}: {e}"[:200]
    if score_due(state):
        s = score(state)
        out.update({"scored_cells": len(s["cells"]), "candidates": len(s.get("candidates", []))})
    return out


def status_lines(state: Path = STATE) -> List[str]:
    lines = [x for x in (wallet_book.status_line(), vault_book.status_line(), fresh_flow.status_line(), declared_flow.status_line(), twap_lifecycle.status_line(), gate_recorder.status_line(), kronos_fwd.status_line(), tape_timing.status_line(), desk_books.status_line(), llm_desk.status_line()) if x]
    p = Path(state) / "summary.json"
    if p.exists():
        s = json.loads(p.read_text(encoding="utf-8"))
        cand = "; ".join(f"{v['signal']} {v['universe']} {v['hold_h']}h {v['kind']}" for v in s.get("candidates", []))
        by = {}
        for c in s["cells"]:
            by[c["source"]] = max(by.get(c["source"], 0), c["days"])
        lines.append("Forward desk: scored days " + ", ".join(f"{k} {v}" for k, v in by.items()) + f"; first look at {tl.CHECKPOINT_DAYS[0]} days of each. "
                     + (f"Candidates: {cand}" if cand else "No verdict yet, and nothing here is evidence before a look"))
    return lines


MIN_T_DAYS = 5                  # display only: a running t on fewer days is left blank; the verdicts at the looks are read as before


def shown_t(t: float, n: int, mean: Optional[float] = None) -> str:
    """A running t for a table, or blank when it cannot mean anything: fewer than MIN_T_DAYS days, or (given the mean) a spread so small the
    ratio is an artefact (two near-equal days gave t IC -107 on 2026-11-12). The t is the mean over its standard error, so the spread it
    implies is |mean| sqrt(n) / |t|; tape_lab._t returns 0 when the spread is 0."""
    if n < MIN_T_DAYS or not np.isfinite(t):
        return " " * 6
    if mean is not None and (not np.isfinite(mean) or (t == 0 and mean != 0) or (t != 0 and abs(mean) * np.sqrt(n) / abs(t) < 1e-9)):
        return " " * 6
    return f"{t:+6.2f}"


def table(s: dict) -> str:
    rows = ["Running figures below decide nothing before a look.", f"{'source':8} {'signal':11} {'univ':6} {'hold':>4} {'days':>4} {'side':>4} {'net bp/d':>9} {'t net':>6} {'IC 1h':>7} {'t IC':>6}",
            f"(t is blank on fewer than {MIN_T_DAYS} days or a degenerate spread)"]
    for c in s.get("cells", []):
        ic = f"{c['ic']:+7.3f} {shown_t(c['t_ic'], c.get('ic_days', c['days']), c['ic'])}" if "ic" in c else ""
        rows.append(f"{c['source']:8} {c['signal']:11} {c['universe']:6} {c['hold_h']:>3}h {c['days']:>4} {c['side']:>+4} {c['net_bp_day']:>+9.1f} {shown_t(c['t_net'], c['days'], c['net_bp_day'] / 1e4)} {ic}".rstrip())
    return "\n".join(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", nargs="?", default="all", choices=["all", "show", "kronos"])
    a = ap.parse_args()
    if a.cmd == "kronos":
        r = kronos_child()                                     # the log line is stamped when the forecast ends, not when it began
        print(pd.Timestamp.now(tz="UTC"), json.dumps(r, default=str), flush=True)
        return
    if a.cmd == "all":
        print(json.dumps(tick(), default=str))
        score()
    p = STATE / "summary.json"
    if p.exists():
        print(table(json.loads(p.read_text(encoding="utf-8"))))
    print("\n".join(status_lines()))


if __name__ == "__main__":
    main()

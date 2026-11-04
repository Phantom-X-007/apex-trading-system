"""One desk cycle: operator controls -> Strategist -> Analyst (advisory) -> Risk Officer -> Executioner -> trace.

Read only towards state/crypto_book: the 12-week paper run is the evidence, and the desk must not be able to disturb it.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, Optional

import pandas as pd

from ..live.control import Control
from .analyst import Analyst, build_snapshot, load_cached_panel
from .execution import Executioner, Venue
from .risk import RiskDecision, RiskLimits, flatten_decision, review
from .trace import DecisionTrace


@dataclass
class BookView:
    targets: Dict[str, float]
    last_bar: Optional[str]
    data_age_h: float
    book_equity: float


def read_book(book_dir: Path, now: Optional[pd.Timestamp] = None) -> BookView:
    """The Strategist: the paper book's actual holdings as weights. Holdings rather than the journal's model weights,
    so an operator flatten or a pause on the book is mirrored automatically."""
    now = now or pd.Timestamp.now(tz="UTC").tz_localize(None)
    s = json.loads((Path(book_dir) / "paper.json").read_text(encoding="utf-8"))
    eq = float(s["equity"])
    w = {c: q * float(s["px"][c]) / eq for c, q in s["qty"].items() if c in s["px"]} if eq > 0 else {}
    bar = s.get("last_bar")
    age = (now - (pd.Timestamp(bar) + pd.Timedelta(hours=1))) / pd.Timedelta(hours=1) if bar else float("inf")
    return BookView(w, bar, float(age), eq)


class Desk:
    def __init__(self, venue: Venue, state_dir: str = "state/desk", book_dir: str = "state/crypto_book", cache_dir: str = "data/live_hl",
                 analyst: Optional[Analyst] = None, market_mids: Optional[Callable[[], Dict[str, float]]] = None,
                 limits: RiskLimits = RiskLimits()):
        self.venue, self.analyst, self.limits = venue, analyst, limits
        self.market_mids = market_mids or (lambda: {})         # mainnet public mids: the Analyst's entry prices
        self.dir, self.book_dir, self.cache_dir = Path(state_dir), Path(book_dir), cache_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.trace = DecisionTrace(self.dir / "decisions.jsonl")
        self.exe = Executioner(venue)
        self.control = Control(self.dir / "control", SimpleNamespace())
        self.flat_reason: Optional[str] = None
        self.control.actions.update({"flatten_all": self._flatten, "kill": self._flatten,
                                     "flatten_symbol": lambda sym, why: self._disable(sym)})
        self.state_path = self.dir / "state.json"
        self.state = json.loads(self.state_path.read_text(encoding="utf-8")) if self.state_path.exists() else {"peak": 0.0, "day": "", "day_start": 0.0, "last_cycle": None}

    def _flatten(self, reason: str) -> str:
        self.flat_reason = reason
        return "flat this cycle"

    def _disable(self, sym: str) -> str:
        self.control.state.disabled_symbols.add(sym)
        return f"{sym} disabled"

    def _run_analyst(self, now_ts: pd.Timestamp) -> dict:
        """Isolated: nothing it returns goes further than the trace, and no failure of it can stop the desk."""
        if self.analyst is None:
            return {"status": "off"}
        try:
            if self.analyst.client is None or self.analyst.due(now_ts.to_pydatetime().replace(tzinfo=timezone.utc)):
                return self.analyst.run({}, {}, now_ts.to_pydatetime().replace(tzinfo=timezone.utc))
            P, V, F = load_cached_panel(self.cache_dir, now=now_ts)
            return self.analyst.run(build_snapshot(P, V, F), self.market_mids(), now_ts.to_pydatetime().replace(tzinfo=timezone.utc))
        except Exception as e:
            return {"status": "error", "error": f"{type(e).__name__}: {str(e)[:200]}"}

    def cycle(self, now: Optional[pd.Timestamp] = None) -> dict:
        now_ts = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
        self.control.poll_inbox(self.trace)
        view = read_book(self.book_dir, now_ts)
        analyst = self._run_analyst(now_ts)
        equity, pos = self.venue.account()
        mids = self.venue.mids()
        current = {c: q * mids[c] / equity for c, q in pos.items() if c in mids} if equity > 0 else {}
        st, day = self.state, str(now_ts.date())
        st["peak"] = max(st.get("peak", 0.0), equity)
        if st.get("day") != day:
            st["day"], st["day_start"] = day, equity
        lvl = self.control.update_circuit(equity, st["peak"], st["day_start"])
        if lvl is not None:
            self.trace.log("circuit", level=lvl, equity=equity)
        cs = self.control.state
        cycle_id = view.last_bar or now_ts.isoformat()

        if self.flat_reason or cs.level >= 5:
            why = self.flat_reason or "circuit_level_5"
            d: RiskDecision = flatten_decision(why, f"{cycle_id}|flatten")
            self.control.state.paused = True
            self.control.save()
            self.flat_reason = None
        elif st.get("last_cycle") == cycle_id:
            d = RiskDecision(False, {}, reason="already handled this bar", cycle_id=cycle_id)
        else:
            d = review(view.targets, current, equity, view.data_age_h, cycle_id=cycle_id, limits=self.limits, paused=cs.paused,
                       level=cs.level, size_scale=self.control.size_scale(), disabled_symbols=cs.disabled_symbols)
        result = self.exe.execute(d, equity, pos, mids) if d.approved else {"orders": [], "fills": [], "skipped": {}, "failed": 0}
        if d.approved and not result["failed"]:
            st["last_cycle"] = cycle_id
        after_eq, after_pos = self.venue.account() if result["orders"] else (equity, pos)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)
        return self.trace.log("cycle", venue=self.venue.name, cycle_id=cycle_id, book_targets={k: round(v, 5) for k, v in view.targets.items()},
                              data_age_h=round(view.data_age_h, 2), equity=round(equity, 2), level=cs.level, analyst=analyst,
                              risk=asdict(d), execution=result, equity_after=round(after_eq, 2), positions_after=len(after_pos))

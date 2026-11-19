"""One fund cycle: pods -> CIO -> constructor -> risk officer -> Executioner -> trace. The committee runs beside it and cannot reach it.

Holds its own paper account in state/fund. It only reads the paper book's price cache, and never touches state/crypto_book.
With the drawdown rule off, its targets should match the paper book's model weights: `drift_from_book` reports the gap, as a check on both.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ..desk.analyst import load_cached_panel
from ..desk.execution import Executioner, PaperVenue, Venue
from ..desk.risk import RiskDecision, RiskLimits, flatten_decision, review
from ..desk.trace import DecisionTrace
from ..edges import EDGES, hourly_vol, run_edge
from ..fsutil import read_json_safe, write_durable
from ..live.control import Control
from ..live.crypto_book import HL_TAKER_BP, SLEEVES, SLIP_BP
from .allocator import TARGET_VOL, Allocation, allocate

BOOK_COST_BP = HL_TAKER_BP + SLIP_BP
MAX_XYZ_GROSS = 1.0           # the sub-venue has its own oracle and no vault backstop
MAX_ADV_FRAC = 0.02           # one position, as a share of the market's 24 h volume


@dataclass(frozen=True)
class Pod:
    name: str
    weights: pd.Series        # notional / pod capital for the next hour
    daily: pd.Series          # the pod's simulated daily returns, finished days only


@dataclass(frozen=True)
class Book:
    targets: Dict[str, float]
    by_pod: Dict[str, Dict[str, float]]
    gross: float
    gross_before_netting: float
    notes: List[str] = field(default_factory=list)


def align_funding(F: pd.DataFrame, P: pd.DataFrame) -> pd.DataFrame:
    """Funding per bar, charged on the bar that ends at the settlement, as HyperliquidFeed.panel does."""
    out = {}
    for c in P.columns:
        if c in F:
            f = F[c].dropna()
            out[c] = f.groupby((f.index - pd.Timedelta(hours=1)).floor("h")).sum()
    return pd.concat(out, axis=1).reindex(P.index).reindex(columns=P.columns) if out else pd.DataFrame(index=P.index, columns=P.columns, dtype=float)


def crypto_pods(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, cost_bp: float = BOOK_COST_BP) -> List[Pod]:
    h = hourly_vol(P)
    pods = []
    for name in SLEEVES:
        w = EDGES[name](P, V, F, h).reindex_like(P).fillna(0.0).where(P.notna(), 0.0).iloc[-1]
        pods.append(Pod(name, w, run_edge(name, P, V, F, h, cost_bp=cost_bp)["daily"].iloc[:-1]))
    return pods


def construct(pods: List[Pod], alloc: Allocation, max_gross: float = 3.0) -> Book:
    """One central book. Pods' opposing positions net out here, so they are not traded or financed twice."""
    by_pod, total, before = {}, None, 0.0
    for p in pods:
        k = alloc.budgets.get(p.name, 0.0)
        w = p.weights.fillna(0.0) * k
        by_pod[p.name] = {c: float(x) for c, x in w.items() if abs(x) > 1e-6}
        before += float(w.abs().sum())
        total = w if total is None else total.add(w, fill_value=0.0)
    total = total if total is not None else pd.Series(dtype=float)
    notes, gross = [], float(total.abs().sum())
    if gross > max_gross:
        total = total * (max_gross / gross)
        notes.append(f"gross {gross:.2f} scaled to {max_gross:.2f}")
        gross = max_gross
    return Book({c: float(x) for c, x in total.items() if abs(x) > 1e-6}, by_pod, gross, before, notes)


def book_limits(targets: Dict[str, float], equity: float, volume_usd: Dict[str, float], max_adv: float = MAX_ADV_FRAC, max_xyz: float = MAX_XYZ_GROSS) -> Tuple[Dict[str, float], List[str]]:
    """Limits the desk's review does not know about: liquidity per market and the xyz sub-venue as a whole. They only ever reduce."""
    out, notes = dict(targets), []
    for c, w in targets.items():
        v = volume_usd.get(c)
        if v is not None and v > 0 and abs(w) * equity > max_adv * v:
            out[c] = float(np.sign(w)) * max_adv * v / equity
            notes.append(f"{c}: cut to {max_adv:.0%} of 24 h volume")
    xyz = sum(abs(w) for c, w in out.items() if c.startswith("xyz:"))
    if xyz > max_xyz:
        k = max_xyz / xyz
        out = {c: (w * k if c.startswith("xyz:") else w) for c, w in out.items()}
        notes.append(f"xyz gross {xyz:.2f} scaled to {max_xyz:.2f}")
    return out, notes


class FundVenue(PaperVenue):
    """PaperVenue that also pays and receives real hourly funding on what it holds."""
    name = "fund-paper"

    def settle_funding(self, F: pd.DataFrame, now: pd.Timestamp) -> float:
        """Sums each settlement after the last one charged. Rates are positive when longs pay. Priced at the last mark."""
        last = pd.Timestamp(self.s.get("funding_through")) if self.s.get("funding_through") else now
        paid = 0.0
        for c, q in self.s["qty"].items():
            if c in F and c in self.s["px"]:
                f = F[c].dropna()
                paid += float(f[(f.index > last) & (f.index <= now)].sum()) * q * self.s["px"][c]
        self.s["equity"] -= paid
        self.s["funding_paid"] = self.s.get("funding_paid", 0.0) + paid
        self.s["funding_through"] = str(now)
        self._save()
        return paid


class Fund:
    def __init__(self, venue: Venue, state_dir: str = "state/fund", cache_dir: str = "data/live_hl", limits: RiskLimits = RiskLimits(), target_vol: float = TARGET_VOL,
                 volumes: Optional[Callable[[], Dict[str, float]]] = None, band: float = 0.002):
        self.venue, self.limits, self.target_vol, self.cache_dir = venue, limits, target_vol, cache_dir
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.trace = DecisionTrace(self.dir / "decisions.jsonl")
        self.exe = Executioner(venue, band=band)
        self.volumes = volumes or (lambda: {})
        self.control = Control(self.dir / "control", SimpleNamespace())
        self.flat_reason: Optional[str] = None
        self.control.actions.update({"flatten_all": self._flatten, "kill": self._flatten, "flatten_symbol": lambda sym, why: self._disable(sym)})
        self.state_path = self.dir / "state.json"
        self.state = read_json_safe(self.state_path, {"peak": 0.0, "day": "", "day_start": 0.0, "last_cycle": None}, strict=True)     # a damaged file: its .bak

    def _flatten(self, reason: str) -> str:
        self.flat_reason = reason
        return "flat this cycle"

    def _disable(self, sym: str) -> str:
        self.control.state.disabled_symbols.add(sym)
        return f"{sym} disabled"

    def cycle(self, now: Optional[pd.Timestamp] = None) -> dict:
        now = now if now is not None else pd.Timestamp.now(tz="UTC").tz_localize(None)
        self.control.poll_inbox(self.trace)
        P, V, Fraw = load_cached_panel(self.cache_dir, now=now)
        last_bar = P.index[-1]
        age = (now - (last_bar + pd.Timedelta(hours=1))) / pd.Timedelta(hours=1)
        F = align_funding(Fraw, P)
        pods = crypto_pods(P, V, F)
        live = [p for p in pods if p.name not in self.control.state.disabled_strategies]
        alloc = allocate({p.name: p.daily for p in live}, self.target_vol)
        book = construct(live, alloc, self.limits.max_gross)

        funding = self.venue.settle_funding(Fraw, now) if isinstance(self.venue, FundVenue) else 0.0   # a real venue settles its own
        equity, pos = self.venue.account()
        mids = self.venue.mids()
        current = {c: q * mids[c] / equity for c, q in pos.items() if c in mids} if equity > 0 else {}
        st, day = self.state, str(now.date())
        st["peak"] = max(st.get("peak", 0.0), equity)
        if st.get("day") != day:
            st["day"], st["day_start"] = day, equity
        lvl = self.control.update_circuit(equity, st["peak"], st["day_start"])
        if lvl is not None:
            self.trace.log("circuit", level=lvl, equity=equity)
        cs, cycle_id = self.control.state, str(last_bar)
        targets, limit_notes = book_limits(book.targets, equity, self.volumes())
        if self.flat_reason or cs.level >= 5:
            why = self.flat_reason or "circuit_level_5"
            d: RiskDecision = flatten_decision(why, f"{cycle_id}|flatten")
            cs.paused = True
            self.control.save()
            self.flat_reason = None
        elif st.get("last_cycle") == cycle_id:
            d = RiskDecision(False, {}, reason="already handled this bar", cycle_id=cycle_id)
        else:
            d = review(targets, current, equity, float(age), cycle_id=cycle_id, limits=self.limits, paused=cs.paused, level=cs.level,
                       size_scale=self.control.size_scale(), disabled_symbols=cs.disabled_symbols)
        result = self.exe.execute(d, equity, pos, mids) if d.approved else {"orders": [], "fills": [], "skipped": {}, "failed": 0}
        if d.approved and not result["failed"]:
            st["last_cycle"] = cycle_id
        after_eq, after_pos = self.venue.account() if result["orders"] else (equity, pos)
        write_durable(self.state_path, json.dumps(st, indent=2))     # flushed before the rename, last good kept as .bak (lane E1)
        return self.trace.log("cycle", venue=self.venue.name, cycle_id=cycle_id, data_age_h=round(float(age), 2), equity=round(equity, 2), funding_paid=round(funding, 2), level=cs.level,
                              pods={"budgets": {k: round(v, 4) for k, v in alloc.budgets.items()}, "leverage": round(alloc.leverage, 3), "drawdown_rule": alloc.drawdown_scale, "rule_active": alloc.rule_active, "notes": alloc.notes},
                              book={"gross": round(book.gross, 3), "gross_before_netting": round(book.gross_before_netting, 3), "notes": book.notes + limit_notes, "targets": {k: round(v, 5) for k, v in targets.items()}},
                              risk=asdict(d), execution=result, equity_after=round(after_eq, 2), positions_after=len(after_pos))


def drift_from_book(targets: Dict[str, float], book_dir: str = "state/crypto_book") -> Optional[float]:
    """Sum of absolute weight gaps to the paper book's holdings. Read only."""
    p = Path(book_dir) / "paper.json"
    if not p.exists():
        return None
    s = json.loads(p.read_text(encoding="utf-8"))
    eq = float(s["equity"])
    held = {c: q * float(s["px"][c]) / eq for c, q in s["qty"].items() if c in s["px"]} if eq > 0 else {}
    return float(sum(abs(targets.get(c, 0.0) - held.get(c, 0.0)) for c in set(targets) | set(held)))

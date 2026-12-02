"""Binance, Bybit and OKX spot and perps on one disarmed-by-default rail, and the delta-neutral pair guard that carry_exec, the
Multi-Venue Execution Router, Funding Dispersion and Cross-Venue Basis need: two legs on two venues, never one left naked.

Not wired anywhere, as hl_universal_router.py: LIVE_ORDER_CAPABLE is False and literally true; promotion is the owner's Lane B step.
The engine (checks, dual gate, deterministic cloid with lookup first, hash-chained journal, stops and unwinds) is
hl_universal_router.DualGateRail; this module adds the venues, their symbols and spot rules, and execute_paired_legs.

Margin: each venue has its own account read (set_margin) and its own cap, MARGIN_MAX 0.80 of that venue's equity, never netted
against another venue (carry_exec.gate.MAX_VENUE_MARGIN_FRAC). An opening that would take one venue past it, or that meets a venue
with no fresh, finite read, is refused; margin reserved by orders since the last read counts.

Spot: leverage must be exactly 1 and openings buy (a spot short would borrow, which this rail does not do). "Reduce-only" on a spot
leg means a sell of what the leg bought; the spot client enforces it against the balance, as no spot venue carries the flag.

Paired legs (execute_paired_legs), state transitions:
  PRECHECK  both legs, on their own rails, through every check and both gates; opposite sides, equal size, taker IOC, both
            openings. Anything wrong -> BLOCKED, nothing sent.
  LEG 1     sent first. DRY_RUN -> leg 2 dry-run too. Already sent (same cloid) -> PAIR_ALREADY_SENT, nothing sent.
            Refused or held with nothing filled -> LEG1_NOT_FILLED, leg 2 not sent.
            Not established (UNKNOWN, RESTING) or its stop failed -> unwound (cancel, reduce-only flatten) -> LEG1_UNWOUND.
  LEG 2     sized to what leg 1 filled (never more than planned).
            Filled -> PAIRED_OK; the sizes differ -> the longer leg is trimmed reduce-only to match -> PAIRED_TRIMMED.
            Anything else (refused, held, unknown, its stop failed) -> leg 1 is taken back at once by a reduce-only flatten that no gate
            holds (disarmed, unproven, over a cap or not), leg 2 unwound where it may hold something -> LEG2_FAILED_LEG1_FLATTENED.
Invariants: no leg 2 goes unless leg 1 filled; a filled leg 1 whose leg 2 failed is always flattened; every compensating order is
reduce-only; quantities are base units on both legs (the clients convert, e.g. OKX swap contracts).
Failure modes: a compensating flatten the venue refuses is returned in `compensation` with its status, journaled, for the owner and the
next pass; it is never retried blindly (a retry takes a new nonce bucket). A crash between legs leaves leg 1's journal lines: the
restarted rail suppresses its cloid and reconcile finds the position.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple, Union

from .hl_universal_router import (ALREADY_AT_VENUE, BLOCKED, DRY_RUN, DUPLICATE_SUPPRESSED, FILLED, PARTIAL, PERP, RESTING, SELL, SPOT,
                                  STOP_FAILED_UNWOUND, TAKER_IOC, UNKNOWN, VENUE_HL, DualGateRail, HLUniversalRouter,
                                  RailExecResult, RailOrderIntent, StrategyPolicy, flatten_intent, pos_dec)

LIVE_ORDER_CAPABLE = False            # no live entry point imports this module; flipping it is the owner's Lane B promotion
EXECUTION_MODE = "DISARMED_UNWIRED"

CEX_VENUES = frozenset({"binance", "bybit", "okx"})
CEX_ARMED_ENV = "APEX_CEX_MULTI_VENUE_LIVE_ARMED"   # only the exact value "1" arms
_CEX_SYMBOL = re.compile(r"[A-Z0-9]{1,20}(?:[-_/][A-Z0-9]{1,20}){0,3}")     # BTCUSDT, 1000PEPEUSDT, BTC-USDT-SWAP

PAIRED_OK, PAIRED_TRIMMED, PAIR_DRY_RUN, PAIR_ALREADY_SENT = "PAIRED_OK", "PAIRED_TRIMMED", "PAIR_DRY_RUN", "PAIR_ALREADY_SENT"
LEG1_NOT_FILLED, LEG1_UNWOUND, LEG2_FAILED = "LEG1_NOT_FILLED", "LEG1_UNWOUND", "LEG2_FAILED_LEG1_FLATTENED"


@dataclass(frozen=True)
class CexOrderIntent(RailOrderIntent):
    """An order for binance, bybit or okx (venue must be named); market_type spot or perp."""


CexExecResult = RailExecResult


@dataclass(frozen=True)
class PairedLegsResult:
    status: str
    leg1: Optional[RailExecResult] = None
    leg2: Optional[RailExecResult] = None
    compensation: Tuple[RailExecResult, ...] = ()
    reasons: Tuple[str, ...] = ()


def _pos(x: Any) -> Optional[Decimal]:
    try:
        return pos_dec(x)
    except ValueError:
        return None


class CexMultiVenueExecutor(DualGateRail):
    """The Binance/Bybit/OKX rail. Armed by armed=True or APEX_CEX_MULTI_VENUE_LIVE_ARMED=1; every opening also needs its strategy's
    proof gate, caps, an exchange-side stop and room under its venue's 80 % margin cap. hl_router carries the Hyperliquid leg of a pair."""
    VENUES = CEX_VENUES
    ARMED_ENV = CEX_ARMED_ENV

    def __init__(self, policies: Mapping[str, StrategyPolicy], journal_path: Union[str, Path], *,
                 hl_router: Optional[HLUniversalRouter] = None, **kw: Any):
        super().__init__(policies, journal_path, **kw)
        self.hl_router = hl_router

    def _symbol_ok(self, symbol: str) -> bool:
        return bool(_CEX_SYMBOL.fullmatch(symbol))

    def _venue_checks(self, it: RailOrderIntent) -> List[str]:
        if it.market_type == PERP:
            return []
        if it.market_type != SPOT:
            return ["BAD_MARKET_TYPE"]
        return ([] if _pos(it.leverage) == 1 else ["SPOT_LEVERAGE_NOT_1"]) + (["SPOT_SHORT_NOT_SUPPORTED"] if it.side == SELL else [])

    def _rail(self, venue: str) -> Optional[DualGateRail]:
        if not isinstance(venue, str):
            return None
        if venue in self.VENUES:
            return self
        return self.hl_router if venue == VENUE_HL else None

    def execute_paired_legs(self, leg1: RailOrderIntent, leg2: RailOrderIntent) -> PairedLegsResult:
        """Two opposite openings as one delta-neutral position (module docstring for every outcome)."""
        r1, r2 = self._rail(leg1.venue), self._rail(leg2.venue)
        q1, q2 = _pos(leg1.qty), _pos(leg2.qty)
        why = [r for r, bad in (("NO_RAIL_FOR_VENUE", r1 is None or r2 is None), ("PAIR_NOT_OPPOSITE", leg1.side == leg2.side),
                                ("PAIR_LEGS_MUST_OPEN", leg1.risk_reducing or leg2.risk_reducing),
                                ("PAIR_REQUIRES_TAKER_IOC", leg1.exec_style != TAKER_IOC or leg2.exec_style != TAKER_IOC),
                                ("PAIR_QTY_MISMATCH", q1 is None or q1 != q2)) if bad]
        if r1 is not None and r2 is not None:
            why += [f"LEG1:{w}" for w in r1.precheck(leg1)] + [f"LEG2:{w}" for w in r2.precheck(leg2)]
        if why or r1 is None or r2 is None or q2 is None:
            return self._pair_log(PairedLegsResult(BLOCKED, reasons=tuple(why)))
        res1 = r1.execute(leg1)
        if res1.status == DRY_RUN:
            return self._pair_log(PairedLegsResult(PAIR_DRY_RUN, res1, r2.execute(leg2)))
        if res1.status in (DUPLICATE_SUPPRESSED, ALREADY_AT_VENUE):
            return self._pair_log(PairedLegsResult(PAIR_ALREADY_SENT, res1, reasons=("LEG1_CLOID_ALREADY_SENT",)))
        e1 = res1.exposure() if res1.status in (FILLED, PARTIAL) else Decimal(0)
        if e1 <= 0:
            if res1.status == STOP_FAILED_UNWOUND:
                return self._pair_log(PairedLegsResult(LEG1_UNWOUND, res1, compensation=res1.unwind))
            if res1.status in (RESTING, UNKNOWN):
                return self._pair_log(PairedLegsResult(LEG1_UNWOUND, res1, compensation=r1.unwind(leg1, res1, "pair")))
            return self._pair_log(PairedLegsResult(LEG1_NOT_FILLED, res1, reasons=res1.reasons))
        leg2 = leg2 if q2 <= e1 else replace(leg2, qty=e1)          # hedge what leg 1 actually filled
        res2 = r2.execute(leg2)
        if res2.status in (FILLED, PARTIAL):
            e2 = res2.exposure()
            comp: Tuple[RailExecResult, ...] = ()
            if e1 > e2:
                comp = (r1.execute(flatten_intent(leg1, e1 - e2, "pairsync")),)
            elif e2 > e1:
                comp = (r2.execute(flatten_intent(leg2, e2 - e1, "pairsync")),)
            return self._pair_log(PairedLegsResult(PAIRED_TRIMMED if comp else PAIRED_OK, res1, res2, comp))
        if res2.status == STOP_FAILED_UNWOUND:
            comp = res2.unwind
        elif res2.status in (RESTING, UNKNOWN):
            comp = r2.unwind(leg2, res2, "pairfail")
        else:
            comp = ()
        comp += (r1.take_back(leg1, res1, e1, "pairfail"),)
        return self._pair_log(PairedLegsResult(LEG2_FAILED, res1, res2, comp, ("LEG2_" + res2.status,) + res2.reasons))

    def _pair_log(self, res: PairedLegsResult) -> PairedLegsResult:
        def leg(r: Optional[RailExecResult]) -> Optional[dict]:
            return None if r is None else {"venue": r.venue, "symbol": r.symbol, "cloid": r.cloid, "status": r.status}
        self._note("pair", {"status": res.status, "leg1": leg(res.leg1), "leg2": leg(res.leg2), "reasons": list(res.reasons),
                            "compensation": [leg(c) for c in res.compensation]})
        return res

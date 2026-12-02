"""Binance, Bybit and OKX spot and perps on one disarmed-by-default rail, and the delta-neutral pair guard that carry_exec, the
Multi-Venue Execution Router, Funding Dispersion and Cross-Venue Basis need: two legs on two venues, never one left naked.

Not wired anywhere, as hl_universal_router.py: LIVE_ORDER_CAPABLE is False and literally true; promotion is the owner's Lane B step.
The engine (checks, dual gate, deterministic cloid with lookup first, margin reservations, hash-chained journal, stops and unwinds) is
hl_universal_router.DualGateRail; this module adds the venues, their symbols and spot rules, and execute_paired_legs.

Margin: each venue has its own account read (set_margin) and its own cap, MARGIN_MAX 0.80 of that venue's equity, never netted
against another venue (carry_exec.gate.MAX_VENUE_MARGIN_FRAC). An opening that would take one venue past it, or that meets a venue
with no fresh, finite read, is refused; margin reserved by orders sent since the last read counts.

Spot: leverage must be exactly 1 and openings buy (a spot short would borrow, which this rail does not do). "Reduce-only" on a spot
leg means a sell of what the leg bought; the spot client enforces it against the balance, as no spot venue carries the flag.

Paired legs (execute_paired_legs), state transitions:
  PRECHECK  both legs, on their own rails, through every check and both gates (an intact journal included); opposite sides, equal
            size, taker IOC, both openings, both rails live or both dry-run, neither cloid sent before, and for two legs on one venue
            the margin of both together. Anything wrong -> BLOCKED, nothing sent (leg 1 already sent -> PAIR_ALREADY_SENT).
  LEG 1     sent first. DRY_RUN -> leg 2 only through a dry-run rail. Already sent (same cloid) -> PAIR_ALREADY_SENT.
            Refused or held with nothing on the book -> LEG1_NOT_FILLED, leg 2 not sent.
            Anything without a reported fill above zero (UNKNOWN, RESTING, a fill without its size) or a failed stop -> unwound
            (cancel, reduce-only flatten) -> LEG1_UNWOUND, or LEG1_UNWIND_INCOMPLETE when a step could not be confirmed.
  LEG 2     sized to what leg 1 reported filled (never more than planned).
            A reported fill above zero: equal -> PAIRED_OK; otherwise the longer leg is trimmed reduce-only to match ->
            PAIRED_TRIMMED, or PAIR_TRIM_INCOMPLETE when the venue did not report the trim filled in full.
            Anything else (refused, held, unknown, already at the venue, a fill without its size, a failed stop) -> leg 1 is taken
            back at once by a reduce-only flatten no gate holds (disarmed, unproven, over a cap or not), leg 2 unwound where it may
            hold something -> LEG2_FAILED_LEG1_FLATTENED, or LEG2_FAILED_FLATTEN_INCOMPLETE when a step could not be confirmed.
Invariants: no leg 2 goes unless leg 1 reported a fill above zero; a filled leg 1 whose leg 2 failed is always flattened; a dry-run leg
never opens a live one; every compensating order is reduce-only; quantities are base units on both legs (the clients convert, e.g. OKX
swap contracts).
Failure modes: a compensating flatten the venue refuses is returned in `compensation` and named in `reasons`, journaled, for the owner
and the next pass; it is never retried blindly (a retry takes a new nonce bucket). A crash between legs leaves leg 1's journal lines:
the restarted rail suppresses its cloid and reconcile finds the position.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple, Union

from .hl_universal_router import (ALREADY_AT_VENUE, BLOCKED, DRY_RUN, DUPLICATE_SUPPRESSED, EXACT, FILLED, INVALID, PARTIAL, REJECTED,
                                  RESTING, SELL, SPOT, STOP_FAILED_UNWIND_INCOMPLETE, STOP_FAILED_UNWOUND, TAKER_IOC, UNKNOWN, VENUE_HL,
                                  DryRunDisarmedTransport, DualGateRail, HLUniversalRouter, RailExecResult, RailOrderIntent,
                                  StrategyPolicy, flatten_intent, pos_dec)

LIVE_ORDER_CAPABLE = False            # no live entry point imports this module; flipping it is the owner's Lane B promotion
EXECUTION_MODE = "DISARMED_UNWIRED"

CEX_VENUES = frozenset({"binance", "bybit", "okx"})
CEX_ARMED_ENV = "APEX_CEX_MULTI_VENUE_LIVE_ARMED"   # only the exact value "1" arms
_CEX_SYMBOL = re.compile(r"[A-Z0-9]{1,20}(?:[-_/][A-Z0-9]{1,20}){0,3}")     # BTCUSDT, 1000PEPEUSDT, BTC-USDT-SWAP

PAIRED_OK, PAIRED_TRIMMED, PAIR_TRIM_INCOMPLETE = "PAIRED_OK", "PAIRED_TRIMMED", "PAIR_TRIM_INCOMPLETE"
PAIR_DRY_RUN, PAIR_ALREADY_SENT = "PAIR_DRY_RUN", "PAIR_ALREADY_SENT"
LEG1_NOT_FILLED, LEG1_UNWOUND, LEG1_UNWIND_INCOMPLETE = "LEG1_NOT_FILLED", "LEG1_UNWOUND", "LEG1_UNWIND_INCOMPLETE"
LEG2_FAILED, LEG2_FAILED_INCOMPLETE = "LEG2_FAILED_LEG1_FLATTENED", "LEG2_FAILED_FLATTEN_INCOMPLETE"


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


def _filled(res: RailExecResult) -> Optional[Decimal]:
    """The fill a leg can be hedged or compared on: reported by the venue and above zero. Anything else is not a fill to act on."""
    if res.status in (FILLED, PARTIAL) and res.filled_qty is not None and res.filled_qty > 0:
        return res.filled_qty
    return None


def _as_unknown(res: RailExecResult) -> RailExecResult:
    """A leg whose outcome cannot be acted on, as an unwind must treat it: possibly resting, possibly wholly filled."""
    return res if res.status == RESTING else replace(res, status=UNKNOWN, filled_qty=None)


def _nothing_on_book(res: RailExecResult) -> bool:
    return res.status in (REJECTED, BLOCKED, INVALID, DRY_RUN) and res.exposure() <= 0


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
        if it.market_type != SPOT:
            return []
        return ([] if _pos(it.leverage) == 1 else ["SPOT_LEVERAGE_NOT_1"]) + (["SPOT_SHORT_NOT_SUPPORTED"] if it.side == SELL else [])

    def _rail(self, venue: Any) -> Optional[DualGateRail]:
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
        if r1 is None or r2 is None or q2 is None:
            return self._pair_log(PairedLegsResult(BLOCKED, reasons=tuple(why)))
        if isinstance(r1.transport, DryRunDisarmedTransport) != isinstance(r2.transport, DryRunDisarmedTransport):
            why.append("PAIR_TRANSPORT_MODE_MISMATCH")
        c1, f1, g1, x1 = r1._check(leg1)
        c2, f2, g2, x2 = r2._check(leg2)
        why += [f"LEG1:{w}" for w in f1 + g1] + [f"LEG2:{w}" for w in f2 + g2]
        if not (f1 or g1 or f2 or g2):
            if r1.already_sent(c1):
                return self._pair_log(PairedLegsResult(PAIR_ALREADY_SENT, reasons=("LEG1_CLOID_ALREADY_SENT",)))
            if r2.already_sent(c2):
                why.append("LEG2_CLOID_ALREADY_SENT")
            if r1 is r2 and leg1.venue == leg2.venue:
                with localcontext(EXACT):
                    why += [f"PAIR:{w}" for w in r1._margin_checks(leg1.venue, x1["margin"] + x2["margin"])]
        if why:
            return self._pair_log(PairedLegsResult(BLOCKED, reasons=tuple(why)))

        res1 = r1.execute(leg1)
        if res1.status == DRY_RUN:
            if isinstance(r2.transport, DryRunDisarmedTransport):
                return self._pair_log(PairedLegsResult(PAIR_DRY_RUN, res1, r2.execute(leg2)))
            return self._pair_log(PairedLegsResult(PAIR_DRY_RUN, res1, reasons=("LEG2_NOT_SENT:LEG1_DRY_RUN",)))
        if res1.status in (DUPLICATE_SUPPRESSED, ALREADY_AT_VENUE):
            return self._pair_log(PairedLegsResult(PAIR_ALREADY_SENT, res1, reasons=("LEG1_CLOID_ALREADY_SENT",)))
        e1 = _filled(res1)
        if e1 is None:
            if res1.status in (STOP_FAILED_UNWOUND, STOP_FAILED_UNWIND_INCOMPLETE):
                status = LEG1_UNWOUND if res1.status == STOP_FAILED_UNWOUND else LEG1_UNWIND_INCOMPLETE
                return self._pair_log(PairedLegsResult(status, res1, compensation=res1.unwind, reasons=res1.reasons))
            if _nothing_on_book(res1):
                return self._pair_log(PairedLegsResult(LEG1_NOT_FILLED, res1, reasons=res1.reasons))
            comp, problems = r1.unwind(leg1, _as_unknown(res1), "pair")
            return self._pair_log(PairedLegsResult(LEG1_UNWIND_INCOMPLETE if problems else LEG1_UNWOUND, res1, compensation=comp,
                                                   reasons=("LEG1_" + res1.status,) + problems))

        leg2 = leg2 if q2 <= e1 else replace(leg2, qty=e1)          # hedge what leg 1 actually filled
        res2 = r2.execute(leg2)
        e2 = _filled(res2)
        if e2 is not None:
            if e2 == e1:
                return self._pair_log(PairedLegsResult(PAIRED_OK, res1, res2))
            with localcontext(EXACT):
                r, leg, diff = (r1, leg1, e1 - e2) if e1 > e2 else (r2, leg2, e2 - e1)
            trim = r.execute(flatten_intent(leg, diff, "pairsync"))
            done = trim.status == FILLED and trim.filled_qty == diff
            return self._pair_log(PairedLegsResult(PAIRED_TRIMMED if done else PAIR_TRIM_INCOMPLETE, res1, res2, (trim,),
                                                   () if done else (f"TRIM_{trim.status}",)))

        incomplete: Tuple[str, ...] = ()
        if res2.status in (STOP_FAILED_UNWOUND, STOP_FAILED_UNWIND_INCOMPLETE):
            comp = res2.unwind
            incomplete = ("LEG2_UNWIND_INCOMPLETE",) if res2.status == STOP_FAILED_UNWIND_INCOMPLETE else ()
        elif _nothing_on_book(res2):
            comp = ()
        else:                                                        # it may hold something: take it back too
            comp, incomplete = r2.unwind(leg2, _as_unknown(res2), "pairfail")
        flat1, more = r1.take_back(leg1, res1, e1, "pairfail")
        incomplete += more
        return self._pair_log(PairedLegsResult(LEG2_FAILED_INCOMPLETE if incomplete else LEG2_FAILED, res1, res2, comp + (flat1,),
                                               ("LEG2_" + res2.status,) + res2.reasons + incomplete))

    def _pair_log(self, res: PairedLegsResult) -> PairedLegsResult:
        def leg(r: Optional[RailExecResult]) -> Optional[dict]:
            return None if r is None else {"venue": r.venue, "symbol": r.symbol, "cloid": r.cloid, "status": r.status}
        self._note("pair", {"status": res.status, "leg1": leg(res.leg1), "leg2": leg(res.leg2), "reasons": list(res.reasons),
                            "compensation": [leg(c) for c in res.compensation]})
        return res

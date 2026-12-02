"""P13 Center Book pod netting seam and fee-saved meter, OFF by default: APEX_CENTER_BOOK_NETTING_ENABLED, only the exact value "1"
turns it on; unset, "0" and anything malformed are off. Nothing calls it yet: wiring it into a runner is a later, reviewed change.

net_pod_intents is pure (no clock, no I/O, no order). On, with every opening intent sound, it crosses opposing same-symbol opening
intents inside the book, so only each symbol's residual goes to the venue, and meters the notional crossed and the venue fees that
saves (both crossed legs: taker basis as measured on testnet, maker basis as the floor).

Invariants
  - Risk reductions (reduce_only, is_risk_reduction, action HALT/FLATTEN; any truthy sign counts) are never held, netted or dropped.
    Off or failed closed they keep their place; netted, they go first. A HALT or FLATTEN in the batch suspends netting; a reduction
    on a symbol keeps that symbol's openings gross (matched case-insensitively; a reduction whose symbol is not a clean str fails
    the batch closed).
  - Off, or on with anything unsound (non-Decimal, NaN/Inf, <= 0, stale or future intent, missing or duplicate cloid, compared
    case-insensitively, bad side or flag, ref_px differing on a symbol, bad fee rates or clock, an inexact Decimal step, a residual
    cloid equal to any cloid in the batch or another residual's), the intents come back exactly as given and fail_closed_reason
    says why.
  - Per symbol, signed quantity in == signed quantity out, exactly; a miss fails the batch closed.
  - A residual's cloid hashes its symbol, net quantity and source cloids: a re-run cycle makes the same cloid, so the executor's
    lookup-first rule sees a resend, not a new order. Netting its own output changes nothing.
Intent: {"cloid": str, "pod": str, "symbol": str, "side": 1|-1, "qty": Decimal, "ref_px": Decimal, "ts_ms": int, "reduce_only": bool,
"is_risk_reduction": bool, "action": str}."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from decimal import Context, Decimal, DecimalException, Inexact, InvalidOperation, localcontext
from pathlib import Path
from typing import Iterable, Mapping, Optional, Tuple, Union

from .seam_store import KEEP, append_sealed

ENV_FLAG = "APEX_CENTER_BOOK_NETTING_ENABLED"
TAKER_FEE_BP = Decimal("4.5")                 # HL perp base tier (docs/GROUND_TRUTH.md section 1)
MAKER_FEE_BP = Decimal("1.5")
MAX_FEE_BP = Decimal("100")
MAX_AGE_MS = 30_000
MAX_FUTURE_MS = 2_000
RISK_ACTIONS = frozenset({"HALT", "FLATTEN"})
NETTED_POD = "center_book"
BP = Decimal(10000)
ZERO = Decimal(0)
_EXACT = Context(prec=80, traps=[Inexact, InvalidOperation])


def netting_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    return (os.environ if env is None else env).get(ENV_FLAG, "0") == "1"


def is_risk_reduction(intent) -> bool:
    """Any sign counts (a malformed flag too, so a reduction is never netted); never calls bool() on a foreign object."""
    if not isinstance(intent, Mapping):
        return False
    action = intent.get("action")
    return any(intent.get(f) is not None and intent.get(f) is not False for f in ("reduce_only", "is_risk_reduction")) or (
        isinstance(action, str) and action.strip().upper() in RISK_ACTIONS)


@dataclass(frozen=True)
class NettingResult:
    intents_out: Tuple
    enabled: bool
    netting_active: bool = False
    crossed_notional_usd: Decimal = ZERO
    est_fees_saved_usd: Decimal = ZERO
    est_fees_saved_floor_usd: Decimal = ZERO
    fail_closed_reason: Optional[str] = None
    risk_reductions: int = 0
    symbols: Mapping = field(default_factory=dict)

    def record(self) -> dict:
        """Telemetry view: the meter plus the routed cloids, no intent bodies."""
        cloids = [i.get("cloid") if isinstance(i, Mapping) and isinstance(i.get("cloid"), str) else None for i in self.intents_out]
        return {"enabled": self.enabled, "netting_active": self.netting_active, "fail_closed_reason": self.fail_closed_reason,
                "risk_reductions": self.risk_reductions, "crossed_notional_usd": self.crossed_notional_usd,
                "est_fees_saved_usd": self.est_fees_saved_usd, "est_fees_saved_floor_usd": self.est_fees_saved_floor_usd,
                "symbols": dict(self.symbols), "out_cloids": cloids}


def _pos(x) -> bool:
    return isinstance(x, Decimal) and x.is_finite() and x > 0


def _clean(s) -> bool:
    return isinstance(s, str) and bool(s) and s == s.strip()


def _cloid_key(cloid: str) -> str:
    """Venue cloids are hex (0x...), so case and padding never make two ids different."""
    return cloid.strip().lower()


def _fault(gross, taker, maker, now_ms, max_age_ms) -> Optional[str]:
    if not (isinstance(taker, Decimal) and isinstance(maker, Decimal) and taker.is_finite() and maker.is_finite()
            and ZERO <= maker <= taker <= MAX_FEE_BP):
        return "bad_fee_rates"
    if type(now_ms) is not int or now_ms <= 0 or type(max_age_ms) is not int or max_age_ms <= 0:
        return "bad_clock"
    seen = set()
    for k, i in enumerate(gross):
        if not isinstance(i, Mapping):
            return f"malformed_intent[{k}]"
        if any(type(i.get(f)) not in (type(None), bool) for f in ("reduce_only", "is_risk_reduction")) or (
                i.get("action") is not None and not isinstance(i.get("action"), str)):
            return f"malformed_flag[{k}]"
        if isinstance(i.get("action"), str) and i["action"].strip().upper() in RISK_ACTIONS:
            return "halt_or_flatten_in_batch"
        cloid, sym = i.get("cloid"), i.get("symbol")
        if isinstance(cloid, str):
            if _cloid_key(cloid) in seen:
                return f"duplicate_cloid[{k}]"
            seen.add(_cloid_key(cloid))
        if not _clean(sym):                           # a reduction's too: which symbol it protects must be known
            return f"malformed_reduction[{k}]" if is_risk_reduction(i) else f"missing_id[{k}]"
        if is_risk_reduction(i):
            continue
        if not _clean(cloid):
            return f"missing_id[{k}]"
        if type(i.get("side")) is not int or i["side"] not in (1, -1) or not (_pos(i.get("qty")) and _pos(i.get("ref_px"))):
            return f"bad_side_qty_or_px[{k}]"
        ts = i.get("ts_ms")
        if type(ts) is not int or ts <= 0 or now_ms - ts > max_age_ms:
            return f"stale_intent[{k}]"
        if ts - now_ms > MAX_FUTURE_MS:
            return f"future_intent[{k}]"
    return None


def residual_cloid(symbol: str, net_qty: Decimal, sources) -> str:
    raw = json.dumps([symbol, format(net_qty.normalize(_EXACT.copy()), "f"), sorted(sources)], separators=(",", ":"))
    return "0x" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def net_pod_intents(intents: Iterable, *, enabled: bool = False, taker_fee_bp: Decimal = TAKER_FEE_BP,
                    maker_fee_bp: Decimal = MAKER_FEE_BP, now_ms: Optional[int] = None, max_age_ms: int = MAX_AGE_MS) -> NettingResult:
    if isinstance(intents, (str, bytes, Mapping)):
        raise TypeError("intents must be a sequence of intent mappings")
    gross = tuple(intents)
    n_red = sum(1 for i in gross if is_risk_reduction(i))
    if enabled is not True:
        return NettingResult(gross, enabled=False, risk_reductions=n_red)
    reason = _fault(gross, taker_fee_bp, maker_fee_bp, now_ms, max_age_ms)
    if reason:
        return NettingResult(gross, enabled=True, fail_closed_reason=reason, risk_reductions=n_red)
    protected = {i["symbol"].upper() for i in gross if is_risk_reduction(i)}      # "btc" protects "BTC": over-protect, never under
    rows = {}
    for i in gross:
        if not is_risk_reduction(i):
            rows.setdefault(i["symbol"], []).append(i)
    symbols, residuals, crossed, saved, floor = {}, {}, ZERO, ZERO, ZERO
    try:
        with localcontext(_EXACT):
            for sym, rs in rows.items():
                if sym.upper() in protected or len({r["side"] for r in rs}) < 2:
                    continue
                if len({r["ref_px"] for r in rs}) != 1:
                    return NettingResult(gross, enabled=True, fail_closed_reason=f"ref_px_mismatch:{sym}", risk_reductions=n_red)
                net = sum((r["side"] * r["qty"] for r in rs), ZERO)
                sources = [r["cloid"] for r in rs]
                out = [] if not net else [{"cloid": residual_cloid(sym, net, sources), "pod": NETTED_POD, "symbol": sym,
                                           "side": 1 if net > 0 else -1, "qty": abs(net), "ref_px": rs[0]["ref_px"],
                                           "ts_ms": min(r["ts_ms"] for r in rs), "reduce_only": False, "netted_from": sorted(sources)}]
                if sum((o["side"] * o["qty"] for o in out), ZERO) != net:
                    return NettingResult(gross, enabled=True, fail_closed_reason=f"conservation:{sym}", risk_reductions=n_red)
                crossed_qty = (sum((r["qty"] for r in rs), ZERO) - abs(net)) / 2
                notional = crossed_qty * rs[0]["ref_px"]
                fee, fee_floor = 2 * notional * taker_fee_bp / BP, 2 * notional * maker_fee_bp / BP
                residuals[sym] = out
                symbols[sym] = {"net_signed_qty": net, "crossed_qty": crossed_qty, "crossed_notional_usd": notional,
                                "est_fees_saved_usd": fee, "sources": sorted(sources)}
                crossed, saved, floor = crossed + notional, saved + fee, floor + fee_floor
    except DecimalException:
        return NettingResult(gross, enabled=True, fail_closed_reason="inexact_decimal", risk_reductions=n_red)
    if not symbols:                                   # nothing crossed: the batch goes exactly as given
        return NettingResult(gross, enabled=True, risk_reductions=n_red)
    taken = [_cloid_key(i["cloid"]) for i in gross if isinstance(i.get("cloid"), str)]
    made = [_cloid_key(o["cloid"]) for out in residuals.values() for o in out]
    if len(set(made)) != len(made) or set(made) & set(taken):    # a residual id must be new to this batch and to each other
        return NettingResult(gross, enabled=True, fail_closed_reason="residual_cloid_collision", risk_reductions=n_red)
    routed, placed = [i for i in gross if is_risk_reduction(i)], set()
    for i in gross:
        sym = None if is_risk_reduction(i) else i["symbol"]
        if sym in residuals:
            if sym not in placed:
                routed.extend(residuals[sym])
                placed.add(sym)
        elif sym is not None:
            routed.append(i)
    return NettingResult(tuple(routed), enabled=True, netting_active=bool(symbols), crossed_notional_usd=crossed,
                         est_fees_saved_usd=saved, est_fees_saved_floor_usd=floor, risk_reductions=n_red, symbols=symbols)


def append_netting_telemetry(path: Union[str, Path], result: NettingResult, *, now_ms: int, keep: int = KEEP) -> dict:
    """Appends one sealed meter record (seam_store). Advisory: a failure here must never hold an order."""
    if type(now_ms) is not int or now_ms <= 0:
        raise ValueError("now_ms must be a positive int")
    return append_sealed(path, {"kind": "p13_netting", "ts_ms": now_ms, **result.record()}, keep=keep)

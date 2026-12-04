"""Hyperliquid same-day carry + weekend fade execution bridge: target files in, exact-Decimal perp orders out, disarmed by default.

Two sources, one order path:
  carry_sameday  state/fund/hl_shadow/hl_core_sameday_targets.json (apex/fund/hl_sameday_writer.py, schema
                 apex.hl_core_sameday_targets.v1): binance_sleeve_perps {coin: signed fraction of capital} plus hype_sleeve.perp_HYPE,
                 whose short is never larger than the HYPE spot actually held (hl_core_exec.perp_targets' rule). The spot held is
                 BridgeInputs.spot_held_frac, read again EVERY cycle: unread (None), negative or non-finite, the HYPE symbol holds
                 (no opening, no reduction), so a missed spot read never buys back the hedge and a spot sale shrinks it next cycle.
  fade_forward   state/paper/fade_forward_signal.json or an injected dict (schema apex.fade_forward_signal.v1):
                 {"schema", "as_of_utc", "expires_utc"?, "positions": {"xyz:TSLA": signed fraction of capital}, "content_sha256"?}.
                 The weekend fade trades HIP-3 builder markets only (dex:COIN on an allowed dex).
Each becomes per-symbol target quantities (weight x the strategy's capital / mid, floored toward zero to the symbol's step), then legs
against the strategy's own current position, then orders to HLUniversalRouter.execute, or, with no router, a dry-run plan that sends
nothing. Cross-strategy netting (center_book_netting_seam) is hard-disabled here, whatever APEX_CENTER_BOOK_NETTING_ENABLED says
(NETTING_DISABLED): a crossed quantity would leave as one center_book order that no strategy's own position books, so the next
snapshot would re-send it and per-strategy reduce-only would be judged against the account's net.

Not wired anywhere: no live entry point imports this module, so LIVE_ORDER_CAPABLE is False and that is literally true. The router it
calls is itself disarmed (APEX_HL_UNIVERSAL_LIVE_ARMED, the proof gate, an exchange stop on every opening) and its default transport
answers DRY_RUN. STRICT_MAINNET_ONLY: the router is the Hyperliquid mainnet rail; there is no testnet fallback here.

State of a target source (TargetSnapshot.state)
  FRESH    sealed (when a content_sha256 is present), finite, inside its TTL      -> openings and reductions
  STALE    parseable but older than its TTL                                        -> reductions only (toward the stale target)
  EXPIRED  a fade signal past its expires_utc (the weekend exit)                   -> flatten that strategy (target 0, reduce-only)
  CORRUPT  torn, unsealed-but-claimed, NaN/Inf, future-dated, out of range, wrong schema -> hold: no leg, except an explicit FLATTEN
  MISSING  no file                                                                 -> hold, except an explicit FLATTEN
Invariants
  B1 reduction first: every risk-reducing leg dispatches before any risk-adding one, and an opening is held back this cycle when any
     reduction came back anything but FILLED (or the dry-run transport's DRY_RUN): PARTIAL, UNKNOWN, INVALID, BLOCKED, REJECTED, ...
  B2 fail closed on openings: a non-FRESH source, HALT/GLOBAL_HALT, unread or non-finite equity, a missing, crossed or stale quote, or a
     cap breach refuses openings; none of them ever blocks a reduction or a FLATTEN (AGENTS.md).
  B3 caps: |target notional| <= per_coin_lev_cap x equity per (strategy, symbol); the whole plan's gross <= gross_lev_cap x equity
     (targets scaled pro rata, floored to step: scaling only ever shrinks an opening).
  B4 idempotency: an opening's cloid is sha256 over (strategy_id, target_ts_ms, coin, side, role); a reduction's also covers its size.
     The same snapshot always yields the same ids, and a crossing's reduce and open halves (same side) never share one. A dispatch
     ledger (fsync'd before the router call, its outcome appended after) refuses an OPENING dispatched before. A reduction is never
     refused for having been tried: it is refused only when that exact reduction (same id, so same size) already came back FILLED;
     otherwise it goes again under attempt_cloid(id, n), n = the ledger's count of earlier attempts. So the remainder of a PARTIAL
     (new size), a retry after UNKNOWN (next attempt) and a later FLATTEN (new epoch) all go, each under a fresh deterministic id.
  B7 lookup first (W62 A-10): before a reduction of (strategy, symbol) goes, the last reduction dispatched there is settled. Its router
     cloid (derived before the call and written in its ledger line) is looked up at the venue when its answer was UNKNOWN, RESTING,
     ALREADY_AT_VENUE, DUPLICATE_SUPPRESSED or never recorded: filled or cancelled/rejected settles it; not found settles it only once
     REDUCE_LOOKUP_GRACE_MS has passed since its dispatch (an HL IOC the venue has not seen by then was never placed); still open, not
     found inside the grace, or a lookup that fails holds the reduction (HELD_LOOKUP_FIRST) and the cycle's openings (B1). An attempt
     that filled (all or part) holds the next reduction until the position read moves off the position it was sized from (at most
     REDUCE_LOOKUP_GRACE_MS after the fill was learned), so a re-send is always sized from a read taken after the fill, never a stale
     one. A FLATTEN is never held: every strategy goes to 0 and reduce-only bounds any overlap at 0.
  B8 lookup-first bound (W62 A-10 review, tightened by its second review): a lookup that keeps failing, or a venue status the
     transport cannot map (UNKNOWN, e.g. HL scheduledCancel; HL triggered/open/waitingForFill map to RESTING), would hold the reduction
     forever. Reduce-only does NOT make a second order safe here: it bounds the orders only at the ACCOUNT's net position, and the
     unified account can hold another runner's position in the same coin, so a double reduction over-closes this strategy's leg.
     Hence, for one (strategy, symbol):
       - escalation needs REDUCE_LOOKUP_BOUND_MS (REDUCE_LOOKUP_BOUND_GRACES x the grace) since the attempt's dispatch AND a usable
         position read: BridgeInputs.positions_ms set (an int, this machine's clock) with dispatch + REDUCE_LOOKUP_GRACE_MS <
         positions_ms <= now + POSITIONS_MAX_FUTURE_SKEW_MS. Unset, too old or future-dated: the reduction keeps holding and ALERTs.
       - escalating raises one ALERT LOOKUP_FIRST_BOUND and treats the stuck attempt as FILLED: every later reduction of that key is
         sized NET of its quantity (max(0, needed - stuck qty), same side), under its own id; nothing left: nothing goes (held, ALERT).
         So a book that never saw a lost fill cannot reduce twice; BridgeInputs.positions must still be VENUE-RECONCILED (every fill
         of the strategy, including one whose answer was lost), and a read that already shows the stuck fill under-reduces (safe).
       - at most ONE escalation per key while an escalated attempt there is unresolved: a later attempt that also stays unsettled
         past the bound holds and ALERTs; the owner decides (operator_settle).
       - the stuck attempt is kept (in memory and as an "escalate" ledger line, so a restart keeps it), looked up every cycle, and
         holds the cycle's openings until it resolves; a reduction of that key still needs a usable read (also right after a
         restart, before the fresh order's own ledger line exists). Should it resolve FILLED or PARTIAL after a fresh reduction went,
         ALERT LOOKUP_FIRST_BOUND_LATE_FILL names it (check the venue position for a double reduction).
       - every hold past the bound re-ALERTs at most once per BOUND_ALERT_REPEAT_MS per key, so held openings are never silent.
       - the owner releases a hold by hand with operator_settle (an {"k": "outcome", "via": "operator"} ledger line that history()
         reads): no runner, route or bridge code path writes one.
     An order the venue reports still RESTING is never escalated (known open: a second one would double it); a FLATTEN is never held.
  B5 money is Decimal end to end; a binary float or NaN/Inf anywhere in a target fails that source closed.
  B6 a FLATTEN names its request (flatten_epoch_ms > 0, BridgeFlags refuses 0): its legs' ids are fixed by it, and a new request (a new
     epoch; from_files defaults it to the FLATTEN file's mtime) gets new ids.
Failure modes: crash after the ledger line, before the router call: an opening's cloid is in the ledger, so a restart never
re-dispatches it (the next snapshot carries new ids); a reduction goes again under its next attempt id once its router cloid is not
found past the grace (B7). Router error: its UNKNOWN result holds the cycle's openings (B1); the reduction is looked up first (B7). Ledger unwritable: openings are refused, reductions go
(the bridge also counts attempts in memory, so retries in one process still advance); only after a restart with the ledger still
unwritable can a retry reuse an attempt id the router already claimed (DUPLICATE_SUPPRESSED, which holds openings).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field, replace
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from . import center_book_netting_seam as NS
from . import hl_universal_router as R
from . import inflight

LIVE_ORDER_CAPABLE = False
STRICT_MAINNET_ONLY = True
EXECUTION_MODE = "DRY_RUN_PLAN_DISARMED"

CARRY_STRATEGY_ID, FADE_STRATEGY_ID = "carry_sameday", "fade_forward"
CARRY_SCHEMA, FADE_SCHEMA = "apex.hl_core_sameday_targets.v1", "apex.fade_forward_signal.v1"
DEFAULT_CARRY_TARGETS = Path("state/fund/hl_shadow/hl_core_sameday_targets.json")
DEFAULT_FADE_SIGNAL = Path("state/paper/fade_forward_signal.json")
DEFAULT_LEDGER = Path("state/paper/hl_carry_fade_bridge/dispatched.jsonl")
HEDGE_COIN = "HYPE"

FRESH, STALE, EXPIRED, CORRUPT, MISSING = "FRESH", "STALE", "EXPIRED", "CORRUPT", "MISSING"
REDUCE_ROLE, OPEN_ROLE = "reduce", "open"
PLANNED_DRY_RUN, DUPLICATE_BRIDGE, HELD = "PLANNED_DRY_RUN", "DUPLICATE_SUPPRESSED_BRIDGE", "HELD_REDUCTION_INCOMPLETE"
HELD_LOOKUP, NOT_FOUND = "HELD_LOOKUP_FIRST", "NOT_FOUND_PAST_GRACE"
REDUCE_LOOKUP_GRACE_MS = 60_000                         # B7: above any whole-request deadline of the router's HL transport
REDUCE_LOOKUP_BOUND_GRACES = 10                         # B8: an unsettleable attempt holds its reduction at most 10 graces (10 min)
REDUCE_LOOKUP_BOUND_MS = REDUCE_LOOKUP_BOUND_GRACES * REDUCE_LOOKUP_GRACE_MS
POSITIONS_MAX_FUTURE_SKEW_MS = R.MAX_CLOCK_SKEW_MS     # B8: positions_ms is this machine's clock, as now_ms: a read stamped later is unusable
BOUND_ALERT_REPEAT_MS = 3_600_000                       # B8: a hold past the bound re-alerts at most hourly per (strategy, symbol)
OPERATOR_STATUSES = frozenset({R.FILLED, R.PARTIAL, R.REJECTED})   # what the owner may settle an attempt as (operator_settle)
_UNSETTLED = frozenset({None, R.UNKNOWN, R.RESTING, R.ALREADY_AT_VENUE, R.DUPLICATE_SUPPRESSED})  # may sit filled at the venue
_REDUCTION_DONE = frozenset({R.FILLED, R.DRY_RUN})        # any other answer to a reduction holds the cycle's openings (B1)
NETTING_DISABLED = ("NETTING_DISABLED: cross-strategy netting is off in this bridge until crossed quantities are booked per strategy "
                    "(APEX_CENTER_BOOK_NETTING_ENABLED is ignored)")

CARRY_MAX_AGE_MS = 26 * 3_600_000           # a daily same-day writer plus two hours of slack
FADE_MAX_AGE_MS = 12 * 3_600_000            # Sunday 20:00 in, Monday 04:00 out: an 8 h hold plus slack
MAX_FUTURE_SKEW_MS = 120_000
MAX_QUOTE_AGE_MS = R.MAX_QUOTE_AGE_MS
MAX_WEIGHT_ABS = Decimal("1")               # no single symbol above 1x its strategy's capital
PER_COIN_LEV_CAP, GROSS_LEV_CAP = Decimal("0.25"), Decimal("2")
MAX_PER_COIN_LEV, MAX_GROSS_LEV = Decimal("1"), Decimal("5")
HL_MIN_NOTIONAL = Decimal("10")             # GROUND_TRUTH 1.1: $10 minimum order on Hyperliquid
DEFAULT_STEP = Decimal("0.00001")
OPEN_SLIP = Decimal("0.003")                # inside the router's 1 % PRICE_BAND
STOP_DIST = Decimal("0.10")                 # inside the router's 50 % STOP_MAX_DIST
PX_SIG = 8
ALLOWED_FADE_DEXES = frozenset({"xyz"})
_SYMBOL = re.compile(r"(?:[a-z][a-z0-9]{0,7}:)?[A-Za-z0-9]{1,24}")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:?\d{2})?$")


class BridgeError(ValueError):
    """A target source or an input that cannot be trusted. The message names the check."""


# ------------------------------------------------------------------------------------------------ exact numbers
def _reject_constant(name: str):
    raise BridgeError(f"{name} is not a number")


def fin(x: Any, name: str = "value") -> Decimal:
    """A finite Decimal from a Decimal, int or numeric str. A float, bool, NaN or Inf raises BridgeError (B5)."""
    if isinstance(x, (bool, float)) or not isinstance(x, (Decimal, int, str)):
        raise BridgeError(f"{name}: a {type(x).__name__} is not accepted")
    try:
        d = Decimal(x.strip() if isinstance(x, str) else x)
    except (InvalidOperation, ValueError):
        raise BridgeError(f"{name}: {x!r} is not a number") from None
    if not d.is_finite():
        raise BridgeError(f"{name}: {x!r} is not finite")
    return d


def _sign(x: Decimal) -> int:
    return (x > 0) - (x < 0)


def floor_toward_zero(x: Decimal, step: Decimal) -> Decimal:
    if not (isinstance(step, Decimal) and step.is_finite() and step > 0):
        raise BridgeError(f"step {step!r} is not a positive Decimal")
    with localcontext() as c:
        c.prec = 60
        return (x / step).to_integral_value(rounding=ROUND_DOWN) * step


def _round_sig(x: Decimal, rounding: str) -> Decimal:
    with localcontext() as c:
        c.prec = 60
        return x.quantize(Decimal(1).scaleb(x.adjusted() - PX_SIG + 1), rounding=rounding)


def _iso_ms(raw: Any, name: str) -> int:
    if not isinstance(raw, str) or not _ISO.fullmatch(raw.strip()):
        raise BridgeError(f"{name} is not an ISO-8601 UTC timestamp")
    s = raw.strip()
    s = s[:-1] + "+00:00" if s[-1] in "Zz" else s
    t = _dt.datetime.fromisoformat(s)
    t = t.replace(tzinfo=_dt.timezone.utc) if t.tzinfo is None else t
    return int(t.timestamp() * 1000)


# ------------------------------------------------------------------------------------------------ deterministic ids (B4)
def bridge_cloid(strategy_id: str, target_ts_ms: int, coin: str, side: str, role: str, qty: Optional[Decimal] = None) -> str:
    """An opening's id (qty None) names its decision; a reduction's also names its size, so the remainder of a partial is a new id."""
    parts: List[Any] = ["apex.hl_carry_fade_bridge.v1", str(strategy_id), int(target_ts_ms), str(coin), str(side), str(role)]
    if qty is not None:
        parts.append(format(fin(qty, "qty").normalize(), "f"))
    raw = json.dumps(parts, separators=(",", ":"))
    return "0x" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def attempt_cloid(base: str, attempt: int) -> str:
    """Attempt n of a reduction: attempt 0 is the plan's own id; every retry a fresh, deterministic one (B4)."""
    if type(attempt) is not int or attempt < 0:
        raise BridgeError(f"attempt {attempt!r} is not a non-negative int")
    if attempt == 0:
        return base
    raw = json.dumps(["apex.hl_carry_fade_bridge.retry.v1", str(base).lower(), attempt], separators=(",", ":"))
    return "0x" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# ------------------------------------------------------------------------------------------------ target sources
@dataclass(frozen=True)
class TargetSnapshot:
    strategy_id: str
    state: str
    ts_ms: int = 0
    weights: Mapping[str, Decimal] = field(default_factory=dict)
    reason: str = ""
    sealed: bool = False
    hedge_frac: Decimal = Decimal(0)        # |hype_sleeve.perp_HYPE| wanted; applied per cycle against the spot held (hedge_weights)

    def to_json(self) -> Dict[str, Any]:
        return {"strategy_id": self.strategy_id, "state": self.state, "ts_ms": self.ts_ms, "reason": self.reason, "sealed": self.sealed,
                "weights": {k: str(v) for k, v in sorted(self.weights.items())}, "hedge_frac": str(self.hedge_frac)}


Source = Union[None, str, Path, bytes, Mapping[str, Any]]


def _decode(src: Source) -> Tuple[Optional[Mapping[str, Any]], Optional[Mapping[str, Any]], str]:
    """(exact document: floats as Decimal, plain document: for the seal, why missing). NaN/Inf constants raise BridgeError."""
    if src is None:
        return None, None, "no source"
    if isinstance(src, Mapping):
        exact = json.loads(json.dumps(src, default=_dec_json, allow_nan=False), parse_float=Decimal, parse_constant=_reject_constant)
        plain = json.loads(json.dumps(src, default=_dec_json, allow_nan=False), parse_constant=_reject_constant)
        return exact, plain, ""
    if isinstance(src, (str, Path)):
        p = Path(src)
        if not p.exists():
            return None, None, f"{p.name} does not exist"
        raw = p.read_bytes()
    else:
        raw = bytes(src)
    try:
        text = raw.decode("utf-8")
        exact = json.loads(text, parse_float=Decimal, parse_constant=_reject_constant)
        plain = json.loads(text, parse_constant=_reject_constant)
    except BridgeError:
        raise
    except (UnicodeDecodeError, ValueError) as e:
        raise BridgeError(f"not valid JSON ({type(e).__name__})") from None
    if not isinstance(exact, dict):
        raise BridgeError("not a JSON object")
    return exact, plain, ""


def _dec_json(x: Any) -> Any:
    if isinstance(x, Decimal):
        if not x.is_finite():
            raise BridgeError("a Decimal in the source is not finite")
        return float(x)                              # the seal is over the writer's own float spelling; weights stay exact
    raise TypeError(f"{type(x).__name__} is not JSON")


def check_seal(plain: Mapping[str, Any]) -> bool:
    """True when a content_sha256 is present and matches (hl_core_exec.targets_seal's rule), False when absent; BridgeError otherwise."""
    if "content_sha256" not in plain:
        return False
    digest = plain.get("content_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise BridgeError("content_sha256 is not a sha256 hex digest")
    body = {k: v for k, v in plain.items() if k != "content_sha256"}
    if hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest() != digest:
        raise BridgeError("content_sha256 does not match the targets")
    return True


def _weights(raw: Any, name: str) -> Dict[str, Decimal]:
    if not isinstance(raw, Mapping) or not raw:
        raise BridgeError(f"{name} is missing or empty")
    out: Dict[str, Decimal] = {}
    for sym, w in raw.items():
        if not isinstance(sym, str) or not _SYMBOL.fullmatch(sym):
            raise BridgeError(f"{name}: {sym!r} is not a Hyperliquid symbol")
        d = fin(w, f"{name}.{sym}")
        if abs(d) > MAX_WEIGHT_ABS:
            raise BridgeError(f"{name}.{sym}: |{d}| above {MAX_WEIGHT_ABS}x capital")
        out[sym] = d
    return out


def _age_state(ts_ms: int, now_ms: int, max_age_ms: int) -> Tuple[str, str]:
    age = now_ms - ts_ms
    if age < -MAX_FUTURE_SKEW_MS:
        raise BridgeError(f"as_of is {-age} ms in the future")
    if age > max_age_ms:
        return STALE, f"{age // 1000} s old, past its {max_age_ms // 1000} s TTL: reductions only"
    return FRESH, ""


def load_carry_snapshot(src: Source, now_ms: int, max_age_ms: int = CARRY_MAX_AGE_MS) -> TargetSnapshot:
    """carry_sameday targets (module docstring). Never raises: a bad source comes back CORRUPT or MISSING with the reason. The HYPE
    hedge is not in weights: it is hedge_frac, sized each cycle against the spot held (hedge_weights)."""
    sid = CARRY_STRATEGY_ID
    try:
        exact, plain, why = _decode(src)
        if exact is None:
            return TargetSnapshot(sid, MISSING, reason=why)
        if exact.get("schema") != CARRY_SCHEMA:
            raise BridgeError(f"schema is {exact.get('schema')!r}, not {CARRY_SCHEMA}")
        sealed = check_seal(plain)
        ts = _iso_ms(exact.get("as_of_utc"), "as_of_utc")
        w = _weights(exact.get("binance_sleeve_perps"), "binance_sleeve_perps")
        hype = exact.get("hype_sleeve")
        if not isinstance(hype, Mapping) or "perp_HYPE" not in hype:
            raise BridgeError("hype_sleeve.perp_HYPE is missing")
        perp_hype = fin(hype["perp_HYPE"], "hype_sleeve.perp_HYPE")
        if perp_hype > 0:
            raise BridgeError("hype_sleeve.perp_HYPE is a long: the hedge is a short")
        if abs(perp_hype) > MAX_WEIGHT_ABS:
            raise BridgeError(f"hype_sleeve.perp_HYPE: |{perp_hype}| above {MAX_WEIGHT_ABS}x capital")
        state, reason = _age_state(ts, now_ms, max_age_ms)
        return TargetSnapshot(sid, state, ts, w, reason, sealed, abs(perp_hype))
    except (ValueError, TypeError, OSError) as e:        # BridgeError is a ValueError; NaN/Inf, torn, unreadable
        return TargetSnapshot(sid, CORRUPT, reason=f"{type(e).__name__}: {str(e)[:160]}")


def load_fade_snapshot(src: Source, now_ms: int, max_age_ms: int = FADE_MAX_AGE_MS,
                       allowed_dexes: Iterable[str] = ALLOWED_FADE_DEXES) -> TargetSnapshot:
    """fade_forward signal (module docstring). Past expires_utc: EXPIRED, every weight 0 (the weekend exit flattens)."""
    sid = FADE_STRATEGY_ID
    dexes = frozenset(allowed_dexes)
    try:
        exact, plain, why = _decode(src)
        if exact is None:
            return TargetSnapshot(sid, MISSING, reason=why)
        if exact.get("schema") != FADE_SCHEMA:
            raise BridgeError(f"schema is {exact.get('schema')!r}, not {FADE_SCHEMA}")
        sealed = check_seal(plain)
        ts = _iso_ms(exact.get("as_of_utc"), "as_of_utc")
        w = _weights(exact.get("positions"), "positions")
        for sym in w:
            dex = sym.partition(":")[0] if ":" in sym else ""
            if dex not in dexes:
                raise BridgeError(f"positions.{sym}: the weekend fade trades {sorted(dexes)} builder markets only")
        state, reason = _age_state(ts, now_ms, max_age_ms)
        if exact.get("expires_utc") is not None:
            exp = _iso_ms(exact["expires_utc"], "expires_utc")
            if exp <= ts:
                raise BridgeError("expires_utc is not after as_of_utc")
            if now_ms >= exp:
                return TargetSnapshot(sid, EXPIRED, ts, {k: Decimal(0) for k in w}, "past expires_utc: the weekend exit flattens", sealed)
        return TargetSnapshot(sid, state, ts, w, reason, sealed)
    except (ValueError, TypeError, OSError) as e:        # BridgeError is a ValueError; NaN/Inf, torn, unreadable
        return TargetSnapshot(sid, CORRUPT, reason=f"{type(e).__name__}: {str(e)[:160]}")


def hedge_weights(snap: TargetSnapshot, spot_held_frac: Any) -> Tuple[Optional[Dict[str, Decimal]], str]:
    """(weights with the HYPE hedge applied, ""), or (None, why) when the snapshot wants a hedge and the spot held this cycle is unread,
    negative or not finite: the caller then holds the HYPE symbol (no opening, no reduction). The short is never larger than the spot
    held (hl_core_exec.perp_targets' rule)."""
    w = dict(snap.weights)
    if not snap.hedge_frac:
        return w, ""
    try:
        held = fin(spot_held_frac, "spot_held_frac") if spot_held_frac is not None else None
    except BridgeError:
        held = None
    if held is None or held < 0:
        return None, f"{snap.strategy_id} {HEDGE_COIN}: spot held unread or invalid this cycle: the hedge leg holds"
    hedge = min(snap.hedge_frac, held)
    if hedge:
        w[HEDGE_COIN] = w.get(HEDGE_COIN, Decimal(0)) - hedge
    return w, ""


# ------------------------------------------------------------------------------------------------ inputs
@dataclass(frozen=True)
class Quote:
    """A top of book stamped recv_ms on THIS machine's clock when it arrived (never the exchange's stamp)."""
    bid: Decimal
    ask: Decimal
    recv_ms: int

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2


@dataclass(frozen=True)
class BridgeInputs:
    positions: Mapping[str, Mapping[str, Decimal]]            # strategy_id -> symbol -> signed base qty (the strategy's own), VENUE-
                                                              # RECONCILED: every fill of it, one whose answer was lost too (B7, B8)
    quotes: Mapping[str, Quote]
    equity_usd: Optional[Decimal]
    capital_usd: Mapping[str, Decimal]                        # strategy_id -> capital its weights are fractions of
    steps: Mapping[str, Decimal] = field(default_factory=dict)
    spot_held_frac: Optional[Decimal] = None                  # HYPE spot held NOW, as a fraction of carry capital; None: unread -> HYPE holds
    positions_ms: Optional[int] = None                        # this machine's wall ms the positions were read at the venue (B8);
                                                              # None (or not an int, or future-dated): B8 never escalates


@dataclass(frozen=True)
class BridgeFlags:
    halt: bool = False
    flatten: bool = False
    flatten_epoch_ms: int = 0                                 # names the flatten request (B6): required (> 0) whenever flatten

    def __post_init__(self) -> None:
        if self.flatten and (type(self.flatten_epoch_ms) is not int or self.flatten_epoch_ms <= 0):
            raise BridgeError("a FLATTEN must name its request: flatten_epoch_ms > 0 (an epoch of 0 would reuse one id for every flatten)")

    @classmethod
    def from_files(cls, halt_files: Sequence[Path] = (), flatten_files: Sequence[Path] = (), flatten_epoch_ms: int = 0) -> "BridgeFlags":
        """flatten_epoch_ms 0 here means: name the request by the newest FLATTEN file's mtime (a re-written file is a new request)."""
        epochs: List[int] = []
        for p in flatten_files:
            try:
                epochs.append(max(1, Path(p).stat().st_mtime_ns // 1_000_000))
            except OSError:
                continue                                      # not there (or gone since): not a flatten request
        epoch = int(flatten_epoch_ms) if flatten_epoch_ms else (max(epochs) if epochs else 0)
        return cls(any(Path(p).exists() for p in halt_files), bool(epochs), epoch if epochs else int(flatten_epoch_ms))


@dataclass(frozen=True)
class BridgeConfig:
    per_coin_lev_cap: Decimal = PER_COIN_LEV_CAP
    gross_lev_cap: Decimal = GROSS_LEV_CAP
    carry_max_age_ms: int = CARRY_MAX_AGE_MS
    fade_max_age_ms: int = FADE_MAX_AGE_MS
    max_quote_age_ms: int = MAX_QUOTE_AGE_MS
    open_slip: Decimal = OPEN_SLIP
    stop_dist: Decimal = STOP_DIST
    order_leverage: Decimal = Decimal("1")
    min_notional: Decimal = HL_MIN_NOTIONAL

    def __post_init__(self) -> None:
        for name, v, hi in (("per_coin_lev_cap", self.per_coin_lev_cap, MAX_PER_COIN_LEV), ("gross_lev_cap", self.gross_lev_cap, MAX_GROSS_LEV),
                            ("open_slip", self.open_slip, R.PRICE_BAND), ("stop_dist", self.stop_dist, R.STOP_MAX_DIST),
                            ("order_leverage", self.order_leverage, R.LEVERAGE_CEILING)):
            if not (isinstance(v, Decimal) and v.is_finite() and Decimal(0) < v <= hi):
                raise BridgeError(f"{name} {v!r} must be a Decimal above 0 and at most {hi}")
        if any(type(a) is not int or a <= 0 for a in (self.carry_max_age_ms, self.fade_max_age_ms, self.max_quote_age_ms)):
            raise BridgeError("ages must be positive integers (ms)")


# ------------------------------------------------------------------------------------------------ the plan (pure)
@dataclass(frozen=True)
class Leg:
    cloid: str
    strategy_id: str
    symbol: str
    side: str                       # R.BUY | R.SELL
    qty: Decimal
    ref_px: Decimal                 # the mid it was sized at
    reduce_only: bool
    action: str                     # R.OPEN | R.REDUCE | R.FLATTEN
    role: str
    target_ts_ms: int
    netted_from: Tuple[str, ...] = ()

    def to_json(self) -> Dict[str, Any]:
        d = asdict(self)
        d.update(qty=str(self.qty), ref_px=str(self.ref_px), netted_from=list(self.netted_from))
        return d


@dataclass(frozen=True)
class BridgePlan:
    legs: Tuple[Leg, ...]
    refused: Tuple[str, ...]
    snapshots: Mapping[str, TargetSnapshot]
    netting: Mapping[str, Any] = field(default_factory=dict)

    def to_json(self) -> Dict[str, Any]:
        return {"legs": [l.to_json() for l in self.legs], "refused": list(self.refused),
                "snapshots": {k: v.to_json() for k, v in sorted(self.snapshots.items())}, "netting": _plain(self.netting)}


def _plain(x: Any) -> Any:
    if isinstance(x, Decimal):
        return str(x)
    if isinstance(x, Mapping):
        return {str(k): _plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_plain(v) for v in x]
    return x


def _quote_ok(q: Optional[Quote], now_ms: int, max_age_ms: int) -> Optional[str]:
    if not isinstance(q, Quote):
        return "no quote"
    try:
        bid, ask = fin(q.bid, "bid"), fin(q.ask, "ask")
    except BridgeError as e:
        return str(e)
    if bid <= 0 or ask <= 0 or bid >= ask:
        return "crossed or non-positive quote"
    if type(q.recv_ms) is not int or now_ms - q.recv_ms > max_age_ms or q.recv_ms - now_ms > R.MAX_CLOCK_SKEW_MS:
        return "stale quote"
    return None


def _quote_prices(q: Optional[Quote]) -> bool:
    """A quote that can price a reduction (any age): two positive finite numbers, not crossed."""
    try:
        return isinstance(q, Quote) and 0 < fin(q.bid) < fin(q.ask)
    except BridgeError:
        return False


def split_legs(cur: Decimal, tgt: Decimal) -> List[Tuple[str, str, Decimal]]:
    """[(role, side, qty)]: the reducing part of cur -> tgt first, then the part that adds risk (past zero, or beyond cur)."""
    out: List[Tuple[str, str, Decimal]] = []
    if cur != 0 and (_sign(tgt) != _sign(cur) or abs(tgt) < abs(cur)):
        red = abs(cur) if _sign(tgt) != _sign(cur) else abs(cur) - abs(tgt)
        out.append((REDUCE_ROLE, R.SELL if cur > 0 else R.BUY, red))
    base = cur if cur != 0 and _sign(tgt) == _sign(cur) else Decimal(0)
    if tgt != 0 and abs(tgt) > abs(base):
        out.append((OPEN_ROLE, R.BUY if tgt > base else R.SELL, abs(tgt - base)))
    return out


def _targets(snap: TargetSnapshot, inp: BridgeInputs, cfg: BridgeConfig, refused: List[str]) -> Dict[str, Decimal]:
    """Per-symbol target qty for one strategy, floored toward zero, clamped to the per-coin cap (B3). Symbols without a usable mid hold."""
    raw_cap = inp.capital_usd.get(snap.strategy_id)
    out: Dict[str, Decimal] = {}
    try:
        cap = fin(raw_cap, f"capital[{snap.strategy_id}]") if raw_cap is not None else None
    except BridgeError:
        cap = None
    eq = _equity(inp)
    for sym, w in sorted(snap.weights.items()):
        if w == 0:                                             # a zero target needs no capital and no price: it is flat
            out[sym] = Decimal(0)
            continue
        if cap is None or cap <= 0:
            refused.append(f"{snap.strategy_id} {sym}: capital unknown or not positive: hold")
            continue
        q = inp.quotes.get(sym)
        if not _quote_prices(q):
            refused.append(f"{snap.strategy_id} {sym}: no quote to size from: hold")
            continue
        mid = q.mid
        step = inp.steps.get(sym, DEFAULT_STEP)
        notional = w * cap
        if eq is not None:
            lim = cfg.per_coin_lev_cap * eq
            if abs(notional) > lim:
                refused.append(f"{snap.strategy_id} {sym}: target {abs(notional)} USD clamped to the per-coin cap {lim} USD")
                notional = lim * _sign(notional)
        out[sym] = floor_toward_zero(notional / mid, step)
    return out


def _equity(inp: BridgeInputs) -> Optional[Decimal]:
    try:
        eq = fin(inp.equity_usd, "equity_usd") if inp.equity_usd is not None else None
    except BridgeError:
        return None
    return eq if eq is not None and eq > 0 else None


def plan_legs(snapshots: Mapping[str, TargetSnapshot], inp: BridgeInputs, flags: BridgeFlags, now_ms: int,
              cfg: BridgeConfig = BridgeConfig()) -> BridgePlan:
    """Every leg this cycle would send, reduction first (B1), with every opening refused that B2/B3 refuse. Pure: no clock, no I/O."""
    refused: List[str] = []
    eq = _equity(inp)
    if eq is None:
        refused.append("equity unread or not finite-positive: openings refused")
    if flags.halt:
        refused.append("HALT: openings refused")
    wanted: Dict[str, Dict[str, Decimal]] = {}
    ts_of: Dict[str, int] = {}
    for sid, snap in sorted(snapshots.items()):
        held = {s: q for s, q in (inp.positions.get(sid) or {}).items()}
        if flags.flatten:
            wanted[sid] = {s: Decimal(0) for s in held}
            ts_of[sid] = int(flags.flatten_epoch_ms)
            continue
        if snap.state in (CORRUPT, MISSING):
            refused.append(f"{sid}: {snap.state} ({snap.reason}): hold")
            continue
        w, why = hedge_weights(snap, inp.spot_held_frac)
        hold: frozenset = frozenset()
        if w is None:                                          # the hedge cannot be sized this cycle: HYPE neither opens nor reduces
            refused.append(why)
            w, hold = {s: v for s, v in snap.weights.items() if s != HEDGE_COIN}, frozenset({HEDGE_COIN})
        t = _targets(replace(snap, weights=w), inp, cfg, refused)
        for s in held:                                         # a position its strategy no longer lists goes to 0
            if s not in w and s not in hold:
                t[s] = Decimal(0)
        wanted[sid] = t
        ts_of[sid] = snap.ts_ms
    if eq is not None:                                         # B3, the gross cap: pro rata, floored, only ever shrinking
        gross = sum((abs(q) * inp.quotes[s].mid for t in wanted.values() for s, q in t.items() if _quote_prices(inp.quotes.get(s))),
                    Decimal(0))
        lim = cfg.gross_lev_cap * eq
        if gross > lim:
            k = lim / gross
            refused.append(f"gross target {gross.quantize(Decimal('0.01'))} USD above the {lim} USD cap: targets scaled by {k:.6f}")
            for sid, t in wanted.items():
                for s, q in t.items():
                    t[s] = floor_toward_zero(q * k, inp.steps.get(s, DEFAULT_STEP))
    legs: List[Leg] = []
    for sid in sorted(wanted):
        snap = snapshots[sid]
        held = inp.positions.get(sid) or {}
        for sym in sorted(set(wanted[sid]) | set(held)):
            if sym not in wanted[sid]:
                continue
            try:
                cur = fin(held.get(sym, Decimal(0)), f"position {sid} {sym}")
            except BridgeError as e:
                refused.append(f"{sid} {sym}: {e}: hold")
                continue
            tgt = wanted[sid][sym]
            q = inp.quotes.get(sym)
            for role, side, qty in split_legs(cur, tgt):
                if qty <= 0:
                    continue
                if not _quote_prices(q):
                    refused.append(f"{sid} {sym} {role}: no quote to price it")
                    continue
                notional = qty * q.mid
                whole_close = role == REDUCE_ROLE and tgt == 0
                if notional < cfg.min_notional and not whole_close:
                    refused.append(f"{sid} {sym} {role}: {notional.quantize(Decimal('0.01'))} USD under the ${cfg.min_notional} minimum")
                    continue
                if role == OPEN_ROLE:
                    why = []
                    if flags.flatten or flags.halt:
                        why.append("HALT/FLATTEN")
                    if snap.state != FRESH:
                        why.append(f"source {snap.state}")
                    if eq is None:
                        why.append("equity unread")
                    qw = _quote_ok(q, now_ms, cfg.max_quote_age_ms)
                    if qw:
                        why.append(qw)
                    if why:
                        refused.append(f"{sid} {sym} open {side} {qty}: refused ({'; '.join(why)})")
                        continue
                action = R.FLATTEN if flags.flatten else (R.REDUCE if role == REDUCE_ROLE else R.OPEN)
                cid = bridge_cloid(sid, ts_of[sid], sym, side, role, qty if role == REDUCE_ROLE else None)
                legs.append(Leg(cid, sid, sym, side, qty, q.mid, role == REDUCE_ROLE, action, role, ts_of[sid]))
    legs.sort(key=lambda l: 0 if l.reduce_only else 1)          # B1: stable, reductions first
    return BridgePlan(tuple(legs), tuple(refused), dict(snapshots))


def net_plan(plan: BridgePlan, now_ms: int, requested: bool = False) -> BridgePlan:
    """Cross-strategy netting is hard-disabled (NETTING_DISABLED, module docstring): the plan comes back exactly as given, every leg
    under its own strategy, and the netting record says netting was requested and why it is off."""
    intents = [{"cloid": l.cloid, "pod": l.strategy_id, "symbol": l.symbol, "side": 1 if l.side == R.BUY else -1, "qty": l.qty,
                "ref_px": l.ref_px, "ts_ms": int(now_ms), "reduce_only": l.reduce_only, "is_risk_reduction": l.reduce_only,
                "action": l.action} for l in plan.legs]
    rec = dict(NS.net_pod_intents(intents, enabled=False, now_ms=int(now_ms)).record())
    rec.update(requested=bool(requested), disabled_reason=NETTING_DISABLED)
    return replace(plan, netting=rec)


# ------------------------------------------------------------------------------------------------ dispatch ledger (B4)
@dataclass
class LedgerHistory:
    seen: set = field(default_factory=set)                # every cloid dispatched (an opening in here never goes again)
    attempts: Dict[str, int] = field(default_factory=dict)  # a reduction's plan id -> attempts dispatched so far
    filled: set = field(default_factory=set)              # plan ids of reductions some attempt of which came back FILLED
    last: Dict[Tuple[str, str], Dict[str, Any]] = field(default_factory=dict)  # (strategy, symbol) -> its last reduction attempt (B7)
    stuck: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = field(default_factory=dict)  # escalated past, still unsettled (B8)
    reductions: Dict[str, Dict[str, Any]] = field(default_factory=dict)  # every reduction attempt dispatched, by its cloid
    operator: Dict[str, Dict[str, Any]] = field(default_factory=dict)    # attempts the owner settled by hand (operator_settle, B8)


class DispatchLedger:
    """Bridge cloids dispatched to the router: one fsync'd JSON line each, written BEFORE the router call ({"k": "dispatch"}), and
    its answer appended after it ({"k": "outcome"}). A line without "k" (the first format) is a dispatch whose base is its cloid."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def history(self) -> LedgerHistory:
        h = LedgerHistory()
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return h
        by_cloid: Dict[str, Dict[str, Any]] = {}
        for ln in raw.split(b"\n"):
            try:
                j = json.loads(ln.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue                                   # a torn last line: its router call never happened
            if not isinstance(j, dict) or not isinstance(j.get("cloid"), str):
                continue
            c = j["cloid"].lower()
            base = j["base"].lower() if isinstance(j.get("base"), str) else c
            if j.get("k") == "outcome":
                if j.get("status") == R.FILLED:
                    h.filled.add(base)
                if c in by_cloid:
                    by_cloid[c].update(status=j.get("status"), filled=_dec_or_none(j.get("filled_qty")), resolved_ms=_int(j.get("t_ms")))
                    if j.get("via") == "operator":
                        h.operator[c] = {"status": j.get("status"), "filled": _dec_or_none(j.get("filled_qty")), "t_ms": _int(j.get("t_ms"))}
                    else:
                        h.operator.pop(c, None)            # a later venue answer supersedes the owner's
                continue
            if j.get("k") == "escalate":
                if c in by_cloid:
                    h.stuck.setdefault((str(j.get("strategy_id")), str(j.get("symbol"))), {})[c] = by_cloid[c]
                continue
            h.seen.add(c)
            h.attempts[base] = h.attempts.get(base, 0) + 1
            if j.get("role") == REDUCE_ROLE:
                by_cloid[c] = h.last[(str(j.get("strategy_id")), str(j.get("symbol")))] = _attempt(
                    c, base, str(j.get("router_cloid") or ""), _dec_or_none(j.get("from_pos")), _int(j.get("t_ms")), _dec_or_none(j.get("qty")),
                    j.get("side") if j.get("side") in (R.BUY, R.SELL) else None)
        h.stuck = {k: v for k, v in ((k, {c: a for c, a in v.items() if a["status"] in _UNSETTLED}) for k, v in h.stuck.items()) if v}
        h.reductions = by_cloid
        return h

    def seen(self) -> set:
        return self.history().seen

    def record(self, leg: Leg, now_ms: int, base: Optional[str] = None, attempt: int = 0, router_cloid: str = "",
               from_pos: Optional[Decimal] = None) -> None:
        inflight.append_lines(self.path, [{"k": "dispatch", "cloid": leg.cloid, "base": base or leg.cloid, "attempt": int(attempt),
                                           "strategy_id": leg.strategy_id, "symbol": leg.symbol, "side": leg.side, "qty": str(leg.qty),
                                           "role": leg.role, "t_ms": int(now_ms), "router_cloid": router_cloid,
                                           "from_pos": None if from_pos is None else str(from_pos)}], sync=True)

    def record_escalate(self, att: Mapping[str, Any], strategy_id: str, symbol: str, now_ms: int) -> None:
        inflight.append_lines(self.path, [{"k": "escalate", "cloid": att["cloid"], "base": att["base"], "strategy_id": strategy_id,
                                           "symbol": symbol, "router_cloid": att["router_cloid"], "t_ms": int(now_ms)}], sync=True)

    def record_outcome(self, cloid: str, base: str, status: str, filled_qty: Optional[Decimal], now_ms: int, via: str = "router") -> None:
        inflight.append_lines(self.path, [{"k": "outcome", "cloid": cloid, "base": base, "status": str(status),
                                           "filled_qty": None if filled_qty is None else str(filled_qty), "t_ms": int(now_ms),
                                           "via": via}], sync=True)


def _dec_or_none(x: Any) -> Optional[Decimal]:
    try:
        d = Decimal(str(x)) if x is not None and not isinstance(x, float) else None
    except (InvalidOperation, ValueError):
        return None
    return d if d is not None and d.is_finite() else None


def _int(x: Any) -> int:
    return x if type(x) is int else 0


def _attempt(cloid: str, base: str, router_cloid: str, from_pos: Optional[Decimal], t_ms: int, qty: Optional[Decimal],
             side: Optional[str] = None) -> Dict[str, Any]:
    return {"cloid": cloid, "base": base, "router_cloid": router_cloid, "from_pos": from_pos, "t_ms": t_ms, "qty": qty, "side": side,
            "status": None, "filled": None, "resolved_ms": t_ms}


def operator_settle(ledger_path: Path, cloid: str, status: str, filled_qty: Optional[Decimal], now_ms: int, *,
                    owner: str) -> Dict[str, Any]:
    """OWNER ONLY (B8): settle a reduction attempt by hand, after checking the venue, so the bridge stops holding on it (its openings
    included). Appends {"k": "outcome", "via": "operator", "owner": ...}, which DispatchLedger.history() reads like a venue answer
    (a later venue answer supersedes it). No runner, route or bridge code path calls this. status: FILLED / PARTIAL (filled_qty > 0,
    at most the attempt's qty) or REJECTED (never filled; filled_qty None or 0). The cloid must be a reduction in the ledger."""
    if not isinstance(owner, str) or not owner.strip():
        raise BridgeError("operator_settle: owner must name who settled it")
    if status not in OPERATOR_STATUSES:
        raise BridgeError(f"operator_settle: status {status!r} is not one of {sorted(OPERATOR_STATUSES)}")
    if type(now_ms) is not int or now_ms <= 0:
        raise BridgeError("operator_settle: now_ms must be a positive int (ms)")
    led = DispatchLedger(ledger_path)
    c = str(cloid).lower()
    att = led.history().reductions.get(c)
    if att is None:
        raise BridgeError(f"operator_settle: {cloid} is not a reduction attempt in {Path(ledger_path).name}")
    if status == R.REJECTED:
        if filled_qty is not None and fin(filled_qty, "filled_qty") != 0:
            raise BridgeError("operator_settle: a REJECTED attempt filled nothing")
        filled = Decimal(0)
    else:
        filled = fin(filled_qty, "filled_qty") if filled_qty is not None else Decimal(0)
        if filled <= 0 or (att["qty"] is not None and filled > att["qty"]):
            raise BridgeError(f"operator_settle: filled_qty {filled_qty!r} must be above 0 and at most the attempt's {att['qty']}")
    line = {"k": "outcome", "cloid": c, "base": att["base"], "status": status, "filled_qty": str(filled), "t_ms": now_ms,
            "via": "operator", "owner": owner.strip()[:64]}
    inflight.append_lines(led.path, [line], sync=True)
    return line


def router_cloid_of(it: R.RailOrderIntent) -> str:
    """The id the router will derive for this intent (its _check), known before the call so the ledger can name it (B7)."""
    try:
        return R.derive_cloid(it.venue, it.strategy_id, it.symbol, it.side, it.qty, R.price_bucket(it.price), it.nonce_bucket,
                              market_type=it.market_type, reduce_only=it.risk_reducing)
    except (ArithmeticError, ValueError):
        return ""


# ------------------------------------------------------------------------------------------------ the bridge
class HlCarryAndFadeBridge:
    """load -> plan -> net -> dispatch. router None: a dry-run plan, nothing sent, the ledger untouched."""

    def __init__(self, *, router: Optional[R.HLUniversalRouter] = None, carry_source: Source = DEFAULT_CARRY_TARGETS,
                 fade_source: Source = DEFAULT_FADE_SIGNAL, config: BridgeConfig = BridgeConfig(),
                 ledger_path: Optional[Path] = None, netting: Optional[bool] = None, env: Optional[Mapping[str, str]] = None):
        if router is not None and not isinstance(router, R.HLUniversalRouter):
            raise BridgeError("router must be an HLUniversalRouter (STRICT_MAINNET_ONLY: the Hyperliquid rail)")
        self.router, self.carry_source, self.fade_source, self.cfg = router, carry_source, fade_source, config
        self.ledger = DispatchLedger(ledger_path) if ledger_path is not None else (DispatchLedger(DEFAULT_LEDGER) if router else None)
        self.netting_requested = NS.netting_enabled(env) if netting is None else netting is True
        self.netting = False                                  # hard-disabled: NETTING_DISABLED
        self._mem_attempts: Dict[str, int] = {}              # attempts this process dispatched, should the ledger not record them
        self._mem_last: Dict[Tuple[str, str], Dict[str, Any]] = {}   # the last reduction attempt per (strategy, symbol), likewise (B7)
        self._holds: Dict[Tuple[str, str], int] = {}                 # consecutive lookup-first holds per (strategy, symbol) (B8)
        self._stuck: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}   # escalated attempts still unsettled (B8)
        self._settled: set = set()                                   # stuck attempts resolved in this process
        self._alert_at: Dict[Tuple[str, str], int] = {}              # last B8 alert per (strategy, symbol), for the hourly repeat
        self.last_alerts: List[str] = []

    def snapshots(self, now_ms: int) -> Dict[str, TargetSnapshot]:
        return {CARRY_STRATEGY_ID: load_carry_snapshot(self.carry_source, now_ms, self.cfg.carry_max_age_ms),
                FADE_STRATEGY_ID: load_fade_snapshot(self.fade_source, now_ms, self.cfg.fade_max_age_ms)}

    def plan(self, inp: BridgeInputs, flags: BridgeFlags, now_ms: int) -> BridgePlan:
        return net_plan(plan_legs(self.snapshots(now_ms), inp, flags, now_ms, self.cfg), now_ms, self.netting_requested)

    def order_for(self, leg: Leg, q: Quote) -> R.HLUniversalOrderIntent:
        """The router intent of one leg: IOC through the touch (openings by open_slip, reductions by the router's EXIT_SLIPPAGE), an
        exchange stop stop_dist away on every opening, the bridge cloid as the nonce bucket so the decision fixes the router's id."""
        buy = leg.side == R.BUY
        slip = R.EXIT_SLIPPAGE if leg.reduce_only else self.cfg.open_slip
        touch = q.ask if buy else q.bid
        px = _round_sig(touch * (1 + slip), ROUND_CEILING) if buy else _round_sig(touch * (1 - slip), ROUND_FLOOR)
        stop = None
        if not leg.reduce_only:
            stop = (_round_sig(px * (1 - self.cfg.stop_dist), ROUND_FLOOR) if buy
                    else _round_sig(px * (1 + self.cfg.stop_dist), ROUND_CEILING))
        return R.HLUniversalOrderIntent(strategy_id=leg.strategy_id, symbol=leg.symbol, side=leg.side, qty=leg.qty, price=px,
                                        nonce_bucket=leg.cloid, action=leg.action, reduce_only=leg.reduce_only,
                                        leverage=self.cfg.order_leverage, stop_loss_trigger=stop, exec_style=R.TAKER_IOC,
                                        market_type=R.PERP, bid=q.bid, ask=q.ask, quote_recv_ms=q.recv_ms)

    def dispatch(self, plan: BridgePlan, inp: BridgeInputs, now_ms: int) -> List[Dict[str, Any]]:
        """B1 and B4: reductions first; an opening dispatched before never goes again; a reduction goes again under its next attempt id
        unless that exact reduction already came back FILLED."""
        out: List[Dict[str, Any]] = []
        hist = self.ledger.history() if (self.router is not None and self.ledger is not None) else LedgerHistory()
        self.last_alerts = []
        if self.router is not None:
            self._apply_operator(hist, now_ms)
        stuck_held = self._settle_stuck(hist, now_ms) if self.router is not None else []
        reduction_failed = bool(stuck_held)
        for leg in plan.legs:
            base = leg.cloid.lower()
            row = {"cloid": leg.cloid, "base_cloid": leg.cloid, "attempt": 0, "strategy_id": leg.strategy_id, "symbol": leg.symbol,
                   "side": leg.side, "qty": str(leg.qty), "reduce_only": leg.reduce_only, "action": leg.action, "router_cloid": "",
                   "reasons": []}
            if not leg.reduce_only and reduction_failed:
                out.append({**row, "status": HELD, "reasons": ["a reduction this cycle did not complete"] + stuck_held})
                continue
            if self.router is None:
                out.append({**row, "status": PLANNED_DRY_RUN})
                continue
            if leg.reduce_only:
                if base in hist.filled:
                    out.append({**row, "status": DUPLICATE_BRIDGE, "reasons": ["this exact reduction already came back FILLED"]})
                    continue
                held = [] if leg.action == R.FLATTEN else self._lookup_first(leg, inp, hist, now_ms)
                if held:
                    reduction_failed = True
                    out.append({**row, "status": HELD_LOOKUP, "reasons": held})
                    continue
                stuck = self._stuck.get((leg.strategy_id, leg.symbol)) if leg.action != R.FLATTEN else None
                if stuck:                                  # B8: openings wait for the old attempt; this one is sized net of it
                    reduction_failed = True
                    qtys = [a["qty"] for a in stuck.values() if a.get("side") in (None, leg.side)]
                    net = Decimal(0) if any(q is None for q in qtys) else leg.qty - sum(qtys, Decimal(0))
                    names = ", ".join(sorted(stuck))
                    if net <= 0:
                        why = (f"LOOKUP_FIRST_BOUND: net of the unsettled attempt(s) {names} (treated as filled) nothing of this "
                               f"{leg.side} {leg.qty} is left: held until they resolve or the owner settles them")
                        self._repeat_alert((leg.strategy_id, leg.symbol), now_ms, f"ALERT {why}")
                        out.append({**row, "status": HELD_LOOKUP, "reasons": [why]})
                        continue
                    nid = bridge_cloid(leg.strategy_id, leg.target_ts_ms, leg.symbol, leg.side, leg.role, net)
                    leg, base = replace(leg, qty=net, cloid=nid), nid.lower()
                    row.update(cloid=nid, base_cloid=nid, qty=str(net))
                    row["reasons"].append(f"LOOKUP_FIRST_BOUND: sized net of the unsettled attempt(s) {names} (treated as filled); "
                                          "reduce-only; openings held until they resolve")
                    if base in hist.filled:
                        out.append({**row, "status": DUPLICATE_BRIDGE, "reasons": ["this exact reduction already came back FILLED"]})
                        continue
                attempt = max(hist.attempts.get(base, 0), self._mem_attempts.get(base, 0))
                send = replace(leg, cloid=attempt_cloid(leg.cloid, attempt))
            else:
                if base in hist.seen:
                    out.append({**row, "status": DUPLICATE_BRIDGE, "reasons": ["bridge cloid already dispatched"]})
                    continue
                attempt, send = 0, leg
            row.update(cloid=send.cloid, attempt=attempt)
            it = self.order_for(send, inp.quotes[leg.symbol])
            rc = router_cloid_of(it)
            from_pos = (inp.positions.get(leg.strategy_id) or {}).get(leg.symbol, Decimal(0))
            if leg.reduce_only:
                cur_att = _attempt(send.cloid.lower(), base, rc, from_pos, int(now_ms), leg.qty, leg.side)
                self._mem_last[(leg.strategy_id, leg.symbol)] = hist.last[(leg.strategy_id, leg.symbol)] = cur_att
            try:
                self.ledger.record(send, now_ms, base=leg.cloid, attempt=attempt, router_cloid=rc, from_pos=from_pos)
            except OSError as e:
                if not leg.reduce_only:                    # an opening never goes without its ledger line; a reduction always may
                    out.append({**row, "status": R.BLOCKED, "reasons": [f"LEDGER_UNAVAILABLE:{type(e).__name__}"]})
                    continue
                row["reasons"].append(f"LEDGER_UNAVAILABLE:{type(e).__name__}")
            hist.seen.add(send.cloid.lower())
            hist.attempts[base] = attempt + 1
            self._mem_attempts[base] = attempt + 1
            res = self.router.execute(it)
            try:
                self.ledger.record_outcome(send.cloid, leg.cloid, res.status, res.filled_qty, now_ms)
            except OSError as e:                           # the next cycle then retries a reduction (reduce-only bounds it)
                row["reasons"].append(f"LEDGER_OUTCOME_UNAVAILABLE:{type(e).__name__}")
            if leg.reduce_only:
                cur_att.update(status=res.status, filled=res.filled_qty)
                if res.status == R.FILLED:
                    hist.filled.add(base)
                elif res.status not in _REDUCTION_DONE:
                    reduction_failed = True
            out.append({**row, "status": res.status, "router_cloid": res.cloid, "reasons": row["reasons"] + list(res.reasons),
                        "filled_qty": None if res.filled_qty is None else str(res.filled_qty)})
        return out

    def _probe(self, att: Mapping[str, Any], symbol: str, now_ms: int) -> Tuple[Optional[str], Optional[Decimal], str, bool]:
        """(status, filled, why, may_escalate) of an unsettled attempt at the venue. status None: still unsettled, for `why`;
        may_escalate: the venue could not be asked, or answered a status the transport cannot map (B8), never a known RESTING."""
        rc = att["router_cloid"]
        try:
            raw = self.router.transport.lookup_order_by_cloid(R.VENUE_HL, symbol, rc) if rc else None
        except Exception as e:                             # the venue cannot be asked: no blind re-send
            return None, None, f"LOOKUP_FIRST_UNAVAILABLE:{type(e).__name__}: attempt {att['cloid']} unsettled", True
        if raw is None:
            if now_ms - att["t_ms"] < REDUCE_LOOKUP_GRACE_MS:
                return None, None, f"LOOKUP_FIRST: attempt {att['cloid']} not found yet; looked up again next cycle", False
            return NOT_FOUND, Decimal(0), "", False
        status, filled = R._answer(raw)                   # the router's own reading of a venue answer
        if status in (R.FILLED, R.PARTIAL):
            return status, filled if filled is not None and filled > 0 else att["qty"], "", False
        if status in (R.REJECTED, R.DRY_RUN):
            return R.REJECTED, Decimal(0), "", False
        return None, None, f"LOOKUP_FIRST: attempt {att['cloid']} is {status} at the venue", status == R.UNKNOWN

    def _settle(self, att: Dict[str, Any], status: str, filled: Optional[Decimal], hist: LedgerHistory, now_ms: int) -> None:
        att.update(status=status, filled=filled, resolved_ms=int(now_ms))
        if status == R.FILLED:
            hist.filled.add(att["base"])
        try:
            self.ledger.record_outcome(att["cloid"], att["base"], status, filled, now_ms, via="lookup")
        except OSError:                                    # settled in memory; a restart looks it up again
            pass

    def _alert(self, key: Tuple[str, str], now_ms: int, msg: str) -> None:
        """A one-off B8 event (escalation, late fill, owner settle): always raised; it restarts the key's repeat clock."""
        self._alert_at[key] = int(now_ms)
        self.last_alerts.append(msg)

    def _repeat_alert(self, key: Tuple[str, str], now_ms: int, msg: str) -> None:
        """A standing B8 hold: raised at most once per BOUND_ALERT_REPEAT_MS per (strategy, symbol)."""
        last = self._alert_at.get(key)
        if last is None or now_ms - last >= BOUND_ALERT_REPEAT_MS:
            self._alert(key, now_ms, msg)

    def _last(self, key: Tuple[str, str], hist: LedgerHistory) -> Optional[Dict[str, Any]]:
        mem, led = self._mem_last.get(key), hist.last.get(key)
        return mem if mem is not None and (led is None or mem["t_ms"] >= led["t_ms"]) else led

    def _apply_operator(self, hist: LedgerHistory, now_ms: int) -> None:
        """B8: attempts the owner settled by hand (operator_settle) stop holding, in memory as in the ledger."""
        for att in self._mem_last.values():
            o = hist.operator.get(att["cloid"])
            if o is not None and att["status"] in _UNSETTLED:
                att.update(status=o["status"], filled=o["filled"], resolved_ms=o["t_ms"] or int(now_ms))
        for key in list(self._stuck):
            for c in [c for c in self._stuck[key] if c in hist.operator]:
                o = hist.operator[c]
                self._stuck[key][c].update(status=o["status"], filled=o["filled"], resolved_ms=o["t_ms"] or int(now_ms))
                del self._stuck[key][c]
                self._settled.add(c)
                self._alert(key, now_ms, f"ALERT LOOKUP_FIRST_BOUND_OPERATOR_SETTLED {key[0]}/{key[1]}: attempt {c} settled by the owner "
                                         f"as {o['status']} {o['filled']}")
            if not self._stuck[key]:
                del self._stuck[key]

    def _settle_stuck(self, hist: LedgerHistory, now_ms: int) -> List[str]:
        """B8: looks up every escalated attempt still unsettled; why the cycle's openings stay held ([] when none is left)."""
        for key, atts in hist.stuck.items():
            for c, a in atts.items():
                if c not in self._settled:
                    self._stuck.setdefault(key, {}).setdefault(c, a)
        held: List[str] = []
        for key in list(self._stuck):
            held_here: List[str] = []
            for c, att in list(self._stuck[key].items()):
                status, filled, why, _ = self._probe(att, key[1], now_ms)
                if status is None:
                    held_here.append(f"LOOKUP_FIRST_BOUND: {why}")
                    continue
                self._settle(att, status, filled, hist, now_ms)
                self._settled.add(c)
                del self._stuck[key][c]
                last = self._last(key, hist)
                if status in (R.FILLED, R.PARTIAL) and last is not None and last["cloid"] != c and last["t_ms"] > att["t_ms"]:
                    self._alert(key, now_ms, f"ALERT LOOKUP_FIRST_BOUND_LATE_FILL {key[0]}/{key[1]}: attempt {c} resolved {status} "
                                             f"{filled} after reduction attempt {last['cloid']} went while it was unsettled: check the "
                                             "venue position for a double reduction")
            if not self._stuck[key]:
                del self._stuck[key]
            if held_here:
                held += held_here
                oldest = min(a["t_ms"] for a in self._stuck[key].values())
                self._repeat_alert(key, now_ms, f"ALERT LOOKUP_FIRST_BOUND_HELD {key[0]}/{key[1]}: attempt(s) {', '.join(sorted(self._stuck[key]))} "
                                                f"unsettled for {(now_ms - oldest) // 1000} s; openings held; the owner settles them with "
                                                "operator_settle after checking the venue")
        return held

    def _read_unusable(self, prev: Mapping[str, Any], inp: BridgeInputs, now_ms: int) -> Optional[str]:
        """B8: why this cycle's position read cannot size a reduction past the bound, or None when it can (module docstring)."""
        pm = inp.positions_ms
        if type(pm) is not int:
            return "no position read time (BridgeInputs.positions_ms unset)"
        if pm > now_ms + POSITIONS_MAX_FUTURE_SKEW_MS:
            return f"the position read is stamped {pm - now_ms} ms in the future"
        if pm <= prev["t_ms"] + REDUCE_LOOKUP_GRACE_MS:
            return f"the position read ({pm}) is not later than attempt {prev['cloid']}'s dispatch + the grace"
        return None

    def _read_gate(self, key: Tuple[str, str], prev: Mapping[str, Any], inp: BridgeInputs, now_ms: int) -> List[str]:
        bad = self._read_unusable(prev, inp, now_ms)
        if bad is None:
            return []
        why = f"LOOKUP_FIRST_BOUND: an escalated attempt of {key[0]}/{key[1]} is unsettled and {bad}: held"
        self._repeat_alert(key, now_ms, f"ALERT {why}")
        return [why]

    def _lookup_first(self, leg: Leg, inp: BridgeInputs, hist: LedgerHistory, now_ms: int) -> List[str]:
        """B7: why this reduction must wait for its (strategy, symbol)'s last attempt, or [] when it may go now (B8: also once the
        last attempt has been unsettleable past REDUCE_LOOKUP_BOUND_MS with a usable read; it is then kept in _stuck, holds the
        openings, and the reduction is sized net of it in dispatch)."""
        key = (leg.strategy_id, leg.symbol)
        prev = self._last(key, hist)
        if prev is None:
            return []
        if prev["status"] in _UNSETTLED:
            if prev["cloid"] in self._stuck.get(key, {}):
                return self._read_gate(key, prev, inp, now_ms)   # escalated (also: restarted before the fresh order's line)
            status, filled, why, may_escalate = self._probe(prev, leg.symbol, now_ms)
            if status is None:
                return self._hold_or_escalate(key, prev, why, may_escalate, inp, now_ms)
            self._settle(prev, status, filled, hist, now_ms)
            self._mem_last[key] = prev
        self._holds.pop(key, None)
        cur = (inp.positions.get(leg.strategy_id) or {}).get(leg.symbol)
        if (prev["status"] in (R.FILLED, R.PARTIAL) and prev["filled"] and prev["from_pos"] is not None and cur == prev["from_pos"]
                and now_ms - prev["resolved_ms"] < REDUCE_LOOKUP_GRACE_MS):
            return [f"LOOKUP_FIRST: attempt {prev['cloid']} filled {prev['filled']}; the position read has not moved since, re-sized "
                    "from the next read"]
        return self._read_gate(key, prev, inp, now_ms) if self._stuck.get(key) else []

    def _hold_or_escalate(self, key: Tuple[str, str], prev: Dict[str, Any], why: str, may_escalate: bool, inp: BridgeInputs,
                          now_ms: int) -> List[str]:
        n = self._holds[key] = self._holds.get(key, 0) + 1
        if not may_escalate or now_ms - prev["t_ms"] < REDUCE_LOOKUP_BOUND_MS:
            return [why]
        stuck = self._stuck.get(key)
        if stuck:                                          # one escalation per key while an escalated attempt is unresolved
            msg = (f"LOOKUP_FIRST_BOUND: attempt {prev['cloid']} unsettled past the bound while escalated attempt(s) "
                   f"{', '.join(sorted(stuck))} are unresolved: held for the owner (operator_settle)")
            self._repeat_alert(key, now_ms, f"ALERT {msg}")
            return [why, msg]
        bad = self._read_unusable(prev, inp, now_ms)
        if bad is not None:                                # past the bound without a usable read: hold, and say so
            msg = f"LOOKUP_FIRST_BOUND: attempt {prev['cloid']} unsettled past the bound, but {bad}: held"
            self._repeat_alert(key, now_ms, f"ALERT {msg}")
            return [why, msg]
        self._stuck.setdefault(key, {})[prev["cloid"]] = prev
        self._holds.pop(key, None)
        self._alert(key, now_ms, f"ALERT LOOKUP_FIRST_BOUND {key[0]}/{key[1]}: attempt {prev['cloid']} unsettled after {n} hold(s) "
                                 f"over {(now_ms - prev['t_ms']) // 1000} s ({why}); treated as filled: reductions are sized net of its "
                                 f"{prev['qty']} from the position read at {inp.positions_ms}; openings held until it resolves or the "
                                 "owner settles it (operator_settle)")
        try:
            self.ledger.record_escalate(prev, key[0], key[1], now_ms)
        except OSError:                                    # kept in memory for this process
            pass
        return []

    def cycle(self, inp: BridgeInputs, flags: BridgeFlags, now_ms: int) -> Dict[str, Any]:
        plan = self.plan(inp, flags, now_ms)
        results = self.dispatch(plan, inp, now_ms)
        return {"live_order_capable": LIVE_ORDER_CAPABLE, "strict_mainnet_only": STRICT_MAINNET_ONLY,
                "execution_mode": EXECUTION_MODE if self.router is None else "ROUTED_" + ("ARMED" if self.router.owner_armed else "DISARMED"),
                "now_ms": int(now_ms), "plan": plan.to_json(), "results": results, "alerts": list(self.last_alerts)}

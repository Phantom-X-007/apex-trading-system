"""Deterministic Multi-Venue Position Reconciliation, Break-Detection & Exact PnL Attribution Engine.

Why:
    Day-1 live multi-venue trading requires a fast, auditable, zero-side-effect reconciliation
    and attribution pass before and after every cycle. A naive 2-way comparison between the
    internal OMS book and exchange-reported positions raises false alarms whenever a valid
    SentJournal intent is in flight (network RTT or timeout-after-accept), while failing to
    catch silent drift across many small legs, orphan resting orders, dropped or duplicated
    fills, fee-tier jumps (e.g., HIP-3 growth mode ending), shadow-vs-live slippage blowouts,
    or PnL accounting leaks.

What:
    Pure Python standard-library engine (zero network, zero disk I/O, zero wall-clock calls)
    using exact Decimal accounting (docs/GROUND_TRUTH.md section 0.2) and producing strict
    deterministic JSON-safe outputs (allow_nan=False):
      - reconcile_positions(): 3-way reconciliation (Internal OMS vs Exchange vs SentJournal)
      - reconcile_orders_and_fills(): orphan orders, missing/duplicate fills, fee overcharges
      - reconcile_funding(): multi-venue settled funding reconciliation
      - reconcile_shadow_vs_live(): Day-1 live vs shadow slippage blowout detector
      - attribute_pnl_waterfall(): exact 8-component zero-residual PnL identity & waterfall
      - run_full_reconciliation(): unified APEX Terminal report + plain-English executive summary

Safety:
    Report-only advisory engine. Never places/cancels orders, never holds keys, and never
    blocks risk reductions (reduce_only=True invariant, docs/GROUND_TRUTH.md section 4).
    Formal spec: docs/pending/RECONCILIATION_ATTRIBUTION_SPEC.md.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import json
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union


# ---------------------------------------------------------------------------
# Severity Levels & Canonical Break Taxonomy
# ---------------------------------------------------------------------------

SEVERITY_OK = "OK"
SEVERITY_WARN = "WARN"
SEVERITY_CRITICAL = "CRITICAL_HALT_RECOMMENDED"

SEVERITY_RANK: Dict[str, int] = {
    SEVERITY_OK: 0,
    SEVERITY_WARN: 1,
    SEVERITY_CRITICAL: 2,
}

BREAK_POSITION_DRIFT = "BREAK_POSITION_DRIFT"
BREAK_ORPHAN_EXCHANGE_ORDER = "BREAK_ORPHAN_EXCHANGE_ORDER"
BREAK_OPEN_ORDER_TERMS_MISMATCH = "OPEN_ORDER_TERMS_MISMATCH"
BREAK_MISSING_FILL = "BREAK_MISSING_FILL"
BREAK_FILL_SYMBOL_MISMATCH = "FILL_SYMBOL_MISMATCH"
BREAK_FILL_ORDER_ID_MISMATCH = "FILL_ORDER_ID_MISMATCH"
BREAK_DUPLICATE_FILL = "BREAK_DUPLICATE_FILL"
BREAK_FUNDING_MISMATCH = "BREAK_FUNDING_MISMATCH"
BREAK_FEE_OVERCHARGE = "BREAK_FEE_OVERCHARGE"
BREAK_SHADOW_SLIPPAGE_BLOWOUT = "BREAK_SHADOW_SLIPPAGE_BLOWOUT"
BREAK_PNL_RESIDUAL = "BREAK_PNL_RESIDUAL"

ALL_BREAK_CODES: Tuple[str, ...] = (
    BREAK_POSITION_DRIFT,
    BREAK_ORPHAN_EXCHANGE_ORDER,
    BREAK_OPEN_ORDER_TERMS_MISMATCH,
    BREAK_MISSING_FILL,
    BREAK_FILL_SYMBOL_MISMATCH,
    BREAK_FILL_ORDER_ID_MISMATCH,
    BREAK_DUPLICATE_FILL,
    BREAK_FUNDING_MISMATCH,
    BREAK_FEE_OVERCHARGE,
    BREAK_SHADOW_SLIPPAGE_BLOWOUT,
    BREAK_PNL_RESIDUAL,
)

# SentJournal intent lifecycle statuses (aligned with apex/desk/venue_spine.py)
PENDING_INTENT_STATUSES = frozenset({"intent", "unknown", "pending", "in_flight", "submitted", ""})
TERMINAL_ORDER_STATUSES = frozenset({"filled", "cancelled", "canceled", "rejected", "not_found", "expired"})

_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")
_TEN_THOUSAND = Decimal("10000")
_PX_REL_TOL = Decimal("1e-9")
_PNL_SHARE_EPS = Decimal("1e-12")


# Canonical 8-component PnL attribution waterfall spec:
#   Total Net PnL = Price Alpha + Funding/Carry + Spread Capture + Maker Rebates
#                 - Taker Fees - Slippage/Impact - Borrow/Financing - Collateral Haircut/FX
PNL_COMPONENT_SPECS: Tuple[Tuple[str, str, int, Tuple[str, ...]], ...] = (
    ("price_alpha_usd", "Price Alpha", 1, ("price_alpha_usd", "price_alpha")),
    ("funding_carry_usd", "Funding/Carry", 1, ("funding_carry_usd", "funding_carry", "funding_usd", "funding")),
    ("spread_capture_usd", "Spread Capture", 1, ("spread_capture_usd", "spread_capture")),
    ("maker_rebates_usd", "Maker Rebates", 1, ("maker_rebates_usd", "maker_rebates")),
    ("taker_fees_usd", "Taker Fees", -1, ("taker_fees_usd", "taker_fees")),
    ("slippage_impact_usd", "Slippage/Impact", -1, ("slippage_impact_usd", "slippage_impact")),
    ("borrow_financing_usd", "Borrow/Financing", -1, ("borrow_financing_usd", "borrow_financing")),
    (
        "collateral_haircut_fx_usd",
        "Collateral Haircut/FX",
        -1,
        ("collateral_haircut_fx_usd", "collateral_haircut_fx"),
    ),
)

_PNL_ALIAS_TO_CANONICAL: Dict[str, str] = {
    alias: canonical
    for canonical, _label, _sign, aliases in PNL_COMPONENT_SPECS
    for alias in aliases
}


# ---------------------------------------------------------------------------
# Numeric & JSON Safety Helpers
# ---------------------------------------------------------------------------


def _to_decimal(value: Any, field_name: str = "value") -> Decimal:
    """Parse a finite numeric value into exact Decimal; rejects bool, None, NaN, and Inf."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name}: expected finite number, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name}: non-finite float {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{field_name}: empty numeric string")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name}: invalid decimal string {value!r}") from exc
    else:
        raise ValueError(f"{field_name}: unsupported numeric type {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{field_name}: non-finite decimal {dec!r}")
    return dec


def _to_non_negative_decimal(value: Any, field_name: str) -> Decimal:
    dec = _to_decimal(value, field_name)
    if dec < _ZERO:
        raise ValueError(f"{field_name}: must be >= 0, got {dec}")
    return dec


def _dec_to_float(value: Decimal) -> float:
    """Convert finite Decimal to clean JSON-safe float (never -0.0, NaN, or Inf)."""
    if not value.is_finite():
        raise ValueError(f"Non-finite decimal cannot be serialized: {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"Decimal overflowed to non-finite float: {value!r}")
    return 0.0 if out == 0.0 else out


def _sanitize_json(obj: Any) -> Any:
    """Recursively convert structures to deterministic JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        return _dec_to_float(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float in JSON payload: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    raise TypeError(f"Unsupported non-JSON value type: {type(obj).__name__}")


def _worst_severity(severities: Sequence[str]) -> str:
    worst = SEVERITY_OK
    worst_rank = 0
    for sev in severities:
        rank = SEVERITY_RANK.get(sev)
        if rank is None:
            raise ValueError(f"Unknown severity level: {sev!r}")
        if rank > worst_rank:
            worst = sev
            worst_rank = rank
    return worst


def _clean_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _norm_cloid(value: Any) -> str:
    return _clean_str(value).lower()


def _canonical_symbol(value: Any) -> str:
    return _clean_str(value).upper()


def _parse_side_sign(value: Any, field_name: str = "side") -> int:
    """Return +1 for buy/long/bid and -1 for sell/short/ask (supports HL 'B'/'A' codes)."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name}: missing or invalid side {value!r}")
    if isinstance(value, (int, float, Decimal)):
        dec = _to_decimal(value, field_name)
        if dec > _ZERO:
            return 1
        if dec < _ZERO:
            return -1
        raise ValueError(f"{field_name}: zero side is invalid")
    token = str(value).strip().lower()
    if token in ("buy", "b", "bid", "long", "+1", "1"):
        return 1
    if token in ("sell", "s", "a", "ask", "short", "-1"):
        return -1
    raise ValueError(f"{field_name}: unrecognized side {value!r}")


def _first_present(mapping: Mapping[str, Any], keys: Tuple[str, ...]) -> Tuple[bool, Any]:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return True, mapping[key]
    return False, None


# ---------------------------------------------------------------------------
# Core Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PnlComponents:
    """Typed container for the 8-component exact PnL attribution identity."""

    price_alpha_usd: float = 0.0
    funding_carry_usd: float = 0.0
    spread_capture_usd: float = 0.0
    maker_rebates_usd: float = 0.0
    taker_fees_usd: float = 0.0
    slippage_impact_usd: float = 0.0
    borrow_financing_usd: float = 0.0
    collateral_haircut_fx_usd: float = 0.0

    def to_mapping(self) -> Dict[str, float]:
        return {
            "price_alpha_usd": self.price_alpha_usd,
            "funding_carry_usd": self.funding_carry_usd,
            "spread_capture_usd": self.spread_capture_usd,
            "maker_rebates_usd": self.maker_rebates_usd,
            "taker_fees_usd": self.taker_fees_usd,
            "slippage_impact_usd": self.slippage_impact_usd,
            "borrow_financing_usd": self.borrow_financing_usd,
            "collateral_haircut_fx_usd": self.collateral_haircut_fx_usd,
        }


@dataclass(frozen=True)
class ReconcileBreak:
    """Single deterministic reconciliation or attribution break."""

    code: str
    severity: str
    venue: str
    symbol: str
    message: str
    qty_diff: Optional[float] = None
    usd_diff: Optional[float] = None
    bps_diff: Optional[float] = None
    client_order_id: str = ""
    exchange_order_id: str = ""
    fill_id: str = ""
    details: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.severity not in SEVERITY_RANK:
            raise ValueError(f"Invalid break severity: {self.severity!r}")
        for attr in ("qty_diff", "usd_diff", "bps_diff"):
            val = getattr(self, attr)
            if val is not None:
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                    raise ValueError(f"ReconcileBreak.{attr} must be finite float or None, got {val!r}")

    def sort_key(self) -> Tuple[Any, ...]:
        return (
            -SEVERITY_RANK[self.severity],
            self.code,
            self.venue,
            self.symbol,
            self.client_order_id,
            self.exchange_order_id,
            self.fill_id,
            self.message,
        )

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "bps_diff": self.bps_diff,
                "client_order_id": self.client_order_id,
                "code": self.code,
                "details": self.details,
                "exchange_order_id": self.exchange_order_id,
                "fill_id": self.fill_id,
                "message": self.message,
                "qty_diff": self.qty_diff,
                "severity": self.severity,
                "symbol": self.symbol,
                "usd_diff": self.usd_diff,
                "venue": self.venue,
            }
        )


@dataclass(frozen=True)
class ReconcileReport:
    """Deterministic JSON-safe reconciliation / attribution report."""

    section: str
    status: str
    halt_recommended: bool
    breaks: Tuple[ReconcileBreak, ...]
    metrics: Dict[str, Any]
    summary: str
    as_of_ms: Optional[int] = None

    def __post_init__(self) -> None:
        if self.status not in SEVERITY_RANK:
            raise ValueError(f"Invalid report status: {self.status!r}")

    @property
    def break_count(self) -> int:
        return len(self.breaks)

    @property
    def is_clean(self) -> bool:
        return self.status == SEVERITY_OK and len(self.breaks) == 0

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "as_of_ms": self.as_of_ms,
                "break_count": len(self.breaks),
                "breaks": [b.to_dict() for b in self.breaks],
                "halt_recommended": self.halt_recommended,
                "is_clean": self.is_clean,
                "metrics": self.metrics,
                "report_only": True,
                "section": self.section,
                "status": self.status,
                "summary": self.summary,
            }
        )

    def to_json(self, indent: Optional[int] = 2) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, allow_nan=False, indent=indent)


def _sort_breaks(breaks: Sequence[ReconcileBreak]) -> Tuple[ReconcileBreak, ...]:
    return tuple(sorted(breaks, key=lambda b: b.sort_key()))


# ---------------------------------------------------------------------------
# Multi-Venue Normalization Helpers
# ---------------------------------------------------------------------------


def _normalize_venue_symbol_amounts(
    data: Union[Mapping[Any, Any], Sequence[Mapping[str, Any]]],
    *,
    field_name: str,
    amount_keys: Tuple[str, ...] = ("qty", "size", "szi", "signed_qty", "amount", "usdc", "amount_usd", "funding_usd"),
) -> Dict[Tuple[str, str], Decimal]:
    """Normalize flat, nested, tuple-keyed, or row-sequence venue/symbol amounts to Decimal."""
    out: Dict[Tuple[str, str], Decimal] = {}
    if isinstance(data, Mapping):
        for key, val in data.items():
            if isinstance(key, tuple) and len(key) == 2:
                venue = _clean_str(key[0], "default")
                symbol = _clean_str(key[1])
                if not symbol:
                    raise ValueError(f"{field_name}: empty symbol in key {key!r}")
                out[(venue, symbol)] = out.get((venue, symbol), _ZERO) + _to_decimal(val, f"{field_name}[{key!r}]")
            elif isinstance(val, Mapping):
                venue = _clean_str(key, "default")
                for sym, qty in val.items():
                    symbol = _clean_str(sym)
                    if not symbol:
                        raise ValueError(f"{field_name}: empty symbol under venue {venue!r}")
                    out[(venue, symbol)] = out.get((venue, symbol), _ZERO) + _to_decimal(
                        qty, f"{field_name}[{venue!r}][{symbol!r}]"
                    )
            else:
                symbol = _clean_str(key)
                if not symbol:
                    raise ValueError(f"{field_name}: empty symbol key")
                out[("default", symbol)] = out.get(("default", symbol), _ZERO) + _to_decimal(
                    val, f"{field_name}[{symbol!r}]"
                )
        return out

    if isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
        for idx, row in enumerate(data):
            if not isinstance(row, Mapping):
                raise ValueError(f"{field_name}[{idx}]: expected mapping, got {type(row).__name__}")
            venue = _clean_str(row.get("venue"), "default")
            found_sym, raw_sym = _first_present(row, ("symbol", "coin"))
            symbol = _clean_str(raw_sym) if found_sym else ""
            if not symbol:
                raise ValueError(f"{field_name}[{idx}]: missing symbol/coin")
            found_amt, raw_amt = _first_present(row, amount_keys)
            if not found_amt:
                raise ValueError(f"{field_name}[{idx}]: missing numeric amount in {amount_keys}")
            amt = _to_decimal(raw_amt, f"{field_name}[{idx}]")
            out[(venue, symbol)] = out.get((venue, symbol), _ZERO) + amt
        return out

    raise ValueError(f"{field_name}: unsupported container type {type(data).__name__}")


def _normalize_mark_prices(
    mark_prices: Mapping[Any, Any],
) -> Tuple[Dict[Tuple[str, str], Decimal], Dict[str, Decimal]]:
    """Build exact (venue, symbol) and symbol-fallback mark-price tables."""
    exact: Dict[Tuple[str, str], Decimal] = {}
    fallback: Dict[str, Decimal] = {}
    if not isinstance(mark_prices, Mapping):
        raise ValueError(f"mark_prices: expected mapping, got {type(mark_prices).__name__}")
    for key, val in mark_prices.items():
        if isinstance(key, tuple) and len(key) == 2:
            venue = _clean_str(key[0], "default")
            symbol = _clean_str(key[1])
            px = _to_non_negative_decimal(val, f"mark_prices[{key!r}]")
            exact[(venue, symbol)] = px
        elif isinstance(val, Mapping):
            venue = _clean_str(key, "default")
            for sym, raw_px in val.items():
                symbol = _clean_str(sym)
                px = _to_non_negative_decimal(raw_px, f"mark_prices[{venue!r}][{symbol!r}]")
                exact[(venue, symbol)] = px
        else:
            symbol = _clean_str(key)
            px = _to_non_negative_decimal(val, f"mark_prices[{symbol!r}]")
            fallback[symbol] = px
    return exact, fallback


def _lookup_mark_price(
    venue: str,
    symbol: str,
    exact: Mapping[Tuple[str, str], Decimal],
    fallback: Mapping[str, Decimal],
) -> Optional[Decimal]:
    if (venue, symbol) in exact:
        return exact[(venue, symbol)]
    if symbol in fallback:
        return fallback[symbol]
    return None


# ---------------------------------------------------------------------------
# SentJournal Folding & 3-Way Position Reconciliation
# ---------------------------------------------------------------------------


def _journal_status_phase(status: str) -> int:
    s = status.strip().lower()
    if s in ("intent", "pending", "in_flight", "submitted", ""):
        return 0
    if s == "unknown":
        return 1
    return 2


def fold_sent_journal_records(records: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Fold raw SentJournal JSONL rows per (venue, client_id) without losing intent metadata.

    In apex/desk/venue_spine.py, SentJournal.record_outcome(..., 'unknown') does not repeat
    coin/side/qty from the earlier record_intent() line. Folding orders rows for each
    (venue, client_id) by lifecycle phase and timestamp, preserving intent metadata while
    advancing status, filled_qty, avg_px, detail, and t_ms deterministically (order-invariant).
    Records without a client_id stay distinct independent intents.
    """
    grouped: Dict[Tuple[str, str], List[Tuple[int, int, Dict[str, Any]]]] = {}
    anonymous: List[Dict[str, Any]] = []

    for idx, raw in enumerate(records):
        if not isinstance(raw, Mapping):
            raise ValueError(f"pending_journal_intents[{idx}]: expected mapping, got {type(raw).__name__}")
        rec = dict(raw)
        venue = _clean_str(rec.get("venue"), "default")
        _, raw_cid = _first_present(rec, ("client_id", "cloid", "client_order_id"))
        cid = _norm_cloid(raw_cid)
        if not cid:
            rec["venue"] = venue
            anonymous.append(rec)
            continue

        status = _clean_str(rec.get("status"), "intent").lower()
        phase = _journal_status_phase(status)
        t_ms_val = int(_to_decimal(rec["t_ms"], f"intent[{idx}].t_ms")) if rec.get("t_ms") is not None else 0
        grouped.setdefault((venue, cid), []).append((phase, t_ms_val, rec))

    folded: List[Dict[str, Any]] = []
    for venue, cid in sorted(grouped):
        rows = sorted(grouped[(venue, cid)], key=lambda item: (item[0], item[1]))
        merged: Dict[str, Any] = {}
        earliest_t_ms: Optional[int] = None
        for _phase, t_ms_val, rec in rows:
            if rec.get("t_ms") is not None:
                earliest_t_ms = t_ms_val if earliest_t_ms is None else min(earliest_t_ms, t_ms_val)
            for k, v in rec.items():
                if v is not None:
                    merged[k] = v
        merged["venue"] = venue
        merged["client_id"] = cid
        if earliest_t_ms is not None:
            merged["intent_t_ms"] = earliest_t_ms
        folded.append(merged)

    return folded + anonymous


def reconcile_positions(
    internal_positions: Union[Mapping[Any, Any], Sequence[Mapping[str, Any]]],
    exchange_positions: Union[Mapping[Any, Any], Sequence[Mapping[str, Any]]],
    mark_prices: Mapping[Any, Any],
    pending_journal_intents: Optional[Sequence[Mapping[str, Any]]] = None,
    qty_tol: float = 1e-6,
    usd_tol: float = 25.0,
    critical_usd_tol: float = 500.0,
    *,
    now_ms: Optional[int] = None,
    max_intent_age_ms: Optional[int] = None,
) -> ReconcileReport:
    """Exact 3-way position reconciliation: Internal OMS vs Exchange vs SentJournal intents.

    Distinguishes legitimate in-flight SentJournal intents (status in {'intent', 'unknown'})
    from genuine unexplained drift via feasible-interval projection:
        raw_diff        = exchange_qty - internal_qty
        explained_qty   = clip(raw_diff, pending_sell_cap, pending_buy_cap)
        unexplained_qty = raw_diff - explained_qty
    Escalates to CRITICAL_HALT_RECOMMENDED when any single symbol drift exceeds critical_usd_tol,
    when aggregate unexplained portfolio drift exceeds critical_usd_tol, or when a drifted
    position has no valid positive mark price.
    """
    qty_tol_d = _to_non_negative_decimal(qty_tol, "qty_tol")
    usd_tol_d = _to_non_negative_decimal(usd_tol, "usd_tol")
    critical_usd_tol_d = _to_non_negative_decimal(critical_usd_tol, "critical_usd_tol")
    if critical_usd_tol_d < usd_tol_d:
        raise ValueError("critical_usd_tol must be >= usd_tol")
    if max_intent_age_ms is not None and max_intent_age_ms < 0:
        raise ValueError("max_intent_age_ms must be >= 0")

    internal = _normalize_venue_symbol_amounts(internal_positions, field_name="internal_positions")
    exchange = _normalize_venue_symbol_amounts(exchange_positions, field_name="exchange_positions")
    mark_exact, mark_fallback = _normalize_mark_prices(mark_prices)

    pending_buy: Dict[Tuple[str, str], Decimal] = {}
    pending_sell: Dict[Tuple[str, str], Decimal] = {}
    pending_cids: Dict[Tuple[str, str], List[str]] = {}
    ignored_terminal_intents = 0
    stale_intents: List[Dict[str, Any]] = []
    unattributed_unknown_intents: List[Dict[str, Any]] = []

    if pending_journal_intents:
        folded = fold_sent_journal_records(pending_journal_intents)
        for idx, rec in enumerate(folded):
            status = _clean_str(rec.get("status"), "intent").lower()
            if status not in PENDING_INTENT_STATUSES:
                ignored_terminal_intents += 1
                continue

            venue = _clean_str(rec.get("venue"), "default")
            _, raw_cid = _first_present(rec, ("client_id", "cloid", "client_order_id"))
            cid = _norm_cloid(raw_cid)
            found_sym, raw_sym = _first_present(rec, ("symbol", "coin"))
            symbol = _clean_str(raw_sym) if found_sym else ""

            if now_ms is not None and max_intent_age_ms is not None:
                found_t, raw_t = _first_present(rec, ("intent_t_ms", "t_ms"))
                if found_t:
                    intent_t_ms = int(_to_decimal(raw_t, f"intent[{idx}].t_ms"))
                    age_ms = int(now_ms) - intent_t_ms
                    if age_ms > max_intent_age_ms:
                        stale_intents.append(
                            {
                                "age_ms": age_ms,
                                "client_id": cid,
                                "max_intent_age_ms": int(max_intent_age_ms),
                                "status": status,
                                "symbol": symbol,
                                "venue": venue,
                            }
                        )
                        continue

            has_signed, raw_signed = _first_present(rec, ("signed_qty",))
            has_qty, raw_qty = _first_present(rec, ("remaining_qty", "qty", "sz", "size"))
            if not symbol or (not has_signed and not has_qty):
                unattributed_unknown_intents.append(
                    {"client_id": cid, "status": status, "symbol": symbol, "venue": venue}
                )
                continue

            if has_signed:
                delta = _to_decimal(raw_signed, f"intent[{idx}].signed_qty")
            else:
                qty_val = _to_decimal(raw_qty, f"intent[{idx}].qty")
                has_booked, raw_booked = _first_present(rec, ("booked_qty",))
                booked = _to_non_negative_decimal(raw_booked, f"intent[{idx}].booked_qty") if has_booked else _ZERO
                has_side, raw_side = _first_present(rec, ("side",))
                if has_side:
                    sign = _parse_side_sign(raw_side, f"intent[{idx}].side")
                    rem = max(_ZERO, abs(qty_val) - booked)
                    delta = rem if sign > 0 else -rem
                else:
                    if booked > _ZERO:
                        rem = max(_ZERO, abs(qty_val) - booked)
                        delta = rem if qty_val >= _ZERO else -rem
                    else:
                        delta = qty_val

            key = (venue, symbol)
            if delta > _ZERO:
                pending_buy[key] = pending_buy.get(key, _ZERO) + delta
            elif delta < _ZERO:
                pending_sell[key] = pending_sell.get(key, _ZERO) + delta
            if cid:
                pending_cids.setdefault(key, []).append(cid)

    all_keys = sorted(set(internal) | set(exchange) | set(pending_buy) | set(pending_sell))

    breaks: List[ReconcileBreak] = []
    position_rows: List[Dict[str, Any]] = []
    matched_count = 0
    inflight_explained_count = 0
    within_usd_tol_count = 0
    aggregate_raw_usd = _ZERO
    aggregate_explained_usd = _ZERO
    aggregate_unexplained_usd = _ZERO
    signed_unexplained_usd = _ZERO
    has_unpriced_drift = False

    for venue, symbol in all_keys:
        q_int = internal.get((venue, symbol), _ZERO)
        q_exch = exchange.get((venue, symbol), _ZERO)
        p_buy = pending_buy.get((venue, symbol), _ZERO)
        p_sell = pending_sell.get((venue, symbol), _ZERO)
        cids = sorted(set(pending_cids.get((venue, symbol), [])))

        raw_diff = q_exch - q_int
        explained = max(p_sell, min(raw_diff, p_buy))
        unexplained = raw_diff - explained

        mark_px = _lookup_mark_price(venue, symbol, mark_exact, mark_fallback)
        has_valid_mark = mark_px is not None and mark_px > _ZERO

        raw_usd: Optional[Decimal] = (raw_diff * mark_px) if has_valid_mark else None
        explained_usd: Optional[Decimal] = (explained * mark_px) if has_valid_mark else None
        unexplained_usd: Optional[Decimal] = (unexplained * mark_px) if has_valid_mark else None

        if raw_usd is not None:
            aggregate_raw_usd += abs(raw_usd)
        if explained_usd is not None:
            aggregate_explained_usd += abs(explained_usd)

        abs_unexp_qty = abs(unexplained)
        row_state = "MATCHED"

        if abs_unexp_qty <= qty_tol_d:
            if abs(explained) > qty_tol_d:
                row_state = "IN_FLIGHT_EXPLAINED"
                inflight_explained_count += 1
            else:
                row_state = "MATCHED"
                matched_count += 1
        elif not has_valid_mark:
            row_state = "BREAK_CRITICAL"
            has_unpriced_drift = True
            breaks.append(
                ReconcileBreak(
                    code=BREAK_POSITION_DRIFT,
                    severity=SEVERITY_CRITICAL,
                    venue=venue,
                    symbol=symbol,
                    qty_diff=_dec_to_float(unexplained),
                    usd_diff=None,
                    message=(
                        f"{venue}:{symbol} unexplained position drift {unexplained:+} units "
                        f"with missing/non-positive mark price (cannot bound USD exposure)"
                    ),
                    details={
                        "exchange_qty": _dec_to_float(q_exch),
                        "explained_in_flight_qty": _dec_to_float(explained),
                        "internal_qty": _dec_to_float(q_int),
                        "mark_price": None if mark_px is None else _dec_to_float(mark_px),
                        "pending_buy_cap": _dec_to_float(p_buy),
                        "pending_client_ids": cids,
                        "pending_sell_cap": _dec_to_float(p_sell),
                        "raw_qty_diff": _dec_to_float(raw_diff),
                        "reason": "missing_mark_price",
                        "unexplained_qty": _dec_to_float(unexplained),
                    },
                )
            )
        else:
            assert unexplained_usd is not None and mark_px is not None
            abs_unexp_usd = abs(unexplained_usd)
            aggregate_unexplained_usd += abs_unexp_usd
            signed_unexplained_usd += unexplained_usd

            if abs_unexp_usd <= usd_tol_d:
                row_state = "WITHIN_USD_TOL"
                within_usd_tol_count += 1
            else:
                sev = SEVERITY_CRITICAL if abs_unexp_usd > critical_usd_tol_d else SEVERITY_WARN
                row_state = "BREAK_CRITICAL" if sev == SEVERITY_CRITICAL else "BREAK_WARN"
                breaks.append(
                    ReconcileBreak(
                        code=BREAK_POSITION_DRIFT,
                        severity=sev,
                        venue=venue,
                        symbol=symbol,
                        qty_diff=_dec_to_float(unexplained),
                        usd_diff=_dec_to_float(unexplained_usd),
                        message=(
                            f"{venue}:{symbol} unexplained drift {unexplained:+} units "
                            f"({unexplained_usd:+,.2f} USD @ mark {mark_px:,.4f}; "
                            f"internal={q_int}, exchange={q_exch}, in_flight_explained={explained:+})"
                        ),
                        details={
                            "critical_usd_tol": _dec_to_float(critical_usd_tol_d),
                            "exchange_qty": _dec_to_float(q_exch),
                            "explained_in_flight_qty": _dec_to_float(explained),
                            "explained_usd": None if explained_usd is None else _dec_to_float(explained_usd),
                            "internal_qty": _dec_to_float(q_int),
                            "mark_price": _dec_to_float(mark_px),
                            "pending_buy_cap": _dec_to_float(p_buy),
                            "pending_client_ids": cids,
                            "pending_sell_cap": _dec_to_float(p_sell),
                            "qty_tol": _dec_to_float(qty_tol_d),
                            "raw_qty_diff": _dec_to_float(raw_diff),
                            "raw_usd_diff": None if raw_usd is None else _dec_to_float(raw_usd),
                            "unexplained_qty": _dec_to_float(unexplained),
                            "unexplained_usd": _dec_to_float(unexplained_usd),
                            "usd_tol": _dec_to_float(usd_tol_d),
                        },
                    )
                )

        position_rows.append(
            {
                "exchange_qty": _dec_to_float(q_exch),
                "explained_in_flight_qty": _dec_to_float(explained),
                "explained_usd": None if explained_usd is None else _dec_to_float(explained_usd),
                "internal_qty": _dec_to_float(q_int),
                "mark_price": None if mark_px is None else _dec_to_float(mark_px),
                "pending_buy_cap": _dec_to_float(p_buy),
                "pending_client_ids": cids,
                "pending_sell_cap": _dec_to_float(p_sell),
                "raw_qty_diff": _dec_to_float(raw_diff),
                "raw_usd_diff": None if raw_usd is None else _dec_to_float(raw_usd),
                "state": row_state,
                "symbol": symbol,
                "unexplained_qty": _dec_to_float(unexplained),
                "unexplained_usd": None if unexplained_usd is None else _dec_to_float(unexplained_usd),
                "venue": venue,
            }
        )

    # Aggregate portfolio drift escalation (catches multi-coin cumulative drift > critical_usd_tol)
    if aggregate_unexplained_usd > critical_usd_tol_d and not any(
        b.severity == SEVERITY_CRITICAL for b in breaks
    ):
        breaks.append(
            ReconcileBreak(
                code=BREAK_POSITION_DRIFT,
                severity=SEVERITY_CRITICAL,
                venue="ALL",
                symbol="PORTFOLIO",
                usd_diff=_dec_to_float(aggregate_unexplained_usd),
                message=(
                    f"Aggregate unexplained position drift across venues is "
                    f"${aggregate_unexplained_usd:,.2f}, exceeding critical threshold "
                    f"${critical_usd_tol_d:,.2f} (HALT recommended)"
                ),
                details={
                    "aggregate_unexplained_usd": _dec_to_float(aggregate_unexplained_usd),
                    "critical_usd_tol": _dec_to_float(critical_usd_tol_d),
                    "reason": "aggregate_unexplained_drift_exceeded",
                    "signed_unexplained_usd": _dec_to_float(signed_unexplained_usd),
                },
            )
        )

    sorted_breaks = _sort_breaks(breaks)
    status = _worst_severity([b.severity for b in sorted_breaks])
    halt_recommended = status == SEVERITY_CRITICAL

    metrics: Dict[str, Any] = {
        "aggregate_explained_usd": _dec_to_float(aggregate_explained_usd),
        "aggregate_raw_usd_diff": _dec_to_float(aggregate_raw_usd),
        "aggregate_unexplained_usd": _dec_to_float(aggregate_unexplained_usd),
        "break_count": len(sorted_breaks),
        "has_unpriced_drift": has_unpriced_drift,
        "ignored_terminal_intents": ignored_terminal_intents,
        "inflight_explained_count": inflight_explained_count,
        "matched_count": matched_count,
        "positions": position_rows,
        "positions_checked": len(position_rows),
        "signed_unexplained_usd": _dec_to_float(signed_unexplained_usd),
        "stale_intents": sorted(stale_intents, key=lambda x: (x["venue"], x["symbol"], x["client_id"])),
        "thresholds": {
            "critical_usd_tol": _dec_to_float(critical_usd_tol_d),
            "qty_tol": _dec_to_float(qty_tol_d),
            "usd_tol": _dec_to_float(usd_tol_d),
        },
        "unattributed_unknown_intents": sorted(
            unattributed_unknown_intents, key=lambda x: (x["venue"], x["symbol"], x["client_id"])
        ),
        "within_usd_tol_count": within_usd_tol_count,
    }

    if status == SEVERITY_OK:
        summary = (
            f"Positions OK: {len(position_rows)} checked "
            f"({matched_count} matched, {inflight_explained_count} in-flight explained, "
            f"{within_usd_tol_count} within USD tol); unexplained drift ${aggregate_unexplained_usd:,.2f}."
        )
    else:
        summary = (
            f"Positions {status}: {len(sorted_breaks)} break(s) across {len(position_rows)} positions; "
            f"aggregate unexplained drift ${aggregate_unexplained_usd:,.2f} "
            f"(warn>${usd_tol_d:,.2f}, critical>${critical_usd_tol_d:,.2f})."
        )

    return ReconcileReport(
        section="positions",
        status=status,
        halt_recommended=halt_recommended,
        breaks=sorted_breaks,
        metrics=metrics,
        summary=summary,
        as_of_ms=now_ms,
    )


# ---------------------------------------------------------------------------
# Orders, Fills, Duplicate Fill IDs & Fee-Tier Overcharge Reconciliation
# ---------------------------------------------------------------------------


def _extract_expected_fee_bp(
    fee_schedule_bp: Optional[Mapping[Any, Any]],
    venue: str,
    symbol: str,
    liquidity: str,
) -> Optional[Decimal]:
    """Resolve expected fee rate (bps) from flexible fee_schedule_bp shapes."""
    if not fee_schedule_bp:
        return None
    liq_keys = (f"{liquidity}_bp", liquidity)

    def _from_entry(entry: Any) -> Optional[Decimal]:
        if entry is None:
            return None
        if isinstance(entry, Mapping):
            for lk in liq_keys:
                if lk in entry and entry[lk] is not None:
                    return _to_decimal(entry[lk], f"fee_schedule[{lk}]")
            return None
        return _to_decimal(entry, "fee_schedule_entry")

    # Priority 1: (venue, symbol, liquidity)
    if (venue, symbol, liquidity) in fee_schedule_bp:
        return _to_decimal(fee_schedule_bp[(venue, symbol, liquidity)], "fee_schedule[(v,s,liq)]")
    # Priority 2: (venue, symbol)
    if (venue, symbol) in fee_schedule_bp:
        res = _from_entry(fee_schedule_bp[(venue, symbol)])
        if res is not None:
            return res
    # Priority 3: (venue, liquidity)
    if (venue, liquidity) in fee_schedule_bp:
        return _to_decimal(fee_schedule_bp[(venue, liquidity)], "fee_schedule[(v,liq)]")
    # Priority 4: venue mapping (may contain per-symbol nested dict or maker/taker)
    if venue in fee_schedule_bp:
        venue_entry = fee_schedule_bp[venue]
        if isinstance(venue_entry, Mapping) and symbol in venue_entry:
            res = _from_entry(venue_entry[symbol])
            if res is not None:
                return res
        res = _from_entry(venue_entry)
        if res is not None:
            return res
    # Priority 5: global fallback keys ('maker'/'taker' or 'default')
    if "default" in fee_schedule_bp:
        res = _from_entry(fee_schedule_bp["default"])
        if res is not None:
            return res
    return _from_entry(fee_schedule_bp)


def _normalize_liquidity(fill: Mapping[str, Any]) -> str:
    if "is_maker" in fill and fill["is_maker"] is not None:
        return "maker" if bool(fill["is_maker"]) else "taker"
    if "maker" in fill and isinstance(fill["maker"], bool):
        return "maker" if fill["maker"] else "taker"
    liq = _clean_str(fill.get("liquidity") or fill.get("role") or fill.get("fee_tier_role"), "taker").lower()
    if liq in ("maker", "m", "post_only", "alo", "add"):
        return "maker"
    return "taker"


def _parse_fill_record(raw: Mapping[str, Any], source: str, idx: int) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{source}[{idx}]: expected mapping, got {type(raw).__name__}")
    venue = _clean_str(raw.get("venue"), "default")
    _, raw_sym = _first_present(raw, ("symbol", "coin"))
    symbol = _clean_str(raw_sym)
    _, raw_fid = _first_present(raw, ("fill_id", "tid", "trade_id", "id"))
    fill_id = _clean_str(raw_fid)
    _, raw_cid = _first_present(raw, ("cloid", "client_order_id", "client_id"))
    cloid = _norm_cloid(raw_cid)
    _, raw_oid = _first_present(raw, ("oid", "order_id", "exchange_order_id", "venue_order_id"))
    oid = _clean_str(raw_oid)

    found_qty, raw_qty = _first_present(raw, ("qty", "sz", "size", "filled_qty"))
    qty = abs(_to_decimal(raw_qty, f"{source}[{idx}].qty")) if found_qty else _ZERO

    found_px, raw_px = _first_present(raw, ("price", "px", "avg_px", "fill_px", "exec_px"))
    px = _to_non_negative_decimal(raw_px, f"{source}[{idx}].price") if found_px else _ZERO

    has_side, raw_side = _first_present(raw, ("side",))
    if has_side:
        side_sign = _parse_side_sign(raw_side, f"{source}[{idx}].side")
    elif found_qty:
        q_raw = _to_decimal(raw_qty, f"{source}[{idx}].qty")
        side_sign = -1 if q_raw < _ZERO else 1
    else:
        side_sign = 1

    found_fee, raw_fee = _first_present(raw, ("fee_usd", "fee"))
    fee_usd: Optional[Decimal] = _to_decimal(raw_fee, f"{source}[{idx}].fee_usd") if found_fee else None

    return {
        "cloid": cloid,
        "fee_usd": fee_usd,
        "fill_id": fill_id,
        "liquidity": _normalize_liquidity(raw),
        "notional_usd": qty * px,
        "oid": oid,
        "price": px,
        "qty": qty,
        "side_sign": side_sign,
        "symbol": symbol,
        "venue": venue,
    }


def reconcile_orders_and_fills(
    internal_orders: Sequence[Mapping[str, Any]],
    exchange_open_orders: Sequence[Mapping[str, Any]],
    internal_fills: Sequence[Mapping[str, Any]],
    exchange_fills: Sequence[Mapping[str, Any]],
    fee_schedule_bp: Optional[Mapping[Any, Any]] = None,
    *,
    qty_tol: float = 1e-6,
    fee_tol_bp: float = 0.25,
    fee_tol_usd: float = 0.001,
    critical_fee_overcharge_bp: float = 5.0,
    critical_missing_fill_usd: float = 500.0,
    critical_orphan_order_usd: float = 500.0,
) -> ReconcileReport:
    """Reconcile open orders, fills, duplicate fill IDs, and realized fee tiers across venues."""
    qty_tol_d = _to_non_negative_decimal(qty_tol, "qty_tol")
    fee_tol_bp_d = _to_non_negative_decimal(fee_tol_bp, "fee_tol_bp")
    fee_tol_usd_d = _to_non_negative_decimal(fee_tol_usd, "fee_tol_usd")
    crit_fee_bp_d = _to_non_negative_decimal(critical_fee_overcharge_bp, "critical_fee_overcharge_bp")
    crit_missing_usd_d = _to_non_negative_decimal(critical_missing_fill_usd, "critical_missing_fill_usd")
    crit_orphan_usd_d = _to_non_negative_decimal(critical_orphan_order_usd, "critical_orphan_order_usd")

    breaks: List[ReconcileBreak] = []

    def _parse_open_order(raw: Mapping[str, Any], source: str, idx: int) -> Dict[str, Any]:
        if not isinstance(raw, Mapping):
            raise ValueError(f"{source}[{idx}]: expected mapping, got {type(raw).__name__}")
        venue = _clean_str(raw.get("venue"), "default")
        _, raw_sym = _first_present(raw, ("symbol", "coin"))
        symbol = _clean_str(raw_sym)
        _, raw_cid = _first_present(raw, ("cloid", "client_order_id", "client_id"))
        cid = _norm_cloid(raw_cid)
        _, raw_oid = _first_present(raw, ("oid", "order_id", "exchange_order_id", "venue_order_id"))
        oid = _clean_str(raw_oid)
        status = _clean_str(raw.get("status"), "open").lower()

        has_side, raw_side = _first_present(raw, ("side",))
        side_sign: Optional[int] = _parse_side_sign(raw_side, f"{source}[{idx}].side") if has_side else None

        found_rem, raw_rem = _first_present(raw, ("remaining_qty", "open_qty", "leaves_qty"))
        if found_rem:
            qty: Optional[Decimal] = abs(_to_decimal(raw_rem, f"{source}[{idx}].remaining_qty"))
        else:
            found_qty, raw_qty = _first_present(raw, ("qty", "sz", "size"))
            if found_qty:
                base_qty = abs(_to_decimal(raw_qty, f"{source}[{idx}].qty"))
                found_filled, raw_filled = _first_present(raw, ("filled_qty", "cum_filled_qty"))
                if found_filled:
                    filled_q = _to_non_negative_decimal(raw_filled, f"{source}[{idx}].filled_qty")
                    qty = max(_ZERO, base_qty - filled_q)
                else:
                    qty = base_qty
            else:
                qty = None

        found_px, raw_px = _first_present(raw, ("price", "px", "limit_px", "limit_price"))
        px: Optional[Decimal] = (
            _to_non_negative_decimal(raw_px, f"{source}[{idx}].price") if found_px else None
        )
        notional: Optional[Decimal] = (qty * px) if (qty is not None and px is not None) else None

        return {
            "canonical_symbol": _canonical_symbol(symbol),
            "cloid": cid,
            "notional_usd": notional,
            "oid": oid,
            "price": px,
            "qty": qty,
            "side_sign": side_sign,
            "status": status,
            "symbol": symbol,
            "venue": venue,
        }

    def _merge_internal_order(prev: Optional[Dict[str, Any]], curr: Dict[str, Any]) -> Dict[str, Any]:
        if prev is None:
            return curr
        merged = dict(prev)
        merged["status"] = curr["status"]
        merged["venue"] = curr["venue"]
        for key in ("cloid", "oid", "symbol", "canonical_symbol"):
            if curr[key]:
                merged[key] = curr[key]
        for key in ("side_sign", "qty", "price"):
            if curr[key] is not None:
                merged[key] = curr[key]
        merged["notional_usd"] = (
            merged["qty"] * merged["price"]
            if (merged["qty"] is not None and merged["price"] is not None)
            else None
        )
        return merged

    # ---- 1. Index internal orders by (venue, cloid) and (venue, oid) retaining full economic terms
    internal_by_cloid: Dict[Tuple[str, str], Dict[str, Any]] = {}
    internal_by_oid: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for idx, raw in enumerate(internal_orders):
        info = _parse_open_order(raw, "internal_orders", idx)
        venue = info["venue"]
        cid = info["cloid"]
        oid = info["oid"]
        if cid:
            merged = _merge_internal_order(internal_by_cloid.get((venue, cid)), info)
            internal_by_cloid[(venue, cid)] = merged
            if merged["oid"]:
                internal_by_oid[(venue, merged["oid"])] = merged
        elif oid:
            merged = _merge_internal_order(internal_by_oid.get((venue, oid)), info)
            internal_by_oid[(venue, oid)] = merged

    # ---- 2. Detect orphan exchange open orders & verify working-order economic terms (W2-22)
    orphan_count = 0
    open_order_mismatch_count = 0
    matched_open_orders = 0
    for idx, raw in enumerate(exchange_open_orders):
        ex_ord = _parse_open_order(raw, "exchange_open_orders", idx)
        venue = ex_ord["venue"]
        symbol = ex_ord["symbol"]
        cid = ex_ord["cloid"]
        oid = ex_ord["oid"]
        qty = ex_ord["qty"]
        px = ex_ord["price"]
        notional = ex_ord["notional_usd"]

        matched_internal = internal_by_cloid.get((venue, cid)) if cid else None
        if matched_internal is None and oid and not cid:
            matched_internal = internal_by_oid.get((venue, oid))

        orphan_reason: Optional[str] = None
        if matched_internal is None:
            orphan_reason = "missing_cloid" if not cid else "unknown_cloid"
        elif matched_internal["status"] in TERMINAL_ORDER_STATUSES:
            orphan_reason = f"terminal_internal_still_open:{matched_internal['status']}"

        if orphan_reason is not None:
            orphan_count += 1
            sev = (
                SEVERITY_CRITICAL
                if (notional is not None and notional > crit_orphan_usd_d)
                else SEVERITY_WARN
            )
            breaks.append(
                ReconcileBreak(
                    code=BREAK_ORPHAN_EXCHANGE_ORDER,
                    severity=sev,
                    venue=venue,
                    symbol=symbol,
                    client_order_id=cid,
                    exchange_order_id=oid,
                    qty_diff=_dec_to_float(qty) if qty is not None else None,
                    usd_diff=_dec_to_float(notional) if notional is not None else None,
                    message=(
                        f"{venue}:{symbol or '?'} orphan resting exchange order "
                        f"(reason={orphan_reason}, cloid={cid or 'NONE'}, oid={oid or 'NONE'})"
                    ),
                    details={
                        "notional_usd": None if notional is None else _dec_to_float(notional),
                        "price": None if px is None else _dec_to_float(px),
                        "qty": None if qty is None else _dec_to_float(qty),
                        "reason": orphan_reason,
                    },
                )
            )
        else:
            assert matched_internal is not None
            int_sym_canon = matched_internal["canonical_symbol"]
            ex_sym_canon = ex_ord["canonical_symbol"]
            int_side = matched_internal["side_sign"]
            ex_side = ex_ord["side_sign"]
            int_qty = matched_internal["qty"]
            int_px = matched_internal["price"]
            int_oid = matched_internal["oid"]
            int_notional = matched_internal["notional_usd"]

            mismatched_fields: List[str] = []
            symbol_mismatch = bool(int_sym_canon and (not ex_sym_canon or int_sym_canon != ex_sym_canon))
            if symbol_mismatch:
                mismatched_fields.append("symbol")

            side_mismatch = bool(int_side is not None and (ex_side is None or int_side != ex_side))
            if side_mismatch:
                mismatched_fields.append("side")

            qty_diff_d: Optional[Decimal] = None
            qty_mismatch = False
            if int_qty is not None:
                if qty is None:
                    qty_mismatch = True
                    mismatched_fields.append("remaining_qty")
                else:
                    qty_diff_d = qty - int_qty
                    if abs(qty_diff_d) > qty_tol_d:
                        qty_mismatch = True
                        mismatched_fields.append("remaining_qty")

            px_diff_d: Optional[Decimal] = None
            price_mismatch = False
            if int_px is not None:
                if px is None:
                    price_mismatch = True
                    mismatched_fields.append("price")
                else:
                    px_scale = max(_ONE, abs(px), abs(int_px))
                    px_diff_d = px - int_px
                    if abs(px_diff_d) > _PX_REL_TOL * px_scale:
                        price_mismatch = True
                        mismatched_fields.append("price")

            oid_mismatch = bool(int_oid and oid and int_oid != oid)
            if oid_mismatch:
                mismatched_fields.append("order_id")

            if mismatched_fields:
                open_order_mismatch_count += 1
                usd_diff_d: Optional[Decimal] = None
                if notional is not None and int_notional is not None:
                    if symbol_mismatch or side_mismatch:
                        usd_diff_d = notional + int_notional
                    else:
                        usd_diff_d = notional - int_notional
                elif notional is not None:
                    usd_diff_d = notional
                elif int_notional is not None:
                    usd_diff_d = -int_notional

                abs_usd_diff = abs(usd_diff_d) if usd_diff_d is not None else None
                qty_oversize = bool(qty_mismatch and (qty is None or (int_qty is not None and qty > int_qty + qty_tol_d)))
                sev = (
                    SEVERITY_CRITICAL
                    if (
                        symbol_mismatch
                        or side_mismatch
                        or price_mismatch
                        or oid_mismatch
                        or qty_oversize
                        or abs_usd_diff is None
                        or abs_usd_diff > crit_orphan_usd_d
                    )
                    else SEVERITY_WARN
                )
                int_side_lbl = None if int_side is None else ("buy" if int_side > 0 else "sell")
                ex_side_lbl = None if ex_side is None else ("buy" if ex_side > 0 else "sell")
                breaks.append(
                    ReconcileBreak(
                        code=BREAK_OPEN_ORDER_TERMS_MISMATCH,
                        severity=sev,
                        venue=venue,
                        symbol=symbol or matched_internal["symbol"],
                        client_order_id=cid or matched_internal["cloid"],
                        exchange_order_id=oid or int_oid,
                        qty_diff=None if qty_diff_d is None else _dec_to_float(qty_diff_d),
                        usd_diff=None if usd_diff_d is None else _dec_to_float(usd_diff_d),
                        message=(
                            f"{venue}:{symbol or matched_internal['symbol'] or '?'} working order terms mismatch "
                            f"on cloid={cid or matched_internal['cloid'] or 'NONE'} "
                            f"fields={','.join(mismatched_fields)} "
                            f"(internal={matched_internal['symbol'] or '?'} {int_side_lbl or '?'} "
                            f"qty={int_qty} px={int_px} vs exchange={symbol or '?'} {ex_side_lbl or '?'} "
                            f"qty={qty} px={px})"
                        ),
                        details={
                            "exchange_notional_usd": None if notional is None else _dec_to_float(notional),
                            "exchange_oid": oid,
                            "exchange_price": None if px is None else _dec_to_float(px),
                            "exchange_qty": None if qty is None else _dec_to_float(qty),
                            "exchange_side": ex_side_lbl,
                            "exchange_symbol": symbol,
                            "internal_notional_usd": None if int_notional is None else _dec_to_float(int_notional),
                            "internal_oid": int_oid,
                            "internal_price": None if int_px is None else _dec_to_float(int_px),
                            "internal_qty": None if int_qty is None else _dec_to_float(int_qty),
                            "internal_side": int_side_lbl,
                            "internal_symbol": matched_internal["symbol"],
                            "mismatched_fields": mismatched_fields,
                            "oid_mismatch": oid_mismatch,
                            "price_mismatch": price_mismatch,
                            "qty_mismatch": qty_mismatch,
                            "side_mismatch": side_mismatch,
                            "symbol_mismatch": symbol_mismatch,
                        },
                    )
                )
            else:
                matched_open_orders += 1

    # ---- 3. Parse fills & detect duplicate fill IDs
    int_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    int_counts: Dict[Tuple[str, str], int] = {}
    for idx, raw in enumerate(internal_fills):
        parsed = _parse_fill_record(raw, "internal_fills", idx)
        if not parsed["fill_id"]:
            raise ValueError(f"internal_fills[{idx}]: missing fill_id/tid")
        key = (parsed["venue"], parsed["fill_id"])
        int_counts[key] = int_counts.get(key, 0) + 1
        if key not in int_by_key:
            int_by_key[key] = parsed

    exch_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    exch_counts: Dict[Tuple[str, str], int] = {}
    for idx, raw in enumerate(exchange_fills):
        parsed = _parse_fill_record(raw, "exchange_fills", idx)
        if not parsed["fill_id"]:
            raise ValueError(f"exchange_fills[{idx}]: missing fill_id/tid")
        key = (parsed["venue"], parsed["fill_id"])
        exch_counts[key] = exch_counts.get(key, 0) + 1
        if key not in exch_by_key:
            exch_by_key[key] = parsed

    duplicate_fill_count = 0
    for source_label, counts, first_map in (
        ("internal_fills", int_counts, int_by_key),
        ("exchange_fills", exch_counts, exch_by_key),
    ):
        for key in sorted(k for k, c in counts.items() if c > 1):
            duplicate_fill_count += 1
            occ = counts[key]
            rec = first_map[key]
            extra_notional = rec["notional_usd"] * Decimal(occ - 1)
            sev = SEVERITY_CRITICAL if extra_notional > crit_missing_usd_d else SEVERITY_WARN
            breaks.append(
                ReconcileBreak(
                    code=BREAK_DUPLICATE_FILL,
                    severity=sev,
                    venue=rec["venue"],
                    symbol=rec["symbol"],
                    client_order_id=rec["cloid"],
                    exchange_order_id=rec["oid"],
                    fill_id=rec["fill_id"],
                    qty_diff=_dec_to_float(rec["qty"] * Decimal(occ - 1)),
                    usd_diff=_dec_to_float(extra_notional),
                    message=(
                        f"{rec['venue']}:{rec['symbol']} duplicate fill_id {rec['fill_id']} "
                        f"appeared {occ} times in {source_label} (excess notional ${extra_notional:,.2f})"
                    ),
                    details={
                        "excess_notional_usd": _dec_to_float(extra_notional),
                        "occurrences": occ,
                        "source": source_label,
                    },
                )
            )

    # ---- 4. Missing fills, symbol/order association & attribute mismatches (W2-23)
    missing_in_internal = 0
    missing_on_exchange = 0
    fill_mismatch_count = 0
    fill_symbol_mismatch_count = 0
    fill_order_id_mismatch_count = 0
    matched_fills = 0
    total_missing_fill_usd = _ZERO

    for key in sorted(set(exch_by_key) | set(int_by_key)):
        in_exch = key in exch_by_key
        in_int = key in int_by_key
        if in_exch and not in_int:
            missing_in_internal += 1
            rec = exch_by_key[key]
            ntl = rec["notional_usd"]
            total_missing_fill_usd += ntl
            signed_qty = rec["qty"] if rec["side_sign"] > 0 else -rec["qty"]
            signed_usd = ntl if rec["side_sign"] > 0 else -ntl
            sev = SEVERITY_CRITICAL if ntl > crit_missing_usd_d else SEVERITY_WARN
            breaks.append(
                ReconcileBreak(
                    code=BREAK_MISSING_FILL,
                    severity=sev,
                    venue=rec["venue"],
                    symbol=rec["symbol"],
                    client_order_id=rec["cloid"],
                    exchange_order_id=rec["oid"],
                    fill_id=rec["fill_id"],
                    qty_diff=_dec_to_float(signed_qty),
                    usd_diff=_dec_to_float(signed_usd),
                    message=(
                        f"{rec['venue']}:{rec['symbol']} exchange fill {rec['fill_id']} "
                        f"({signed_qty:+} @ {rec['price']}, ${ntl:,.2f}) missing from internal OMS"
                    ),
                    details={
                        "direction": "missing_in_internal",
                        "notional_usd": _dec_to_float(ntl),
                        "price": _dec_to_float(rec["price"]),
                        "qty": _dec_to_float(rec["qty"]),
                    },
                )
            )
        elif in_int and not in_exch:
            missing_on_exchange += 1
            rec = int_by_key[key]
            ntl = rec["notional_usd"]
            total_missing_fill_usd += ntl
            signed_qty = -(rec["qty"] if rec["side_sign"] > 0 else -rec["qty"])
            signed_usd = -(ntl if rec["side_sign"] > 0 else -ntl)
            sev = SEVERITY_CRITICAL if ntl > crit_missing_usd_d else SEVERITY_WARN
            breaks.append(
                ReconcileBreak(
                    code=BREAK_MISSING_FILL,
                    severity=sev,
                    venue=rec["venue"],
                    symbol=rec["symbol"],
                    client_order_id=rec["cloid"],
                    exchange_order_id=rec["oid"],
                    fill_id=rec["fill_id"],
                    qty_diff=_dec_to_float(signed_qty),
                    usd_diff=_dec_to_float(signed_usd),
                    message=(
                        f"{rec['venue']}:{rec['symbol']} internal fill {rec['fill_id']} "
                        f"(${ntl:,.2f}) absent from exchange fills"
                    ),
                    details={
                        "direction": "missing_on_exchange",
                        "notional_usd": _dec_to_float(ntl),
                        "price": _dec_to_float(rec["price"]),
                        "qty": _dec_to_float(rec["qty"]),
                    },
                )
            )
        else:
            ex_rec = exch_by_key[key]
            in_rec = int_by_key[key]
            ex_sym_canon = _canonical_symbol(ex_rec["symbol"])
            in_sym_canon = _canonical_symbol(in_rec["symbol"])
            symbol_mismatch = (not ex_sym_canon) or (not in_sym_canon) or (ex_sym_canon != in_sym_canon)
            cloid_mismatch = bool(ex_rec["cloid"] and in_rec["cloid"] and ex_rec["cloid"] != in_rec["cloid"])
            oid_mismatch = bool(ex_rec["oid"] and in_rec["oid"] and ex_rec["oid"] != in_rec["oid"])
            order_id_mismatch = cloid_mismatch or oid_mismatch

            q_diff = ex_rec["qty"] - in_rec["qty"]
            px_scale = max(_ONE, abs(ex_rec["price"]), abs(in_rec["price"]))
            px_diff = ex_rec["price"] - in_rec["price"]
            side_mismatch = ex_rec["side_sign"] != in_rec["side_sign"]
            attr_mismatch = abs(q_diff) > qty_tol_d or abs(px_diff) > _PX_REL_TOL * px_scale or side_mismatch

            if symbol_mismatch:
                fill_symbol_mismatch_count += 1
                gross_err_usd = ex_rec["notional_usd"] + in_rec["notional_usd"]
                total_missing_fill_usd += gross_err_usd
                breaks.append(
                    ReconcileBreak(
                        code=BREAK_FILL_SYMBOL_MISMATCH,
                        severity=SEVERITY_CRITICAL,
                        venue=ex_rec["venue"],
                        symbol=ex_rec["symbol"] or in_rec["symbol"],
                        client_order_id=ex_rec["cloid"] or in_rec["cloid"],
                        exchange_order_id=ex_rec["oid"] or in_rec["oid"],
                        fill_id=ex_rec["fill_id"],
                        qty_diff=_dec_to_float(q_diff),
                        usd_diff=_dec_to_float(gross_err_usd),
                        message=(
                            f"{ex_rec['venue']} fill {ex_rec['fill_id']} symbol mismatch: "
                            f"exchange={ex_rec['symbol'] or 'MISSING'} vs internal={in_rec['symbol'] or 'MISSING'}"
                        ),
                        details={
                            "direction": "fill_symbol_mismatch",
                            "exchange_canonical_symbol": ex_sym_canon,
                            "exchange_notional_usd": _dec_to_float(ex_rec["notional_usd"]),
                            "exchange_symbol": ex_rec["symbol"],
                            "internal_canonical_symbol": in_sym_canon,
                            "internal_notional_usd": _dec_to_float(in_rec["notional_usd"]),
                            "internal_symbol": in_rec["symbol"],
                        },
                    )
                )

            if order_id_mismatch:
                fill_order_id_mismatch_count += 1
                breaks.append(
                    ReconcileBreak(
                        code=BREAK_FILL_ORDER_ID_MISMATCH,
                        severity=SEVERITY_CRITICAL,
                        venue=ex_rec["venue"],
                        symbol=ex_rec["symbol"] or in_rec["symbol"],
                        client_order_id=ex_rec["cloid"] or in_rec["cloid"],
                        exchange_order_id=ex_rec["oid"] or in_rec["oid"],
                        fill_id=ex_rec["fill_id"],
                        usd_diff=_dec_to_float(max(ex_rec["notional_usd"], in_rec["notional_usd"])),
                        message=(
                            f"{ex_rec['venue']}:{ex_rec['symbol'] or in_rec['symbol']} fill {ex_rec['fill_id']} "
                            f"order association mismatch (exchange cloid={ex_rec['cloid'] or 'NONE'} "
                            f"oid={ex_rec['oid'] or 'NONE'} vs internal cloid={in_rec['cloid'] or 'NONE'} "
                            f"oid={in_rec['oid'] or 'NONE'})"
                        ),
                        details={
                            "cloid_mismatch": cloid_mismatch,
                            "direction": "fill_order_id_mismatch",
                            "exchange_cloid": ex_rec["cloid"],
                            "exchange_oid": ex_rec["oid"],
                            "internal_cloid": in_rec["cloid"],
                            "internal_oid": in_rec["oid"],
                            "oid_mismatch": oid_mismatch,
                        },
                    )
                )

            if attr_mismatch:
                ntl_diff = abs(ex_rec["notional_usd"] - in_rec["notional_usd"])
                if not symbol_mismatch:
                    total_missing_fill_usd += ntl_diff
                sev = SEVERITY_CRITICAL if (ntl_diff > crit_missing_usd_d or side_mismatch) else SEVERITY_WARN
                breaks.append(
                    ReconcileBreak(
                        code=BREAK_MISSING_FILL,
                        severity=sev,
                        venue=ex_rec["venue"],
                        symbol=ex_rec["symbol"],
                        client_order_id=ex_rec["cloid"] or in_rec["cloid"],
                        exchange_order_id=ex_rec["oid"] or in_rec["oid"],
                        fill_id=ex_rec["fill_id"],
                        qty_diff=_dec_to_float(q_diff),
                        usd_diff=_dec_to_float(ex_rec["notional_usd"] - in_rec["notional_usd"]),
                        message=(
                            f"{ex_rec['venue']}:{ex_rec['symbol']} fill {ex_rec['fill_id']} "
                            f"attribute mismatch (exchange qty={ex_rec['qty']} px={ex_rec['price']} "
                            f"vs internal qty={in_rec['qty']} px={in_rec['price']})"
                        ),
                        details={
                            "direction": "fill_attribute_mismatch",
                            "exchange_price": _dec_to_float(ex_rec["price"]),
                            "exchange_qty": _dec_to_float(ex_rec["qty"]),
                            "internal_price": _dec_to_float(in_rec["price"]),
                            "internal_qty": _dec_to_float(in_rec["qty"]),
                            "side_mismatch": side_mismatch,
                        },
                    )
                )

            if symbol_mismatch or order_id_mismatch or attr_mismatch:
                fill_mismatch_count += 1
            else:
                matched_fills += 1

    # Aggregate missing fill escalation
    if total_missing_fill_usd > crit_missing_usd_d and not any(
        b.code == BREAK_MISSING_FILL and b.severity == SEVERITY_CRITICAL for b in breaks
    ):
        breaks.append(
            ReconcileBreak(
                code=BREAK_MISSING_FILL,
                severity=SEVERITY_CRITICAL,
                venue="ALL",
                symbol="PORTFOLIO",
                usd_diff=_dec_to_float(total_missing_fill_usd),
                message=(
                    f"Aggregate missing/mismatched fill notional ${total_missing_fill_usd:,.2f} "
                    f"exceeds critical threshold ${crit_missing_usd_d:,.2f}"
                ),
                details={
                    "aggregate_missing_fill_usd": _dec_to_float(total_missing_fill_usd),
                    "critical_missing_fill_usd": _dec_to_float(crit_missing_usd_d),
                    "reason": "aggregate_missing_fill_exceeded",
                },
            )
        )

    # ---- 5. Fee-tier overcharge detection on unique exchange fills
    fee_overcharge_count = 0
    total_fee_overcharge_usd = _ZERO
    fees_checked = 0
    for key in sorted(exch_by_key):
        ex_rec = exch_by_key[key]
        fee_usd = ex_rec["fee_usd"]
        ntl = ex_rec["notional_usd"]
        if fee_usd is None or ntl <= _ZERO:
            continue
        expected_bp = _extract_expected_fee_bp(
            fee_schedule_bp, ex_rec["venue"], ex_rec["symbol"], ex_rec["liquidity"]
        )
        fee_source = "fee_schedule_bp"
        if (
            expected_bp is None
            and key in int_by_key
            and int_by_key[key]["fee_usd"] is not None
            and _canonical_symbol(int_by_key[key]["symbol"]) == _canonical_symbol(ex_rec["symbol"])
        ):
            in_fee = int_by_key[key]["fee_usd"]
            assert in_fee is not None
            expected_bp = (in_fee / ntl) * _TEN_THOUSAND
            fee_source = "internal_fill_fee"
        if expected_bp is None:
            continue

        fees_checked += 1
        realized_bp = (fee_usd / ntl) * _TEN_THOUSAND
        overcharge_bp = realized_bp - expected_bp
        expected_fee_usd = ntl * expected_bp / _TEN_THOUSAND
        overcharge_usd = fee_usd - expected_fee_usd

        if overcharge_bp > fee_tol_bp_d and overcharge_usd > fee_tol_usd_d:
            fee_overcharge_count += 1
            total_fee_overcharge_usd += overcharge_usd
            sev = (
                SEVERITY_CRITICAL
                if (overcharge_bp > crit_fee_bp_d or overcharge_usd > crit_missing_usd_d)
                else SEVERITY_WARN
            )
            breaks.append(
                ReconcileBreak(
                    code=BREAK_FEE_OVERCHARGE,
                    severity=sev,
                    venue=ex_rec["venue"],
                    symbol=ex_rec["symbol"],
                    client_order_id=ex_rec["cloid"],
                    exchange_order_id=ex_rec["oid"],
                    fill_id=ex_rec["fill_id"],
                    usd_diff=_dec_to_float(overcharge_usd),
                    bps_diff=_dec_to_float(overcharge_bp),
                    message=(
                        f"{ex_rec['venue']}:{ex_rec['symbol']} fill {ex_rec['fill_id']} fee overcharge: "
                        f"realized {realized_bp:.2f} bp vs expected {expected_bp:.2f} bp "
                        f"({overcharge_bp:+.2f} bp / ${overcharge_usd:+,.4f}, role={ex_rec['liquidity']})"
                    ),
                    details={
                        "expected_bp": _dec_to_float(expected_bp),
                        "expected_fee_usd": _dec_to_float(expected_fee_usd),
                        "fee_source": fee_source,
                        "liquidity": ex_rec["liquidity"],
                        "notional_usd": _dec_to_float(ntl),
                        "overcharge_bp": _dec_to_float(overcharge_bp),
                        "overcharge_usd": _dec_to_float(overcharge_usd),
                        "realized_bp": _dec_to_float(realized_bp),
                        "realized_fee_usd": _dec_to_float(fee_usd),
                    },
                )
            )

    sorted_breaks = _sort_breaks(breaks)
    status = _worst_severity([b.severity for b in sorted_breaks])
    halt_recommended = status == SEVERITY_CRITICAL

    metrics: Dict[str, Any] = {
        "break_count": len(sorted_breaks),
        "duplicate_fill_count": duplicate_fill_count,
        "exchange_fills_unique": len(exch_by_key),
        "exchange_open_orders_checked": len(exchange_open_orders),
        "fee_overcharge_count": fee_overcharge_count,
        "fees_checked": fees_checked,
        "fill_mismatch_count": fill_mismatch_count,
        "fill_order_id_mismatch_count": fill_order_id_mismatch_count,
        "fill_symbol_mismatch_count": fill_symbol_mismatch_count,
        "internal_fills_unique": len(int_by_key),
        "internal_orders_indexed": len(internal_orders),
        "matched_fills": matched_fills,
        "matched_open_orders": matched_open_orders,
        "missing_in_internal_count": missing_in_internal,
        "missing_on_exchange_count": missing_on_exchange,
        "open_order_mismatch_count": open_order_mismatch_count,
        "orphan_exchange_order_count": orphan_count,
        "total_fee_overcharge_usd": _dec_to_float(total_fee_overcharge_usd),
        "total_missing_fill_usd": _dec_to_float(total_missing_fill_usd),
    }

    if status == SEVERITY_OK:
        summary = (
            f"Orders & Fills OK: {matched_open_orders} open order(s) matched, "
            f"{matched_fills} fill(s) matched, {fees_checked} fee check(s) clean."
        )
    else:
        summary = (
            f"Orders & Fills {status}: {orphan_count} orphan order(s), "
            f"{open_order_mismatch_count} mismatched open order(s), "
            f"{missing_in_internal + missing_on_exchange + fill_mismatch_count} missing/mismatched fill(s), "
            f"{duplicate_fill_count} duplicate fill ID(s), {fee_overcharge_count} fee overcharge(s)."
        )

    return ReconcileReport(
        section="orders_and_fills",
        status=status,
        halt_recommended=halt_recommended,
        breaks=sorted_breaks,
        metrics=metrics,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Funding Settlement Reconciliation
# ---------------------------------------------------------------------------


def reconcile_funding(
    internal_funding: Union[Mapping[Any, Any], Sequence[Mapping[str, Any]]],
    exchange_funding: Union[Mapping[Any, Any], Sequence[Mapping[str, Any]]],
    usd_tol: float = 1.0,
    critical_usd_tol: float = 100.0,
) -> ReconcileReport:
    """Reconcile booked vs exchange-settled funding payments per (venue, symbol).

    Sign convention (docs/GROUND_TRUTH.md section 1.1 & ledger_recon.py):
    positive USD = funding received, negative USD = funding paid.
    """
    usd_tol_d = _to_non_negative_decimal(usd_tol, "usd_tol")
    crit_usd_tol_d = _to_non_negative_decimal(critical_usd_tol, "critical_usd_tol")
    if crit_usd_tol_d < usd_tol_d:
        raise ValueError("critical_usd_tol must be >= usd_tol")

    int_fund = _normalize_venue_symbol_amounts(
        internal_funding,
        field_name="internal_funding",
        amount_keys=("funding_usd", "usdc", "amount_usd", "usd", "amount"),
    )
    exch_fund = _normalize_venue_symbol_amounts(
        exchange_funding,
        field_name="exchange_funding",
        amount_keys=("funding_usd", "usdc", "amount_usd", "usd", "amount"),
    )

    all_keys = sorted(set(int_fund) | set(exch_fund))
    breaks: List[ReconcileBreak] = []
    rows: List[Dict[str, Any]] = []
    agg_abs_diff = _ZERO
    signed_diff_total = _ZERO

    for venue, symbol in all_keys:
        i_val = int_fund.get((venue, symbol), _ZERO)
        e_val = exch_fund.get((venue, symbol), _ZERO)
        diff = e_val - i_val
        abs_diff = abs(diff)
        agg_abs_diff += abs_diff
        signed_diff_total += diff

        state = "MATCHED"
        if abs_diff > usd_tol_d:
            sev = SEVERITY_CRITICAL if abs_diff > crit_usd_tol_d else SEVERITY_WARN
            state = "BREAK_CRITICAL" if sev == SEVERITY_CRITICAL else "BREAK_WARN"
            breaks.append(
                ReconcileBreak(
                    code=BREAK_FUNDING_MISMATCH,
                    severity=sev,
                    venue=venue,
                    symbol=symbol,
                    usd_diff=_dec_to_float(diff),
                    message=(
                        f"{venue}:{symbol} funding mismatch: exchange ${e_val:+,.4f} vs "
                        f"internal ${i_val:+,.4f} (diff ${diff:+,.4f}, tol ${usd_tol_d:,.2f})"
                    ),
                    details={
                        "diff_usd": _dec_to_float(diff),
                        "exchange_funding_usd": _dec_to_float(e_val),
                        "internal_funding_usd": _dec_to_float(i_val),
                        "usd_tol": _dec_to_float(usd_tol_d),
                    },
                )
            )

        rows.append(
            {
                "diff_usd": _dec_to_float(diff),
                "exchange_funding_usd": _dec_to_float(e_val),
                "internal_funding_usd": _dec_to_float(i_val),
                "state": state,
                "symbol": symbol,
                "venue": venue,
            }
        )

    if agg_abs_diff > crit_usd_tol_d and not any(b.severity == SEVERITY_CRITICAL for b in breaks):
        breaks.append(
            ReconcileBreak(
                code=BREAK_FUNDING_MISMATCH,
                severity=SEVERITY_CRITICAL,
                venue="ALL",
                symbol="PORTFOLIO",
                usd_diff=_dec_to_float(agg_abs_diff),
                message=(
                    f"Aggregate funding mismatch ${agg_abs_diff:,.2f} exceeds critical threshold "
                    f"${crit_usd_tol_d:,.2f}"
                ),
                details={
                    "aggregate_abs_diff_usd": _dec_to_float(agg_abs_diff),
                    "critical_usd_tol": _dec_to_float(crit_usd_tol_d),
                    "reason": "aggregate_funding_mismatch_exceeded",
                },
            )
        )

    sorted_breaks = _sort_breaks(breaks)
    status = _worst_severity([b.severity for b in sorted_breaks])
    halt_recommended = status == SEVERITY_CRITICAL

    metrics: Dict[str, Any] = {
        "aggregate_abs_diff_usd": _dec_to_float(agg_abs_diff),
        "break_count": len(sorted_breaks),
        "pairs_checked": len(rows),
        "rows": rows,
        "signed_diff_usd": _dec_to_float(signed_diff_total),
        "thresholds": {
            "critical_usd_tol": _dec_to_float(crit_usd_tol_d),
            "usd_tol": _dec_to_float(usd_tol_d),
        },
    }

    if status == SEVERITY_OK:
        summary = f"Funding OK: {len(rows)} pair(s) matched (aggregate abs diff ${agg_abs_diff:,.4f})."
    else:
        summary = (
            f"Funding {status}: {len(sorted_breaks)} break(s) across {len(rows)} pair(s); "
            f"aggregate abs diff ${agg_abs_diff:,.2f}."
        )

    return ReconcileReport(
        section="funding",
        status=status,
        halt_recommended=halt_recommended,
        breaks=sorted_breaks,
        metrics=metrics,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Shadow-vs-Live Execution Slippage Reconciliation
# ---------------------------------------------------------------------------


def _shadow_live_match_key(raw: Mapping[str, Any], venue: str, symbol: str, side_sign: int) -> Tuple[str, str, str]:
    """Build deterministic grouping key for matching shadow vs live fills (supports partial fills)."""
    found_id, raw_id = _first_present(raw, ("match_id", "cloid", "client_order_id", "client_id", "fill_id", "tid"))
    if found_id:
        id_str = _norm_cloid(raw_id)
        if id_str:
            return (venue, symbol, f"id:{id_str}")
    found_cycle, raw_cycle = _first_present(raw, ("cycle_id", "cycle"))
    side_tag = "buy" if side_sign > 0 else "sell"
    if found_cycle:
        cyc = _clean_str(raw_cycle)
        if cyc:
            return (venue, symbol, f"cycle:{cyc}:{side_tag}")
    return (venue, symbol, f"side:{side_tag}")


def _aggregate_vwap_buckets(
    fills: Sequence[Mapping[str, Any]],
    source: str,
) -> Dict[Tuple[str, str, str], Dict[str, Any]]:
    buckets: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for idx, raw in enumerate(fills):
        if not isinstance(raw, Mapping):
            raise ValueError(f"{source}[{idx}]: expected mapping, got {type(raw).__name__}")
        venue = _clean_str(raw.get("venue"), "default")
        _, raw_sym = _first_present(raw, ("symbol", "coin"))
        symbol = _clean_str(raw_sym)
        if not symbol:
            raise ValueError(f"{source}[{idx}]: missing symbol/coin")

        found_qty, raw_qty = _first_present(raw, ("qty", "sz", "size", "filled_qty"))
        qty_raw = _to_decimal(raw_qty, f"{source}[{idx}].qty") if found_qty else _ONE
        qty = abs(qty_raw)
        if qty <= _ZERO:
            raise ValueError(f"{source}[{idx}]: qty must be > 0, got {qty}")

        found_px, raw_px = _first_present(
            raw, ("price", "px", "avg_px", "fill_px", "exec_px", "expected_px", "shadow_px")
        )
        if not found_px:
            raise ValueError(f"{source}[{idx}]: missing fill price")
        px = _to_decimal(raw_px, f"{source}[{idx}].price")
        if px <= _ZERO:
            raise ValueError(f"{source}[{idx}]: price must be > 0, got {px}")

        has_side, raw_side = _first_present(raw, ("side",))
        if has_side:
            side_sign = _parse_side_sign(raw_side, f"{source}[{idx}].side")
        else:
            side_sign = -1 if qty_raw < _ZERO else 1

        _, raw_cid = _first_present(raw, ("cloid", "client_order_id", "client_id"))
        cid = _norm_cloid(raw_cid)

        key = _shadow_live_match_key(raw, venue, symbol, side_sign)
        b = buckets.get(key)
        if b is None:
            buckets[key] = {
                "cloid": cid,
                "fill_count": 1,
                "notional": qty * px,
                "qty": qty,
                "side_sign": side_sign,
                "symbol": symbol,
                "venue": venue,
            }
        else:
            if b["side_sign"] != side_sign:
                raise ValueError(f"{source}[{idx}]: conflicting sides for match key {key!r}")
            b["qty"] += qty
            b["notional"] += qty * px
            b["fill_count"] += 1
            if not b["cloid"] and cid:
                b["cloid"] = cid

    for b in buckets.values():
        b["vwap"] = b["notional"] / b["qty"]
    return buckets


def reconcile_shadow_vs_live(
    shadow_fills: Sequence[Mapping[str, Any]],
    live_fills: Sequence[Mapping[str, Any]],
    warn_slip_diff_bp: float = 10.0,
    critical_slip_diff_bp: float = 30.0,
) -> ReconcileReport:
    """Compare shadow expected execution VWAPs against realized live fills to catch slippage blowouts.

    Signed adverse slippage excess (positive = live worse than shadow):
        slip_diff_bp  = side_sign * ((live_vwap - shadow_vwap) / shadow_vwap) * 10_000
        slip_diff_usd = side_sign * (live_vwap - shadow_vwap) * live_qty
    """
    warn_bp_d = _to_non_negative_decimal(warn_slip_diff_bp, "warn_slip_diff_bp")
    crit_bp_d = _to_non_negative_decimal(critical_slip_diff_bp, "critical_slip_diff_bp")
    if crit_bp_d < warn_bp_d:
        raise ValueError("critical_slip_diff_bp must be >= warn_slip_diff_bp")

    shadow_buckets = _aggregate_vwap_buckets(shadow_fills, "shadow_fills")
    live_buckets = _aggregate_vwap_buckets(live_fills, "live_fills")

    matched_keys = sorted(set(shadow_buckets) & set(live_buckets))
    unmatched_shadow = sorted(set(shadow_buckets) - set(live_buckets))
    unmatched_live = sorted(set(live_buckets) - set(shadow_buckets))

    breaks: List[ReconcileBreak] = []
    comparisons: List[Dict[str, Any]] = []
    weighted_slip_num = _ZERO
    weighted_notional_den = _ZERO
    total_slip_usd = _ZERO
    max_adverse_bp: Optional[Decimal] = None

    for key in matched_keys:
        sb = shadow_buckets[key]
        lb = live_buckets[key]
        venue, symbol, match_tag = key
        side_sign = lb["side_sign"]
        side_label = "buy" if side_sign > 0 else "sell"
        s_vwap: Decimal = sb["vwap"]
        l_vwap: Decimal = lb["vwap"]
        l_qty: Decimal = lb["qty"]
        s_qty: Decimal = sb["qty"]

        if sb["side_sign"] != lb["side_sign"]:
            breaks.append(
                ReconcileBreak(
                    code=BREAK_SHADOW_SLIPPAGE_BLOWOUT,
                    severity=SEVERITY_CRITICAL,
                    venue=venue,
                    symbol=symbol,
                    client_order_id=lb["cloid"] or sb["cloid"],
                    qty_diff=_dec_to_float(l_qty - s_qty),
                    message=(
                        f"{venue}:{symbol} shadow-vs-live side inversion on {match_tag} "
                        f"(shadow={'buy' if sb['side_sign'] > 0 else 'sell'} vs live={side_label})"
                    ),
                    details={
                        "live_side": side_label,
                        "live_vwap": _dec_to_float(l_vwap),
                        "match_tag": match_tag,
                        "reason": "side_mismatch",
                        "shadow_side": "buy" if sb["side_sign"] > 0 else "sell",
                        "shadow_vwap": _dec_to_float(s_vwap),
                    },
                )
            )
            comparisons.append(
                {
                    "cloid": lb["cloid"] or sb["cloid"],
                    "live_qty": _dec_to_float(l_qty),
                    "live_vwap": _dec_to_float(l_vwap),
                    "match_tag": match_tag,
                    "shadow_qty": _dec_to_float(s_qty),
                    "shadow_vwap": _dec_to_float(s_vwap),
                    "side": side_label,
                    "slip_diff_bp": None,
                    "slip_diff_usd": None,
                    "state": "BREAK_CRITICAL",
                    "symbol": symbol,
                    "venue": venue,
                }
            )
            continue

        sign_d = Decimal(side_sign)
        slip_diff_bp = sign_d * ((l_vwap - s_vwap) / s_vwap) * _TEN_THOUSAND
        slip_diff_usd = sign_d * (l_vwap - s_vwap) * l_qty
        ref_notional = l_qty * s_vwap

        weighted_slip_num += ref_notional * slip_diff_bp
        weighted_notional_den += ref_notional
        total_slip_usd += slip_diff_usd
        if max_adverse_bp is None or slip_diff_bp > max_adverse_bp:
            max_adverse_bp = slip_diff_bp

        state = "OK"
        if slip_diff_bp > warn_bp_d:
            sev = SEVERITY_CRITICAL if slip_diff_bp > crit_bp_d else SEVERITY_WARN
            state = "BREAK_CRITICAL" if sev == SEVERITY_CRITICAL else "BREAK_WARN"
            breaks.append(
                ReconcileBreak(
                    code=BREAK_SHADOW_SLIPPAGE_BLOWOUT,
                    severity=sev,
                    venue=venue,
                    symbol=symbol,
                    client_order_id=lb["cloid"] or sb["cloid"],
                    qty_diff=_dec_to_float(l_qty - s_qty),
                    usd_diff=_dec_to_float(slip_diff_usd),
                    bps_diff=_dec_to_float(slip_diff_bp),
                    message=(
                        f"{venue}:{symbol} ({side_label}) live slippage blowout: "
                        f"live VWAP {l_vwap:,.6f} vs shadow {s_vwap:,.6f} "
                        f"({slip_diff_bp:+.2f} bp / ${slip_diff_usd:+,.2f}; "
                        f"warn>{warn_bp_d:.1f} bp, crit>{crit_bp_d:.1f} bp)"
                    ),
                    details={
                        "live_fill_count": lb["fill_count"],
                        "live_qty": _dec_to_float(l_qty),
                        "live_vwap": _dec_to_float(l_vwap),
                        "match_tag": match_tag,
                        "shadow_fill_count": sb["fill_count"],
                        "shadow_qty": _dec_to_float(s_qty),
                        "shadow_vwap": _dec_to_float(s_vwap),
                        "side": side_label,
                        "slip_diff_bp": _dec_to_float(slip_diff_bp),
                        "slip_diff_usd": _dec_to_float(slip_diff_usd),
                    },
                )
            )

        comparisons.append(
            {
                "cloid": lb["cloid"] or sb["cloid"],
                "live_qty": _dec_to_float(l_qty),
                "live_vwap": _dec_to_float(l_vwap),
                "match_tag": match_tag,
                "shadow_qty": _dec_to_float(s_qty),
                "shadow_vwap": _dec_to_float(s_vwap),
                "side": side_label,
                "slip_diff_bp": _dec_to_float(slip_diff_bp),
                "slip_diff_usd": _dec_to_float(slip_diff_usd),
                "state": state,
                "symbol": symbol,
                "venue": venue,
            }
        )

    mean_slip_bp = (weighted_slip_num / weighted_notional_den) if weighted_notional_den > _ZERO else _ZERO

    # Portfolio-weighted mean blowout escalation check
    if matched_keys and mean_slip_bp > crit_bp_d and not any(b.severity == SEVERITY_CRITICAL for b in breaks):
        breaks.append(
            ReconcileBreak(
                code=BREAK_SHADOW_SLIPPAGE_BLOWOUT,
                severity=SEVERITY_CRITICAL,
                venue="ALL",
                symbol="PORTFOLIO",
                usd_diff=_dec_to_float(total_slip_usd),
                bps_diff=_dec_to_float(mean_slip_bp),
                message=(
                    f"Portfolio notional-weighted shadow-vs-live slippage {mean_slip_bp:+.2f} bp "
                    f"exceeds critical limit {crit_bp_d:.1f} bp"
                ),
                details={"mean_slip_diff_bp": _dec_to_float(mean_slip_bp), "reason": "portfolio_mean_blowout"},
            )
        )

    sorted_breaks = _sort_breaks(breaks)
    status = _worst_severity([b.severity for b in sorted_breaks])
    halt_recommended = status == SEVERITY_CRITICAL

    metrics: Dict[str, Any] = {
        "break_count": len(sorted_breaks),
        "comparisons": comparisons,
        "matched_count": len(matched_keys),
        "max_adverse_slip_diff_bp": None if max_adverse_bp is None else _dec_to_float(max_adverse_bp),
        "mean_slip_diff_bp": _dec_to_float(mean_slip_bp),
        "thresholds": {
            "critical_slip_diff_bp": _dec_to_float(crit_bp_d),
            "warn_slip_diff_bp": _dec_to_float(warn_bp_d),
        },
        "total_slip_diff_usd": _dec_to_float(total_slip_usd),
        "unmatched_live_count": len(unmatched_live),
        "unmatched_live_keys": [f"{v}:{s}:{t}" for v, s, t in unmatched_live],
        "unmatched_shadow_count": len(unmatched_shadow),
        "unmatched_shadow_keys": [f"{v}:{s}:{t}" for v, s, t in unmatched_shadow],
    }

    if status == SEVERITY_OK:
        summary = (
            f"Shadow vs Live OK: {len(matched_keys)} execution(s) matched; "
            f"weighted slippage diff {mean_slip_bp:+.2f} bp (${total_slip_usd:+,.2f})."
        )
    else:
        summary = (
            f"Shadow vs Live {status}: {len(sorted_breaks)} slippage blowout(s) across "
            f"{len(matched_keys)} execution(s); weighted diff {mean_slip_bp:+.2f} bp "
            f"(worst {max_adverse_bp or _ZERO:+.2f} bp, ${total_slip_usd:+,.2f})."
        )

    return ReconcileReport(
        section="shadow_vs_live",
        status=status,
        halt_recommended=halt_recommended,
        breaks=sorted_breaks,
        metrics=metrics,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Exact Zero-Residual PnL Attribution Waterfall
# ---------------------------------------------------------------------------


def _parse_pnl_components(components: Union[Mapping[str, Any], PnlComponents]) -> Dict[str, Decimal]:
    if isinstance(components, PnlComponents):
        raw_map: Mapping[str, Any] = components.to_mapping()
    elif isinstance(components, Mapping):
        raw_map = components
    else:
        raise ValueError(f"components: expected Mapping or PnlComponents, got {type(components).__name__}")

    parsed: Dict[str, Decimal] = {}
    for raw_key, raw_val in raw_map.items():
        key_str = str(raw_key).strip()
        canonical = _PNL_ALIAS_TO_CANONICAL.get(key_str)
        if canonical is None:
            raise ValueError(
                f"Unknown PnL attribution component {raw_key!r}; "
                f"expected one of {sorted(_PNL_ALIAS_TO_CANONICAL)}"
            )
        val = _to_decimal(raw_val, f"components[{key_str!r}]")
        if canonical in parsed and parsed[canonical] != val:
            raise ValueError(
                f"Conflicting duplicate aliases for {canonical!r}: {parsed[canonical]} vs {val}"
            )
        parsed[canonical] = val

    return {canonical: parsed.get(canonical, _ZERO) for canonical, _, _, _ in PNL_COMPONENT_SPECS}


def attribute_pnl_waterfall(
    start_equity_usd: float,
    end_equity_usd: float,
    components: Union[Mapping[str, Any], PnlComponents],
    external_flows_usd: float = 0.0,
    *,
    residual_tol_usd: float = 1e-6,
    critical_residual_usd: float = 100.0,
) -> ReconcileReport:
    """Compute exact 8-component PnL attribution waterfall and enforce zero-residual identity.

    Identity:
        Total Net PnL = end_equity_usd - start_equity_usd - external_flows_usd
        Attributed    = Price Alpha + Funding/Carry + Spread Capture + Maker Rebates
                      - Taker Fees - Slippage/Impact - Borrow/Financing - Collateral Haircut/FX
        Residual      = Total Net PnL - Attributed
    Emits BREAK_PNL_RESIDUAL whenever |Residual| > residual_tol_usd (default 1e-6 USD).
    """
    start_eq = _to_decimal(start_equity_usd, "start_equity_usd")
    end_eq = _to_decimal(end_equity_usd, "end_equity_usd")
    ext_flows = _to_decimal(external_flows_usd, "external_flows_usd")
    res_tol = _to_non_negative_decimal(residual_tol_usd, "residual_tol_usd")
    crit_res = _to_non_negative_decimal(critical_residual_usd, "critical_residual_usd")
    if crit_res < res_tol:
        raise ValueError("critical_residual_usd must be >= residual_tol_usd")

    comp_vals = _parse_pnl_components(components)

    total_net_pnl = end_eq - start_eq - ext_flows
    gross_revenue = _ZERO
    total_cost_drag = _ZERO
    attributed_net_pnl = _ZERO

    def _to_bps(usd_val: Decimal) -> Decimal:
        if start_eq > _ZERO:
            return (usd_val / start_eq) * _TEN_THOUSAND
        return _ZERO

    def _to_pct_share(usd_val: Decimal) -> Decimal:
        if abs(total_net_pnl) > _PNL_SHARE_EPS:
            return (usd_val / total_net_pnl) * _HUNDRED
        return _ZERO

    waterfall: List[Dict[str, Any]] = []
    for canonical, label, sign, _aliases in PNL_COMPONENT_SPECS:
        raw_val = comp_vals[canonical]
        signed_val = raw_val if sign > 0 else -raw_val
        if sign > 0:
            gross_revenue += raw_val
        else:
            total_cost_drag += raw_val
        attributed_net_pnl += signed_val
        waterfall.append(
            {
                "bps_of_start_equity": _dec_to_float(_to_bps(signed_val)),
                "component": canonical,
                "label": label,
                "pct_share": _dec_to_float(_to_pct_share(signed_val)),
                "raw_usd": _dec_to_float(raw_val),
                "sign": sign,
                "usd": _dec_to_float(signed_val),
            }
        )

    residual = total_net_pnl - attributed_net_pnl
    abs_residual = abs(residual)
    identity_holds = abs_residual <= res_tol

    breaks: List[ReconcileBreak] = []
    if not identity_holds:
        sev = SEVERITY_CRITICAL if abs_residual > crit_res else SEVERITY_WARN
        breaks.append(
            ReconcileBreak(
                code=BREAK_PNL_RESIDUAL,
                severity=sev,
                venue="ALL",
                symbol="PORTFOLIO",
                usd_diff=_dec_to_float(residual),
                bps_diff=_dec_to_float(_to_bps(residual)),
                message=(
                    f"PnL attribution residual ${residual:+,.6f} exceeds tolerance "
                    f"${res_tol:.6f} (total_net_pnl=${total_net_pnl:+,.6f}, "
                    f"attributed=${attributed_net_pnl:+,.6f})"
                ),
                details={
                    "attributed_net_pnl_usd": _dec_to_float(attributed_net_pnl),
                    "critical_residual_usd": _dec_to_float(crit_res),
                    "end_equity_usd": _dec_to_float(end_eq),
                    "external_flows_usd": _dec_to_float(ext_flows),
                    "residual_tol_usd": _dec_to_float(res_tol),
                    "residual_usd": _dec_to_float(residual),
                    "start_equity_usd": _dec_to_float(start_eq),
                    "total_net_pnl_usd": _dec_to_float(total_net_pnl),
                },
            )
        )

    sorted_breaks = _sort_breaks(breaks)
    status = _worst_severity([b.severity for b in sorted_breaks])
    halt_recommended = status == SEVERITY_CRITICAL

    metrics: Dict[str, Any] = {
        "attributed_net_pnl_usd": _dec_to_float(attributed_net_pnl),
        "attributed_return_bps": _dec_to_float(_to_bps(attributed_net_pnl)),
        "break_count": len(sorted_breaks),
        "end_equity_usd": _dec_to_float(end_eq),
        "external_flows_usd": _dec_to_float(ext_flows),
        "gross_revenue_usd": _dec_to_float(gross_revenue),
        "identity_holds": identity_holds,
        "residual_bps": _dec_to_float(_to_bps(residual)),
        "residual_pct_share": _dec_to_float(_to_pct_share(residual)),
        "residual_tol_usd": _dec_to_float(res_tol),
        "residual_usd": _dec_to_float(residual),
        "start_equity_usd": _dec_to_float(start_eq),
        "total_cost_drag_usd": _dec_to_float(total_cost_drag),
        "total_net_pnl_usd": _dec_to_float(total_net_pnl),
        "total_return_bps": _dec_to_float(_to_bps(total_net_pnl)),
        "waterfall": waterfall,
    }

    if status == SEVERITY_OK:
        summary = (
            f"PnL Attribution OK: net PnL ${total_net_pnl:+,.2f} "
            f"({_to_bps(total_net_pnl):+.2f} bp of start equity ${start_eq:,.2f}); "
            f"gross ${gross_revenue:+,.2f}, costs ${total_cost_drag:,.2f}, "
            f"residual ${residual:+,.6f} (exact identity verified)."
        )
    else:
        summary = (
            f"PnL Attribution {status}: net PnL ${total_net_pnl:+,.2f} vs attributed "
            f"${attributed_net_pnl:+,.2f}; unexplained residual ${residual:+,.6f} "
            f"(tol ${res_tol:.6f})."
        )

    return ReconcileReport(
        section="pnl_attribution",
        status=status,
        halt_recommended=halt_recommended,
        breaks=sorted_breaks,
        metrics=metrics,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Unified Day-1 Operations Reconciliation Orchestrator
# ---------------------------------------------------------------------------


def run_full_reconciliation(
    *,
    internal_positions: Union[Mapping[Any, Any], Sequence[Mapping[str, Any]]] = (),
    exchange_positions: Union[Mapping[Any, Any], Sequence[Mapping[str, Any]]] = (),
    mark_prices: Mapping[Any, Any] = (),
    pending_journal_intents: Optional[Sequence[Mapping[str, Any]]] = None,
    internal_orders: Sequence[Mapping[str, Any]] = (),
    exchange_open_orders: Sequence[Mapping[str, Any]] = (),
    internal_fills: Sequence[Mapping[str, Any]] = (),
    exchange_fills: Sequence[Mapping[str, Any]] = (),
    fee_schedule_bp: Optional[Mapping[Any, Any]] = None,
    internal_funding: Optional[Union[Mapping[Any, Any], Sequence[Mapping[str, Any]]]] = None,
    exchange_funding: Optional[Union[Mapping[Any, Any], Sequence[Mapping[str, Any]]]] = None,
    shadow_fills: Optional[Sequence[Mapping[str, Any]]] = None,
    live_fills: Optional[Sequence[Mapping[str, Any]]] = None,
    pnl_start_equity_usd: Optional[float] = None,
    pnl_end_equity_usd: Optional[float] = None,
    pnl_components: Optional[Union[Mapping[str, Any], PnlComponents]] = None,
    pnl_external_flows_usd: float = 0.0,
    qty_tol: float = 1e-6,
    usd_tol: float = 25.0,
    critical_usd_tol: float = 500.0,
    fee_tol_bp: float = 0.25,
    fee_tol_usd: float = 0.001,
    critical_fee_overcharge_bp: float = 5.0,
    critical_missing_fill_usd: float = 500.0,
    critical_orphan_order_usd: float = 500.0,
    funding_usd_tol: float = 1.0,
    funding_critical_usd_tol: float = 100.0,
    warn_slip_diff_bp: float = 10.0,
    critical_slip_diff_bp: float = 30.0,
    pnl_residual_tol_usd: float = 1e-6,
    pnl_critical_residual_usd: float = 100.0,
    as_of_ms: Optional[int] = None,
    max_intent_age_ms: Optional[int] = None,
) -> ReconcileReport:
    """Run all enabled Day-1 reconciliation and PnL attribution checks into one unified report.

    Deterministic, pure stdlib, zero network/disk I/O, strict JSON-safe output with a
    plain-English executive summary ready for APEX Terminal.
    """
    section_reports: Dict[str, ReconcileReport] = {}

    # 1. Positions (3-way)
    pos_marks: Mapping[Any, Any] = mark_prices if isinstance(mark_prices, Mapping) else {}
    section_reports["positions"] = reconcile_positions(
        internal_positions=internal_positions,
        exchange_positions=exchange_positions,
        mark_prices=pos_marks,
        pending_journal_intents=pending_journal_intents,
        qty_tol=qty_tol,
        usd_tol=usd_tol,
        critical_usd_tol=critical_usd_tol,
        now_ms=as_of_ms,
        max_intent_age_ms=max_intent_age_ms,
    )

    # 2. Orders, fills, duplicates, fee tiers
    section_reports["orders_and_fills"] = reconcile_orders_and_fills(
        internal_orders=internal_orders,
        exchange_open_orders=exchange_open_orders,
        internal_fills=internal_fills,
        exchange_fills=exchange_fills,
        fee_schedule_bp=fee_schedule_bp,
        qty_tol=qty_tol,
        fee_tol_bp=fee_tol_bp,
        fee_tol_usd=fee_tol_usd,
        critical_fee_overcharge_bp=critical_fee_overcharge_bp,
        critical_missing_fill_usd=critical_missing_fill_usd,
        critical_orphan_order_usd=critical_orphan_order_usd,
    )

    # 3. Funding (run when provided)
    if internal_funding is not None or exchange_funding is not None:
        section_reports["funding"] = reconcile_funding(
            internal_funding={} if internal_funding is None else internal_funding,
            exchange_funding={} if exchange_funding is None else exchange_funding,
            usd_tol=funding_usd_tol,
            critical_usd_tol=funding_critical_usd_tol,
        )

    # 4. Shadow vs Live execution slippage (run when provided)
    if shadow_fills is not None or live_fills is not None:
        section_reports["shadow_vs_live"] = reconcile_shadow_vs_live(
            shadow_fills=() if shadow_fills is None else shadow_fills,
            live_fills=() if live_fills is None else live_fills,
            warn_slip_diff_bp=warn_slip_diff_bp,
            critical_slip_diff_bp=critical_slip_diff_bp,
        )

    # 5. Exact zero-residual PnL attribution waterfall (all 3 required if any provided)
    pnl_args_given = (
        pnl_start_equity_usd is not None,
        pnl_end_equity_usd is not None,
        pnl_components is not None,
    )
    if any(pnl_args_given):
        if not all(pnl_args_given):
            raise ValueError(
                "pnl_start_equity_usd, pnl_end_equity_usd, and pnl_components must all be provided together"
            )
        assert pnl_start_equity_usd is not None
        assert pnl_end_equity_usd is not None
        assert pnl_components is not None
        section_reports["pnl_attribution"] = attribute_pnl_waterfall(
            start_equity_usd=pnl_start_equity_usd,
            end_equity_usd=pnl_end_equity_usd,
            components=pnl_components,
            external_flows_usd=pnl_external_flows_usd,
            residual_tol_usd=pnl_residual_tol_usd,
            critical_residual_usd=pnl_critical_residual_usd,
        )

    all_breaks: List[ReconcileBreak] = []
    for rep in section_reports.values():
        all_breaks.extend(rep.breaks)
    sorted_breaks = _sort_breaks(all_breaks)

    overall_status = _worst_severity([rep.status for rep in section_reports.values()])
    halt_recommended = overall_status == SEVERITY_CRITICAL

    counts_by_code: Dict[str, int] = {}
    counts_by_severity: Dict[str, int] = {
        SEVERITY_OK: 0,
        SEVERITY_WARN: 0,
        SEVERITY_CRITICAL: 0,
    }
    venues_seen = set()
    for brk in sorted_breaks:
        counts_by_code[brk.code] = counts_by_code.get(brk.code, 0) + 1
        counts_by_severity[brk.severity] += 1
        if brk.venue and brk.venue != "ALL":
            venues_seen.add(brk.venue)

    for row in section_reports["positions"].metrics.get("positions", []):
        if row.get("venue"):
            venues_seen.add(row["venue"])
    if "funding" in section_reports:
        for row in section_reports["funding"].metrics.get("rows", []):
            if row.get("venue"):
                venues_seen.add(row["venue"])
    if "shadow_vs_live" in section_reports:
        for row in section_reports["shadow_vs_live"].metrics.get("comparisons", []):
            if row.get("venue"):
                venues_seen.add(row["venue"])
    for seq in (internal_orders, exchange_open_orders, internal_fills, exchange_fills):
        for rec in seq:
            if isinstance(rec, Mapping):
                v = _clean_str(rec.get("venue"))
                if v:
                    venues_seen.add(v)

    # Build plain-English executive summary for APEX Terminal
    if overall_status == SEVERITY_OK:
        action_line = "VERDICT: OK — all reconciliation and attribution checks passed; normal trading cleared."
    elif overall_status == SEVERITY_WARN:
        action_line = (
            f"VERDICT: WARN — {len(sorted_breaks)} non-critical break(s) detected; "
            f"inspect before expanding risk."
        )
    else:
        action_line = (
            f"VERDICT: CRITICAL_HALT_RECOMMENDED — {counts_by_severity[SEVERITY_CRITICAL]} critical "
            f"and {counts_by_severity[SEVERITY_WARN]} warning break(s); "
            f"HALT new openings immediately (reduce-only reductions remain permitted)."
        )

    section_lines = [section_reports[name].summary for name in sorted(section_reports)]
    top_break_lines = [
        f"  - [{b.severity}] {b.code} ({b.venue}:{b.symbol}): {b.message}"
        for b in sorted_breaks[:5]
    ]
    summary_parts = [action_line] + section_lines
    if top_break_lines:
        summary_parts.append("Top breaks:\n" + "\n".join(top_break_lines))
    executive_summary = "\n".join(summary_parts)

    metrics: Dict[str, Any] = {
        "break_counts_by_code": {k: counts_by_code[k] for k in sorted(counts_by_code)},
        "break_counts_by_severity": counts_by_severity,
        "executive_summary": executive_summary,
        "section_statuses": {k: section_reports[k].status for k in sorted(section_reports)},
        "sections": {k: section_reports[k].to_dict() for k in sorted(section_reports)},
        "sections_checked": sorted(section_reports),
        "venues_checked": sorted(venues_seen),
    }

    return ReconcileReport(
        section="full",
        status=overall_status,
        halt_recommended=halt_recommended,
        breaks=sorted_breaks,
        metrics=metrics,
        summary=executive_summary,
        as_of_ms=as_of_ms,
    )

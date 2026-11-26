"""Paper-only end-to-end multi-execution cycle: telemetry -> arb -> sleeves -> portfolio router.

One call to `run_multi_exec_cycle` plans a single auditable paper cycle across
the proprietary sleeves (`cross_venue_arb` / `hip3_arb`, `prop_mm`,
`hedge_fund_core`) and returns a viewer-safe `apex.portfolio_multi_exec.v1`
snapshot. Nothing here sends an order, opens a socket, reads a key or reads a
clock; the caller passes `now_ms` and every account snapshot explicitly.

Pipeline (each step fails closed and records why):

1. Three-Plane Isolation is executed first (`assert_three_plane_isolation`).
   Customer-order / key-like fields in telemetry, OEV data or intent metadata
   raise `ThreePlaneIsolationError`. Telemetry or OEV data that is merely
   unscannable (non-finite floats, odd types) is treated as corrupt instead.
2. `apex.arb_router.route_snapshot` turns the `apex.telemetry_spine.v1`
   snapshot into paired arb intents. A missing, stale, tampered or corrupt
   snapshot yields zero arb intents and one `arb_router` rejection; the other
   sleeves (and every reduction) still route.
3. Each executable arb leg becomes a `SleeveIntent`:
   `qty = ROUND_DOWN(notional_usd / ref_px, qty_quantum)`, `mid_px = ref_px`,
   `limit_px = ref_px * (1 + slippage_guard)` for buys and
   `ref_px * (1 - slippage_guard)` for sells, so opposing sleeves on the same
   market cross at `mid_px`. Legs without a reference price, legs that round to
   zero, and oracle-proxy hedge legs (not an executable venue unless
   `allow_oracle_proxy_legs`) are refused, and a pair is atomic: if any leg is
   refused or scaled anywhere in the cycle, the whole pair is dropped.
4. Openings (never `reduce_only=True` intents) are blocked on assets flagged by
   an `apex.oev_oracle.v1`-like snapshot (`status == "CRIT"` or
   `dispersion_bp >= oev_dispersion_block_bp`). A malformed, stale or
   future-dated OEV snapshot blocks every opening. An opening whose mid differs
   from a market's single reduction mid is refused before routing, so stale
   arb marks can never knock a reduction out through the router's
   `mid_mismatch` rule.
5. `apex.fund.portfolio_router.route_portfolio_cycle` applies budgets, venue
   health, margin tiers (RED/BLACK block openings, AMBER scales them) and
   reduction-first internal crossing with exact `Decimal` conservation.

KPI formulas (exact `Decimal`; USDT-quoted legs are counted 1:1 as USD, the
peg basis having been neutralized by the arb router):

* `gross_accepted_notional_usd = sum(intent.qty * intent.mid_px)` over the
  router's accepted intents (after AMBER scaling).
* `internal_crossed_notional_usd = sum(2 * fill.notional_usd)`: side notional,
  both the buying and the selling sleeve's side of every internal cross.
  `internal_matched_notional_usd = sum(fill.notional_usd)` is the one-sided
  figure.
* `external_routed_notional_usd = sum(order.qty * market_mid)`.
* Identity (checked every cycle): gross = internal side notional + external.
* `crossing_efficiency_pct = internal_crossed_notional_usd /
  gross_accepted_notional_usd * 100`, rounded half-even to 4 dp; `0` when gross
  is zero.
* `estimated_fee_savings_usd = sum(fill.saved_fee_usd)` (both legs' taker fee
  at the venue rate `fee_bp_by_venue / 1e4`).
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import (
    MAX_EMAX, MIN_EMIN, ROUND_DOWN, ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, Inexact,
    InvalidOperation, Overflow,
)

from apex.arb_router import ArbPlan, ArbRouterConfig, route_snapshot
from apex.fund.portfolio_router import (
    _FORBIDDEN_KEYS,
    PlaneIsolationConfig,
    PortfolioPlan,
    SleeveBudget,
    SleeveIntent,
    ThreePlaneIsolationError,
    VenueState,
    assert_three_plane_isolation,
    route_portfolio_cycle,
)

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.portfolio_multi_exec.v1"
OEV_SCHEMA = "apex.oev_oracle.v1"
MM_SLEEVE = "prop_mm"
CORE_SLEEVE = "hedge_fund_core"

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_HUNDRED = Decimal("100")
_BP = Decimal("10000")
_PCT_QUANTUM = Decimal("0.0001")
_MARGIN_QUANTUM = Decimal("0.01")
# Exact arithmetic: any rounding, overflow or invalid operation raises instead of drifting.
_EXACT = Context(prec=200, Emax=MAX_EMAX, Emin=MIN_EMIN, traps=[Inexact, InvalidOperation, Overflow, DivisionByZero])
# Division (qty, percentages) is quantized explicitly right after this context computes it.
_DIVIDE = Context(prec=60, Emax=MAX_EMAX, Emin=MIN_EMIN, traps=[InvalidOperation, Overflow, DivisionByZero])
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")
_QUOTE_SUFFIXES = ("USDT", "USDC", "-PERP", "PERP", "/USD", "USD")


@dataclass(frozen=True)
class SleeveExposure:
    """Per-sleeve marks fed to the portfolio router.

    `positions_usd` holds signed USD marks keyed by `(venue, symbol)` and
    `drawdown_pct` is in percentage points, exactly as
    `route_portfolio_cycle(sleeve_positions_usd=..., sleeve_drawdowns_pct=...)`
    expects. A sleeve with no exposure entry cannot open (router
    `sleeve_telemetry`), but its reductions still route.
    """

    positions_usd: Mapping[tuple[str, str], Decimal]
    drawdown_pct: Decimal


@dataclass(frozen=True)
class MultiExecRouterConfig:
    slippage_guard: Decimal = Decimal("0.0010")
    qty_quantum: Decimal = Decimal("0.00000001")
    amber_opening_scale: Decimal = Decimal("0.50")
    oev_dispersion_block_bp: Decimal = Decimal("50")
    oev_max_age_ms: int = 300_000
    allow_oracle_proxy_legs: bool = False

    def __post_init__(self):
        for name in ("slippage_guard", "qty_quantum", "amber_opening_scale", "oev_dispersion_block_bp"):
            value = getattr(self, name)
            if not _decimal_ok(value) or value < _ZERO:
                raise ValueError(f"{name} must be a finite non-negative Decimal")
        if self.slippage_guard >= _ONE:
            raise ValueError("slippage_guard must be below 1")
        if self.qty_quantum <= _ZERO:
            raise ValueError("qty_quantum must be positive")
        if self.amber_opening_scale > _ONE:
            raise ValueError("amber_opening_scale must be within [0, 1]")
        if type(self.oev_max_age_ms) is not int or self.oev_max_age_ms < 0:
            raise ValueError("oev_max_age_ms must be a non-negative integer")
        if type(self.allow_oracle_proxy_legs) is not bool:
            raise ValueError("allow_oracle_proxy_legs must be a bool")


# --------------------------------------------------------------------------- helpers


def _decimal_ok(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def _add(left: Decimal, right: Decimal) -> Decimal:
    return _EXACT.add(left, right)


def _mul(left: Decimal, right: Decimal) -> Decimal:
    return _EXACT.multiply(left, right)


def _sum(values) -> Decimal:
    total = _ZERO
    for value in values:
        total = _add(total, value)
    return total


def _ratio_pct(numerator: Decimal, denominator: Decimal, quantum: Decimal) -> Decimal:
    if denominator == _ZERO:
        return _ZERO.quantize(quantum)
    value = _DIVIDE.multiply(_DIVIDE.divide(numerator, denominator), _HUNDRED)
    return value.quantize(quantum, rounding=ROUND_HALF_EVEN, context=_DIVIDE)


def _d(value: Decimal) -> str:
    """Plain (never scientific) exact string for a Decimal; any zero renders as "0"."""
    return "0" if value == _ZERO else format(value, "f")


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True)


def _sha256(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _mask_text(text: str) -> str:
    return _ADDRESS.sub(lambda match: match.group(0)[:6] + "…" + match.group(0)[-4:], text)


def mask_addresses(value):
    """Mask every full 0x address (keys and values) to first six + last four characters."""
    if isinstance(value, str):
        return _mask_text(value)
    if isinstance(value, Mapping):
        return {_mask_text(str(key)): mask_addresses(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [mask_addresses(child) for child in value]
    return value


def _forbidden_path(path: str) -> bool:
    leaf = re.sub(r"\[\d+\]$", "", path.rsplit(".", 1)[-1])
    normalized = re.sub(r"[^a-z0-9]", "", leaf.casefold())
    return any(term in normalized for term in _FORBIDDEN_KEYS)


def _scan_untrusted(isolation: PlaneIsolationConfig, value: object) -> bool:
    """True when clean; raises on an isolation breach; False when merely unscannable/corrupt."""
    try:
        assert_three_plane_isolation(isolation, value)
    except ThreePlaneIsolationError as exc:
        if _forbidden_path(str(exc)):
            raise
        return False
    return True


def _asset_keys(symbol: str) -> set[str]:
    text = symbol.strip().upper()
    if text.endswith(":ORACLE"):
        text = text[: -len(":ORACLE")]
    keys = {text}
    if ":" in text:
        keys.add(text.split(":", 1)[1])
    for key in list(keys):
        for suffix in _QUOTE_SUFFIXES:
            if key.endswith(suffix) and len(key) > len(suffix):
                keys.add(key[: -len(suffix)])
                break
    return {key for key in keys if key}


def _intent_shape_ok(intent: SleeveIntent) -> bool:
    """The router's own validity rule, applied at intake so pre-gates only see well-formed intents."""
    return (
        all(isinstance(v, str) and v.strip() for v in (intent.intent_id, intent.sleeve, intent.venue, intent.symbol))
        and intent.side in ("buy", "sell")
        and type(intent.reduce_only) is bool
        and all(_decimal_ok(v) and v > _ZERO for v in (intent.qty, intent.limit_px, intent.mid_px))
    )


def _intent_source(intent: SleeveIntent, default: str) -> str:
    metadata = intent.metadata
    if isinstance(metadata, Mapping) and isinstance(metadata.get("source"), str) and metadata["source"].strip():
        return metadata["source"].strip()
    return default


# --------------------------------------------------------------------------- arb


def plan_arb(telemetry_snapshot, *, now_ms: int, arb_config: ArbRouterConfig | None = None) -> ArbPlan:
    """Pure arb plan; any unexpected router fault on corrupt telemetry fails closed to an empty plan."""
    if arb_config is not None and not isinstance(arb_config, ArbRouterConfig):
        raise ValueError("arb_config must be an ArbRouterConfig")
    try:
        return route_snapshot(telemetry_snapshot, now_ms=now_ms, cfg=arb_config)
    except Exception:  # noqa: BLE001 - corrupt telemetry must never crash other sleeves' reductions
        return route_snapshot(None, now_ms=now_ms, cfg=arb_config)


def translate_arb_plan(
    plan: ArbPlan, cfg: MultiExecRouterConfig | None = None,
) -> tuple[list[SleeveIntent], list[dict], dict[str, str]]:
    """Executable arb legs -> `SleeveIntent`s; returns (intents, refusals, intent_id -> pair_id)."""
    cfg = MultiExecRouterConfig() if cfg is None else cfg
    intents, refusals, pair_of = [], [], {}
    for leg in plan.intents:
        pair_of[leg.intent_id] = leg.pair_id
        reason = None
        notional, ref_px = leg.notional_usd, leg.ref_px
        if leg.reduce_only is not False:
            reason = "arb_leg_not_opening"
        elif leg.instrument == "oracle_proxy" and not cfg.allow_oracle_proxy_legs:
            reason = "oracle_proxy_leg_not_executable"
        elif not _decimal_ok(ref_px) or ref_px <= _ZERO:
            reason = "missing_or_invalid_ref_px"
        elif not _decimal_ok(notional) or notional <= _ZERO:
            reason = "non_positive_notional"
        elif leg.side not in ("buy", "sell"):
            reason = "invalid_side"
        qty = _ZERO
        if reason is None:
            try:
                qty = _DIVIDE.divide(notional, ref_px).quantize(cfg.qty_quantum, rounding=ROUND_DOWN, context=_DIVIDE)
            except (InvalidOperation, ArithmeticError):
                reason = "qty_not_representable"
            else:
                if qty <= _ZERO:
                    reason = "qty_rounds_to_zero"
        if reason is not None:
            refusals.append({"intent_id": leg.intent_id, "sleeve": leg.sleeve, "reason": reason})
            continue
        guard = _add(_ONE, cfg.slippage_guard) if leg.side == "buy" else _add(_ONE, cfg.slippage_guard.copy_negate())
        intents.append(SleeveIntent(
            intent_id=leg.intent_id, sleeve=leg.sleeve, venue=leg.venue, symbol=leg.symbol, side=leg.side,
            qty=qty, limit_px=_mul(ref_px, guard), mid_px=ref_px, reduce_only=False,
            reason="arb_router",
            metadata={"source": "telemetry_spine", "pair_id": leg.pair_id, "leg_index": leg.leg_index},
        ))
    return intents, refusals, pair_of


# --------------------------------------------------------------------------- OEV


def _oev_number(value) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        value = repr(value)
    if not isinstance(value, (str, int, Decimal)):
        return None
    try:
        number = Decimal(value)
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _oev_rows(snapshot: Mapping) -> list | None:
    rows = []
    for key in ("assets", "alerts", "feeds", "markets"):
        if key in snapshot:
            if not isinstance(snapshot[key], list):
                return None
            rows.extend(snapshot[key])
    return rows


def parse_oev_blocks(oev_snapshot, *, now_ms: int, cfg: MultiExecRouterConfig) -> tuple[bool, list[dict], list[dict]]:
    """Return (block_all_openings, [{asset_keys, venue, ...}], warnings) from a loose OEV dict."""
    if oev_snapshot is None:
        return False, [], []
    if not isinstance(oev_snapshot, Mapping):
        return True, [], [{"code": "oev_snapshot_malformed"}]
    schema = oev_snapshot.get("schema")
    if schema is not None and schema != OEV_SCHEMA:
        return True, [], [{"code": "oev_schema_mismatch"}]
    warnings = []
    if "generated_ms" in oev_snapshot:
        generated = oev_snapshot["generated_ms"]
        if type(generated) is not int or generated < 0:
            return True, [], [{"code": "oev_snapshot_malformed"}]
        age = now_ms - generated
        if age < 0:
            return True, [], [{"code": "oev_snapshot_future_dated"}]
        if age > cfg.oev_max_age_ms:
            return True, [], [{"code": "oev_snapshot_stale", "age_ms": age}]
    else:
        warnings.append({"code": "oev_snapshot_undated"})
    top_status = oev_snapshot.get("status")
    top_crit = isinstance(top_status, str) and top_status.strip().upper() == "CRIT"
    rows = _oev_rows(oev_snapshot)
    if rows is None:
        return True, [], warnings + [{"code": "oev_snapshot_malformed"}]
    blocks = []
    for row in rows:
        if not isinstance(row, Mapping):
            return True, [], warnings + [{"code": "oev_row_malformed"}]
        status = row.get("status")
        status = status.strip().upper() if isinstance(status, str) else ""
        dispersion = None
        high = False
        if "dispersion_bp" in row:
            dispersion = _oev_number(row["dispersion_bp"])
            high = dispersion is None or dispersion.copy_abs() >= cfg.oev_dispersion_block_bp
        if status != "CRIT" and not high:
            continue
        asset = next((row[key] for key in ("asset", "symbol", "coin") if isinstance(row.get(key), str)), "")
        keys = _asset_keys(asset) if asset.strip() else set()
        if not keys:
            return True, [], warnings + [{"code": "oev_alert_without_asset"}]
        venue = row.get("venue")
        venue = venue.strip().lower() if isinstance(venue, str) and venue.strip() else None
        blocks.append({"asset_keys": keys, "venue": venue})
        warnings.append({
            "code": "oev_risk_block", "asset": asset.strip(), "venue": venue, "status": status or None,
            "dispersion_bp": _d(dispersion) if dispersion is not None else None,
        })
    if top_crit and not blocks:
        return True, [], warnings + [{"code": "oev_crit_without_assets"}]
    return False, blocks, warnings


def _oev_blocked(intent: SleeveIntent, blocks: list[dict]) -> bool:
    keys = _asset_keys(intent.symbol)
    venue = intent.venue.strip().lower()
    return any(block["asset_keys"] & keys and block["venue"] in (None, venue) for block in blocks)


# --------------------------------------------------------------------------- inputs


def _index(items, kind, attr: str) -> dict:
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise ValueError(f"{attr} collection must be a sequence of {kind.__name__}")
    indexed = {}
    for item in items:
        if not isinstance(item, kind):
            raise ValueError(f"{attr} collection must contain only {kind.__name__}")
        key = getattr(item, attr)
        if not isinstance(key, str) or not key.strip() or key in indexed:
            raise ValueError(f"missing or duplicate {attr}")
        indexed[key] = item
    return indexed


def _fee_rates(fee_bp_by_venue) -> dict[str, Decimal]:
    if fee_bp_by_venue is None:
        return {}
    if not isinstance(fee_bp_by_venue, Mapping):
        raise ValueError("fee_bp_by_venue must be a mapping")
    rates = {}
    for venue, bp in fee_bp_by_venue.items():
        if not isinstance(venue, str) or not _decimal_ok(bp) or bp < _ZERO:
            raise ValueError("fee_bp_by_venue must map venue names to finite non-negative Decimal bp")
        rates[venue] = _EXACT.divide(bp, _BP) if bp else _ZERO
    return rates


def _exposures(sleeve_exposures, warnings: list) -> tuple[dict, dict]:
    if sleeve_exposures is None:
        return {}, {}
    if not isinstance(sleeve_exposures, Mapping):
        raise ValueError("sleeve_exposures must be a mapping")
    positions, drawdowns = {}, {}
    for sleeve, exposure in sorted(sleeve_exposures.items(), key=lambda item: str(item[0])):
        if not isinstance(sleeve, str) or not isinstance(exposure, SleeveExposure):
            warnings.append({"code": "sleeve_exposure_malformed", "sleeve": str(sleeve)})
            continue
        positions[sleeve] = exposure.positions_usd
        drawdowns[sleeve] = exposure.drawdown_pct
    return positions, drawdowns


# --------------------------------------------------------------------------- cycle


def _route_with_pair_atomicity(
    submitted: list[SleeveIntent], pair_of: Mapping[str, str], dropped_pairs: set[str], route_kwargs: dict,
) -> tuple[PortfolioPlan, dict[str, str], set[str]]:
    """Route, then drop any arb pair with a refused or scaled leg and re-route without it.

    Every pass removes at least one pair, so the loop ends. Returns the final
    plan, the first recorded refusal reason per leg of every dropped pair, and
    the dropped pair ids.
    """
    pair_reasons: dict[str, str] = {}
    while True:
        batch = [intent for intent in submitted if pair_of.get(intent.intent_id) not in dropped_pairs]
        plan = route_portfolio_cycle(batch, **route_kwargs)
        accepted = {intent.intent_id: intent.qty for intent in plan.accepted_intents}
        newly: set[str] = set()
        for rejection in plan.rejections:
            pair = pair_of.get(rejection.intent_id or "")
            if pair is not None:
                newly.add(pair)
                pair_reasons.setdefault(rejection.intent_id, rejection.reason)
        for intent in batch:
            pair = pair_of.get(intent.intent_id)
            if pair is not None and intent.intent_id in accepted and accepted[intent.intent_id] != intent.qty:
                newly.add(pair)
                pair_reasons.setdefault(intent.intent_id, "pair_leg_scaled")
        newly -= dropped_pairs
        if not newly:
            return plan, pair_reasons, dropped_pairs
        dropped_pairs = dropped_pairs | newly


def run_multi_exec_cycle(
    *,
    now_ms: int,
    isolation: PlaneIsolationConfig,
    telemetry_snapshot: Mapping | None,
    venue_states: Sequence[VenueState],
    sleeve_budgets: Sequence[SleeveBudget],
    sleeve_exposures: Mapping[str, SleeveExposure] | None,
    mm_intents: Sequence[SleeveIntent] = (),
    core_intents: Sequence[SleeveIntent] = (),
    oev_snapshot: Mapping | None = None,
    arb_config: ArbRouterConfig | None = None,
    router_config: MultiExecRouterConfig | None = None,
    fee_bp_by_venue: Mapping[str, Decimal] | None = None,
    demo_simulation: bool = False,
) -> dict:
    """Plan one paper multi-execution cycle and return the viewer-safe snapshot dict."""
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError("now_ms must be a non-negative integer (explicit clock, no wall-clock default)")
    assert_three_plane_isolation(isolation)
    cfg = MultiExecRouterConfig() if router_config is None else router_config
    if not isinstance(cfg, MultiExecRouterConfig):
        raise ValueError("router_config must be a MultiExecRouterConfig")
    if type(demo_simulation) is not bool:
        raise ValueError("demo_simulation must be a bool")
    venues = _index(venue_states, VenueState, "venue")
    budgets = _index(sleeve_budgets, SleeveBudget, "sleeve")
    fee_rates = _fee_rates(fee_bp_by_venue)
    warnings: list[dict] = []
    rejections: list[dict] = []
    positions, drawdowns = _exposures(sleeve_exposures, warnings)

    # 1. isolation scan of untrusted inputs (breach raises; corruption fails closed)
    telemetry_clean = telemetry_snapshot is None or _scan_untrusted(isolation, telemetry_snapshot)
    if not telemetry_clean:
        warnings.append({"code": "telemetry_unscannable"})
    oev_input = oev_snapshot
    if oev_snapshot is not None and not _scan_untrusted(isolation, oev_snapshot):
        oev_input = "corrupt"
    caller_intents: list[tuple[str, SleeveIntent]] = []
    for label, expected, group in (("mm", MM_SLEEVE, mm_intents), ("core", CORE_SLEEVE, core_intents)):
        if group is None:
            continue
        if isinstance(group, (str, bytes)) or not isinstance(group, Sequence):
            raise ValueError(f"{label}_intents must be a sequence")
        for item in group:
            if not isinstance(item, SleeveIntent):
                assert_three_plane_isolation(isolation, item if isinstance(item, (Mapping, list, tuple)) else None)
                rejections.append({"intent_id": None, "sleeve": expected, "stage": "intake", "reason": "invalid_intent"})
                continue
            assert_three_plane_isolation(isolation, item.metadata)
            if not _intent_shape_ok(item):
                rejections.append({"intent_id": item.intent_id if isinstance(item.intent_id, str) else None,
                                   "sleeve": expected, "stage": "intake", "reason": "invalid_intent"})
                continue
            if item.sleeve != expected:
                rejections.append({"intent_id": item.intent_id if isinstance(item.intent_id, str) else None,
                                   "sleeve": expected, "stage": "intake", "reason": "sleeve_source_mismatch"})
                continue
            caller_intents.append((label, item))

    # 2. arb plan
    arb_plan = plan_arb(telemetry_snapshot if telemetry_clean else None, now_ms=now_ms, arb_config=arb_config)
    snapshot_reject = next((item["reason"] for item in arb_plan.rejections if item.get("key") == "snapshot"), None)
    if snapshot_reject is not None:
        rejections.append({"intent_id": None, "sleeve": "cross_venue_arb", "stage": "arb_router",
                           "reason": f"telemetry_{snapshot_reject}"})

    # 3. arb legs -> SleeveIntents (pairs are atomic)
    arb_intents, refusals, pair_of = translate_arb_plan(arb_plan, cfg)
    dropped_pairs = {pair_of[item["intent_id"]] for item in refusals}
    refused_ids = {item["intent_id"] for item in refusals}
    pre_reasons: dict[str, str] = {item["intent_id"]: item["reason"] for item in refusals}

    # 4. pre-route gates: intent ids, OEV opening blocks, reduction mid authority
    block_all, oev_blocks, oev_warnings = parse_oev_blocks(oev_input, now_ms=now_ms, cfg=cfg)
    warnings.extend(oev_warnings)
    submitted: list[SleeveIntent] = []
    sources: dict[str, str] = {}
    seen_ids: set[str] = set()
    combined = [(label, intent) for label, intent in caller_intents] + [("arb", intent) for intent in arb_intents]
    for label, intent in combined:
        if intent.intent_id in seen_ids:
            if label == "arb":
                dropped_pairs.add(pair_of[intent.intent_id])
                pre_reasons.setdefault(intent.intent_id, "duplicate_intent_id")
            else:
                rejections.append({"intent_id": intent.intent_id, "sleeve": intent.sleeve, "stage": "intake",
                                   "reason": "duplicate_intent_id"})
            continue
        seen_ids.add(intent.intent_id)
        sources[intent.intent_id] = _intent_source(intent, "telemetry_spine" if label == "arb" else "caller")
        submitted.append(intent)

    reduction_mids: dict[tuple, set] = {}
    for intent in submitted:
        if intent.reduce_only:
            reduction_mids.setdefault((intent.venue, intent.symbol), set()).add(intent.mid_px)
    for market, mids in sorted(reduction_mids.items(), key=lambda item: (str(item[0][0]), str(item[0][1]))):
        if len(mids) > 1:
            warnings.append({"code": "reduction_mid_conflict", "venue": market[0], "symbol": market[1]})

    gated: list[SleeveIntent] = []
    for intent in submitted:
        reason = None
        if not intent.reduce_only:
            mids = reduction_mids.get((intent.venue, intent.symbol))
            if block_all:
                reason = "oev_risk_block_all"
            elif oev_blocks and _oev_blocked(intent, oev_blocks):
                reason = "oev_risk_block"
            elif mids is not None and len(mids) == 1 and intent.mid_px not in mids:
                reason = "mid_conflicts_with_reduction"
        if reason is None:
            gated.append(intent)
            continue
        if intent.intent_id in pair_of:
            dropped_pairs.add(pair_of[intent.intent_id])
            pre_reasons.setdefault(intent.intent_id, reason)
        else:
            rejections.append({"intent_id": intent.intent_id, "sleeve": intent.sleeve, "stage": "pre_gate",
                               "reason": reason})

    # 5. portfolio router (with pair atomicity)
    plan, pair_reasons, dropped_pairs = _route_with_pair_atomicity(gated, pair_of, set(dropped_pairs), {
        "isolation": isolation, "now_ms": now_ms, "budgets": budgets, "venues": venues,
        "sleeve_positions_usd": positions, "sleeve_drawdowns_pct": drawdowns, "fee_rates": fee_rates,
        "amber_opening_scale": cfg.amber_opening_scale,
    })
    by_id = {intent.intent_id: intent for intent in submitted}
    for rejection in plan.rejections:
        sleeve = by_id[rejection.intent_id].sleeve if rejection.intent_id in by_id else None
        rejections.append({"intent_id": rejection.intent_id, "sleeve": sleeve, "stage": "portfolio_router",
                           "reason": rejection.reason})
    for leg in arb_plan.intents:
        if leg.pair_id in dropped_pairs:
            reason = pre_reasons.get(leg.intent_id) or pair_reasons.get(leg.intent_id) or "pair_leg_rejected"
            stage = "arb_translate" if leg.intent_id in refused_ids else "pair_atomicity"
            rejections.append({"intent_id": leg.intent_id, "sleeve": leg.sleeve, "stage": stage, "reason": reason})
    for pair in sorted(dropped_pairs):
        warnings.append({"code": "arb_pair_dropped", "pair_id": pair})

    return _snapshot(
        now_ms=now_ms, isolation=isolation, arb_plan=arb_plan, plan=plan, venues=venues, budgets=budgets,
        submitted=submitted, sources=sources, rejections=rejections, warnings=warnings,
        telemetry=telemetry_snapshot if telemetry_clean else None, demo_simulation=demo_simulation,
    )


def _arb_summary(arb_plan: ArbPlan) -> dict:
    counts: dict[str, int] = {}
    for item in arb_plan.rejections:
        reason = item.get("reason") if isinstance(item, Mapping) else None
        counts[str(reason)] = counts.get(str(reason), 0) + 1
    families: dict[str, dict] = {}
    for opportunity in arb_plan.opportunities:
        family = families.setdefault(str(opportunity.get("family")), {"planned": 0, "advisory": 0})
        status = opportunity.get("status")
        if status in family:
            family[status] += 1
    return {
        "opportunities": len(arb_plan.opportunities),
        "families": dict(sorted(families.items())),
        "intents": len(arb_plan.intents),
        "pairs": len({leg.pair_id for leg in arb_plan.intents}),
        "total_notional_usd": _d(arb_plan.total_notional_usd),
        "rejection_counts": dict(sorted(counts.items())),
    }


def _snapshot(*, now_ms, isolation, arb_plan, plan, venues, budgets, submitted, sources, rejections, warnings,
              telemetry, demo_simulation) -> dict:
    accepted = plan.accepted_intents
    mids = {(intent.venue, intent.symbol): intent.mid_px for intent in accepted}
    crossed_qty: dict[str, Decimal] = {}
    for fill in plan.internal_fills:
        for intent_id in (fill.buy_intent_id, fill.sell_intent_id):
            crossed_qty[intent_id] = _add(crossed_qty.get(intent_id, _ZERO), fill.qty)

    gross = _sum(_mul(intent.qty, intent.mid_px) for intent in accepted)
    matched = _sum(fill.notional_usd for fill in plan.internal_fills)
    crossed_side = _mul(matched, _TWO)
    external = _sum(_mul(order.qty, mids[(order.venue, order.symbol)]) for order in plan.external_orders)
    if _add(crossed_side, external) != gross:
        raise RuntimeError("multi-exec notional is not conserved")
    savings = _sum(fill.saved_fee_usd for fill in plan.internal_fills)

    sleeve_names = sorted(set(budgets) | {intent.sleeve for intent in submitted if isinstance(intent.sleeve, str)}
                          | {item["sleeve"] for item in rejections if isinstance(item.get("sleeve"), str)})
    sleeves = {}
    for sleeve in sleeve_names:
        mine = [intent for intent in accepted if intent.sleeve == sleeve]
        crossed = _sum(_mul(crossed_qty.get(intent.intent_id, _ZERO), intent.mid_px) for intent in mine)
        routed = _sum(
            _mul(_add(intent.qty, crossed_qty.get(intent.intent_id, _ZERO).copy_negate()), intent.mid_px)
            for intent in mine
        )
        budget = budgets.get(sleeve)
        sleeves[sleeve] = {
            "mode": budget.mode if budget is not None and isinstance(budget.mode, str) else "UNBUDGETED",
            "accepted_count": len(mine),
            "rejected_count": sum(1 for item in rejections if item.get("sleeve") == sleeve),
            "crossed_notional_usd": _d(crossed),
            "external_notional_usd": _d(routed),
            "sources": sorted({sources[intent.intent_id] for intent in submitted
                               if intent.sleeve == sleeve and intent.intent_id in sources}),
        }

    venue_rows = {}
    for name, venue in sorted(venues.items()):
        margin = None
        if _decimal_ok(venue.equity_usd) and _decimal_ok(venue.margin_used_usd) and venue.equity_usd > _ZERO:
            margin = _d(_ratio_pct(venue.margin_used_usd, venue.equity_usd, _MARGIN_QUANTUM))
        venue_rows[name] = {
            "health": venue.health,
            "margin_tier": venue.margin_tier,
            "margin_use_pct": margin,
            "external_order_count": sum(1 for order in plan.external_orders if order.venue == name),
        }

    telemetry_sha12 = arb_plan.snapshot_sha12
    if telemetry_sha12 is None and isinstance(telemetry, Mapping) and isinstance(telemetry.get("snapshot_sha256"), str):
        telemetry_sha12 = telemetry["snapshot_sha256"][:12]

    body = {
        "schema": SCHEMA,
        "now_ms": now_ms,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "three_plane_isolated": True,
        "demo_simulation": demo_simulation,
        "isolation": {
            "apex_account_mode": isolation.apex_account_mode,
            "apex_trading_address": isolation.apex_trading_address.strip(),
            "intafaced_builder_mode": isolation.intafaced_builder_mode,
            "intafaced_builder_address": isolation.intafaced_builder_address.strip() or None,
        },
        "telemetry_sha12": telemetry_sha12,
        "arb_plan_sha12": arb_plan.plan_sha256[:12],
        "portfolio_plan_sha12": plan.plan_sha256[:12],
        "arb_summary": _arb_summary(arb_plan),
        "kpis": {
            "gross_accepted_notional_usd": _d(gross),
            "internal_crossed_notional_usd": _d(crossed_side),
            "internal_matched_notional_usd": _d(matched),
            "external_routed_notional_usd": _d(external),
            "crossing_efficiency_pct": _d(_ratio_pct(crossed_side, gross, _PCT_QUANTUM)),
            "estimated_fee_savings_usd": _d(savings),
            "accepted_intent_count": len(accepted),
            "internal_cross_count": len(plan.internal_fills),
            "external_order_count": len(plan.external_orders),
            "rejected_count": len(rejections),
        },
        "sleeve_summary": sleeves,
        "venue_summary": venue_rows,
        "internal_crosses": [
            {
                "venue": fill.venue, "symbol": fill.symbol, "buy_sleeve": fill.buy_sleeve,
                "sell_sleeve": fill.sell_sleeve, "buy_intent_id": fill.buy_intent_id,
                "sell_intent_id": fill.sell_intent_id, "qty": _d(fill.qty), "exec_px": _d(fill.exec_px),
                "notional_usd": _d(fill.notional_usd), "saved_fee_usd": _d(fill.saved_fee_usd),
            }
            for fill in plan.internal_fills
        ],
        "external_orders": [
            {
                "route_id": order.route_id[:24], "venue": order.venue, "symbol": order.symbol, "side": order.side,
                "qty": _d(order.qty), "limit_px": _d(order.limit_px), "reduce_only": order.reduce_only,
                "notional_usd": _d(_mul(order.qty, mids[(order.venue, order.symbol)])),
                "contributing_sleeves": list(order.contributing_sleeves),
                "source_intent_ids": list(order.source_intent_ids),
            }
            for order in sorted(plan.external_orders, key=lambda o: (o.venue, o.symbol, o.side, o.route_id))
        ],
        "accepted_reductions": sorted(i.intent_id for i in accepted if i.reduce_only),
        "rejections": sorted(
            ({key: item.get(key) for key in ("intent_id", "sleeve", "stage", "reason")} for item in rejections),
            key=lambda item: (item["stage"] or "", item["intent_id"] or "", item["reason"] or ""),
        ),
        "warnings": sorted(warnings, key=_canonical),
    }
    safe = json.loads(_canonical(mask_addresses(body)))
    safe["snapshot_sha256"] = _sha256(safe)
    return safe


def snapshot_body_digest(snapshot: Mapping) -> str:
    """Recompute `snapshot_sha256` over every field except the hash itself."""
    return _sha256({key: value for key, value in snapshot.items() if key != "snapshot_sha256"})


def render_snapshot(snapshot: Mapping) -> str:
    """Canonical JSON text (sorted keys, compact) plus trailing newline for atomic writes."""
    return _canonical(snapshot) + "\n"


def demo_cross_intents(arb_intents: Sequence[SleeveIntent], *, qty_quantum: Decimal = Decimal("0.00000001")):
    """Deterministic paper `prop_mm` + `hedge_fund_core` samples that take the other side of arb legs.

    For the first executable arb pair, leg 0 gets an opposing `prop_mm` quote and
    leg 1 an opposing `hedge_fund_core` rebalance, each for half the leg's qty,
    both at the leg's own mid so they cross internally. Tagged
    `source="paper_simulation"`; never reads or invents a price.
    """
    by_pair: dict[str, list[SleeveIntent]] = {}
    for intent in arb_intents:
        pair = intent.metadata.get("pair_id") if isinstance(intent.metadata, Mapping) else None
        if isinstance(pair, str):
            by_pair.setdefault(pair, []).append(intent)
    for pair in sorted(by_pair):
        legs = sorted(by_pair[pair], key=lambda leg: leg.intent_id)
        if len(legs) != 2:
            continue
        samples = []
        for leg, sleeve in zip(legs, (MM_SLEEVE, CORE_SLEEVE)):
            qty = _DIVIDE.divide(leg.qty, _TWO).quantize(qty_quantum, rounding=ROUND_DOWN, context=_DIVIDE)
            if qty <= _ZERO:
                break
            side = "sell" if leg.side == "buy" else "buy"
            samples.append(SleeveIntent(
                intent_id=f"demo-{sleeve}-{leg.intent_id}", sleeve=sleeve, venue=leg.venue, symbol=leg.symbol,
                side=side, qty=qty, limit_px=leg.mid_px, mid_px=leg.mid_px, reduce_only=False,
                reason="paper_simulation", metadata={"source": "paper_simulation"},
            ))
        else:
            return [s for s in samples if s.sleeve == MM_SLEEVE], [s for s in samples if s.sleeve == CORE_SLEEVE]
    return [], []


__all__ = [
    "CORE_SLEEVE", "LIVE_ORDER_CAPABLE", "MM_SLEEVE", "MultiExecRouterConfig", "PAPER_SHADOW_ONLY", "SCHEMA",
    "SleeveExposure", "demo_cross_intents", "mask_addresses", "parse_oev_blocks", "plan_arb", "render_snapshot",
    "run_multi_exec_cycle", "snapshot_body_digest", "translate_arb_plan",
]

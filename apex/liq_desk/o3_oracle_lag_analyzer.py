"""APEX Liquidation & Oracle Desk — O3 Oracle-Lag Distribution & Net Fill Edge Analyzer (Pure Lane A).

Implements `docs/APEX_MASTER_STRATEGY.md` Section 11 (O3: Oracle-Lag Trading) and
Track F / 14C §D `oracle_lead` (#275):
  - Measures Pyth (confidence-interval + pull/push update latency) and Chainlink
    (deviation threshold e.g. 50 bps + heartbeat interval e.g. 3600s) lag distributions
    per feed and protocol.
  - Computes realistic NO-MID-FILL execution edge against executable CEX bid/ask
    (`cex_bid` when buying from a downward-stale oracle; `cex_ask` when selling into an
    upward-stale oracle), net of protocol fee, CEX hedge taker fee, gas/priority cost,
    adverse-selection markout, and Pyth confidence half-width.
  - Hard Line 1 compliance: APEX ONLY consumes public oracle/protocol quotes; APEX NEVER
    pushes oracle source markets or manipulates spot references (`PROHIBITS_PRICE_PUSHING = True`).
  - Flags per-protocol Terms-of-Service review once per protocol (`tos_review_flag`) per §11 O3, and (W62 A7) makes a
    per-protocol terms record a HARD GATE for any non-shadow use: `use` in PAPER / MICRO_LIVE / LIVE needs a
    `ProtocolTermsRecord` for that protocol (terms URL + sha256 of the terms text read, reviewer, review and expiry dates,
    and an explicit `oracle_latency_execution_permitted=True`); otherwise the decision is `BLOCKED_TOS_RECORD` and nothing
    is actionable. SHADOW scoring is unaffected (it only measures).
  - RECOMMENDED PATH (W62 A7): route this edge through the protocols' official Oracle Extractable Value auctions instead of
    racing the oracle update yourself: RedStone Atom (RedStone-priced protocols), Chainlink SVR (Smart Value Recapture,
    Chainlink-priced lending such as Aave), and API3's OEV Network (API3 dAPI protocols). The auction sells the right to act
    on the next update to the bidder, with the protocol's consent, so the same lag is captured inside the protocol's terms.
    Every scored row carries `oev_route` (the official auction for that protocol, when one is known) and
    `recommended_path`.
  - Integrates O4 manipulation-radar veto: any asset/protocol under active O4 attack is
    immediately vetoed (`VETO_O4_ATTACK`).
  - Zero `apex.live` imports, zero network I/O, zero key/signing imports, zero wall-clock reads,
    exact `decimal.Decimal` arithmetic, canonical `content_sha256` & `snapshot_sha256` sealing,
    and strict `prefix_sha256` causality proof with a deliberately leaky negative control.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
SCHEMA: str = "apex.liq_desk.o3_oracle_lag_analyzer.v1"

VALID_FEED_KINDS: frozenset[str] = frozenset({"PYTH", "CHAINLINK"})
VALID_DATA_VERDICTS: frozenset[str] = frozenset({
    "REAL_DATA_VERIFIED",
    "REAL_DATA_RECORDED_FAILURE",
    "SYNTHETIC_SHADOW_FIXTURE",
    "AWAITING_EXTERNAL_VENUE_DATA",
})

# One-line per-protocol ToS/venue-policy disclosure (Master Strategy §11 O3: flag once, owner decides)
PROTOCOL_TOS_DISCLOSURES: Mapping[str, str] = {
    "gmx_v2": "GMX V2 uses Chainlink Data Streams low-latency pull oracles; verify keeper/front-run terms before micro-live.",
    "avantis": "Avantis prices off Pyth pull feeds; check protocol anti-latency-arb fee tier before micro-live.",
    "aave_v3": "Aave V3 uses Chainlink deviation/heartbeat push feeds; standard permissionless liquidation/repay interface.",
    "morpho": "Morpho Blue markets bind immutable Chainlink/Pyth adapters; verify oracle staleness guard per market.",
    "pendle": "Pendle PT/YT AMM & SY rebase adapters reference Pyth/Chainlink; verify block-update latency before micro-live.",
    "kamino": "Kamino uses Pyth + Switchboard confidence-bounded feeds on Solana; verify confidence rejection width.",
    "hyperliquid_spot_oracle": "Hyperliquid medianized CEX oracle; zero-manipulation consumer only (O4 self-defence active).",
}

VALID_USES: frozenset[str] = frozenset({"SHADOW", "PAPER", "MICRO_LIVE", "LIVE"})
OEV_AUCTIONS: Mapping[str, str] = {
    "REDSTONE_ATOM": "RedStone Atom OEV auction (RedStone-priced protocols)",
    "CHAINLINK_SVR": "Chainlink SVR - Smart Value Recapture (Chainlink-priced lending, e.g. Aave)",
    "API3_OEV": "API3 OEV Network (API3 dAPI protocols)",
}
# Official OEV route per protocol, only where APEX has confirmed one (Aave adopted Chainlink SVR). Every other protocol maps to
# None: check whether its oracle provider runs one of OEV_AUCTIONS for that market before building a racing path. Not guessed.
PROTOCOL_OEV_ROUTES: Mapping[str, str | None] = {
    "aave_v3": "CHAINLINK_SVR",
}
_NO_KNOWN_OEV_ROUTE = ("No confirmed official OEV auction for this protocol: check its oracle provider (RedStone Atom, Chainlink SVR, "
                       "API3 OEV Network) first; any non-SHADOW use needs a terms record")

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_BPS = _D("10000")
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")
_MAX_EPOCH_MS: int = 253_402_300_799_999
_MAX_ABS = _D("1e18")

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

SAMPLE_NOW_MS: int = 1_795_910_400_000  # 2026-11-29T00:00:00Z


class O3OracleLagValidationError(ValueError):
    """Fail-closed validation error for O3 oracle-lag inputs and numerics."""


def _strict_decimal(
    value: Any,
    field: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
    max_val: Decimal | None = None,
) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (Decimal, int, str)):
        raise O3OracleLagValidationError(
            f"{field} must be finite Decimal/int/str (got {type(value).__name__})"
        )
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise O3OracleLagValidationError(f"{field} cannot be blank")
    else:
        raw = value
    try:
        num = Decimal(raw) if not isinstance(raw, Decimal) else raw
    except (InvalidOperation, ValueError) as exc:
        raise O3OracleLagValidationError(f"{field} is not a valid Decimal: {value!r}") from exc
    if not num.is_finite() or abs(num) > _MAX_ABS:
        raise O3OracleLagValidationError(f"{field} must be finite and bounded")
    if not allow_negative and num < _ZERO:
        raise O3OracleLagValidationError(f"{field} cannot be negative: {num}")
    if not allow_zero and num == _ZERO:
        raise O3OracleLagValidationError(f"{field} must be non-zero")
    if max_val is not None and num > max_val:
        raise O3OracleLagValidationError(f"{field} exceeds maximum {max_val}: {num}")
    return _ZERO if num == _ZERO else num


def _strict_int(value: Any, field: str, min_val: int = 0, max_val: int = _MAX_EPOCH_MS) -> int:
    if type(value) is not int:
        raise O3OracleLagValidationError(f"{field} must be exact int (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise O3OracleLagValidationError(f"{field} out of bounds [{min_val}, {max_val}]: {value}")
    return value


def _strict_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise O3OracleLagValidationError(f"{field} must be a non-empty string")
    return value.strip()


def _strict_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise O3OracleLagValidationError(f"{field} must be a bool")
    return value


def _q(val: Decimal, quant: Decimal = _Q4) -> Decimal:
    with localcontext(_CTX):
        out = val.quantize(quant, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _dec_str(val: Decimal, quant: Decimal = _Q4) -> str:
    return format(_q(val, quant), "f")


def _canonicalize(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _dec_str(obj, _Q6)
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        raise O3OracleLagValidationError("raw float forbidden in canonical O3 snapshot")
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(item) for item in obj]
    raise O3OracleLagValidationError(f"unsupported canonical type: {type(obj).__name__}")


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k not in {"snapshot_sha256", "content_sha256"}}
    encoded = json.dumps(
        _canonicalize(body),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OracleLagObservation:
    """Single point-in-time observation comparing CEX bid/ask against a protocol's oracle quote."""

    observation_id: str
    protocol: str
    feed_kind: str  # "PYTH" or "CHAINLINK"
    asset: str
    oracle_price: Decimal
    oracle_publish_ts_ms: int
    cex_bid: Decimal
    cex_ask: Decimal
    cex_ts_ms: int
    deviation_threshold_bps: Decimal = _D("50")  # e.g., 50 bps = 0.50% Chainlink threshold
    heartbeat_s: int = 3600
    pyth_conf_bps: Decimal = _D("0")
    protocol_fee_bps: Decimal = _D("7")
    cex_hedge_taker_bps: Decimal = _D("4.5")
    gas_cost_bps: Decimal = _D("2.0")
    adverse_selection_bps: Decimal = _D("3.0")
    our_reaction_ms: int = 120
    expected_oracle_update_ms: int = 450
    notional_usd: Decimal = _D("25000")
    o4_attack_veto: bool = False


@dataclass(frozen=True)
class O3AnalyzerConfig:
    """Deterministic configuration for O3 oracle-lag analysis."""

    max_cex_quote_age_ms: int = 5_000
    max_oracle_age_ms: int = 86_400_000  # 24h hard sanity bound
    min_net_edge_bps: Decimal = _D("5.0")
    max_pyth_conf_bps: Decimal = _D("30.0")


@dataclass(frozen=True)
class ProtocolTermsRecord:
    """Owner's per-protocol terms review (W62 A7): required for any non-SHADOW use of O3 on that protocol."""

    protocol: str
    terms_url: str
    terms_sha256: str
    reviewed_by: str
    reviewed_date: str
    expiry_date: str
    oracle_latency_execution_permitted: bool


def _iso_day_ms(text: Any, field: str) -> int:
    import datetime as _dt

    if not isinstance(text, str) or len(text) != 10:
        raise O3OracleLagValidationError(f"{field} must be YYYY-MM-DD")
    try:
        day = _dt.date.fromisoformat(text)
    except ValueError as exc:
        raise O3OracleLagValidationError(f"{field} must be YYYY-MM-DD") from exc
    return int(_dt.datetime(day.year, day.month, day.day, tzinfo=_dt.timezone.utc).timestamp() * 1000)


def protocol_terms_gate(
    protocol: str,
    use: str,
    now_ms: int,
    terms_records: Mapping[str, ProtocolTermsRecord | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """{"allowed": bool, "reason": code, "use": use}. SHADOW is always allowed; any other use needs a valid, in-date record whose
    review explicitly permits oracle-latency execution. Fails closed on a malformed record."""
    if use not in VALID_USES:
        raise O3OracleLagValidationError(f"invalid use: {use!r}")
    if use == "SHADOW":
        return {"allowed": True, "reason": "SHADOW_MEASUREMENT_ONLY", "use": use}
    raw = (terms_records or {}).get(protocol)
    if raw is None:
        return {"allowed": False, "reason": "TOS_RECORD_MISSING", "use": use}
    try:
        rec = raw if isinstance(raw, ProtocolTermsRecord) else ProtocolTermsRecord(**dict(raw))
        ok_shape = (
            rec.protocol == protocol
            and isinstance(rec.terms_url, str) and rec.terms_url.startswith("https://")
            and isinstance(rec.terms_sha256, str) and len(rec.terms_sha256) == 64
            and all(ch in "0123456789abcdef" for ch in rec.terms_sha256)
            and isinstance(rec.reviewed_by, str) and rec.reviewed_by.strip() != ""
            and type(rec.oracle_latency_execution_permitted) is bool
        )
        start, end = _iso_day_ms(rec.reviewed_date, "reviewed_date"), _iso_day_ms(rec.expiry_date, "expiry_date")
    except (TypeError, O3OracleLagValidationError):
        return {"allowed": False, "reason": "TOS_RECORD_INVALID", "use": use}
    if not ok_shape:
        return {"allowed": False, "reason": "TOS_RECORD_INVALID", "use": use}
    if now_ms < start:
        return {"allowed": False, "reason": "TOS_RECORD_NOT_YET_VALID", "use": use}
    if now_ms >= end:
        return {"allowed": False, "reason": "TOS_RECORD_EXPIRED", "use": use}
    if rec.oracle_latency_execution_permitted is not True:
        return {"allowed": False, "reason": "TOS_PROHIBITS_LATENCY_EXECUTION", "use": use}
    return {"allowed": True, "reason": "TOS_RECORD_VALID", "use": use, "terms_sha256": rec.terms_sha256}


def _coerce_obs(raw: OracleLagObservation | Mapping[str, Any]) -> OracleLagObservation:
    if isinstance(raw, OracleLagObservation):
        return raw
    if not isinstance(raw, Mapping):
        raise O3OracleLagValidationError("observation must be OracleLagObservation or Mapping")
    return OracleLagObservation(
        observation_id=_strict_str(raw.get("observation_id"), "observation_id"),
        protocol=_strict_str(raw.get("protocol"), "protocol").lower(),
        feed_kind=_strict_str(raw.get("feed_kind"), "feed_kind").upper(),
        asset=_strict_str(raw.get("asset"), "asset").upper(),
        oracle_price=_strict_decimal(raw.get("oracle_price"), "oracle_price", allow_zero=False),
        oracle_publish_ts_ms=_strict_int(raw.get("oracle_publish_ts_ms"), "oracle_publish_ts_ms", min_val=1),
        cex_bid=_strict_decimal(raw.get("cex_bid"), "cex_bid", allow_zero=False),
        cex_ask=_strict_decimal(raw.get("cex_ask"), "cex_ask", allow_zero=False),
        cex_ts_ms=_strict_int(raw.get("cex_ts_ms"), "cex_ts_ms", min_val=1),
        deviation_threshold_bps=_strict_decimal(
            raw.get("deviation_threshold_bps", _D("50")), "deviation_threshold_bps", allow_zero=False, max_val=_D("2000")
        ),
        heartbeat_s=_strict_int(raw.get("heartbeat_s", 3600), "heartbeat_s", min_val=1, max_val=86_400),
        pyth_conf_bps=_strict_decimal(raw.get("pyth_conf_bps", _D("0")), "pyth_conf_bps", max_val=_D("1000")),
        protocol_fee_bps=_strict_decimal(raw.get("protocol_fee_bps", _D("7")), "protocol_fee_bps", max_val=_D("1000")),
        cex_hedge_taker_bps=_strict_decimal(
            raw.get("cex_hedge_taker_bps", _D("4.5")), "cex_hedge_taker_bps", max_val=_D("500")
        ),
        gas_cost_bps=_strict_decimal(raw.get("gas_cost_bps", _D("2.0")), "gas_cost_bps", max_val=_D("500")),
        adverse_selection_bps=_strict_decimal(
            raw.get("adverse_selection_bps", _D("3.0")), "adverse_selection_bps", max_val=_D("500")
        ),
        our_reaction_ms=_strict_int(raw.get("our_reaction_ms", 120), "our_reaction_ms", min_val=1, max_val=600_000),
        expected_oracle_update_ms=_strict_int(
            raw.get("expected_oracle_update_ms", 450), "expected_oracle_update_ms", min_val=1, max_val=600_000
        ),
        notional_usd=_strict_decimal(raw.get("notional_usd", _D("25000")), "notional_usd", allow_zero=False),
        o4_attack_veto=_strict_bool(raw.get("o4_attack_veto", False), "o4_attack_veto"),
    )


# ---------------------------------------------------------------------------
# Pure observation scoring & exact Decimal quantiles
# ---------------------------------------------------------------------------


def _exact_percentile(sorted_vals: Sequence[Decimal], pct: Decimal) -> Decimal:
    """Linear-interpolated exact Decimal percentile in [0, 100]."""
    if not sorted_vals:
        return _ZERO
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    with localcontext(_CTX):
        rank = (pct / _D("100")) * _D(len(sorted_vals) - 1)
        lo = int(rank)
        hi = min(lo + 1, len(sorted_vals) - 1)
        frac = rank - _D(lo)
        return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


def measure_oracle_lag_observation(
    obs: OracleLagObservation | Mapping[str, Any],
    now_ms: int,
    cfg: O3AnalyzerConfig | None = None,
    *,
    use: str = "SHADOW",
    terms_records: Mapping[str, ProtocolTermsRecord | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Score a single Pyth/Chainlink oracle-lag observation with NO-MID-FILL executable edge. Any non-SHADOW `use` must pass
    protocol_terms_gate (W62 A7), else the row is BLOCKED_TOS_RECORD and not actionable."""
    o = _coerce_obs(obs)
    now = _strict_int(now_ms, "now_ms", min_val=1)
    conf = cfg or O3AnalyzerConfig()
    tos_gate = protocol_terms_gate(o.protocol, use, now, terms_records)

    if o.feed_kind not in VALID_FEED_KINDS:
        raise O3OracleLagValidationError(f"unsupported feed_kind: {o.feed_kind!r}")
    if o.cex_bid > o.cex_ask:
        raise O3OracleLagValidationError(f"crossed CEX book rejected: bid {o.cex_bid} > ask {o.cex_ask}")
    if o.oracle_publish_ts_ms > now:
        raise O3OracleLagValidationError(f"future oracle publish_ts rejected: {o.oracle_publish_ts_ms} > {now}")
    if o.cex_ts_ms > now:
        raise O3OracleLagValidationError(f"future CEX ts rejected: {o.cex_ts_ms} > {now}")

    cex_age_ms = now - o.cex_ts_ms
    if cex_age_ms > conf.max_cex_quote_age_ms:
        raise O3OracleLagValidationError(
            f"stale CEX reference quote rejected: age {cex_age_ms}ms > max {conf.max_cex_quote_age_ms}ms"
        )
    lag_ms = now - o.oracle_publish_ts_ms
    if lag_ms > conf.max_oracle_age_ms:
        raise O3OracleLagValidationError(
            f"oracle age exceeds hard sanity cap: {lag_ms}ms > {conf.max_oracle_age_ms}ms"
        )

    with localcontext(_CTX):
        cex_mid = (o.cex_bid + o.cex_ask) / _TWO
        raw_div_bps = ((cex_mid - o.oracle_price) / o.oracle_price) * _BPS
        abs_div_bps = abs(raw_div_bps)
        threshold_triggered = abs_div_bps >= o.deviation_threshold_bps
        heartbeat_due = lag_ms >= (o.heartbeat_s * 1000)

        # Realistic NO-MID-FILL execution:
        #   - If cex_bid > oracle_price: buy from stale protocol at oracle_price, sell/hedge at cex_bid
        #   - If cex_ask < oracle_price: sell to stale protocol at oracle_price, buy/hedge at cex_ask
        #   - If oracle_price lies inside [cex_bid, cex_ask]: zero executable edge!
        if o.cex_bid > o.oracle_price:
            side = "BUY_PROTOCOL_SELL_CEX"
            gross_edge_bps = ((o.cex_bid - o.oracle_price) / o.oracle_price) * _BPS
        elif o.cex_ask < o.oracle_price:
            side = "SELL_PROTOCOL_BUY_CEX"
            gross_edge_bps = ((o.oracle_price - o.cex_ask) / o.oracle_price) * _BPS
        else:
            side = "FLAT"
            gross_edge_bps = _ZERO

        conf_drag_bps = o.pyth_conf_bps if o.feed_kind == "PYTH" else _ZERO
        total_cost_bps = (
            o.protocol_fee_bps
            + o.cex_hedge_taker_bps
            + o.gas_cost_bps
            + o.adverse_selection_bps
            + conf_drag_bps
        )
        net_edge_bps = gross_edge_bps - total_cost_bps if side != "FLAT" else _ZERO
        net_ev_usd = (o.notional_usd * net_edge_bps) / _BPS if side != "FLAT" else _ZERO
        latency_wins = o.our_reaction_ms < o.expected_oracle_update_ms

        if not tos_gate["allowed"]:
            decision = "BLOCKED_TOS_RECORD"
            reason_code = tos_gate["reason"]
            actionable = False
        elif o.o4_attack_veto:
            decision = "VETO_O4_ATTACK"
            reason_code = "O4_MANIPULATION_VETO"
            actionable = False
        elif o.feed_kind == "PYTH" and o.pyth_conf_bps > conf.max_pyth_conf_bps:
            decision = "SKIP"
            reason_code = "PYTH_CONFIDENCE_TOO_WIDE"
            actionable = False
        elif side == "FLAT":
            decision = "SKIP"
            reason_code = "ORACLE_INSIDE_CEX_SPREAD"
            actionable = False
        elif not latency_wins:
            decision = "SKIP"
            reason_code = "REACTION_SLOWER_THAN_ORACLE_UPDATE"
            actionable = False
        elif net_edge_bps < conf.min_net_edge_bps:
            decision = "SKIP"
            reason_code = "NET_EDGE_BELOW_THRESHOLD"
            actionable = False
        else:
            decision = "SHADOW_CAPTURE_ORACLE_LAG"
            reason_code = "POSITIVE_NET_ORACLE_LAG_EDGE"
            actionable = True

        tos_note = PROTOCOL_TOS_DISCLOSURES.get(
            o.protocol,
            "Verify protocol Terms of Service regarding oracle-latency execution before micro-live (owner decides).",
        )

        return {
            "observation_id": o.observation_id,
            "protocol": o.protocol,
            "feed_kind": o.feed_kind,
            "asset": o.asset,
            "oracle_publish_ts_ms": o.oracle_publish_ts_ms,
            "cex_ts_ms": o.cex_ts_ms,
            "lag_ms": lag_ms,
            "cex_age_ms": cex_age_ms,
            "oracle_price": _dec_str(o.oracle_price, _Q6),
            "cex_bid": _dec_str(o.cex_bid, _Q6),
            "cex_ask": _dec_str(o.cex_ask, _Q6),
            "raw_divergence_bps": _dec_str(raw_div_bps, _Q2),
            "abs_divergence_bps": _dec_str(abs_div_bps, _Q2),
            "deviation_threshold_bps": _dec_str(o.deviation_threshold_bps, _Q2),
            "threshold_triggered": threshold_triggered,
            "heartbeat_s": o.heartbeat_s,
            "heartbeat_due": heartbeat_due,
            "pyth_conf_bps": _dec_str(conf_drag_bps, _Q2),
            "side": side,
            "gross_edge_bps": _dec_str(gross_edge_bps, _Q2),
            "total_cost_bps": _dec_str(total_cost_bps, _Q2),
            "net_edge_bps": _dec_str(net_edge_bps, _Q2),
            "notional_usd": _dec_str(o.notional_usd, _Q2),
            "net_ev_usd": _dec_str(net_ev_usd, _Q2),
            "our_reaction_ms": o.our_reaction_ms,
            "expected_oracle_update_ms": o.expected_oracle_update_ms,
            "latency_wins": latency_wins,
            "actionable": actionable,
            "decision": decision,
            "reason_code": reason_code,
            "tos_review_flag": True,
            "tos_disclosure": tos_note,
            "use": use,
            "tos_gate": tos_gate,
            "oev_route": PROTOCOL_OEV_ROUTES.get(o.protocol),
            "recommended_path": (
                OEV_AUCTIONS[PROTOCOL_OEV_ROUTES[o.protocol]]
                if PROTOCOL_OEV_ROUTES.get(o.protocol)
                else _NO_KNOWN_OEV_ROUTE
            ),
        }


def summarize_lag_distribution(scored_observations: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute exact Decimal lag & divergence percentiles per (feed_kind, protocol, asset)."""
    buckets: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in scored_observations:
        key = f"{row['feed_kind']}|{row['protocol']}|{row['asset']}"
        buckets[key].append(row)

    out: dict[str, Any] = {}
    with localcontext(_CTX):
        for key in sorted(buckets):
            rows = buckets[key]
            lags = sorted(_D(r["lag_ms"]) for r in rows)
            divs = sorted(_D(r["abs_divergence_bps"]) for r in rows)
            edges = sorted(_D(r["net_edge_bps"]) for r in rows)
            n = len(rows)
            actionable_rows = [r for r in rows if r["actionable"]]
            mean_edge = sum(edges, _ZERO) / _D(n) if n else _ZERO
            mean_actionable_edge = (
                sum((_D(r["net_edge_bps"]) for r in actionable_rows), _ZERO) / _D(len(actionable_rows))
                if actionable_rows
                else _ZERO
            )
            out[key] = {
                "count": n,
                "actionable_count": len(actionable_rows),
                "actionable_hit_rate": _dec_str(_D(len(actionable_rows)) / _D(n), _Q4) if n else "0.0000",
                "threshold_triggered_count": sum(1 for r in rows if r["threshold_triggered"]),
                "heartbeat_due_count": sum(1 for r in rows if r["heartbeat_due"]),
                "lag_ms_p50": _dec_str(_exact_percentile(lags, _D("50")), _Q2),
                "lag_ms_p75": _dec_str(_exact_percentile(lags, _D("75")), _Q2),
                "lag_ms_p90": _dec_str(_exact_percentile(lags, _D("90")), _Q2),
                "lag_ms_p95": _dec_str(_exact_percentile(lags, _D("95")), _Q2),
                "lag_ms_p99": _dec_str(_exact_percentile(lags, _D("99")), _Q2),
                "abs_div_bps_p50": _dec_str(_exact_percentile(divs, _D("50")), _Q2),
                "abs_div_bps_p95": _dec_str(_exact_percentile(divs, _D("95")), _Q2),
                "mean_net_edge_bps": _dec_str(mean_edge, _Q2),
                "mean_actionable_net_edge_bps": _dec_str(mean_actionable_edge, _Q2),
            }
    return out


def evaluate_o3_oracle_lag_snapshot(
    observations: Sequence[OracleLagObservation | Mapping[str, Any]],
    now_ms: int,
    *,
    cfg: O3AnalyzerConfig | None = None,
    data_verdict: str = "SYNTHETIC_SHADOW_FIXTURE",
    use: str = "SHADOW",
    terms_records: Mapping[str, ProtocolTermsRecord | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate a batch of Pyth/Chainlink observations into a canonically sealed O3 snapshot."""
    now = _strict_int(now_ms, "now_ms", min_val=1)
    if data_verdict not in VALID_DATA_VERDICTS:
        raise O3OracleLagValidationError(f"invalid data_verdict: {data_verdict!r}")
    conf = cfg or O3AnalyzerConfig()

    scored = [measure_oracle_lag_observation(item, now, conf, use=use, terms_records=terms_records) for item in observations]
    scored.sort(key=lambda r: (0 if r["actionable"] else 1, -_D(r["net_edge_bps"]), r["observation_id"]))
    dist = summarize_lag_distribution(scored)

    with localcontext(_CTX):
        actionable_rows = [r for r in scored if r["actionable"]]
        total_ev_usd = sum((_D(r["net_ev_usd"]) for r in actionable_rows), _ZERO)
        avg_net_edge_bps = (
            sum((_D(r["net_edge_bps"]) for r in actionable_rows), _ZERO) / _D(len(actionable_rows))
            if actionable_rows
            else _ZERO
        )

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "data_verdict": data_verdict,
        "now_ms": now,
        "summary": {
            "total_observations": len(scored),
            "actionable_count": len(actionable_rows),
            "feed_groups": len(dist),
            "mean_actionable_net_edge_bps": _dec_str(avg_net_edge_bps, _Q2),
            "total_actionable_net_ev_usd": _dec_str(total_ev_usd, _Q2),
        },
        "lag_distribution_by_feed": dist,
        "observations": scored,
    }
    digest = _sha256_canonical(report)
    report["snapshot_sha256"] = digest
    report["content_sha256"] = digest
    return report


def verify_o3_oracle_lag_snapshot(report: Any) -> bool:
    """Verify O3 snapshot schema, shadow flags, zero-float canonicalization, and SHA-256 digests."""
    if not isinstance(report, Mapping):
        return False
    if report.get("schema") != SCHEMA:
        return False
    if (
        report.get("paper_shadow_only") is not True
        or report.get("live_order_capable") is not False
        or report.get("execution_mode") != EXECUTION_MODE
        or report.get("prohibits_price_pushing") is not True
    ):
        return False
    snap = report.get("snapshot_sha256")
    cont = report.get("content_sha256")
    if not isinstance(snap, str) or len(snap) != 64 or not isinstance(cont, str) or len(cont) != 64:
        return False
    try:
        expected = _sha256_canonical(report)
    except O3OracleLagValidationError:
        return False
    return hmac.compare_digest(snap, expected) and hmac.compare_digest(cont, expected)


# ---------------------------------------------------------------------------
# Offline sample timeline & strict prefix_sha256 causality proof
# ---------------------------------------------------------------------------


def build_offline_o3_sample_timeline(base_ts_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Deterministic multi-step Pyth + Chainlink lag timeline."""
    specs = (
        ("PYTH", "avantis", "ETH", _D("3200.00"), _D("3216.00"), _D("3217.00"), _D("30"), 60, _D("4.0"), 1_800),
        ("CHAINLINK", "aave_v3", "ETH", _D("3200.00"), _D("3224.00"), _D("3225.00"), _D("50"), 3600, _D("0"), 42_000),
        ("PYTH", "kamino", "SOL", _D("195.00"), _D("193.60"), _D("193.80"), _D("35"), 60, _D("5.0"), 2_400),
        ("CHAINLINK", "morpho", "BTC", _D("92000.00"), _D("92650.00"), _D("92680.00"), _D("50"), 3600, _D("0"), 180_000),
        ("PYTH", "pendle", "ETH", _D("3210.00"), _D("3210.20"), _D("3210.80"), _D("30"), 60, _D("3.0"), 900),
        ("CHAINLINK", "gmx_v2", "BTC", _D("92500.00"), _D("91820.00"), _D("91850.00"), _D("50"), 3600, _D("0"), 95_000),
    )
    frames: list[dict[str, Any]] = []
    for idx, (fk, proto, asset, opx, bid, ask, dev, hb, conf_bps, lag) in enumerate(specs):
        ts = base_ts_ms + idx * 60_000
        obs = OracleLagObservation(
            observation_id=f"o3_{fk.lower()}_{proto}_{idx:02d}",
            protocol=proto,
            feed_kind=fk,
            asset=asset,
            oracle_price=opx,
            oracle_publish_ts_ms=ts - lag,
            cex_bid=bid,
            cex_ask=ask,
            cex_ts_ms=ts - 150,
            deviation_threshold_bps=dev,
            heartbeat_s=hb,
            pyth_conf_bps=conf_bps,
        )
        frames.append({"now_ms": ts, "observations": [obs]})
    return frames


def causal_o3_series(
    timeline: Sequence[Mapping[str, Any]],
    cfg: O3AnalyzerConfig | None = None,
) -> list[dict[str, Any]]:
    conf = cfg or O3AnalyzerConfig()
    return [
        evaluate_o3_oracle_lag_snapshot(frame["observations"], frame["now_ms"], cfg=conf)
        for frame in timeline
    ]


def leaky_o3_series(
    timeline: Sequence[Mapping[str, Any]],
    cfg: O3AnalyzerConfig | None = None,
) -> list[dict[str, Any]]:
    """Deliberately leaky negative control: injects future net edge into current frame."""
    base = causal_o3_series(timeline, cfg=cfg)
    out: list[dict[str, Any]] = []
    for i, snap in enumerate(base):
        copy = dict(snap)
        copy["leaked_next_edge_bps"] = (
            base[i + 1]["summary"]["mean_actionable_net_edge_bps"] if i + 1 < len(base) else "0.00"
        )
        out.append(copy)
    return out


def _prefix_sha256_o3(series: Sequence[Mapping[str, Any]], cut_idx: int) -> str:
    sliced = [
        {k: v for k, v in item.items() if k not in {"snapshot_sha256", "content_sha256"}}
        for item in series[: cut_idx + 1]
    ]
    raw = json.dumps(_canonicalize(sliced), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def prove_o3_causality(
    timeline: Sequence[Mapping[str, Any]] | None = None,
    *,
    cut_idx: int | None = None,
    seed: int = 20261202,
    series_fn: Callable[[Sequence[Mapping[str, Any]]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Prove O3 prefix invariance under future shuffling + verify leaky negative control fails."""
    tl = list(build_offline_o3_sample_timeline() if timeline is None else timeline)
    if len(tl) < 4:
        raise O3OracleLagValidationError("timeline requires at least 4 frames for causality proof")
    cut = (len(tl) // 2 - 1) if cut_idx is None else _strict_int(cut_idx, "cut_idx", min_val=0, max_val=len(tl) - 2)
    runner = causal_o3_series if series_fn is None else series_fn

    rng = random.Random(seed)
    mutated = list(tl[: cut + 1])
    suffix = list(tl[cut + 1 :])
    perm = list(range(len(suffix)))
    rng.shuffle(perm)
    if perm == list(range(len(suffix))) and len(perm) > 1:
        perm = list(reversed(perm))

    for k, src_pos in enumerate(perm):
        orig_ts = suffix[k]["now_ms"]
        src_frame = suffix[src_pos]
        new_obs = []
        for raw_o in src_frame["observations"]:
            o = _coerce_obs(raw_o)
            new_obs.append(
                OracleLagObservation(
                    observation_id=f"{o.observation_id}_mut{k}",
                    protocol=o.protocol,
                    feed_kind=o.feed_kind,
                    asset=o.asset,
                    oracle_price=o.oracle_price,
                    oracle_publish_ts_ms=orig_ts - 5_500,
                    cex_bid=o.cex_bid * _D("1.004"),
                    cex_ask=o.cex_ask * _D("1.004"),
                    cex_ts_ms=orig_ts - 100,
                    deviation_threshold_bps=o.deviation_threshold_bps,
                    heartbeat_s=o.heartbeat_s,
                    pyth_conf_bps=o.pyth_conf_bps,
                    protocol_fee_bps=o.protocol_fee_bps,
                    cex_hedge_taker_bps=o.cex_hedge_taker_bps,
                    gas_cost_bps=o.gas_cost_bps,
                    adverse_selection_bps=o.adverse_selection_bps,
                    our_reaction_ms=o.our_reaction_ms,
                    expected_oracle_update_ms=o.expected_oracle_update_ms,
                    notional_usd=o.notional_usd,
                    o4_attack_veto=o.o4_attack_veto,
                )
            )
        mutated.append({"now_ms": orig_ts, "observations": new_obs})

    orig_out = runner(tl)
    mut_out = runner(mutated)
    h_orig_prefix = _prefix_sha256_o3(orig_out, cut)
    h_mut_prefix = _prefix_sha256_o3(mut_out, cut)
    h_orig_full = _prefix_sha256_o3(orig_out, len(tl) - 1)
    h_mut_full = _prefix_sha256_o3(mut_out, len(tl) - 1)

    leaky_orig = leaky_o3_series(tl)
    leaky_mut = leaky_o3_series(mutated)
    leaky_caught = _prefix_sha256_o3(leaky_orig, cut) != _prefix_sha256_o3(leaky_mut, cut)

    prefix_equal = hmac.compare_digest(h_orig_prefix, h_mut_prefix)
    suffix_changed = not hmac.compare_digest(h_orig_full, h_mut_full)
    return {
        "schema": f"{SCHEMA}.causality_proof",
        "cut_idx": cut,
        "frames": len(tl),
        "prefix_sha256_original": h_orig_prefix,
        "prefix_sha256_mutated_future": h_mut_prefix,
        "prefix_equal": prefix_equal,
        "suffix_changed": suffix_changed,
        "leaky_control_caught": leaky_caught,
        "passed": bool(prefix_equal and suffix_changed and leaky_caught),
    }

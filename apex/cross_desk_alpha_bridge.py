"""APEX Wave 40-J (Pure Lane A): Unified Cross-Desk Alpha Fusion & Signal-to-Execution Action Queue.

What this module is
-------------------
One pure, deterministic fusion layer that takes candidates from every desk (Detective File H1-H16, Missed Frontiers F01-F08, atomic
flash-loan patterns FL01-FL05, Shizu-Plus SP01-SP06, the Next-Gen zero-cap infra kit, the 15 cross-desk couplings, R1 financing, the
BOCPD/regime scalar, O1-O4 liquidation/oracle desks) and produces ONE ranked, veto-enforced, Center-Book-netted, financing-optimised
decision plan, split into the owner's three rollout tiers:

  Tier 1  ZERO_COLLATERAL_ATOMIC             $0-collateral flash-loan / backrun / liquidation / PTB routes   (FL01-FL05, H14, O1)
  Tier 2  MARKET_NEUTRAL_CARRY_AND_MM        delta-neutral carry, box financing, kimchi, two-sided MM        (H3, H5-H8, R1-R3, F01, F03, F05)
  Tier 3  DIRECTIONAL_STRUCTURAL_ALPHA       causal high-alpha sleeves                                       (V10, SP02, SP06, H1/H2, H9-H12, ...)

The plan is an ACTION QUEUE OF INTENTS. Nothing here can send an order: ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
zero ``apex.live`` imports, no network, no key or account access, no writes. ``live_actionable_queue`` means "would be actionable if the
owner later connects and arms an account"; every entry still carries ``order_capable: False`` and ``requires_owner_approval: True``.

Pipeline (strictly in this order; a veto is decided before any ranking)
-----------------------------------------------------------------------
  0. validate            fail closed on NaN/Inf/float/bool/oversize/unknown fields; stale (> ``max_age_ms``) is rejected
  1. visibility          only candidates with ``ts_ms <= as_of_ms`` exist; a later candidate cannot change an earlier decision
  2. global vetoes       Drift hard-block | O4 manipulation chase | O2 cascade-fade (C11) | H1 wash / H2 bundler / meme-shield /
                         C08 blacklist / C14 collapse (no new LONG) | global posture (new-risk entries blocked) | R1/C09 stress borrow gate
  3. R1 financing overlay (cheapest verified USD borrow replaces the sleeve's own financing APR) then a strictly-positive net-edge gate
  4. routing             offline_sample / unverified provenance / MT5 demo-only / failed research verdict -> ``shadow_model_queue``
  5. sizing              documented coupling boosts (>1 only), C10 box-stress cut, BOCPD/regime cut on directional sleeves only
  6. Center Book netting opposite LONG/SHORT on the same underlying cross internally: eliminated gross, avoided taker+slippage, residual
  7. rank                per tier by contribution USD, then global order Tier 1 -> 2 -> 3

Honesty rules enforced in code
------------------------------
* Live measurements, desk snapshots, research verdicts and simulated fixtures are kept apart. A simulated fixture NEVER reaches the live
  queue. A research verdict (backtest) is a gate on its own engine's candidates, never a source of candidates. An unverified seal means the
  file is not used at all.
* Vetoes and cuts apply whatever their origin (a risk reduction is never withheld); boosts only apply from live/local evidence.
* Netting never rescues a rejected candidate and never counts edge on the crossed (flat) portion: crossed notional earns only the avoided
  execution cost, the residual earns the edge.
* Every number on the wire is an exact ``Decimal`` string; a float anywhere in a snapshot raises. Output carries relative logical names only.
* ``edition_scope = "prime_and_intafaced_only"``: the commercial APEX TERMINAL edition must never render the internal alpha queue.

Wave 45-A live ingestion
------------------------
``LIVE_SOURCES`` (apart from the 14 pinned ``SOURCES``) classifies the other recorded snapshots by where their data really came from
(``_classify_origin``: the intel summary's fixture list, a declared offline origin, the venue-measurements recorder provenance, a recorder
snapshot's own sealed ``live_public`` declaration, else ``local_verified`` for a sealed local snapshot) and lets only measured fields
create candidates: the cross-venue mark basis and funding spreads of ``telemetry_spine.json`` that clear the round-trip cost. Everything
else (OEV oracle quorum, weather markets, G1-G3 ground truth, the Kalman stat-arb study, the Wave 42-B recorders) is context: counts and
status, never a candidate. Nothing here relaxes a veto: a live-origin candidate still waits behind ``GLOBAL_POSTURE_NEW_RISK_BLOCKED``
and ``R1_STRESS_NO_NEW_BORROWING``, and ``live_ingestion`` in the snapshot says which one holds each of them. The Center Book only ever
crosses opposite LONG and SHORT live-origin theses; delta-neutral candidates are not netted.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass, fields
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Constitutional safety and schema
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.cross_desk_alpha_bridge.v1"
WAVE: str = "40-J"
EDITION_SCOPE: str = "prime_and_intafaced_only"

D = Decimal
_Z, _ONE, _BP, _HUNDRED = D(0), D(1), D(10000), D(100)
# prec 60 holds an exact product of three inputs (each capped at 20 significant digits); every entry point runs under it
_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN)
_Q6 = D("0.000001")
_MAX_ABS = D("1000000000000")  # 1e12: sanity bound on every numeric input
_MAX_DIGITS = 20               # significant digits accepted on any decimal input
_MAX_UNIT_DIGITS = 40          # raw token units (wei-scale integers) are integer strings of at most 40 digits
_MAX_FILE_BYTES = 16 * 1024 * 1024
_MS_MAX = 4_102_444_800_000  # 2100-01-01 UTC; epoch-ms sanity bound

DIRECTIONS: Tuple[str, ...] = ("LONG", "SHORT", "NEUTRAL_ARB", "ATOMIC_FLASH")
DATA_ORIGINS: Tuple[str, ...] = ("live_public", "local_verified", "offline_sample")
LIVE_ELIGIBLE_ORIGINS = frozenset({"live_public", "local_verified"})

TIER_1 = "TIER_1_ZERO_COLLATERAL_ATOMIC"
TIER_2 = "TIER_2_MARKET_NEUTRAL_CARRY_AND_MM"
TIER_3 = "TIER_3_DIRECTIONAL_STRUCTURAL_ALPHA"
TIER_ORDER: Tuple[str, ...] = (TIER_1, TIER_2, TIER_3)
TIER_NUMBER: Dict[str, int] = {TIER_1: 1, TIER_2: 2, TIER_3: 3}

# Owner rollout order (docs/APEX_MASTER_STRATEGY.md section 14C). Engine ids are matched on their leading token.
ENGINE_TIERS: Dict[str, str] = {
    **{k: TIER_1 for k in ("FL01", "FL02", "FL03", "FL04", "FL05", "H14", "O1")},
    **{k: TIER_2 for k in ("H3", "H5", "H6", "H7", "H8", "R1", "R2", "R3", "F01", "F03", "F05")},
    **{k: TIER_3 for k in ("V10", "SP02", "SP06", "H1", "H2", "H9", "H10", "H11", "H12",
                           "BUY_THE_BREAKERS", "O2", "ROC_RESET")},
}
_DIRECTION_FALLBACK_TIER: Dict[str, str] = {"ATOMIC_FLASH": TIER_1, "NEUTRAL_ARB": TIER_2, "LONG": TIER_3, "SHORT": TIER_3}

# Hard Line 5 / venue guards. Disk guard tables may only ADD to these, never remove.
HARD_BLOCKED_VENUES: frozenset = frozenset({"drift"})
DEMO_ONLY_VENUES: frozenset = frozenset({"icmarkets_mt5"})

# Reason codes
R_STALE = "STALE_INPUT"
R_DUP = "DUPLICATE_CANDIDATE_ID"
R_DRIFT = "DRIFT_HARD_BLOCK"
R_TIER_DIR = "TIER_DIRECTION_MISMATCH"
R_T1_COLLATERAL = "T1_NONZERO_COLLATERAL"
R_POSTURE = "GLOBAL_POSTURE_NEW_RISK_BLOCKED"
R_O4_CHASE = "O4_MANIPULATION_CHASE"
R_O4_DEFENCE = "O4_SELF_DEFENCE_BLOCK_NEW_ENTRIES"
R_O4_UNKNOWN = "O4_ACTIVE_DIRECTION_UNKNOWN"
R_O2 = "O2_CASCADE_FADE_VETO_C11"
R_H1 = "H1_WASH_VOLUME_LONG_VETO"
R_H2 = "H2_BUNDLER_OVERHANG_LONG_VETO"
R_SHIELD = "H1H2_MEME_SHIELD_DENY"
R_C08 = "C08_FACTORY_BLACKLIST_NEVER_BUY"
R_C14 = "C14_MEME_COLLAPSE_NO_NEW_LONG"
R_C04 = "C04_TWAP_FADE_VETO"
R_R1_STRESS = "R1_STRESS_NO_NEW_BORROWING"
R_C09 = "C09_CARRY_SPREAD_BELOW_MIN"
R_EDGE = "NET_EDGE_NOT_POSITIVE"
S_FIXTURE = "QUARANTINE_OFFLINE_SAMPLE"
S_UNVERIFIED = "PROVENANCE_UNVERIFIED"
S_MT5 = "MT5_DEMO_ONLY"
S_RESEARCH = "RESEARCH_VERDICT_NOT_PASSED"

VETO_PIPELINE: Tuple[Dict[str, Any], ...] = (
    {"order": 1, "id": "DRIFT", "kind": "reject", "codes": [R_DRIFT], "rule": "any candidate naming drift is rejected (Hard Line 5)"},
    {"order": 2, "id": "O4", "kind": "reject", "codes": [R_O4_CHASE, R_O4_DEFENCE, R_O4_UNKNOWN],
     "rule": "no chasing an artificial oracle-push spike; no new size in a market under attack"},
    {"order": 3, "id": "O2_C11", "kind": "reject", "codes": [R_O2], "rule": "no counter-trend fade into an active liquidation magnet"},
    {"order": 4, "id": "H1_H2", "kind": "reject", "codes": [R_H1, R_H2, R_SHIELD, R_C08, R_C14],
     "rule": "no new LONG on wash-volume, >25% bundled-cluster, shield-denied, blacklisted or collapsing tokens"},
    {"order": 5, "id": "POSTURE", "kind": "reject", "codes": [R_POSTURE], "rule": "global new-risk-entries block stops every capital-using candidate"},
    {"order": 6, "id": "R1_C09_C04", "kind": "reject", "codes": [R_R1_STRESS, R_C09, R_C04],
     "rule": "no financed sleeve when new borrowing is blocked or the carry spread is below the C09 floor; no fade into a working TWAP"},
    {"order": 7, "id": "QUARANTINE", "kind": "route_shadow", "codes": [S_FIXTURE, S_UNVERIFIED, S_MT5, S_RESEARCH],
     "rule": "fixtures, unverified provenance, MT5 demo-only and failed research verdicts go to the shadow queue only"},
)

_ASSUMPTIONS = {
    "crossing_cost": "Hyperliquid base-tier taker 4.5 bp + 2 bp top-ten slippage per side (docs/GROUND_TRUTH.md section 1.1); a model "
                     "assumption, not a measurement",
    "carry_horizon": "annualised spreads are converted to bp over carry_horizon_days; costs are 4 legs x (taker + slippage)",
    "reference_notional": "loader candidates share one reference notional so ranks compare edges on the same basis; it is not a size",
    "confidence": "loader candidates use a flat prior unless the source supplies one; it is a ranking prior, not a win probability",
}


class BridgeInputError(ValueError):
    """Raised when an input is non-finite, out of range, stale or of the wrong type (fail closed)."""

    def __init__(self, message: str, field: str = "input") -> None:
        super().__init__(message)
        self.field = field


# ---------------------------------------------------------------------------
# Exact decimal helpers, canonical JSON, SHA-256 sealing
# ---------------------------------------------------------------------------
def _d(value: Any, name: str = "value") -> Decimal:
    """Strict finite Decimal. bool, None, float, NaN, Inf and non-numeric text are refused."""
    if isinstance(value, bool) or value is None or isinstance(value, float):
        raise BridgeInputError(f"{name}: bool/None/float is not an exact decimal input", name)
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, (int, str)):
        try:
            out = Decimal(str(value).strip())
        except Exception as exc:  # noqa: BLE001 - any parse failure is a refusal
            raise BridgeInputError(f"{name}: not a decimal", name) from exc
    else:
        raise BridgeInputError(f"{name}: unsupported numeric type", name)
    if not out.is_finite():
        raise BridgeInputError(f"{name}: non-finite", name)
    if abs(out) > _MAX_ABS:
        raise BridgeInputError(f"{name}: magnitude out of range", name)
    if len(out.as_tuple().digits) > _MAX_DIGITS:
        raise BridgeInputError(f"{name}: more than {_MAX_DIGITS} significant digits", name)
    return out


def _units(value: Any, name: str = "units") -> Decimal:
    """Raw token units: an integer string (or int), no sign tricks, at most 40 digits. Only ever used inside ratios."""
    text = str(value).strip() if isinstance(value, (int, str)) and not isinstance(value, bool) else ""
    if not text.isdigit() or len(text) > _MAX_UNIT_DIGITS:
        raise BridgeInputError(f"{name}: not a bounded non-negative integer", name)
    return Decimal(text)


def _exact(fn):
    """Run ``fn`` under the module's 60-digit decimal context so no intermediate result is rounded at the 28-digit default."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with localcontext(_CTX):
            return fn(*args, **kwargs)
    return wrapper


def _nonneg(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if out < _Z:
        raise BridgeInputError(f"{name}: must be >= 0", name)
    return out


def _pos(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if out <= _Z:
        raise BridgeInputError(f"{name}: must be > 0", name)
    return out


def _unit(value: Any, name: str) -> Decimal:
    out = _d(value, name)
    if not _Z <= out <= _ONE:
        raise BridgeInputError(f"{name}: must be within [0, 1]", name)
    return out


def _ms(value: Any, name: str) -> int:
    if type(value) is not int or not 0 <= value <= _MS_MAX:
        raise BridgeInputError(f"{name}: must be an int epoch-ms in range", name)
    return value


def _flag(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise BridgeInputError(f"{name}: must be a boolean", name)
    return value


def _dec_str(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("non-finite Decimal on the wire")
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _w(value: Decimal) -> Decimal:
    """Quantise a computed Decimal for the wire (6 places, half-even)."""
    with localcontext(_CTX):
        return value.quantize(_Q6)


def _to_json_clean(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return _dec_str(obj)
    if isinstance(obj, float):
        raise TypeError("floats are research-only; wire values must be Decimal")
    if isinstance(obj, Mapping):
        return {str(k): _to_json_clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_clean(v) for v in obj]
    raise TypeError(f"unsupported type for canonical JSON: {type(obj).__name__}")


def canonical_json(obj: Any) -> str:
    """Deterministic strict ASCII JSON (sorted keys, compact, no NaN, no floats)."""
    return json.dumps(_to_json_clean(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def compute_snapshot_sha256(snapshot: Mapping[str, Any]) -> str:
    return _sha({k: v for k, v in snapshot.items() if k != "snapshot_sha256"})


# ---------------------------------------------------------------------------
# Viewer safety (relative logical names only, no URLs / addresses / secrets / host paths)
# ---------------------------------------------------------------------------
_URL_RE = re.compile(r"""(?:https?|wss?|ftp)://[^\s<>"'`\\)\]}]+""", re.IGNORECASE)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{40,64}\b")
_PEM_RE = re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(r"(?:\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)")
_WIN_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])[A-Za-z]:(?:\\\\|\\|/)[^\s"'<>|]+""")
_UNC_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])\\\\[A-Za-z0-9._-]+\\[^\s"'<>|]+""")
_UNIX_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_/])/(?:Users|home|root|var|tmp|etc|opt|srv|mnt)/[^\s"'<>|]+""")
_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:/@+\- ]{1,64}$")


def _assert_viewer_safe(payload: Any) -> None:
    """Fail closed if a URL, 0x address, credential or OS host path survived into a snapshot."""
    raw = canonical_json(payload)
    if _URL_RE.search(raw):
        raise ValueError("viewer safety violation: external URL in snapshot")
    if _HEX_ADDR_RE.search(raw):
        raise ValueError("viewer safety violation: 0x address or key-like value in snapshot")
    if _PEM_RE.search(raw) or _API_TOKEN_RE.search(raw) or _BEARER_RE.search(raw):
        raise ValueError("viewer safety violation: credential pattern in snapshot")
    if _WIN_PATH_RE.search(raw) or _UNC_PATH_RE.search(raw) or _UNIX_PATH_RE.search(raw):
        raise ValueError("viewer safety violation: OS host path in snapshot")


def _label(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _LABEL_RE.match(value.strip()):
        raise BridgeInputError(f"{name}: must be a 1-64 char logical label", name)
    text = value.strip()
    if "//" in text or _HEX_ADDR_RE.search(text):
        raise BridgeInputError(f"{name}: URL or 0x address is not a logical label", name)
    return text


# ---------------------------------------------------------------------------
# Symbols and engines
# ---------------------------------------------------------------------------
_SUFFIX_RE = re.compile(r"(?:[-_](?:PERP|USDT|USDC|USD))$")
_ENGINE_ID_RE = re.compile(r"^[A-Z]{1,2}\d{1,2}")


def underlying_of(symbol: str) -> str:
    """Underlying key: ``xyz:NVDA`` -> NVDA, ``BTC-PERP`` -> BTC, ``BTC/USDC:USDC`` -> BTC, ``ETHUSDT`` -> ETH."""
    s = str(symbol).strip().upper()
    if "/" in s:
        s = s.split("/")[0]
    if ":" in s:
        s = s.split(":")[-1]
    s = _SUFFIX_RE.sub("", s)
    for quote in ("USDT", "USDC"):
        if s.endswith(quote) and len(s) > len(quote) + 1:
            s = s[: -len(quote)]
            break
    return s


def engine_key(source_engine: str) -> str:
    """``FL01_MULTI_DEX_ATOMIC_ARB`` -> FL01, ``H10`` -> H10, ``buy_the_breakers`` -> BUY_THE_BREAKERS."""
    s = str(source_engine).strip().upper()
    m = _ENGINE_ID_RE.match(s)
    return m.group(0) if m else s


def _venue_key(venue: str) -> str:
    return re.sub(r"[\s\-]+", "_", str(venue).strip().lower())


def _is_demo_only(venue: str, extra: Iterable[str] = ()) -> bool:
    v = _venue_key(venue)
    return v in DEMO_ONLY_VENUES or v in set(extra) or "mt5" in v or v.startswith("icmarkets")


def _names_drift(*parts: Any) -> bool:
    return any("drift" in str(p).lower() for p in parts if p is not None)


# ---------------------------------------------------------------------------
# Candidate schema
# ---------------------------------------------------------------------------
_REQUIRED_CANDIDATE_KEYS = frozenset({
    "symbol", "venue", "desk_id", "source_engine", "direction", "raw_edge_bp", "est_cost_bp", "confidence_0_1",
    "capital_required_usd", "data_origin", "provenance_verified", "ts_ms"})
_OPTIONAL_CANDIDATE_KEYS = frozenset({
    "candidate_id", "net_edge_bp", "notional_usd", "financed", "financing_apr_pct", "horizon_days", "is_fade", "route",
    "confidence_source", "notional_basis"})
_CONFIDENCE_SOURCES = frozenset({"INJECTED", "ENGINE", "DEFAULT_PRIOR"})
_NOTIONAL_BASES = frozenset({"INJECTED", "MEASURED", "REFERENCE"})


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    symbol: str
    underlying: str
    venue: str
    desk_id: str
    source_engine: str
    engine_key: str
    direction: str
    raw_edge_bp: Decimal
    est_cost_bp: Decimal
    net_edge_bp: Decimal
    confidence_0_1: Decimal
    capital_required_usd: Decimal
    notional_usd: Decimal
    data_origin: str
    provenance_verified: bool
    ts_ms: int
    financed: bool = False
    financing_apr_pct: Optional[Decimal] = None
    horizon_days: Decimal = _ONE
    is_fade: bool = False
    route: Tuple[str, ...] = ()
    confidence_source: str = "INJECTED"
    notional_basis: str = "INJECTED"


@_exact
def normalize_candidate(raw: Any) -> Candidate:
    """Validate one raw candidate mapping into a :class:`Candidate`. Raises :class:`BridgeInputError` (fail closed)."""
    if isinstance(raw, Candidate):
        return raw
    if not isinstance(raw, Mapping):
        raise BridgeInputError("candidate must be a mapping", "candidate")
    keys = set(raw)
    unknown = sorted(str(k) for k in keys - _REQUIRED_CANDIDATE_KEYS - _OPTIONAL_CANDIDATE_KEYS)
    if unknown:
        raise BridgeInputError(f"unknown candidate field {unknown[0]}", "unknown_field")
    missing = sorted(_REQUIRED_CANDIDATE_KEYS - keys)
    if missing:
        raise BridgeInputError(f"missing candidate field {missing[0]}", missing[0])
    symbol, venue = _label(raw["symbol"], "symbol"), _venue_key(_label(raw["venue"], "venue"))
    desk_id, source_engine = _label(raw["desk_id"], "desk_id"), _label(raw["source_engine"], "source_engine")
    direction = raw["direction"]
    if direction not in DIRECTIONS:
        raise BridgeInputError("direction must be LONG, SHORT, NEUTRAL_ARB or ATOMIC_FLASH", "direction")
    origin = raw["data_origin"]
    if origin not in DATA_ORIGINS:
        raise BridgeInputError("data_origin must be live_public, local_verified or offline_sample", "data_origin")
    raw_edge = _d(raw["raw_edge_bp"], "raw_edge_bp")
    cost = _nonneg(raw["est_cost_bp"], "est_cost_bp")
    net = raw_edge - cost
    if raw.get("net_edge_bp") is not None and _d(raw["net_edge_bp"], "net_edge_bp") != net:
        raise BridgeInputError("net_edge_bp must equal raw_edge_bp - est_cost_bp exactly", "net_edge_bp")
    capital = _nonneg(raw["capital_required_usd"], "capital_required_usd")
    notional = _nonneg(raw["notional_usd"], "notional_usd") if raw.get("notional_usd") is not None else capital
    if direction == "ATOMIC_FLASH" and notional <= _Z:
        raise BridgeInputError("an atomic candidate needs a positive notional_usd (principal)", "notional_usd")
    ts = _ms(raw["ts_ms"], "ts_ms")
    financing = _nonneg(raw["financing_apr_pct"], "financing_apr_pct") if raw.get("financing_apr_pct") is not None else None
    route = raw.get("route", ())
    if not isinstance(route, (list, tuple)) or len(route) > 32:
        raise BridgeInputError("route must be a short list of labels", "route")
    route = tuple(_label(r, "route") for r in route)
    conf_src = raw.get("confidence_source", "INJECTED")
    basis = raw.get("notional_basis", "INJECTED")
    if conf_src not in _CONFIDENCE_SOURCES or basis not in _NOTIONAL_BASES:
        raise BridgeInputError("invalid confidence_source or notional_basis", "provenance_label")
    cid_raw = raw.get("candidate_id")
    cid = _label(cid_raw, "candidate_id") if cid_raw is not None else _sha(
        [desk_id, source_engine, symbol, venue, direction, ts])[:16]
    return Candidate(
        candidate_id=cid, symbol=symbol, underlying=underlying_of(symbol), venue=venue, desk_id=desk_id,
        source_engine=source_engine, engine_key=engine_key(source_engine), direction=direction, raw_edge_bp=raw_edge,
        est_cost_bp=cost, net_edge_bp=net, confidence_0_1=_unit(raw["confidence_0_1"], "confidence_0_1"),
        capital_required_usd=capital, notional_usd=notional, data_origin=origin,
        provenance_verified=_flag(raw["provenance_verified"], "provenance_verified"), ts_ms=ts,
        financed=_flag(raw.get("financed", False), "financed"), financing_apr_pct=financing,
        horizon_days=_pos(raw.get("horizon_days", 1), "horizon_days"), is_fade=_flag(raw.get("is_fade", False), "is_fade"),
        route=route, confidence_source=conf_src, notional_basis=basis)


def tier_of(c: Candidate) -> str:
    return ENGINE_TIERS.get(c.engine_key) or _DIRECTION_FALLBACK_TIER[c.direction]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BridgeConfig:
    max_age_ms: int = 3_600_000
    min_net_edge_bp: Decimal = _Z
    h1_wash_veto_score: Decimal = D(60)       # Wave 40-A H1: meme_shield_veto at wash score >= 60
    h2_bundler_veto_pct: Decimal = D(25)      # veto when the bundled cluster is strictly above 25% of supply
    c09_min_spread_pct: Decimal = D(2)        # C09: carry minus box financing below 2% is cut
    max_size_multiplier: Decimal = D(2)
    regime_floor_multiplier: Decimal = D("0.15")  # BOCPD recommended_size_multiplier floor (bocpd_conformal_engine)
    crossing_taker_bp_per_side: Decimal = D("4.5")
    crossing_slippage_bp_per_side: Decimal = D(2)
    reference_notional_usd: Decimal = D(100000)
    carry_horizon_days: Decimal = D(30)
    carry_round_trip_cost_bp: Decimal = D(26)  # 4 legs x (4.5 taker + 2 slippage)
    default_prior_confidence: Decimal = D("0.5")

    @staticmethod
    def from_mapping(raw: Optional[Mapping[str, Any]] = None) -> "BridgeConfig":
        raw = dict(raw or {})
        allowed = {f.name for f in fields(BridgeConfig)}
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise BridgeInputError(f"unknown config field {unknown[0]}", unknown[0])
        kwargs: Dict[str, Any] = {}
        for f in fields(BridgeConfig):
            if f.name in raw:
                kwargs[f.name] = _ms(raw[f.name], f.name) if f.name == "max_age_ms" else _nonneg(raw[f.name], f.name)
        out = BridgeConfig(**kwargs)
        if out.max_age_ms <= 0 or out.max_size_multiplier <= _Z or not _Z < out.regime_floor_multiplier <= _ONE \
                or out.reference_notional_usd <= _Z or out.carry_horizon_days <= _Z or out.default_prior_confidence > _ONE:
            raise BridgeInputError("config value out of range", "config")
        return out

    def to_wire(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


# ---------------------------------------------------------------------------
# Context (vetoes, multipliers, financing) - the non-candidate inputs of a fusion
# ---------------------------------------------------------------------------
def _cfg(config: Any) -> BridgeConfig:
    return config if isinstance(config, BridgeConfig) else BridgeConfig.from_mapping(config)


def empty_context() -> Dict[str, Any]:
    return {
        "o4": {}, "o2": {}, "h1_wash": {}, "h2_bundler": {}, "meme_shield_deny": [], "blacklist": [], "c14_exit": [],
        "fade_veto": {}, "couplings": [], "box_stress_multiplier": _ONE,
        "regime": {"size_multiplier": _ONE, "source": "NONE", "state": "UNKNOWN"},
        "rates": {"cheapest_borrow_apr_pct": None, "allow_new_borrowing": True, "carry_spread_pct": None, "regime": "UNKNOWN"},
        "posture": {"new_risk_entries_blocked": False, "defcon": None},
        "venue_guards": {"hard_blocked": [], "demo_only": []},
        "research_verdicts": {},
    }


def _side(value: Any, name: str) -> Optional[str]:
    if value is None:
        return None
    if value not in ("LONG", "SHORT"):
        raise BridgeInputError(f"{name}: must be LONG, SHORT or null", name)
    return value


def _opposite(side: str) -> str:
    return "SHORT" if side == "LONG" else "LONG"


def _sym_list(values: Any, name: str) -> List[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise BridgeInputError(f"{name}: must be a list of symbols", name)
    return sorted({underlying_of(_label(v, name)) for v in values})


@_exact
def normalize_context(raw: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Validate an injected / loaded context into canonical form. Unknown keys fail closed."""
    ctx = empty_context()
    if raw is None:
        return ctx
    if not isinstance(raw, Mapping):
        raise BridgeInputError("context must be a mapping", "context")
    unknown = sorted(set(raw) - set(ctx))
    if unknown:
        raise BridgeInputError(f"unknown context field {unknown[0]}", unknown[0])
    for sym, row in dict(raw.get("o4") or {}).items():
        if not isinstance(row, Mapping):
            raise BridgeInputError("o4 entries must be mappings", "o4")
        ctx["o4"][underlying_of(_label(sym, "o4"))] = {
            "active": _flag(row.get("active", False), "o4.active"),
            "push_direction": _side(row.get("push_direction"), "o4.push_direction"),
            "block_new_entries": _flag(row.get("block_new_entries", False), "o4.block_new_entries")}
    for sym, row in dict(raw.get("o2") or {}).items():
        if not isinstance(row, Mapping):
            raise BridgeInputError("o2 entries must be mappings", "o2")
        sides = set()
        if _side(row.get("blocked_fade_side"), "o2.blocked_fade_side"):
            sides.add(row["blocked_fade_side"])
        for side in row.get("blocked_fade_sides") or ():
            sides.add(_side(side, "o2.blocked_fade_sides"))
        cascade = _side(row.get("cascade_direction"), "o2.cascade_direction")
        if cascade:
            sides.add(_opposite(cascade))
        ctx["o2"][underlying_of(_label(sym, "o2"))] = {
            "active": _flag(row.get("active", False), "o2.active"), "blocked_fade_sides": sorted(s for s in sides if s),
            "block_all_fades": _flag(row.get("block_all_fades", not sides), "o2.block_all_fades")}
    for key, rng in (("h1_wash", D(100)), ("h2_bundler", D(100))):
        for sym, val in dict(raw.get(key) or {}).items():
            number = _d(val, key)
            if not _Z <= number <= rng:
                raise BridgeInputError(f"{key}: must be within [0, 100]", key)
            ctx[key][underlying_of(_label(sym, key))] = number
    for key in ("meme_shield_deny", "blacklist", "c14_exit"):
        ctx[key] = _sym_list(raw.get(key), key)
    for sym, code in dict(raw.get("fade_veto") or {}).items():
        ctx["fade_veto"][underlying_of(_label(sym, "fade_veto"))] = _label(code, "fade_veto")
    for row in raw.get("couplings") or ():
        if not isinstance(row, Mapping):
            raise BridgeInputError("coupling entries must be mappings", "couplings")
        if row.get("direction") not in ("LONG", "SHORT"):
            raise BridgeInputError("coupling boost direction must be LONG or SHORT", "couplings")
        if row.get("input_origin") not in DATA_ORIGINS:
            raise BridgeInputError("coupling input_origin must be a known data origin", "couplings")
        ctx["couplings"].append({
            "coupling_id": _label(row.get("coupling_id"), "coupling_id"), "symbol": underlying_of(_label(row.get("symbol"), "symbol")),
            "direction": row["direction"], "size_multiplier": _nonneg(row.get("size_multiplier"), "size_multiplier"),
            "input_origin": row["input_origin"]})
    ctx["couplings"].sort(key=lambda r: (r["coupling_id"], r["symbol"], r["direction"]))
    if raw.get("box_stress_multiplier") is not None:
        ctx["box_stress_multiplier"] = _unit(raw["box_stress_multiplier"], "box_stress_multiplier")
    reg = raw.get("regime")
    if reg is not None:
        ctx["regime"] = {"size_multiplier": _unit(reg.get("size_multiplier"), "regime.size_multiplier"),
                         "source": _label(reg.get("source", "INJECTED"), "regime.source"),
                         "state": _label(reg.get("state", "UNKNOWN"), "regime.state")}
    rates = raw.get("rates")
    if rates is not None:
        ctx["rates"] = {
            "cheapest_borrow_apr_pct": None if rates.get("cheapest_borrow_apr_pct") is None else _nonneg(rates["cheapest_borrow_apr_pct"], "rates.cheapest"),
            "allow_new_borrowing": _flag(rates.get("allow_new_borrowing", True), "rates.allow_new_borrowing"),
            "carry_spread_pct": None if rates.get("carry_spread_pct") is None else _d(rates["carry_spread_pct"], "rates.carry_spread_pct"),
            "regime": _label(rates.get("regime", "UNKNOWN"), "rates.regime")}
    post = raw.get("posture")
    if post is not None:
        ctx["posture"] = {"new_risk_entries_blocked": _flag(post.get("new_risk_entries_blocked", False), "posture.blocked"),
                          "defcon": None if post.get("defcon") is None else _label(post["defcon"], "posture.defcon")}
    guards = raw.get("venue_guards")
    if guards is not None:
        ctx["venue_guards"] = {
            "hard_blocked": sorted({_venue_key(_label(v, "hard_blocked")) for v in guards.get("hard_blocked") or ()}),
            "demo_only": sorted({_venue_key(_label(v, "demo_only")) for v in guards.get("demo_only") or ()})}
    for engine, row in dict(raw.get("research_verdicts") or {}).items():
        ctx["research_verdicts"][engine_key(_label(engine, "research_verdicts"))] = {
            "status": _label(row.get("status"), "research_verdicts.status"), "passes": _flag(row.get("passes"), "research_verdicts.passes")}
    return ctx


@_exact
def merge_contexts(base: Mapping[str, Any], extra: Mapping[str, Any]) -> Dict[str, Any]:
    """Conservative merge: risk reductions only ever tighten (union of vetoes, max scores, min multipliers, AND of borrowing)."""
    a, b = normalize_context(base), normalize_context(extra)
    out = empty_context()
    for key in ("o4", "o2"):
        for sym in sorted(set(a[key]) | set(b[key])):
            rows = [r for r in (a[key].get(sym), b[key].get(sym)) if r is not None]
            if key == "o4":
                pushes = {r["push_direction"] for r in rows if r["push_direction"]}
                # two conflicting pushes leave the direction unknown, which selects the fail-closed branch
                out[key][sym] = {"active": any(r["active"] for r in rows), "push_direction": next(iter(pushes)) if len(pushes) == 1 else None,
                                 "block_new_entries": any(r["block_new_entries"] for r in rows)}
            else:
                out[key][sym] = {"active": any(r["active"] for r in rows),
                                 "blocked_fade_sides": sorted({s for r in rows for s in r["blocked_fade_sides"]}),
                                 "block_all_fades": any(r["block_all_fades"] for r in rows)}
    for key in ("h1_wash", "h2_bundler"):
        for sym in sorted(set(a[key]) | set(b[key])):
            out[key][sym] = max(a[key].get(sym, _Z), b[key].get(sym, _Z))
    for key in ("meme_shield_deny", "blacklist", "c14_exit"):
        out[key] = sorted(set(a[key]) | set(b[key]))
    out["fade_veto"] = {**a["fade_veto"], **b["fade_veto"]}
    out["couplings"] = sorted(a["couplings"] + [c for c in b["couplings"] if c not in a["couplings"]],
                              key=lambda r: (r["coupling_id"], r["symbol"], r["direction"]))
    out["box_stress_multiplier"] = min(a["box_stress_multiplier"], b["box_stress_multiplier"])
    ra, rb = a["regime"], b["regime"]
    out["regime"] = ra if ra["size_multiplier"] <= rb["size_multiplier"] else rb
    borrow = [x for x in (a["rates"]["cheapest_borrow_apr_pct"], b["rates"]["cheapest_borrow_apr_pct"]) if x is not None]
    spreads = [x for x in (a["rates"]["carry_spread_pct"], b["rates"]["carry_spread_pct"]) if x is not None]
    out["rates"] = {"cheapest_borrow_apr_pct": min(borrow) if borrow else None,
                    "allow_new_borrowing": a["rates"]["allow_new_borrowing"] and b["rates"]["allow_new_borrowing"],
                    "carry_spread_pct": min(spreads) if spreads else None,
                    "regime": a["rates"]["regime"] if a["rates"]["regime"] != "UNKNOWN" else b["rates"]["regime"]}
    out["posture"] = {"new_risk_entries_blocked": a["posture"]["new_risk_entries_blocked"] or b["posture"]["new_risk_entries_blocked"],
                      "defcon": a["posture"]["defcon"] or b["posture"]["defcon"]}
    out["venue_guards"] = {k: sorted(set(a["venue_guards"][k]) | set(b["venue_guards"][k])) for k in ("hard_blocked", "demo_only")}
    out["research_verdicts"] = {**a["research_verdicts"], **{k: v for k, v in b["research_verdicts"].items()
                                                              if not (k in a["research_verdicts"] and not a["research_verdicts"][k]["passes"])}}
    return out


# ---------------------------------------------------------------------------
# Fusion core
# ---------------------------------------------------------------------------
def _veto_reasons(c: Candidate, ctx: Mapping[str, Any], cfg: BridgeConfig) -> List[str]:
    """Every global veto that applies to ``c`` (all collected for the audit trail, none short-circuited)."""
    out: List[str] = []
    guards = ctx["venue_guards"]
    if c.venue in HARD_BLOCKED_VENUES or c.venue in set(guards["hard_blocked"]) or _names_drift(c.venue, c.symbol, *c.route):
        out.append(R_DRIFT)
    tier = tier_of(c)
    if (tier == TIER_1) != (c.direction == "ATOMIC_FLASH"):
        out.append(R_TIER_DIR)
    elif tier == TIER_1 and c.capital_required_usd != _Z:
        out.append(R_T1_COLLATERAL)
    u, directional = c.underlying, c.direction in ("LONG", "SHORT")
    if ctx["posture"]["new_risk_entries_blocked"] and c.capital_required_usd > _Z:
        out.append(R_POSTURE)
    o4 = ctx["o4"].get(u)
    if o4 and o4["active"] and c.direction in ("LONG", "SHORT", "NEUTRAL_ARB"):
        if o4["block_new_entries"]:
            out.append(R_O4_DEFENCE)
        elif o4["push_direction"] is None:
            if directional:
                out.append(R_O4_UNKNOWN)
        elif c.direction == o4["push_direction"]:
            out.append(R_O4_CHASE)
    o2 = ctx["o2"].get(u)
    if o2 and o2["active"] and directional and (c.direction in o2["blocked_fade_sides"] or (o2["block_all_fades"] and c.is_fade)):
        out.append(R_O2)
    if c.direction == "LONG":
        if ctx["h1_wash"].get(u, _Z) >= cfg.h1_wash_veto_score:
            out.append(R_H1)
        if ctx["h2_bundler"].get(u, _Z) > cfg.h2_bundler_veto_pct:
            out.append(R_H2)
        if u in ctx["meme_shield_deny"]:
            out.append(R_SHIELD)
        if u in ctx["blacklist"]:
            out.append(R_C08)
        if u in ctx["c14_exit"]:
            out.append(R_C14)
    if directional and c.is_fade and u in ctx["fade_veto"]:
        out.append(R_C04)
    if c.financed:
        if not ctx["rates"]["allow_new_borrowing"]:
            out.append(R_R1_STRESS)
        spread = ctx["rates"]["carry_spread_pct"]
        if spread is not None and spread < cfg.c09_min_spread_pct:
            out.append(R_C09)
    return out


def _r1_overlay(c: Candidate, ctx: Mapping[str, Any]) -> Tuple[Decimal, Optional[str]]:
    """Saving in bp from replacing the sleeve's own financing APR with the cheapest verified USD borrow (R1)."""
    if not c.financed:
        return _Z, None
    cheapest = ctx["rates"]["cheapest_borrow_apr_pct"]
    if cheapest is None:
        return _Z, "R1_RATE_MAP_UNAVAILABLE"
    if c.financing_apr_pct is None:
        return _Z, "R1_BASELINE_FINANCING_MISSING"
    if cheapest >= c.financing_apr_pct:
        return _Z, "R1_ALREADY_CHEAPEST"
    # pct APR -> bp over the holding horizon: 1 pct = 100 bp, scaled by horizon / 365 days
    return (c.financing_apr_pct - cheapest) * _HUNDRED * c.horizon_days / D(365), "R1_CHEAPEST_FINANCING"


def _size_multiplier(c: Candidate, tier: str, ctx: Mapping[str, Any], cfg: BridgeConfig) -> Tuple[Decimal, Dict[str, Any]]:
    boosts = [row for row in ctx["couplings"]
              if row["symbol"] == c.underlying and row["direction"] == c.direction and row["input_origin"] in LIVE_ELIGIBLE_ORIGINS
              and row["size_multiplier"] > _ONE]
    boost = max((row["size_multiplier"] for row in boosts), default=_ONE)
    box = _ONE if tier == TIER_1 else ctx["box_stress_multiplier"]
    regime = ctx["regime"]["size_multiplier"] if c.direction in ("LONG", "SHORT") else _ONE
    total = min(max(boost * box * regime, _Z), cfg.max_size_multiplier)
    return total, {"coupling_boost": boost, "coupling_boost_ids": sorted(r["coupling_id"] for r in boosts if r["size_multiplier"] == boost),
                   "c10_box_stress": box, "regime_directional": regime}


def _evidence_class(origin: str) -> str:
    return {"live_public": "LIVE_MEASUREMENT", "local_verified": "LOCAL_VERIFIED", "offline_sample": "SIMULATED_FIXTURE"}[origin]


_ACTION = {"LONG": "PLAN_BUY", "SHORT": "PLAN_SELL", "NEUTRAL_ARB": "PLAN_DELTA_NEUTRAL", "ATOMIC_FLASH": "PLAN_ATOMIC_SIMULATE"}


def _center_book(rows: List[Dict[str, Any]], cfg: BridgeConfig) -> List[Dict[str, Any]]:
    """Cross opposite LONG/SHORT rows per (underlying, venue); fills crossing fields on every row; returns group records."""
    saved_bp = cfg.crossing_taker_bp_per_side + cfg.crossing_slippage_bp_per_side
    for r in rows:
        r.update(crossed=_Z, residual=r["eff_notional"], saving=_Z)
    by_u: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        if r["c"].direction in ("LONG", "SHORT"):
            by_u.setdefault(r["c"].underlying, []).append(r)
    groups: List[Dict[str, Any]] = []
    for u in sorted(by_u):
        members, per_venue = by_u[u], {}
        for r in members:
            per_venue.setdefault(r["c"].venue, {"LONG": [], "SHORT": []})[r["c"].direction].append(r)
        long_total = sum((r["eff_notional"] for r in members if r["c"].direction == "LONG"), _Z)
        short_total = sum((r["eff_notional"] for r in members if r["c"].direction == "SHORT"), _Z)
        crossed_total = _Z
        venues_out, residual_long, residual_short = [], _Z, _Z
        for venue in sorted(per_venue):
            longs, shorts = per_venue[venue]["LONG"], per_venue[venue]["SHORT"]
            lv = sum((r["eff_notional"] for r in longs), _Z)
            sv = sum((r["eff_notional"] for r in shorts), _Z)
            crossed = min(lv, sv)
            for side_rows, total in ((longs, lv), (shorts, sv)):
                for r in side_rows:
                    share = crossed * r["eff_notional"] / total if total > _Z else _Z
                    r["crossed"], r["residual"] = share, r["eff_notional"] - share
                    r["saving"] = share * saved_bp / _BP
            crossed_total += crossed
            net = lv - sv
            residual_long, residual_short = residual_long + max(net, _Z), residual_short + max(-net, _Z)
            venues_out.append({"venue": venue, "long_usd": _w(lv), "short_usd": _w(sv), "crossed_usd": _w(crossed),
                               "residual_side": "LONG" if net > _Z else ("SHORT" if net < _Z else "FLAT"), "residual_usd": _w(abs(net))})
        if long_total > _Z and short_total > _Z:
            offset = min(residual_long, residual_short)
            groups.append({
                "underlying": u, "desks": sorted({r["c"].desk_id for r in members}),
                "candidate_ids": sorted(r["c"].candidate_id for r in members), "gross_long_usd": _w(long_total),
                "gross_short_usd": _w(short_total), "crossed_notional_usd": _w(crossed_total),
                "eliminated_gross_usd": _w(2 * crossed_total), "avoided_cost_usd": _w(2 * crossed_total * saved_bp / _BP),
                "avoided_cost_bp_per_side": _w(saved_bp), "venues": venues_out,
                "cross_venue_offset_usd": _w(offset), "cross_venue_offset_saves_nothing": True,
                "net_external_exposure_usd": _w(abs(residual_long - residual_short)),
                "net_external_side": "LONG" if residual_long > residual_short else ("SHORT" if residual_short > residual_long else "FLAT"),
                "conflicting_theses": True})
    return groups


def _entry(r: Dict[str, Any], queue: str, tier: str, rank_in_tier: int, global_rank: int) -> Dict[str, Any]:
    c: Candidate = r["c"]
    return {
        "candidate_id": c.candidate_id, "queue": queue, "tier": TIER_NUMBER[tier], "tier_name": tier,
        "global_rank": global_rank, "rank_in_tier": rank_in_tier, "action_intent": _ACTION[c.direction],
        "symbol": c.symbol, "underlying": c.underlying, "venue": c.venue, "desk_id": c.desk_id, "source_engine": c.source_engine,
        "direction": c.direction, "raw_edge_bp": _w(c.raw_edge_bp), "est_cost_bp": _w(c.est_cost_bp),
        "r1_financing_saving_bp": _w(r["saving_bp"]), "r1_note": r["r1_note"], "net_edge_bp": _w(r["net_bp"]),
        "confidence_0_1": _w(c.confidence_0_1), "confidence_source": c.confidence_source,
        "capital_required_usd": _w(c.capital_required_usd), "notional_usd": _w(c.notional_usd), "notional_basis": c.notional_basis,
        "size_multiplier": _w(r["mult"]), "multiplier_components": {k: (_w(v) if isinstance(v, Decimal) else v) for k, v in r["mult_parts"].items()},
        "effective_notional_usd": _w(r["eff_notional"]), "effective_capital_required_usd": _w(c.capital_required_usd * r["mult"]),
        "crossed_notional_usd": _w(r["crossed"]), "residual_external_notional_usd": _w(r["residual"]),
        "crossing_saving_usd": _w(r["saving"]), "expected_net_usd": _w(r["expected"]), "contribution_usd": _w(r["contribution"]),
        "data_origin": c.data_origin, "evidence_class": _evidence_class(c.data_origin), "provenance_verified": c.provenance_verified,
        "shadow_reasons": list(r["shadow"]), "execution_state": "DEMO_ONLY" if S_MT5 in r["shadow"] else "PAPER_SHADOW_ONLY",
        "order_capable": False, "requires_owner_approval": True, "ts_ms": c.ts_ms}


def _fuse_core(cands: Sequence[Candidate], invalid: Sequence[Tuple[str, str]], as_of_ms: int, ctx: Mapping[str, Any],
               cfg: BridgeConfig) -> Dict[str, Any]:
    """The pure decision function. ``cands`` must already be the visible set; nothing here can see a later candidate."""
    with localcontext(_CTX):
        rejected: List[Dict[str, Any]] = [{"candidate_id": ref, "reason_codes": [f"INVALID_INPUT:{field}"], "stage": "VALIDATION"}
                                          for ref, field in sorted(invalid)]
        ordered = sorted(cands, key=lambda c: (c.ts_ms, c.candidate_id, canonical_json([getattr(c, f.name) for f in fields(Candidate)])))
        seen: set = set()
        live_rows: List[Dict[str, Any]] = []
        shadow_rows: List[Dict[str, Any]] = []
        demo_venues = ctx["venue_guards"]["demo_only"]
        for c in ordered:
            tier = tier_of(c)
            reasons: List[str] = []
            if c.candidate_id in seen:
                reasons.append(R_DUP)
            seen.add(c.candidate_id)
            if as_of_ms - c.ts_ms > cfg.max_age_ms:
                reasons.append(R_STALE)
            reasons += _veto_reasons(c, ctx, cfg)
            saving_bp, r1_note = _r1_overlay(c, ctx)
            net_bp = c.net_edge_bp + saving_bp
            if net_bp <= cfg.min_net_edge_bp:
                reasons.append(R_EDGE)
            if reasons:
                rejected.append({"candidate_id": c.candidate_id, "symbol": c.symbol, "venue": c.venue, "desk_id": c.desk_id,
                                 "source_engine": c.source_engine, "direction": c.direction, "tier": TIER_NUMBER[tier], "data_origin": c.data_origin,
                                 "ts_ms": c.ts_ms, "reason_codes": reasons, "stage": "VETO", "net_edge_bp": _w(net_bp)})
                continue
            shadow: List[str] = []
            if c.data_origin == "offline_sample":
                shadow.append(S_FIXTURE)
            if not c.provenance_verified:
                shadow.append(S_UNVERIFIED)
            if _is_demo_only(c.venue, demo_venues):
                shadow.append(S_MT5)
            verdict = ctx["research_verdicts"].get(c.engine_key)
            if verdict is not None and not verdict["passes"]:
                shadow.append(S_RESEARCH)
            mult, parts = _size_multiplier(c, tier, ctx, cfg)
            row = {"c": c, "tier": tier, "shadow": shadow, "saving_bp": saving_bp, "r1_note": r1_note, "net_bp": net_bp, "mult": mult,
                   "mult_parts": parts, "eff_notional": c.notional_usd * mult}
            (shadow_rows if shadow else live_rows).append(row)
        center: Dict[str, List[Dict[str, Any]]] = {}
        queues: Dict[str, List[Dict[str, Any]]] = {}
        for name, rows in (("LIVE_ACTIONABLE", live_rows), ("SHADOW_MODEL", shadow_rows)):
            center[name] = _center_book(rows, cfg)  # netting never crosses the quarantine boundary
            for r in rows:
                r["expected"] = r["net_bp"] / _BP * r["residual"] * r["c"].confidence_0_1
                r["contribution"] = r["expected"] + r["saving"]
            out: List[Dict[str, Any]] = []
            counter = 0
            for tier in TIER_ORDER:
                tier_rows = sorted((r for r in rows if r["tier"] == tier),
                                   key=lambda r: (-r["contribution"], -r["net_bp"], -r["c"].confidence_0_1, r["c"].candidate_id))
                for i, r in enumerate(tier_rows, start=1):
                    counter += 1
                    out.append(_entry(r, name, tier, i, counter))
            queues[name] = out
        rejected.sort(key=lambda r: (r.get("ts_ms", -1), r["candidate_id"]))
        tiers: Dict[str, Any] = {}
        for tier in TIER_ORDER:
            live = [e for e in queues["LIVE_ACTIONABLE"] if e["tier_name"] == tier]
            shadow = [e for e in queues["SHADOW_MODEL"] if e["tier_name"] == tier]
            tiers[tier] = {
                "tier": TIER_NUMBER[tier], "live_actionable_ids": [e["candidate_id"] for e in live],
                "shadow_ids": [e["candidate_id"] for e in shadow],
                "rejected_count": sum(1 for r in rejected if r.get("tier") == TIER_NUMBER[tier]),
                "live_contribution_usd": _w(sum((D(e["contribution_usd"]) for e in live), _Z)),
                "shadow_contribution_usd": _w(sum((D(e["contribution_usd"]) for e in shadow), _Z))}
        reason_counts: Dict[str, int] = {}
        for r in rejected:
            for code in r["reason_codes"]:
                reason_counts[code] = reason_counts.get(code, 0) + 1
        for e in queues["SHADOW_MODEL"]:
            for code in e["shadow_reasons"]:
                reason_counts[code] = reason_counts.get(code, 0) + 1
        every = queues["LIVE_ACTIONABLE"] + queues["SHADOW_MODEL"]
        classes: Dict[str, int] = {}
        for e in every:
            classes[e["evidence_class"]] = classes.get(e["evidence_class"], 0) + 1
        crossed_all = sum((D(g["crossed_notional_usd"]) for gs in center.values() for g in gs), _Z)
        summary = {
            "visible_candidates": len(ordered) + len(invalid), "live_actionable_count": len(queues["LIVE_ACTIONABLE"]),
            "shadow_model_count": len(queues["SHADOW_MODEL"]), "rejected_count": len(rejected), "reason_counts": reason_counts,
            "evidence_class_counts": classes, "center_book_groups": sum(len(g) for g in center.values()),
            "center_book_crossed_notional_usd": _w(crossed_all),
            "live_total_contribution_usd": _w(sum((D(e["contribution_usd"]) for e in queues["LIVE_ACTIONABLE"]), _Z)),
            "shadow_total_contribution_usd": _w(sum((D(e["contribution_usd"]) for e in queues["SHADOW_MODEL"]), _Z)),
            "live_order_count": 0}
        return {"as_of_ms": as_of_ms, "vetoes_pipeline": [dict(v) for v in VETO_PIPELINE],
                "live_actionable_queue": queues["LIVE_ACTIONABLE"], "shadow_model_queue": queues["SHADOW_MODEL"], "rejected": rejected,
                "tiers": tiers, "center_book": {"live_actionable": center["LIVE_ACTIONABLE"], "shadow_model": center["SHADOW_MODEL"],
                                                "assumptions": {"crossing_cost": _ASSUMPTIONS["crossing_cost"]}},
                "summary": summary}


DECISION_KEYS: Tuple[str, ...] = ("as_of_ms", "vetoes_pipeline", "live_actionable_queue", "shadow_model_queue", "rejected", "tiers",
                                  "center_book", "summary")


def _split_visible(raw: Iterable[Any], as_of_ms: int) -> Tuple[List[Candidate], List[Tuple[str, str]]]:
    """Normalise inputs and apply the causal visibility rule. Anything stamped after ``as_of_ms`` is dropped before any other logic."""
    good: List[Candidate] = []
    bad: List[Tuple[str, str]] = []
    for item in raw:
        try:
            cand = normalize_candidate(item)
        except BridgeInputError as exc:
            ts = item.get("ts_ms") if isinstance(item, Mapping) else None
            if type(ts) is int and ts > as_of_ms:
                continue  # future-stamped and malformed: still invisible
            bad.append(("INVALID:" + hashlib.sha256(repr(item).encode("utf-8", "replace")).hexdigest()[:12], exc.field))
            continue
        if cand.ts_ms <= as_of_ms:
            good.append(cand)
    return good, bad


@_exact
def fuse_candidates(candidates: Iterable[Any], *, as_of_ms: int, context: Optional[Mapping[str, Any]] = None,
                    config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Pure fusion of ``candidates`` visible at ``as_of_ms``. Same inputs always give the same output, byte for byte."""
    as_of = _ms(as_of_ms, "as_of_ms")
    cfg = _cfg(config)
    ctx = normalize_context(context)
    good, bad = _split_visible(candidates, as_of)
    return _to_json_clean(_fuse_core(good, bad, as_of, ctx, cfg))


def decision_sha256(decisions: Mapping[str, Any]) -> str:
    """``prefix_sha256``: digest of the fusion decisions alone (never of anything stamped after ``as_of_ms``)."""
    return _sha({k: decisions[k] for k in DECISION_KEYS})


@_exact
def _leaky_fuse(candidates: Iterable[Any], *, as_of_ms: int, context: Optional[Mapping[str, Any]] = None,
                config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """DELIBERATELY LEAKY negative control: skips the visibility rule, so later candidates contaminate earlier decisions."""
    cfg = _cfg(config)
    ctx = normalize_context(context)
    good, bad = [], []
    for item in candidates:
        try:
            good.append(normalize_candidate(item))
        except BridgeInputError as exc:
            bad.append(("INVALID:" + hashlib.sha256(repr(item).encode("utf-8", "replace")).hexdigest()[:12], exc.field))
    # the look-ahead bug being modelled: rows stamped after as_of are admitted into the decision set
    return _to_json_clean(_fuse_core(good, bad, as_of_ms, ctx, cfg))


def _mutate_future(raw: Sequence[Any], as_of_ms: int, seed: int) -> List[Any]:
    """Deterministically rewrite every candidate stamped after ``as_of_ms`` (flip direction, scale edge, move symbol)."""
    out: List[Any] = []
    for i, item in enumerate(raw):
        if isinstance(item, Mapping) and type(item.get("ts_ms")) is int and item["ts_ms"] > as_of_ms:
            m = dict(item)
            m["direction"] = {"LONG": "SHORT", "SHORT": "LONG"}.get(m.get("direction"), m.get("direction"))
            try:
                m["raw_edge_bp"] = str(_d(m["raw_edge_bp"], "raw_edge_bp") * (2 + (seed + i) % 5) + (seed % 7))
            except BridgeInputError:
                pass
            m["confidence_0_1"] = "0.99" if str(m.get("confidence_0_1")) != "0.99" else "0.01"
            m["notional_usd"] = "777777"
            out.append(m)
        else:
            out.append(item)
    return out


@_exact
def prove_causal_prefix(candidates: Sequence[Any], *, cutoff_ms: int, context: Optional[Mapping[str, Any]] = None,
                        config: Optional[Mapping[str, Any]] = None, seed: int = 4001) -> Dict[str, Any]:
    """Prove that candidates stamped after ``cutoff_ms`` cannot change any decision taken at ``cutoff_ms``.

    Three digests must agree: fusion over all candidates, fusion over the visible prefix only, and fusion over all candidates after every
    future row is rewritten. A deliberately leaky fuse (no visibility rule) is run through the same harness and must NOT agree; a proof
    with no future rows, or whose control cannot tell the difference, is vacuous and does not pass.
    """
    cutoff = _ms(cutoff_ms, "cutoff_ms")
    raw = list(candidates)
    future = [x for x in raw if isinstance(x, Mapping) and type(x.get("ts_ms")) is int and x["ts_ms"] > cutoff]
    prefix = [x for x in raw if not (isinstance(x, Mapping) and type(x.get("ts_ms")) is int and x["ts_ms"] > cutoff)]
    mutated = _mutate_future(raw, cutoff, seed)
    kw = {"as_of_ms": cutoff, "context": context, "config": config}
    base = decision_sha256(fuse_candidates(raw, **kw))
    only_prefix = decision_sha256(fuse_candidates(prefix, **kw))
    shuffled = decision_sha256(fuse_candidates(mutated, **kw))
    leaky_a = decision_sha256(_leaky_fuse(raw, **kw))
    leaky_b = decision_sha256(_leaky_fuse(mutated, **kw))
    verified = base == only_prefix == shuffled
    control = leaky_a != leaky_b
    return {"cutoff_ms": cutoff, "visible_candidate_count": len(prefix), "future_candidate_count": len(future),
            "prefix_sha256": base, "visible_only_sha256": only_prefix, "shuffled_future_sha256": shuffled,
            "prefix_verified": verified, "leaky_original_sha256": leaky_a, "leaky_shuffled_sha256": leaky_b,
            "negative_control_detected": control, "vacuous": not future,
            "passed": bool(future) and verified and control}


# ---------------------------------------------------------------------------
# Read-only state discovery and strict file reading
# ---------------------------------------------------------------------------
_FORBIDDEN_STATE_PARTS = frozenset({"mainnet", "testnet", ".git"})


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _main_checkout_of(root: Path) -> Optional[Path]:
    """Inside a git worktree ``.git`` is a file naming ``<main>/.git/worktrees/<name>``; return ``<main>``."""
    marker = root / ".git"
    try:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if gitdir.parent.name == "worktrees":
                    return gitdir.parent.parent.parent
    except OSError:
        return None
    return None


def resolve_state_dir(explicit: Any = None) -> Optional[Path]:
    """Explicit path > ``APEX_STATE_DIR`` > this checkout's ``state`` > the main checkout's ``state`` (worktree ``.git`` pointer)."""
    if explicit is not None:
        candidates = [Path(explicit)]
    else:
        candidates = []
        env = os.environ.get("APEX_STATE_DIR")
        if env:
            candidates.append(Path(env))
        root = _repo_root()
        candidates.append(root / "state")
        main = _main_checkout_of(root)
        if main is not None:
            candidates.append(main / "state")
    for c in candidates:
        try:
            if c.is_dir() and not any(part in _FORBIDDEN_STATE_PARTS for part in c.parts):
                return c
        except OSError:
            continue
    return None


def _read_strict_json(path: Path) -> Any:
    """Strict JSON: NaN/Infinity, duplicate keys, symlinks, oversize files and mainnet/testnet paths fail closed (return None)."""
    try:
        if any(part in _FORBIDDEN_STATE_PARTS for part in path.parts) or path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > _MAX_FILE_BYTES:
            return None

        def _no_dupes(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
            out: Dict[str, Any] = {}
            for k, v in pairs:
                if k in out:
                    raise ValueError("duplicate key")
                out[k] = v
            return out

        def _no_const(name: str) -> Any:
            raise ValueError(f"non-finite constant {name}")

        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_no_dupes, parse_constant=_no_const)
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return None


def _seal_ok(doc: Mapping[str, Any]) -> bool:
    """Recompute the producing engine's seal: SHA-256 over the sorted compact JSON of the body (all state snapshots use this)."""
    claimed = doc.get("snapshot_sha256")
    if not isinstance(claimed, str) or not re.fullmatch(r"[0-9a-f]{64}", claimed):
        return False
    body = {k: v for k, v in doc.items() if k != "snapshot_sha256"}
    for ascii_only in (True, False):
        try:
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=ascii_only,
                                               allow_nan=False).encode("utf-8")).hexdigest()
        except (TypeError, ValueError):
            continue
        if hmac.compare_digest(digest, claimed):
            return True
    return False


# ---------------------------------------------------------------------------
# State adapters: each file contributes candidates and/or context, never both fixtures and live evidence mixed
# ---------------------------------------------------------------------------
SOURCES: Tuple[Tuple[str, str, str], ...] = (
    # (file, evidence kind, expected schema); load order matters: the first two classify the rest
    ("intel_summary.json", "DESK_SNAPSHOT", "apex.intel_summary.v1"),
    ("venue_measurements.json", "LIVE_MEASUREMENT", "apex.venue_measurements_live.v1"),
    ("usd_rate_map.json", "LIVE_MEASUREMENT", "apex.usd_rate_map.v1"),
    ("master_couplings.json", "DESK_SNAPSHOT", "apex.master_couplings_live.v1"),
    ("zero_collateral_golive.json", "DESK_SNAPSHOT", "apex.zero_collateral_golive.v1"),
    ("multi_venue_golive_connector.json", "DESK_SNAPSHOT", "apex.multi_venue_golive_connector.v1"),
    ("liq_oracle_desk.json", "DESK_SNAPSHOT", "apex.liq_desk.cascade_and_radar.v1"),
    ("meme_shield_desk.json", "DESK_SNAPSHOT", "apex.meme_desk.v1"),
    ("regime_detector.json", "DESK_SNAPSHOT", "apex.regime_detector.v1"),
    ("detective_file_h1_h16.json", "RESEARCH_VERDICT", "apex.detective_file_h1_h16.v1"),
    ("missed_frontiers_f01_f08.json", "RESEARCH_VERDICT", "apex.missed_frontiers_f01_f08.v1"),
    ("shizu_plus_alpha_lab.json", "RESEARCH_VERDICT", "apex.shizu_plus_alpha_lab.v1"),
    ("atomic_flash_loan_engine.json", "SIMULATED_FIXTURE", "apex.atomic_flash_loan_engine.v1"),
    ("nextgen_zero_cap_infra_kit.json", "SIMULATED_FIXTURE", "apex.nextgen_zero_cap_infra_kit.v1"),
)
_AS_OF_KEYS = ("as_of_ms", "now_ms", "generated_at_ms", "generated_ms", "decision_ts_ms", "recorded_at_ms")
_RECORDER_KEY = {"usd_rate_map.json": "r1_usd_rate_map"}
# desk snapshots that are fixtures unless the intel summary positively lists them as verified, non-simulated upstreams
_FIXTURE_DEFAULT_DESKS = frozenset({"liq_oracle_desk.json", "meme_shield_desk.json", "regime_detector.json"})


def _as_of(doc: Mapping[str, Any]) -> Optional[int]:
    for key in _AS_OF_KEYS:
        if type(doc.get(key)) is int and 0 <= doc[key] <= _MS_MAX:
            return doc[key]
    return None


def _safe_dec(value: Any) -> Optional[Decimal]:
    try:
        return _d(value, "value")
    except BridgeInputError:
        return None


def _frac_to_bp(value: Any) -> Optional[Decimal]:
    out = _safe_dec(value)
    return None if out is None else out * _BP


def _carry_candidate(doc: Mapping[str, Any], origin: str, verified: bool, cfg: BridgeConfig) -> Optional[Dict[str, Any]]:
    summary = doc.get("summary")
    if not isinstance(summary, Mapping):
        return None
    carry, borrow = summary.get("highest_carry_or_lend"), summary.get("cheapest_borrow")
    if not isinstance(carry, Mapping) or not isinstance(borrow, Mapping):
        return None
    carry_apr = _safe_dec(carry.get("effective_lend_carry_apr_pct"))
    borrow_apr = _safe_dec(borrow.get("effective_borrow_apr_pct"))
    ts = [t for t in (carry.get("ts_ms"), borrow.get("ts_ms")) if type(t) is int]
    if carry_apr is None or borrow_apr is None or len(ts) != 2 or carry_apr <= borrow_apr or carry_apr < _Z or borrow_apr < _Z:
        return None
    raw_bp = _w((carry_apr - borrow_apr) * _HUNDRED * cfg.carry_horizon_days / D(365))  # derived values are quantised like the wire
    try:
        symbol = str(carry.get("instrument") or "")
        venue = str(carry.get("venue") or "")
        cand = {"symbol": symbol, "venue": venue, "desk_id": "rate", "source_engine": "R1", "direction": "NEUTRAL_ARB",
                "raw_edge_bp": raw_bp, "est_cost_bp": cfg.carry_round_trip_cost_bp, "confidence_0_1": cfg.default_prior_confidence,
                "confidence_source": "DEFAULT_PRIOR", "capital_required_usd": cfg.reference_notional_usd,
                "notional_usd": cfg.reference_notional_usd, "notional_basis": "REFERENCE", "data_origin": origin,
                "provenance_verified": verified, "ts_ms": min(ts), "financed": True, "financing_apr_pct": borrow_apr,
                "horizon_days": cfg.carry_horizon_days}
        normalize_candidate(cand)
        return cand
    except BridgeInputError:
        return None


def _ingest(name: str, doc: Mapping[str, Any], *, origin: str, verified: bool, stale: bool, cfg: BridgeConfig,
            cands: List[Dict[str, Any]], ctx: Dict[str, Any], notes: Dict[str, Any]) -> None:
    """Fold one verified snapshot into candidate and context patches. A stale file contributes risk cuts and vetoes only."""
    if name == "intel_summary.json":
        metrics = doc.get("metrics") if isinstance(doc.get("metrics"), Mapping) else {}
        blocked = metrics.get("new_risk_entries_blocked") is True
        if blocked or not stale:
            ctx["posture"] = {"new_risk_entries_blocked": blocked, "defcon": _clean_label(doc.get("defcon"))}
        notes["posture"] = {"defcon": _clean_label(doc.get("defcon")), "new_risk_entries_blocked": blocked}
    elif name == "usd_rate_map.json" and not stale:
        gate = doc.get("stress_gate") if isinstance(doc.get("stress_gate"), Mapping) else {}
        summ = doc.get("summary") if isinstance(doc.get("summary"), Mapping) else {}
        borrow = summ.get("cheapest_borrow") if isinstance(summ.get("cheapest_borrow"), Mapping) else {}
        ctx["rates"] = {"cheapest_borrow_apr_pct": _safe_dec(borrow.get("effective_borrow_apr_pct")),
                        "allow_new_borrowing": gate.get("allow_new_borrowing") is True,
                        "carry_spread_pct": _safe_dec(summ.get("headline_net_spread_pct")), "regime": _clean_label(gate.get("regime")) or "UNKNOWN"}
        notes["rates"] = {"regime": ctx["rates"]["regime"], "allow_new_borrowing": ctx["rates"]["allow_new_borrowing"]}
        cand = _carry_candidate(doc, origin, verified, cfg)
        if cand is not None:
            cands.append(cand)
    elif name == "master_couplings.json":
        _ingest_couplings(doc, stale, ctx, notes)
    elif name == "liq_oracle_desk.json":
        _ingest_liq_desk(doc, origin, verified, stale, cfg, cands, ctx)
    elif name == "meme_shield_desk.json":
        rows = doc.get("shield_evaluations") if isinstance(doc.get("shield_evaluations"), list) else []
        deny = [r.get("asset") for r in rows if isinstance(r, Mapping) and r.get("allowed") is False and _clean_label(r.get("asset"))]
        ctx["meme_shield_deny"] = sorted(set(ctx["meme_shield_deny"]) | {underlying_of(a) for a in deny})
    elif name == "regime_detector.json":
        mult = _safe_dec(doc.get("recommended_gross_cap_multiplier"))
        if mult is not None and _Z < mult <= _ONE and (mult < _ONE or not stale):
            cur = ctx["regime"]["size_multiplier"]
            if mult <= cur:
                ctx["regime"] = {"size_multiplier": max(mult, cfg.regime_floor_multiplier), "source": "regime_detector",
                                 "state": _clean_label(doc.get("regime")) or "UNKNOWN"}
    elif name == "multi_venue_golive_connector.json":
        hb, do = [], []
        for row in list(doc.get("guards") or []) + list(doc.get("venues") or []):
            if isinstance(row, Mapping) and _clean_label(row.get("venue_id")):
                vid = _venue_key(row["venue_id"])
                if row.get("status") == "HARD_BLOCKED":
                    hb.append(vid)
                elif row.get("status") == "DEMO_ONLY":
                    do.append(vid)
        ctx["venue_guards"] = {"hard_blocked": sorted(set(ctx["venue_guards"]["hard_blocked"]) | set(hb)),
                               "demo_only": sorted(set(ctx["venue_guards"]["demo_only"]) | set(do))}
        summ = doc.get("summary") if isinstance(doc.get("summary"), Mapping) else {}
        notes["connector"] = {"active_venues_count": summ.get("active_venues_count") if type(summ.get("active_venues_count")) is int else None,
                              "guards_verified": summ.get("guards_verified") if type(summ.get("guards_verified")) is int else None}
    elif name == "zero_collateral_golive.json":
        summ = doc.get("pre_account_readiness_summary") if isinstance(doc.get("pre_account_readiness_summary"), Mapping) else {}
        notes["readiness"] = {"only_real_account_connection_remaining": summ.get("only_real_account_connection_remaining") is True,
                              "stage_1_total": summ.get("stage_1_total") if type(summ.get("stage_1_total")) is int else None,
                              "stage_1_engineering_avg_pct": _clean_label(summ.get("stage_1_engineering_avg_pct"))}
    elif name == "venue_measurements.json":
        prov = doc.get("recorders_provenance") if isinstance(doc.get("recorders_provenance"), Mapping) else {}
        notes["recorders_provenance"] = {str(k): v for k, v in sorted(prov.items()) if v in DATA_ORIGINS}
    elif name == "atomic_flash_loan_engine.json":
        _ingest_atomic(doc, verified, cfg, cands)
    elif name in ("detective_file_h1_h16.json", "missed_frontiers_f01_f08.json", "shizu_plus_alpha_lab.json"):
        _ingest_research(name, doc, ctx)
    elif name == "nextgen_zero_cap_infra_kit.json":
        notes["infra"] = {"all_primitives_verified": doc.get("all_primitives_verified") is True,
                          "primitives": sorted(str(k) for k in doc["primitives"]) if isinstance(doc.get("primitives"), Mapping) else []}


def _clean_label(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and _LABEL_RE.match(value.strip()) and "//" not in value else None


def _ingest_couplings(doc: Mapping[str, Any], stale: bool, ctx: Dict[str, Any], notes: Dict[str, Any]) -> None:
    rows = doc.get("couplings") if isinstance(doc.get("couplings"), list) else []
    boosts, active = [], 0
    for r in rows:
        if not isinstance(r, Mapping) or r.get("active") is not True:
            continue
        cid, sym = _clean_label(r.get("coupling_id")), _clean_label(r.get("symbol"))
        if cid is None:
            continue
        active += 1
        veto, direction = r.get("veto") is True, r.get("direction")
        mult = _safe_dec(r.get("size_multiplier"))
        if cid.startswith("C08_") and sym:
            ctx["blacklist"] = sorted(set(ctx["blacklist"]) | {underlying_of(sym)})
        elif cid.startswith("C14_") and sym and (veto or direction == "EXIT"):
            ctx["c14_exit"] = sorted(set(ctx["c14_exit"]) | {underlying_of(sym)})
        elif cid.startswith("C11_") and sym and veto:
            u = underlying_of(sym)
            ctx["o2"][u] = {"active": True, "blocked_fade_sides": list(ctx["o2"].get(u, {}).get("blocked_fade_sides", [])),
                            "block_all_fades": True}
        elif cid.startswith("C04_") and sym and veto:
            ctx["fade_veto"][underlying_of(sym)] = "C04_TWAP_FADE_VETO"
        elif cid.startswith("C10_") and mult is not None and _Z <= mult <= _ONE:
            ctx["box_stress_multiplier"] = min(ctx["box_stress_multiplier"], mult)
        elif (not stale and sym and direction in ("LONG", "SHORT") and not veto and r.get("risk_reduction") is not True
              and mult is not None and mult > _ONE and r.get("input_origin") in DATA_ORIGINS):
            boosts.append({"coupling_id": cid, "symbol": underlying_of(sym), "direction": direction, "size_multiplier": mult,
                           "input_origin": r["input_origin"]})
    for b in boosts:
        if b not in ctx["couplings"]:
            ctx["couplings"].append(b)
    ctx["couplings"].sort(key=lambda r: (r["coupling_id"], r["symbol"], r["direction"]))
    notes["couplings"] = {"active_count": active, "boost_count": len(boosts),
                          "box_stress_multiplier": ctx["box_stress_multiplier"]}


def _ingest_liq_desk(doc: Mapping[str, Any], origin: str, verified: bool, stale: bool, cfg: BridgeConfig,
                     cands: List[Dict[str, Any]], ctx: Dict[str, Any]) -> None:
    c11 = doc.get("coupling_11_weekend_fade_veto")
    if isinstance(c11, Mapping) and c11.get("veto") is True and _clean_label(c11.get("coin")):
        side = c11.get("proposed_fade_side")
        u = underlying_of(c11["coin"])
        prev = ctx["o2"].get(u, {"blocked_fade_sides": []})
        sides = sorted(set(prev["blocked_fade_sides"]) | ({side} if side in ("LONG", "SHORT") else set()))
        ctx["o2"][u] = {"active": True, "blocked_fade_sides": sides, "block_all_fades": True}
    for row in doc.get("o4_manipulation_radar") if isinstance(doc.get("o4_manipulation_radar"), list) else []:
        if not isinstance(row, Mapping) or not _clean_label(row.get("token")):
            continue
        defence = row.get("self_defence") if isinstance(row.get("self_defence"), Mapping) else {}
        det = row.get("detectors") if isinstance(row.get("detectors"), Mapping) else {}
        pump = det.get("thin_spot_oracle_pump") if isinstance(det.get("thin_spot_oracle_pump"), Mapping) else {}
        attacked = row.get("attack_detected") is True or defence.get("block_new_entries") is True
        if attacked:
            u = underlying_of(row["token"])
            ctx["o4"][u] = {"active": True, "push_direction": "LONG" if pump.get("triggered") is True else None,
                            "block_new_entries": defence.get("block_new_entries") is True or defence.get("apex_self_defence_no_hold") is True}
    for tok in doc.get("o4_vetoed_tokens") if isinstance(doc.get("o4_vetoed_tokens"), list) else []:
        if _clean_label(tok):
            ctx["o4"][underlying_of(tok)] = {"active": True, "push_direction": None, "block_new_entries": True}
    magnet = doc.get("o2_front_run_magnet")
    if stale or not isinstance(magnet, Mapping) or magnet.get("active") is not True or magnet.get("direction") not in ("LONG", "SHORT"):
        return
    gross, cost = _frac_to_bp(magnet.get("gross_move_pct")), _frac_to_bp(magnet.get("round_trip_cost_pct"))
    entry, cover = _safe_dec(magnet.get("entry_px")), _safe_dec(magnet.get("cover_target_px"))
    ts = _as_of(doc)
    if None in (gross, cost, entry, cover, ts) or entry <= _Z:
        return
    if abs(abs(entry - cover) * _BP / entry - gross) > D("0.000001"):  # stated move must match the price geometry, else skip
        return
    cand = {"symbol": magnet.get("coin"), "venue": "hyperliquid", "desk_id": "liq_oracle", "source_engine": "O2",
            "direction": magnet["direction"], "raw_edge_bp": _w(gross), "est_cost_bp": _w(cost), "confidence_0_1": cfg.default_prior_confidence,
            "confidence_source": "DEFAULT_PRIOR", "capital_required_usd": cfg.reference_notional_usd,
            "notional_usd": cfg.reference_notional_usd, "notional_basis": "REFERENCE", "data_origin": origin,
            "provenance_verified": verified, "ts_ms": ts}
    try:
        normalize_candidate(cand)
    except BridgeInputError:
        return
    cands.append(cand)


_FL_TIER_ENGINE = re.compile(r"^FL0[1-5]")


def _ingest_atomic(doc: Mapping[str, Any], verified: bool, cfg: BridgeConfig, cands: List[Dict[str, Any]]) -> None:
    """EXECUTE_SHADOW decisions of the flash-loan engine become Tier 1 candidates. Its scenarios are fixtures: origin offline_sample."""
    ts = _as_of(doc)
    decisions = doc.get("decisions") if isinstance(doc.get("decisions"), list) else []
    for dec in decisions:
        if ts is None or not isinstance(dec, Mapping) or dec.get("verdict") != "EXECUTE_SHADOW" or dec.get("is_risk_reduction") is True:
            continue
        pattern, econ = str(dec.get("pattern") or ""), dec.get("economics")
        if not _FL_TIER_ENGINE.match(pattern) or not isinstance(econ, Mapping) or not isinstance(econ.get("revert_gate"), Mapping):
            continue
        try:
            principal, gross, net = (_units(econ.get("principal_units"), "principal_units"), _units(econ.get("gross_profit_units"), "gross_profit_units"),
                                     _units(econ.get("net_profit_units"), "net_profit_units"))
        except BridgeInputError:
            continue  # a loss or an unparseable amount is not a candidate
        if principal <= _Z or gross < net or dec.get("directional_capital_units") not in ("0", 0):
            continue
        cand = {"symbol": _clean_label(dec.get("scenario_id")) or "UNKNOWN", "venue": str(dec.get("chain") or "").lower() or "unknown",
                "desk_id": "atomic_flash", "source_engine": pattern, "direction": "ATOMIC_FLASH",
                "raw_edge_bp": _w(gross / principal * _BP), "est_cost_bp": _w((gross - net) / principal * _BP),
                "confidence_0_1": cfg.default_prior_confidence, "confidence_source": "DEFAULT_PRIOR", "capital_required_usd": _Z,
                "notional_usd": cfg.reference_notional_usd, "notional_basis": "REFERENCE", "data_origin": "offline_sample",
                "provenance_verified": verified, "ts_ms": ts}
        try:
            normalize_candidate(cand)
        except BridgeInputError:
            continue
        cands.append(cand)


_RESEARCH_PASS_SHIZU = frozenset({"PROMISING_POSITIVE_OOS", "PASS_STRONG_ALPHA"})


def _ingest_research(name: str, doc: Mapping[str, Any], ctx: Dict[str, Any]) -> None:
    """Research verdicts gate their own engine's candidates (forward paper only); they never create candidates."""
    verdicts: Dict[str, Dict[str, Any]] = {}
    if name == "missed_frontiers_f01_f08.json":
        for r in doc.get("frontiers") if isinstance(doc.get("frontiers"), list) else []:
            v = r.get("verdict") if isinstance(r, Mapping) and isinstance(r.get("verdict"), Mapping) else None
            if v and _clean_label(r.get("frontier_id")) and _clean_label(v.get("edge_status")):
                verdicts[engine_key(r["frontier_id"])] = {"status": v["edge_status"], "passes": v["edge_status"] == "PASSES_DEV_BAR_FORWARD_ONLY"}
    elif name == "shizu_plus_alpha_lab.json":
        for r in doc.get("strategies") if isinstance(doc.get("strategies"), list) else []:
            if isinstance(r, Mapping) and _clean_label(r.get("strategy_id")) and _clean_label(r.get("verdict")):
                verdicts[engine_key(r["strategy_id"])] = {"status": r["verdict"], "passes": r["verdict"] in _RESEARCH_PASS_SHIZU}
    else:
        for hole, r in (doc.get("holes") if isinstance(doc.get("holes"), Mapping) else {}).items():
            research = r.get("research") if isinstance(r, Mapping) and isinstance(r.get("research"), Mapping) else None
            if research and _clean_label(research.get("status")) and _clean_label(hole):
                metrics = research.get("metrics") if isinstance(research.get("metrics"), Mapping) else {}
                oos = _safe_dec(metrics.get("oos_sharpe"))
                verdicts[engine_key(hole)] = {"status": research["status"],
                                              "passes": research["status"] == "DEVELOPMENT_REPLAYED" and oos is not None and oos > _Z}
    for k, v in verdicts.items():
        if k not in ctx["research_verdicts"] or ctx["research_verdicts"][k]["passes"]:
            ctx["research_verdicts"][k] = v


# ---------------------------------------------------------------------------
# Wave 45-A live ingestion: which recorded snapshots are genuine measurements, which are fixtures, and what each may contribute
# ---------------------------------------------------------------------------
# Kept apart from SOURCES (the 14 files the 40-J contract pins). Columns: file, kind, expected schema, role, the venue_measurements
# recorder key that vouches for its origin (None: none does), whether the snapshot is itself a recorder and may declare its own origin.
#   candidates  may create candidates (only from measured fields, never from a model's probability)
#   notes       context only: counts and status for the audit trail, never a candidate
#   gate        a research verdict, reported; it gates its own engine's candidates and creates none
LIVE_SOURCES: Tuple[Tuple[str, str, str, str, Optional[str], bool], ...] = (
    ("telemetry_spine.json", "LIVE_MEASUREMENT", "apex.telemetry_spine.v1", "candidates", "hl_public_feeds", False),
    ("oev_oracle.json", "LIVE_MEASUREMENT", "apex.oev_oracle.v1", "notes", "hl_public_feeds", False),
    ("funding_basis.json", "DESK_SNAPSHOT", "apex.funding_basis.v1", "notes", None, False),
    ("deribit_options_live.json", "LIVE_MEASUREMENT", "apex.deribit_options_live.v1", "notes", None, True),
    ("defi_yields_pendle_live.json", "LIVE_MEASUREMENT", "apex.defi_yields_pendle_live.v1", "notes", None, True),
    ("prediction_weather_calibration.json", "LIVE_MEASUREMENT", "apex.prediction_weather_calibration.v1", "notes", None, True),
    ("stable_depeg_kimchi_live.json", "LIVE_MEASUREMENT", "apex.stable_depeg_kimchi_live.v1", "notes", None, True),
    ("g1_g3_ground_truth_live.json", "LIVE_MEASUREMENT", "apex.g1_g3_ground_truth_live.v1", "notes", None, True),
    ("ground_truth_desk.json", "DESK_SNAPSHOT", "apex.ground_truth.thermal_and_onchain.v1", "notes", "g2_ground_truth", False),
    ("weather_markets.json", "DESK_SNAPSHOT", "apex.weather_markets.i2.v1", "notes", "i2_weather_markets", False),
    ("hl_kalman_statarb.json", "RESEARCH_VERDICT", "apex.hl_tradable_kalman_statarb.v1", "gate", None, False),
    ("meme_m7_m10_expansion.json", "DESK_SNAPSHOT", "apex.meme_m7_m10_expansion.v1", "notes", None, False),
)
_OFFLINE_DECLARATIONS = frozenset({"offline_only", "offline_sample", "offline_fixture"})
_MAX_LIVE_ROWS = 40  # per snapshot: the strongest rows by edge; the report says how many were over the cap
_TELEMETRY_CANDIDATE_POLICY = ("cross-venue basis and funding spreads that clear the round-trip cost become delta-neutral candidates from "
                               "their measured fields; HIP-3 oracle dislocations are not candidates (no registered rule trades them)")


def _classify_origin(name: str, doc: Mapping[str, Any], recorder_key: Optional[str], self_declares: bool, fixtures: set,
                     origins: Mapping[str, str]) -> Tuple[str, str]:
    """(data_origin, why). The first rule that applies wins and the default is the more cautious class."""
    if name[:-5] in fixtures:
        return "offline_sample", "intel_summary lists this feed as a simulated fixture"
    declared = doc.get("data_origin")
    if declared in _OFFLINE_DECLARATIONS:       # "offline_only" in a study's flags means no network, not fixture data; only the origin counts
        return "offline_sample", "the snapshot declares an offline data origin"
    vouched = origins.get(recorder_key) if recorder_key else None
    if vouched in DATA_ORIGINS:
        return vouched, f"venue_measurements recorder provenance: {recorder_key}"
    if self_declares and declared == "live_public" and doc.get("live_order_capable") is False:
        return "live_public", "a sealed public-data recorder snapshot declares live_public"
    if self_declares and declared == "local_verified":
        return "local_verified", "a sealed recorder snapshot declares local_verified"
    return "local_verified", "sealed local snapshot; nothing vouches that it was measured live"


def _quant(value: Any) -> Optional[Decimal]:
    """A producer's long exact decimal string, cut to the wire's 6 places; None when it is not a finite number in range."""
    if value is None or isinstance(value, (bool, float)) or not isinstance(value, (int, str)):
        return None
    try:
        out = Decimal(str(value).strip())
    except Exception:  # noqa: BLE001 - any parse failure is a refusal
        return None
    if not out.is_finite() or abs(out) > _MAX_ABS:
        return None
    return _w(out)


def _live_candidate(symbol: str, desk: str, engine: str, edge_bp: Decimal, cost_bp: Decimal, horizon: Decimal, route: Tuple[str, ...],
                    origin: str, ts: int, cfg: BridgeConfig) -> Optional[Dict[str, Any]]:
    cand = {"symbol": symbol, "venue": "hyperliquid", "desk_id": desk, "source_engine": engine, "direction": "NEUTRAL_ARB",
            "raw_edge_bp": _w(edge_bp), "est_cost_bp": cost_bp, "confidence_0_1": cfg.default_prior_confidence,
            "confidence_source": "DEFAULT_PRIOR", "capital_required_usd": cfg.reference_notional_usd,
            "notional_usd": cfg.reference_notional_usd, "notional_basis": "REFERENCE", "data_origin": origin, "provenance_verified": True,
            "ts_ms": ts, "financed": False, "horizon_days": horizon, "route": list(route)}
    try:
        normalize_candidate(cand)
    except BridgeInputError:
        return None
    return cand


def _ingest_telemetry_spine(doc: Mapping[str, Any], origin: str, stale: bool, cfg: BridgeConfig, cands: List[Dict[str, Any]],
                            rep: Dict[str, Any]) -> None:
    """Cross-venue mark basis (Hyperliquid against Binance, else Bybit / OKX) and funding spreads that beat the round-trip cost."""
    ts = _as_of(doc)
    rep["candidate_policy"] = _TELEMETRY_CANDIDATE_POLICY
    seen, below, skipped, rows = 0, 0, 0, []
    for key in ("basis_adjusted_spreads", "fallback_basis_adjusted_spreads"):
        for row in doc.get(key) if isinstance(doc.get(key), list) else []:
            seen += 1
            adj = _quant(row.get("adjusted_bp")) if isinstance(row, Mapping) else None
            coin = _clean_label(row.get("coin")) if isinstance(row, Mapping) else None
            cex = _clean_label(row.get("cex_venue") or "binance") if isinstance(row, Mapping) else None
            if adj is None or coin is None or cex is None:
                skipped += 1
            elif abs(adj) <= cfg.carry_round_trip_cost_bp:
                below += 1
            else:
                rows.append((abs(adj), "basis", coin, cex, _ONE))
    for row in doc.get("funding_spreads") if isinstance(doc.get("funding_spreads"), list) else []:
        seen += 1
        coin = _clean_label(row.get("coin")) if isinstance(row, Mapping) else None
        if coin is None or row.get("hl_cap_pin") is True:       # a rate pinned at the venue cap is not a marginal price
            skipped += 1
            continue
        best: Optional[Tuple[Decimal, str]] = None
        for cex in ("bybit", "okx", "binance"):
            leg = row.get(cex) if isinstance(row.get(cex), Mapping) else None
            spread = _quant(leg.get("spread_annualized")) if leg else None
            if spread is not None and (best is None or abs(spread) > best[0]):
                best = (abs(spread), cex)
        if best is None:
            skipped += 1
            continue
        edge = best[0] * _BP * cfg.carry_horizon_days / D(365)    # an annualised fraction, over the carry horizon, in bp
        if edge <= cfg.carry_round_trip_cost_bp:
            below += 1
        else:
            rows.append((edge, "funding", coin, best[1], cfg.carry_horizon_days))
    rows.sort(key=lambda r: (-r[0], r[1], r[2], r[3]))
    kept = rows[:_MAX_LIVE_ROWS]
    ingested = 0
    seen_ids: set = set()
    for edge, kind, coin, cex, horizon in kept:
        if stale or ts is None:
            break
        cand = _live_candidate(coin, f"telemetry_{kind}_{cex}", "TS_BASIS" if kind == "basis" else "TS_FUNDING", edge,
                               cfg.carry_round_trip_cost_bp, horizon, ("hyperliquid", cex), origin, ts, cfg)
        if cand is None:
            skipped += 1
            continue
        key = (cand["desk_id"], coin)
        if key in seen_ids:                                     # one row per coin per leg venue: the stronger one came first
            continue
        seen_ids.add(key)
        cands.append(cand)
        ingested += 1
    rep.update(candidate_rows_seen=seen, rows_below_round_trip_cost=below, rows_skipped_invalid=skipped,
               rows_over_cap=max(len(rows) - len(kept), 0), candidates_ingested=ingested)


def _notes_for(name: str, doc: Mapping[str, Any]) -> Dict[str, Any]:
    """Counts and statuses only: what a non-candidate snapshot says about itself, for the audit trail."""
    def count(value: Any) -> Optional[int]:
        return len(value) if isinstance(value, (list, dict)) else None

    def label(value: Any) -> Optional[str]:
        return _clean_label(value)
    summ = doc.get("summary") if isinstance(doc.get("summary"), Mapping) else {}
    if name == "oev_oracle.json":
        return {"status": label(summ.get("status")), "assets_monitored": summ.get("assets_monitored") if type(summ.get("assets_monitored")) is int else None,
                "crit_assets": count(summ.get("crit_assets")), "viable_opportunities": summ.get("viable_opportunities")
                if type(summ.get("viable_opportunities")) is int else None, "candidate_rows": count(doc.get("oev_opportunities")),
                "candidate_policy": "an OEV opportunity needs a liquidation target and a bid budget; none is turned into a flat-notional candidate"}
    if name in ("weather_markets.json",):
        return {"markets": count(doc.get("markets")), "model_flagged_trades": count(doc.get("actionable_trades")),
                "candidate_policy": "prediction-market stakes rest on an unvalidated forecast probability: context only, never a candidate"}
    if name == "hl_kalman_statarb.json":
        verdict = doc.get("verdict") if isinstance(doc.get("verdict"), Mapping) else {}
        return {"edge_status": label(verdict.get("edge_status")), "passes": verdict.get("edge_status") == "PASSES_DEV_BAR_FORWARD_ONLY",
                "candidate_policy": "a research verdict gates its own engine and creates no candidate"}
    if name == "meme_m7_m10_expansion.json":
        return {"modules_built": summ.get("modules_built") if type(summ.get("modules_built")) is int else None,
                "pending_live_feeds": summ.get("pending_live_feeds_count") if type(summ.get("pending_live_feeds_count")) is int else None,
                "candidate_policy": "provenance and context only"}
    srcs = doc.get("sources") if isinstance(doc.get("sources"), Mapping) else {}
    ok = sum(1 for r in srcs.values() if isinstance(r, Mapping) and r.get("status") == "OK")
    return {"status": label(doc.get("status")), "sources_ok": ok, "sources_total": len(srcs), "candidate_policy": "provenance and context only"}


def _load_live_sources(root: Optional[Path], now: int, cfg: BridgeConfig, cands: List[Dict[str, Any]], notes: Dict[str, Any],
                       fixtures: set, origins: Mapping[str, str]) -> List[Dict[str, Any]]:
    """Read the LIVE_SOURCES snapshots under the same strict rules as SOURCES (shape, seal, age) and classify each one's origin."""
    rows: List[Dict[str, Any]] = []
    for name, kind, schema, role, recorder_key, self_declares in LIVE_SOURCES:
        rec: Dict[str, Any] = {"name": name, "kind": kind, "role": role, "status": "ABSENT", "integrity_verified": False, "data_origin": None,
                               "evidence_class": None, "origin_basis": None, "as_of_ms": None, "age_ms": None, "candidates_ingested": 0}
        doc = _read_strict_json(root / name) if root is not None else None
        if doc is None and root is not None and (root / name).exists():
            rec["status"] = "INVALID"
        elif doc is not None:
            if not (isinstance(doc, dict) and doc.get("schema") == schema and doc.get("live_order_capable") is not True
                    and doc.get("paper_shadow_only", True) is True):
                rec["status"] = "INVALID"
            elif not _seal_ok(doc):
                rec["status"] = "UNVERIFIED"                    # tampered, or sealed some other way: not used at all
            else:
                rec["integrity_verified"] = True
                ts = _as_of(doc)
                stale = ts is None or now - ts > cfg.max_age_ms or ts > now + cfg.max_age_ms
                origin, why = _classify_origin(name, doc, recorder_key, self_declares, fixtures, origins)
                rec.update(as_of_ms=ts, age_ms=None if ts is None else now - ts, status="STALE" if stale else "LOADED", data_origin=origin,
                           evidence_class=_evidence_class(origin), origin_basis=why)
                if role == "candidates":
                    _ingest_telemetry_spine(doc, origin, stale, cfg, cands, rec)
                else:
                    rec["notes"] = _notes_for(name, doc)
                    notes[name[:-5]] = rec["notes"]
        rows.append(rec)
    return rows


@_exact
def load_state_sources(state_dir: Any = None, *, now_ms: int, config: Optional[BridgeConfig] = None) -> Dict[str, Any]:
    """Read every available snapshot read-only and return ``{candidates, context, sources, notes}``. Absent files are reported, not faked."""
    cfg = config or BridgeConfig()
    now = _ms(now_ms, "now_ms")
    root = resolve_state_dir(state_dir)
    cands: List[Dict[str, Any]] = []
    ctx = empty_context()
    notes: Dict[str, Any] = {}
    sources: List[Dict[str, Any]] = []
    fixtures: set = set()
    upstreams: Dict[str, Any] = {}
    origins: Dict[str, str] = {}
    for name, kind, schema in SOURCES:
        rec: Dict[str, Any] = {"name": name, "kind": kind, "status": "ABSENT", "integrity_verified": False, "data_origin": None,
                               "as_of_ms": None, "age_ms": None, "candidates_ingested": 0}
        doc = _read_strict_json(root / name) if root is not None else None
        if doc is None and root is not None and (root / name).exists():
            rec["status"] = "INVALID"
        elif doc is not None:
            ok_shape = (isinstance(doc, dict) and doc.get("schema") == schema and doc.get("live_order_capable") is not True
                        and doc.get("paper_shadow_only", True) is True)
            if not ok_shape:
                rec["status"] = "INVALID"
            elif not _seal_ok(doc):
                rec["integrity_verified"], rec["status"] = False, "UNVERIFIED"  # tampered or unsealed: not used at all
            else:
                rec["integrity_verified"] = True
                ts = _as_of(doc)
                stale = ts is None or now - ts > cfg.max_age_ms or ts > now + cfg.max_age_ms
                rec.update(as_of_ms=ts, age_ms=None if ts is None else now - ts, status="STALE" if stale else "LOADED")
                if name == "intel_summary.json":
                    lp = doc.get("live_provenance") if isinstance(doc.get("live_provenance"), Mapping) else {}
                    fixtures = {str(f) for f in (lp.get("simulated_fixture_feeds") or []) if isinstance(f, str)}
                    upstreams = doc.get("upstreams") if isinstance(doc.get("upstreams"), dict) else {}
                if kind == "SIMULATED_FIXTURE" or name[:-5] in fixtures:
                    origin = "offline_sample"
                elif name in _FIXTURE_DEFAULT_DESKS:
                    # fail closed: without positive evidence that the intel summary treats this desk as live, it is a fixture
                    up = upstreams.get(name[:-5])
                    live = (isinstance(up, dict) and up.get("status") not in (None, "SIMULATED") and up.get("origin") != "offline_fixture"
                            and up.get("integrity") == "VERIFIED")
                    origin = "local_verified" if live else "offline_sample"
                else:
                    recorder = origins.get(_RECORDER_KEY.get(name, ""))
                    declared = doc.get("data_origin") if doc.get("data_origin") in DATA_ORIGINS else None
                    origin = recorder or declared or "local_verified"
                rec["data_origin"] = origin
                before = len(cands)
                _ingest(name, doc, origin=origin, verified=True, stale=stale, cfg=cfg, cands=cands, ctx=ctx, notes=notes)
                rec["candidates_ingested"] = len(cands) - before
                if name == "venue_measurements.json":
                    origins = dict(notes.get("recorders_provenance", {}))
        sources.append(rec)
    live_sources = _load_live_sources(root, now, cfg, cands, notes, fixtures, origins)
    return {"candidates": cands, "context": ctx, "sources": sources, "notes": notes,
            "state_present": root is not None, "live_sources": live_sources}


# ---------------------------------------------------------------------------
# Snapshot assembly and verification
# ---------------------------------------------------------------------------
@_exact
def build_cross_desk_bridge_snapshot(*, candidates: Optional[Iterable[Any]] = None, context: Optional[Mapping[str, Any]] = None,
                                     config: Optional[Mapping[str, Any]] = None, state_dir: Any = None, now_ms: Optional[int] = None,
                                     load_state: bool = True) -> Dict[str, Any]:
    """Fuse on-disk desk snapshots plus any injected candidates into one sealed, viewer-safe, shadow-only decision plan."""
    now = _ms(int(time.time_ns() // 1_000_000) if now_ms is None else now_ms, "now_ms")
    cfg = _cfg(config)
    loaded = load_state_sources(state_dir, now_ms=now, config=cfg) if load_state else {
        "candidates": [], "context": empty_context(), "sources": [], "notes": {}, "state_present": False, "live_sources": []}
    ctx = merge_contexts(loaded["context"], context or {})
    all_candidates = list(loaded["candidates"]) + list(candidates or [])
    decisions = fuse_candidates(all_candidates, as_of_ms=now, context=ctx, config=cfg)
    prefix = decision_sha256(decisions)
    live_by_origin = {e["evidence_class"] for e in decisions["live_actionable_queue"]}
    doc: Dict[str, Any] = {
        "schema": SCHEMA, "wave": WAVE, "generated_at_ms": now, "execution_mode": EXECUTION_MODE, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "viewer_safe": True, "hard_lines_1_5_clean": True, "three_plane_isolated": True,
        "edition_scope": EDITION_SCOPE, "terminal_edition_visible": False,
        "honesty": {"queue_means": "would be actionable only after the owner connects and arms an account; this module sends nothing",
                    "fixtures_in_live_queue": "SIMULATED_FIXTURE" in live_by_origin, "assumptions": dict(_ASSUMPTIONS),
                    "research_verdicts_are_gates_not_signals": True, "vetoes_apply_whatever_their_origin": True},
        "config": cfg.to_wire(),
        "sources": loaded["sources"], "state_present": loaded["state_present"],
        "live_ingestion": _live_ingestion(loaded, decisions),
        "context_summary": _context_summary(ctx, loaded["notes"]),
        **decisions,
        "causality": {"visible_rule": "ts_ms <= as_of_ms", "prefix_sha256": prefix, "proof_function": "prove_causal_prefix"},
        "prefix_sha256": prefix}
    doc = _to_json_clean(doc)  # JSON-native: decimals are strings, so json.dumps works and a round trip still verifies
    _assert_viewer_safe(doc)
    doc["snapshot_sha256"] = compute_snapshot_sha256(doc)
    return doc


def _live_ingestion(loaded: Mapping[str, Any], decisions: Mapping[str, Any]) -> Dict[str, Any]:
    """Wave 45-A audit block: where each snapshot's evidence class came from, how many candidates are live-origin, and (when the live
    queue is empty) exactly which constitutional veto keeps each of them out. It reads the decisions; it never changes one."""
    rows = [dict(r) for r in loaded.get("live_sources", [])]
    for r in loaded["sources"]:
        if r["name"] == "usd_rate_map.json" and r["data_origin"] is not None:      # the R1 snapshot is a SOURCES file; shown here with the rest
            rows.insert(0, {**r, "role": "candidates", "evidence_class": _evidence_class(r["data_origin"]),
                            "origin_basis": "venue_measurements recorder provenance r1_usd_rate_map, else the snapshot's own declaration"})
    queued = decisions["live_actionable_queue"] + decisions["shadow_model_queue"]
    visible = queued + [r for r in decisions["rejected"] if r.get("data_origin") in DATA_ORIGINS]
    by_class: Dict[str, int] = {}
    for e in visible:
        cls = _evidence_class(e["data_origin"])
        by_class[cls] = by_class.get(cls, 0) + 1
    blocked: Dict[str, int] = {}
    for r in decisions["rejected"]:
        if r.get("data_origin") in LIVE_ELIGIBLE_ORIGINS:
            key = "+".join(sorted(r["reason_codes"]))
            blocked[key] = blocked.get(key, 0) + 1
    live_count = len(decisions["live_actionable_queue"])
    why_empty: List[str] = []
    if live_count == 0:
        if blocked:
            why_empty.append("every live-origin candidate was stopped by a veto (see live_origin_rejections)")
        if not blocked and not by_class.get("LIVE_MEASUREMENT") and not by_class.get("LOCAL_VERIFIED"):
            why_empty.append("no live-origin or locally verified candidate is visible: simulated fixtures are quarantined and nothing else qualified")
    return {
        "policy": "origin classes come from sealed snapshots only; a fixture, an offline snapshot or an unverified seal never reaches the live queue",
        "sources": rows,
        "visible_candidates_by_evidence_class": {k: by_class[k] for k in sorted(by_class)},
        "fixtures_in_live_queue": any(e["data_origin"] == "offline_sample" for e in decisions["live_actionable_queue"]),
        "live_origin_rejections": {k: blocked[k] for k in sorted(blocked)},
        "live_queue_empty_because": why_empty,
        "center_book_note": ("the Center Book crosses opposite LONG and SHORT live-origin theses on one underlying; delta-neutral "
                             "candidates are never netted"),
    }


def _context_summary(ctx: Mapping[str, Any], notes: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "o4_active_symbols": sorted(s for s, r in ctx["o4"].items() if r["active"]),
        "o2_active_symbols": sorted(s for s, r in ctx["o2"].items() if r["active"]),
        "h1_veto_symbols": sorted(s for s, v in ctx["h1_wash"].items() if v >= D(60)),
        "h2_veto_symbols": sorted(s for s, v in ctx["h2_bundler"].items() if v > D(25)),
        "meme_shield_deny": list(ctx["meme_shield_deny"]), "blacklist": list(ctx["blacklist"]), "c14_exit": list(ctx["c14_exit"]),
        "box_stress_multiplier": ctx["box_stress_multiplier"], "regime": dict(ctx["regime"]), "rates": dict(ctx["rates"]),
        "posture": dict(ctx["posture"]), "venue_guards": {"hard_blocked": sorted(set(ctx["venue_guards"]["hard_blocked"]) | HARD_BLOCKED_VENUES),
                                                          "demo_only": sorted(set(ctx["venue_guards"]["demo_only"]) | DEMO_ONLY_VENUES)},
        "coupling_boosts": len(ctx["couplings"]), "research_verdicts": {k: dict(v) for k, v in sorted(ctx["research_verdicts"].items())},
        "notes": {k: notes[k] for k in sorted(notes)}}


def verify_cross_desk_bridge_snapshot(doc: Any) -> bool:
    """True only for an untampered snapshot of this schema whose queues obey every invariant. Never raises."""
    try:
        if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
            return False
        if (doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False or doc.get("viewer_safe") is not True
                or doc.get("execution_mode") != EXECUTION_MODE or doc.get("edition_scope") != EDITION_SCOPE
                or doc.get("terminal_edition_visible") is not False or doc.get("hard_lines_1_5_clean") is not True
                or doc.get("three_plane_isolated") is not True):
            return False
        claimed = doc.get("snapshot_sha256")
        if not isinstance(claimed, str) or len(claimed) != 64 or not hmac.compare_digest(claimed, compute_snapshot_sha256(doc)):
            return False
        prefix = doc.get("prefix_sha256")
        if not isinstance(prefix, str) or not hmac.compare_digest(prefix, decision_sha256(doc)):
            return False
        if doc.get("causality", {}).get("prefix_sha256") != prefix:
            return False
        live, shadow = doc["live_actionable_queue"], doc["shadow_model_queue"]
        for queue, name in ((live, "LIVE_ACTIONABLE"), (shadow, "SHADOW_MODEL")):
            for e in queue:
                if e.get("queue") != name or e.get("order_capable") is not False or e.get("requires_owner_approval") is not True:
                    return False
                if _names_drift(e.get("venue"), e.get("symbol")) or e.get("tier_name") not in TIER_ORDER:
                    return False
        for e in live:
            if (e.get("data_origin") not in LIVE_ELIGIBLE_ORIGINS or e.get("provenance_verified") is not True or e.get("shadow_reasons")
                    or e.get("execution_state") != "PAPER_SHADOW_ONLY" or _is_demo_only(e.get("venue", ""))
                    or e.get("evidence_class") == "SIMULATED_FIXTURE"):
                return False
        if any(e.get("execution_state") == "PAPER_SHADOW_ONLY" and _is_demo_only(e.get("venue", "")) for e in shadow):
            return False
        s = doc["summary"]
        if (s.get("live_actionable_count") != len(live) or s.get("shadow_model_count") != len(shadow)
                or s.get("rejected_count") != len(doc["rejected"]) or s.get("live_order_count") != 0):
            return False
        ids = [e["candidate_id"] for e in live + shadow]
        if len(ids) != len(set(ids)):
            return False
        for tier, rec in doc["tiers"].items():
            if tier not in TIER_ORDER or rec["live_actionable_ids"] != [e["candidate_id"] for e in live if e["tier_name"] == tier]:
                return False
        _assert_viewer_safe(doc)
        return True
    except Exception:  # noqa: BLE001 - verification must fail closed, never raise
        return False


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Wave 40-J cross-desk alpha bridge (read-only, paper/shadow only; prints, never writes)")
    ap.add_argument("--state-dir", default=None, help="read-only state directory (default: discovered)")
    ap.add_argument("--now-ms", type=int, default=None, help="decision clock in epoch ms (default: wall clock)")
    args = ap.parse_args(argv)
    doc = build_cross_desk_bridge_snapshot(state_dir=args.state_dir, now_ms=args.now_ms)
    print(canonical_json({"verified": verify_cross_desk_bridge_snapshot(doc), "summary": doc["summary"],
                          "snapshot_sha256": doc["snapshot_sha256"]}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

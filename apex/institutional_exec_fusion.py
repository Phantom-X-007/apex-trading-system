"""Institutional execution & microstructure fusion overlay (Wave 28-B, Lane A).

Pure offline / paper-shadow research overlay: ``PAPER_SHADOW_ONLY = True``,
``LIVE_ORDER_CAPABLE = False``. It imports nothing from ``apex.live`` (or any
other APEX module at import time), performs no I/O, reads no wall clock and
uses exact ``Decimal`` arithmetic. Every clock is a UTC epoch millisecond
supplied by the caller (``now_ms``); telemetry timestamps are the instant each
source became available.

Inputs (all public or APEX-own; customer orders and funds are never visible)
---------------------------------------------------------------------------
* ``gex_state`` - dealer GEX / zero-gamma flip from ``apex.vol_surface_engine``
  (``ts_ms``, ``spot_usd``, ``regime``, ``total_net_gex_usd``,
  ``zero_gamma_flip_px``). The engine's regime must agree with the sign of net
  GEX (>0 POSITIVE_GAMMA_PIN, <0 NEGATIVE_GAMMA_ACCEL, =0 NEUTRAL_GAMMA).
* ``liq_magnet_state`` - O2 liquidation magnets from
  ``apex.liq_desk.cascade_and_radar`` (``ts_ms`` and the distance, as a
  fraction of mark, to the nearest dense LONG cluster below and SHORT cluster
  above; ``None`` when no dense cluster exists).
* ``tca_markout_bp`` - notional-weighted own-fill markout PnL in bp from
  ``apex.tca_microstructure`` (negative = adverse selection; ``None`` = no
  fill has been marked yet, which is neither toxic nor stale).
* ``o4_vetoed_symbols`` - tokens in ``o4_vetoed_tokens`` of the O4 manipulation
  radar (``APEX_SELF_DEFENCE_NO_HOLD``).

Regime (highest priority first) and controls
--------------------------------------------
``O4_MANIPULATION_DEFENCE`` (symbol vetoed) > ``TELEMETRY_STALE_DEFENSIVE``
(any input missing, invalid, non-finite, future-dated, stale or mismatched,
or an unreadable O4 list) > ``TOXIC_FLOW_ADVERSE_SELECTION`` (markout below
``toxic_markout_bp``, default -5) > ``LIQ_MAGNET_PROXIMITY`` (nearest dense
cluster within ``magnet_proximity_frac``) > ``NEGATIVE_GAMMA_ACCELERATOR`` (net
GEX < 0, or |spot - flip| <= ``flip_buffer_frac`` * spot) > ``CALM_POSITIVE_GAMMA``.

Hazards compose: spread multipliers multiply (capped at
``max_spread_multiplier``), clip multipliers take the minimum, and passive ALO
is forced if any of the three market hazards is active. For a magnet at
distance d within proximity p, closeness c = 1 - d/p in [0, 1],
spread = floor + (max - floor) * c and skew = +/- magnet_skew_max_bps * c. The
skew is signed in price terms (positive lifts the reservation price): a
long-liquidation cluster below pulls price DOWN, so the skew is negative and
inventory is tilted away from the cluster's victim side. Skew never touches a
quote that reduces inventory.

O4 and stale telemetry block fresh opens: clip 0, ``block_fresh_opens`` True and
``internal_cross_priority`` False (an untrusted mark must not move PnL between
sleeves), while every hazard leaves risk reductions untouched.

Risk-reduction invariant
------------------------
For ``reduce_only``, ``halt`` or ``flatten`` the controls are the identity:
``force_alo_passive=False``, ``block_fresh_opens=False``,
``clip_size_multiplier=1`` (and spread 1, skew 0, cross priority True). The
regime is still reported for diagnostics. The overlay never delays or blocks a
risk reduction. The hooks that consume these controls additionally key off the
order's or intent's own ``reduce_only`` flag, never off this overlay alone.

Three-Plane Isolation: inputs are scanned for customer-order / customer-fund /
secret keys (:class:`ThreePlaneIsolationError`, key path only) and every
output carries ``three_plane_isolated = True``.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    localcontext,
)

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.institutional_exec_fusion.v1"

CALM_POSITIVE_GAMMA = "CALM_POSITIVE_GAMMA"
NEGATIVE_GAMMA_ACCELERATOR = "NEGATIVE_GAMMA_ACCELERATOR"
LIQ_MAGNET_PROXIMITY = "LIQ_MAGNET_PROXIMITY"
TOXIC_FLOW_ADVERSE_SELECTION = "TOXIC_FLOW_ADVERSE_SELECTION"
O4_MANIPULATION_DEFENCE = "O4_MANIPULATION_DEFENCE"
TELEMETRY_STALE_DEFENSIVE = "TELEMETRY_STALE_DEFENSIVE"
REGIMES = (
    CALM_POSITIVE_GAMMA,
    NEGATIVE_GAMMA_ACCELERATOR,
    LIQ_MAGNET_PROXIMITY,
    TOXIC_FLOW_ADVERSE_SELECTION,
    O4_MANIPULATION_DEFENCE,
    TELEMETRY_STALE_DEFENSIVE,
)

ORDER_TYPE_ALO_POST_ONLY = "ALO_POST_ONLY"
ORDER_TYPE_CROSS_INTERNAL = "CROSS_INTERNAL"
ORDER_TYPE_ADAPTIVE_TWAP = "ADAPTIVE_TWAP"
ORDER_TYPE_IOC_REDUCE_ONLY = "IOC_REDUCE_ONLY"
ORDER_TYPE_DEFER_TOXIC = "DEFER_TOXIC"
ORDER_TYPES = (
    ORDER_TYPE_ALO_POST_ONLY,
    ORDER_TYPE_CROSS_INTERNAL,
    ORDER_TYPE_ADAPTIVE_TWAP,
    ORDER_TYPE_IOC_REDUCE_ONLY,
    ORDER_TYPE_DEFER_TOXIC,
)

# Verified base-tier fee benchmarks (docs/GROUND_TRUTH.md §1.1)
HL_PERP_TAKER_BP = Decimal("4.5")
HL_PERP_MAKER_BP = Decimal("1.5")
HIP3_GROWTH_TAKER_BP = Decimal("0.9")
HIP3_GROWTH_MAKER_BP = Decimal("0.3")
HIP3_STANDARD_TAKER_BP = Decimal("9.0")
HIP3_STANDARD_MAKER_BP = Decimal("3.0")

_D = Decimal
_ZERO, _ONE, _HUNDRED = _D(0), _D(1), _D(100)
_Q6, _Q4 = _D("0.000001"), _D("0.0001")
_MAX_MS = 2**63 - 1
_EXACT = Context(prec=200, traps=[Inexact, InvalidOperation, DivisionByZero, Overflow])
_RATIO = Context(prec=40, rounding=ROUND_HALF_EVEN)
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
_URL = re.compile(r"(?:https?|wss?)://[^\s'\"<>]+", re.IGNORECASE)
_SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,63}")
_QUOTE_SUFFIX = re.compile(r"(?:[-_](?:PERP|SWAP|USD|USDC|USDT))+$")
_KEY_CHARS = re.compile(r"[^a-z0-9]")
_FORBIDDEN_KEYS = frozenset({"token", "cookie", "seed", "jwt"})
_FORBIDDEN_KEY_PARTS = (
    "customer", "clientorder", "clientfund", "clientid", "clientaccount",
    "retailorder", "retailflow", "retailfund", "userorder", "userfund", "userid",
    "privateflow", "privateorder", "privatebook", "privateexecution", "custody",
    "apikey", "apisecret", "privatekey", "privkey", "secret", "credential", "password",
    "passphrase", "mnemonic", "seedphrase", "accesstoken", "refreshtoken", "authtoken",
    "authorization", "sessiontoken", "bearertoken", "signingkey", "walletkey",
)
_GEX_REGIMES = frozenset({"POSITIVE_GAMMA_PIN", "NEGATIVE_GAMMA_ACCEL", "NEUTRAL_GAMMA", "NO_DATA"})
_OVERRIDES = ("FLATTEN", "HALT", "REDUCE_ONLY")
_DIRECTIONS = ("UP", "DOWN", "NONE")
_INVALID_SYMBOL = "INVALID"
_INVALID_FRAME = "INVALID_FRAME"


class ThreePlaneIsolationError(ValueError):
    """A payload carried a customer-order, customer-fund or secret field (key path only)."""


# ---------------------------------------------------------------------------
# Strict scalar helpers
# ---------------------------------------------------------------------------


def _dec(value: object, name: str) -> Decimal:
    """Exact finite Decimal from Decimal/int/str. Floats and bools are refused."""
    if type(value) not in (Decimal, int, str):
        raise ValueError(f"invalid {name}")
    try:
        number = _D(value)
    except (DecimalException, ValueError):
        raise ValueError(f"invalid {name}") from None
    # 60 digits and |exponent| <= 40 keep every product and sum exact in the 200-digit context.
    if not number.is_finite() or len(number.as_tuple().digits) > 60 or (number and abs(number.adjusted()) > 40):
        raise ValueError(f"invalid {name}")
    return number


def _time(value: object, name: str) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_MS:
        raise ValueError(f"invalid {name}")
    return value


def normalize_symbol(value: object) -> str:
    """Upper-case underlying of a market label: ``btc-perp`` and ``BTC/USDC:USDC`` -> ``BTC``.

    Only ``/quote`` and ``-PERP|SWAP|USD|USDC|USDT`` suffixes are removed, so a
    HIP-3 label such as ``xyz:TSLA`` keeps its deployer prefix.
    """
    if type(value) is not str:
        raise ValueError("invalid symbol")
    text = value.strip()
    if text == "*":
        return "*"
    if not _SYMBOL.fullmatch(text) or _ADDRESS.search(text) or _URL.search(text):
        raise ValueError("invalid symbol")
    upper = text.upper()
    return upper.split("/", 1)[0] if "/" in upper else _QUOTE_SUFFIX.sub("", upper)


def _venue_label(value: object) -> str:
    if type(value) is not str:
        raise ValueError("invalid venue")
    text = value.strip()
    if not _SYMBOL.fullmatch(text) or _ADDRESS.search(text) or _URL.search(text):
        raise ValueError("invalid venue")
    return text.lower()


def _quant(value: Decimal, step: Decimal) -> Decimal:
    return value.quantize(step, rounding=ROUND_HALF_EVEN, context=_RATIO)


def _ratio(num: Decimal, den: Decimal) -> Decimal:
    return _RATIO.divide(num, den)


def _dstr(value: Decimal) -> str:
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("non-finite decimal")
        return _dstr(value)
    if isinstance(value, str):
        masked = _URL.sub("<redacted-url>", value)
        return _ADDRESS.sub("<masked-address>", masked)
    if isinstance(value, Mapping):
        out: dict = {}
        for key, item in value.items():
            masked = _json_value(key)
            if masked in out:
                raise ValueError("duplicate key after address masking")
            out[masked] = _json_value(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if value is None or type(value) in (bool, int):
        return value
    raise ValueError("expected JSON-safe exact values")


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("ascii")).hexdigest()


def scan_three_plane(*values: object) -> None:
    """Refuse payloads that expose customer orders/funds or secrets (key path only)."""
    pending: list[tuple[object, str]] = [(value, f"payload[{i}]") for i, value in enumerate(values)]
    seen: set[int] = set()
    while pending:
        value, path = pending.pop()
        if isinstance(value, Mapping):
            if id(value) in seen:
                continue
            seen.add(id(value))
            for key, item in value.items():
                if type(key) is not str:
                    raise ThreePlaneIsolationError(path)
                normalized = _KEY_CHARS.sub("", key.casefold())
                if normalized in _FORBIDDEN_KEYS or any(part in normalized for part in _FORBIDDEN_KEY_PARTS):
                    raise ThreePlaneIsolationError(f"{path}.{key}")
                pending.append((item, f"{path}.{key}"))
        elif isinstance(value, (list, tuple, set, frozenset)):
            if id(value) in seen:
                continue
            seen.add(id(value))
            pending.extend((item, f"{path}[{i}]") for i, item in enumerate(value))


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FusionConfig:
    max_gex_age_ms: int = 60_000
    max_liq_age_ms: int = 30_000
    max_tca_age_ms: int = 300_000
    max_venue_age_ms: int = 60_000
    toxic_markout_bp: Decimal = _D("-5")
    magnet_proximity_frac: Decimal = _D("0.015")
    flip_buffer_frac: Decimal = _D("0.005")
    neg_gamma_spread_mult: Decimal = _D("1.5")
    neg_gamma_clip: Decimal = _D("0.75")
    magnet_spread_floor: Decimal = _D("1.25")
    magnet_spread_max: Decimal = _D("2.0")
    magnet_clip: Decimal = _D("0.5")
    magnet_skew_max_bps: Decimal = _D("10")
    toxic_spread_mult: Decimal = _D("2.0")
    toxic_clip: Decimal = _D("0.5")
    o4_spread_mult: Decimal = _D("3.0")
    stale_spread_mult: Decimal = _D("2.0")
    max_spread_multiplier: Decimal = _D("4.0")
    calm_participation_cap_pct: Decimal = _D("10")
    neg_gamma_participation_cap_pct: Decimal = _D("6")
    magnet_participation_cap_pct: Decimal = _D("4")
    toxic_participation_cap_pct: Decimal = _D("2.5")
    high_shortfall_bp: Decimal = _D("15")
    cascade_heat_threshold: Decimal = _D("65")
    min_internal_cross_ratio: Decimal = _D("0.25")
    hl_cancel_priority_spread_discount: Decimal = _D("0.15")
    hl_cancel_priority_score_bonus: Decimal = _D("12")
    hip3_growth_mode_score_bonus: Decimal = _D("10")
    hip3_standard_fee_penalty: Decimal = _D("18")


def _config(raw: FusionConfig | Mapping | None) -> FusionConfig:
    if raw is None:
        raw = FusionConfig()
    elif isinstance(raw, Mapping):
        try:
            raw = FusionConfig(**raw)
        except TypeError:
            raise ValueError("invalid config") from None
    if not isinstance(raw, FusionConfig):
        raise ValueError("invalid config")
    age_names = ("max_gex_age_ms", "max_liq_age_ms", "max_tca_age_ms", "max_venue_age_ms")
    ages = {name: _time(getattr(raw, name), name) for name in age_names}
    nums = {f.name: _dec(getattr(raw, f.name), f.name) for f in fields(FusionConfig) if f.name not in ages}
    for name in ("neg_gamma_spread_mult", "magnet_spread_floor", "magnet_spread_max", "toxic_spread_mult",
                 "o4_spread_mult", "stale_spread_mult", "max_spread_multiplier"):
        if not _ONE <= nums[name] <= 100:
            raise ValueError(f"invalid {name}")
    for name in ("neg_gamma_clip", "magnet_clip", "toxic_clip"):
        if not _ZERO < nums[name] <= _ONE:
            raise ValueError(f"invalid {name}")
    for name in ("calm_participation_cap_pct", "neg_gamma_participation_cap_pct",
                 "magnet_participation_cap_pct", "toxic_participation_cap_pct"):
        if not _ZERO < nums[name] <= _HUNDRED:
            raise ValueError(f"invalid {name}")
    if (nums["magnet_spread_floor"] > nums["magnet_spread_max"] or nums["toxic_markout_bp"] > 0
            or not _ZERO < nums["magnet_proximity_frac"] <= _ONE or nums["flip_buffer_frac"] < 0
            or not _ZERO <= nums["magnet_skew_max_bps"] <= 1_000
            or nums["high_shortfall_bp"] <= 0 or not _ZERO < nums["cascade_heat_threshold"] <= _HUNDRED
            or not _ZERO < nums["min_internal_cross_ratio"] <= _ONE
            or not _ZERO <= nums["hl_cancel_priority_spread_discount"] < _ONE
            or not _ZERO <= nums["hl_cancel_priority_score_bonus"] <= 50
            or not _ZERO <= nums["hip3_growth_mode_score_bonus"] <= 50
            or not _ZERO <= nums["hip3_standard_fee_penalty"] <= 50):
        raise ValueError("invalid config")
    return replace(raw, **ages, **nums)


@dataclass(frozen=True)
class VenueExecutionProfile:
    """Offline execution profile for venue routing score (HL cancel-priority & HIP-3 growth mode)."""

    venue: str
    taker_fee_bp: Decimal
    maker_fee_bp: Decimal
    quoted_half_spread_bp: Decimal = _D("1")
    depth_usd: Decimal = _D("100000")
    latency_ms: int = 50
    health: str = "up"
    hl_cancel_priority: bool = False
    is_hip3: bool = False
    hip3_growth_mode: bool = False
    ts_ms: int | None = None


def _derive_order_type(
    *,
    risk_reduction_override: bool,
    block_fresh_opens: bool,
    force_alo_passive: bool,
    internal_cross_priority: bool,
    internal_cross_ratio: Decimal,
    min_cross_ratio: Decimal = _D("0.25"),
) -> str:
    if risk_reduction_override:
        return ORDER_TYPE_IOC_REDUCE_ONLY
    if block_fresh_opens:
        return ORDER_TYPE_DEFER_TOXIC
    if internal_cross_priority and internal_cross_ratio >= min_cross_ratio:
        return ORDER_TYPE_CROSS_INTERNAL
    if force_alo_passive:
        return ORDER_TYPE_ALO_POST_ONLY
    return ORDER_TYPE_ADAPTIVE_TWAP


# ---------------------------------------------------------------------------
# Controls
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FusionControls:
    """Deterministic exact-Decimal execution controls & unified directive for one market and instant."""

    symbol: str
    now_ms: int
    regime: str
    spread_multiplier: Decimal
    inventory_skew_bps: Decimal
    clip_size_multiplier: Decimal
    force_alo_passive: bool
    internal_cross_priority: bool
    block_fresh_opens: bool
    risk_reduction_override: bool = False
    override_reason: str | None = None
    magnet_direction: str = "NONE"
    hazards: tuple = ()
    reasons: tuple = ()
    diagnostics: tuple = ()
    three_plane_isolated: bool = True
    schema: str = SCHEMA
    paper_shadow_only: bool = PAPER_SHADOW_ONLY
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    optimal_order_type: str = ""
    participation_cap_pct: Decimal | None = None
    optimal_spread_bps: Decimal | None = None
    tca_shortfall_forecast_bp: Decimal | None = None
    internal_cross_ratio: Decimal = _ZERO
    venue_routing_score: Decimal | None = None
    venue_routing_scores: tuple = ()

    def __post_init__(self) -> None:
        if self.optimal_order_type == "" and all(
            type(f) is bool for f in (
                self.risk_reduction_override, self.block_fresh_opens,
                self.force_alo_passive, self.internal_cross_priority,
            )
        ) and type(self.internal_cross_ratio) is Decimal and self.internal_cross_ratio.is_finite():
            object.__setattr__(
                self,
                "optimal_order_type",
                _derive_order_type(
                    risk_reduction_override=self.risk_reduction_override,
                    block_fresh_opens=self.block_fresh_opens,
                    force_alo_passive=self.force_alo_passive,
                    internal_cross_priority=self.internal_cross_priority,
                    internal_cross_ratio=self.internal_cross_ratio,
                ),
            )
        if self.participation_cap_pct is None and all(
            type(f) is bool for f in (self.risk_reduction_override, self.block_fresh_opens)
        ) and type(self.clip_size_multiplier) is Decimal and self.clip_size_multiplier.is_finite():
            if self.risk_reduction_override:
                cap = _HUNDRED
            elif self.block_fresh_opens:
                cap = _ZERO
            else:
                cap = _quant(_D("10") * self.clip_size_multiplier, _Q4)
            object.__setattr__(self, "participation_cap_pct", cap)
        _validate_controls(self)

    def to_row(self) -> dict:
        """Viewer-safe JSON row (decimal strings, masked addresses/URLs, content digest)."""
        body = _json_value({
            "schema": self.schema, "symbol": self.symbol, "now_ms": self.now_ms, "regime": self.regime,
            "spread_multiplier": self.spread_multiplier, "inventory_skew_bps": self.inventory_skew_bps,
            "clip_size_multiplier": self.clip_size_multiplier, "force_alo_passive": self.force_alo_passive,
            "internal_cross_priority": self.internal_cross_priority,
            "block_fresh_opens": self.block_fresh_opens,
            "risk_reduction_override": self.risk_reduction_override,
            "override_reason": self.override_reason, "magnet_direction": self.magnet_direction,
            "optimal_order_type": self.optimal_order_type,
            "participation_cap_pct": self.participation_cap_pct,
            "optimal_spread_bps": self.optimal_spread_bps,
            "tca_shortfall_forecast_bp": self.tca_shortfall_forecast_bp,
            "internal_cross_ratio": self.internal_cross_ratio,
            "venue_routing_score": self.venue_routing_score,
            "venue_routing_scores": [{"venue": v, "score": s} for v, s in self.venue_routing_scores],
            "hazards": list(self.hazards), "reasons": list(self.reasons),
            "diagnostics": {key: value for key, value in self.diagnostics},
            "three_plane_isolated": self.three_plane_isolated,
            "paper_shadow_only": self.paper_shadow_only, "live_order_capable": self.live_order_capable,
        })
        return dict(body, controls_sha256=_sha256(body))

    @property
    def controls_sha256(self) -> str:
        return self.to_row()["controls_sha256"]

    @classmethod
    def from_mapping(cls, raw: Mapping) -> FusionControls:
        """Rebuild controls from :meth:`to_row` output (or the same fields with Decimals)."""
        names = {f.name for f in fields(cls)}
        data = {key: value for key, value in raw.items() if key in names}
        for name in ("spread_multiplier", "inventory_skew_bps", "clip_size_multiplier"):
            data[name] = _dec(data.get(name), name)
        if "participation_cap_pct" in data and data["participation_cap_pct"] is not None:
            data["participation_cap_pct"] = _dec(data["participation_cap_pct"], "participation_cap_pct")
        for opt_name in ("optimal_spread_bps", "tca_shortfall_forecast_bp", "venue_routing_score"):
            if opt_name in data and data[opt_name] is not None:
                data[opt_name] = _dec(data[opt_name], opt_name)
        if "internal_cross_ratio" in data:
            data["internal_cross_ratio"] = _dec(data["internal_cross_ratio"], "internal_cross_ratio")
        if "venue_routing_scores" in data:
            raw_scores = data["venue_routing_scores"]
            if not isinstance(raw_scores, (list, tuple)):
                raise ValueError("invalid venue_routing_scores")
            parsed_scores = []
            for item in raw_scores:
                if isinstance(item, Mapping):
                    parsed_scores.append((_venue_label(item.get("venue")), _dec(item.get("score"), "score")))
                elif isinstance(item, (list, tuple)) and len(item) == 2:
                    parsed_scores.append((_venue_label(item[0]), _dec(item[1], "score")))
                else:
                    raise ValueError("invalid venue_routing_scores item")
            data["venue_routing_scores"] = tuple(parsed_scores)
        for name in ("hazards", "reasons"):
            data[name] = tuple(data.get(name, ()))
        diagnostics = data.get("diagnostics", ())
        data["diagnostics"] = tuple(sorted(diagnostics.items())) if isinstance(diagnostics, Mapping) else tuple(diagnostics)
        controls = cls(**data)
        claimed = raw.get("controls_sha256")
        if claimed is not None and (type(claimed) is not str
                                    or not hmac.compare_digest(claimed, controls.controls_sha256)):
            raise ValueError("controls digest mismatch")
        return controls


def _validate_controls(c: FusionControls) -> None:
    if type(c.symbol) is not str or (c.symbol != "*" and (
            not _SYMBOL.fullmatch(c.symbol) or _ADDRESS.search(c.symbol) or _URL.search(c.symbol))):
        raise ValueError("invalid symbol")
    _time(c.now_ms, "now_ms")
    if c.regime not in REGIMES:
        raise ValueError("invalid regime")
    spread, skew, clip = (_dec(getattr(c, n), n) for n in
                          ("spread_multiplier", "inventory_skew_bps", "clip_size_multiplier"))
    if not (type(c.spread_multiplier) is type(c.inventory_skew_bps) is type(c.clip_size_multiplier) is Decimal):
        raise ValueError("controls must be exact Decimals")
    if not _ONE <= spread <= 100 or abs(skew) > 10_000 or not _ZERO <= clip <= _ONE:
        raise ValueError("control out of range")
    flags = (c.force_alo_passive, c.internal_cross_priority, c.block_fresh_opens, c.risk_reduction_override,
             c.three_plane_isolated, c.paper_shadow_only, c.live_order_capable)
    if any(type(flag) is not bool for flag in flags):
        raise ValueError("control flags must be bool")
    if c.three_plane_isolated is not True or c.paper_shadow_only is not True or c.live_order_capable is not False:
        raise ValueError("fusion controls are paper-only and three-plane isolated")
    if c.schema != SCHEMA:
        raise ValueError("invalid schema")
    if c.magnet_direction not in _DIRECTIONS:
        raise ValueError("invalid magnet_direction")
    if c.override_reason is not None and c.override_reason not in _OVERRIDES:
        raise ValueError("invalid override_reason")
    if c.risk_reduction_override != (c.override_reason is not None):
        raise ValueError("override flag and reason disagree")
    if c.block_fresh_opens != (clip == 0):
        raise ValueError("block_fresh_opens must equal a zero clip")
    if not c.internal_cross_priority and not c.block_fresh_opens:
        raise ValueError("disabling internal crossing requires blocking fresh opens")
    if c.risk_reduction_override and (c.force_alo_passive or c.block_fresh_opens or clip != _ONE):
        raise ValueError("risk reductions are never delayed or blocked")
    if type(c.optimal_order_type) is not str or c.optimal_order_type not in ORDER_TYPES:
        raise ValueError("invalid optimal_order_type")
    if type(c.participation_cap_pct) is not Decimal or not _ZERO <= _dec(c.participation_cap_pct, "participation_cap_pct") <= _HUNDRED:
        raise ValueError("invalid participation_cap_pct")
    if c.risk_reduction_override and (
            c.optimal_order_type != ORDER_TYPE_IOC_REDUCE_ONLY or c.participation_cap_pct != _HUNDRED):
        raise ValueError("risk reductions must emit IOC_REDUCE_ONLY with uncapped participation")
    if c.block_fresh_opens and (c.optimal_order_type != ORDER_TYPE_DEFER_TOXIC or c.participation_cap_pct != _ZERO):
        raise ValueError("blocked opens must emit DEFER_TOXIC with zero participation")
    if not c.block_fresh_opens and not c.risk_reduction_override and c.optimal_order_type in (
            ORDER_TYPE_IOC_REDUCE_ONLY, ORDER_TYPE_DEFER_TOXIC):
        raise ValueError("invalid order type for non-blocked opening controls")
    if c.optimal_spread_bps is not None:
        if type(c.optimal_spread_bps) is not Decimal or not _ZERO <= _dec(c.optimal_spread_bps, "optimal_spread_bps") <= 100_000:
            raise ValueError("invalid optimal_spread_bps")
    if c.tca_shortfall_forecast_bp is not None:
        if type(c.tca_shortfall_forecast_bp) is not Decimal or abs(_dec(c.tca_shortfall_forecast_bp, "tca_shortfall_forecast_bp")) > 100_000:
            raise ValueError("invalid tca_shortfall_forecast_bp")
    if type(c.internal_cross_ratio) is not Decimal or not _ZERO <= _dec(c.internal_cross_ratio, "internal_cross_ratio") <= _ONE:
        raise ValueError("invalid internal_cross_ratio")
    if c.venue_routing_score is not None:
        if type(c.venue_routing_score) is not Decimal or not _ZERO <= _dec(c.venue_routing_score, "venue_routing_score") <= _HUNDRED:
            raise ValueError("invalid venue_routing_score")
    if not isinstance(c.venue_routing_scores, tuple):
        raise ValueError("invalid venue_routing_scores")
    for item in c.venue_routing_scores:
        if (not isinstance(item, tuple) or len(item) != 2 or type(item[0]) is not str
                or type(item[1]) is not Decimal or not _ZERO <= _dec(item[1], "venue_routing_score") <= _HUNDRED):
            raise ValueError("invalid venue_routing_scores")
        _venue_label(item[0])
    for name in ("hazards", "reasons"):
        value = getattr(c, name)
        if not isinstance(value, tuple) or any(type(item) is not str for item in value):
            raise ValueError(f"invalid {name}")
    if not isinstance(c.diagnostics, tuple) or any(
            not isinstance(pair, tuple) or len(pair) != 2 or type(pair[0]) is not str
            or not (pair[1] is None or type(pair[1]) is str) for pair in c.diagnostics):
        raise ValueError("invalid diagnostics")


def _controls(
    sym: str, now: int, regime: str, spread: Decimal, skew: Decimal, clip: Decimal, *,
    alo: bool, cross: bool, block: bool, override: str | None, direction: str,
    hazards: Sequence[str], reasons: Sequence[str], diagnostics: Sequence,
    order_type: str = "", participation_cap_pct: Decimal | None = None,
    optimal_spread_bps: Decimal | None = None, tca_shortfall_forecast_bp: Decimal | None = None,
    internal_cross_ratio: Decimal = _ZERO, venue_routing_score: Decimal | None = None,
    venue_routing_scores: Sequence[tuple[str, Decimal]] = (),
) -> FusionControls:
    skew = _quant(skew, _Q4)
    cap = None if participation_cap_pct is None else _quant(participation_cap_pct, _Q4)
    opt_spread = None if optimal_spread_bps is None else _quant(optimal_spread_bps, _Q4)
    shortfall = None if tca_shortfall_forecast_bp is None else _quant(tca_shortfall_forecast_bp, _Q4)
    cross_ratio = _quant(internal_cross_ratio, _Q6)
    v_score = None if venue_routing_score is None else _quant(venue_routing_score, _Q4)
    v_scores = tuple((v, _quant(s, _Q4)) for v, s in venue_routing_scores)
    return FusionControls(
        sym, now, regime, _quant(spread, _Q6), skew.copy_abs() if skew.is_zero() else skew,
        _quant(clip, _Q6), alo, cross, block, override is not None, override, direction,
        tuple(hazards), tuple(reasons), tuple(sorted(diagnostics, key=lambda pair: pair[0])),
        optimal_order_type=order_type,
        participation_cap_pct=cap,
        optimal_spread_bps=opt_spread,
        tca_shortfall_forecast_bp=shortfall,
        internal_cross_ratio=cross_ratio,
        venue_routing_score=v_score,
        venue_routing_scores=v_scores,
    )


def defensive_controls(symbol: str, now_ms: int, reason: str = "DEFENSIVE_DEFAULT", *,
                       config: FusionConfig | Mapping | None = None) -> FusionControls:
    """Fail-closed controls: no fresh opens, wide quotes. Risk reductions are unaffected."""
    cfg = _config(config)
    return _controls(normalize_symbol(symbol), _time(now_ms, "now_ms"), TELEMETRY_STALE_DEFENSIVE,
                     cfg.stale_spread_mult, _ZERO, _ZERO, alo=False, cross=False, block=True,
                     override=None, direction="NONE", hazards=("STALE_TELEMETRY",),
                     reasons=(reason,), diagnostics=(), order_type=ORDER_TYPE_DEFER_TOXIC,
                     participation_cap_pct=_ZERO)


def identity_controls(symbol: str, now_ms: int, override_reason: str = "REDUCE_ONLY",
                      regime: str = CALM_POSITIVE_GAMMA) -> FusionControls:
    """Controls that change nothing: used for ``reduce_only`` / ``halt`` / ``flatten`` contexts."""
    return _controls(normalize_symbol(symbol), _time(now_ms, "now_ms"), regime, _ONE, _ZERO, _ONE,
                     alo=False, cross=True, block=False, override=override_reason, direction="NONE",
                     hazards=(), reasons=(f"RISK_REDUCTION_{override_reason}",), diagnostics=(),
                     order_type=ORDER_TYPE_IOC_REDUCE_ONLY, participation_cap_pct=_HUNDRED)


def coerce_fusion_controls(raw: object, *, symbol: str = "*", now_ms: int = 0) -> tuple[FusionControls, bool]:
    """Return ``(controls, valid)``. Anything unusable becomes defensive controls.

    The hooks use this so a corrupt control object can stop fresh opens but can
    never raise on, delay or block a risk reduction.
    """
    try:
        if isinstance(raw, FusionControls):
            _validate_controls(raw)
            return raw, True
        if isinstance(raw, Mapping):
            scan_three_plane(raw)
            return FusionControls.from_mapping(raw), True
    except ThreePlaneIsolationError:
        raise
    except (ValueError, TypeError, DecimalException, AttributeError):
        pass
    try:
        return defensive_controls(symbol, now_ms, "INVALID_FUSION_CONTROLS"), False
    except ValueError:
        return defensive_controls(_INVALID_SYMBOL, 0, "INVALID_FUSION_CONTROLS"), False


def controls_for_market(fusion_ctrl: object, symbol: object, now_ms: int) -> FusionControls:
    """Resolve the controls for one market from a single object or a symbol mapping.

    A single :class:`FusionControls` applies to its own underlying (or to every
    market if its symbol is ``"*"``). A mapping is keyed by underlying with an
    optional ``"*"`` default. A market with no matching controls is defensive.
    """
    try:
        sym = normalize_symbol(symbol)
    except ValueError:
        return defensive_controls(_INVALID_SYMBOL, now_ms, "INVALID_MARKET_SYMBOL")
    if isinstance(fusion_ctrl, Mapping) and not _is_control_row(fusion_ctrl):
        scan_three_plane(fusion_ctrl)
        keyed = {}
        for key, value in fusion_ctrl.items():
            try:
                keyed[normalize_symbol(key)] = value
            except ValueError:
                continue
        chosen = keyed.get(sym, keyed.get("*"))
        if chosen is None:
            return defensive_controls(sym, now_ms, "NO_CONTROLS_FOR_MARKET")
        ctrl, _ = coerce_fusion_controls(chosen, symbol=sym, now_ms=now_ms)
    else:
        ctrl, _ = coerce_fusion_controls(fusion_ctrl, symbol=sym, now_ms=now_ms)
    if ctrl.symbol not in ("*", sym):
        return defensive_controls(sym, now_ms, "CONTROLS_FOR_OTHER_MARKET")
    return ctrl


def _is_control_row(value: Mapping) -> bool:
    return "regime" in value and "spread_multiplier" in value


# ---------------------------------------------------------------------------
# Telemetry readers (return parsed value or None, appending a stale reason)
# ---------------------------------------------------------------------------


def _fresh(state: Mapping, now: int, max_age: int, tag: str, reasons: list) -> bool:
    try:
        ts = _time(state.get("ts_ms"), "ts_ms")
    except ValueError:
        reasons.append(f"{tag}_INVALID")
        return False
    if ts > now:
        reasons.append(f"{tag}_FUTURE")
        return False
    if now - ts > max_age:
        reasons.append(f"{tag}_STALE")
        return False
    return True


def _same_market(state: Mapping, sym: str) -> bool:
    for key in ("symbol", "coin", "asset"):
        if state.get(key) is not None:
            try:
                return normalize_symbol(state[key]) == sym
            except ValueError:
                return False
    return True


def _read_gex(state: object, sym: str, now: int, cfg: FusionConfig, reasons: list) -> dict | None:
    if not isinstance(state, Mapping):
        reasons.append("GEX_MISSING")
        return None
    if not _fresh(state, now, cfg.max_gex_age_ms, "GEX", reasons):
        return None
    try:
        if not _same_market(state, sym):
            raise ValueError("market mismatch")
        spot = _dec(state.get("spot_usd"), "spot_usd")
        net = _dec(state.get("total_net_gex_usd"), "total_net_gex_usd")
        flip_raw = state.get("zero_gamma_flip_px")
        flip = None if flip_raw is None else _dec(flip_raw, "zero_gamma_flip_px")
        regime = state.get("regime")
        if spot <= 0 or (flip is not None and flip <= 0) or regime not in _GEX_REGIMES:
            raise ValueError("invalid gex")
    except ValueError:
        reasons.append("GEX_INVALID")
        return None
    if regime == "NO_DATA":
        reasons.append("GEX_NO_DATA")
        return None
    if regime != ("POSITIVE_GAMMA_PIN" if net > 0 else "NEGATIVE_GAMMA_ACCEL" if net < 0 else "NEUTRAL_GAMMA"):
        reasons.append("GEX_INCONSISTENT")
        return None
    return {"spot": spot, "net": net, "flip": flip}


def _read_liq(state: object, sym: str, now: int, cfg: FusionConfig, reasons: list) -> dict | None:
    if not isinstance(state, Mapping):
        reasons.append("LIQ_MISSING")
        return None
    if not _fresh(state, now, cfg.max_liq_age_ms, "LIQ", reasons):
        return None
    try:
        if not _same_market(state, sym):
            raise ValueError("market mismatch")
        out: dict = {}
        for side, key in (("long", "nearest_dense_long_distance_frac"),
                          ("short", "nearest_dense_short_distance_frac")):
            if key not in state:
                raise ValueError("missing cluster distance")
            raw = state[key]
            out[side] = None if raw is None else _dec(raw, key)
            if out[side] is not None and not _ZERO <= out[side] <= _ONE:
                raise ValueError("distance out of range")
        heat_raw = state.get("cascade_heat_score")
        if heat_raw is not None:
            heat = _dec(heat_raw, "cascade_heat_score")
            if not _ZERO <= heat <= _HUNDRED:
                raise ValueError("cascade_heat_score out of range")
            out["cascade_heat_score"] = heat
        else:
            out["cascade_heat_score"] = None
        dir_raw = state.get("cascade_direction")
        if dir_raw is not None:
            if type(dir_raw) is not str or dir_raw not in _DIRECTIONS:
                raise ValueError("invalid cascade_direction")
            out["cascade_direction"] = dir_raw
        else:
            out["cascade_direction"] = "NONE"
    except ValueError:
        reasons.append("LIQ_INVALID")
        return None
    return out


def _read_tca(markout: object, ts_ms: object, now: int, cfg: FusionConfig, reasons: list) -> Decimal | None:
    """``None`` means no marked fill yet (neutral) or an unusable input (a stale reason is appended)."""
    if markout is None:
        return None
    try:
        value = _dec(markout, "tca_markout_bp")
        if abs(value) > 100_000:
            raise ValueError("markout out of range")
    except ValueError:
        reasons.append("TCA_INVALID")
        return None
    if ts_ms is not None:
        probe: list = []
        if not _fresh({"ts_ms": ts_ms}, now, cfg.max_tca_age_ms, "TCA", probe):
            reasons.extend(probe)
            return None
    return value


def _read_o4(vetoed: object, sym: str, reasons: list) -> bool | None:
    if isinstance(vetoed, (str, bytes, Mapping)) or not isinstance(vetoed, (list, tuple, set, frozenset)):
        reasons.append("O4_INVALID")
        return None
    names = set()
    try:
        for item in vetoed:
            names.add(normalize_symbol(item))
    except ValueError:
        reasons.append("O4_INVALID")
        return None
    return sym in names


# ---------------------------------------------------------------------------
# TCA shortfall forecast, internal cross netting & venue routing scorer
# ---------------------------------------------------------------------------


def forecast_tca_implementation_shortfall_bp(
    order_notional_usd: Decimal | int | str,
    *,
    adv_usd: Decimal | int | str,
    daily_vol_bp: Decimal | int | str,
    half_spread_bp: Decimal | int | str = _D("1"),
    taker_fee_bp: Decimal | int | str = HL_PERP_TAKER_BP,
    maker_fee_bp: Decimal | int | str = HL_PERP_MAKER_BP,
    tca_markout_bp: Decimal | int | str | None = None,
    internal_cross_ratio: Decimal | int | str = _ZERO,
    hl_cancel_priority: bool = False,
    y_coeff: Decimal | int | str = _D("0.6"),
    twap_impact_multiplier: Decimal | int | str = _D("0.5"),
) -> dict[str, Decimal]:
    """Exact-Decimal pre-trade TCA implementation-shortfall forecast in bp by order type."""
    if type(hl_cancel_priority) is not bool:
        raise ValueError("hl_cancel_priority must be bool")
    order_usd = _dec(order_notional_usd, "order_notional_usd")
    adv = _dec(adv_usd, "adv_usd")
    vol = _dec(daily_vol_bp, "daily_vol_bp")
    spread = _dec(half_spread_bp, "half_spread_bp")
    taker_fee = _dec(taker_fee_bp, "taker_fee_bp")
    maker_fee = _dec(maker_fee_bp, "maker_fee_bp")
    cross = _dec(internal_cross_ratio, "internal_cross_ratio")
    y = _dec(y_coeff, "y_coeff")
    twap_mult = _dec(twap_impact_multiplier, "twap_impact_multiplier")
    markout = None if tca_markout_bp is None else _dec(tca_markout_bp, "tca_markout_bp")
    if (order_usd <= 0 or adv <= 0 or vol < 0 or spread < 0 or y < 0
            or not _ZERO <= cross <= _ONE or not _ZERO <= twap_mult <= _ONE
            or abs(taker_fee) > 10_000 or abs(maker_fee) > 10_000
            or (markout is not None and abs(markout) > 100_000)):
        raise ValueError("invalid TCA shortfall forecast inputs")
    with localcontext(_RATIO):
        ext_share = _ONE - cross
        ext_notional = order_usd * ext_share
        impact = _ZERO if ext_notional == 0 else y * vol * (ext_notional / adv).sqrt()
        adverse = _ZERO if (markout is None or markout >= 0) else -markout
        if hl_cancel_priority and adverse > 0:
            adverse = adverse * _D("0.75")
        ioc_bp = (impact + spread + taker_fee) * ext_share
        twap_bp = (impact * twap_mult + spread + taker_fee) * ext_share
        alo_bp = (-spread + maker_fee + adverse) * ext_share
        recommended = min(ioc_bp, twap_bp, alo_bp) if ext_share > 0 else _ZERO
        return {
            "external_share": _quant(ext_share, _Q6),
            "impact_component_bp": _quant(impact, _Q4),
            ORDER_TYPE_CROSS_INTERNAL: _ZERO,
            ORDER_TYPE_IOC_REDUCE_ONLY: _quant(ioc_bp, _Q4),
            ORDER_TYPE_ADAPTIVE_TWAP: _quant(twap_bp, _Q4),
            ORDER_TYPE_ALO_POST_ONLY: _quant(alo_bp, _Q4),
            "recommended_shortfall_bp": _quant(recommended, _Q4),
        }


def compute_internal_cross_netting(
    buy_qty: Decimal | int | str,
    sell_qty: Decimal | int | str,
    *,
    internal_cross_priority: bool = True,
    min_cross_ratio: Decimal | int | str = _D("0.25"),
) -> dict[str, object]:
    """Exact cross-book netting across APEX proprietary sleeves before external routing."""
    if type(internal_cross_priority) is not bool:
        raise ValueError("internal_cross_priority must be bool")
    buy = _dec(buy_qty, "buy_qty")
    sell = _dec(sell_qty, "sell_qty")
    min_ratio = _dec(min_cross_ratio, "min_cross_ratio")
    if buy < 0 or sell < 0 or not _ZERO < min_ratio <= _ONE:
        raise ValueError("invalid internal cross quantities")
    with localcontext(_EXACT):
        gross = buy + sell
        crossed = min(buy, sell) if internal_cross_priority else _ZERO
        net_buy = buy - crossed
        net_sell = sell - crossed
        if net_buy > net_sell:
            net_side, net_qty = "buy", net_buy - net_sell
        elif net_sell > net_buy:
            net_side, net_qty = "sell", net_sell - net_buy
        else:
            net_side, net_qty = "flat", _ZERO
        ratio = _ZERO if gross == 0 else _quant(_ratio(crossed * _D(2), gross), _Q6)
        order_type = ORDER_TYPE_CROSS_INTERNAL if (crossed > 0 and ratio >= min_ratio) else ORDER_TYPE_ADAPTIVE_TWAP
        return {
            "crossed_qty": crossed,
            "net_external_side": net_side,
            "net_external_qty": net_qty,
            "internal_cross_ratio": ratio,
            "order_type": order_type,
        }


def _parse_venue_profile(raw: VenueExecutionProfile | Mapping) -> VenueExecutionProfile:
    if isinstance(raw, Mapping):
        scan_three_plane(raw)
        try:
            raw = VenueExecutionProfile(**raw)
        except TypeError:
            raise ValueError("invalid venue profile") from None
    if not isinstance(raw, VenueExecutionProfile):
        raise ValueError("invalid venue profile")
    venue = _venue_label(raw.venue)
    taker = _dec(raw.taker_fee_bp, "taker_fee_bp")
    maker = _dec(raw.maker_fee_bp, "maker_fee_bp")
    spread = _dec(raw.quoted_half_spread_bp, "quoted_half_spread_bp")
    depth = _dec(raw.depth_usd, "depth_usd")
    latency = _time(raw.latency_ms, "latency_ms")
    if type(raw.health) is not str or not raw.health.strip():
        raise ValueError("invalid venue health")
    if any(type(flag) is not bool for flag in (raw.hl_cancel_priority, raw.is_hip3, raw.hip3_growth_mode)):
        raise ValueError("venue flags must be bool")
    if (abs(taker) > 10_000 or abs(maker) > 10_000 or spread < 0 or spread > 10_000
            or depth < 0 or latency > 600_000):
        raise ValueError("venue profile out of range")
    ts = None if raw.ts_ms is None else _time(raw.ts_ms, "ts_ms")
    return VenueExecutionProfile(
        venue=venue, taker_fee_bp=taker, maker_fee_bp=maker, quoted_half_spread_bp=spread,
        depth_usd=depth, latency_ms=latency, health=raw.health.strip().lower(),
        hl_cancel_priority=raw.hl_cancel_priority, is_hip3=raw.is_hip3,
        hip3_growth_mode=raw.hip3_growth_mode, ts_ms=ts,
    )


def score_venue_routing(
    venues: Sequence[VenueExecutionProfile | Mapping],
    controls: FusionControls | Mapping | None = None,
    *,
    now_ms: int,
    order_notional_usd: Decimal | int | str | None = None,
    reduce_only: bool = False,
    config: FusionConfig | Mapping | None = None,
) -> list[dict]:
    """Score venues deterministically in [0, 100] with HL Cancel-Priority & HIP-3 Growth Mode awareness.

    Risk reductions (``reduce_only`` or control ``risk_reduction_override``) never block degraded venues.
    """
    cfg = _config(config)
    now = _time(now_ms, "now_ms")
    if type(reduce_only) is not bool:
        raise ValueError("reduce_only must be bool")
    if isinstance(venues, (str, bytes, Mapping)) or not isinstance(venues, Sequence):
        raise ValueError("venues must be a sequence")
    scan_three_plane(venues)
    notional = None
    if order_notional_usd is not None:
        notional = _dec(order_notional_usd, "order_notional_usd")
        if notional <= 0:
            raise ValueError("order_notional_usd must be positive")
    ctrl: FusionControls | None = None
    if controls is not None:
        ctrl, valid = coerce_fusion_controls(controls, now_ms=now)
        if not valid and not reduce_only:
            ctrl = defensive_controls("*", now, "INVALID_FUSION_CONTROLS", config=cfg)

    is_reduction = reduce_only or (ctrl is not None and ctrl.risk_reduction_override)
    passive = (not is_reduction) and (ctrl is not None and (
        ctrl.force_alo_passive or ctrl.optimal_order_type == ORDER_TYPE_ALO_POST_ONLY
    ))
    hazard_active = (not is_reduction) and (ctrl is not None and ctrl.regime in (
        NEGATIVE_GAMMA_ACCELERATOR, LIQ_MAGNET_PROXIMITY, TOXIC_FLOW_ADVERSE_SELECTION,
    ))
    blocked = (not is_reduction) and (ctrl is not None and ctrl.block_fresh_opens)

    rows = []
    seen_venues: set[str] = set()
    with localcontext(_RATIO):
        for raw in venues:
            prof = _parse_venue_profile(raw)
            if prof.venue in seen_venues:
                raise ValueError("duplicate venue profile")
            seen_venues.add(prof.venue)
            tags: list[str] = []
            stale_profile = False
            if prof.ts_ms is not None:
                if prof.ts_ms > now or now - prof.ts_ms > cfg.max_venue_age_ms:
                    stale_profile = True
                    tags.append("VENUE_TELEMETRY_STALE")
            if blocked:
                rows.append({
                    "venue": prof.venue, "score": _ZERO, "eligible": False,
                    "effective_fee_bp": prof.maker_fee_bp if passive else prof.taker_fee_bp,
                    "hl_cancel_priority": prof.hl_cancel_priority,
                    "is_hip3": prof.is_hip3, "hip3_growth_mode": prof.hip3_growth_mode,
                    "reasons": ["FUSION_BLOCK_FRESH_OPENS"],
                })
                continue
            unhealthy = prof.health != "up"
            if (unhealthy or stale_profile) and not is_reduction:
                if unhealthy:
                    tags.append("VENUE_UNHEALTHY")
                rows.append({
                    "venue": prof.venue, "score": _ZERO, "eligible": False,
                    "effective_fee_bp": prof.maker_fee_bp if passive else prof.taker_fee_bp,
                    "hl_cancel_priority": prof.hl_cancel_priority,
                    "is_hip3": prof.is_hip3, "hip3_growth_mode": prof.hip3_growth_mode,
                    "reasons": tags,
                })
                continue

            if prof.is_hip3:
                if prof.hip3_growth_mode:
                    eff_fee = prof.maker_fee_bp if passive else prof.taker_fee_bp
                    tags.append("HIP3_GROWTH_MODE_ACTIVE")
                else:
                    eff_fee = max(prof.maker_fee_bp, HIP3_STANDARD_MAKER_BP) if passive else max(
                        prof.taker_fee_bp, HIP3_STANDARD_TAKER_BP
                    )
                    tags.append("HIP3_GROWTH_MODE_OFF_10X_FEE")
            else:
                eff_fee = prof.maker_fee_bp if passive else prof.taker_fee_bp

            score = _HUNDRED
            score -= max(_ZERO, eff_fee) * _D("2")
            score -= prof.quoted_half_spread_bp * _D("1.5")
            score -= min(_D("15"), _D(prof.latency_ms) / _D("20"))
            if notional is not None and prof.depth_usd < notional:
                shortfall_frac = _ONE - (prof.depth_usd / notional)
                score -= min(_D("30"), _D("30") * shortfall_frac)
                tags.append("DEPTH_SHORTFALL")
            if prof.is_hip3:
                if prof.hip3_growth_mode:
                    score += cfg.hip3_growth_mode_score_bonus
                else:
                    score -= cfg.hip3_standard_fee_penalty
            if prof.hl_cancel_priority:
                if passive or hazard_active:
                    score += cfg.hl_cancel_priority_score_bonus
                    tags.append("HL_CANCEL_PRIORITY_ALO_PROTECTED")
                else:
                    score += cfg.hl_cancel_priority_score_bonus / _D("2")
                    tags.append("HL_CANCEL_PRIORITY_AVAILABLE")
            elif passive:
                score -= _D("6")
                tags.append("NO_CANCEL_PRIORITY_SNIPE_RISK")
            if is_reduction and unhealthy:
                score -= _D("20")
                tags.append("REDUCE_ONLY_ALLOWS_DEGRADED")
            if is_reduction and stale_profile:
                score -= _D("15")
            score = _quant(min(_HUNDRED, max(_ZERO, score)), _Q4)
            rows.append({
                "venue": prof.venue,
                "score": score,
                "eligible": True,
                "effective_fee_bp": _quant(eff_fee, _Q4),
                "hl_cancel_priority": prof.hl_cancel_priority,
                "is_hip3": prof.is_hip3,
                "hip3_growth_mode": prof.hip3_growth_mode,
                "reasons": tags,
            })
    rows.sort(key=lambda r: (not r["eligible"], -r["score"], r["effective_fee_bp"], r["venue"]))
    return rows


# ---------------------------------------------------------------------------
# Core regime classifier & unified execution directive builder
# ---------------------------------------------------------------------------


def compute_microstructure_regime(
    gex_state: Mapping | None,
    liq_magnet_state: Mapping | None,
    tca_markout_bp: Decimal | int | str | None,
    o4_vetoed_symbols: Iterable[str] | None,
    *,
    symbol: str,
    now_ms: int,
    reduce_only: bool = False,
    halt: bool = False,
    flatten: bool = False,
    tca_ts_ms: int | None = None,
    tca_shortfall_bp: Decimal | int | str | None = None,
    internal_cross_available_qty: Decimal | int | str | None = None,
    order_qty: Decimal | int | str | None = None,
    base_spread_bps: Decimal | int | str | None = None,
    venue_profiles: Sequence[VenueExecutionProfile | Mapping] | None = None,
    order_notional_usd: Decimal | int | str | None = None,
    cascade_heat_score: Decimal | int | str | None = None,
    config: FusionConfig | Mapping | None = None,
) -> FusionControls:
    """Classify the execution regime of one market and emit unified exact execution directives.

    Fuses Dealer GEX / Gamma Pinning, O2 Liquidation Cascade Heat, O4 Manipulation
    Self-Defense, TCA Markout / Implementation-Shortfall Forecast, and Cross-Book
    Internal Crossing Netting into deterministic controls (optimal order type,
    spread/skew bps, participation cap, and venue routing score).

    Raises ``ValueError`` only for an invalid ``symbol``/``now_ms``/``config``
    and :class:`ThreePlaneIsolationError` for forbidden payload keys. Bad
    telemetry never raises: it yields ``TELEMETRY_STALE_DEFENSIVE``. When
    ``reduce_only``, ``halt`` or ``flatten`` is set the controls are the
    identity (``IOC_REDUCE_ONLY``, uncapped) whatever the regime.
    """
    cfg = _config(config)
    sym = normalize_symbol(symbol)
    if sym == "*":
        raise ValueError("symbol must name one market")
    now = _time(now_ms, "now_ms")
    scan_three_plane(gex_state, liq_magnet_state, o4_vetoed_symbols, venue_profiles)

    stale: list[str] = []
    flags_valid = all(type(flag) is bool for flag in (reduce_only, halt, flatten))
    if not flags_valid:
        stale.append("RISK_FLAGS_INVALID")
    override = None
    if flags_valid:
        override = "FLATTEN" if flatten else "HALT" if halt else "REDUCE_ONLY" if reduce_only else None

    with localcontext(_EXACT):
        gex = _read_gex(gex_state, sym, now, cfg, stale)
        liq = _read_liq(liq_magnet_state, sym, now, cfg, stale)
        markout = _read_tca(tca_markout_bp, tca_ts_ms, now, cfg, stale)
        vetoed = _read_o4(o4_vetoed_symbols, sym, stale)

        shortfall_bp: Decimal | None = None
        if tca_shortfall_bp is not None:
            try:
                shortfall_bp = _dec(tca_shortfall_bp, "tca_shortfall_bp")
                if abs(shortfall_bp) > 100_000:
                    raise ValueError("shortfall out of range")
            except ValueError:
                stale.append("TCA_SHORTFALL_INVALID")
                shortfall_bp = None

        explicit_heat: Decimal | None = None
        if cascade_heat_score is not None:
            try:
                explicit_heat = _dec(cascade_heat_score, "cascade_heat_score")
                if not _ZERO <= explicit_heat <= _HUNDRED:
                    raise ValueError("cascade_heat_score out of range")
            except ValueError:
                stale.append("LIQ_CASCADE_HEAT_INVALID")
                explicit_heat = None
        heat = explicit_heat if explicit_heat is not None else (
            None if liq is None else liq.get("cascade_heat_score")
        )

        cross_ratio = _ZERO
        if internal_cross_available_qty is not None or order_qty is not None:
            if internal_cross_available_qty is None or order_qty is None:
                stale.append("INTERNAL_CROSS_INVALID")
            else:
                try:
                    avail = _dec(internal_cross_available_qty, "internal_cross_available_qty")
                    oqty = _dec(order_qty, "order_qty")
                    if avail < 0 or oqty <= 0:
                        raise ValueError("invalid internal cross sizing")
                    cross_ratio = min(_ONE, _quant(_ratio(avail, oqty), _Q6))
                except ValueError:
                    stale.append("INTERNAL_CROSS_INVALID")

        base_spread: Decimal | None = None
        if base_spread_bps is not None:
            try:
                base_spread = _dec(base_spread_bps, "base_spread_bps")
                if not _ZERO <= base_spread <= 10_000:
                    raise ValueError("base_spread_bps out of range")
            except ValueError:
                stale.append("BASE_SPREAD_INVALID")
                base_spread = None

        notional_usd: Decimal | None = None
        if order_notional_usd is not None:
            try:
                notional_usd = _dec(order_notional_usd, "order_notional_usd")
                if notional_usd <= 0:
                    raise ValueError("order_notional_usd must be positive")
            except ValueError:
                stale.append("ORDER_NOTIONAL_INVALID")
                notional_usd = None

        parsed_venues: list[VenueExecutionProfile] | None = None
        if venue_profiles is not None:
            if isinstance(venue_profiles, (str, bytes, Mapping)) or not isinstance(venue_profiles, Sequence):
                stale.append("VENUE_PROFILE_INVALID")
            else:
                try:
                    parsed_venues = [_parse_venue_profile(v) for v in venue_profiles]
                    if len({v.venue for v in parsed_venues}) != len(parsed_venues):
                        raise ValueError("duplicate venue")
                except ValueError:
                    stale.append("VENUE_PROFILE_INVALID")
                    parsed_venues = None

        diagnostics: list[tuple[str, str | None]] = [
            ("net_gex_usd", None if gex is None else _dstr(gex["net"])),
            ("tca_markout_bp", None if markout is None else _dstr(markout)),
        ]
        neg_gamma = near_flip = False
        flip_distance = None
        if gex is not None:
            neg_gamma = gex["net"] < 0
            if gex["flip"] is not None:
                flip_distance = _quant(_ratio((gex["spot"] - gex["flip"]).copy_abs(), gex["spot"]), _Q6)
                near_flip = (gex["spot"] - gex["flip"]).copy_abs() <= cfg.flip_buffer_frac * gex["spot"]
        diagnostics.append(("flip_distance_frac", None if flip_distance is None else _dstr(flip_distance)))

        direction, closeness, magnet_distance = "NONE", _ZERO, None
        magnet = False
        if liq is not None:
            near = [(dist, side) for side, dist in (("DOWN", liq["long"]), ("UP", liq["short"]))
                    if dist is not None and dist <= cfg.magnet_proximity_frac]
            if near:
                magnet = True
                magnet_distance = min(dist for dist, _ in near)
                sides = {side for dist, side in near if dist == magnet_distance}
                direction = sides.pop() if len(sides) == 1 else "NONE"
                closeness = _quant(_ONE - _ratio(magnet_distance, cfg.magnet_proximity_frac), _Q6)
        heat_elevated = heat is not None and heat >= cfg.cascade_heat_threshold
        if heat_elevated:
            magnet = True
            denom = _HUNDRED - cfg.cascade_heat_threshold
            heat_closeness = _ONE if denom == 0 else _quant(_ratio(heat - cfg.cascade_heat_threshold, denom), _Q6)
            closeness = max(closeness, heat_closeness)
            if direction == "NONE" and liq is not None and liq.get("cascade_direction") in ("UP", "DOWN"):
                direction = liq["cascade_direction"]
        diagnostics.append(("magnet_distance_frac", None if magnet_distance is None else _dstr(magnet_distance)))
        toxic = markout is not None and markout < cfg.toxic_markout_bp
        high_shortfall = shortfall_bp is not None and shortfall_bp >= cfg.high_shortfall_bp

        reasons: list[str] = []
        if vetoed:
            regime = O4_MANIPULATION_DEFENCE
            hazards, reasons = ["O4_MANIPULATION"], ["O4_SELF_DEFENCE_NO_HOLD"]
            spread, skew, clip, alo, cross, block = cfg.o4_spread_mult, _ZERO, _ZERO, False, False, True
            participation_cap = _ZERO
            direction = "NONE"
        elif stale:
            regime = TELEMETRY_STALE_DEFENSIVE
            hazards, reasons = ["STALE_TELEMETRY"], list(stale)
            spread, skew, clip, alo, cross, block = cfg.stale_spread_mult, _ZERO, _ZERO, False, False, True
            participation_cap = _ZERO
            direction = "NONE"
        else:
            hazards = []
            spread, skew, clip, alo, cross, block = _ONE, _ZERO, _ONE, False, True, False
            participation_cap = cfg.calm_participation_cap_pct
            if neg_gamma or near_flip:
                hazards.append("NEGATIVE_GAMMA")
                if neg_gamma:
                    reasons.append("NET_GEX_NEGATIVE")
                if near_flip:
                    reasons.append("NEAR_ZERO_GAMMA_FLIP")
                spread *= cfg.neg_gamma_spread_mult
                clip = min(clip, cfg.neg_gamma_clip)
                participation_cap = min(participation_cap, cfg.neg_gamma_participation_cap_pct)
                alo = True
            if magnet:
                hazards.append("LIQ_MAGNET")
                reasons.append(f"LIQ_MAGNET_{direction}")
                if heat_elevated:
                    reasons.append("O2_CASCADE_HEAT_ELEVATED")
                spread *= cfg.magnet_spread_floor + (cfg.magnet_spread_max - cfg.magnet_spread_floor) * closeness
                clip = min(clip, cfg.magnet_clip)
                participation_cap = min(participation_cap, cfg.magnet_participation_cap_pct)
                alo = True
                skew = {"UP": _ONE, "DOWN": -_ONE, "NONE": _ZERO}[direction] * cfg.magnet_skew_max_bps * closeness
            if toxic or high_shortfall:
                hazards.append("TOXIC_FLOW")
                if toxic:
                    reasons.append("TCA_MARKOUT_ADVERSE")
                if high_shortfall:
                    reasons.append("TCA_SHORTFALL_ELEVATED")
                spread *= cfg.toxic_spread_mult
                clip = min(clip, cfg.toxic_clip)
                participation_cap = min(participation_cap, cfg.toxic_participation_cap_pct)
                alo = True
            spread = min(spread, cfg.max_spread_multiplier)
            regime = (TOXIC_FLOW_ADVERSE_SELECTION if (toxic or high_shortfall) else LIQ_MAGNET_PROXIMITY if magnet
                      else NEGATIVE_GAMMA_ACCELERATOR if (neg_gamma or near_flip) else CALM_POSITIVE_GAMMA)
            if not reasons:
                reasons.append("POSITIVE_OR_NEUTRAL_GAMMA_NO_HAZARD")

        if override is not None:
            spread, skew, clip, alo, cross, block = _ONE, _ZERO, _ONE, False, True, False
            participation_cap = _HUNDRED
            reasons = [*reasons, f"RISK_REDUCTION_{override}"]
            direction = "NONE"
        elif block:
            cross_ratio = _ZERO

        order_type = _derive_order_type(
            risk_reduction_override=override is not None,
            block_fresh_opens=block,
            force_alo_passive=alo,
            internal_cross_priority=cross,
            internal_cross_ratio=cross_ratio,
            min_cross_ratio=cfg.min_internal_cross_ratio,
        )
        optimal_spread = None if base_spread is None else _quant(base_spread * spread, _Q4)

        prelim = _controls(
            sym, now, regime, spread, skew, clip, alo=alo, cross=cross, block=block,
            override=override, direction=direction, hazards=hazards, reasons=reasons,
            diagnostics=diagnostics, order_type=order_type, participation_cap_pct=participation_cap,
            optimal_spread_bps=optimal_spread, tca_shortfall_forecast_bp=shortfall_bp,
            internal_cross_ratio=cross_ratio,
        )
        if parsed_venues is None:
            return prelim

        scored = score_venue_routing(
            parsed_venues, prelim, now_ms=now, order_notional_usd=notional_usd,
            reduce_only=override is not None, config=cfg,
        )
        venue_scores = tuple((row["venue"], row["score"]) for row in scored)
        top_score = scored[0]["score"] if scored and scored[0]["eligible"] else _ZERO
        return _controls(
            sym, now, regime, spread, skew, clip, alo=alo, cross=cross, block=block,
            override=override, direction=direction, hazards=hazards, reasons=reasons,
            diagnostics=diagnostics, order_type=order_type, participation_cap_pct=participation_cap,
            optimal_spread_bps=optimal_spread, tca_shortfall_forecast_bp=shortfall_bp,
            internal_cross_ratio=cross_ratio, venue_routing_score=top_score,
            venue_routing_scores=venue_scores,
        )


build_execution_directive = compute_microstructure_regime


# ---------------------------------------------------------------------------
# Adapters from the upstream engines' native outputs
# ---------------------------------------------------------------------------


def gex_state_from_vol_surface(snapshot: Mapping, asset: str) -> dict:
    """Extract ``gex_state`` for ``asset`` from ``build_vol_surface_snapshot`` output."""
    try:
        row = snapshot["assets"][asset]
        gex = row["gex"]
        return {"ts_ms": snapshot["now_ms"], "symbol": asset, "spot_usd": row["spot_usd"],
                "regime": gex["regime"], "total_net_gex_usd": gex["total_net_gex_usd"],
                "zero_gamma_flip_px": gex["zero_gamma_flip_px"]}
    except (KeyError, TypeError):
        raise ValueError("vol surface snapshot lacks the requested asset GEX") from None


def liq_magnet_state_from_liq_desk(report: Mapping) -> dict:
    """Extract ``liq_magnet_state`` from ``evaluate_liq_desk_snapshot`` output."""
    try:
        liq_map = report["o2_liquidation_map"]

        def distance(key: str):
            cluster = liq_map[key]
            return None if cluster is None else cluster["distance_pct"]

        return {"ts_ms": report["now_ms"], "symbol": report["coin"],
                "nearest_dense_long_distance_frac": distance("nearest_dense_long"),
                "nearest_dense_short_distance_frac": distance("nearest_dense_short")}
    except (KeyError, TypeError):
        raise ValueError("liq desk report lacks the O2 liquidation map") from None


def o4_vetoed_symbols_from_liq_desk(report: Mapping) -> tuple[str, ...]:
    try:
        return tuple(report["o4_vetoed_tokens"])
    except (KeyError, TypeError):
        raise ValueError("liq desk report lacks o4_vetoed_tokens") from None


def tca_markout_bp_from_analyses(analyses: Iterable[Mapping], *, horizon_s: int = 5) -> Decimal | None:
    """Notional-weighted mean ``markout_pnl_bp`` at ``horizon_s`` over ``analyze_execution_tca`` rows."""
    if type(horizon_s) is not int:
        raise ValueError("invalid horizon_s")
    with localcontext(_EXACT):
        weighted = weight = _ZERO
        for row in analyses:
            try:
                point = row["markout_curve"].get(horizon_s)
                if point is None:
                    continue
                notional = _dec(row["notional_usd"], "notional_usd")
                bp = _dec(point["markout_pnl_bp"], "markout_pnl_bp")
            except (KeyError, TypeError, AttributeError):
                raise ValueError("invalid TCA analysis row") from None
            if notional <= 0:
                raise ValueError("invalid TCA analysis row")
            weighted += notional * bp
            weight += notional
        return None if not weight else _quant(_ratio(weighted, weight), _Q6)


# ---------------------------------------------------------------------------
# Viewer-safe snapshot, digest series and causality proof
# ---------------------------------------------------------------------------

_FLAGS = {"schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY,
          "live_order_capable": LIVE_ORDER_CAPABLE, "three_plane_isolated": True}
_SNAPSHOT_FIELDS = frozenset(_FLAGS) | {"now_ms", "summary", "markets", "risk_warnings", "content_sha256"}


def _frame_controls(frame: object, now: int, cfg: FusionConfig) -> FusionControls:
    if not isinstance(frame, Mapping):
        return defensive_controls(_INVALID_SYMBOL, now, "INVALID_FRAME", config=cfg)
    scan_three_plane(frame)  # the whole frame, including fields the classifier ignores
    try:
        return compute_microstructure_regime(
            frame.get("gex_state"), frame.get("liq_magnet_state"), frame.get("tca_markout_bp"),
            frame.get("o4_vetoed_symbols"), symbol=frame.get("symbol"), now_ms=now,
            reduce_only=frame.get("reduce_only", False), halt=frame.get("halt", False),
            flatten=frame.get("flatten", False), tca_ts_ms=frame.get("tca_ts_ms"),
            tca_shortfall_bp=frame.get("tca_shortfall_bp"),
            internal_cross_available_qty=frame.get("internal_cross_available_qty"),
            order_qty=frame.get("order_qty"),
            base_spread_bps=frame.get("base_spread_bps"),
            venue_profiles=frame.get("venue_profiles"),
            order_notional_usd=frame.get("order_notional_usd"),
            cascade_heat_score=frame.get("cascade_heat_score"),
            config=cfg)
    except ThreePlaneIsolationError:
        raise
    except ValueError:
        return defensive_controls(_INVALID_SYMBOL, now, "INVALID_FRAME", config=cfg)


def build_institutional_exec_fusion_snapshot(
    frames: Sequence[Mapping], *, now_ms: int, config: FusionConfig | Mapping | None = None,
    metadata: Mapping | None = None,
) -> dict:
    """Canonical viewer-safe JSON snapshot: controls and derived diagnostics only.

    Raw telemetry, customer data, URLs, secrets and wallet addresses never enter the snapshot.
    """
    cfg = _config(config)
    now = _time(now_ms, "now_ms")
    scan_three_plane(frames, metadata)
    rows = [_frame_controls(frame, now, cfg) for frame in frames]
    regime_counts = {regime: sum(row.regime == regime for row in rows) for regime in REGIMES}
    order_type_counts = {ot: sum(row.optimal_order_type == ot for row in rows) for ot in ORDER_TYPES}
    warnings = [{"market_index": i, "symbol": row.symbol, "regime": row.regime}
                for i, row in enumerate(rows) if row.regime != CALM_POSITIVE_GAMMA]
    summary = {
        "market_count": len(rows), "regime_counts": regime_counts,
        "order_type_counts": order_type_counts,
        "fresh_open_blocked_markets": sum(row.block_fresh_opens for row in rows),
        "passive_alo_markets": sum(row.force_alo_passive for row in rows),
        "risk_reduction_override_markets": sum(row.risk_reduction_override for row in rows),
    }
    body = _json_value({**_FLAGS, "now_ms": now, "summary": summary,
                        "markets": [row.to_row() for row in rows], "risk_warnings": warnings})
    if metadata is not None:
        body["metadata"] = _json_value(metadata)
    return dict(body, content_sha256=_sha256(body))


def verify_institutional_exec_fusion_snapshot(snapshot: Mapping) -> bool:
    """Verify flags, structure, redaction and the canonical content digest. Never raises."""
    try:
        if not isinstance(snapshot, Mapping) or not _SNAPSHOT_FIELDS <= snapshot.keys():
            return False
        scan_three_plane(snapshot)
        if any(type(snapshot[key]) is not type(value) or snapshot[key] != value for key, value in _FLAGS.items()):
            return False
        body = dict(snapshot)
        digest = body.pop("content_sha256")
        if type(digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return False
        if not isinstance(body["markets"], list) or not isinstance(body["risk_warnings"], list):
            return False
        for row in body["markets"]:
            if not isinstance(row, Mapping):
                return False
            inner = dict(row)
            row_digest = inner.pop("controls_sha256", None)
            if (type(row_digest) is not str or not hmac.compare_digest(row_digest, _sha256(inner))
                    or inner.get("three_plane_isolated") is not True or inner.get("live_order_capable") is not False):
                return False
        _time(body["now_ms"], "now_ms")
        return body == _json_value(body) and hmac.compare_digest(digest, _sha256(body))
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


def institutional_exec_fusion_digest_series(
    frames: Sequence[Mapping], *, config: FusionConfig | Mapping | None = None,
) -> list[int]:
    """One integer digest per independent frame (each carries its own ``now_ms``).

    Frame ``i`` is a pure function of frame ``i``: no state crosses frames, so
    the series is causal by construction, and the replay harness verifies it.
    Unusable frames get a fixed rejection digest and never raise.
    """
    cfg = _config(config)
    digests = []
    for frame in frames:
        try:
            if not isinstance(frame, Mapping):
                raise ValueError("frame must be a mapping")
            digest = _frame_controls(frame, _time(frame.get("now_ms"), "now_ms"), cfg).controls_sha256
        except ThreePlaneIsolationError:
            raise
        except (ValueError, TypeError, DecimalException):
            digest = _sha256({"schema": SCHEMA, "reason": _INVALID_FRAME})
        digests.append(int(digest, 16))
    return digests


def prove_exec_fusion_causality(
    frames: Sequence[Mapping], *, cuts: Sequence[int] | None = None, seed: int = 0,
    config: FusionConfig | Mapping | None = None,
    fn: Callable[[Sequence[Mapping]], Sequence[int]] | None = None,
) -> dict:
    """``prefix_sha256`` proof: the first ``cut`` digests are bit-identical when the suffix is
    removed, shuffled, reversed, negated or perturbed (``apex.replay_harness.prove_causality``)."""
    from apex.replay_harness import prove_causality

    signal = fn if fn is not None else (lambda rows: institutional_exec_fusion_digest_series(rows, config=config))
    return prove_causality(signal, frames, cuts=cuts, seed=seed)


prove_fusion_causality = prove_exec_fusion_causality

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

_D = Decimal
_ZERO, _ONE = _D(0), _D(1)
_Q6, _Q4 = _D("0.000001"), _D("0.0001")
_MAX_MS = 2**63 - 1
_EXACT = Context(prec=200, traps=[Inexact, InvalidOperation, DivisionByZero, Overflow])
_RATIO = Context(prec=40, rounding=ROUND_HALF_EVEN)
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)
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
    if not _SYMBOL.fullmatch(text) or _ADDRESS.search(text):
        raise ValueError("invalid symbol")
    upper = text.upper()
    return upper.split("/", 1)[0] if "/" in upper else _QUOTE_SUFFIX.sub("", upper)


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
        return _ADDRESS.sub("<masked-address>", value)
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
    ages = {name: _time(getattr(raw, name), name) for name in ("max_gex_age_ms", "max_liq_age_ms", "max_tca_age_ms")}
    nums = {f.name: _dec(getattr(raw, f.name), f.name) for f in fields(FusionConfig) if f.name not in ages}
    for name in ("neg_gamma_spread_mult", "magnet_spread_floor", "magnet_spread_max", "toxic_spread_mult",
                 "o4_spread_mult", "stale_spread_mult", "max_spread_multiplier"):
        if not _ONE <= nums[name] <= 100:
            raise ValueError(f"invalid {name}")
    for name in ("neg_gamma_clip", "magnet_clip", "toxic_clip"):
        if not _ZERO < nums[name] <= _ONE:
            raise ValueError(f"invalid {name}")
    if (nums["magnet_spread_floor"] > nums["magnet_spread_max"] or nums["toxic_markout_bp"] > 0
            or not _ZERO < nums["magnet_proximity_frac"] <= _ONE or nums["flip_buffer_frac"] < 0
            or not _ZERO <= nums["magnet_skew_max_bps"] <= 1_000):
        raise ValueError("invalid config")
    return replace(raw, **ages, **nums)


# ---------------------------------------------------------------------------
# Controls
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FusionControls:
    """Deterministic exact-Decimal execution controls for one market and instant."""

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

    def __post_init__(self) -> None:
        _validate_controls(self)

    def to_row(self) -> dict:
        """Viewer-safe JSON row (decimal strings, masked addresses, content digest)."""
        body = _json_value({
            "schema": self.schema, "symbol": self.symbol, "now_ms": self.now_ms, "regime": self.regime,
            "spread_multiplier": self.spread_multiplier, "inventory_skew_bps": self.inventory_skew_bps,
            "clip_size_multiplier": self.clip_size_multiplier, "force_alo_passive": self.force_alo_passive,
            "internal_cross_priority": self.internal_cross_priority,
            "block_fresh_opens": self.block_fresh_opens,
            "risk_reduction_override": self.risk_reduction_override,
            "override_reason": self.override_reason, "magnet_direction": self.magnet_direction,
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
            not _SYMBOL.fullmatch(c.symbol) or _ADDRESS.search(c.symbol))):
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
    for name in ("hazards", "reasons"):
        value = getattr(c, name)
        if not isinstance(value, tuple) or any(type(item) is not str for item in value):
            raise ValueError(f"invalid {name}")
    if not isinstance(c.diagnostics, tuple) or any(
            not isinstance(pair, tuple) or len(pair) != 2 or type(pair[0]) is not str
            or not (pair[1] is None or type(pair[1]) is str) for pair in c.diagnostics):
        raise ValueError("invalid diagnostics")


def _controls(sym: str, now: int, regime: str, spread: Decimal, skew: Decimal, clip: Decimal, *,
              alo: bool, cross: bool, block: bool, override: str | None, direction: str,
              hazards: Sequence[str], reasons: Sequence[str], diagnostics: Sequence) -> FusionControls:
    skew = _quant(skew, _Q4)
    return FusionControls(
        sym, now, regime, _quant(spread, _Q6), skew.copy_abs() if skew.is_zero() else skew,
        _quant(clip, _Q6), alo, cross, block, override is not None, override, direction,
        tuple(hazards), tuple(reasons), tuple(sorted(diagnostics, key=lambda pair: pair[0])),
    )


def defensive_controls(symbol: str, now_ms: int, reason: str = "DEFENSIVE_DEFAULT", *,
                       config: FusionConfig | Mapping | None = None) -> FusionControls:
    """Fail-closed controls: no fresh opens, wide quotes. Risk reductions are unaffected."""
    cfg = _config(config)
    return _controls(normalize_symbol(symbol), _time(now_ms, "now_ms"), TELEMETRY_STALE_DEFENSIVE,
                     cfg.stale_spread_mult, _ZERO, _ZERO, alo=False, cross=False, block=True,
                     override=None, direction="NONE", hazards=("STALE_TELEMETRY",),
                     reasons=(reason,), diagnostics=())


def identity_controls(symbol: str, now_ms: int, override_reason: str = "REDUCE_ONLY",
                      regime: str = CALM_POSITIVE_GAMMA) -> FusionControls:
    """Controls that change nothing: used for ``reduce_only`` / ``halt`` / ``flatten`` contexts."""
    return _controls(normalize_symbol(symbol), _time(now_ms, "now_ms"), regime, _ONE, _ZERO, _ONE,
                     alo=False, cross=True, block=False, override=override_reason, direction="NONE",
                     hazards=(), reasons=(f"RISK_REDUCTION_{override_reason}",), diagnostics=())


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
        out = {}
        for side, key in (("long", "nearest_dense_long_distance_frac"),
                          ("short", "nearest_dense_short_distance_frac")):
            if key not in state:
                raise ValueError("missing cluster distance")
            raw = state[key]
            out[side] = None if raw is None else _dec(raw, key)
            if out[side] is not None and not _ZERO <= out[side] <= _ONE:
                raise ValueError("distance out of range")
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
# Core regime classifier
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
    config: FusionConfig | Mapping | None = None,
) -> FusionControls:
    """Classify the execution regime of one market and emit exact execution controls.

    Raises ``ValueError`` only for an invalid ``symbol``/``now_ms``/``config``
    and :class:`ThreePlaneIsolationError` for forbidden payload keys. Bad
    telemetry never raises: it yields ``TELEMETRY_STALE_DEFENSIVE``. When
    ``reduce_only``, ``halt`` or ``flatten`` is set the controls are the
    identity (see module docstring) whatever the regime.
    """
    cfg = _config(config)
    sym = normalize_symbol(symbol)
    if sym == "*":
        raise ValueError("symbol must name one market")
    now = _time(now_ms, "now_ms")
    scan_three_plane(gex_state, liq_magnet_state, o4_vetoed_symbols)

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
        diagnostics.append(("magnet_distance_frac", None if magnet_distance is None else _dstr(magnet_distance)))
        toxic = markout is not None and markout < cfg.toxic_markout_bp

        reasons: list[str] = []
        if vetoed:
            regime = O4_MANIPULATION_DEFENCE
            hazards, reasons = ["O4_MANIPULATION"], ["O4_SELF_DEFENCE_NO_HOLD"]
            spread, skew, clip, alo, cross, block = cfg.o4_spread_mult, _ZERO, _ZERO, False, False, True
            direction = "NONE"
        elif stale:
            regime = TELEMETRY_STALE_DEFENSIVE
            hazards, reasons = ["STALE_TELEMETRY"], list(stale)
            spread, skew, clip, alo, cross, block = cfg.stale_spread_mult, _ZERO, _ZERO, False, False, True
            direction = "NONE"
        else:
            hazards = []
            spread, skew, clip, alo, cross, block = _ONE, _ZERO, _ONE, False, True, False
            if neg_gamma or near_flip:
                hazards.append("NEGATIVE_GAMMA")
                if neg_gamma:
                    reasons.append("NET_GEX_NEGATIVE")
                if near_flip:
                    reasons.append("NEAR_ZERO_GAMMA_FLIP")
                spread *= cfg.neg_gamma_spread_mult
                clip = min(clip, cfg.neg_gamma_clip)
                alo = True
            if magnet:
                hazards.append("LIQ_MAGNET")
                reasons.append(f"LIQ_MAGNET_{direction}")
                spread *= cfg.magnet_spread_floor + (cfg.magnet_spread_max - cfg.magnet_spread_floor) * closeness
                clip = min(clip, cfg.magnet_clip)
                alo = True
                skew = {"UP": _ONE, "DOWN": -_ONE, "NONE": _ZERO}[direction] * cfg.magnet_skew_max_bps * closeness
            if toxic:
                hazards.append("TOXIC_FLOW")
                reasons.append("TCA_MARKOUT_ADVERSE")
                spread *= cfg.toxic_spread_mult
                clip = min(clip, cfg.toxic_clip)
                alo = True
            spread = min(spread, cfg.max_spread_multiplier)
            regime = (TOXIC_FLOW_ADVERSE_SELECTION if toxic else LIQ_MAGNET_PROXIMITY if magnet
                      else NEGATIVE_GAMMA_ACCELERATOR if (neg_gamma or near_flip) else CALM_POSITIVE_GAMMA)
            if not reasons:
                reasons.append("POSITIVE_OR_NEUTRAL_GAMMA_NO_HAZARD")

        if override is not None:
            spread, skew, clip, alo, cross, block = _ONE, _ZERO, _ONE, False, True, False
            reasons = [*reasons, f"RISK_REDUCTION_{override}"]
            direction = "NONE"
        return _controls(sym, now, regime, spread, skew, clip, alo=alo, cross=cross, block=block,
                         override=override, direction=direction, hazards=hazards, reasons=reasons,
                         diagnostics=diagnostics)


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
            flatten=frame.get("flatten", False), tca_ts_ms=frame.get("tca_ts_ms"), config=cfg)
    except ThreePlaneIsolationError:
        raise
    except ValueError:
        return defensive_controls(_INVALID_SYMBOL, now, "INVALID_FRAME", config=cfg)


def build_institutional_exec_fusion_snapshot(
    frames: Sequence[Mapping], *, now_ms: int, config: FusionConfig | Mapping | None = None,
    metadata: Mapping | None = None,
) -> dict:
    """Canonical viewer-safe JSON snapshot: controls and derived diagnostics only.

    Raw telemetry, customer data and addresses never enter the snapshot.
    """
    cfg = _config(config)
    now = _time(now_ms, "now_ms")
    scan_three_plane(frames, metadata)
    rows = [_frame_controls(frame, now, cfg) for frame in frames]
    regime_counts = {regime: sum(row.regime == regime for row in rows) for regime in REGIMES}
    warnings = [{"market_index": i, "symbol": row.symbol, "regime": row.regime}
                for i, row in enumerate(rows) if row.regime != CALM_POSITIVE_GAMMA]
    summary = {
        "market_count": len(rows), "regime_counts": regime_counts,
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


def prove_fusion_causality(
    frames: Sequence[Mapping], *, cuts: Sequence[int] | None = None, seed: int = 0,
    config: FusionConfig | Mapping | None = None,
    fn: Callable[[Sequence[Mapping]], Sequence[int]] | None = None,
) -> dict:
    """``prefix_sha256`` proof: the first ``cut`` digests are bit-identical when the suffix is
    removed, shuffled, reversed, negated or perturbed (``apex.replay_harness.prove_causality``)."""
    from apex.replay_harness import prove_causality

    signal = fn if fn is not None else (lambda rows: institutional_exec_fusion_digest_series(rows, config=config))
    return prove_causality(signal, frames, cuts=cuts, seed=seed)

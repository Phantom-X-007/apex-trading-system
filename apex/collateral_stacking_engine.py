"""Institutional Collateral Stacking, Unified Funding Settlement-Clock (H5+H6+H7) & RoMC Engine.

Wave 31-F (Pure Lane A) — implements Operating Stance Rule #9
("Cheap capital is an edge. Finance proven sleeves at the cheapest rate on the map.
Never let idle cash sit at zero") to institutional prop-desk depth:

1. ``CollateralStackingOptimizer``:
   - Evaluates the 10 canonical yield-bearing collateral instruments
     (``TBILL_SGOV``, ``SPX_BOX_R1``, ``DERIBIT_BOX``, ``USDC_AAVE_V3``,
     ``USDC_MORPHO_BLUE``, ``USDC_KAMINO``, ``HYPERLEND_USDC``,
     ``SUSDE_STAKED``, ``WSTETH``, ``JITOSOL``).
   - Hard-blocks Drift (``drift``, ``drift_v2``,
     ``dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH``) across all inputs and paths.
   - Computes exact ``decimal.Decimal`` Effective Net Yield:
       ``effective_net_yield = base_yield - borrow_cost_at_utilization_kink
                               - haircut_opportunity_cost - tail_depeg_reserve``
   - Enforces the 5-sigma depeg liquidation buffer gate, jump-rate utilization-kink
     convexity (Aave/Kamino/Morpho/HyperLend), redemption queue liquidity gate, and
     strict directional risk neutrality (``directional_delta_added == 0``).

2. ``FundingSettlementClockOptimizer`` (Unified H5 + H6 + H7):
   - Models exact Hyperliquid 1h continuous-average funding vs Binance/Bybit/OKX
     4h/8h discrete snapshots and dynamic interval switches at extreme funding.
   - Computes exact net-of-fee H5 Settlement-Hour Drift Windows, H6 Schedule-Mismatch
     Carry Rotation, and H7 Funding-Cap Dislocation Convergence (delta-neutral basis
     snapback only, never unhedged fade into a pinned cap).

3. ``ScarceMarginCapitalAllocator`` (RoMC Multiplier):
   - Ranks ALL 10 APEX Master Strategy Desks + ALL 11 Standalone Bots (21 units)
     by Risk-Adjusted Return on Scarce Margin Capital (RoMC), crediting
     zero-balance-sheet flash-loan liquidators/backrunners/MEV bots with their
     minimal hot-wallet gas-buffer denominator while enforcing per-unit risk caps,
     capacity ceilings, regime throttles, and exact capital conservation.

4. ``build_collateral_stacking_snapshot(total_equity_usd=None, market_rates=None)``:
   - Deterministic, secret-free, viewer-safe canonical summary dict ready for
     Control Center ``v21.12.0``, stamped with ``snapshot_sha256``.

Hard invariants:
  - ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``.
  - ZERO ``apex.live.*`` imports, zero network/socket I/O, zero wall-clock reads,
    zero keys/secrets, zero order paths.
  - Exact ``decimal.Decimal`` arithmetic (50-digit context); raw ``float``, ``bool``,
    ``NaN``, ``sNaN``, ``Inf``, negative equity/prices, future timestamps, and
    stale telemetry fail closed immediately.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
from dataclasses import dataclass, replace
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from typing import Any, Mapping, Sequence

# --------------------------------------------------------------------------- module boundary flags
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.collateral_stacking_romc.v1"
CONTROL_CENTER_VERSION: str = "21.12.0"

# --------------------------------------------------------------------------- exact decimal constants
_CALC_CTX = Context(prec=50)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_FIVE = Decimal("5")
_HUNDRED = Decimal("100")
_BPS = Decimal("10000")
_HOURS_PER_DAY = Decimal("24")
_DAYS_PER_YEAR = Decimal("365")
_HOURS_PER_YEAR = Decimal("8760")
_CENT = Decimal("0.01")
_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_Q12 = Decimal("0.000000000001")
_HOUR_MS = 3_600_000
_MIN_MS = 60_000
_MAX_ABS = Decimal("1e18")
_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z

# Deterministic reference UTC epoch ms (2026-11-30T00:00:00Z) when caller omits now_ms
DEFAULT_REFERENCE_NOW_MS: int = 1_795_996_800_000
DEFAULT_TOTAL_EQUITY_USD: Decimal = Decimal("250000.00")
DEFAULT_MAX_QUOTE_AGE_MS: int = 3_600_000  # 1 hour
DEFAULT_OPPORTUNITY_COST_APR: Decimal = Decimal("0.08")  # 8.00%/yr scarce margin hurdle
DEFAULT_TAIL_HAZARD_WEIGHT: Decimal = Decimal("0.10")    # 1-in-10yr 5-sigma amortization
DEFAULT_MIN_SAFETY_CUSHION: Decimal = Decimal("0.01")    # >= 100 bp cushion AFTER 5-sigma depeg
DEFAULT_MAX_5SIGMA_DEPEG_CAP: Decimal = Decimal("0.20")  # Hard 20% 5-sigma depeg rejection cap
DEFAULT_MAX_UTILIZATION_HARD_CAP: Decimal = Decimal("0.95")  # >= 95% pool utilization crunch
DEFAULT_MIN_EXIT_COVERAGE_RATIO: Decimal = Decimal("2.0")    # >= 2x exit liquidity coverage
DEFAULT_MIN_INSTANT_LIQUIDITY_WEIGHT: Decimal = Decimal("0.20")
MIN_GAS_DENOMINATOR_USD: Decimal = Decimal("50.00")

# --------------------------------------------------------------------------- Drift hard-blocklist
DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
BLOCKED_DRIFT_IDENTIFIERS: frozenset[str] = frozenset({
    "drift",
    "drift_v2",
    "driftv2",
    "drift-v2",
    "drift_protocol",
    "driftprotocol",
    DRIFT_PROGRAM_ID.lower(),
})

# --------------------------------------------------------------------------- canonical universes
CANONICAL_COLLATERAL_INSTRUMENTS: tuple[str, ...] = (
    "TBILL_SGOV",
    "SPX_BOX_R1",
    "DERIBIT_BOX",
    "USDC_AAVE_V3",
    "USDC_MORPHO_BLUE",
    "USDC_KAMINO",
    "HYPERLEND_USDC",
    "SUSDE_STAKED",
    "WSTETH",
    "JITOSOL",
)

APEX_TEN_DESK_IDS: tuple[str, ...] = (
    "DESK_01_TREND",
    "DESK_02_CARRY",
    "DESK_03_FADE_SHOCKS",
    "DESK_04_MEME",
    "DESK_05_LIQ_ORACLE",
    "DESK_06_RATE",
    "DESK_07_GROUND_TRUTH",
    "DESK_08_SESSION",
    "DESK_09_PREDICTION_WEATHER",
    "DESK_10_FLOW_DETECTIVE",
)

APEX_ELEVEN_BOT_IDS: tuple[str, ...] = (
    "mev_bot",
    "hypercore_evm_arb",
    "pga_gas_optimizer",
    "sol_jito_bot",
    "meme_jito_bot",
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "stablecoin_depeg_bot",
)

# --------------------------------------------------------------------------- security & viewer-safe guards
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "private_key",
    "privatekey",
    "privkey",
    "secret",
    "api_key",
    "apikey",
    "access_token",
    "accesstoken",
    "auth_token",
    "authtoken",
    "bearer",
    "password",
    "passphrase",
    "mnemonic",
    "seed_phrase",
    "seedphrase",
    "signing_key",
    "signingkey",
    "wallet_key",
    "walletkey",
    "credential",
    "customer_order",
    "customerorder",
    "customer_id",
    "customerid",
    "cloid",
    "email",
    "passport",
)
_FORBIDDEN_KEY_EXACT_TOKENS: frozenset[str] = frozenset({
    "ssn",
    "kyc",
    "pii",
    "token",
    "apikey",
    "privkey",
})
_HEX_ADDRESS_OR_KEY_RE = re.compile(r"\b0[xX][0-9a-fA-F]{40,}\b")
_SECRET_VALUE_RE = re.compile(
    r"(?:\bBearer\s+[A-Za-z0-9._~+/=-]{16,}|\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)"
)


# --------------------------------------------------------------------------- exceptions
class CollateralStackingError(ValueError):
    """Fail-closed validation or policy error with deterministic rejection code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class DriftBlockedError(CollateralStackingError):
    """Raised unconditionally whenever a blocked Drift protocol identifier is encountered."""

    def __init__(self, identifier: Any, context: str = "collateral_stacking") -> None:
        super().__init__(
            "DRIFT_PROTOCOL_HARD_BLOCKED",
            f"Drift protocol is hard-blocked ({context}): rejected {identifier!r}",
        )


class ViewerSafetyError(CollateralStackingError):
    """Raised when a secret, raw address, or forbidden key enters a viewer-safe payload."""


# --------------------------------------------------------------------------- validation & Drift guards
def _tokenize_identifier(raw: str) -> tuple[str, ...]:
    tokens: list[str] = []
    buf: list[str] = []
    for ch in raw.lower():
        if ch.isalnum():
            buf.append(ch)
        else:
            if buf:
                tokens.append("".join(buf))
                buf.clear()
    if buf:
        tokens.append("".join(buf))
    return tuple(tokens)


def is_drift_blocked(value: Any) -> bool:
    """Return True if ``value`` references blocked Drift / Drift V2 / Drift program ID."""
    if value is None or not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in BLOCKED_DRIFT_IDENTIFIERS or DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens = _tokenize_identifier(norm)
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens)


def assert_not_drift(*values: Any, context: str = "collateral_stacking") -> None:
    """Fail closed with ``DriftBlockedError`` if any identifier references Drift."""
    for val in values:
        if is_drift_blocked(val):
            raise DriftBlockedError(val, context=context)


def _require_decimal(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
) -> Decimal:
    """Strictly parse Decimal/int/str; fail closed on float, bool, NaN, Inf, or out-of-range."""
    if isinstance(value, bool):
        raise CollateralStackingError("BOOL_NOT_ALLOWED", f"{name} cannot be bool")
    if isinstance(value, float):
        raise CollateralStackingError(
            "FLOAT_INPUT_FORBIDDEN", f"{name} must be Decimal/int/str, not float"
        )
    if not isinstance(value, (Decimal, int, str)):
        raise CollateralStackingError(
            "INVALID_DECIMAL_TYPE", f"{name} has unsupported type {type(value).__name__}"
        )
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise CollateralStackingError("INVALID_DECIMAL", f"{name} cannot be empty")
        low = stripped.lower()
        if low in ("nan", "+nan", "-nan", "snan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
            raise CollateralStackingError("NON_FINITE_NUMBER", f"{name} must be finite (no NaN/Inf)")
        raw_in: Any = stripped
    else:
        raw_in = value
    try:
        d = raw_in if isinstance(raw_in, Decimal) else Decimal(raw_in)
    except (InvalidOperation, ValueError):
        raise CollateralStackingError("INVALID_DECIMAL", f"{name} cannot be parsed as Decimal") from None
    if not d.is_finite():
        raise CollateralStackingError("NON_FINITE_NUMBER", f"{name} must be finite (no NaN/Inf)")
    if abs(d) > _MAX_ABS:
        raise CollateralStackingError("MAGNITUDE_EXCEEDED", f"{name} exceeds safety magnitude cap")
    if d != _ZERO:
        if d.adjusted() > 24 or d.as_tuple().exponent < -36:
            raise CollateralStackingError("EXPONENT_OUT_OF_RANGE", f"{name} exceeds precision bounds")
    else:
        d = _ZERO
    if not allow_negative and d < _ZERO:
        raise CollateralStackingError("NEGATIVE_VALUE", f"{name} must be non-negative")
    if not allow_zero and d == _ZERO:
        raise CollateralStackingError("ZERO_NOT_ALLOWED", f"{name} must be non-zero")
    if minimum is not None and d < minimum:
        raise CollateralStackingError("BELOW_MINIMUM", f"{name}={d} < minimum={minimum}")
    if maximum is not None and d > maximum:
        raise CollateralStackingError("ABOVE_MAXIMUM", f"{name}={d} > maximum={maximum}")
    return d


def _require_int(value: Any, name: str, *, minimum: int = 0, maximum: int = _MAX_TS_MS) -> int:
    if isinstance(value, bool) or type(value) is not int:
        raise CollateralStackingError("INVALID_INT", f"{name} must be int (not bool)")
    if value < minimum or value > maximum:
        raise CollateralStackingError("INT_OUT_OF_RANGE", f"{name}={value} outside [{minimum}, {maximum}]")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise CollateralStackingError("INVALID_BOOL", f"{name} must be bool")
    return value


def _require_ident(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value.strip()):
        raise CollateralStackingError("INVALID_IDENTIFIER", f"{name} must match {_IDENT_RE.pattern}")
    clean = value.strip()
    _check_no_secret_key_name(clean, context=name)
    return clean


def _validate_timestamp(ts_ms: Any, *, now_ms: int, max_age_ms: int, name: str = "ts_ms") -> int:
    ts = _require_int(ts_ms, name, minimum=1, maximum=_MAX_TS_MS)
    now = _require_int(now_ms, "now_ms", minimum=1, maximum=_MAX_TS_MS)
    cap = _require_int(max_age_ms, "max_age_ms", minimum=0, maximum=_MAX_TS_MS)
    if ts > now:
        raise CollateralStackingError("FUTURE_TIMESTAMP", f"{name}={ts} is after now_ms={now}")
    age = now - ts
    if age > cap:
        raise CollateralStackingError(
            "STALE_TELEMETRY", f"{name} age {age}ms exceeds max_age_ms={cap}ms"
        )
    return ts


def _validate_interval_h(interval_h: Any, name: str = "interval_h") -> int:
    iv = _require_int(interval_h, name, minimum=1, maximum=24)
    if 24 % iv != 0:
        raise CollateralStackingError("INVALID_INTERVAL", f"{name}={iv} must divide 24 evenly")
    return iv


def _q(val: Decimal, quant: Decimal = _Q6) -> Decimal:
    with localcontext(_CALC_CTX):
        return val.quantize(quant, rounding=ROUND_HALF_EVEN)


def _q2_down(val: Decimal) -> Decimal:
    with localcontext(_CALC_CTX):
        return val.quantize(_CENT, rounding=ROUND_DOWN)


def _q2(val: Decimal) -> Decimal:
    with localcontext(_CALC_CTX):
        return val.quantize(_CENT, rounding=ROUND_HALF_EVEN)


def _dec_str(val: Decimal) -> str:
    if val == _ZERO:
        return "0"
    s = format(val, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _sign(val: Decimal) -> int:
    if val > _ZERO:
        return 1
    if val < _ZERO:
        return -1
    return 0


def _check_no_secret_key_name(key: str, *, context: str = "key") -> None:
    low = key.lower().strip()
    compact = re.sub(r"[^a-z0-9]", "", low)
    tokens = _tokenize_identifier(low)
    for tok in tokens:
        if tok in _FORBIDDEN_KEY_EXACT_TOKENS:
            raise ViewerSafetyError("FORBIDDEN_SECRET_KEY", f"{context} contains forbidden secret/PII token")
    for bad in _FORBIDDEN_KEY_SUBSTRINGS:
        if bad in low or bad.replace("_", "") in compact:
            raise ViewerSafetyError("FORBIDDEN_SECRET_KEY", f"{context} contains forbidden secret/PII token")


def _scan_input_for_secrets_and_drift(obj: Any, *, path: str = "root") -> None:
    """Recursively reject secret keys, raw 0x hex keys/addresses, and Drift identifiers in inputs."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise CollateralStackingError("INVALID_MAPPING_KEY", f"Non-string key at {path}")
            _check_no_secret_key_name(k, context=f"{path}.{k}")
            assert_not_drift(k, context=f"{path}.{k}")
            _scan_input_for_secrets_and_drift(v, path=f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _scan_input_for_secrets_and_drift(item, path=f"{path}[{idx}]")
    elif isinstance(obj, str):
        if _HEX_ADDRESS_OR_KEY_RE.search(obj) or _SECRET_VALUE_RE.search(obj):
            raise ViewerSafetyError("FORBIDDEN_SECRET_VALUE", f"Sensitive hex/token literal at {path}")
        assert_not_drift(obj, context=path)


def _normalize_for_json(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _dec_str(obj)
    if isinstance(obj, float):
        raise CollateralStackingError("FLOAT_IN_OUTPUT", "Float value forbidden in canonical output")
    if isinstance(obj, Mapping):
        return {str(k): _normalize_for_json(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_normalize_for_json(v) for v in obj]
    return obj


def canonical_json(obj: Any) -> str:
    return json.dumps(
        _normalize_for_json(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_snapshot_sha256(payload: Mapping[str, Any]) -> str:
    cleaned = {k: v for k, v in payload.items() if k != "snapshot_sha256"}
    return hashlib.sha256(canonical_json(cleaned).encode("utf-8")).hexdigest()


def verify_snapshot_sha256(payload: Mapping[str, Any]) -> bool:
    digest = payload.get("snapshot_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        return False
    expected = compute_snapshot_sha256(payload)
    return hmac.compare_digest(digest, expected)


def assert_viewer_safe_snapshot(snapshot: Mapping[str, Any]) -> None:
    """Recursively prove a snapshot contains zero secrets, zero raw 0x addresses, and zero floats."""

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                if not isinstance(k, str):
                    raise ViewerSafetyError("NON_STRING_KEY", f"Non-string key at {path}")
                _check_no_secret_key_name(k, context=f"{path}.{k}")
                _walk(v, f"{path}.{k}")
        elif isinstance(node, (list, tuple)):
            for i, item in enumerate(node):
                _walk(item, f"{path}[{i}]")
        elif isinstance(node, float):
            raise ViewerSafetyError("FLOAT_IN_SNAPSHOT", f"Raw float at {path}")
        elif isinstance(node, str):
            if _HEX_ADDRESS_OR_KEY_RE.search(node):
                raise ViewerSafetyError("UNMASKED_HEX_LITERAL", f"Raw 0x hex literal at {path}")
            if _SECRET_VALUE_RE.search(node):
                raise ViewerSafetyError("SECRET_VALUE_LEAK", f"Secret token pattern at {path}")

    _walk(snapshot, "snapshot")


# ===========================================================================
# COMPONENT 1: Yield-Bearing Margin Collateral Stacker
# ===========================================================================
@dataclass(frozen=True)
class JumpRateModel:
    """Exact Decimal Aave/Kamino/Morpho jump-rate utilization-kink borrow curve.

    For utilization ``u in [0, 1]`` and optimal kink ``u* in (0, 1)``:
      - ``u <= u*``: ``r(u) = base_rate + slope1 * (u / u*)``
      - ``u >  u*``: ``excess = (u - u*) / (1 - u*)``
                     ``r(u) = base_rate + slope1 + slope2 * excess + convexity_gamma * slope2 * excess^2``

    Strictly convex across the kink whenever ``slope2 / (1 - u*) > slope1 / u*``
    and ``convexity_gamma >= 0``.
    """

    base_rate: Decimal
    slope1: Decimal
    slope2: Decimal
    kink_utilization: Decimal
    convexity_gamma: Decimal = _ZERO

    def __post_init__(self) -> None:
        b = _require_decimal(self.base_rate, "base_rate", minimum=_ZERO, maximum=Decimal("5"))
        s1 = _require_decimal(self.slope1, "slope1", minimum=_ZERO, maximum=Decimal("5"))
        s2 = _require_decimal(self.slope2, "slope2", minimum=_ZERO, maximum=Decimal("50"))
        k = _require_decimal(
            self.kink_utilization,
            "kink_utilization",
            allow_zero=False,
            minimum=Decimal("0.01"),
            maximum=Decimal("0.99"),
        )
        g = _require_decimal(self.convexity_gamma, "convexity_gamma", minimum=_ZERO, maximum=Decimal("10"))
        object.__setattr__(self, "base_rate", b)
        object.__setattr__(self, "slope1", s1)
        object.__setattr__(self, "slope2", s2)
        object.__setattr__(self, "kink_utilization", k)
        object.__setattr__(self, "convexity_gamma", g)

    def borrow_rate_at(self, utilization: Decimal | int | str) -> Decimal:
        u = _require_decimal(utilization, "utilization", minimum=_ZERO, maximum=_ONE)
        with localcontext(_CALC_CTX):
            if u <= self.kink_utilization:
                return self.base_rate + self.slope1 * (u / self.kink_utilization)
            excess = (u - self.kink_utilization) / (_ONE - self.kink_utilization)
            return (
                self.base_rate
                + self.slope1
                + self.slope2 * excess
                + self.convexity_gamma * self.slope2 * excess * excess
            )

    def rate_at_kink(self) -> Decimal:
        with localcontext(_CALC_CTX):
            return self.base_rate + self.slope1

    def kink_excess_surcharge(self, utilization: Decimal | int | str) -> Decimal:
        u = _require_decimal(utilization, "utilization", minimum=_ZERO, maximum=_ONE)
        with localcontext(_CALC_CTX):
            r_u = self.borrow_rate_at(u)
            r_kink = self.rate_at_kink()
            return r_u - r_kink if r_u > r_kink else _ZERO

    def marginal_slope_at(self, utilization: Decimal | int | str) -> Decimal:
        """Exact first derivative dr/du at utilization u (right derivative at u == kink)."""
        u = _require_decimal(utilization, "utilization", minimum=_ZERO, maximum=_ONE)
        with localcontext(_CALC_CTX):
            if u < self.kink_utilization:
                return self.slope1 / self.kink_utilization
            denom = _ONE - self.kink_utilization
            excess = (u - self.kink_utilization) / denom
            return (self.slope2 / denom) * (_ONE + _TWO * self.convexity_gamma * excess)


@dataclass(frozen=True)
class CollateralInstrumentSpec:
    """Institutional collateral instrument specification for margin stacking."""

    instrument_id: str
    venue: str
    protocol: str
    asset_class: str
    base_yield: Decimal
    haircut: Decimal
    effective_ltv: Decimal
    liquidation_ltv: Decimal
    depeg_sigma: Decimal
    smart_contract_risk_apr: Decimal
    utilization: Decimal
    jump_rate_model: JumpRateModel
    borrow_exposure_ratio: Decimal
    kink_liquidity_penalty_weight: Decimal
    hedge_financing_cost: Decimal
    redemption_queue_hours: Decimal
    max_redemption_queue_hours: Decimal
    available_redemption_liquidity_usd: Decimal
    max_weight: Decimal
    is_delta_neutral: bool = True
    is_offshore: bool = False
    program_id: str | None = None
    ts_ms: int = DEFAULT_REFERENCE_NOW_MS

    def __post_init__(self) -> None:
        iid = _require_ident(self.instrument_id, "instrument_id")
        venue = _require_ident(self.venue, "venue")
        protocol = _require_ident(self.protocol, "protocol")
        ac = _require_ident(self.asset_class, "asset_class")
        if self.program_id is not None and not isinstance(self.program_id, str):
            raise CollateralStackingError("INVALID_PROGRAM_ID", "program_id must be str or None")

        base_y = _require_decimal(
            self.base_yield, "base_yield", allow_negative=True, minimum=Decimal("-1"), maximum=Decimal("5")
        )
        hc = _require_decimal(self.haircut, "haircut", minimum=_ZERO, maximum=Decimal("0.95"))
        eff_ltv = _require_decimal(self.effective_ltv, "effective_ltv", minimum=_ZERO, maximum=Decimal("0.99"))
        liq_ltv = _require_decimal(
            self.liquidation_ltv, "liquidation_ltv", allow_zero=False, minimum=Decimal("0.05"), maximum=_ONE
        )
        sig = _require_decimal(self.depeg_sigma, "depeg_sigma", minimum=_ZERO, maximum=Decimal("0.50"))
        sc_risk = _require_decimal(
            self.smart_contract_risk_apr, "smart_contract_risk_apr", minimum=_ZERO, maximum=Decimal("1")
        )
        util = _require_decimal(self.utilization, "utilization", minimum=_ZERO, maximum=_ONE)
        if not isinstance(self.jump_rate_model, JumpRateModel):
            raise CollateralStackingError("INVALID_JUMP_RATE_MODEL", "jump_rate_model must be JumpRateModel")
        b_exp = _require_decimal(
            self.borrow_exposure_ratio, "borrow_exposure_ratio", minimum=_ZERO, maximum=Decimal("2")
        )
        k_pen = _require_decimal(
            self.kink_liquidity_penalty_weight, "kink_liquidity_penalty_weight", minimum=_ZERO, maximum=_ONE
        )
        h_cost = _require_decimal(
            self.hedge_financing_cost, "hedge_financing_cost", minimum=_ZERO, maximum=Decimal("2")
        )
        q_h = _require_decimal(self.redemption_queue_hours, "redemption_queue_hours", minimum=_ZERO)
        max_q_h = _require_decimal(self.max_redemption_queue_hours, "max_redemption_queue_hours", minimum=_ZERO)
        avail_liq = _require_decimal(
            self.available_redemption_liquidity_usd, "available_redemption_liquidity_usd", minimum=_ZERO
        )
        max_w = _require_decimal(self.max_weight, "max_weight", minimum=_ZERO, maximum=_ONE)
        dn = _require_bool(self.is_delta_neutral, "is_delta_neutral")
        offshore = _require_bool(self.is_offshore, "is_offshore")
        ts = _require_int(self.ts_ms, "ts_ms", minimum=1, maximum=_MAX_TS_MS)

        object.__setattr__(self, "instrument_id", iid)
        object.__setattr__(self, "venue", venue)
        object.__setattr__(self, "protocol", protocol)
        object.__setattr__(self, "asset_class", ac)
        object.__setattr__(self, "base_yield", base_y)
        object.__setattr__(self, "haircut", hc)
        object.__setattr__(self, "effective_ltv", eff_ltv)
        object.__setattr__(self, "liquidation_ltv", liq_ltv)
        object.__setattr__(self, "depeg_sigma", sig)
        object.__setattr__(self, "smart_contract_risk_apr", sc_risk)
        object.__setattr__(self, "utilization", util)
        object.__setattr__(self, "borrow_exposure_ratio", b_exp)
        object.__setattr__(self, "kink_liquidity_penalty_weight", k_pen)
        object.__setattr__(self, "hedge_financing_cost", h_cost)
        object.__setattr__(self, "redemption_queue_hours", q_h)
        object.__setattr__(self, "max_redemption_queue_hours", max_q_h)
        object.__setattr__(self, "available_redemption_liquidity_usd", avail_liq)
        object.__setattr__(self, "max_weight", max_w)
        object.__setattr__(self, "is_delta_neutral", dn)
        object.__setattr__(self, "is_offshore", offshore)
        object.__setattr__(self, "ts_ms", ts)


@dataclass(frozen=True)
class CollateralEvaluation:
    """Exact yield decomposition & safety-gate evaluation for one collateral instrument."""

    instrument_id: str
    venue: str
    protocol: str
    asset_class: str
    base_yield: Decimal
    jump_rate_borrow_apr: Decimal
    jump_rate_marginal_slope: Decimal
    borrow_cost_at_utilization_kink: Decimal
    haircut: Decimal
    haircut_opportunity_cost: Decimal
    five_sigma_depeg_shock: Decimal
    liquidation_buffer: Decimal
    buffer_surplus_after_5sigma: Decimal
    tail_depeg_reserve: Decimal
    effective_net_yield: Decimal
    utilization: Decimal
    kink_utilization: Decimal
    above_kink: bool
    redemption_queue_hours: Decimal
    available_redemption_liquidity_usd: Decimal
    max_capacity_by_liquidity_usd: Decimal
    is_instant_liquidity: bool
    is_delta_neutral: bool
    eligible: bool
    reject_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "venue": self.venue,
            "protocol": self.protocol,
            "asset_class": self.asset_class,
            "base_yield_apr": _dec_str(_q(self.base_yield, _Q6)),
            "base_yield_bps": _dec_str(_q2(self.base_yield * _BPS)),
            "jump_rate_borrow_apr": _dec_str(_q(self.jump_rate_borrow_apr, _Q6)),
            "jump_rate_marginal_slope": _dec_str(_q(self.jump_rate_marginal_slope, _Q4)),
            "borrow_cost_at_utilization_kink_apr": _dec_str(_q(self.borrow_cost_at_utilization_kink, _Q6)),
            "borrow_cost_at_utilization_kink_bps": _dec_str(_q2(self.borrow_cost_at_utilization_kink * _BPS)),
            "haircut": _dec_str(_q(self.haircut, _Q4)),
            "haircut_opportunity_cost_apr": _dec_str(_q(self.haircut_opportunity_cost, _Q6)),
            "haircut_opportunity_cost_bps": _dec_str(_q2(self.haircut_opportunity_cost * _BPS)),
            "five_sigma_depeg_shock": _dec_str(_q(self.five_sigma_depeg_shock, _Q6)),
            "liquidation_buffer": _dec_str(_q(self.liquidation_buffer, _Q6)),
            "buffer_surplus_after_5sigma": _dec_str(_q(self.buffer_surplus_after_5sigma, _Q6)),
            "tail_depeg_reserve_apr": _dec_str(_q(self.tail_depeg_reserve, _Q6)),
            "tail_depeg_reserve_bps": _dec_str(_q2(self.tail_depeg_reserve * _BPS)),
            "effective_net_yield_apr": _dec_str(_q(self.effective_net_yield, _Q6)),
            "effective_net_yield_bps": _dec_str(_q2(self.effective_net_yield * _BPS)),
            "utilization": _dec_str(_q(self.utilization, _Q4)),
            "kink_utilization": _dec_str(_q(self.kink_utilization, _Q4)),
            "above_kink": self.above_kink,
            "redemption_queue_hours": _dec_str(_q2(self.redemption_queue_hours)),
            "available_redemption_liquidity_usd": _dec_str(_q2(self.available_redemption_liquidity_usd)),
            "max_capacity_by_liquidity_usd": _dec_str(_q2(self.max_capacity_by_liquidity_usd)),
            "is_instant_liquidity": self.is_instant_liquidity,
            "is_delta_neutral": self.is_delta_neutral,
            "eligible": self.eligible,
            "reject_reasons": list(self.reject_reasons),
        }


@dataclass(frozen=True)
class CollateralAllocationLine:
    """Single instrument line in the optimal stacked collateral mix."""

    instrument_id: str
    venue: str
    allocated_usd: Decimal
    weight: Decimal
    effective_net_yield: Decimal
    annualized_net_yield_usd: Decimal
    usable_margin_usd: Decimal
    is_instant_liquidity: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "venue": self.venue,
            "allocated_usd": _dec_str(_q2(self.allocated_usd)),
            "weight": _dec_str(_q(self.weight, _Q6)),
            "effective_net_yield_apr": _dec_str(_q(self.effective_net_yield, _Q6)),
            "effective_net_yield_bps": _dec_str(_q2(self.effective_net_yield * _BPS)),
            "annualized_net_yield_usd": _dec_str(_q2(self.annualized_net_yield_usd)),
            "usable_margin_usd": _dec_str(_q2(self.usable_margin_usd)),
            "is_instant_liquidity": self.is_instant_liquidity,
        }


@dataclass(frozen=True)
class CollateralStackingResult:
    """Complete deterministic output of ``CollateralStackingOptimizer``."""

    as_of_ms: int
    total_equity_usd: Decimal
    allocated_collateral_usd: Decimal
    unallocated_cash_reserve_usd: Decimal
    effective_usable_margin_usd: Decimal
    portfolio_weighted_haircut: Decimal
    instant_liquidity_frac: Decimal
    weighted_base_yield_apr: Decimal
    weighted_effective_net_yield_apr: Decimal
    baseline_cash_yield_apr: Decimal
    incremental_yield_boost_bps: Decimal
    incremental_annualized_yield_usd: Decimal
    directional_delta_added: Decimal
    drift_hard_blocked: bool
    drift_blocked_count: int
    evaluations: tuple[CollateralEvaluation, ...]
    allocations: tuple[CollateralAllocationLine, ...]
    rejected_instruments: tuple[dict[str, Any], ...]
    snapshot_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_ms": self.as_of_ms,
            "total_equity_usd": _dec_str(_q2(self.total_equity_usd)),
            "allocated_collateral_usd": _dec_str(_q2(self.allocated_collateral_usd)),
            "unallocated_cash_reserve_usd": _dec_str(_q2(self.unallocated_cash_reserve_usd)),
            "effective_usable_margin_usd": _dec_str(_q2(self.effective_usable_margin_usd)),
            "portfolio_weighted_haircut": _dec_str(_q(self.portfolio_weighted_haircut, _Q6)),
            "instant_liquidity_frac": _dec_str(_q(self.instant_liquidity_frac, _Q6)),
            "weighted_base_yield_apr": _dec_str(_q(self.weighted_base_yield_apr, _Q6)),
            "weighted_base_yield_bps": _dec_str(_q2(self.weighted_base_yield_apr * _BPS)),
            "weighted_effective_net_yield_apr": _dec_str(_q(self.weighted_effective_net_yield_apr, _Q6)),
            "weighted_effective_net_yield_bps": _dec_str(_q2(self.weighted_effective_net_yield_apr * _BPS)),
            "baseline_cash_yield_apr": _dec_str(_q(self.baseline_cash_yield_apr, _Q6)),
            "incremental_yield_boost_bps": _dec_str(_q2(self.incremental_yield_boost_bps)),
            "incremental_annualized_yield_usd": _dec_str(_q2(self.incremental_annualized_yield_usd)),
            "directional_delta_added": _dec_str(self.directional_delta_added),
            "drift_hard_blocked": self.drift_hard_blocked,
            "drift_blocked_count": self.drift_blocked_count,
            "evaluated_count": len(self.evaluations),
            "eligible_count": sum(1 for e in self.evaluations if e.eligible),
            "evaluations": [e.to_dict() for e in self.evaluations],
            "optimal_mix": [a.to_dict() for a in self.allocations],
            "rejected_instruments": list(self.rejected_instruments),
            "snapshot_sha256": self.snapshot_sha256,
        }


def default_collateral_universe(now_ms: int = DEFAULT_REFERENCE_NOW_MS) -> tuple[CollateralInstrumentSpec, ...]:
    """Return the 10 canonical APEX collateral instruments (Drift explicitly excluded)."""
    ts = _require_int(now_ms, "now_ms", minimum=1, maximum=_MAX_TS_MS)
    return (
        CollateralInstrumentSpec(
            instrument_id="TBILL_SGOV",
            venue="ibkr_tradfi",
            protocol="ishares_sgov",
            asset_class="US_TREASURY_BILL",
            base_yield=Decimal("0.0465"),
            haircut=Decimal("0.0200"),
            effective_ltv=Decimal("0.7000"),
            liquidation_ltv=Decimal("0.9200"),
            depeg_sigma=Decimal("0.0005"),
            smart_contract_risk_apr=Decimal("0.0005"),
            utilization=Decimal("0.3000"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0050"),
                slope1=Decimal("0.0150"),
                slope2=Decimal("0.1500"),
                kink_utilization=Decimal("0.9000"),
                convexity_gamma=Decimal("0.10"),
            ),
            borrow_exposure_ratio=Decimal("0"),
            kink_liquidity_penalty_weight=Decimal("0.05"),
            hedge_financing_cost=Decimal("0"),
            redemption_queue_hours=Decimal("1"),
            max_redemption_queue_hours=Decimal("24"),
            available_redemption_liquidity_usd=Decimal("50000000"),
            max_weight=Decimal("0.35"),
            is_delta_neutral=True,
            is_offshore=False,
            ts_ms=ts,
        ),
        CollateralInstrumentSpec(
            instrument_id="SPX_BOX_R1",
            venue="ibkr_cboe",
            protocol="spx_european_box",
            asset_class="EUROPEAN_BOX_SPREAD",
            base_yield=Decimal("0.0495"),
            haircut=Decimal("0.0150"),
            effective_ltv=Decimal("0.7200"),
            liquidation_ltv=Decimal("0.9400"),
            depeg_sigma=Decimal("0.0004"),
            smart_contract_risk_apr=Decimal("0.0005"),
            utilization=Decimal("0.3500"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0040"),
                slope1=Decimal("0.0120"),
                slope2=Decimal("0.1200"),
                kink_utilization=Decimal("0.9000"),
                convexity_gamma=Decimal("0.10"),
            ),
            borrow_exposure_ratio=Decimal("0"),
            kink_liquidity_penalty_weight=Decimal("0.05"),
            hedge_financing_cost=Decimal("0"),
            redemption_queue_hours=Decimal("1"),
            max_redemption_queue_hours=Decimal("24"),
            available_redemption_liquidity_usd=Decimal("40000000"),
            max_weight=Decimal("0.30"),
            is_delta_neutral=True,
            is_offshore=False,
            ts_ms=ts,
        ),
        CollateralInstrumentSpec(
            instrument_id="DERIBIT_BOX",
            venue="deribit",
            protocol="deribit_linear_box",
            asset_class="CRYPTO_EUROPEAN_BOX",
            base_yield=Decimal("0.0620"),
            haircut=Decimal("0.0500"),
            effective_ltv=Decimal("0.6500"),
            liquidation_ltv=Decimal("0.8800"),
            depeg_sigma=Decimal("0.0020"),
            smart_contract_risk_apr=Decimal("0.0040"),
            utilization=Decimal("0.4500"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0100"),
                slope1=Decimal("0.0300"),
                slope2=Decimal("0.4000"),
                kink_utilization=Decimal("0.8500"),
                convexity_gamma=Decimal("0.20"),
            ),
            borrow_exposure_ratio=Decimal("0"),
            kink_liquidity_penalty_weight=Decimal("0.10"),
            hedge_financing_cost=Decimal("0"),
            redemption_queue_hours=Decimal("2"),
            max_redemption_queue_hours=Decimal("24"),
            available_redemption_liquidity_usd=Decimal("8000000"),
            max_weight=Decimal("0.20"),
            is_delta_neutral=True,
            is_offshore=True,
            ts_ms=ts,
        ),
        CollateralInstrumentSpec(
            instrument_id="USDC_AAVE_V3",
            venue="ethereum_aave_v3",
            protocol="aave_v3",
            asset_class="DEFI_LENDING_USDC",
            base_yield=Decimal("0.0580"),
            haircut=Decimal("0.0500"),
            effective_ltv=Decimal("0.7000"),
            liquidation_ltv=Decimal("0.8800"),
            depeg_sigma=Decimal("0.0030"),
            smart_contract_risk_apr=Decimal("0.0030"),
            utilization=Decimal("0.7800"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0000"),
                slope1=Decimal("0.0550"),
                slope2=Decimal("0.7500"),
                kink_utilization=Decimal("0.9000"),
                convexity_gamma=Decimal("0.15"),
            ),
            borrow_exposure_ratio=Decimal("0.05"),
            kink_liquidity_penalty_weight=Decimal("0.15"),
            hedge_financing_cost=Decimal("0"),
            redemption_queue_hours=Decimal("0"),
            max_redemption_queue_hours=Decimal("4"),
            available_redemption_liquidity_usd=Decimal("25000000"),
            max_weight=Decimal("0.20"),
            is_delta_neutral=True,
            is_offshore=False,
            ts_ms=ts,
        ),
        CollateralInstrumentSpec(
            instrument_id="USDC_MORPHO_BLUE",
            venue="ethereum_morpho_blue",
            protocol="morpho_blue",
            asset_class="DEFI_LENDING_USDC",
            base_yield=Decimal("0.0710"),
            haircut=Decimal("0.0600"),
            effective_ltv=Decimal("0.6800"),
            liquidation_ltv=Decimal("0.8600"),
            depeg_sigma=Decimal("0.0035"),
            smart_contract_risk_apr=Decimal("0.0045"),
            utilization=Decimal("0.8200"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0050"),
                slope1=Decimal("0.0600"),
                slope2=Decimal("0.9000"),
                kink_utilization=Decimal("0.9000"),
                convexity_gamma=Decimal("0.25"),
            ),
            borrow_exposure_ratio=Decimal("0.05"),
            kink_liquidity_penalty_weight=Decimal("0.15"),
            hedge_financing_cost=Decimal("0"),
            redemption_queue_hours=Decimal("0"),
            max_redemption_queue_hours=Decimal("4"),
            available_redemption_liquidity_usd=Decimal("12000000"),
            max_weight=Decimal("0.18"),
            is_delta_neutral=True,
            is_offshore=False,
            ts_ms=ts,
        ),
        CollateralInstrumentSpec(
            instrument_id="USDC_KAMINO",
            venue="solana_kamino",
            protocol="kamino_lend",
            asset_class="DEFI_LENDING_USDC",
            base_yield=Decimal("0.0760"),
            haircut=Decimal("0.0700"),
            effective_ltv=Decimal("0.6500"),
            liquidation_ltv=Decimal("0.8500"),
            depeg_sigma=Decimal("0.0040"),
            smart_contract_risk_apr=Decimal("0.0055"),
            utilization=Decimal("0.8000"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0050"),
                slope1=Decimal("0.0650"),
                slope2=Decimal("1.0000"),
                kink_utilization=Decimal("0.8500"),
                convexity_gamma=Decimal("0.25"),
            ),
            borrow_exposure_ratio=Decimal("0.05"),
            kink_liquidity_penalty_weight=Decimal("0.15"),
            hedge_financing_cost=Decimal("0"),
            redemption_queue_hours=Decimal("0"),
            max_redemption_queue_hours=Decimal("4"),
            available_redemption_liquidity_usd=Decimal("10000000"),
            max_weight=Decimal("0.15"),
            is_delta_neutral=True,
            is_offshore=False,
            ts_ms=ts,
        ),
        CollateralInstrumentSpec(
            instrument_id="HYPERLEND_USDC",
            venue="hyperevm_hyperlend",
            protocol="hyperlend",
            asset_class="DEFI_LENDING_USDC",
            base_yield=Decimal("0.0690"),
            haircut=Decimal("0.0700"),
            effective_ltv=Decimal("0.6500"),
            liquidation_ltv=Decimal("0.8500"),
            depeg_sigma=Decimal("0.0045"),
            smart_contract_risk_apr=Decimal("0.0060"),
            utilization=Decimal("0.7600"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0050"),
                slope1=Decimal("0.0600"),
                slope2=Decimal("0.8500"),
                kink_utilization=Decimal("0.8500"),
                convexity_gamma=Decimal("0.20"),
            ),
            borrow_exposure_ratio=Decimal("0.05"),
            kink_liquidity_penalty_weight=Decimal("0.15"),
            hedge_financing_cost=Decimal("0"),
            redemption_queue_hours=Decimal("0"),
            max_redemption_queue_hours=Decimal("4"),
            available_redemption_liquidity_usd=Decimal("6000000"),
            max_weight=Decimal("0.15"),
            is_delta_neutral=True,
            is_offshore=False,
            ts_ms=ts,
        ),
        CollateralInstrumentSpec(
            instrument_id="SUSDE_STAKED",
            venue="ethereum_ethena",
            protocol="ethena_susde",
            asset_class="YIELD_SYNTHETIC_USD",
            base_yield=Decimal("0.1180"),
            haircut=Decimal("0.1000"),
            effective_ltv=Decimal("0.6000"),
            liquidation_ltv=Decimal("0.8200"),
            depeg_sigma=Decimal("0.0080"),
            smart_contract_risk_apr=Decimal("0.0090"),
            utilization=Decimal("0.6500"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0100"),
                slope1=Decimal("0.0400"),
                slope2=Decimal("0.6000"),
                kink_utilization=Decimal("0.8500"),
                convexity_gamma=Decimal("0.20"),
            ),
            borrow_exposure_ratio=Decimal("0.05"),
            kink_liquidity_penalty_weight=Decimal("0.15"),
            hedge_financing_cost=Decimal("0.0040"),
            redemption_queue_hours=Decimal("168"),
            max_redemption_queue_hours=Decimal("168"),
            available_redemption_liquidity_usd=Decimal("5000000"),
            max_weight=Decimal("0.15"),
            is_delta_neutral=True,
            is_offshore=False,
            ts_ms=ts,
        ),
        CollateralInstrumentSpec(
            instrument_id="WSTETH",
            venue="ethereum_lido_hl_hedged",
            protocol="lido_wsteth_1x_hedged",
            asset_class="DELTA_HEDGED_LST",
            base_yield=Decimal("0.0720"),  # ~3.2% ETH staking + ~4.0% short-perp funding carry
            haircut=Decimal("0.1200"),
            effective_ltv=Decimal("0.6000"),
            liquidation_ltv=Decimal("0.8200"),
            depeg_sigma=Decimal("0.0100"),
            smart_contract_risk_apr=Decimal("0.0050"),
            utilization=Decimal("0.5500"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0050"),
                slope1=Decimal("0.0300"),
                slope2=Decimal("0.5000"),
                kink_utilization=Decimal("0.8500"),
                convexity_gamma=Decimal("0.15"),
            ),
            borrow_exposure_ratio=Decimal("0.05"),
            kink_liquidity_penalty_weight=Decimal("0.10"),
            hedge_financing_cost=Decimal("0.0080"),
            redemption_queue_hours=Decimal("12"),
            max_redemption_queue_hours=Decimal("72"),
            available_redemption_liquidity_usd=Decimal("15000000"),
            max_weight=Decimal("0.10"),
            is_delta_neutral=True,
            is_offshore=False,
            ts_ms=ts,
        ),
        CollateralInstrumentSpec(
            instrument_id="JITOSOL",
            venue="solana_jito_hl_hedged",
            protocol="jito_sol_1x_hedged",
            asset_class="DELTA_HEDGED_LST",
            base_yield=Decimal("0.0940"),  # ~7.4% JitoSOL staking+MEV + ~2.0% hedged basis
            haircut=Decimal("0.1500"),
            effective_ltv=Decimal("0.5800"),
            liquidation_ltv=Decimal("0.8200"),
            depeg_sigma=Decimal("0.0120"),
            smart_contract_risk_apr=Decimal("0.0075"),
            utilization=Decimal("0.6000"),
            jump_rate_model=JumpRateModel(
                base_rate=Decimal("0.0050"),
                slope1=Decimal("0.0350"),
                slope2=Decimal("0.6500"),
                kink_utilization=Decimal("0.8500"),
                convexity_gamma=Decimal("0.20"),
            ),
            borrow_exposure_ratio=Decimal("0.05"),
            kink_liquidity_penalty_weight=Decimal("0.10"),
            hedge_financing_cost=Decimal("0.0110"),
            redemption_queue_hours=Decimal("24"),
            max_redemption_queue_hours=Decimal("72"),
            available_redemption_liquidity_usd=Decimal("8000000"),
            max_weight=Decimal("0.10"),
            is_delta_neutral=True,
            is_offshore=False,
            ts_ms=ts,
        ),
    )


class CollateralStackingOptimizer:
    """Institutional exact-Decimal yield-bearing margin collateral optimizer.

    Enforces:
      - Hard Drift blocklist (``drift``, ``drift_v2``, ``dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH``).
      - Exact Effective Net Yield decomposition with jump-rate kink convexity.
      - 5-sigma depeg liquidation buffer fail-closed gate.
      - Redemption queue & pool utilization liquidity gate.
      - Zero directional market risk added (non-USD LST collateral must be 1x delta-hedged).
    """

    def __init__(
        self,
        *,
        opportunity_cost_apr: Decimal = DEFAULT_OPPORTUNITY_COST_APR,
        tail_hazard_weight: Decimal = DEFAULT_TAIL_HAZARD_WEIGHT,
        min_safety_cushion: Decimal = DEFAULT_MIN_SAFETY_CUSHION,
        max_5sigma_depeg_cap: Decimal = DEFAULT_MAX_5SIGMA_DEPEG_CAP,
        max_utilization_hard_cap: Decimal = DEFAULT_MAX_UTILIZATION_HARD_CAP,
        min_exit_coverage_ratio: Decimal = DEFAULT_MIN_EXIT_COVERAGE_RATIO,
        min_instant_liquidity_weight: Decimal = DEFAULT_MIN_INSTANT_LIQUIDITY_WEIGHT,
        max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
    ) -> None:
        self.opportunity_cost_apr = _require_decimal(
            opportunity_cost_apr, "opportunity_cost_apr", minimum=_ZERO, maximum=Decimal("2")
        )
        self.tail_hazard_weight = _require_decimal(
            tail_hazard_weight, "tail_hazard_weight", minimum=_ZERO, maximum=_ONE
        )
        self.min_safety_cushion = _require_decimal(
            min_safety_cushion, "min_safety_cushion", minimum=_ZERO, maximum=Decimal("0.50")
        )
        self.max_5sigma_depeg_cap = _require_decimal(
            max_5sigma_depeg_cap, "max_5sigma_depeg_cap", allow_zero=False, minimum=Decimal("0.01"), maximum=_ONE
        )
        self.max_utilization_hard_cap = _require_decimal(
            max_utilization_hard_cap,
            "max_utilization_hard_cap",
            allow_zero=False,
            minimum=Decimal("0.50"),
            maximum=_ONE,
        )
        self.min_exit_coverage_ratio = _require_decimal(
            min_exit_coverage_ratio, "min_exit_coverage_ratio", allow_zero=False, minimum=_ONE
        )
        self.min_instant_liquidity_weight = _require_decimal(
            min_instant_liquidity_weight, "min_instant_liquidity_weight", minimum=_ZERO, maximum=_ONE
        )
        self.max_quote_age_ms = _require_int(max_quote_age_ms, "max_quote_age_ms", minimum=0)

    def evaluate_instrument(
        self,
        instrument: CollateralInstrumentSpec,
        *,
        now_ms: int = DEFAULT_REFERENCE_NOW_MS,
        opportunity_cost_apr: Decimal | None = None,
        max_age_ms: int | None = None,
        raise_on_drift: bool = True,
    ) -> CollateralEvaluation:
        """Evaluate one collateral instrument with exact Decimal math and fail-closed safety gates."""
        if not isinstance(instrument, CollateralInstrumentSpec):
            raise CollateralStackingError(
                "INVALID_INSTRUMENT", "instrument must be a CollateralInstrumentSpec"
            )
        opp_rate = (
            self.opportunity_cost_apr
            if opportunity_cost_apr is None
            else _require_decimal(opportunity_cost_apr, "opportunity_cost_apr", minimum=_ZERO, maximum=Decimal("2"))
        )
        age_cap = (
            self.max_quote_age_ms
            if max_age_ms is None
            else _require_int(max_age_ms, "max_age_ms", minimum=0)
        )
        _validate_timestamp(instrument.ts_ms, now_ms=now_ms, max_age_ms=age_cap, name=f"{instrument.instrument_id}.ts_ms")

        # Hard Drift protocol blocklist check (always first!)
        drift_hit = any(
            is_drift_blocked(val)
            for val in (instrument.instrument_id, instrument.venue, instrument.protocol, instrument.program_id)
        )
        if drift_hit:
            if raise_on_drift:
                raise DriftBlockedError(
                    instrument.program_id or instrument.protocol or instrument.venue or instrument.instrument_id,
                    context="CollateralStackingOptimizer.evaluate_instrument",
                )
            return CollateralEvaluation(
                instrument_id=instrument.instrument_id,
                venue=instrument.venue,
                protocol=instrument.protocol,
                asset_class=instrument.asset_class,
                base_yield=instrument.base_yield,
                jump_rate_borrow_apr=_ZERO,
                jump_rate_marginal_slope=_ZERO,
                borrow_cost_at_utilization_kink=_ZERO,
                haircut=instrument.haircut,
                haircut_opportunity_cost=_ZERO,
                five_sigma_depeg_shock=_ZERO,
                liquidation_buffer=_ZERO,
                buffer_surplus_after_5sigma=_ZERO,
                tail_depeg_reserve=_ZERO,
                effective_net_yield=_ZERO,
                utilization=instrument.utilization,
                kink_utilization=instrument.jump_rate_model.kink_utilization,
                above_kink=False,
                redemption_queue_hours=instrument.redemption_queue_hours,
                available_redemption_liquidity_usd=_ZERO,
                max_capacity_by_liquidity_usd=_ZERO,
                is_instant_liquidity=False,
                is_delta_neutral=instrument.is_delta_neutral,
                eligible=False,
                reject_reasons=("DRIFT_PROTOCOL_HARD_BLOCKED",),
            )

        with localcontext(_CALC_CTX):
            jrm = instrument.jump_rate_model
            u = instrument.utilization
            r_jump = jrm.borrow_rate_at(u)
            slope_u = jrm.marginal_slope_at(u)
            kink_surcharge = jrm.kink_excess_surcharge(u)

            borrow_cost_at_kink = _q(
                instrument.borrow_exposure_ratio * r_jump
                + instrument.kink_liquidity_penalty_weight * kink_surcharge
                + instrument.hedge_financing_cost,
                _Q12,
            )
            haircut_opp_cost = _q(instrument.haircut * opp_rate, _Q12)

            five_sigma_shock = _q(_FIVE * instrument.depeg_sigma, _Q12)
            tail_depeg_reserve = _q(
                self.tail_hazard_weight * five_sigma_shock + instrument.smart_contract_risk_apr,
                _Q12,
            )

            # Exact Effective Net Yield identity (context-invariant at 12-decimal fixed point)
            effective_net_yield = (
                instrument.base_yield
                - borrow_cost_at_kink
                - haircut_opp_cost
                - tail_depeg_reserve
            )

            # 5-sigma depeg liquidation buffer calculation
            if instrument.effective_ltv == _ZERO:
                liq_buffer = _ONE
            elif instrument.effective_ltv >= instrument.liquidation_ltv:
                liq_buffer = _ZERO
            else:
                liq_buffer = _ONE - (instrument.effective_ltv / instrument.liquidation_ltv)
            buffer_surplus = liq_buffer - five_sigma_shock

            # Redemption queue & exit coverage liquidity calculation
            max_cap_liq = _q2_down(
                instrument.available_redemption_liquidity_usd / self.min_exit_coverage_ratio
            )
            is_instant = instrument.redemption_queue_hours <= _ONE

        reasons: list[str] = []
        if not instrument.is_delta_neutral:
            reasons.append("UNHEDGED_DIRECTIONAL_RISK")
        if five_sigma_shock > self.max_5sigma_depeg_cap:
            reasons.append("EXCESSIVE_5SIGMA_DEPEG_RISK")
        if buffer_surplus < self.min_safety_cushion:
            reasons.append("INSUFFICIENT_5SIGMA_DEPEG_BUFFER")
        if u >= self.max_utilization_hard_cap:
            reasons.append("UTILIZATION_LIQUIDITY_CRUNCH")
        if instrument.redemption_queue_hours > instrument.max_redemption_queue_hours:
            reasons.append("REDEMPTION_QUEUE_EXCEEDED")
        if instrument.available_redemption_liquidity_usd <= _ZERO or max_cap_liq <= _ZERO:
            reasons.append("INSUFFICIENT_REDEMPTION_LIQUIDITY")

        return CollateralEvaluation(
            instrument_id=instrument.instrument_id,
            venue=instrument.venue,
            protocol=instrument.protocol,
            asset_class=instrument.asset_class,
            base_yield=instrument.base_yield,
            jump_rate_borrow_apr=r_jump,
            jump_rate_marginal_slope=slope_u,
            borrow_cost_at_utilization_kink=borrow_cost_at_kink,
            haircut=instrument.haircut,
            haircut_opportunity_cost=haircut_opp_cost,
            five_sigma_depeg_shock=five_sigma_shock,
            liquidation_buffer=liq_buffer,
            buffer_surplus_after_5sigma=buffer_surplus,
            tail_depeg_reserve=tail_depeg_reserve,
            effective_net_yield=effective_net_yield,
            utilization=u,
            kink_utilization=jrm.kink_utilization,
            above_kink=u > jrm.kink_utilization,
            redemption_queue_hours=instrument.redemption_queue_hours,
            available_redemption_liquidity_usd=instrument.available_redemption_liquidity_usd,
            max_capacity_by_liquidity_usd=max_cap_liq,
            is_instant_liquidity=is_instant,
            is_delta_neutral=instrument.is_delta_neutral,
            eligible=len(reasons) == 0,
            reject_reasons=tuple(reasons),
        )

    def optimize(
        self,
        total_equity_usd: Decimal | int | str,
        instruments: Sequence[CollateralInstrumentSpec] | None = None,
        *,
        now_ms: int = DEFAULT_REFERENCE_NOW_MS,
        opportunity_cost_apr: Decimal | None = None,
        baseline_cash_yield_apr: Decimal | int | str = _ZERO,
        max_age_ms: int | None = None,
        raise_on_drift: bool = True,
    ) -> CollateralStackingResult:
        """Compute optimal zero-directional-risk collateral stack and incremental yield boost."""
        equity = _require_decimal(total_equity_usd, "total_equity_usd", allow_zero=False, minimum=_CENT)
        equity = _q2_down(equity)
        baseline_y = _require_decimal(
            baseline_cash_yield_apr, "baseline_cash_yield_apr", minimum=_ZERO, maximum=Decimal("1")
        )
        now = _require_int(now_ms, "now_ms", minimum=1, maximum=_MAX_TS_MS)

        specs = tuple(default_collateral_universe(now) if instruments is None else instruments)
        if not specs:
            raise CollateralStackingError("EMPTY_UNIVERSE", "instruments cannot be empty")
        seen_ids: set[str] = set()
        for s in specs:
            if not isinstance(s, CollateralInstrumentSpec):
                raise CollateralStackingError("INVALID_INSTRUMENT", "All items must be CollateralInstrumentSpec")
            if s.instrument_id in seen_ids:
                raise CollateralStackingError("DUPLICATE_INSTRUMENT", f"Duplicate instrument_id {s.instrument_id!r}")
            seen_ids.add(s.instrument_id)

        spec_by_id = {s.instrument_id: s for s in specs}
        evaluations: list[CollateralEvaluation] = []
        rejected: list[dict[str, Any]] = []
        drift_blocked_count = 0

        for spec in sorted(specs, key=lambda item: item.instrument_id):
            ev = self.evaluate_instrument(
                spec,
                now_ms=now,
                opportunity_cost_apr=opportunity_cost_apr,
                max_age_ms=max_age_ms,
                raise_on_drift=raise_on_drift,
            )
            evaluations.append(ev)
            if not ev.eligible:
                if "DRIFT_PROTOCOL_HARD_BLOCKED" in ev.reject_reasons:
                    drift_blocked_count += 1
                rejected.append({
                    "instrument_id": ev.instrument_id,
                    "venue": ev.venue,
                    "reasons": list(ev.reject_reasons),
                })

        # Deterministic exact-Decimal constrained greedy stacking:
        #   Pass 1: Satisfy minimum instant-liquidity floor (redemption_queue_hours <= 1h)
        #   Pass 2: Allocate remaining equity to highest net-yield eligible instruments > baseline_y
        alloc_map: dict[str, Decimal] = {}
        remaining = equity
        instant_floor_usd = _q2_down(equity * self.min_instant_liquidity_weight)

        eligible_positive = sorted(
            (ev for ev in evaluations if ev.eligible and ev.effective_net_yield > baseline_y),
            key=lambda ev: (ev.effective_net_yield.copy_negate(), ev.instrument_id),
        )

        def _cap_usd(ev: CollateralEvaluation) -> Decimal:
            spec = spec_by_id[ev.instrument_id]
            weight_cap = _q2_down(equity * spec.max_weight)
            return min(weight_cap, ev.max_capacity_by_liquidity_usd)

        # Pass 1: Instant liquidity sleeve
        instant_filled = _ZERO
        for ev in eligible_positive:
            if not ev.is_instant_liquidity or instant_filled >= instant_floor_usd or remaining <= _ZERO:
                continue
            cap = _cap_usd(ev)
            need = min(instant_floor_usd - instant_filled, remaining, cap)
            if need > _ZERO:
                alloc_map[ev.instrument_id] = need
                instant_filled += need
                remaining -= need

        # Reserve any unfilled instant liquidity requirement in instant Cash USDC
        unmet_instant_reserve = max(_ZERO, instant_floor_usd - instant_filled)
        deployable_remaining = max(_ZERO, remaining - unmet_instant_reserve)

        # Pass 2: Highest Effective Net Yield across all eligible instruments
        for ev in eligible_positive:
            if deployable_remaining <= _ZERO:
                break
            cap = _cap_usd(ev)
            already = alloc_map.get(ev.instrument_id, _ZERO)
            room = cap - already
            if room <= _ZERO:
                continue
            add = min(room, deployable_remaining)
            if add > _ZERO:
                alloc_map[ev.instrument_id] = already + add
                deployable_remaining -= add

        ev_by_id = {ev.instrument_id: ev for ev in evaluations}
        alloc_lines: list[CollateralAllocationLine] = []
        allocated_total = _ZERO
        weighted_base_num = _ZERO
        weighted_net_num = _ZERO
        weighted_haircut_num = _ZERO
        usable_margin_total = _ZERO
        instant_allocated_usd = _ZERO

        with localcontext(_CALC_CTX):
            for iid, amt in sorted(
                alloc_map.items(),
                key=lambda kv: (ev_by_id[kv[0]].effective_net_yield.copy_negate(), kv[0]),
            ):
                ev = ev_by_id[iid]
                w = amt / equity
                ann_net_usd = amt * ev.effective_net_yield
                usable_m = amt * (_ONE - ev.haircut)
                alloc_lines.append(
                    CollateralAllocationLine(
                        instrument_id=iid,
                        venue=ev.venue,
                        allocated_usd=amt,
                        weight=w,
                        effective_net_yield=ev.effective_net_yield,
                        annualized_net_yield_usd=ann_net_usd,
                        usable_margin_usd=usable_m,
                        is_instant_liquidity=ev.is_instant_liquidity,
                    )
                )
                allocated_total += amt
                weighted_base_num += amt * ev.base_yield
                weighted_net_num += ann_net_usd
                weighted_haircut_num += amt * ev.haircut
                usable_margin_total += usable_m
                if ev.is_instant_liquidity:
                    instant_allocated_usd += amt

            unallocated_cash = equity - allocated_total
            # Cash USDC reserve has 0 haircut, instant liquidity, and earns baseline_y
            usable_margin_total += unallocated_cash
            weighted_base_num += unallocated_cash * baseline_y
            weighted_net_num += unallocated_cash * baseline_y
            instant_total_usd = instant_allocated_usd + unallocated_cash

            w_base_apr = weighted_base_num / equity
            w_net_apr = weighted_net_num / equity
            w_haircut = weighted_haircut_num / equity
            instant_frac = instant_total_usd / equity
            boost_apr = w_net_apr - baseline_y
            boost_bps = boost_apr * _BPS
            boost_usd = equity * boost_apr

        # Rank evaluations deterministically by descending effective_net_yield
        sorted_evals = tuple(
            sorted(
                evaluations,
                key=lambda ev: (not ev.eligible, ev.effective_net_yield.copy_negate(), ev.instrument_id),
            )
        )
        res = CollateralStackingResult(
            as_of_ms=now,
            total_equity_usd=equity,
            allocated_collateral_usd=allocated_total,
            unallocated_cash_reserve_usd=unallocated_cash,
            effective_usable_margin_usd=usable_margin_total,
            portfolio_weighted_haircut=w_haircut,
            instant_liquidity_frac=instant_frac,
            weighted_base_yield_apr=w_base_apr,
            weighted_effective_net_yield_apr=w_net_apr,
            baseline_cash_yield_apr=baseline_y,
            incremental_yield_boost_bps=boost_bps,
            incremental_annualized_yield_usd=boost_usd,
            directional_delta_added=_ZERO,
            drift_hard_blocked=True,
            drift_blocked_count=drift_blocked_count,
            evaluations=sorted_evals,
            allocations=tuple(alloc_lines),
            rejected_instruments=tuple(rejected),
            snapshot_sha256="",
        )
        return replace(res, snapshot_sha256=compute_snapshot_sha256(res.to_dict()))


# ===========================================================================
# COMPONENT 2: Unified Cross-Venue Funding Settlement-Clock Optimizer (H5+H6+H7)
# ===========================================================================
@dataclass(frozen=True)
class VenueFundingProfile:
    """Verified venue settlement timetable, fees, and funding cap metadata (GROUND_TRUTH.md §1)."""

    venue: str
    default_interval_h: int
    supported_intervals_h: tuple[int, ...]
    continuous_hourly: bool
    maker_fee_bp: Decimal
    taker_fee_bp: Decimal
    default_cap_per_interval: Decimal
    floor_hourly: Decimal = _ZERO


VENUE_FUNDING_SPECS: Mapping[str, VenueFundingProfile] = {
    "hyperliquid": VenueFundingProfile(
        venue="hyperliquid",
        default_interval_h=1,
        supported_intervals_h=(1,),
        continuous_hourly=True,
        maker_fee_bp=Decimal("1.5"),
        taker_fee_bp=Decimal("4.5"),
        default_cap_per_interval=Decimal("0.0050"),    # +/-0.50%/h measured binding 2026-11-26
        floor_hourly=Decimal("0.0000125"),             # 0.00125%/h = 10.95%/yr
    ),
    "binance": VenueFundingProfile(
        venue="binance",
        default_interval_h=8,
        supported_intervals_h=(1, 4, 8),
        continuous_hourly=False,
        maker_fee_bp=Decimal("2.0"),
        taker_fee_bp=Decimal("5.0"),
        default_cap_per_interval=Decimal("0.0075"),
    ),
    "bybit": VenueFundingProfile(
        venue="bybit",
        default_interval_h=8,
        supported_intervals_h=(1, 4, 8),
        continuous_hourly=False,
        maker_fee_bp=Decimal("2.0"),
        taker_fee_bp=Decimal("5.5"),
        default_cap_per_interval=Decimal("0.0075"),
    ),
    "okx": VenueFundingProfile(
        venue="okx",
        default_interval_h=8,
        supported_intervals_h=(1, 4, 8),
        continuous_hourly=False,
        maker_fee_bp=Decimal("2.0"),
        taker_fee_bp=Decimal("5.0"),
        default_cap_per_interval=Decimal("0.0075"),
    ),
}

# Pre-registered H5 / H6 / H7 thresholds
H5_MIN_CEX_RATE = Decimal("0.00015")          # 1.5 bp per discrete CEX settlement
H5_DRIFT_BETA = Decimal("0.50")               # Drift scaling factor vs discrete funding pressure
H6_MIN_NET_SPREAD_BP = Decimal("3.0")         # Minimum net carry spread after 4-leg fees
H6_DEFAULT_BASIS_HAIRCUT_BP = Decimal("2.0")  # Cross-venue basis slippage haircut
H7_CAP_PIN_UTILIZATION = Decimal("0.90")      # >= 90% of hard funding cap counts as pinned
H7_MIN_DISLOCATION_PREMIUM = Decimal("0.0025")  # >= 25 bp residual perp-spot dislocation
H7_CONVERGENCE_CAPTURE_FRAC = Decimal("0.60")   # Conservative 60% basis snapback capture


def _validate_funding_venue(venue: Any, name: str = "venue") -> str:
    if not isinstance(venue, str) or not venue.strip():
        raise CollateralStackingError("INVALID_VENUE", f"{name} must be a non-empty string")
    assert_not_drift(venue, context=name)
    norm = venue.strip().lower()
    if norm not in VENUE_FUNDING_SPECS:
        raise CollateralStackingError(
            "UNSUPPORTED_VENUE", f"{name}={venue!r} not in {sorted(VENUE_FUNDING_SPECS)}"
        )
    return norm


@dataclass(frozen=True)
class FundingClockInput:
    """Point-in-time cross-venue funding & basis observation for unified H5+H6+H7 scoring."""

    coin: str
    cex_venue: str
    cex_base_interval_h: int
    cex_active_interval_h: int
    cex_funding_rate: Decimal
    cex_cap_per_interval: Decimal
    hl_hourly_funding_rate: Decimal
    hl_prev_hourly_funding_rate: Decimal
    hl_perp_spot_premium: Decimal
    hl_prev_perp_spot_premium: Decimal
    hl_cap_hourly: Decimal = Decimal("0.0050")
    prior_cap_pinned: bool = False
    slippage_side_bp: Decimal = Decimal("1.0")
    basis_haircut_bp: Decimal = H6_DEFAULT_BASIS_HAIRCUT_BP
    spot_hedge_maker_bp: Decimal = Decimal("4.0")   # HL spot maker 4 bp (GROUND_TRUTH.md §1.1)
    spot_hedge_taker_bp: Decimal = Decimal("7.0")   # HL spot taker 7 bp
    spot_borrow_cost_bp: Decimal = _ZERO
    ts_ms: int = DEFAULT_REFERENCE_NOW_MS

    def __post_init__(self) -> None:
        coin = _require_ident(self.coin, "coin").upper()
        assert_not_drift(coin, context="FundingClockInput.coin")
        cex = _validate_funding_venue(self.cex_venue, "cex_venue")
        base_iv = _validate_interval_h(self.cex_base_interval_h, "cex_base_interval_h")
        act_iv = _validate_interval_h(self.cex_active_interval_h, "cex_active_interval_h")
        cex_r = _require_decimal(self.cex_funding_rate, "cex_funding_rate", allow_negative=True)
        cex_cap = _require_decimal(self.cex_cap_per_interval, "cex_cap_per_interval", allow_zero=False)
        hl_r = _require_decimal(self.hl_hourly_funding_rate, "hl_hourly_funding_rate", allow_negative=True)
        hl_prev_r = _require_decimal(
            self.hl_prev_hourly_funding_rate, "hl_prev_hourly_funding_rate", allow_negative=True
        )
        prem = _require_decimal(self.hl_perp_spot_premium, "hl_perp_spot_premium", allow_negative=True)
        prev_prem = _require_decimal(
            self.hl_prev_perp_spot_premium, "hl_prev_perp_spot_premium", allow_negative=True
        )
        hl_cap = _require_decimal(self.hl_cap_hourly, "hl_cap_hourly", allow_zero=False)
        pinned = _require_bool(self.prior_cap_pinned, "prior_cap_pinned")
        slip = _require_decimal(self.slippage_side_bp, "slippage_side_bp", minimum=_ZERO)
        bh = _require_decimal(self.basis_haircut_bp, "basis_haircut_bp", minimum=_ZERO)
        sm = _require_decimal(self.spot_hedge_maker_bp, "spot_hedge_maker_bp", minimum=_ZERO)
        st = _require_decimal(self.spot_hedge_taker_bp, "spot_hedge_taker_bp", minimum=_ZERO)
        sb = _require_decimal(self.spot_borrow_cost_bp, "spot_borrow_cost_bp", minimum=_ZERO)
        ts = _require_int(self.ts_ms, "ts_ms", minimum=1, maximum=_MAX_TS_MS)

        object.__setattr__(self, "coin", coin)
        object.__setattr__(self, "cex_venue", cex)
        object.__setattr__(self, "cex_base_interval_h", base_iv)
        object.__setattr__(self, "cex_active_interval_h", act_iv)
        object.__setattr__(self, "cex_funding_rate", cex_r)
        object.__setattr__(self, "cex_cap_per_interval", cex_cap)
        object.__setattr__(self, "hl_hourly_funding_rate", hl_r)
        object.__setattr__(self, "hl_prev_hourly_funding_rate", hl_prev_r)
        object.__setattr__(self, "hl_perp_spot_premium", prem)
        object.__setattr__(self, "hl_prev_perp_spot_premium", prev_prem)
        object.__setattr__(self, "hl_cap_hourly", hl_cap)
        object.__setattr__(self, "prior_cap_pinned", pinned)
        object.__setattr__(self, "slippage_side_bp", slip)
        object.__setattr__(self, "basis_haircut_bp", bh)
        object.__setattr__(self, "spot_hedge_maker_bp", sm)
        object.__setattr__(self, "spot_hedge_taker_bp", st)
        object.__setattr__(self, "spot_borrow_cost_bp", sb)
        object.__setattr__(self, "ts_ms", ts)


@dataclass(frozen=True)
class H5SettlementDriftSignal:
    """H5 Settlement-Hour Drift signal around discrete CEX settlement snapshots."""

    coin: str
    cex_venue: str
    now_ms: int
    window_phase: str
    settlement_ms: int
    cex_active_interval_h: int
    interval_shortened: bool
    cex_funding_rate: Decimal
    hl_hourly_funding_rate: Decimal
    hourly_funding_divergence: Decimal
    direction: int
    expected_gross_drift_bp: Decimal
    maker_rt_fee_bp: Decimal
    taker_rt_fee_bp: Decimal
    slippage_rt_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    tradeable_maker: bool
    tradeable_taker: bool
    action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "coin": self.coin,
            "cex_venue": self.cex_venue,
            "now_ms": self.now_ms,
            "window_phase": self.window_phase,
            "settlement_ms": self.settlement_ms,
            "cex_active_interval_h": self.cex_active_interval_h,
            "interval_shortened": self.interval_shortened,
            "cex_funding_rate": _dec_str(_q(self.cex_funding_rate, _Q6)),
            "hl_hourly_funding_rate": _dec_str(_q(self.hl_hourly_funding_rate, _Q6)),
            "hourly_funding_divergence": _dec_str(_q(self.hourly_funding_divergence, _Q6)),
            "direction": self.direction,
            "expected_gross_drift_bp": _dec_str(_q2(self.expected_gross_drift_bp)),
            "maker_rt_fee_bp": _dec_str(_q2(self.maker_rt_fee_bp)),
            "taker_rt_fee_bp": _dec_str(_q2(self.taker_rt_fee_bp)),
            "slippage_rt_bp": _dec_str(_q2(self.slippage_rt_bp)),
            "expected_net_maker_bp": _dec_str(_q2(self.expected_net_maker_bp)),
            "expected_net_taker_bp": _dec_str(_q2(self.expected_net_taker_bp)),
            "tradeable_maker": self.tradeable_maker,
            "tradeable_taker": self.tradeable_taker,
            "action": self.action,
        }


@dataclass(frozen=True)
class H6ScheduleMismatchSignal:
    """H6 Schedule-Mismatch Carry Rotation signal across mismatched settlement timetables."""

    coin: str
    leg_a_venue: str
    leg_b_venue: str
    entry_ms: int
    exit_ms: int
    leg_a_base_interval_h: int
    leg_a_active_interval_h: int
    interval_switch_detected: bool
    interval_switch_label: str
    leg_b_interval_h: int
    leg_a_settlements: int
    leg_b_settlements: int
    rate_a: Decimal
    rate_b: Decimal
    annualized_rate_a: Decimal
    annualized_rate_b: Decimal
    annualized_spread: Decimal
    direction_leg_a: int
    direction_leg_b: int
    gross_carry_bp: Decimal
    maker_4leg_fee_bp: Decimal
    taker_4leg_fee_bp: Decimal
    slippage_and_basis_bp: Decimal
    net_maker_bp: Decimal
    net_taker_bp: Decimal
    clears_maker_round_trip: bool
    clears_taker_round_trip: bool
    action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "coin": self.coin,
            "leg_a_venue": self.leg_a_venue,
            "leg_b_venue": self.leg_b_venue,
            "entry_ms": self.entry_ms,
            "exit_ms": self.exit_ms,
            "leg_a_base_interval_h": self.leg_a_base_interval_h,
            "leg_a_active_interval_h": self.leg_a_active_interval_h,
            "interval_switch_detected": self.interval_switch_detected,
            "interval_switch_label": self.interval_switch_label,
            "leg_b_interval_h": self.leg_b_interval_h,
            "leg_a_settlements": self.leg_a_settlements,
            "leg_b_settlements": self.leg_b_settlements,
            "rate_a": _dec_str(_q(self.rate_a, _Q6)),
            "rate_b": _dec_str(_q(self.rate_b, _Q6)),
            "annualized_rate_a": _dec_str(_q(self.annualized_rate_a, _Q4)),
            "annualized_rate_b": _dec_str(_q(self.annualized_rate_b, _Q4)),
            "annualized_spread": _dec_str(_q(self.annualized_spread, _Q4)),
            "direction_leg_a": self.direction_leg_a,
            "direction_leg_b": self.direction_leg_b,
            "gross_carry_bp": _dec_str(_q2(self.gross_carry_bp)),
            "maker_4leg_fee_bp": _dec_str(_q2(self.maker_4leg_fee_bp)),
            "taker_4leg_fee_bp": _dec_str(_q2(self.taker_4leg_fee_bp)),
            "slippage_and_basis_bp": _dec_str(_q2(self.slippage_and_basis_bp)),
            "net_maker_bp": _dec_str(_q2(self.net_maker_bp)),
            "net_taker_bp": _dec_str(_q2(self.net_taker_bp)),
            "clears_maker_round_trip": self.clears_maker_round_trip,
            "clears_taker_round_trip": self.clears_taker_round_trip,
            "action": self.action,
        }


@dataclass(frozen=True)
class H7CapDislocationSignal:
    """H7 Funding-Cap Dislocation Convergence signal (delta-neutral basis snapback only)."""

    coin: str
    venue: str
    now_ms: int
    funding_rate_hourly: Decimal
    prev_funding_rate_hourly: Decimal
    venue_cap_hourly: Decimal
    cap_utilization: Decimal
    perp_spot_premium: Decimal
    prev_perp_spot_premium: Decimal
    premium_exceeds_cap: bool
    premium_excess_over_cap_bp: Decimal
    regime: str
    perp_direction: int
    spot_hedge_direction: int
    delta_neutral_required: bool
    expected_basis_snapback_gross_bp: Decimal
    expected_funding_carry_bp: Decimal
    maker_rt_total_bp: Decimal
    taker_rt_total_bp: Decimal
    slippage_and_borrow_bp: Decimal
    expected_net_maker_bp: Decimal
    expected_net_taker_bp: Decimal
    action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "coin": self.coin,
            "venue": self.venue,
            "now_ms": self.now_ms,
            "funding_rate_hourly": _dec_str(_q(self.funding_rate_hourly, _Q6)),
            "prev_funding_rate_hourly": _dec_str(_q(self.prev_funding_rate_hourly, _Q6)),
            "venue_cap_hourly": _dec_str(_q(self.venue_cap_hourly, _Q6)),
            "cap_utilization": _dec_str(_q(self.cap_utilization, _Q4)),
            "perp_spot_premium": _dec_str(_q(self.perp_spot_premium, _Q6)),
            "prev_perp_spot_premium": _dec_str(_q(self.prev_perp_spot_premium, _Q6)),
            "premium_exceeds_cap": self.premium_exceeds_cap,
            "premium_excess_over_cap_bp": _dec_str(_q2(self.premium_excess_over_cap_bp)),
            "regime": self.regime,
            "perp_direction": self.perp_direction,
            "spot_hedge_direction": self.spot_hedge_direction,
            "delta_neutral_required": self.delta_neutral_required,
            "expected_basis_snapback_gross_bp": _dec_str(_q2(self.expected_basis_snapback_gross_bp)),
            "expected_funding_carry_bp": _dec_str(_q2(self.expected_funding_carry_bp)),
            "maker_rt_total_bp": _dec_str(_q2(self.maker_rt_total_bp)),
            "taker_rt_total_bp": _dec_str(_q2(self.taker_rt_total_bp)),
            "slippage_and_borrow_bp": _dec_str(_q2(self.slippage_and_borrow_bp)),
            "expected_net_maker_bp": _dec_str(_q2(self.expected_net_maker_bp)),
            "expected_net_taker_bp": _dec_str(_q2(self.expected_net_taker_bp)),
            "action": self.action,
        }


@dataclass(frozen=True)
class FundingClockCycleResult:
    """Unified H5 + H6 + H7 optimization output across all monitored symbols."""

    as_of_ms: int
    symbols_evaluated: tuple[str, ...]
    h5_signals: tuple[H5SettlementDriftSignal, ...]
    h6_signals: tuple[H6ScheduleMismatchSignal, ...]
    h7_signals: tuple[H7CapDislocationSignal, ...]
    interval_switches_detected: tuple[dict[str, Any], ...]
    cap_breaches_detected: tuple[dict[str, Any], ...]
    actionable_opportunities: tuple[dict[str, Any], ...]
    best_net_maker_bp: Decimal
    best_net_taker_bp: Decimal
    estimated_annualized_clock_boost_bps: Decimal
    snapshot_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_ms": self.as_of_ms,
            "symbols_evaluated": list(self.symbols_evaluated),
            "h5_settlement_drift": [s.to_dict() for s in self.h5_signals],
            "h6_schedule_mismatch": [s.to_dict() for s in self.h6_signals],
            "h7_cap_dislocation": [s.to_dict() for s in self.h7_signals],
            "interval_switches_detected": list(self.interval_switches_detected),
            "cap_breaches_detected": list(self.cap_breaches_detected),
            "actionable_opportunities": list(self.actionable_opportunities),
            "actionable_count": len(self.actionable_opportunities),
            "best_net_maker_bp": _dec_str(_q2(self.best_net_maker_bp)),
            "best_net_taker_bp": _dec_str(_q2(self.best_net_taker_bp)),
            "estimated_annualized_clock_boost_bps": _dec_str(_q2(self.estimated_annualized_clock_boost_bps)),
            "snapshot_sha256": self.snapshot_sha256,
        }


class FundingSettlementClockOptimizer:
    """Unified cross-venue funding settlement-clock & cap-dislocation engine (H5 + H6 + H7)."""

    def __init__(
        self,
        *,
        max_quote_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
        h5_min_cex_rate: Decimal = H5_MIN_CEX_RATE,
        h5_drift_beta: Decimal = H5_DRIFT_BETA,
        h6_min_net_spread_bp: Decimal = H6_MIN_NET_SPREAD_BP,
        h7_cap_pin_utilization: Decimal = H7_CAP_PIN_UTILIZATION,
        h7_min_dislocation_premium: Decimal = H7_MIN_DISLOCATION_PREMIUM,
        h7_convergence_capture_frac: Decimal = H7_CONVERGENCE_CAPTURE_FRAC,
    ) -> None:
        self.max_quote_age_ms = _require_int(max_quote_age_ms, "max_quote_age_ms", minimum=0)
        self.h5_min_cex_rate = _require_decimal(h5_min_cex_rate, "h5_min_cex_rate", minimum=_ZERO)
        self.h5_drift_beta = _require_decimal(h5_drift_beta, "h5_drift_beta", allow_zero=False)
        self.h6_min_net_spread_bp = _require_decimal(h6_min_net_spread_bp, "h6_min_net_spread_bp", minimum=_ZERO)
        self.h7_cap_pin_utilization = _require_decimal(
            h7_cap_pin_utilization, "h7_cap_pin_utilization", allow_zero=False, minimum=Decimal("0.50"), maximum=_ONE
        )
        self.h7_min_dislocation_premium = _require_decimal(
            h7_min_dislocation_premium, "h7_min_dislocation_premium", minimum=_ZERO
        )
        self.h7_convergence_capture_frac = _require_decimal(
            h7_convergence_capture_frac, "h7_convergence_capture_frac", allow_zero=False, maximum=_ONE
        )

    @staticmethod
    def annualize_funding_rate(rate: Decimal | int | str, interval_h: int) -> Decimal:
        """Annualize a per-interval funding rate strictly on its own venue clock (GROUND_TRUTH §1.2)."""
        r = _require_decimal(rate, "rate", allow_negative=True)
        iv = _validate_interval_h(interval_h, "interval_h")
        with localcontext(_CALC_CTX):
            return r * (_HOURS_PER_DAY / Decimal(iv)) * _DAYS_PER_YEAR

    @staticmethod
    def count_settlements_in_window(
        entry_ms: int,
        exit_ms: int,
        interval_h: int,
        anchor_h: int = 0,
    ) -> int:
        """Count exact UTC funding settlements falling in half-open ``(entry_ms, exit_ms]``."""
        start = _require_int(entry_ms, "entry_ms", minimum=0)
        end = _require_int(exit_ms, "exit_ms", minimum=0)
        if end < start:
            raise CollateralStackingError("INVALID_WINDOW", f"exit_ms ({end}) < entry_ms ({start})")
        iv = _validate_interval_h(interval_h, "interval_h")
        anchor = _require_int(anchor_h, "anchor_h", minimum=0, maximum=23) % iv
        if end == start:
            return 0
        step_ms = iv * _HOUR_MS
        anchor_ms = anchor * _HOUR_MS
        first_k = ((start - anchor_ms) // step_ms) + 1
        first_settle = anchor_ms + first_k * step_ms
        if first_settle > end:
            return 0
        return ((end - first_settle) // step_ms) + 1

    @staticmethod
    def next_settlement_ms(now_ms: int, interval_h: int, anchor_h: int = 0) -> int:
        """Return the smallest settlement timestamp strictly greater than ``now_ms``."""
        now = _require_int(now_ms, "now_ms", minimum=0)
        iv = _validate_interval_h(interval_h, "interval_h")
        anchor = _require_int(anchor_h, "anchor_h", minimum=0, maximum=23) % iv
        step_ms = iv * _HOUR_MS
        anchor_ms = anchor * _HOUR_MS
        k = ((now - anchor_ms) // step_ms) + 1
        return anchor_ms + k * step_ms

    @staticmethod
    def detect_interval_switch(
        base_interval_h: int,
        active_interval_h: int,
        current_rate: Decimal | int | str,
        venue_cap: Decimal | int | str,
    ) -> dict[str, Any]:
        """Detect dynamic CEX funding-interval shortening (e.g. 8h -> 4h -> 1h) or cap-switch risk."""
        base_iv = _validate_interval_h(base_interval_h, "base_interval_h")
        act_iv = _validate_interval_h(active_interval_h, "active_interval_h")
        rate = _require_decimal(current_rate, "current_rate", allow_negative=True)
        cap = _require_decimal(venue_cap, "venue_cap", allow_zero=False)
        with localcontext(_CALC_CTX):
            cap_util = abs(rate) / cap
        shortened = act_iv < base_iv
        imminent_switch = (not shortened) and act_iv > 1 and cap_util >= H7_CAP_PIN_UTILIZATION
        label = f"{base_iv}h->{act_iv}h" if shortened else f"{act_iv}h_steady"
        return {
            "base_interval_h": base_iv,
            "active_interval_h": act_iv,
            "interval_shortened": shortened,
            "imminent_switch_risk": imminent_switch,
            "cap_utilization": _dec_str(_q(cap_util, _Q4)),
            "transition": label,
        }

    def evaluate_h5_settlement_drift(
        self,
        *,
        coin: str,
        cex_venue: str,
        now_ms: int,
        telemetry_ts_ms: int,
        cex_funding_rate: Decimal | int | str,
        hl_hourly_funding_rate: Decimal | int | str,
        cex_base_interval_h: int = 8,
        cex_active_interval_h: int = 8,
        slippage_side_bp: Decimal | int | str = Decimal("0.5"),
        max_age_ms: int | None = None,
    ) -> H5SettlementDriftSignal:
        """Evaluate H5 Settlement-Hour Drift around discrete CEX settlement snapshots vs HL 1h clock."""
        sym = _require_ident(coin, "coin").upper()
        assert_not_drift(sym, context="evaluate_h5.coin")
        venue = _validate_funding_venue(cex_venue, "cex_venue")
        now = _require_int(now_ms, "now_ms", minimum=1)
        age_cap = self.max_quote_age_ms if max_age_ms is None else _require_int(max_age_ms, "max_age_ms")
        _validate_timestamp(telemetry_ts_ms, now_ms=now, max_age_ms=age_cap, name="h5.telemetry_ts_ms")

        base_iv = _validate_interval_h(cex_base_interval_h, "cex_base_interval_h")
        act_iv = _validate_interval_h(cex_active_interval_h, "cex_active_interval_h")
        cex_r = _require_decimal(cex_funding_rate, "cex_funding_rate", allow_negative=True)
        hl_r = _require_decimal(hl_hourly_funding_rate, "hl_hourly_funding_rate", allow_negative=True)
        slip = _require_decimal(slippage_side_bp, "slippage_side_bp", minimum=_ZERO)

        hl_spec = VENUE_FUNDING_SPECS["hyperliquid"]
        step_ms = act_iv * _HOUR_MS
        prev_settle = (now // step_ms) * step_ms
        next_settle = prev_settle + step_ms

        if now - prev_settle < _HOUR_MS:
            phase = "POST_SETTLEMENT"
            settle_ms = prev_settle
        elif next_settle - now <= _HOUR_MS:
            phase = "PRE_SETTLEMENT"
            settle_ms = next_settle
        else:
            phase = "OFF_WINDOW"
            settle_ms = next_settle

        with localcontext(_CALC_CTX):
            cex_hourly_equiv = cex_r / Decimal(act_iv)
            divergence = cex_hourly_equiv - hl_r
            maker_rt = _TWO * hl_spec.maker_fee_bp
            taker_rt = _TWO * hl_spec.taker_fee_bp
            slip_rt = _TWO * slip

            if phase == "OFF_WINDOW" or abs(cex_r) < self.h5_min_cex_rate:
                direction = 0
                gross_bp = _ZERO
                net_maker = _ZERO
                net_taker = _ZERO
                action = "HOLD_FLAT_OFF_WINDOW" if phase == "OFF_WINDOW" else "HOLD_FLAT_LOW_SIGNAL"
            else:
                direction = -_sign(cex_r) if phase == "PRE_SETTLEMENT" else _sign(cex_r)
                gross_bp = (abs(cex_r) * self.h5_drift_beta + abs(divergence)) * _BPS
                # Account for 1h HL funding accrued if held across HL hourly boundary
                hl_funding_drag_bp = Decimal(direction) * hl_r * _BPS
                net_maker = gross_bp - hl_funding_drag_bp - maker_rt - slip_rt
                net_taker = gross_bp - hl_funding_drag_bp - taker_rt - slip_rt
                if net_taker > _ZERO:
                    action = f"TRADE_{phase}_TAKER_OR_MAKER"
                elif net_maker > _ZERO:
                    action = f"TRADE_{phase}_MAKER_ONLY"
                else:
                    action = "SKIP_BELOW_FEE_BAR"

        return H5SettlementDriftSignal(
            coin=sym,
            cex_venue=venue,
            now_ms=now,
            window_phase=phase,
            settlement_ms=settle_ms,
            cex_active_interval_h=act_iv,
            interval_shortened=act_iv < base_iv,
            cex_funding_rate=cex_r,
            hl_hourly_funding_rate=hl_r,
            hourly_funding_divergence=divergence,
            direction=direction,
            expected_gross_drift_bp=gross_bp,
            maker_rt_fee_bp=maker_rt,
            taker_rt_fee_bp=taker_rt,
            slippage_rt_bp=slip_rt,
            expected_net_maker_bp=net_maker,
            expected_net_taker_bp=net_taker,
            tradeable_maker=direction != 0 and net_maker > _ZERO,
            tradeable_taker=direction != 0 and net_taker > _ZERO,
            action=action,
        )

    def evaluate_h6_schedule_mismatch(
        self,
        *,
        coin: str,
        leg_a_venue: str,
        leg_b_venue: str,
        now_ms: int,
        telemetry_ts_ms: int,
        entry_ms: int,
        exit_ms: int,
        rate_a: Decimal | int | str,
        rate_b: Decimal | int | str,
        leg_a_base_interval_h: int = 8,
        leg_a_active_interval_h: int = 8,
        leg_b_interval_h: int = 1,
        leg_a_anchor_h: int = 0,
        leg_b_anchor_h: int = 0,
        slippage_side_bp: Decimal | int | str = Decimal("1.0"),
        basis_haircut_bp: Decimal | int | str = H6_DEFAULT_BASIS_HAIRCUT_BP,
        max_age_ms: int | None = None,
    ) -> H6ScheduleMismatchSignal:
        """Evaluate H6 Schedule-Mismatch Carry Rotation net of 4-leg maker/taker costs."""
        sym = _require_ident(coin, "coin").upper()
        assert_not_drift(sym, context="evaluate_h6.coin")
        va = _validate_funding_venue(leg_a_venue, "leg_a_venue")
        vb = _validate_funding_venue(leg_b_venue, "leg_b_venue")
        if va == vb:
            raise CollateralStackingError("IDENTICAL_VENUES", "H6 requires two distinct venues")

        now = _require_int(now_ms, "now_ms", minimum=1)
        age_cap = self.max_quote_age_ms if max_age_ms is None else _require_int(max_age_ms, "max_age_ms")
        _validate_timestamp(telemetry_ts_ms, now_ms=now, max_age_ms=age_cap, name="h6.telemetry_ts_ms")

        ent = _require_int(entry_ms, "entry_ms", minimum=0)
        ext = _require_int(exit_ms, "exit_ms", minimum=0)
        if ext <= ent:
            raise CollateralStackingError("INVALID_WINDOW", "exit_ms must be strictly > entry_ms")

        base_iva = _validate_interval_h(leg_a_base_interval_h, "leg_a_base_interval_h")
        act_iva = _validate_interval_h(leg_a_active_interval_h, "leg_a_active_interval_h")
        ivb = _validate_interval_h(leg_b_interval_h, "leg_b_interval_h")
        r_a = _require_decimal(rate_a, "rate_a", allow_negative=True)
        r_b = _require_decimal(rate_b, "rate_b", allow_negative=True)
        slip = _require_decimal(slippage_side_bp, "slippage_side_bp", minimum=_ZERO)
        bh = _require_decimal(basis_haircut_bp, "basis_haircut_bp", minimum=_ZERO)

        n_a = self.count_settlements_in_window(ent, ext, act_iva, anchor_h=leg_a_anchor_h)
        n_b = self.count_settlements_in_window(ent, ext, ivb, anchor_h=leg_b_anchor_h)

        spec_a = VENUE_FUNDING_SPECS[va]
        spec_b = VENUE_FUNDING_SPECS[vb]
        ann_a = self.annualize_funding_rate(r_a, act_iva)
        ann_b = self.annualize_funding_rate(r_b, ivb)

        with localcontext(_CALC_CTX):
            ann_spread = ann_a - ann_b
            raw_cashflow_short_a = Decimal(n_a) * r_a - Decimal(n_b) * r_b
            # Optimal delta-neutral side: if short A / long B earns > 0, take d_A = -1, d_B = +1; else flip.
            if raw_cashflow_short_a > _ZERO:
                dir_a, dir_b = -1, 1
                gross_bp = raw_cashflow_short_a * _BPS
            elif raw_cashflow_short_a < _ZERO:
                dir_a, dir_b = 1, -1
                gross_bp = (-raw_cashflow_short_a) * _BPS
            else:
                dir_a, dir_b = 0, 0
                gross_bp = _ZERO

            maker_4leg = _TWO * (spec_a.maker_fee_bp + spec_b.maker_fee_bp)
            taker_4leg = _TWO * (spec_a.taker_fee_bp + spec_b.taker_fee_bp)
            slip_and_basis = Decimal("4") * slip + bh

            net_maker = gross_bp - maker_4leg - slip_and_basis
            net_taker = gross_bp - taker_4leg - slip_and_basis

            clears_maker = dir_a != 0 and net_maker >= self.h6_min_net_spread_bp
            clears_taker = dir_a != 0 and net_taker >= self.h6_min_net_spread_bp
            if clears_taker:
                action = "ROTATE_CARRY_TAKER_OR_MAKER"
            elif clears_maker:
                action = "ROTATE_CARRY_MAKER_ONLY"
            else:
                action = "HOLD_FLAT_INSUFFICIENT_NET_SPREAD"

        switched = act_iva < base_iva
        label = f"{base_iva}h->{act_iva}h" if switched else f"{act_iva}h_steady"
        return H6ScheduleMismatchSignal(
            coin=sym,
            leg_a_venue=va,
            leg_b_venue=vb,
            entry_ms=ent,
            exit_ms=ext,
            leg_a_base_interval_h=base_iva,
            leg_a_active_interval_h=act_iva,
            interval_switch_detected=switched,
            interval_switch_label=label,
            leg_b_interval_h=ivb,
            leg_a_settlements=n_a,
            leg_b_settlements=n_b,
            rate_a=r_a,
            rate_b=r_b,
            annualized_rate_a=ann_a,
            annualized_rate_b=ann_b,
            annualized_spread=ann_spread,
            direction_leg_a=dir_a,
            direction_leg_b=dir_b,
            gross_carry_bp=gross_bp,
            maker_4leg_fee_bp=maker_4leg,
            taker_4leg_fee_bp=taker_4leg,
            slippage_and_basis_bp=slip_and_basis,
            net_maker_bp=net_maker,
            net_taker_bp=net_taker,
            clears_maker_round_trip=clears_maker,
            clears_taker_round_trip=clears_taker,
            action=action,
        )

    def evaluate_h7_cap_dislocation(
        self,
        *,
        coin: str,
        venue: str,
        now_ms: int,
        telemetry_ts_ms: int,
        funding_rate_hourly: Decimal | int | str,
        prev_funding_rate_hourly: Decimal | int | str,
        perp_spot_premium: Decimal | int | str,
        prev_perp_spot_premium: Decimal | int | str,
        venue_cap_hourly: Decimal | int | str | None = None,
        prior_cap_pinned: bool = False,
        slippage_side_bp: Decimal | int | str = Decimal("1.0"),
        spot_hedge_maker_bp: Decimal | int | str = Decimal("4.0"),
        spot_hedge_taker_bp: Decimal | int | str = Decimal("7.0"),
        spot_borrow_cost_bp: Decimal | int | str = _ZERO,
        expected_hold_hours: Decimal | int | str = Decimal("4"),
        max_age_ms: int | None = None,
    ) -> H7CapDislocationSignal:
        """Evaluate H7 Funding-Cap Dislocation Convergence (strictly delta-neutral basis)."""
        sym = _require_ident(coin, "coin").upper()
        assert_not_drift(sym, context="evaluate_h7.coin")
        v = _validate_funding_venue(venue, "venue")
        now = _require_int(now_ms, "now_ms", minimum=1)
        age_cap = self.max_quote_age_ms if max_age_ms is None else _require_int(max_age_ms, "max_age_ms")
        _validate_timestamp(telemetry_ts_ms, now_ms=now, max_age_ms=age_cap, name="h7.telemetry_ts_ms")

        spec = VENUE_FUNDING_SPECS[v]
        cap_default = spec.default_cap_per_interval / Decimal(spec.default_interval_h)
        cap_h = (
            cap_default
            if venue_cap_hourly is None
            else _require_decimal(venue_cap_hourly, "venue_cap_hourly", allow_zero=False)
        )
        r_now = _require_decimal(funding_rate_hourly, "funding_rate_hourly", allow_negative=True)
        r_prev = _require_decimal(prev_funding_rate_hourly, "prev_funding_rate_hourly", allow_negative=True)
        prem = _require_decimal(perp_spot_premium, "perp_spot_premium", allow_negative=True)
        prev_prem = _require_decimal(prev_perp_spot_premium, "prev_perp_spot_premium", allow_negative=True)
        pinned_flag = _require_bool(prior_cap_pinned, "prior_cap_pinned")
        slip = _require_decimal(slippage_side_bp, "slippage_side_bp", minimum=_ZERO)
        s_maker = _require_decimal(spot_hedge_maker_bp, "spot_hedge_maker_bp", minimum=_ZERO)
        s_taker = _require_decimal(spot_hedge_taker_bp, "spot_hedge_taker_bp", minimum=_ZERO)
        s_borrow = _require_decimal(spot_borrow_cost_bp, "spot_borrow_cost_bp", minimum=_ZERO)
        hold_h = _require_decimal(expected_hold_hours, "expected_hold_hours", allow_zero=False)

        with localcontext(_CALC_CTX):
            cap_util = abs(r_now) / cap_h
            prev_cap_util = abs(r_prev) / cap_h
            prem_exceeds_cap = abs(prem) > cap_h
            prem_excess_bp = max(_ZERO, (abs(prem) - cap_h) * _BPS)

            maker_rt_total = _TWO * (spec.maker_fee_bp + s_maker)
            taker_rt_total = _TWO * (spec.taker_fee_bp + s_taker)
            slip_and_borrow = Decimal("4") * slip + s_borrow

            is_pinned_now = cap_util >= self.h7_cap_pin_utilization
            was_pinned = pinned_flag or prev_cap_util >= self.h7_cap_pin_utilization
            pressure_releasing = (abs(r_now) < abs(r_prev)) or (abs(prem) < abs(prev_prem))

            if is_pinned_now and prem_exceeds_cap and not pressure_releasing:
                regime = "CAP_PINNED_BUILDING"
                perp_dir, spot_dir = 0, 0
                snapback_gross_bp = _ZERO
                funding_carry_bp = _ZERO
                net_maker = _ZERO
                net_taker = _ZERO
                action = "WAIT_CAP_RELEASE_DO_NOT_FADE"
            elif (was_pinned or is_pinned_now) and pressure_releasing and abs(prem) >= self.h7_min_dislocation_premium:
                regime = "CAP_RELEASE_CONVERGENCE"
                perp_dir = -_sign(prem)
                spot_dir = -perp_dir
                snapback_gross_bp = self.h7_convergence_capture_frac * abs(prem) * _BPS
                # Short perp receives +r_now; long perp receives -r_now -> -perp_dir * r_now
                # Apply conservative 0.50 linear decay over convergence hold window as basis closes
                funding_carry_bp = Decimal("0.50") * Decimal(-perp_dir) * r_now * hold_h * _BPS
                total_gross = snapback_gross_bp + funding_carry_bp
                net_maker = total_gross - maker_rt_total - slip_and_borrow
                net_taker = total_gross - taker_rt_total - slip_and_borrow
                if net_taker > _ZERO:
                    action = "ENTER_BASIS_CONVERGENCE_TAKER_OR_MAKER"
                elif net_maker > _ZERO:
                    action = "ENTER_BASIS_CONVERGENCE_MAKER_ONLY"
                else:
                    action = "SKIP_BELOW_FEE_BAR"
            elif prem_exceeds_cap:
                regime = "CAP_DISLOCATION_MONITOR"
                perp_dir, spot_dir = 0, 0
                snapback_gross_bp = _ZERO
                funding_carry_bp = _ZERO
                net_maker = _ZERO
                net_taker = _ZERO
                action = "MONITOR_PREMIUM_OVER_CAP"
            else:
                regime = "NORMAL"
                perp_dir, spot_dir = 0, 0
                snapback_gross_bp = _ZERO
                funding_carry_bp = _ZERO
                net_maker = _ZERO
                net_taker = _ZERO
                action = "HOLD_FLAT"

        return H7CapDislocationSignal(
            coin=sym,
            venue=v,
            now_ms=now,
            funding_rate_hourly=r_now,
            prev_funding_rate_hourly=r_prev,
            venue_cap_hourly=cap_h,
            cap_utilization=cap_util,
            perp_spot_premium=prem,
            prev_perp_spot_premium=prev_prem,
            premium_exceeds_cap=prem_exceeds_cap,
            premium_excess_over_cap_bp=prem_excess_bp,
            regime=regime,
            perp_direction=perp_dir,
            spot_hedge_direction=spot_dir,
            delta_neutral_required=True,
            expected_basis_snapback_gross_bp=snapback_gross_bp,
            expected_funding_carry_bp=funding_carry_bp,
            maker_rt_total_bp=maker_rt_total,
            taker_rt_total_bp=taker_rt_total,
            slippage_and_borrow_bp=slip_and_borrow,
            expected_net_maker_bp=net_maker,
            expected_net_taker_bp=net_taker,
            action=action,
        )

    def optimize_cycle(
        self,
        observations: Sequence[FundingClockInput],
        *,
        now_ms: int = DEFAULT_REFERENCE_NOW_MS,
        max_age_ms: int | None = None,
    ) -> FundingClockCycleResult:
        """Run unified H5 + H6 + H7 cross-venue settlement-clock evaluation on all observations."""
        now = _require_int(now_ms, "now_ms", minimum=1)
        if not observations:
            raise CollateralStackingError("EMPTY_OBSERVATIONS", "observations cannot be empty")
        age_cap = self.max_quote_age_ms if max_age_ms is None else _require_int(max_age_ms, "max_age_ms")

        h5_list: list[H5SettlementDriftSignal] = []
        h6_list: list[H6ScheduleMismatchSignal] = []
        h7_list: list[H7CapDislocationSignal] = []
        switches: list[dict[str, Any]] = []
        breaches: list[dict[str, Any]] = []
        actionable: list[dict[str, Any]] = []

        ordered = sorted(observations, key=lambda o: (o.coin, o.cex_venue))
        for obs in ordered:
            if not isinstance(obs, FundingClockInput):
                raise CollateralStackingError("INVALID_OBSERVATION", "All items must be FundingClockInput")
            _validate_timestamp(obs.ts_ms, now_ms=now, max_age_ms=age_cap, name=f"{obs.coin}.ts_ms")

            sw = self.detect_interval_switch(
                obs.cex_base_interval_h,
                obs.cex_active_interval_h,
                obs.cex_funding_rate,
                obs.cex_cap_per_interval,
            )
            if sw["interval_shortened"] or sw["imminent_switch_risk"]:
                switches.append({"coin": obs.coin, "venue": obs.cex_venue, **sw})

            # H5 at current clock instant
            h5 = self.evaluate_h5_settlement_drift(
                coin=obs.coin,
                cex_venue=obs.cex_venue,
                now_ms=now,
                telemetry_ts_ms=obs.ts_ms,
                cex_funding_rate=obs.cex_funding_rate,
                hl_hourly_funding_rate=obs.hl_hourly_funding_rate,
                cex_base_interval_h=obs.cex_base_interval_h,
                cex_active_interval_h=obs.cex_active_interval_h,
                slippage_side_bp=obs.slippage_side_bp,
                max_age_ms=age_cap,
            )
            h5_list.append(h5)

            # H6 optimal 30-minute bracket [S_next - 15m, S_next + 15m] around next CEX settlement
            next_cex_settle = self.next_settlement_ms(now, obs.cex_active_interval_h)
            entry_ms = next_cex_settle - 15 * _MIN_MS
            exit_ms = next_cex_settle + 15 * _MIN_MS
            h6 = self.evaluate_h6_schedule_mismatch(
                coin=obs.coin,
                leg_a_venue=obs.cex_venue,
                leg_b_venue="hyperliquid",
                now_ms=now,
                telemetry_ts_ms=obs.ts_ms,
                entry_ms=entry_ms,
                exit_ms=exit_ms,
                rate_a=obs.cex_funding_rate,
                rate_b=obs.hl_hourly_funding_rate,
                leg_a_base_interval_h=obs.cex_base_interval_h,
                leg_a_active_interval_h=obs.cex_active_interval_h,
                leg_b_interval_h=1,
                slippage_side_bp=obs.slippage_side_bp,
                basis_haircut_bp=obs.basis_haircut_bp,
                max_age_ms=age_cap,
            )
            h6_list.append(h6)

            # H7 cap dislocation on Hyperliquid
            h7 = self.evaluate_h7_cap_dislocation(
                coin=obs.coin,
                venue="hyperliquid",
                now_ms=now,
                telemetry_ts_ms=obs.ts_ms,
                funding_rate_hourly=obs.hl_hourly_funding_rate,
                prev_funding_rate_hourly=obs.hl_prev_hourly_funding_rate,
                perp_spot_premium=obs.hl_perp_spot_premium,
                prev_perp_spot_premium=obs.hl_prev_perp_spot_premium,
                venue_cap_hourly=obs.hl_cap_hourly,
                prior_cap_pinned=obs.prior_cap_pinned,
                slippage_side_bp=obs.slippage_side_bp,
                spot_hedge_maker_bp=obs.spot_hedge_maker_bp,
                spot_hedge_taker_bp=obs.spot_hedge_taker_bp,
                spot_borrow_cost_bp=obs.spot_borrow_cost_bp,
                max_age_ms=age_cap,
            )
            h7_list.append(h7)
            if h7.premium_exceeds_cap:
                breaches.append({
                    "coin": h7.coin,
                    "venue": h7.venue,
                    "regime": h7.regime,
                    "premium_excess_over_cap_bp": _dec_str(_q2(h7.premium_excess_over_cap_bp)),
                    "cap_utilization": _dec_str(_q(h7.cap_utilization, _Q4)),
                })

            if h5.tradeable_maker:
                actionable.append({
                    "strategy": "H5_SETTLEMENT_DRIFT",
                    "coin": h5.coin,
                    "venues": f"{h5.cex_venue}->hyperliquid",
                    "net_maker_bp": h5.expected_net_maker_bp,
                    "net_taker_bp": h5.expected_net_taker_bp,
                    "action": h5.action,
                })
            if h6.clears_maker_round_trip:
                actionable.append({
                    "strategy": "H6_SCHEDULE_MISMATCH",
                    "coin": h6.coin,
                    "venues": f"{h6.leg_a_venue}/hyperliquid",
                    "net_maker_bp": h6.net_maker_bp,
                    "net_taker_bp": h6.net_taker_bp,
                    "action": h6.action,
                })
            if h7.perp_direction != 0 and h7.expected_net_maker_bp > _ZERO:
                actionable.append({
                    "strategy": "H7_CAP_DISLOCATION_BASIS",
                    "coin": h7.coin,
                    "venues": "hyperliquid_perp_spot",
                    "net_maker_bp": h7.expected_net_maker_bp,
                    "net_taker_bp": h7.expected_net_taker_bp,
                    "action": h7.action,
                })

        actionable.sort(key=lambda item: (item["net_maker_bp"].copy_negate(), item["strategy"], item["coin"]))
        best_maker = actionable[0]["net_maker_bp"] if actionable else _ZERO
        best_taker = max((item["net_taker_bp"] for item in actionable), default=_ZERO)

        # Conservative annualized incremental carry boost estimate (assume 24 qualifying rotations/yr
        # at 20% sleeve capital weight -> conservative 4.8x single-event bp)
        with localcontext(_CALC_CTX):
            est_ann_boost_bps = max(_ZERO, best_maker) * Decimal("4.8")

        actionable_json = [
            {
                "strategy": item["strategy"],
                "coin": item["coin"],
                "venues": item["venues"],
                "net_maker_bp": _dec_str(_q2(item["net_maker_bp"])),
                "net_taker_bp": _dec_str(_q2(item["net_taker_bp"])),
                "action": item["action"],
            }
            for item in actionable
        ]
        symbols = tuple(sorted({o.coin for o in ordered}))
        res = FundingClockCycleResult(
            as_of_ms=now,
            symbols_evaluated=symbols,
            h5_signals=tuple(h5_list),
            h6_signals=tuple(h6_list),
            h7_signals=tuple(h7_list),
            interval_switches_detected=tuple(switches),
            cap_breaches_detected=tuple(breaches),
            actionable_opportunities=tuple(actionable_json),
            best_net_maker_bp=best_maker,
            best_net_taker_bp=best_taker,
            estimated_annualized_clock_boost_bps=est_ann_boost_bps,
            snapshot_sha256="",
        )
        return replace(res, snapshot_sha256=compute_snapshot_sha256(res.to_dict()))


def default_funding_clock_observations(
    now_ms: int = DEFAULT_REFERENCE_NOW_MS,
) -> tuple[FundingClockInput, ...]:
    """Representative deterministic cross-venue observations spanning H5, H6 (dynamic 4h), and H7."""
    ts = _require_int(now_ms, "now_ms", minimum=1)
    return (
        FundingClockInput(
            coin="BTC",
            cex_venue="binance",
            cex_base_interval_h=8,
            cex_active_interval_h=8,
            cex_funding_rate=Decimal("0.00180"),   # 18 bp discrete 8h snapshot
            cex_cap_per_interval=Decimal("0.0075"),
            hl_hourly_funding_rate=Decimal("0.00018"),
            hl_prev_hourly_funding_rate=Decimal("0.00019"),
            hl_perp_spot_premium=Decimal("0.00040"),
            hl_prev_perp_spot_premium=Decimal("0.00042"),
            ts_ms=ts,
        ),
        FundingClockInput(
            coin="ETH",
            cex_venue="bybit",
            cex_base_interval_h=8,
            cex_active_interval_h=4,               # Dynamic 8h -> 4h interval shortening!
            cex_funding_rate=Decimal("0.00240"),   # 24 bp discrete 4h snapshot
            cex_cap_per_interval=Decimal("0.0075"),
            hl_hourly_funding_rate=Decimal("0.00045"),
            hl_prev_hourly_funding_rate=Decimal("0.00048"),
            hl_perp_spot_premium=Decimal("0.00085"),
            hl_prev_perp_spot_premium=Decimal("0.00090"),
            ts_ms=ts,
        ),
        FundingClockInput(
            coin="SOL",
            cex_venue="okx",
            cex_base_interval_h=8,
            cex_active_interval_h=8,
            cex_funding_rate=Decimal("-0.00210"),
            cex_cap_per_interval=Decimal("0.0075"),
            hl_hourly_funding_rate=Decimal("-0.00020"),
            hl_prev_hourly_funding_rate=Decimal("-0.00022"),
            hl_perp_spot_premium=Decimal("-0.00050"),
            hl_prev_perp_spot_premium=Decimal("-0.00055"),
            ts_ms=ts,
        ),
        FundingClockInput(
            coin="MOVE",
            cex_venue="binance",
            cex_base_interval_h=8,
            cex_active_interval_h=4,
            cex_funding_rate=Decimal("-0.00680"),
            cex_cap_per_interval=Decimal("0.0075"),
            hl_hourly_funding_rate=Decimal("-0.00420"),   # Releasing off -0.50%/h hard cap!
            hl_prev_hourly_funding_rate=Decimal("-0.00500"),
            hl_perp_spot_premium=Decimal("-0.01100"),     # -110 bp residual dislocation > 50 bp cap
            hl_prev_perp_spot_premium=Decimal("-0.01450"),
            hl_cap_hourly=Decimal("0.00500"),
            prior_cap_pinned=True,
            spot_borrow_cost_bp=Decimal("6.0"),
            ts_ms=ts,
        ),
    )


# ===========================================================================
# COMPONENT 3: Return-on-Scarce-Margin-Capital (RoMC) Allocator (10 Desks + 11 Bots)
# ===========================================================================
VALID_UNIT_TYPES: frozenset[str] = frozenset({"APEX_DESK", "STANDALONE_BOT"})
VALID_CAPITAL_MODELS: frozenset[str] = frozenset({
    "ZERO_BALANCE_SHEET_FLASH",
    "TELEMETRY_INFRASTRUCTURE",
    "CAPPED_HOT_WALLET",
    "MARGIN_SLEEVE",
    "BINARY_COLLATERAL",
})

# Regime throttle matrix: flash-loan liquidators/backrunners thrive during stress volatility!
REGIME_THROTTLE_MATRIX: Mapping[str, Mapping[str, Decimal]] = {
    "CALM_RISK_ON": {
        "ZERO_BALANCE_SHEET_FLASH": Decimal("1.00"),
        "TELEMETRY_INFRASTRUCTURE": Decimal("1.00"),
        "CAPPED_HOT_WALLET": Decimal("1.00"),
        "MARGIN_SLEEVE": Decimal("1.00"),
        "BINARY_COLLATERAL": Decimal("1.00"),
    },
    "ELEVATED_STRESS": {
        "ZERO_BALANCE_SHEET_FLASH": Decimal("1.00"),
        "TELEMETRY_INFRASTRUCTURE": Decimal("1.00"),
        "CAPPED_HOT_WALLET": Decimal("0.75"),
        "MARGIN_SLEEVE": Decimal("0.75"),
        "BINARY_COLLATERAL": Decimal("0.75"),
    },
    "BOX_STRESS_100BP": {
        "ZERO_BALANCE_SHEET_FLASH": Decimal("1.00"),
        "TELEMETRY_INFRASTRUCTURE": Decimal("1.00"),
        "CAPPED_HOT_WALLET": Decimal("0.50"),
        "MARGIN_SLEEVE": Decimal("0.50"),
        "BINARY_COLLATERAL": Decimal("0.50"),
    },
    "CRISIS_DEFCON_1": {
        "ZERO_BALANCE_SHEET_FLASH": Decimal("1.00"),
        "TELEMETRY_INFRASTRUCTURE": Decimal("1.00"),
        "CAPPED_HOT_WALLET": Decimal("0.25"),
        "MARGIN_SLEEVE": Decimal("0.25"),
        "BINARY_COLLATERAL": Decimal("0.25"),
    },
    "HALT_REDUCE_ONLY": {
        "ZERO_BALANCE_SHEET_FLASH": Decimal("0.00"),
        "TELEMETRY_INFRASTRUCTURE": Decimal("0.00"),
        "CAPPED_HOT_WALLET": Decimal("0.00"),
        "MARGIN_SLEEVE": Decimal("0.00"),
        "BINARY_COLLATERAL": Decimal("0.00"),
    },
}

_ROMC_ALPHA_DD = Decimal("2.0")
_ROMC_ALPHA_VOL = Decimal("1.0")


@dataclass(frozen=True)
class CapitalUnitProfile:
    """Canonical capital-efficiency profile for one APEX Desk or Standalone Bot."""

    unit_id: str
    display_name: str
    unit_type: str
    capital_model: str
    expected_annual_net_pnl_usd: Decimal
    scarce_capital_denominator_usd: Decimal
    ann_volatility: Decimal
    stress_max_drawdown: Decimal
    evidence_confidence: Decimal
    max_risk_cap_frac: Decimal
    max_capacity_usd: Decimal
    venues: tuple[str, ...]
    enabled: bool = True

    def __post_init__(self) -> None:
        uid = _require_ident(self.unit_id, "unit_id")
        assert_not_drift(uid, context="CapitalUnitProfile.unit_id")
        if not isinstance(self.display_name, str) or not self.display_name.strip():
            raise CollateralStackingError("INVALID_DISPLAY_NAME", "display_name must be non-empty str")
        assert_not_drift(self.display_name, context="CapitalUnitProfile.display_name")
        if self.unit_type not in VALID_UNIT_TYPES:
            raise CollateralStackingError("INVALID_UNIT_TYPE", f"unit_type={self.unit_type!r} invalid")
        if self.capital_model not in VALID_CAPITAL_MODELS:
            raise CollateralStackingError("INVALID_CAPITAL_MODEL", f"capital_model={self.capital_model!r} invalid")
        pnl = _require_decimal(self.expected_annual_net_pnl_usd, "expected_annual_net_pnl_usd", allow_negative=True)
        denom = _require_decimal(
            self.scarce_capital_denominator_usd,
            "scarce_capital_denominator_usd",
            allow_zero=False,
            minimum=MIN_GAS_DENOMINATOR_USD,
        )
        vol = _require_decimal(self.ann_volatility, "ann_volatility", minimum=_ZERO, maximum=Decimal("10"))
        dd = _require_decimal(self.stress_max_drawdown, "stress_max_drawdown", minimum=_ZERO, maximum=_ONE)
        conf = _require_decimal(self.evidence_confidence, "evidence_confidence", minimum=_ZERO, maximum=_ONE)
        cap_f = _require_decimal(self.max_risk_cap_frac, "max_risk_cap_frac", minimum=_ZERO, maximum=_ONE)
        cap_usd = _require_decimal(self.max_capacity_usd, "max_capacity_usd", minimum=_ZERO)
        en = _require_bool(self.enabled, "enabled")
        if not isinstance(self.venues, (tuple, list)) or not self.venues:
            raise CollateralStackingError("INVALID_VENUES", "venues must be a non-empty sequence")
        clean_venues: list[str] = []
        for v in self.venues:
            if not isinstance(v, str) or not v.strip():
                raise CollateralStackingError("INVALID_VENUE_ITEM", "venue item must be non-empty str")
            assert_not_drift(v, context=f"CapitalUnitProfile({uid}).venues")
            clean_venues.append(v.strip())

        object.__setattr__(self, "unit_id", uid)
        object.__setattr__(self, "expected_annual_net_pnl_usd", pnl)
        object.__setattr__(self, "scarce_capital_denominator_usd", denom)
        object.__setattr__(self, "ann_volatility", vol)
        object.__setattr__(self, "stress_max_drawdown", dd)
        object.__setattr__(self, "evidence_confidence", conf)
        object.__setattr__(self, "max_risk_cap_frac", cap_f)
        object.__setattr__(self, "max_capacity_usd", cap_usd)
        object.__setattr__(self, "venues", tuple(clean_venues))
        object.__setattr__(self, "enabled", en)


@dataclass(frozen=True)
class RoMCAllocationRow:
    """Ranked RoMC evaluation and exact allocated margin for one Desk or Bot."""

    rank: int
    unit_id: str
    display_name: str
    unit_type: str
    capital_model: str
    scarce_capital_denominator_usd: Decimal
    raw_romc: Decimal
    risk_adjusted_romc: Decimal
    regime_throttle_applied: Decimal
    effective_cap_usd: Decimal
    allocated_margin_usd: Decimal
    allocation_weight: Decimal
    expected_allocated_pnl_usd: Decimal
    cap_binding: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "unit_id": self.unit_id,
            "display_name": self.display_name,
            "unit_type": self.unit_type,
            "capital_model": self.capital_model,
            "scarce_capital_denominator_usd": _dec_str(_q2(self.scarce_capital_denominator_usd)),
            "raw_romc": _dec_str(_q(self.raw_romc, _Q4)),
            "risk_adjusted_romc": _dec_str(_q(self.risk_adjusted_romc, _Q4)),
            "regime_throttle_applied": _dec_str(_q(self.regime_throttle_applied, _Q4)),
            "effective_cap_usd": _dec_str(_q2(self.effective_cap_usd)),
            "allocated_margin_usd": _dec_str(_q2(self.allocated_margin_usd)),
            "allocation_weight": _dec_str(_q(self.allocation_weight, _Q6)),
            "expected_allocated_pnl_usd": _dec_str(_q2(self.expected_allocated_pnl_usd)),
            "cap_binding": self.cap_binding,
        }


@dataclass(frozen=True)
class RoMCAllocationResult:
    """Capital-conserving RoMC ranking & allocation across all 10 Desks + 11 Bots."""

    regime: str
    regime_throttle_override: Decimal | None
    total_equity_usd: Decimal
    total_allocated_margin_usd: Decimal
    unallocated_reserve_usd: Decimal
    capital_utilization_ratio: Decimal
    desk_count: int
    bot_count: int
    flash_bot_allocated_usd: Decimal
    margin_sleeve_allocated_usd: Decimal
    portfolio_expected_annual_pnl_usd: Decimal
    portfolio_expected_romc: Decimal
    rankings: tuple[RoMCAllocationRow, ...]
    snapshot_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "regime_throttle_override": (
                None if self.regime_throttle_override is None else _dec_str(_q(self.regime_throttle_override, _Q4))
            ),
            "total_equity_usd": _dec_str(_q2(self.total_equity_usd)),
            "total_allocated_margin_usd": _dec_str(_q2(self.total_allocated_margin_usd)),
            "unallocated_reserve_usd": _dec_str(_q2(self.unallocated_reserve_usd)),
            "capital_utilization_ratio": _dec_str(_q(self.capital_utilization_ratio, _Q6)),
            "desk_count": self.desk_count,
            "bot_count": self.bot_count,
            "total_units_ranked": len(self.rankings),
            "flash_bot_allocated_usd": _dec_str(_q2(self.flash_bot_allocated_usd)),
            "margin_sleeve_allocated_usd": _dec_str(_q2(self.margin_sleeve_allocated_usd)),
            "portfolio_expected_annual_pnl_usd": _dec_str(_q2(self.portfolio_expected_annual_pnl_usd)),
            "portfolio_expected_romc": _dec_str(_q(self.portfolio_expected_romc, _Q4)),
            "rankings": [r.to_dict() for r in self.rankings],
            "snapshot_sha256": self.snapshot_sha256,
        }


def default_apex_capital_units() -> tuple[CapitalUnitProfile, ...]:
    """Return the canonical 10 APEX Master Strategy Desks + 11 Standalone Bots (21 total)."""
    desks: tuple[CapitalUnitProfile, ...] = (
        CapitalUnitProfile(
            unit_id="DESK_01_TREND",
            display_name="1. Trend Desk (bayes_band + Wave 22-B 4x ATR)",
            unit_type="APEX_DESK",
            capital_model="MARGIN_SLEEVE",
            expected_annual_net_pnl_usd=Decimal("13500"),
            scarce_capital_denominator_usd=Decimal("50000"),
            ann_volatility=Decimal("0.14"),
            stress_max_drawdown=Decimal("0.12"),
            evidence_confidence=Decimal("0.82"),
            max_risk_cap_frac=Decimal("0.20"),
            max_capacity_usd=Decimal("150000"),
            venues=("hyperliquid", "binance", "mt5_demo"),
        ),
        CapitalUnitProfile(
            unit_id="DESK_02_CARRY",
            display_name="2. Carry Desk (carry_sameday + cross_venue)",
            unit_type="APEX_DESK",
            capital_model="MARGIN_SLEEVE",
            expected_annual_net_pnl_usd=Decimal("22000"),
            scarce_capital_denominator_usd=Decimal("50000"),
            ann_volatility=Decimal("0.11"),
            stress_max_drawdown=Decimal("0.09"),
            evidence_confidence=Decimal("0.92"),
            max_risk_cap_frac=Decimal("0.30"),
            max_capacity_usd=Decimal("250000"),
            venues=("hyperliquid", "binance", "bybit", "okx"),
        ),
        CapitalUnitProfile(
            unit_id="DESK_03_FADE_SHOCKS",
            display_name="3. Fade & Shocks Desk (Weekend Fade Ramp + Cascade Veto)",
            unit_type="APEX_DESK",
            capital_model="MARGIN_SLEEVE",
            expected_annual_net_pnl_usd=Decimal("16500"),
            scarce_capital_denominator_usd=Decimal("40000"),
            ann_volatility=Decimal("0.13"),
            stress_max_drawdown=Decimal("0.10"),
            evidence_confidence=Decimal("0.78"),
            max_risk_cap_frac=Decimal("0.15"),
            max_capacity_usd=Decimal("100000"),
            venues=("hyperliquid_xyz", "hyperliquid"),
        ),
        CapitalUnitProfile(
            unit_id="DESK_04_MEME",
            display_name="4. Meme Desk (M1-M10 + H1-H2 + Meme Shield)",
            unit_type="APEX_DESK",
            capital_model="CAPPED_HOT_WALLET",
            expected_annual_net_pnl_usd=Decimal("9000"),
            scarce_capital_denominator_usd=Decimal("10000"),
            ann_volatility=Decimal("0.45"),
            stress_max_drawdown=Decimal("0.30"),
            evidence_confidence=Decimal("0.55"),
            max_risk_cap_frac=Decimal("0.05"),
            max_capacity_usd=Decimal("15000"),
            venues=("solana_pumpfun", "hyperliquid"),
        ),
        CapitalUnitProfile(
            unit_id="DESK_05_LIQ_ORACLE",
            display_name="5. Liquidation & Oracle Desk (O1-O4 Cascade & Oracle-Lag)",
            unit_type="APEX_DESK",
            capital_model="MARGIN_SLEEVE",
            expected_annual_net_pnl_usd=Decimal("18000"),
            scarce_capital_denominator_usd=Decimal("30000"),
            ann_volatility=Decimal("0.16"),
            stress_max_drawdown=Decimal("0.11"),
            evidence_confidence=Decimal("0.85"),
            max_risk_cap_frac=Decimal("0.15"),
            max_capacity_usd=Decimal("100000"),
            venues=("hyperliquid", "kamino", "aave_v3", "morpho_blue"),
        ),
        CapitalUnitProfile(
            unit_id="DESK_06_RATE",
            display_name="6. Rate Desk (R1-R3 SPX/Deribit Box + Collateral Stacker)",
            unit_type="APEX_DESK",
            capital_model="MARGIN_SLEEVE",
            expected_annual_net_pnl_usd=Decimal("12500"),
            scarce_capital_denominator_usd=Decimal("50000"),
            ann_volatility=Decimal("0.04"),
            stress_max_drawdown=Decimal("0.03"),
            evidence_confidence=Decimal("0.94"),
            max_risk_cap_frac=Decimal("0.25"),
            max_capacity_usd=Decimal("500000"),
            venues=("ibkr_cboe", "deribit", "aave_v3", "morpho_blue", "kamino"),
        ),
        CapitalUnitProfile(
            unit_id="DESK_07_GROUND_TRUTH",
            display_name="7. Ground-Truth Desk (G1-G3 Thermal & On-Chain Camera)",
            unit_type="APEX_DESK",
            capital_model="MARGIN_SLEEVE",
            expected_annual_net_pnl_usd=Decimal("7500"),
            scarce_capital_denominator_usd=Decimal("25000"),
            ann_volatility=Decimal("0.15"),
            stress_max_drawdown=Decimal("0.12"),
            evidence_confidence=Decimal("0.65"),
            max_risk_cap_frac=Decimal("0.10"),
            max_capacity_usd=Decimal("75000"),
            venues=("hyperliquid_xyz", "hyperliquid"),
        ),
        CapitalUnitProfile(
            unit_id="DESK_08_SESSION",
            display_name="8. Session Desk (S1-S3 Overnight & Session Tug-of-War)",
            unit_type="APEX_DESK",
            capital_model="MARGIN_SLEEVE",
            expected_annual_net_pnl_usd=Decimal("6000"),
            scarce_capital_denominator_usd=Decimal("25000"),
            ann_volatility=Decimal("0.12"),
            stress_max_drawdown=Decimal("0.10"),
            evidence_confidence=Decimal("0.62"),
            max_risk_cap_frac=Decimal("0.10"),
            max_capacity_usd=Decimal("75000"),
            venues=("hyperliquid_xyz", "mt5_demo"),
        ),
        CapitalUnitProfile(
            unit_id="DESK_09_PREDICTION_WEATHER",
            display_name="9. Prediction / Weather Desk (I2 NOAA/ECMWF + H16)",
            unit_type="APEX_DESK",
            capital_model="BINARY_COLLATERAL",
            expected_annual_net_pnl_usd=Decimal("9500"),
            scarce_capital_denominator_usd=Decimal("20000"),
            ann_volatility=Decimal("0.18"),
            stress_max_drawdown=Decimal("0.14"),
            evidence_confidence=Decimal("0.74"),
            max_risk_cap_frac=Decimal("0.08"),
            max_capacity_usd=Decimal("40000"),
            venues=("polymarket", "kalshi"),
        ),
        CapitalUnitProfile(
            unit_id="DESK_10_FLOW_DETECTIVE",
            display_name="10. Flow & Detective Desk (H1-H16 Funding Clock + TWAP + Depeg)",
            unit_type="APEX_DESK",
            capital_model="MARGIN_SLEEVE",
            expected_annual_net_pnl_usd=Decimal("19500"),
            scarce_capital_denominator_usd=Decimal("40000"),
            ann_volatility=Decimal("0.12"),
            stress_max_drawdown=Decimal("0.08"),
            evidence_confidence=Decimal("0.88"),
            max_risk_cap_frac=Decimal("0.20"),
            max_capacity_usd=Decimal("150000"),
            venues=("hyperliquid", "binance", "bybit", "okx"),
        ),
    )

    bots: tuple[CapitalUnitProfile, ...] = (
        CapitalUnitProfile(
            unit_id="mev_bot",
            display_name="Bot 1: mev_bot (HyperEVM + 6-Chain Atomic Flash-Arb & Liq)",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("9600"),
            scarce_capital_denominator_usd=Decimal("250"),   # Gas float + revert cap ONLY
            ann_volatility=Decimal("0.18"),
            stress_max_drawdown=Decimal("0.15"),
            evidence_confidence=Decimal("0.92"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("500"),
            venues=("hyperevm", "avalanche", "xlayer", "flare"),
        ),
        CapitalUnitProfile(
            unit_id="hypercore_evm_arb",
            display_name="Bot 2: hypercore_evm_arb (HyperCore <-> HyperEVM Precompile Arb)",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("6400"),
            scarce_capital_denominator_usd=Decimal("250"),
            ann_volatility=Decimal("0.20"),
            stress_max_drawdown=Decimal("0.15"),
            evidence_confidence=Decimal("0.85"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("500"),
            venues=("hypercore", "hyperevm"),
        ),
        CapitalUnitProfile(
            unit_id="pga_gas_optimizer",
            display_name="Bot 3: pga_gas_optimizer (Pure-PGA Nash Tip & RPC Calibrator)",
            unit_type="STANDALONE_BOT",
            capital_model="TELEMETRY_INFRASTRUCTURE",
            expected_annual_net_pnl_usd=Decimal("600"),
            scarce_capital_denominator_usd=Decimal("150"),
            ann_volatility=Decimal("0.05"),
            stress_max_drawdown=Decimal("0.05"),
            evidence_confidence=Decimal("0.80"),
            max_risk_cap_frac=Decimal("0.005"),
            max_capacity_usd=Decimal("200"),
            venues=("hyperevm", "avalanche", "xlayer", "flare"),
        ),
        CapitalUnitProfile(
            unit_id="sol_jito_bot",
            display_name="Bot 4: sol_jito_bot (Solana Kamino/MarginFi/Save Flash-Liq & Sanctum LST)",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("8200"),
            scarce_capital_denominator_usd=Decimal("300"),
            ann_volatility=Decimal("0.22"),
            stress_max_drawdown=Decimal("0.18"),
            evidence_confidence=Decimal("0.84"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("600"),
            venues=("solana_kamino", "solana_marginfi", "solana_save", "sanctum"),
        ),
        CapitalUnitProfile(
            unit_id="meme_jito_bot",
            display_name="Bot 5: meme_jito_bot (Solana/Base/BSC Meme Shield + Jito Sniper)",
            unit_type="STANDALONE_BOT",
            capital_model="CAPPED_HOT_WALLET",
            expected_annual_net_pnl_usd=Decimal("4200"),
            scarce_capital_denominator_usd=Decimal("1500"),
            ann_volatility=Decimal("0.55"),
            stress_max_drawdown=Decimal("0.35"),
            evidence_confidence=Decimal("0.58"),
            max_risk_cap_frac=Decimal("0.02"),
            max_capacity_usd=Decimal("2500"),
            venues=("solana_pumpfun", "solana_bonkfun", "base_clanker"),
        ),
        CapitalUnitProfile(
            unit_id="sui_mev_bot",
            display_name="Bot 6: sui_mev_bot (Sui Zero-Contract PTB Flash-Arb & Liq)",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("4800"),
            scarce_capital_denominator_usd=Decimal("200"),
            ann_volatility=Decimal("0.20"),
            stress_max_drawdown=Decimal("0.15"),
            evidence_confidence=Decimal("0.80"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("400"),
            venues=("sui_mainnet",),
        ),
        CapitalUnitProfile(
            unit_id="keepers_evm",
            display_name="Bot 7: keepers_evm (Curve PegKeeperV2 + Sky Dog/Clipper + Avantis)",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("5200"),
            scarce_capital_denominator_usd=Decimal("300"),
            ann_volatility=Decimal("0.15"),
            stress_max_drawdown=Decimal("0.12"),
            evidence_confidence=Decimal("0.86"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("500"),
            venues=("ethereum", "base"),
        ),
        CapitalUnitProfile(
            unit_id="evm_hidden_edges_bot",
            display_name="Bot 8: evm_hidden_edges_bot (Uniswap Firepit + Morpho PreLiq + Euler EVC)",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("5800"),
            scarce_capital_denominator_usd=Decimal("300"),
            ann_volatility=Decimal("0.18"),
            stress_max_drawdown=Decimal("0.14"),
            evidence_confidence=Decimal("0.83"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("500"),
            venues=("ethereum", "base"),
        ),
        CapitalUnitProfile(
            unit_id="univ4_fluid_bot",
            display_name="Bot 9: univ4_fluid_bot (Uniswap V4 + Fluid Liq + RedStone Atom OEV)",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("6800"),
            scarce_capital_denominator_usd=Decimal("350"),
            ann_volatility=Decimal("0.20"),
            stress_max_drawdown=Decimal("0.15"),
            evidence_confidence=Decimal("0.82"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("600"),
            venues=("ethereum", "arbitrum", "base"),
        ),
        CapitalUnitProfile(
            unit_id="oracle_rebase_bot",
            display_name="Bot 10: oracle_rebase_bot (Pyth/Chainlink Lag + ERC-4626 + Pendle)",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("4600"),
            scarce_capital_denominator_usd=Decimal("300"),
            ann_volatility=Decimal("0.22"),
            stress_max_drawdown=Decimal("0.16"),
            evidence_confidence=Decimal("0.75"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("500"),
            venues=("ethereum", "arbitrum", "base"),
        ),
        CapitalUnitProfile(
            unit_id="stablecoin_depeg_bot",
            display_name="Bot 11: stablecoin_depeg_bot (Curve StableSwap-NG & Sky PSM Watchdog)",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("3200"),
            scarce_capital_denominator_usd=Decimal("200"),
            ann_volatility=Decimal("0.14"),
            stress_max_drawdown=Decimal("0.10"),
            evidence_confidence=Decimal("0.81"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("400"),
            venues=("ethereum", "arbitrum", "base"),
        ),
    )
    return desks + bots


class ScarceMarginCapitalAllocator:
    """Risk-Adjusted Return-on-Scarce-Margin-Capital (RoMC) allocator across 10 Desks + 11 Bots.

    Invariants:
      - Ranking is invariant to ``total_equity_usd`` scaling, input permutation, and uniform
        positive PnL rescaling.
      - Exact capital conservation: ``sum(allocated_margin_usd) <= total_equity_usd``,
        zero negative weights, every allocation <= per-unit risk cap & capacity ceiling.
      - Zero-balance-sheet flash-loan bots use their minimal hot-wallet gas denominator for
        RoMC scoring while capping allocated USD strictly at their gas-float capacity.
    """

    def __init__(
        self,
        *,
        alpha_drawdown: Decimal = _ROMC_ALPHA_DD,
        alpha_volatility: Decimal = _ROMC_ALPHA_VOL,
    ) -> None:
        self.alpha_drawdown = _require_decimal(alpha_drawdown, "alpha_drawdown", minimum=_ZERO)
        self.alpha_volatility = _require_decimal(alpha_volatility, "alpha_volatility", minimum=_ZERO)

    @staticmethod
    def resolve_regime_throttle(
        capital_model: str,
        *,
        regime: str = "CALM_RISK_ON",
        regime_throttle_override: Decimal | int | str | None = None,
    ) -> Decimal:
        if regime not in REGIME_THROTTLE_MATRIX:
            raise CollateralStackingError(
                "INVALID_REGIME", f"regime={regime!r} not in {sorted(REGIME_THROTTLE_MATRIX)}"
            )
        if capital_model not in VALID_CAPITAL_MODELS:
            raise CollateralStackingError("INVALID_CAPITAL_MODEL", f"Invalid capital_model={capital_model!r}")
        base = REGIME_THROTTLE_MATRIX[regime][capital_model]
        if regime_throttle_override is None:
            return base
        override = _require_decimal(
            regime_throttle_override, "regime_throttle_override", minimum=_ZERO, maximum=_ONE
        )
        return min(base, override)

    def score_unit(
        self,
        unit: CapitalUnitProfile,
        *,
        regime: str = "CALM_RISK_ON",
        regime_throttle_override: Decimal | int | str | None = None,
    ) -> tuple[Decimal, Decimal, Decimal]:
        """Return ``(raw_romc, risk_adjusted_romc, applied_regime_throttle)``."""
        if not isinstance(unit, CapitalUnitProfile):
            raise CollateralStackingError("INVALID_UNIT", "unit must be CapitalUnitProfile")
        throttle = self.resolve_regime_throttle(
            unit.capital_model,
            regime=regime,
            regime_throttle_override=regime_throttle_override,
        )
        with localcontext(_CALC_CTX):
            raw_romc = unit.expected_annual_net_pnl_usd / unit.scarce_capital_denominator_usd
            risk_denom = (
                _ONE
                + self.alpha_drawdown * unit.stress_max_drawdown
                + self.alpha_volatility * unit.ann_volatility
            )
            adj_romc = (raw_romc * unit.evidence_confidence * throttle) / risk_denom
            if not unit.enabled:
                adj_romc = _ZERO
        return raw_romc, adj_romc, throttle

    def allocate(
        self,
        total_equity_usd: Decimal | int | str,
        units: Sequence[CapitalUnitProfile] | None = None,
        *,
        regime: str = "CALM_RISK_ON",
        regime_throttle_override: Decimal | int | str | None = None,
    ) -> RoMCAllocationResult:
        """Rank all desks/bots by Risk-Adjusted RoMC and allocate capital via capped water-filling."""
        equity = _require_decimal(total_equity_usd, "total_equity_usd", allow_zero=False, minimum=_CENT)
        equity = _q2_down(equity)
        if regime not in REGIME_THROTTLE_MATRIX:
            raise CollateralStackingError(
                "INVALID_REGIME", f"regime={regime!r} not in {sorted(REGIME_THROTTLE_MATRIX)}"
            )
        override_dec = (
            None
            if regime_throttle_override is None
            else _require_decimal(
                regime_throttle_override, "regime_throttle_override", minimum=_ZERO, maximum=_ONE
            )
        )

        roster = tuple(default_apex_capital_units() if units is None else units)
        if not roster:
            raise CollateralStackingError("EMPTY_ROSTER", "units cannot be empty")
        seen: set[str] = set()
        for u in roster:
            if not isinstance(u, CapitalUnitProfile):
                raise CollateralStackingError("INVALID_UNIT", "All items must be CapitalUnitProfile")
            if u.unit_id in seen:
                raise CollateralStackingError("DUPLICATE_UNIT_ID", f"Duplicate unit_id {u.unit_id!r}")
            seen.add(u.unit_id)

        scored: list[tuple[CapitalUnitProfile, Decimal, Decimal, Decimal, Decimal]] = []
        for u in roster:
            raw_r, adj_r, thr = self.score_unit(u, regime=regime, regime_throttle_override=override_dec)
            with localcontext(_CALC_CTX):
                cap_by_frac = _q2_down(equity * u.max_risk_cap_frac * thr)
                cap_by_abs = _q2_down(u.max_capacity_usd * thr)
                eff_cap = min(cap_by_frac, cap_by_abs) if u.enabled else _ZERO
            scored.append((u, raw_r, adj_r, thr, eff_cap))

        # Rank strictly by descending risk_adjusted_romc, deterministic tie-break on unit_id
        scored.sort(key=lambda item: (item[2].copy_negate(), item[0].unit_id))

        # Two-bucket exact-Decimal capped RoMC-proportional water-filling:
        #   Bucket A: Zero-balance-sheet flash bots & telemetry gas floats (tiny capacity ceilings,
        #             stay armed during volatility stress while respecting flash_throttle).
        #   Bucket B: Balance-sheet margin / binary / hot-wallet sleeves strictly bounded by
        #             both remaining equity and the portfolio-level margin_throttle budget.
        allocations: dict[str, Decimal] = {item[0].unit_id: _ZERO for item in scored}
        cap_binding: dict[str, bool] = {item[0].unit_id: False for item in scored}

        margin_throttle = self.resolve_regime_throttle(
            "MARGIN_SLEEVE", regime=regime, regime_throttle_override=override_dec
        )
        flash_throttle = self.resolve_regime_throttle(
            "ZERO_BALANCE_SHEET_FLASH", regime=regime, regime_throttle_override=override_dec
        )

        def _waterfill(
            bucket: list[tuple[CapitalUnitProfile, Decimal, Decimal, Decimal, Decimal]],
            budget_usd: Decimal,
        ) -> Decimal:
            rem = budget_usd
            uncapped = [item for item in bucket if item[2] > _ZERO and item[4] > _ZERO]
            spent_total = _ZERO
            with localcontext(_CALC_CTX):
                while uncapped and rem >= _CENT:
                    score_sum = sum((item[2] for item in uncapped), _ZERO)
                    if score_sum <= _ZERO:
                        break
                    newly_capped: list[str] = []
                    tentative: dict[str, Decimal] = {}
                    for u, _raw_r, adj_r, _thr, eff_cap in uncapped:
                        share = rem * (adj_r / score_sum)
                        if share >= eff_cap:
                            allocations[u.unit_id] = eff_cap
                            cap_binding[u.unit_id] = True
                            newly_capped.append(u.unit_id)
                        else:
                            tentative[u.unit_id] = _q2_down(share)
                    if newly_capped:
                        spent = sum((allocations[uid] for uid in newly_capped), _ZERO)
                        spent_total += spent
                        rem = max(_ZERO, rem - spent)
                        uncapped = [item for item in uncapped if item[0].unit_id not in newly_capped]
                    else:
                        for uid, amt in tentative.items():
                            allocations[uid] = amt
                        spent_total += sum(tentative.values(), _ZERO)
                        break
            return spent_total

        flash_bucket = [
            item for item in scored if item[0].capital_model in ("ZERO_BALANCE_SHEET_FLASH", "TELEMETRY_INFRASTRUCTURE")
        ]
        balance_bucket = [
            item for item in scored if item[0].capital_model not in ("ZERO_BALANCE_SHEET_FLASH", "TELEMETRY_INFRASTRUCTURE")
        ]

        flash_budget = _q2_down(equity * flash_throttle)
        flash_spent = _waterfill(flash_bucket, flash_budget)
        balance_budget = min(max(_ZERO, equity - flash_spent), _q2_down(equity * margin_throttle))
        _waterfill(balance_bucket, balance_budget)

        rows: list[RoMCAllocationRow] = []
        total_alloc = _ZERO
        flash_alloc = _ZERO
        margin_alloc = _ZERO
        total_exp_pnl = _ZERO
        desk_count = 0
        bot_count = 0

        with localcontext(_CALC_CTX):
            for rank_idx, (u, raw_r, adj_r, thr, eff_cap) in enumerate(scored, start=1):
                alloc = allocations[u.unit_id]
                w = alloc / equity
                if u.capital_model in ("ZERO_BALANCE_SHEET_FLASH", "TELEMETRY_INFRASTRUCTURE"):
                    scale = min(_ONE, alloc / u.scarce_capital_denominator_usd)
                    exp_pnl = u.expected_annual_net_pnl_usd * scale * thr
                    flash_alloc += alloc
                else:
                    exp_pnl = alloc * raw_r * thr
                    margin_alloc += alloc

                if u.unit_type == "APEX_DESK":
                    desk_count += 1
                else:
                    bot_count += 1

                total_alloc += alloc
                total_exp_pnl += exp_pnl
                rows.append(
                    RoMCAllocationRow(
                        rank=rank_idx,
                        unit_id=u.unit_id,
                        display_name=u.display_name,
                        unit_type=u.unit_type,
                        capital_model=u.capital_model,
                        scarce_capital_denominator_usd=u.scarce_capital_denominator_usd,
                        raw_romc=raw_r,
                        risk_adjusted_romc=adj_r,
                        regime_throttle_applied=thr,
                        effective_cap_usd=eff_cap,
                        allocated_margin_usd=alloc,
                        allocation_weight=w,
                        expected_allocated_pnl_usd=exp_pnl,
                        cap_binding=cap_binding[u.unit_id],
                    )
                )

            unallocated = equity - total_alloc
            util_ratio = total_alloc / equity
            port_romc = total_exp_pnl / equity if equity > _ZERO else _ZERO

        res = RoMCAllocationResult(
            regime=regime,
            regime_throttle_override=override_dec,
            total_equity_usd=equity,
            total_allocated_margin_usd=total_alloc,
            unallocated_reserve_usd=unallocated,
            capital_utilization_ratio=util_ratio,
            desk_count=desk_count,
            bot_count=bot_count,
            flash_bot_allocated_usd=flash_alloc,
            margin_sleeve_allocated_usd=margin_alloc,
            portfolio_expected_annual_pnl_usd=total_exp_pnl,
            portfolio_expected_romc=port_romc,
            rankings=tuple(rows),
            snapshot_sha256="",
        )
        return replace(res, snapshot_sha256=compute_snapshot_sha256(res.to_dict()))


# ===========================================================================
# COMPONENT 4: Canonical Viewer-Safe Snapshot Builder (Control Center v21.12.0)
# ===========================================================================
def _apply_market_rate_overrides(
    base_universe: tuple[CollateralInstrumentSpec, ...],
    market_rates: Mapping[str, Any] | None,
    *,
    default_ts_ms: int,
) -> tuple[CollateralInstrumentSpec, ...]:
    """Apply validated caller overrides from ``market_rates`` to the collateral universe."""
    if not market_rates:
        return base_universe

    # Support either nested `collateral_overrides: {ID: {...}}` or flat `{ID: rate}` entries
    nested = market_rates.get("collateral_overrides")
    overrides_by_id: dict[str, Mapping[str, Any]] = {}
    if nested is not None:
        if not isinstance(nested, Mapping):
            raise CollateralStackingError("INVALID_OVERRIDES", "collateral_overrides must be a mapping")
        for k, v in nested.items():
            assert_not_drift(k, context="market_rates.collateral_overrides")
            if not isinstance(v, Mapping):
                raise CollateralStackingError("INVALID_OVERRIDE_ENTRY", f"override for {k!r} must be a mapping")
            overrides_by_id[str(k)] = v

    for inst_id in CANONICAL_COLLATERAL_INSTRUMENTS:
        if inst_id in market_rates and inst_id not in overrides_by_id:
            val = market_rates[inst_id]
            if isinstance(val, Mapping):
                overrides_by_id[inst_id] = val
            else:
                overrides_by_id[inst_id] = {"base_yield": val}

    quote_ts = market_rates.get("ts_ms", market_rates.get("as_of_ms", default_ts_ms))
    quote_ts_int = _require_int(quote_ts, "market_rates.ts_ms", minimum=1, maximum=_MAX_TS_MS)

    updated: list[CollateralInstrumentSpec] = []
    for spec in base_universe:
        ov = overrides_by_id.get(spec.instrument_id)
        if not ov:
            if quote_ts_int != spec.ts_ms:
                updated.append(
                    CollateralInstrumentSpec(
                        instrument_id=spec.instrument_id,
                        venue=spec.venue,
                        protocol=spec.protocol,
                        asset_class=spec.asset_class,
                        base_yield=spec.base_yield,
                        haircut=spec.haircut,
                        effective_ltv=spec.effective_ltv,
                        liquidation_ltv=spec.liquidation_ltv,
                        depeg_sigma=spec.depeg_sigma,
                        smart_contract_risk_apr=spec.smart_contract_risk_apr,
                        utilization=spec.utilization,
                        jump_rate_model=spec.jump_rate_model,
                        borrow_exposure_ratio=spec.borrow_exposure_ratio,
                        kink_liquidity_penalty_weight=spec.kink_liquidity_penalty_weight,
                        hedge_financing_cost=spec.hedge_financing_cost,
                        redemption_queue_hours=spec.redemption_queue_hours,
                        max_redemption_queue_hours=spec.max_redemption_queue_hours,
                        available_redemption_liquidity_usd=spec.available_redemption_liquidity_usd,
                        max_weight=spec.max_weight,
                        is_delta_neutral=spec.is_delta_neutral,
                        is_offshore=spec.is_offshore,
                        program_id=spec.program_id,
                        ts_ms=quote_ts_int,
                    )
                )
            else:
                updated.append(spec)
            continue

        updated.append(
            CollateralInstrumentSpec(
                instrument_id=spec.instrument_id,
                venue=str(ov.get("venue", spec.venue)),
                protocol=str(ov.get("protocol", spec.protocol)),
                asset_class=spec.asset_class,
                base_yield=ov.get("base_yield", spec.base_yield),
                haircut=ov.get("haircut", spec.haircut),
                effective_ltv=ov.get("effective_ltv", spec.effective_ltv),
                liquidation_ltv=ov.get("liquidation_ltv", spec.liquidation_ltv),
                depeg_sigma=ov.get("depeg_sigma", spec.depeg_sigma),
                smart_contract_risk_apr=ov.get("smart_contract_risk_apr", spec.smart_contract_risk_apr),
                utilization=ov.get("utilization", spec.utilization),
                jump_rate_model=spec.jump_rate_model,
                borrow_exposure_ratio=ov.get("borrow_exposure_ratio", spec.borrow_exposure_ratio),
                kink_liquidity_penalty_weight=ov.get(
                    "kink_liquidity_penalty_weight", spec.kink_liquidity_penalty_weight
                ),
                hedge_financing_cost=ov.get("hedge_financing_cost", spec.hedge_financing_cost),
                redemption_queue_hours=ov.get("redemption_queue_hours", spec.redemption_queue_hours),
                max_redemption_queue_hours=ov.get("max_redemption_queue_hours", spec.max_redemption_queue_hours),
                available_redemption_liquidity_usd=ov.get(
                    "available_redemption_liquidity_usd", spec.available_redemption_liquidity_usd
                ),
                max_weight=ov.get("max_weight", spec.max_weight),
                is_delta_neutral=ov.get("is_delta_neutral", spec.is_delta_neutral),
                is_offshore=ov.get("is_offshore", spec.is_offshore),
                program_id=ov.get("program_id", spec.program_id),
                ts_ms=ov.get("ts_ms", quote_ts_int),
            )
        )
    return tuple(updated)


def build_collateral_stacking_snapshot(
    total_equity_usd: Decimal | int | str | None = None,
    market_rates: Mapping[str, Any] | None = None,
    *,
    now_ms: int | None = None,
    regime: str = "CALM_RISK_ON",
    regime_throttle: Decimal | int | str | None = None,
) -> dict[str, Any]:
    """Build deterministic, secret-free, viewer-safe canonical snapshot for Control Center v21.12.0."""
    equity = (
        DEFAULT_TOTAL_EQUITY_USD
        if total_equity_usd is None
        else _require_decimal(total_equity_usd, "total_equity_usd", allow_zero=False, minimum=_CENT)
    )
    eval_now_ms = (
        DEFAULT_REFERENCE_NOW_MS
        if now_ms is None
        else _require_int(now_ms, "now_ms", minimum=1, maximum=_MAX_TS_MS)
    )

    if market_rates is not None:
        if not isinstance(market_rates, Mapping):
            raise CollateralStackingError("INVALID_MARKET_RATES", "market_rates must be a mapping or None")
        _scan_input_for_secrets_and_drift(market_rates, path="market_rates")
        if "regime" in market_rates:
            regime = str(market_rates["regime"])
        if "regime_throttle" in market_rates and regime_throttle is None:
            regime_throttle = market_rates["regime_throttle"]

    opp_cost = (
        DEFAULT_OPPORTUNITY_COST_APR
        if not market_rates or "opportunity_cost_apr" not in market_rates
        else _require_decimal(market_rates["opportunity_cost_apr"], "opportunity_cost_apr", minimum=_ZERO)
    )

    # 1. Collateral Stacking Optimizer
    base_universe = default_collateral_universe(eval_now_ms)
    universe = _apply_market_rate_overrides(base_universe, market_rates, default_ts_ms=eval_now_ms)
    stacker = CollateralStackingOptimizer(opportunity_cost_apr=opp_cost)
    collateral_res = stacker.optimize(
        equity,
        universe,
        now_ms=eval_now_ms,
        raise_on_drift=True,
    )

    # 2. Unified Funding Settlement-Clock Optimizer (H5 + H6 + H7)
    funding_obs: Sequence[FundingClockInput]
    if market_rates and "funding_observations" in market_rates:
        raw_obs = market_rates["funding_observations"]
        if not isinstance(raw_obs, (list, tuple)) or not raw_obs:
            raise CollateralStackingError(
                "INVALID_FUNDING_OBSERVATIONS", "funding_observations must be a non-empty sequence"
            )
        parsed_obs: list[FundingClockInput] = []
        for item in raw_obs:
            if isinstance(item, FundingClockInput):
                parsed_obs.append(item)
            elif isinstance(item, Mapping):
                parsed_obs.append(FundingClockInput(**item))
            else:
                raise CollateralStackingError(
                    "INVALID_FUNDING_OBSERVATION", "Each funding observation must be FundingClockInput or mapping"
                )
        funding_obs = tuple(parsed_obs)
    else:
        obs_ts = (
            eval_now_ms
            if not market_rates
            else _require_int(
                market_rates.get("ts_ms", market_rates.get("as_of_ms", eval_now_ms)),
                "market_rates.ts_ms",
                minimum=1,
            )
        )
        funding_obs = default_funding_clock_observations(obs_ts)

    clock_opt = FundingSettlementClockOptimizer()
    clock_res = clock_opt.optimize_cycle(funding_obs, now_ms=eval_now_ms)

    # 3. Scarce Margin Capital RoMC Allocator (10 Desks + 11 Bots)
    romc_alloc = ScarceMarginCapitalAllocator()
    romc_res = romc_alloc.allocate(
        equity,
        regime=regime,
        regime_throttle_override=regime_throttle,
    )

    # 4. Combined Institutional Capital Efficiency Multiplier summary
    with localcontext(_CALC_CTX):
        base_romc_bps = romc_res.portfolio_expected_romc * _BPS
        collateral_boost_bps = collateral_res.incremental_yield_boost_bps
        clock_boost_bps = clock_res.estimated_annualized_clock_boost_bps
        combined_bps = base_romc_bps + collateral_boost_bps + clock_boost_bps
        combined_annual_usd = (
            romc_res.portfolio_expected_annual_pnl_usd
            + collateral_res.incremental_annualized_yield_usd
            + (equity * clock_boost_bps / _BPS)
        )
        efficiency_multiplier = (
            combined_bps / base_romc_bps if base_romc_bps > _ZERO else _ONE
        )

    snapshot: dict[str, Any] = {
        "schema": SCHEMA,
        "control_center_version": CONTROL_CENTER_VERSION,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "viewer_safe": True,
        "as_of_ms": eval_now_ms,
        "regime": regime,
        "regime_throttle": (
            None
            if regime_throttle is None
            else _dec_str(_q(_require_decimal(regime_throttle, "regime_throttle", minimum=_ZERO, maximum=_ONE), _Q4))
        ),
        "total_equity_usd": _dec_str(_q2(equity)),
        "drift_hard_blocked": True,
        "blocked_protocols": ["drift", "drift_v2", DRIFT_PROGRAM_ID],
        "collateral_stacking": collateral_res.to_dict(),
        "funding_clock_optimizer": clock_res.to_dict(),
        "romc_allocator": romc_res.to_dict(),
        "combined_portfolio_multiplier": {
            "base_desk_bot_romc_bps": _dec_str(_q2(base_romc_bps)),
            "collateral_stacking_boost_bps": _dec_str(_q2(collateral_boost_bps)),
            "funding_clock_h5_h6_h7_boost_bps": _dec_str(_q2(clock_boost_bps)),
            "combined_effective_romc_bps": _dec_str(_q2(combined_bps)),
            "combined_expected_annual_usd": _dec_str(_q2(combined_annual_usd)),
            "capital_efficiency_multiplier": _dec_str(_q(efficiency_multiplier, _Q4)),
            "directional_delta_added": "0",
        },
    }
    assert_viewer_safe_snapshot(snapshot)
    snapshot["snapshot_sha256"] = compute_snapshot_sha256(snapshot)
    return snapshot


# --------------------------------------------------------------------------- CLI
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="APEX Wave 31-F Collateral Stacking, Funding Clock (H5+H6+H7) & RoMC Engine (offline shadow)"
    )
    parser.add_argument("--equity", default=str(DEFAULT_TOTAL_EQUITY_USD), help="Total equity USD (Decimal string)")
    parser.add_argument("--regime", default="CALM_RISK_ON", choices=sorted(REGIME_THROTTLE_MATRIX))
    parser.add_argument("--json", action="store_true", help="Emit canonical JSON snapshot")
    args = parser.parse_args(argv)

    snap = build_collateral_stacking_snapshot(total_equity_usd=args.equity, regime=args.regime)
    if args.json:
        print(canonical_json(snap))
    else:
        cs = snap["collateral_stacking"]
        rm = snap["romc_allocator"]
        cm = snap["combined_portfolio_multiplier"]
        print(f"APEX Wave 31-F Collateral Stacking & RoMC Snapshot ({snap['schema']}, CC v{snap['control_center_version']})")
        print(f"  Equity USD           : ${snap['total_equity_usd']} | Regime: {snap['regime']}")
        print(f"  Collateral Boost     : +{cs['incremental_yield_boost_bps']} bps (+${cs['incremental_annualized_yield_usd']}/yr) | Delta added: {cs['directional_delta_added']}")
        print(f"  RoMC Ranked Units    : {rm['desk_count']} Desks + {rm['bot_count']} Bots | Allocated: ${rm['total_allocated_margin_usd']} / ${rm['total_equity_usd']}")
        print(f"  Combined Multiplier  : {cm['capital_efficiency_multiplier']}x | sha256={snap['snapshot_sha256'][:16]}...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
